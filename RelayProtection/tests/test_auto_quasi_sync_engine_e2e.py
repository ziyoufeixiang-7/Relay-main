"""Exercise automatic adjustment through the real engine with simulated FPGA feedback."""

import asyncio
import os
import struct
import sys
import time
import unittest
from unittest.mock import Mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api.ApiAutoQuasiSyncTest import ApiAutoQuasiSyncTest
from logic.EngineBridge import EngineBridge
from logic.EngineCtrl import EngineCtrl
from logic.FPGACodec import HWCodec, HWConfig
from logic.USEEngine import USEEngine


class AutoQuasiSyncEngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_raw_contacts_change_generator_output_and_live_values(self):
        loop = asyncio.get_running_loop()
        packets = asyncio.Queue()
        output = []
        registers = {}
        generator_channel = 1 << HWConfig.MapChannel(1)

        def timestamp():
            return int(time.perf_counter() * 1_000_000) & 0xFFFFFFFF

        def send_frame(frame):
            if len(frame) == 14:
                _, command, layer, mask, amplitude, phase_or_frequency = struct.unpack(
                    ">BBBHII", frame[:-1],
                )
                if command == HWCodec.DDS_WR_SHADOW and mask & generator_channel:
                    registers[layer] = (amplitude, phase_or_frequency)
            elif frame == HWCodec.FRAME_SYS_UPDATE and 0 in registers:
                output.append((registers[0][0] >> 16, registers[0xFF][1]))
            loop.call_soon(engine.HandleHwFeedback, timestamp(), HWCodec.ACK_SUCCESS)

        def report_di(mask):
            engine.HandleHwFeedback(timestamp(), 0x100 | mask)

        async def send_packet(packet):
            packets.put_nowait(packet)

        async def receive(predicate):
            async def match():
                while True:
                    packet = await packets.get()
                    if packet["type"] == "error":
                        self.fail(packet["msg"])
                    if predicate(packet):
                        return packet
                    if packet["type"] == "stop":
                        self.fail("Experiment stopped before the expected WebSocket update")

            return await asyncio.wait_for(match(), timeout=2)

        def live(packet):
            return packet["type"] == "value_update" and "generatorSide" in packet

        engine = USEEngine(Mock(SendBytes=send_frame), None)
        bridge = EngineBridge(loop, loop, lambda event: ctrl.onEvent(event))
        bridge.bind(engine)
        ctrl = EngineCtrl(bridge, Mock(), send_packet)
        bridge.start()
        await receive(lambda packet: packet["type"] == "stop")
        await ctrl.startTest({
            "module": ApiAutoQuasiSyncTest.MODULE_KEYS[0],
            "params": {
                "debounce": 15,
                "payload": {
                    "systemConnection": "Ua", "generatorConnection": "Ub",
                    "systemSide": {"voltage": 100, "frequency": 50, "angle": 0},
                    "systemPhaseCompensation": 0, "doResetDelayMs": 20,
                },
                "testList": [{
                    "id": 7, "testProject": "auto_adjust", "sys": {"mode": 1},
                    "generatorSide": {"voltage": 90, "frequency": 49, "angle": 0},
                    "dvDt": 1, "dfDt": 0.5,
                }],
            },
        })

        initial = await receive(live)
        self.assertEqual(initial["id"], 7)
        self.assertEqual(initial["generatorSide"]["voltage"], 90)
        initial_output = output[-1]
        output_count = len(output)

        # The first incoming DI packet is C/c/r closing. The default controller
        # field is zero until that first packet, even though dry contacts start open.
        report_di(0x3B)
        await receive(lambda packet: packet.get("di") == 0x3B)
        await receive(live)
        self.assertEqual(len(output), output_count)
        report_di(0xFF)

        report_di(0xFC)  # A and B close.
        raised = await receive(lambda packet: live(packet)
                               and packet["generatorSide"]["voltage"] > 90
                               and packet["generatorSide"]["frequency"] > 49.01)
        self.assertGreater(output[-1][0], initial_output[0])
        self.assertGreater(output[-1][1], initial_output[1])
        report_di(0xFF)
        await receive(lambda packet: packet.get("di") == 0xFF)
        settled = await receive(live)
        self.assertGreaterEqual(settled["generatorSide"]["voltage"],
                                raised["generatorSide"]["voltage"])
        raised_output = output[-1]

        report_di(0xCF)  # a and b close.
        await receive(lambda packet: live(packet)
                      and packet["generatorSide"]["voltage"] < settled["generatorSide"]["voltage"]
                      and packet["generatorSide"]["frequency"] < settled["generatorSide"]["frequency"])
        self.assertLess(output[-1][0], raised_output[0])
        self.assertLess(output[-1][1], raised_output[1])
        report_di(0xFF)
        await receive(lambda packet: packet.get("di") == 0xFF)
        await receive(live)
        report_di(0xF7)  # R closes and ends the item.

        report = await receive(lambda packet: packet["type"] == "report")
        row = report["data"]["rows"][0]
        self.assertEqual(row["id"], 7)
        self.assertEqual(len(row["adjustmentPulses"]), 4)
        widths = {pulse["direction"]: pulse["widthMs"] for pulse in row["adjustmentPulses"] if pulse["complete"]}
        self.assertEqual(set(widths), {"A", "a", "B", "b"})
        self.assertAlmostEqual(row["generatorSide"]["voltage"], 90 + (widths["B"] - widths["b"]) / 1000)
        self.assertAlmostEqual(row["generatorSide"]["frequency"], 49 + 0.5 * (widths["A"] - widths["a"]) / 1000,
                               delta=1 / HWConfig.FREQ)
        await receive(lambda packet: packet["type"] == "stop")


if __name__ == "__main__":
    unittest.main()
