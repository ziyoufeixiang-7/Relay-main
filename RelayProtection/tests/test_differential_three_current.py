"""Fixed 6I/3I wiring, stop handling and register output, without hardware."""

import asyncio
import math
import os
import struct
import sys
import time
import unittest
from itertools import product
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api.ApiDiffTest import ApiDiffTest
from calc.diff_test_math import DifferentialMathError
from logic.Calibration import calib
from logic.EngineBridge import EngineBridge
from logic.EngineCtrl import EngineCtrl
from logic.FPGACodec import HWCodec, HWConfig
from logic.USEEngine import USEEngine


THREE_WIRES = {
    "y-side": {"A": ("6", "9", "11"), "B": ("7", "10", "9"), "C": ("8", "11", "10")},
    "delta-side": {"A": ("6", "7", "9"), "B": ("7", "8", "10"), "C": ("8", "6", "11")},
    "none": {"A": ("6", "9", None), "B": ("7", "10", None), "C": ("8", "11", None)},
}
THREE_CHANNELS = ("6", "7", "8")


def params_for(mode="phase-differential", *, correction="y-side", zero=False,
               phase="A", project="ratio-fixed", apply_side="i1"):
    return {
        "debounce": 15,
        "sys": {"logicMask": 1},
        # Only voltage statics are accepted from the client.
        "statics": {"0": {"1": [5.0, 0.0]}, "11": {"1": [10.0, 0.0]}},
        "payload": {
            "connectionSettings": {
                "type": mode, "i1Terminal": "ixyz", "i2Terminal": {"invalid": []}
            },
            "protectionSettings": {
                "vectorGroupLetter1": "y", "vectorGroupLetter2": "d",
                "vectorGroupHighSideClock": 0, "vectorGroupLowSideClock": 11,
                "phaseCorrection": correction, "zeroSequenceCorrection": zero,
            },
            "equationSettings": {"idEquation": "id_sum", "irEquation": "ir_diff_k", "kFactor": 2},
            "projectSettings": {
                "activeProject": project, "testPhase": phase,
                "ratio": {"points": [{"id": 7, "x": 0.5, "y": 0.5}]},
                "harmonic": {
                    "points": [{"id": 7, "x": 20.0, "y": 0.5}], "order": 2,
                    "applySide": apply_side,
                },
            },
            "testParams": {"simulatePreFault": True, "preFaultDuration": 20,
                           "faultDuration": 500, "diffMode": 0, "loadCurrent": 0},
        },
    }


class FixedWiringTests(unittest.IsolatedAsyncioTestCase):
    async def make_api(self, params, *, rejected=False):
        ctrl = Mock(di=0, do=0, state={})
        api = ApiDiffTest()
        with patch.object(api, "_run_guarded", new=AsyncMock()) as run:
            api.setup(ctrl, params)
            if rejected:
                self.assertIsNone(api._run_task)
                run.assert_not_called()
                ctrl.upsertNodes.assert_not_called()
                ctrl.trigNode.assert_not_called()
            else:
                await api._run_task
                run.assert_awaited_once()
                ctrl.stopTest.assert_not_called()
        return api, ctrl

    def compare_projected(self, three, six, wires, layers=("1",)):
        self.assertEqual(set(three), {"0", *THREE_CHANNELS})
        self.assertEqual(set(six), {"0", "6", "7", "8", "9", "10", "11"})
        self.assertEqual(three["0"], six["0"])
        for target, source in zip(THREE_CHANNELS, wires):
            for layer in layers:
                expected = [0.0, 0.0] if source is None else six[source][layer]
                self.assertEqual(three[target][layer], expected)
        for source in {"6", "7", "8", "9", "10", "11"} - set(wires):
            for layer in layers:
                self.assertEqual(six[source][layer], [0.0, 0.0])

    async def test_ratio_outputs_match_exactly_the_specified_six_input_phasors(self):
        setups = [("none", False)] + list(product(("y-side", "delta-side"), (False, True)))
        for (correction, zero), phase in product(setups, "ABC"):
            with self.subTest(correction=correction, zero=zero, phase=phase):
                config = dict(correction=correction, zero=zero, phase=phase)
                three, _ = await self.make_api(params_for(**config))
                six, _ = await self.make_api(params_for("ext-differential", **config))
                wires = THREE_WIRES[correction][phase]
                # Test both sides of the phase reversal and the zero-current
                # endpoint (Id=K*Ir). No terminal may migrate to another slot.
                for delta in (0.0, 0.5, 1.0, 1.5):
                    a = three._prepare_ratio_point(0.5, delta)
                    b = six._prepare_ratio_point(0.5, delta)
                    self.compare_projected(a.fault_statics, b.fault_statics, wires)
                    self.compare_projected(a.prefault_statics, b.prefault_statics, wires)
                    self.assertEqual((a.report_i1, a.report_i2), (b.report_i1, b.report_i2))
                    self.assertTrue(all(a.prefault_statics[ch]["1"] == [0.0, 0.0]
                                        for ch in THREE_CHANNELS))

    async def test_three_wire_legacy_clock_and_missing_terminals(self):
        params = params_for()
        payload = params["payload"]
        payload["connectionSettings"] = {"type": "phase-differential"}
        protection = payload["protectionSettings"]
        protection.pop("vectorGroupHighSideClock")
        protection.pop("vectorGroupLowSideClock")
        protection["vectorGroupClock"] = "11"
        api, _ = await self.make_api(params)
        point = api._prepare_ratio_point(0.5, 0.5).fault_statics
        self.assertAlmostEqual(point["6"]["1"][0], 0.75 * math.sqrt(6))
        self.assertEqual(point["7"]["1"], [0.25 * math.sqrt(2), -180.0])
        self.assertEqual(point["8"]["1"], [0.25 * math.sqrt(2), 0.0])

    async def test_all_six_channels_unchanged_by_legacy_terminal_fields(self):
        params = params_for("ext-differential", phase="ABC")
        expected, _ = await self.make_api(params)
        del params["payload"]["connectionSettings"]
        default, _ = await self.make_api(params)
        shot = expected._prepare_ratio_point(0.5, 0.5).fault_statics
        self.assertEqual(shot, default._prepare_ratio_point(0.5, 0.5).fault_statics)
        self.assertTrue(all(shot[str(n)]["1"][0] > 0 for n in range(6, 12)))

    async def test_harmonic_layers_and_zero_wait_use_the_same_three_slots(self):
        for correction, side, project in product(
            ("y-side", "delta-side", "none"), ("i1", "i2"),
            ("harmonic-fixed", "harmonic-search"),
        ):
            with self.subTest(correction=correction, side=side, project=project):
                config = dict(correction=correction, phase="B", project=project, apply_side=side)
                three, _ = await self.make_api(params_for(**config))
                six, _ = await self.make_api(params_for("ext-differential", **config))
                wires = THREE_WIRES[correction]["B"]
                self.compare_projected(three._prepare_harmonic_point(20, 0.5),
                                       six._prepare_harmonic_point(20, 0.5), wires, ("1", "2"))
                self.compare_projected(three._build_idle_statics(), six._build_idle_statics(),
                                       wires, ("1", "2"))
                self.assertTrue(all(all(v == [0.0, 0.0] for v in three._build_idle_statics()[ch].values())
                                    for ch in THREE_CHANNELS))

    async def test_zero_sequence_only_stops_normally_in_3i_but_not_6i(self):
        _, ctrl = await self.make_api(params_for(correction="none", zero=True), rejected=True)
        ctrl.stopTest.assert_called_once_with()
        six, _ = await self.make_api(params_for("ext-differential", correction="none", zero=True))
        point = six._prepare_ratio_point(0.5, 0.5).fault_statics
        self.assertEqual([ch for ch in map(str, range(6, 12)) if point[ch]["1"][0]],
                         ["6", "7", "9", "10"])

    async def test_unsafe_3i_configurations_cannot_create_nodes(self):
        for config, changes, message in (
            ({"phase": "AB"}, {}, "requires testPhase A, B or C"),
            ({}, {"protectionSettings": {"vectorGroupLowSideClock": 1}}, "only for Yd11"),
            ({}, {"testParams": {"loadCurrent": 0.25}}, "without prefault load"),
            ({}, {"testParams": {"diffMode": 2}}, "requires steady-state"),
            ({}, {"connectionSettings": {"type": "unknown"}}, "unsupported connection type"),
        ):
            with self.subTest(changes=changes, config=config):
                params = params_for(**config)
                for name, fields in changes.items():
                    params["payload"][name].update(fields)
                _, ctrl = await self.make_api(params, rejected=True)
                ctrl.stopTest.assert_called_once()
                self.assertIn(message, ctrl.stopTest.call_args.args[0])

    async def test_six_current_prefault_and_increment_are_not_restricted(self):
        params = params_for("ext-differential")
        params["payload"]["testParams"].update(diffMode=2, loadCurrent=0.25)
        api, _ = await self.make_api(params)
        point = api._prepare_ratio_point(0.5, 0.5)
        self.assertTrue(all(point.prefault_statics[str(n)]["1"][0] > 0 for n in range(6, 12)))
        self.assertTrue(all(point.fault_statics[str(n)]["1"][0] > 0 for n in range(6, 12)))

    async def test_nonzero_unwired_phasor_is_not_silently_dropped(self):
        api, _ = await self.make_api(params_for(project="harmonic-fixed"))
        zero = (0j, 0j, 0j)
        with self.assertRaisesRegex(DifferentialMathError, "high-B at layer 1"):
            api._build_current_statics((0j, 1 + 0j, 0j), zero)
        with self.assertRaisesRegex(DifferentialMathError, "low-B at layer 2"):
            api._build_current_statics(zero, zero, zero, (0j, 1 + 0j, 0j))


class DifferentialEngineTests(unittest.IsolatedAsyncioTestCase):
    async def make_engine(self):
        packets = asyncio.Queue()
        updates = asyncio.Queue()
        registers = {}
        loop = asyncio.get_running_loop()

        def timestamp():
            return int(time.perf_counter() * 1_000_000) & 0xffffffff

        def send(frame):
            if len(frame) == 14:
                _, cmd, layer, mask, amp, phase = struct.unpack(">BBBHII", frame[:-1])
                if cmd == HWCodec.DDS_WR_SHADOW and layer == 0:
                    for ch in HWConfig.I_CHANNELS:
                        if mask & (1 << ch):
                            registers[ch] = (amp, phase)
            loop.call_soon(engine.HandleHwFeedback, timestamp(), HWCodec.ACK_SUCCESS)
            if frame == HWCodec.FRAME_SYS_START:
                loop.call_soon(engine.HandleHwFeedback, timestamp(), 0x1ff)

        async def on_event(event):
            await ctrl.onEvent(event)
            if event[0] == 0:
                updates.put_nowait((event[1], registers.copy()))

        async def ws_send(packet):
            packets.put_nowait(packet)

        engine = USEEngine(Mock(SendBytes=send), None)
        bridge = EngineBridge(loop, loop, on_event)
        bridge.bind(engine)
        protect = Mock()
        ctrl = EngineCtrl(bridge, protect, ws_send)
        bridge.start()
        initial = await asyncio.wait_for(packets.get(), 2)
        self.assertEqual(initial["type"], "stop")
        return ctrl, protect, packets, updates, engine, timestamp

    async def test_register_output_trip_and_idle_on_first_three_current_channels(self):
        ctrl, protect, packets, updates, engine, timestamp = await self.make_engine()
        await ctrl.HandleCommand({
            "cmd": "start", "module": "differential_test", "params": params_for()
        })
        currents = [HWConfig.MapChannel(i) for i in range(6, 9)]
        async with asyncio.timeout(3):
            while True:
                node, registers = await updates.get()
                if node == 2:
                    self.assertEqual(set(registers), set(currents))
                    expected = [(0.75 * math.sqrt(6), 0.0),
                                (0.25 * math.sqrt(2), 180.0), (0.25 * math.sqrt(2), 0.0)]
                    for ch, values in zip(currents, expected):
                        peak, phase = calib.RegToPhys(ch, 1, *registers[ch], rounded=False)
                        self.assertAlmostEqual(peak, values[0], places=6)
                        self.assertAlmostEqual(phase, values[1], places=4)
                    engine.HandleHwFeedback(timestamp(), 0x1fe)
                if node == 3:
                    self.assertEqual(set(registers), set(currents))
                    self.assertTrue(all(registers[ch][0] == 0 for ch in currents))
                    break
            seen = []
            while True:
                packet = await packets.get()
                seen.append(packet)
                if packet["type"] == "stop":
                    break
        self.assertNotIn("error", [p["type"] for p in seen])
        reports = [p["data"] for p in seen if p["type"] == "report"]
        self.assertEqual(reports, [{"points": [
            {"id": 7, "x": 0.5, "y": 0.5, "i1": 0.75, "i2": 0.25}
        ]}])
        protect.SetAmplifierEnable.assert_called_with(False)

    async def test_zero_sequence_only_has_stop_but_no_test_nodes_or_report(self):
        ctrl, protect, packets, updates, _, _ = await self.make_engine()
        await ctrl.HandleCommand({
            "cmd": "start", "module": "differential_test",
            "params": params_for(correction="none", zero=True),
        })
        seen = []
        async with asyncio.timeout(3):
            while True:
                packet = await packets.get()
                seen.append(packet["type"])
                if packet["type"] == "stop":
                    break
        self.assertNotIn("error", seen)
        self.assertNotIn("report", seen)
        self.assertTrue(all(updates.get_nowait()[0] in (0, 0xffff)
                            for _ in range(updates.qsize())))
        self.assertIsNone(ctrl.activeApi)
        protect.SetAmplifierEnable.assert_called_with(False)

    async def test_boundary_search_keeps_fixed_roles_when_low_side_passes_through_zero(self):
        ctrl, _, packets, updates, engine, timestamp = await self.make_engine()
        params = params_for(project="ratio-search")
        params["payload"]["projectSettings"]["ratio"].update(
            precision=0.05, points=[{"id": 8, "x": 0.5, "y": [0.5, 1.5]}],
        )
        await ctrl.HandleCommand({"cmd": "start", "module": "differential_test", "params": params})
        test_currents = [HWConfig.MapChannel(i) for i in range(6, 9)]
        first_shots = []
        async with asyncio.timeout(5):
            while True:
                node, registers = await updates.get()
                if node == 2:
                    self.assertEqual(set(registers), set(test_currents))
                    outputs = [calib.RegToPhys(ch, 1, *registers[ch], rounded=False)
                               for ch in test_currents]
                    first_shots.append(outputs)
                    # With K=2 and Ir=.5, high A RMS = sqrt(3)*(1+Id)/2.
                    # Choose a threshold at Id=.75 in the simulated relay.
                    if outputs[0][0] >= 0.875 * math.sqrt(6) - 1e-7:
                        engine.HandleHwFeedback(timestamp(), 0x1fe)
                elif node == 3:
                    engine.HandleHwFeedback(timestamp(), 0x1ff)
                elif node == 0xffff and first_shots:
                    break
        seen = []
        async with asyncio.timeout(2):
            while True:
                packet = await packets.get()
                seen.append(packet)
                if packet["type"] == "stop":
                    break
        self.assertNotIn("error", [p["type"] for p in seen])
        # The binary search visits 0.5, 1.5 and 1.0 first; the low-side
        # pair reverses polarity, then vanishes, without moving high A.
        self.assertEqual(first_shots[0][1][1], 180.0)
        self.assertEqual(first_shots[1][1][1], 0.0)
        self.assertEqual([shot[0] for shot in first_shots[2][1:]], [0.0, 0.0])
        reports = [p["data"]["points"][0] for p in seen if p["type"] == "report"]
        self.assertEqual(len(reports), 1)
        point = reports[0]
        self.assertEqual((point["id"], point["x"]), (8, 0.5))
        self.assertAlmostEqual(point["y"], 0.75, delta=0.05)
