"""Exercise the real gpiozero event code without binding any board GPIO."""
import asyncio
import threading
import unittest
from unittest.mock import DEFAULT, AsyncMock, Mock, patch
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
        self.ctrl._wsSend = AsyncMock()
        self.ctrl._stopEvent = asyncio.Event()
        self.ctrl.errorReason = None
        self.protect.Beep = Mock()

    async def asyncTearDown(self):
        self.protect.monitorTask.cancel()
        await asyncio.gather(self.protect.monitorTask, return_exceptions=True)
        for pin in (self.protect.pinHwFault, self.protect.pinBeep, self.protect.pinAmpEnable):
            pin.close()

    async def test_repeated_faults_from_gpio_thread(self):
        for cycle in range(3):
            self.ctrl._stopEvent.clear()
            self.ctrl.running = True
            self.ctrl.engine.trigTarget = None
            self.ctrl.engine.triggerEvent.clear()
            self.ctrl.engine._doTask = Mock()
            self.protect.SetAmplifierEnable(True)
            self.assertTrue(self.amp.state)
            thread = threading.Thread(target=self.fault.drive_low)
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
            # stopTest has finished. A second start must not pulse GPIO21.
            with patch.object(self.protect.pinAmpEnable, "on") as enable:
                with self.assertRaisesRegex(RuntimeError, "GPIO20"):
                    self.protect.SetAmplifierEnable(True)
                enable.assert_not_called()
            self.assertFalse(self.protect.faultInputHigh())
            ack = dict(cmd="gpio20_ack", faultId=self.protect.faultId)
            await self.ctrl.HandleCommand(ack)
            self.assertIsNotNone(self.protect.faultId)
            await self.ctrl.onEvent([0, 0xffff, 0, 123])
            await self.ctrl.HandleCommand(ack)
            self.assertIsNotNone(self.protect.faultId)
            self.fault.drive_high()
            await asyncio.sleep(0)
            self.assertTrue(self.protect.faultInputHigh())
            await asyncio.sleep(0)
            self.assertFalse(self.amp.state)
            self.assertEqual(self.protect.tripSequence, 2 * (cycle + 1))
            with self.assertRaises(RuntimeError):
                self.protect.SetAmplifierEnable(True)
            await self.ctrl.HandleCommand(ack)
            self.assertIsNone(self.protect.faultId)
            self.assertFalse(self.amp.state)

    async def test_timeout_and_stale_confirmation_cannot_unlock(self):
        self.protect.SetAmplifierEnable(True)
        self.fault.drive_low()
        await asyncio.sleep(0)
        old = self.protect.faultId
        self.fault.drive_high()
        await self.ctrl.onEvent([0, 0xffff, 0, -1])
        await self.ctrl.HandleCommand(dict(cmd="gpio20_ack", faultId=old))
        self.assertEqual(self.protect.faultId, old)
        self.fault.drive_low()
        self.fault.drive_high()
        await asyncio.sleep(0)
        self.protect.resetCompleted()
        await self.ctrl.HandleCommand(dict(cmd="gpio20_ack", faultId=old))
        self.assertIsNotNone(self.protect.faultId)
        self.assertFalse(self.amp.state)

    async def test_restart_discards_old_confirmation_but_checks_live_input(self):
        self.protect.SetAmplifierEnable(True)
        self.fault.drive_low()
        await asyncio.sleep(0)
        self.assertIsNotNone(self.protect.faultId)
        with patch.object(Device, "pin_factory", MockFactory()):
            fresh = HWProtect(True)
            try:
                self.assertIsNone(fresh.faultId)
                self.assertFalse(fresh.pinAmpEnable.is_active)
                with patch.object(type(fresh.pinHwFault), "is_active", property(lambda pin: True)):
                    with self.assertRaisesRegex(RuntimeError, "GPIO20"):
                        fresh.SetAmplifierEnable(True)
                self.assertFalse(fresh.pinAmpEnable.is_active)
                fresh.SetAmplifierEnable(True)
                self.assertTrue(fresh.pinAmpEnable.is_active)
            finally:
                fresh.monitorTask.cancel()
                await asyncio.gather(fresh.monitorTask, return_exceptions=True)
                for pin in (fresh.pinHwFault, fresh.pinBeep, fresh.pinAmpEnable):
                    pin.close()

    async def test_fault_during_enable_and_read_failure(self):
        with patch.object(type(self.protect.pinHwFault), "is_active",
                          property(Mock(side_effect=[False, True, OSError()]))):
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "GPIO20"):
                    self.protect.SetAmplifierEnable(True)
                self.assertFalse(self.amp.state)
                self.assertFalse(self.protect.ampEnabled)
        self.assertFalse(self.protect._gpioReady)

    async def test_cutoff_retries_without_waiting_for_another_edge(self):
        self.protect.SetAmplifierEnable(True)
        off = self.protect.pinAmpEnable.off
        with patch.object(self.protect.pinAmpEnable, "off", wraps=off, side_effect=[OSError(), DEFAULT]):
            self.fault.drive_low()
        self.assertFalse(self.amp.state)
        self.assertFalse(self.protect._gpioReady)
        await asyncio.sleep(0)

    async def test_rising_edge_retries_failed_cutoff(self):
        self.protect.SetAmplifierEnable(True)
        with patch.object(self.protect.pinAmpEnable, "off", side_effect=OSError()):
            self.fault.drive_low()
        self.assertTrue(self.amp.state)
        self.fault.drive_high()
        self.assertFalse(self.amp.state)
        self.fault.drive_low()
        self.assertFalse(self.amp.state)
        await asyncio.sleep(0)
        with self.assertRaises(RuntimeError):
            self.protect.SetAmplifierEnable(True)

    async def test_load_reports_physical_recovery_without_restart(self):
        self.protect.SetAmplifierEnable(True)
        self.fault.drive_low()
        await asyncio.sleep(0)
        for high in (False, True):
            if high:
                self.fault.drive_high()
            await asyncio.sleep(0)
            EngineCtrl.sendLoad(self.ctrl, 0, False)
            self.assertIs(self.ctrl._send.call_args.args[0]["gpio20High"], high)
            self.assertTrue(self.ctrl._send.call_args.args[0]["ampOff"])
            self.assertFalse(self.ctrl._send.call_args.args[0]["resetAck"])
            self.assertFalse(self.amp.state)
        self.assertEqual(self.protect.tripSequence, 2)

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
