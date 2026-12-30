import asyncio
import json
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from test_power_swing import SwingController
from api.ApiWaveformPlaybackTest import ApiWaveformPlaybackTest
from api.BaseApi import BaseApi
from calc.waveform_playback import sample_order
from logic.EngineCtrl import EngineCtrl
from logic.EngineBridge import EngineBridge
from logic.Calibration import calib


def request():
    doc = (ROOT / "docs/api/waveform_playback_frontend.md").read_text(encoding="utf-8")
    msg = json.loads(doc.split("```json")[1].split("```")[0])
    return msg


class PlaybackTests(unittest.TestCase):
    def dds_params(self):
        import math
        p = self.p
        p.update(playbackMode="dds", fundamental=50, hz=5000, n=1000, first=0,
                 limits=dict(limitU=130, limitA=40, limitDcU=175, limitDcA=20),
                 analog={"Ua": [1+5*math.sin(math.pi*i/50)+2*math.cos(math.pi*i/25)
                                for i in range(1000)]}, digital={}, repeats=[],
                 stopOnDi=dict(inputs=[0],logic=0))
        p["output"].update(mode="follow_abc", channels=[None]*8)
        p["trigger"].update(mode=1, waitMs=0)
        return p

    def test_dds_fit_and_trip(self):
        self.dds_params()
        self.start()
        self.assertLess(self.api.dds["peakError"]["Ua"], 1e-8)
        self.assertEqual(self.ctrl.nodes[2].deadlinesMs[-1], 200)
        self.api.onUpdate(2, 0, 200)
        self.api.onDi(self.api.di ^ 1, 1200)
        self.assertEqual(self.api.reason, "tripped")

    def test_prefault_first_cycle_and_zero(self):
        p = self.dds_params()
        p["analog"]["Ua"][100:] = [12.0]*900
        p["trigger"].update(simulate=True, mode=0)
        self.api.preflight(self.ctrl, p)
        first = self.api.plan[1].base[0]
        self.assertEqual(first[1][0], calib.PhysToReg(0, 1, 5, 0)[0])
        self.assertEqual(first[2][0], calib.PhysToReg(0, 2, 2, 90)[0])
        self.assertEqual(self.api.plan[2].preHz, 50)
        p["trigger"]["simulate"] = False
        self.api.preflight(self.ctrl, p)
        self.assertEqual(list(self.api.plan[1].base[0]), [0])
        self.assertIsNone(self.api.plan[2].preHz)

    def test_removed_whole_record_loop(self):
        p=self.dds_params()
        p["continuous"]=True
        with self.assertRaises(ValueError):
            self.api.preflight(self.ctrl,p)

    def test_trigger_contact_does_not_trip_before_play(self):
        p=self.dds_params()
        p.pop("stopOnDi")
        p["trigger"].update(mode=2,inputs=[0],logic=0)
        self.start()
        self.api.onDi(1,100)
        self.assertIsNone(self.api.reason)
        self.assertEqual(self.ctrl.engine.trigTarget,2)
        self.api.onUpdate(2,0,200)
        async def close_contact():
            self.api.onDi(9,220)
        asyncio.run(close_contact())
        self.assertIsNone(self.api.reason)
        self.api.onDi(11,300)
        self.assertEqual(self.api.reason,"tripped")

    def test_dds_timeslice_restored_on_cancel_and_failure(self):
        async def run():
            engine = self.ctrl.engine
            original = sys.getswitchinterval()
            for result in (asyncio.CancelledError, RuntimeError, None):
                async def segments():
                    self.assertLessEqual(sys.getswitchinterval(), .000401)
                    if result:
                        raise result()
                    return 65535
                with patch.object(engine, "_runDdsSegments", new=segments):
                    if result:
                        with self.assertRaises(result):
                            await engine.runDds()
                    else:
                        self.assertEqual(await engine.runDds(), 65535)
                self.assertAlmostEqual(sys.getswitchinterval(), original, places=6)
        asyncio.run(run())

    def test_dds_preload_grace(self):
        from logic.USEEngine import USENode
        async def run(extra):
            engine=self.ctrl.engine
            engine.nodeId=2
            engine._timeoutS=None
            engine.node=USENode(mode=2,baseFrame=[],stepFrames=[[b"data"]],deadlinesMs=[40,80])
            original=engine.flush
            async def slow(frames):
                if b"data" in frames:
                    import time
                    deadline=time.perf_counter()+.040+extra
                    while time.perf_counter()<deadline:
                        await asyncio.sleep(0)
                return await original(frames)
            with patch.object(engine,"flush",slow):
                await engine.runDds()
            return engine.errorReason
        self.assertIsNone(asyncio.run(run(.004)))
        self.assertIn("预装等待",asyncio.run(run(.050)))

    def test_dds_dispatch_jitter(self):
        from logic.USEEngine import DdsTiming
        timing = DdsTiming()
        for late in (.00258,.00389,.00726,.00888):
            self.assertTrue(timing.record(late,.019))
        self.assertFalse(timing.record(.0001,.018))
        self.assertTrue(timing.record(.009,-.008))
        self.assertEqual(timing.warnings,5)
        self.assertEqual(timing.late_preloads,1)

    def test_dds_limits_and_edges(self):
        p = self.dds_params()
        p["limits"]["limitU"] = 1
        with self.assertRaisesRegex(ValueError, "超限"):
            self.api.preflight(self.ctrl, p)
        p["limits"]["limitU"] = 130
        p["analog"]["Ua"][453:] = [15]*547
        self.api.preflight(self.ctrl, p)
        self.assertIn(453, self.api.edges)
        p["repeats"] = [{"from": 0, "to": 10, "count": 2}]
        with self.assertRaisesRegex(ValueError, "过短"):
            self.api.preflight(self.ctrl, p)

    def test_dds_preview_never_arms(self):
        from unittest.mock import AsyncMock
        ctrl = EngineCtrl.__new__(EngineCtrl)
        ctrl._wsSend = AsyncMock()
        ctrl._stopEvent = asyncio.Event()
        ctrl._stopEvent.set()
        ctrl.autoCal = Mock()
        ctrl.autoCal.is_running.return_value = False
        ctrl._hwProtect = Mock()
        ctrl.engine = Mock()
        msg = dict(cmd="dds_preview", module="waveform_playback", params=self.dds_params())
        asyncio.run(ctrl.HandleCommand(msg))
        self.assertEqual(ctrl._wsSend.await_args.args[0]["durationMs"], 200)
        self.assertFalse(ctrl._hwProtect.mock_calls)
        self.assertFalse(ctrl.engine.mock_calls)

    def test_dds_roundtrip(self):
        import os
        msg = dict(module="waveform_playback", cmd="start", params=self.dds_params())
        if demo := os.getenv("RELAY_DDS_DEMO"):
            msg = json.loads(Path(demo).read_text(encoding="utf8"))
        async def run():
            ctrl = EngineCtrl.__new__(EngineCtrl)
            ctrl.engine = self.ctrl.engine
            ctrl.engine._emit = ctrl.onEvent
            ctrl._hwProtect = Mock()
            ctrl.autoCal = Mock()
            ctrl.autoCal.is_running.return_value = False
            ctrl._startLock = asyncio.Lock()
            ctrl._stopEvent = asyncio.Event()
            ctrl.running = False
            ctrl.activeApi = ctrl.errorReason = None
            ctrl.di = ctrl.do = ctrl._lastTelemetryTs = 0
            ctrl._send = Mock()
            ctrl.engine.start()
            await asyncio.wait_for(ctrl._stopEvent.wait(), 2)
            await ctrl.HandleCommand(msg)
            if msg["params"]["trigger"]["mode"] == 0:
                async def wait_ready():
                    while ctrl.activeApi and ctrl.activeApi.stage != 1:
                        await asyncio.sleep(.002)
                await asyncio.wait_for(wait_ready(), 2)
                self.assertIsNotNone(ctrl.activeApi)
                await ctrl.HandleCommand(dict(module="waveform_playback",cmd="next_node"))
            await asyncio.wait_for(ctrl._stopEvent.wait(), 3)
            events = [call.args[0] for call in ctrl._send.call_args_list]
            self.assertEqual([e for e in events if e["type"]=="error"], [])
            report, = [e["data"] for e in events if e["type"]=="report"]
            self.assertEqual(report["reason"], "completed")
            self.assertEqual(report["played"], msg["params"]["n"])
            ctrl._hwProtect.SetAmplifierEnable.assert_called_with(False)
            if demo:
                print("DDS software test", report["played"], report["settings"]["dds"])
        asyncio.run(run())

    def setUp(self):
        self.p = request()["params"]
        self.ctrl = SwingController()
        self.ctrl.running = True
        self.ctrl.checkPlayback = Mock()
        self.api = BaseApi.create("waveform_playback")
        self.assertIsInstance(self.api, ApiWaveformPlaybackTest)

    def start(self):
        self.api.setup(self.ctrl, self.p)
        self.api.onUpdate(1, 0, 100)

    def test_sample_and_do_order(self):
        self.start()
        node = self.ctrl.nodes[2]
        self.assertEqual(node.doActions, [(10, 1), (20, 0), (30, 1), (40, 0)])
        reg = node.base[0][0][0]
        for index, step in enumerate([None] + node.steps):
            if step:
                reg = (reg + step[0][0][0]) & 0xffffffff
            self.assertEqual(reg, calib.PhysToReg(0, 0, [1, 2, 1, 2, 3][index], 50)[0])

    def test_sign_reversal_and_mapping(self):
        self.p["analog"] = {"Iz": [-40, 40, -40]}
        self.start()
        node = self.ctrl.nodes[2]
        self.assertEqual(set(node.base), {11})
        self.assertEqual((node.base[11][0][0] + node.steps[0][11][0][0]) & 0xffffffff,
                         calib.PhysToReg(11, 0, 40, 50)[0])

    def test_calibrated_overflow_before_upload(self):
        from types import SimpleNamespace
        from calc.waveform_playback import validate
        self.p["analog"] = {"Iz": [-59, 59, -59]}
        snapshot = SimpleNamespace(factorsDc=[-1.21]*16, biases=[0]*16)
        with self.assertRaisesRegex(ValueError, "calibrated peak"):
            validate(self.p, snapshot)

    def test_local_gateway_next_node(self):
        self.start()
        self.api.onWebCommand({"cmd":"next_node", "module":"waveform_playback"})
        self.assertEqual(self.ctrl.engine.trigTarget, 2)

    def test_two_ranges_and_budget(self):
        self.p["repeats"].append(dict(**{"from": 2}, to=3, count=3))
        self.assertEqual(sample_order(self.p), [0, 1, 0, 1, 2, 2, 2])
        self.p["repeats"][1]["count"] = 100000
        with self.assertRaises(ValueError):
            sample_order(self.p)

    def test_invalid_before_upload(self):
        for field, value in (("hz", 0), ("analog", {"Ua": [0, 201, 0]}),
                             ("analog", {"Ia": [0, float("nan"), 0]}),
                             ("digital", {})):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.api.setup(self.ctrl, dict(self.p, **{field: value}))
        self.assertFalse(self.ctrl.nodes)

    def test_shared_trigger_and_recording(self):
        self.p["trigger"].update(mode=2, inputs=[0])
        self.start()
        self.api.onDi(1, 200)
        self.assertEqual(self.ctrl.engine.trigTarget, 2)
        self.api.onUpdate(2, 0, 1000)
        self.api.onDi(0, 1100)
        self.assertTrue(self.ctrl.running)
        self.api.onDi(3, 3000)
        self.assertTrue(self.ctrl.running)
        self.api.cancelPlayback()
        self.api.onTerminal(4000)
        self.api.onStop()
        self.api.onStop()
        report, = self.ctrl.reports
        self.assertEqual(report["reason"], "stopped")
        self.assertEqual(report["events"][-1]["elapsedMs"], 1.8)
        self.assertIsNone(report["trip"])

    def test_report_uses_active_low_snapshot_after_trigger(self):
        self.ctrl.di = 0xff
        self.p["trigger"].update(mode=2, inputs=[0])
        self.start()
        self.api.onDi(0xfe, 300)
        self.api.onUpdate(2, 0, 1000)
        self.api.onDi(0xff, 1200)
        self.api.cancelPlayback()
        self.api.onStop()
        report, = self.ctrl.reports
        self.assertEqual(report["initialInputs"], [False] + [True] * 7)
        self.assertEqual(report["inputs"], [True] * 8)
        self.assertIsNone(report["events"][0]["elapsedMs"])

    def test_stopped_before_play_has_no_initial_inputs(self):
        self.start()
        self.api.cancelPlayback()
        self.api.onStop()
        self.assertIsNone(self.ctrl.reports[0]["initialInputs"])

    def test_selected_contact_flip_from_playback_entry(self):
        self.p["stopOnDi"] = dict(inputs=[0, 1, 2], logic=0)
        self.p["trigger"].update(mode=2, inputs=[0])
        self.start()
        self.api.onDi(1, 300)
        self.api.onUpdate(2, 0, 1000)
        self.api.onDi(9, 1500)
        self.assertTrue(self.ctrl.running)
        self.api.onDi(8, 3500)
        self.assertFalse(self.ctrl.running)
        self.api.onStop()
        report, = self.ctrl.reports
        self.assertEqual(report["reason"], "tripped")
        self.assertEqual(report["trip"]["changed"], 1)
        self.assertEqual(report["trip"]["ms"], 2.5)

    def test_and_requires_simultaneous_flips(self):
        self.p["stopOnDi"] = dict(inputs=[0, 1], logic=1)
        self.start()
        self.api.onUpdate(2, 0, 1000)
        self.api.onDi(1, 2000)
        self.api.onDi(2, 3000)
        self.assertTrue(self.ctrl.running)
        self.api.onDi(3, 4000)
        self.assertFalse(self.ctrl.running)
        self.assertEqual(self.api.trip["changed"], 3)

    def test_and_initial_closed_wrap(self):
        self.ctrl.di = 3
        self.start()
        self.api.onWebCommand({"cmd": "trigger"})
        self.api.onUpdate(2, 0, 0xffffff00)
        self.api.onDi(3, 0xffffff10)
        self.api.onDi(2, 0xffffff20)
        self.assertTrue(self.ctrl.running)
        self.api.onDi(3, 744)
        self.assertEqual(self.api.events[-1]["ms"], 1)

    def test_delay_flip_single_point(self):
        self.p.update(n=1, analog={"Ua": [0]}, digital={}, repeats=[])
        self.p["output"].update(mode="delay_flip", flipMs=1, holdMs=2)
        self.start()
        self.assertEqual(self.ctrl.nodes[2].timeoutMs, 10)
        self.assertEqual(self.ctrl.nodes[2].doActions, [(1, 255), (3, 0)])

    def test_manual_stop_and_source_metadata(self):
        self.p.update(file="fault.cfg", outputs=[dict(output="Ua", name="V1", unit="V",
                                                      side="S", scale=2)])
        self.start()
        self.assertEqual(self.ctrl.nodes[2].base[0][0], list(calib.PhysToReg(0, 0, 1, 50)))
        self.api.cancelPlayback()
        self.api.onTerminal(4000)
        self.api.onStop()
        report, = self.ctrl.reports
        self.assertEqual(report["reason"], "stopped")
        self.assertIsNone(report["durationMs"])
        self.assertEqual(report["outputs"], self.p["outputs"])
        self.assertEqual(report["file"], "fault.cfg")

    def test_zero_wait_and_di_does_not_stop(self):
        self.p["trigger"].update(mode=1, waitMs=0)
        self.p["output"].update(mode="delay_flip")
        self.p["digital"] = {}
        self.start()
        self.assertEqual(self.ctrl.engine.trigTarget, 2)
        self.api.onUpdate(2, 0, 200)
        self.api.onDi(1, 250)
        self.assertIsNone(self.api.reason)
        self.assertFalse(self.api.pending)

    def test_follow_cancel(self):
        async def run():
            self.p["output"].update(mode="follow_abc", tripMs=50, closeMs=0)
            self.p.update(digital={} )
            self.ctrl.playbackDo = Mock()
            self.start()
            self.api.onUpdate(2, 0, 1000)
            self.api.onDi(1, 1100)
            self.api.onDi(9, 1200)
            await asyncio.sleep(.07)
            self.assertEqual(self.ctrl.playbackDo.call_count, 3)
            self.assertEqual(self.api.target, 7)
        asyncio.run(run())

    def test_real_engine(self):
        async def run():
            self.p["trigger"].update(mode=1, waitMs=5)
            await self.ctrl.start("waveform_playback", self.api, self.p)
            await asyncio.wait_for(self.ctrl.ready.wait(), 2)
            report, = self.ctrl.reports
            self.assertEqual(report["played"], 5)
            self.assertEqual(report["reason"], "completed")
        asyncio.run(run())

    def test_unverified_before_amp(self):
        async def run():
            ctrl = EngineCtrl.__new__(EngineCtrl)
            ctrl.autoCal = Mock()
            ctrl.autoCal.is_running.return_value = False
            ctrl._stopEvent = asyncio.Event()
            ctrl._stopEvent.set()
            ctrl._startLock = asyncio.Lock()
            ctrl.errorReason = None
            ctrl.setAmplifier = Mock()
            ctrl.engine = Mock()
            ctrl._send = Mock()
            with patch.object(Path, "is_file", return_value=False):
                await ctrl.startTest(request())
            ctrl.engine.manualTrig.assert_not_called()
            ctrl.setAmplifier.assert_called_once_with(False)
            self.assertIn("Unverified", ctrl._send.call_args_list[0].args[0]["msg"])
        asyncio.run(run())

    def test_controller_roundtrip(self):
        async def run():
            ctrl = EngineCtrl.__new__(EngineCtrl)
            ctrl.engine = self.ctrl.engine
            ctrl.engine._emit = ctrl.onEvent
            ctrl._hwProtect = Mock()
            ctrl.autoCal = Mock()
            ctrl.autoCal.is_running.return_value = False
            ctrl._startLock = asyncio.Lock()
            ctrl._stopEvent = asyncio.Event()
            ctrl.running = False
            ctrl.activeApi = ctrl.errorReason = None
            ctrl.di = ctrl.do = ctrl._lastTelemetryTs = 0
            ctrl._send = Mock()
            ctrl.engine.start()
            await asyncio.wait_for(ctrl._stopEvent.wait(), 2)
            msg = request()
            msg["params"]["trigger"].update(mode=1, waitMs=10)
            profile = '[{"hz":100,"mode":"digital_playback","maxChannels":1}]'
            with patch.object(Path, "is_file", return_value=True), patch.object(
                    Path, "read_text", return_value=profile):
                await ctrl.HandleCommand(msg)
            await asyncio.wait_for(ctrl._stopEvent.wait(), 2)
            report, = [call.args[0]["data"] for call in ctrl._send.call_args_list
                       if call.args[0]["type"] == "report"]
            self.assertEqual(report["reason"], "completed")
            self.assertEqual([ev["state"] for ev in report["events"]], [True, False] * 2)
            self.assertEqual(report["played"], 5)
            ctrl._hwProtect.SetAmplifierEnable.assert_called_with(False)
        asyncio.run(run())

    def test_threaded_bridge_manual_stop(self):
        async def run():
            hw_loop = asyncio.new_event_loop()
            thread = threading.Thread(target=hw_loop.run_forever)
            thread.start()
            try:
                ctrl = EngineCtrl.__new__(EngineCtrl)
                engine = self.ctrl.engine
                ctrl.engine = EngineBridge(hw_loop, asyncio.get_running_loop(), ctrl.onEvent)
                ctrl.engine.bind(engine)
                ctrl._hwProtect = Mock()
                ctrl.autoCal = Mock()
                ctrl.autoCal.is_running.return_value = False
                ctrl._startLock = asyncio.Lock()
                ctrl._stopEvent = asyncio.Event()
                ctrl.running = False
                ctrl.activeApi = ctrl.errorReason = None
                ctrl.di = ctrl.do = ctrl._lastTelemetryTs = 0
                ctrl._send = Mock()
                ctrl.engine.start()
                await asyncio.wait_for(ctrl._stopEvent.wait(), 2)
                msg = request()
                p = msg["params"]
                p["output"].update(mode="follow_abc", closeMs=0)
                p.update(digital={}, repeats=[{"from": 0, "to": 3, "count": 50}])
                ctrl.checkPlayback = Mock()
                await ctrl.HandleCommand(msg)

                async def until(condition):
                    while not condition():
                        await asyncio.sleep(.002)

                await asyncio.wait_for(until(lambda: ctrl.activeApi.stage == 1), 2)
                await ctrl.HandleCommand({"cmd": "trigger"})
                await asyncio.wait_for(until(lambda: ctrl.activeApi.played), 2)
                start = ctrl.activeApi.start_ts
                await ctrl.onEvent([1, 8, start + 100])
                await asyncio.wait_for(until(lambda: ctrl.do == 7), 1)
                await ctrl.onEvent([1, 9, start + 5000])
                self.assertTrue(ctrl.running)
                await ctrl.HandleCommand({"cmd": "stop"})
                await asyncio.wait_for(ctrl._stopEvent.wait(), 2)
                report, = [call.args[0]["data"] for call in ctrl._send.call_args_list
                           if call.args[0]["type"] == "report"]
                self.assertEqual(report["reason"], "stopped")
                self.assertEqual(next(ev["ms"] for ev in report["events"] if ev["signal"]=="DI1"), 5)
                self.assertLess(report["played"], report["total"])
                ctrl._hwProtect.SetAmplifierEnable.assert_called_with(False)
            finally:
                async def shutdown():
                    tasks = asyncio.all_tasks() - {asyncio.current_task()}
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(shutdown(), hw_loop))
                hw_loop.call_soon_threadsafe(hw_loop.stop)
                thread.join()
                hw_loop.close()
        asyncio.run(run())

