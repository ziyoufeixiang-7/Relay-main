"""Offline pulse acquisition and automatic queue regression checks."""
import asyncio
import copy
import math
import os
import sys
import unittest
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api.ApiAutoQuasiSyncTest import (
    ApiAutoQuasiSyncTest, CLOSE, DI_OPEN, MASK, PULSE_BITS, _AutoAdjustment, _PulseCapture,
    _effective_frequency, _unwrap_timestamp,
)
from logic.FPGACodec import HWConfig


def pulses(capture, name, count, start=1000000):
    complete = False
    for index in range(count):
        timestamp = (start + index * 1000000) & MASK
        capture.record(PULSE_BITS[name], PULSE_BITS[name], timestamp)
        complete = capture.record(PULSE_BITS[name], 0, (timestamp + 80000) & MASK)
    return complete


class PulseCaptureTests(unittest.TestCase):
    def test_all_directions_require_three_complete_pulses(self):
        for directions in (("B", "b"), ("A", "a")):
            for name in directions:
                with self.subTest(name=name):
                    capture = _PulseCapture(directions)
                    self.assertFalse(pulses(capture, name, 2))
                    bit = PULSE_BITS[name]
                    self.assertFalse(capture.record(bit, bit, 3000000))
                    self.assertEqual(len(capture.runs[0]["widthsMs"]), 2)
                    self.assertTrue(capture.record(bit, 0, 3080000))
                    report = capture.report(True)
                    self.assertEqual(report["pulseRuns"][0]["widthsMs"], [80.0] * 3)
                    self.assertEqual(report["pulseRuns"][0]["periodsMs"], [1000.0] * 2)
                    self.assertEqual(report["assessment"], "not_evaluated")

    def test_direction_changes_preserve_runs_and_reset_streak(self):
        capture = _PulseCapture(("B", "b"))
        self.assertFalse(pulses(capture, "B", 2))
        self.assertFalse(pulses(capture, "b", 1, 3000000))
        self.assertFalse(pulses(capture, "B", 2, 4000000))
        self.assertEqual([len(run["widthsMs"]) for run in capture.runs], [2, 1, 2])
        self.assertEqual([run["direction"] for run in capture.runs], ["B", "b", "B"])
        self.assertTrue(pulses(capture, "B", 1, 6000000))
        self.assertEqual(capture.runs[-1]["periodsMs"], [1000.0, 1000.0])

    def test_partial_capture_keeps_widths_and_period(self):
        capture = _PulseCapture(("A", "a"))
        pulses(capture, "A", 2)
        report = capture.report(False)
        self.assertEqual(report["sampleStatus"], "incomplete")
        self.assertIn("已测 2/3", report["result"])
        self.assertEqual(report["pulseRuns"][0]["periodsMs"], [1000.0])

    def test_active_contact_is_unfinished(self):
        capture = _PulseCapture(("B", "b"))
        capture.record(2, 2, 1000)
        report = capture.report(False)
        self.assertEqual(report["pulseRuns"][0]["widthsMs"], [])
        self.assertEqual(report["pulseRuns"][0]["incompletePulseCount"], 1)
        self.assertIn("有动作尚未返回", report["result"])

    def test_timestamp_wrap(self):
        capture = _PulseCapture(("A", "a"))
        self.assertTrue(pulses(capture, "A", 3, MASK - 50000))
        self.assertEqual(capture.runs[0]["widthsMs"], [80.0] * 3)
        self.assertEqual(capture.runs[0]["periodsMs"], [1000.0] * 2)

    def test_duplicate_active_event_and_unmatched_return(self):
        capture = _PulseCapture(("B", "b"))
        self.assertFalse(capture.record(2, 0, 500))
        capture.record(2, 2, 1000)
        capture.record(2, 2, 2000)
        capture.record(2, 0, 81000)
        capture.record(2, 0, 90000)
        self.assertEqual(capture.runs[0]["widthsMs"], [80.0])

    def test_opposing_overlap_cannot_complete_a_run(self):
        capture = _PulseCapture(("B", "b"))
        pulses(capture, "B", 2)
        capture.record(2, 2, 3000000)
        capture.record(32, 34, 3010000)
        self.assertFalse(capture.record(2, 32, 3080000))
        self.assertFalse(capture.record(32, 0, 3090000))
        self.assertFalse(pulses(capture, "B", 1, 4000000))

    def test_out_of_order_return_cannot_count(self):
        capture = _PulseCapture(("B", "b"))
        capture.record(2, 2, 2000)
        self.assertFalse(capture.record(2, 0, 1000))
        self.assertEqual(capture.runs[0]["widthsMs"], [])


class MeasurementTests(unittest.IsolatedAsyncioTestCase):
    def make_api(self):
        api = ApiAutoQuasiSyncTest()
        api.events = asyncio.Queue()
        api.measurement_details = {}
        api.current = None
        api._output = AsyncMock(return_value=1000000)
        return api

    async def test_r_preserves_existing_samples(self):
        api = self.make_api()
        for timestamp in (1000000, 2000000):
            api.events.put_nowait(("di", (2, 2, timestamp)))
            api.events.put_nowait(("di", (2, 0, timestamp + 80000)))
        api.events.put_nowait(("di", (CLOSE, 0, 2200000)))
        result = await api._measure_pulses("voltage_pulse_width", {})
        self.assertNotIn("合格", result)
        self.assertIn("已测 2/3", result)
        self.assertEqual(api.measurement_details["pulseRuns"][0]["widthsMs"], [80.0, 80.0])

    async def test_r_without_pulses_preserves_empty_sample(self):
        api = self.make_api()
        api.events.put_nowait(("di", (CLOSE, 0, 1100000)))
        result = await api._measure_pulses("freq_pulse_width", {})
        self.assertIn("已测 0/3", result)
        self.assertEqual(api.measurement_details["sampleStatus"], "incomplete")

    async def test_r_ends_pulse_sampling(self):
        api = self.make_api()
        api.events.put_nowait(("di", (CLOSE, CLOSE, 1000010)))
        result = await api._measure_pulses("freq_pulse_width", {})
        self.assertIn("已测 0/3", result)
        self.assertEqual(api.measurement_details["sampleStatus"], "incomplete")

    async def test_r_and_last_pulse_return_in_one_packet_keep_the_complete_pulse(self):
        api = self.make_api()
        for timestamp in (1000000, 2000000, 3000000):
            api.events.put_nowait(("di", (2, 2, timestamp)))
            changed = 2 | (CLOSE if timestamp == 3000000 else 0)
            api.events.put_nowait(("di", (changed, 0, timestamp + 80000)))
        await api._measure_pulses("voltage_pulse_width", {})
        self.assertEqual(api.measurement_details["sampleStatus"], "complete")
        self.assertEqual(api.measurement_details["pulseRuns"][0]["widthsMs"], [80.0] * 3)

    async def test_pulse_sampling_waits_without_a_fixed_timeout_and_r_opening_ends_it(self):
        api = self.make_api()
        task = asyncio.create_task(api._measure_pulses("freq_pulse_width", {}))
        try:
            await asyncio.sleep(0.025)
            self.assertFalse(task.done())
            api.events.put_nowait(("di", (CLOSE, 0, 1000010)))
            result = await asyncio.wait_for(task, 0.2)
            self.assertIn("已测 0/3", result)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_project_parameters_have_no_fixed_wait_limit(self):
        api = self.make_api()
        api.system = {"voltage": 100, "frequency": 50, "angle": 0}
        for project in ("action_voltage", "action_frequency", "action_angle", "lead_angle_time",
                        "voltage_pulse_width", "freq_pulse_width", "auto_adjust"):
            with self.subTest(project=project):
                item = {
                    "id": 1, "testProject": project,
                    "sys": {"mode": 0 if project.startswith("action_") else 1},
                    "generatorSide": {"voltage": 100, "frequency": 50 if project == "action_angle" else 49.9, "angle": 0},
                    "dvDt": 0.1, "dfDt": 0.1,
                }
                self.assertIsNone(api._parse(item)[5])

    async def test_auto_adjust_r_opening_completes_item(self):
        api = self.make_api()
        api.system = {"voltage": 100, "frequency": 50, "angle": 0}
        gen = {"voltage": 99, "frequency": 49.9, "angle": 0}
        api.events.put_nowait(("di", (CLOSE, 0, 1100000)))
        result = await asyncio.wait_for(api._measure_auto_adjust(gen, {}), 0.2)
        self.assertIn("ΔU", result)
        self.assertEqual(api.measurement_details["closeTimestampUs"], 1100000)

    async def test_close_auto_adjust_has_no_pulse_threshold_or_pass_claim(self):
        api = self.make_api()
        api.system = {"voltage": 100, "frequency": 50, "angle": 0}
        gen = {"voltage": 99, "frequency": 49.9, "angle": 10}
        api.events.put_nowait(("di", (CLOSE, CLOSE, 1100000)))
        result = await api._measure("auto_adjust", gen, None, [None], 1, {})
        self.assertIn("ΔU", result)
        self.assertEqual(api.measurement_details["assessment"], "not_evaluated")
        difference = api.measurement_details["closingDifference"]
        self.assertAlmostEqual(difference["voltage"], -1)
        slip = _effective_frequency(49.9) - _effective_frequency(50)
        self.assertAlmostEqual(difference["frequency"], slip)
        self.assertAlmostEqual(difference["angle"], 10 + 360 * slip * 0.1)

    async def test_auto_adjust_keeps_responding_beyond_three_pulses(self):
        api = self.make_api()
        api.system = {"voltage": 100, "frequency": 50, "angle": 0}
        gen = {"voltage": 90, "frequency": 49.9, "angle": 0}
        for index in range(4):
            ts = 1000000 + index * 100000
            api.events.put_nowait(("di", (2, 2, ts)))
            api.events.put_nowait(("di", (2, 0, ts + 80000)))
        api.events.put_nowait(("di", (CLOSE, CLOSE, 1500000)))
        result = await api._measure("auto_adjust", gen, None, [None], 1, {"B": ("voltage", 1)})
        self.assertAlmostEqual(gen["voltage"], 90.32)
        self.assertIn("ΔU", result)
        self.assertEqual(api._output.await_count, 5)

    async def test_r_after_one_or_two_pulses_ends_auto_adjust(self):
        for count in (1, 2):
            with self.subTest(count=count):
                api = self.make_api()
                api.system = {"voltage": 100, "frequency": 50, "angle": 0}
                gen = {"voltage": 90, "frequency": 49.9, "angle": 0}
                for index in range(count):
                    ts = 1000000 + index * 100000
                    api.events.put_nowait(("di", (2, 2, ts)))
                    api.events.put_nowait(("di", (2, 0, ts + 80000)))
                api.events.put_nowait(("di", (CLOSE, CLOSE, 1500000)))
                result = await api._measure_auto_adjust(gen, {"B": ("voltage", 1)})
                self.assertIn("ΔU", result)
                self.assertEqual(len(api.measurement_details["adjustmentPulses"]), count)
                self.assertTrue(api.measurement_details["closeCommandReceived"])

    async def test_active_pulse_changes_output_before_return_and_r_can_end_it(self):
        for name, field in (("B", "voltage"), ("A", "frequency")):
            with self.subTest(name=name):
                api = self.make_api()
                api.system = {"voltage": 100, "frequency": 50, "angle": 0}
                gen = {"voltage": 90, "frequency": 49, "angle": 0}
                loop = asyncio.get_running_loop()
                started = loop.time()
                outputs = []
                enough = asyncio.Event()

                async def output(signal):
                    ts = 1000000 + int((loop.time() - started) * 1e6)
                    outputs.append((ts, dict(signal)))
                    if len(outputs) == 1:
                        bit = PULSE_BITS[name]
                        api.events.put_nowait(("di", (bit, bit, ts)))
                    if len(outputs) >= 3:
                        enough.set()
                    return ts

                api._output = output
                task = asyncio.create_task(api._measure_auto_adjust(gen, {name: (field, 1)}))
                try:
                    await asyncio.wait_for(enough.wait(), 0.5)
                    self.assertGreater(outputs[-1][1][field], outputs[0][1][field])
                    self.assertFalse(task.done())
                    r_timestamp = 1000000 + int((loop.time() - started) * 1e6)
                    api.events.put_nowait(("di", (CLOSE, CLOSE | PULSE_BITS[name], r_timestamp)))
                    result = await asyncio.wait_for(task, 0.2)
                    self.assertIn("ΔU", result)
                    records = api.measurement_details["adjustmentPulses"]
                    self.assertEqual(len(records), 1)
                    self.assertFalse(records[0]["complete"])
                    self.assertGreater(records[0]["widthMs"], 0)
                    self.assertIn("接点仍闭合", result)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_r_report_uses_output_applied_at_command_time(self):
        api = self.make_api()
        api.system = {"voltage": 100, "frequency": 50, "angle": 0}
        before = {"voltage": 90, "frequency": _effective_frequency(49), "angle": 0}
        after = {"voltage": 91, "frequency": 49.1, "angle": 0}
        history = [(1000000, before, 0), (1200000, after, -72)]
        api._auto_adjust_report(history, _AutoAdjustment(before, {}), 1100000)
        slip = before["frequency"] - _effective_frequency(50)
        self.assertEqual(api.measurement_details["generatorSide"]["voltage"], before["voltage"])
        self.assertEqual(api.measurement_details["generatorSide"]["frequency"], before["frequency"])
        self.assertEqual(api.measurement_details["closingDifference"]["voltage"], -10)
        self.assertAlmostEqual(api.measurement_details["closingDifference"]["angle"], 360 * slip * 0.1)
        self.assertAlmostEqual(api.measurement_details["generatorSide"]["angle"], 360 * slip * 0.1)

    async def test_live_angle_changes_without_new_output_and_matches_report_snapshot(self):
        api = self.make_api()
        api.current = (7, "auto_adjust")
        api.system = {"voltage": 100, "frequency": 50, "angle": 15}
        gen = {"voltage": 90, "frequency": 51, "angle": 190}
        loop = asyncio.get_running_loop()
        start = loop.time()
        updates = []

        def send(update):
            updates.append(update)
            if len(updates) == 2:
                ts = 1000000 + int((loop.time() - start) * 1e6)
                api.events.put_nowait(("di", (CLOSE, CLOSE, ts)))

        api.ctrl = Mock()
        api.ctrl._send.side_effect = send
        await asyncio.wait_for(api._measure_auto_adjust(gen, {}), 0.5)
        api._output.assert_awaited_once()
        self.assertGreaterEqual(len(updates), 2)
        self.assertEqual(updates[0]["phaseDifference"], 175)
        self.assertLess(updates[1]["phaseDifference"], 0)
        self.assertEqual(updates[1]["id"], 7)
        details = api.measurement_details
        reported = details["generatorSide"]["angle"]
        self.assertAlmostEqual((reported - 15 + 180) % 360 - 180, details["phaseDifference"])
        self.assertEqual(gen["angle"], 190)

    async def test_r_during_frequency_update_latches_preceding_frequency_and_angle(self):
        api = self.make_api()
        api.system = {"voltage": 100, "frequency": 50, "angle": 10}
        gen = {"voltage": 90, "frequency": 49, "angle": 40}
        timestamps = iter((MASK - 150000, 0))

        async def output(_):
            return next(timestamps)

        api._output = AsyncMock(side_effect=output)
        bit = PULSE_BITS["A"]
        api.events.put_nowait(("di", (bit, bit, MASK - 100000)))
        api.events.put_nowait(("di", (bit, 0, MASK - 20000)))
        api.events.put_nowait(("di", (CLOSE, CLOSE, MASK - 10000)))
        await api._measure_auto_adjust(gen, {"A": ("frequency", 1)})
        details = api.measurement_details
        self.assertEqual(details["closeTimestampUs"], MASK - 10000)
        self.assertEqual(details["generatorSide"]["frequency"], _effective_frequency(49))
        self.assertAlmostEqual(details["phaseDifference"],
                               30 + 360 * (_effective_frequency(49) - _effective_frequency(50)) * 0.14)
        self.assertEqual(details["adjustmentPulses"][0]["widthMs"], 80)

    async def test_phase_is_continuous_when_stepping_frequency_to_same_frequency(self):
        api = self.make_api()
        api.system = {"voltage": 100, "frequency": 50, "angle": 15}
        gen = {"voltage": 100, "frequency": 49, "angle": 45}
        api._output = AsyncMock(side_effect=[1000000, 1500000])
        api.events.put_nowait(("di", (1, 1, 1000000)))
        api.events.put_nowait(("di", (1, 0, 1500000)))
        api.events.put_nowait(("di", (CLOSE, CLOSE, 2000000)))
        await api._measure_auto_adjust(gen, {"A": ("frequency", 2)})
        details = api.measurement_details
        self.assertEqual(details["closingDifference"]["frequency"], 0)
        self.assertAlmostEqual(details["phaseDifference"],
                               30 + 360 * (_effective_frequency(49) - _effective_frequency(50)) * 0.5)

    async def test_auto_adjust_ignores_legacy_timeout_parameter(self):
        api = self.make_api()
        item = {"id": 1, "testProject": "auto_adjust", "sys": {"mode": 1},
                "generatorSide": {"voltage": 90, "frequency": 49, "angle": 0},
                "dvDt": 0.1, "dfDt": 0.1}
        self.assertIsNone(api._parse(item)[5])
        item["sys"]["timeoutMs"] = 300000
        self.assertIsNone(api._parse(item)[5])

    async def test_summary_keeps_extremes_and_excludes_unfinished_pulse(self):
        api = self.make_api()
        api.system = {"voltage": 100, "frequency": 50, "angle": 0}
        initial = {"voltage": 90, "frequency": 49, "angle": 0}
        model = _AutoAdjustment(initial, {"B": ("voltage", 1)})
        for ts, width in ((1000000, 20000), (1100000, 20000), (1200000, 200000)):
            model.record(2, 2, ts)
            model.record(2, 0, ts + width)
        model.record(2, 2, 1500000)
        result = api._auto_adjust_report([(1000000, initial, 0)], model, 1550000)
        summary = api.measurement_details["adjustmentPulseSummary"][0]
        self.assertEqual(summary["completedCount"], 3)
        self.assertEqual(summary["meanWidthMs"], 80)
        self.assertEqual(summary["minWidthMs"], 20)
        self.assertEqual(summary["maxWidthMs"], 200)
        self.assertEqual(summary["activeElapsedMs"], [50])
        self.assertEqual(len(api.measurement_details["adjustmentPulses"]), 4)
        self.assertIn("B: 3 次，平均脉宽 80.000 ms / 接点仍闭合 50.000 ms", result)
        self.assertNotIn("最大", result)
        self.assertNotIn("最小", result)

    async def test_auto_adjust_in_allowed_region_still_waits_for_r_past_five_minutes(self):
        api = self.make_api()
        api.system = {"voltage": 100, "frequency": 50, "angle": 0}
        api.current = (7, "auto_adjust")
        api.ctrl = Mock()
        update = asyncio.Event()
        api.ctrl._send.side_effect = lambda _: update.set()
        task = asyncio.create_task(api._measure_auto_adjust(dict(api.system), {}))
        try:
            await asyncio.wait_for(update.wait(), 0.2)
            self.assertFalse(task.done())
            api.events.put_nowait(("di", (CLOSE, CLOSE, 302000000)))
            result = await asyncio.wait_for(task, 0.2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertIn("ΔU 0.000 V", result)
        self.assertEqual(api.measurement_details["closeTimestampUs"], 302000000)

    async def test_report_text_contains_data_without_closing_or_assessment_status(self):
        api = self.make_api()
        api.system = {"voltage": 100, "frequency": 50, "angle": 0}
        initial = {"voltage": 90, "frequency": 49, "angle": 0}
        result = api._auto_adjust_report(
            [(1000000, initial, 0)], _AutoAdjustment(initial, {}), 1100000,
        )
        self.assertTrue(result.startswith("ΔU -10.000 V"))
        self.assertEqual(result.splitlines()[1], "待并侧 90.000 V / 49.000 Hz")
        self.assertEqual(len(result.splitlines()), 2)
        for status in ("合闸", "合格", "超时"):
            self.assertNotIn(status, result)
        capture = _PulseCapture(("B", "b"))
        pulses(capture, "B", 2)
        for complete in (True, False):
            result = capture.report(complete)["result"]
            self.assertIn("脉宽 (ms)", result)
            self.assertNotIn("合格", result)
            self.assertNotIn("采样完成", result)

    async def test_dry_contact_dispatch_changes_only_the_mapped_axis_and_direction(self):
        for channel, bit, voltage_delta, frequency_delta in (
            ("A", 1, 0, 0.2), ("a", 16, 0, -0.2),
            ("B", 2, 0.4, 0), ("b", 32, -0.4, 0),
        ):
            with self.subTest(channel=channel):
                api = self.make_api()
                api.system = {"voltage": 100, "frequency": 50, "angle": 0}
                gen = {"voltage": 90, "frequency": 49, "angle": 0}
                item = {"id": 7, "testProject": "auto_adjust", "sys": {"mode": 1},
                        "generatorSide": gen, "dvDt": 4, "dfDt": 2}
                api.current = api._parse(item)
                api.ctrl = Mock()
                api.onUpdate(0, 0, 800000)
                api.onDi(DI_OPEN, 850000)
                api.baseline = api.previous_di = api._observed_di
                api.armed = True
                for unrelated in (4, 64, 128):
                    api.onDi(DI_OPEN ^ unrelated, 900000)
                    api.onDi(DI_OPEN, 920000)
                self.assertTrue(api.events.empty())
                api.onDi(DI_OPEN ^ bit, 1100000)
                api.onDi(DI_OPEN, 1200000)
                api.onDi(DI_OPEN ^ CLOSE, 1300000)
                api._output.side_effect = [1000000, 1250000]
                await asyncio.wait_for(api._measure_auto_adjust(gen, api.current[-1]), 0.2)
                self.assertAlmostEqual(gen["voltage"], 90 + voltage_delta)
                self.assertAlmostEqual(gen["frequency"], 49 + frequency_delta)
                self.assertEqual(api._output.await_count, 2)
                self.assertEqual(api.measurement_details["adjustmentPulseSummary"][0]["direction"], channel)
                self.assertEqual(api.measurement_details["adjustmentPulses"][0]["widthMs"], 100)

    async def test_contact_active_at_output_ack_integrates_only_the_in_test_duration(self):
        for already_closed in (True, False):
            with self.subTest(already_closed=already_closed):
                api = self.make_api()
                api.system = {"voltage": 100, "frequency": 50, "angle": 0}
                gen = {"voltage": 90, "frequency": 49, "angle": 0}
                api.ctrl = Mock()
                api.current = (7, "auto_adjust")
                bit = PULSE_BITS["b"]
                api.baseline = api.previous_di = DI_OPEN ^ (bit if already_closed else 0)
                api.armed = True
                if not already_closed:
                    api.onDi(DI_OPEN ^ bit, 950000)
                api.onDi(DI_OPEN, 1100000)
                api.onDi(DI_OPEN ^ CLOSE, 1200000)
                api._output.side_effect = [1000000, 1150000]
                await asyncio.wait_for(api._measure_auto_adjust(gen, {"b": ("voltage", -4)}), 0.2)
                self.assertAlmostEqual(gen["voltage"], 89.6)
                self.assertEqual(api.measurement_details["adjustmentPulses"][0]["widthMs"], 100)

    async def test_lead_angle_and_time_for_both_slip_directions_and_late_command(self):
        for frequency in (49.9, 50.1):
            for lead_angle in (3.6, -3.6):
                with self.subTest(frequency=frequency, lead_angle=lead_angle):
                    api = self.make_api()
                    api.system = {"voltage": 100, "frequency": 50, "angle": 0}
                    slip = (HWConfig.ConvertFreqToReg(frequency)
                            - HWConfig.ConvertFreqToReg(50)) / HWConfig.FREQ
                    phase_at_command = -math.copysign(1, slip) * lead_angle
                    gen = {"voltage": 100, "frequency": frequency,
                           "angle": phase_at_command - 360 * slip * 0.1}
                    api.events.put_nowait(("di", (CLOSE, CLOSE, 1100000)))
                    result = await api._measure("lead_angle_time", gen, None, [None], 1, {})
                    expected_ms = lead_angle / (360 * abs(slip)) * 1000
                    self.assertAlmostEqual(api.measurement_details["leadAngle"], lead_angle)
                    self.assertAlmostEqual(api.measurement_details["leadTimeMs"], expected_ms)
                    self.assertIn(f"导前角 {lead_angle:.3f} ° / 导前时间 {expected_ms:.3f} ms", result)
                    self.assertIn(f"频差 {slip:.3f} Hz", result)
                    self.assertLess(abs(api.measurement_details["leadTimeMs"]), 101)

    async def test_angle_action_reports_signed_scan_value(self):
        for angle in (-30, 30):
            api = self.make_api()
            api.system = {"voltage": 100, "frequency": 50, "angle": 10}
            gen = {"voltage": 100, "frequency": 50, "angle": 0}
            api.events.put_nowait(("di", (CLOSE, CLOSE, 1100000)))
            result = await api._measure("action_angle", gen, "angle", [angle], 1, {})
            self.assertEqual(result, f"动作角差 {angle - 10:.3f} °")
            self.assertEqual(api.measurement_details["angle"], angle)
            self.assertEqual(api.measurement_details["phaseDifference"], angle - 10)

    async def test_r_opening_ends_angle_and_lead_measurements(self):
        for project in ("action_angle", "lead_angle_time"):
            with self.subTest(project=project):
                api = self.make_api()
                api.armed = True
                api.current = (7, project)
                api.baseline = api.previous_di = DI_OPEN ^ CLOSE
                api.onDi(DI_OPEN, 1100000)
                api.system = {"voltage": 100, "frequency": 50, "angle": 0}
                gen = {"voltage": 100, "frequency": 50 if project == "action_angle" else 49.9, "angle": 5}
                field = "angle" if project == "action_angle" else None
                result = await api._measure(project, gen, field, [None], 1, {})
                self.assertTrue(result)
                self.assertIn("角", result)

    async def test_angle_waits_at_scan_end_or_manual_output_until_r(self):
        for values in ([20, 10], [None]):
            with self.subTest(values=values):
                api = self.make_api()
                api.system = {"voltage": 100, "frequency": 50, "angle": 0}
                gen = {"voltage": 100, "frequency": 50, "angle": 5}
                final_output = asyncio.Event()

                async def output(signal):
                    if signal["angle"] == (10 if values[0] is not None else 5):
                        final_output.set()
                    return 1000000

                api._output = AsyncMock(side_effect=output)
                task = asyncio.create_task(api._measure("action_angle", gen, "angle", values, 0.005, {}))
                try:
                    await asyncio.wait_for(final_output.wait(), 0.2)
                    await asyncio.sleep(0.025)
                    self.assertFalse(task.done())
                    api.events.put_nowait(("di", (CLOSE, 0, 1100000)))
                    result = await asyncio.wait_for(task, 0.2)
                    self.assertIn("动作角差", result)
                    self.assertEqual(api.measurement_details["closeTimestampUs"], 1100000)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_lead_timestamp_wrap(self):
        api = self.make_api()
        api.system = {"voltage": 100, "frequency": 50, "angle": 0}
        api._output = AsyncMock(return_value=MASK - 50000)
        slip = (HWConfig.ConvertFreqToReg(49.9) - HWConfig.ConvertFreqToReg(50)) / HWConfig.FREQ
        gen = {"voltage": 100, "frequency": 49.9, "angle": 3.6 - 360 * slip * 0.1}
        api.events.put_nowait(("di", (CLOSE, CLOSE, (MASK - 50000 + 100000) & MASK)))
        await api._measure("lead_angle_time", gen, None, [None], 1, {})
        self.assertAlmostEqual(api.measurement_details["leadAngle"], 3.6)

    async def test_lead_rejects_equal_and_unresolvable_frequency_difference(self):
        api = self.make_api()
        api.system = {"voltage": 100, "frequency": 50, "angle": 0}
        for frequency in (50, 50 + 1e-10):
            item = {"id": 1, "testProject": "lead_angle_time", "sys": {"mode": 1},
                    "generatorSide": {"voltage": 100, "frequency": frequency, "angle": 0}}
            with self.assertRaises(ValueError):
                api._parse(item)

    async def test_pulse_measurement_holds_output_when_commands_arrive(self):
        api = self.make_api()
        gen = {"voltage": 90, "frequency": 49.9, "angle": 0}
        original = dict(gen)
        for ts in (1000000, 2000000):
            api.events.put_nowait(("di", (2, 2, ts)))
            api.events.put_nowait(("di", (2, 0, ts + 80000)))
        api.events.put_nowait(("di", (CLOSE, 0, 2200000)))
        await api._measure_pulses("voltage_pulse_width", gen)
        self.assertEqual(gen, original)
        api._output.assert_awaited_once()

    async def test_queue_reports_each_item_and_stops_only_after_last(self):
        api = ApiAutoQuasiSyncTest()

        class Controller:
            di = 0

            def __init__(self):
                self.reports = []
                self.stops = []
                self.nodes = {}

            def upsertNodes(self, nodes):
                self.nodes.update(nodes)
                return True

            def trigNode(self, node_id):
                loop = asyncio.get_running_loop()
                loop.call_soon(api.onUpdate, node_id, 0, 1000000)
                if self.nodes[node_id].doActions == [0]:
                    name = "B" if api.current[0] == 1 else "a"
                    for index in range(3):
                        ts = 1000000 + index * 1000000
                        loop.call_soon(api.onDi, PULSE_BITS[name], ts)
                        loop.call_soon(api.onDi, 0, ts + 80000)
                return True

            def _send(self, data):
                pass

            def sendReport(self, data):
                self.reports.append(copy.deepcopy(data))
                if len(data["rows"]) == 1:
                    assert not self.stops

            def stopTest(self, reason=None):
                self.stops.append(reason)

        ctrl = Controller()
        api.physDictToReg = lambda value: value
        params = {
            "payload": {
                "systemConnection": "Ua", "generatorConnection": "Ub",
                "systemSide": {"voltage": 100, "frequency": 50, "angle": 0},
                "systemPhaseCompensation": 0, "doResetDelayMs": 0,
            },
            "testList": [
                {"id": index, "testProject": project, "sys": {"mode": 1},
                 "generatorSide": {"voltage": 90, "frequency": 49.9, "angle": 0}}
                for index, project in ((1, "voltage_pulse_width"), (2, "freq_pulse_width"))
            ],
        }
        api.setup(ctrl, params)
        await asyncio.wait_for(api.task, 1)
        self.assertEqual(ctrl.stops, [None])
        self.assertEqual([len(report["rows"]) for report in ctrl.reports], [1, 2])
        self.assertEqual([row["sampleStatus"] for row in ctrl.reports[-1]["rows"]],
                         ["complete", "complete"])


class RateConversionTests(unittest.TestCase):
    def test_one_hour_clock_extends_beyond_half_a_hardware_cycle(self):
        elapsed_us = 3600 * 1000000
        close = MASK - 100000 + elapsed_us
        self.assertEqual(_unwrap_timestamp(close & MASK, close + 20000), close)

    def test_opposed_commands_cancel_only_while_both_are_active(self):
        initial = {"voltage": 100, "frequency": 50, "angle": 0}
        model = _AutoAdjustment(initial, {"B": ("voltage", 1), "b": ("voltage", -1),
                                         "A": ("frequency", 1)})
        model.record(2, 2, 1000000)
        model.record(32 | 1, 32 | 2 | 1, 1100000)
        model.record(2, 32 | 1, 1200000)
        self.assertAlmostEqual(model.target_at(1200000)["voltage"], 100.1)
        self.assertAlmostEqual(model.target_at(1200000)["frequency"], 50.1)
        model.record(32 | 1, 0, 1300000)
        self.assertAlmostEqual(model.target_at(1300000)["voltage"], 100)
        self.assertAlmostEqual(model.target_at(1300000)["frequency"], 50.2)

    def test_voltage_and_frequency_rates_use_millisecond_duration_once(self):
        initial = {"voltage": 100, "frequency": 50, "angle": 0}
        for name, field, wire_rate, sign in (
            ("B", "voltage", 0.1, 1), ("b", "voltage", 0.1, -1),
            ("A", "frequency", 0.5, 1), ("a", "frequency", 0.5, -1),
        ):
            for duration_ms, duration_seconds in (
                (10, 0.01), (20, 0.02), (80, 0.08), (100, 0.1), (500, 0.5), (1000, 1.0),
            ):
                with self.subTest(name=name, duration_ms=duration_ms):
                    model = _AutoAdjustment(initial, {name: (field, wire_rate * sign)})
                    bit = PULSE_BITS[name]
                    model.record(bit, bit, 1000000)
                    timestamp = 1000000 + duration_ms * 1000
                    expected = initial[field] + sign * wire_rate * duration_seconds
                    self.assertAlmostEqual(model.target_at(timestamp)[field], expected)
                    model.record(bit, 0, timestamp)
                    self.assertAlmostEqual(model.target_at(timestamp)[field], expected)


if __name__ == "__main__":
    unittest.main()
