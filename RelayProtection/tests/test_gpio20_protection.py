"""Exercise the real gpiozero event code without binding any board GPIO."""
import asyncio
import threading
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from gpiozero import Device
from gpiozero.pins.mock import MockFactory
from logic.HWProtect import HWProtect
from logic.EngineCtrl import EngineCtrl
from logic.USEEngine import USEEngine


class ProtectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        factory = MockFactory()
        swap = patch.object(Device, "pin_factory", factory)
        swap.start()
        self.addCleanup(swap.stop)
        self.protect = HWProtect(True)
        self.assertTrue(self.protect._gpioReady)
        self.fault = factory.pin(20)
        self.amp = factory.pin(21)
        self.ctrl = EngineCtrl.__new__(EngineCtrl)
        self.ctrl.engine = USEEngine(Mock(), None)
        self.ctrl._hwProtect = self.protect
        self.ctrl.activeApi = None
        self.ctrl.running = True
        self.ctrl.autoCal = SimpleNamespace(is_running=lambda: False)
        self.protect.engineCtrl = self.ctrl
        self.ctrl.sendLoad = Mock()
        self.ctrl._send = Mock()
        self.ctrl._stopEvent = asyncio.Event()
        self.ctrl.errorReason = None
        self.protect.Beep = Mock()

    async def asyncTearDown(self):
        self.protect.monitorTask.cancel()
        await asyncio.gather(self.protect.monitorTask, return_exceptions=True)
        for pin in (self.protect.pinHwFault, self.protect.pinBeep, self.protect.pinAmpEnable):
            pin.close()

    async def test_both_edges_from_gpio_thread(self):
        for edge in (self.fault.drive_low, self.fault.drive_high):
            self.ctrl.running = True
            self.ctrl.engine.trigTarget = None
            self.ctrl.engine.triggerEvent.clear()
            self.ctrl.engine._doTask = Mock()
            self.protect.SetAmplifierEnable(True)
            self.assertTrue(self.amp.state)
            thread = threading.Thread(target=edge)
            thread.start()
            thread.join(timeout=1)
            self.assertFalse(thread.is_alive())
            # No event-loop scheduling opportunity since the GPIO change.
            self.assertFalse(self.amp.state)
            with self.assertRaises(RuntimeError):
                self.protect.SetAmplifierEnable(True)
            await asyncio.sleep(0)
            self.assertFalse(self.ctrl.running)
            self.assertIn("GPIO20", self.ctrl.errorReason)
            message = self.ctrl._send.call_args.args[0]
            self.assertEqual(message["code"], "gpio20_protection")
            self.assertIn("高电平变为低电平" if self.fault.state == 0 else "低电平变为高电平", message["msg"])
            self.assertEqual(self.ctrl.engine.trigTarget, 0xffff)
            self.assertTrue(self.ctrl.engine.triggerEvent.is_set())
            self.ctrl.engine._doTask.cancel.assert_called_once()
            self.ctrl.engine.manualTrig(2)
            self.assertEqual(self.ctrl.engine.trigTarget, 0xffff)

    async def test_terminal_does_not_repeat_protection(self):
        self.ctrl.stopTest("GPIO20 HIGH->LOW")
        self.ctrl._doStop()
        self.assertEqual([c.args[0]["type"] for c in self.ctrl._send.call_args_list], ["error", "stop"])

    async def test_short_pulse_and_calibration(self):
        self.ctrl.running = False
        stop = Mock()
        self.ctrl.autoCal = SimpleNamespace(is_running=lambda: True, _stop=stop)
        self.protect.SetAmplifierEnable(True)
        self.fault.drive_low()
        self.fault.drive_high()
        self.assertFalse(self.amp.state)
        await asyncio.sleep(0)
        stop.assert_called_once()
        self.ctrl._send.assert_called_once()
        self.assertEqual(self.ctrl._send.call_args.args[0]["code"], "gpio20_protection")
        self.assertEqual(self.protect.tripSequence, 2)

    async def test_idle_change_does_not_start_output(self):
        self.ctrl.running = False
        self.fault.drive_low()
        await asyncio.sleep(0)
        self.assertIsNone(self.ctrl.engine.trigTarget)
        self.assertFalse(self.amp.state)
        self.protect._gpioReady = False
        with self.assertRaises(RuntimeError):
            self.protect.SetAmplifierEnable(True)
