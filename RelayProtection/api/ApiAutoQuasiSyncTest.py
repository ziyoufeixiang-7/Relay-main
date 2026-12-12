"""Automatic synchronizer bench experiments."""
import asyncio
import math

from api.BaseApi import ApiNodeData, BaseApi
from logic.FPGACodec import HWConfig
from utils.SysLogger import GetLogger


PROJECT_FIELDS = {
    "action_voltage": "voltage",
    "action_frequency": "frequency",
    "action_angle": "angle",
}
PULSE_BITS = {"A": 1, "a": 16, "B": 2, "b": 32}
ADJUST_MASK = sum(PULSE_BITS.values())
CLOSE = 8
DI_OPEN = 0xFF
PAIR_CHANNELS = {
    ("Ua", "Ub"): ((0,), (1,)),
    ("Uab", "Ucx"): ((0, 1), (2, 3)),
    ("Uabc", "Uxyz"): ((0, 1, 2), (3, 4, 5)),
}
SQRT2 = math.sqrt(2)
MASK = 0xFFFFFFFF
PULSE_SAMPLE_COUNT = 3
AUTO_ADJUST_INTERVAL_MS = 20
AUTO_ADJUST_TELEMETRY_SECONDS = 0.1
PULSE_PROJECTS = {
    "voltage_pulse_width": ("B", "b"),
    "freq_pulse_width": ("A", "a"),
}
logger = GetLogger("ApiAutoQuasiSyncTest")


class _PulseCapture:
    """Keep every direction run, including interrupted and unfinished pulses."""

    def __init__(self, directions):
        self.directions = directions
        self.runs = []
        self.current = None
        self.pending = {}

    def record(self, changed, active, timestamp):
        for name in self.directions:
            bit = PULSE_BITS[name]
            if not changed & active & bit or name in self.pending:
                continue
            if self.current is None or self.current["direction"] != name:
                self.current = {
                    "direction": name, "startTimesUs": [],
                    "widthsMs": [], "periodsMs": [],
                }
                self.runs.append(self.current)
            run = self.current
            previous = run["startTimesUs"][-1] if run["startTimesUs"] else None
            period = ((timestamp - previous) & MASK) if previous is not None else None
            run["startTimesUs"].append(timestamp)
            self.pending[name] = (run, timestamp, period)

        # Opposite commands asserted simultaneously cannot form a continuous run.
        if all(active & PULSE_BITS[name] for name in self.directions):
            self.current = None

        for name in self.directions:
            bit = PULSE_BITS[name]
            if not changed & bit or active & bit or name not in self.pending:
                continue
            run, start, period = self.pending.pop(name)
            width = (timestamp - start) & MASK
            if not 0 < width < 0x80000000:
                self.current = None
                continue
            run["widthsMs"].append(width / 1000)
            if period is not None and 0 < period < 0x80000000:
                run["periodsMs"].append(period / 1000)
            if run is self.current and len(run["widthsMs"]) == PULSE_SAMPLE_COUNT:
                return True
        return False

    def report(self, complete):
        lines = []
        records = []
        for run in self.runs:
            pending = sum(value[0] is run for value in self.pending.values())
            record = {**run, "incompletePulseCount": pending}
            records.append(record)
            lines.append(f'{run["direction"]}: 已测 {len(run["widthsMs"])}/{PULSE_SAMPLE_COUNT} 个脉冲')
            widths = ", ".join(f"{value:.3f}" for value in run["widthsMs"]) or "—"
            periods = ", ".join(f"{value:.3f}" for value in run["periodsMs"]) or "—"
            lines.extend([f"脉宽 (ms) {widths}", f"周期 (ms) {periods}"])
            if pending:
                lines.append("有动作尚未返回")
        if not self.runs:
            lines.append(f"已测 0/{PULSE_SAMPLE_COUNT} 个脉冲")
        return {
            "result": "\n".join(lines),
            "sampleStatus": "complete" if complete else "incomplete",
            "assessment": "not_evaluated",
            "requiredPulseCount": PULSE_SAMPLE_COUNT,
            "pulseRuns": records,
        }


class _AutoAdjustment:
    """Integrate commands on an unwrapped hardware timeline."""

    def __init__(self, initial, rates):
        self.initial = dict(initial)
        # Like slip d/dt, keep rates per second and scale by elapsed time in seconds.
        self.rates_per_second = rates
        self.completed_change = {"voltage": 0.0, "frequency": 0.0}
        self.pending = {}
        self.pulses = []

    def record(self, changed, active, timestamp):
        for name, (field, rate_per_second) in self.rates_per_second.items():
            bit = PULSE_BITS[name]
            if not changed & bit:
                continue
            if active & bit:
                self.pending.setdefault(name, timestamp)
            elif name in self.pending:
                start = self.pending.pop(name)
                duration = timestamp - start
                if duration <= 0:
                    continue
                duration_ms = duration / 1000
                self.completed_change[field] += rate_per_second * (duration_ms / 1000.0)
                self.pulses.append({
                    "direction": name, "startTimestampUs": start & MASK,
                    "endTimestampUs": timestamp & MASK, "widthMs": duration_ms,
                    "complete": True,
                })

    def target_at(self, timestamp):
        target = dict(self.initial)
        for field, change in self.completed_change.items():
            target[field] += change
        for name, start in self.pending.items():
            duration = timestamp - start
            if duration >= 0:
                field, rate_per_second = self.rates_per_second[name]
                duration_ms = duration / 1000
                target[field] += rate_per_second * (duration_ms / 1000.0)
        return side(target)

    def records_at(self, timestamp):
        records = list(self.pulses)
        for name, start in self.pending.items():
            duration = timestamp - start
            if duration >= 0:
                records.append({
                    "direction": name, "startTimestampUs": start & MASK,
                    "endTimestampUs": None, "widthMs": duration / 1000,
                    "complete": False,
                })
        return records


def _unwrap_timestamp(raw, reference):
    """Pick the hardware timestamp nearest the current extended clock."""
    return reference + ((raw - reference + 0x80000000) & MASK) - 0x80000000


def _wrap_angle(angle):
    return (angle + 180) % 360 - 180


def _effective_frequency(frequency):
    return HWConfig.ConvertFreqToReg(frequency) / HWConfig.FREQ


def number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ValueError(f"expected a number in [{low}, {high}], got {value!r}")
    return float(value)


def side(raw):
    return {
        "voltage": number(raw["voltage"], 0, HWConfig.MAX_VOLTAGE / SQRT2),
        "frequency": number(raw["frequency"], 0.001, HWConfig.MAX_FREQ),
        "angle": number(raw["angle"], -360, 360),
    }


class ApiAutoQuasiSyncTest(BaseApi):
    MODULE_KEYS = ["auto_quasi_sync_test"]

    def __init__(self):
        super().__init__()
        self.task = None
        self.entry = None
        self.node = 0
        self.rows = []
        self.current = None
        self.armed = False
        self.baseline = DI_OPEN
        self._observed_di = None

    def _onSetup(self, params):
        self.events = asyncio.Queue(maxsize=1024)
        try:
            cfg = params["payload"]
            self.channels = PAIR_CHANNELS[cfg["systemConnection"], cfg["generatorConnection"]]
            self.system = side(cfg["systemSide"])
            self.system["angle"] += number(cfg["systemPhaseCompensation"], -360, 360)
            self.reset_seconds = number(cfg["doResetDelayMs"], 0, 60000) / 1000
            raw = params["testList"]
            if not isinstance(raw, list) or not 1 <= len(raw) <= 1000:
                raise ValueError("testList must contain 1–1000 items")
            items = [self._parse(item) for item in raw]
            if len({item[0] for item in items}) != len(items):
                raise ValueError("duplicate testList id")
            self.task = asyncio.create_task(self._run(items))
        except (TypeError, KeyError, ValueError) as exc:
            self.ctrl.stopTest(f"auto_quasi_sync_test: {exc}")

    def _parse(self, item):
        row = number(item["id"], 0, 2**53 - 1)
        if not row.is_integer():
            raise ValueError("testList id must be an integer")
        project = item["testProject"]
        gen = side(item["generatorSide"])
        mode = number(item["sys"]["mode"], 0, 1)
        field = PROJECT_FIELDS.get(project)
        if mode not in (0, 1) or (not field and mode != 1):
            raise ValueError("invalid project mode")
        values, hold, rates = [None], None, {}
        if project in ("action_angle", "lead_angle_time"):
            generator_frequency_reg = HWConfig.ConvertFreqToReg(gen["frequency"])
            system_frequency_reg = HWConfig.ConvertFreqToReg(self.system["frequency"])
            if project == "action_angle" and generator_frequency_reg != system_frequency_reg:
                raise ValueError("action_angle requires equal frequencies")
            if project == "lead_angle_time" and generator_frequency_reg == system_frequency_reg:
                raise ValueError("lead_angle_time requires hardware-resolvable nonzero slip")
        if field and mode == 1:
            start, end = item["changeRange"]
            start = number(start, -1e9, 1e9)
            end = number(end, -1e9, 1e9)
            step = abs(number(item["step"], -1e9, 1e9))
            if step < 1e-9:
                raise ValueError("scan step must be nonzero")
            count = math.ceil(abs(end - start) / step)
            if count > 10000:
                raise ValueError("too many scan steps")
            direction = 1 if end >= start else -1
            values = [start + direction * step * i for i in range(count)] + [end]
            for value in values:
                side({**gen, field: value})
            hold = number(item["sys"]["stepTime"], 1, 600000) / 1000
        elif project == "auto_adjust":
            hold = None
            freq_rate = number(item["dfDt"], 0, HWConfig.MAX_FREQ)
            volt_rate = number(item["dvDt"], 0, HWConfig.MAX_VOLTAGE)
            rates = {
                "A": ("frequency", freq_rate),
                "a": ("frequency", -freq_rate),
                "B": ("voltage", volt_rate),
                "b": ("voltage", -volt_rate),
            }
        elif not field and project not in ("lead_angle_time", "voltage_pulse_width", "freq_pulse_width"):
            raise ValueError(f"unknown project {project}")
        return int(row), project, gen, field, values, hold, rates

    def _wave(self, gen):
        output = {}
        for channels, signal in zip(self.channels, (self.system, gen)):
            offsets = {1: (0,), 2: (0, 180), 3: (0, -120, 120)}[len(channels)]
            amplitude = signal["voltage"] * SQRT2 / (2 if len(channels) == 2 else 1)
            for channel, offset in zip(channels, offsets):
                output[channel] = {0: [0, signal["frequency"]],
                                   1: [amplitude, (signal["angle"] + offset) % 360]}
        return self.physDictToReg(output)

    async def _output(self, gen, reset=False):
        self.node = self.node % 2 + 1
        self.entry = asyncio.get_running_loop().create_future()
        node = ApiNodeData(mode=1, base=self._wave(gen), doActions=[int(reset)])
        if not self.ctrl.upsertNodes({self.node: node}) or not self.ctrl.trigNode(self.node):
            raise RuntimeError("failed to start output node")
        timestamp = await asyncio.wait_for(self.entry, 5)
        if not reset and self.current[1] != "auto_adjust":
            self.ctrl._send({"type": "value_update", "id": self.current[0],
                             "generatorSide": dict(gen)})
        return timestamp

    async def _run(self, items):
        try:
            for self.current in items:
                row, project, gen, field, values, hold, rates = self.current
                self.armed = False
                await self._output(gen, reset=True)
                await asyncio.sleep(self.reset_seconds)
                while not self.events.empty():
                    self.events.get_nowait()
                baseline = self.ctrl.di
                if project in ("auto_adjust", "action_angle", "lead_angle_time"):
                    baseline = self._observed_di
                    if baseline is None:
                        baseline = self.ctrl.di or DI_OPEN
                if project == "auto_adjust":
                    logger.info("Automatic adjustment armed: DI=%02X, rates=%s", baseline, rates)
                self.baseline = self.previous_di = baseline
                self.armed = True
                self.measurement_details = {}
                result = await self._measure(project, gen, field, values, hold, rates)
                self.armed = False
                self.rows.append({"id": row, "result": result, **self.measurement_details})
                self.ctrl.sendReport({"rows": list(self.rows)})
            self.ctrl.stopTest()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ctrl.stopTest(f"auto_quasi_sync_test: {exc}")

    async def _measure(self, project, gen, field, values, hold, rates):
        if project in PULSE_PROJECTS:
            return await self._measure_pulses(project, gen)
        if project == "auto_adjust":
            return await self._measure_auto_adjust(gen, rates)
        clock = asyncio.get_running_loop()
        for index, point in enumerate(values):
            if point is not None:
                gen[field] = point
            start = await self._output(gen)
            deadline = None
            if index < len(values) - 1:
                deadline = clock.time() + hold
            while True:
                remaining = None if deadline is None else deadline - clock.time()
                if remaining is not None and remaining <= 0:
                    break
                try:
                    kind, data = await asyncio.wait_for(self.events.get(), remaining)
                except asyncio.TimeoutError:
                    break
                if kind == "manual":
                    if field and point is None:
                        gen[field] = data[field]
                        start = await self._output(gen)
                    continue
                changed, active, ts = data
                elapsed = (ts - start) & MASK
                if elapsed >= 0x80000000:
                    continue
                if changed & CLOSE:
                    if field:
                        self.measurement_details = {field: gen[field]}
                        if project == "action_angle":
                            difference = _wrap_angle(gen["angle"] - self.system["angle"])
                            self.measurement_details.update(
                                phaseDifference=difference, closeTimestampUs=ts & MASK,
                                generatorSide=dict(gen), systemSide=dict(self.system),
                            )
                            return f"动作角差 {difference:.3f} °"
                        return f"{gen[field]:.3f}"
                    slip = (
                        HWConfig.ConvertFreqToReg(gen["frequency"])
                        - HWConfig.ConvertFreqToReg(self.system["frequency"])
                    ) / HWConfig.FREQ
                    angle = (gen["angle"] - self.system["angle"] +
                             360 * slip * elapsed / 1e6 + 180) % 360 - 180
                    lead_angle = -math.copysign(1, slip) * angle
                    lead_ms = lead_angle / (360 * abs(slip)) * 1000
                    self.measurement_details = {
                        "leadAngle": lead_angle, "leadTimeMs": lead_ms,
                        "phaseDifference": angle, "slipHz": slip, "closeTimestampUs": ts & MASK,
                    }
                    return (f"导前角 {lead_angle:.3f} ° / 导前时间 {lead_ms:.3f} ms\n"
                            f"频差 {slip:.3f} Hz / 动作角差 {angle:.3f} °")
        return ""

    def _auto_adjust_snapshot(self, record, timestamp):
        applied_ts, applied, phase = record
        slip = applied["frequency"] - _effective_frequency(self.system["frequency"])
        phase = _wrap_angle(phase + 360 * slip * ((timestamp - applied_ts) / 1e6))
        return {**applied, "angle": _wrap_angle(self.system["angle"] + phase)}, phase

    def _auto_adjust_telemetry(self, record, timestamp):
        if self.current is None:
            return
        applied, angle = self._auto_adjust_snapshot(record, timestamp)
        self.ctrl._send({
            "type": "value_update", "id": self.current[0],
            "generatorSide": applied, "phaseDifference": angle,
        })

    def _auto_adjust_report(self, history, model, timestamp):
        # DI can arrive during an ACK wait. Use the last output effective at DI time.
        record = next(record for record in reversed(history) if record[0] <= timestamp)
        applied, angle = self._auto_adjust_snapshot(record, timestamp)
        system = {**self.system, "frequency": _effective_frequency(self.system["frequency"]),
                  "angle": _wrap_angle(self.system["angle"])}
        difference = {"voltage": applied["voltage"] - system["voltage"],
                      "frequency": applied["frequency"] - system["frequency"], "angle": angle}
        records = model.records_at(timestamp)
        summaries = []
        for name in PULSE_BITS:
            matching = [record for record in records if record["direction"] == name]
            if not matching:
                continue
            widths = [record["widthMs"] for record in matching if record["complete"]]
            active_widths = [record["widthMs"] for record in matching if not record["complete"]]
            summaries.append({
                "direction": name, "completedCount": len(widths),
                "meanWidthMs": math.fsum(widths) / len(widths) if widths else None,
                "minWidthMs": min(widths) if widths else None,
                "maxWidthMs": max(widths) if widths else None,
                "activeElapsedMs": active_widths,
            })
        self.measurement_details = {
            "closeCommandReceived": True,
            "closeTimestampUs": timestamp & MASK,
            "closingDifference": difference,
            "assessment": "not_evaluated",
            "adjustmentPulses": records,
            "adjustmentPulseSummary": summaries,
            "initialGeneratorSide": dict(model.initial),
            "systemSide": system,
            "generatorSide": applied,
            "phaseDifference": angle,
            "outputUpdateIntervalMs": AUTO_ADJUST_INTERVAL_MS,
        }
        lines = [
            f'ΔU {difference["voltage"]:.3f} V / Δf {difference["frequency"]:.3f} Hz / '
            f'Δφ {difference["angle"]:.3f} °',
            f'待并侧 {applied["voltage"]:.3f} V / {applied["frequency"]:.3f} Hz',
        ]
        for summary in summaries:
            stats = []
            if summary["completedCount"]:
                stats.append(f'{summary["completedCount"]} 次，平均脉宽 {summary["meanWidthMs"]:.3f} ms')
            stats.extend(f"接点仍闭合 {value:.3f} ms" for value in summary["activeElapsedMs"])
            lines.append(f'{summary["direction"]}: {" / ".join(stats)}')
        return "\n".join(lines)

    async def _measure_auto_adjust(self, gen, rates):
        loop = asyncio.get_running_loop()
        model = _AutoAdjustment(gen, rates)
        command_mask = sum(PULSE_BITS[name] for name in rates)
        initially_closed = ~self.baseline & command_mask
        timestamp = await self._output(gen)
        if timestamp < 0:
            raise RuntimeError("auto_adjust initial output not acknowledged")
        start_timestamp = timestamp
        last_event_ts = None
        model.record(initially_closed, initially_closed, start_timestamp)
        anchor_time = loop.time()
        # The initial output establishes the software phase reference. Keep DDS
        # offsets unchanged on subsequent updates to avoid adding phase twice.
        phase = _wrap_angle(gen["angle"] - self.system["angle"])
        history = [(timestamp, {**gen, "frequency": _effective_frequency(gen["frequency"])}, phase)]
        self._auto_adjust_telemetry(history[-1], timestamp)
        interval = AUTO_ADJUST_INTERVAL_MS / 1000
        next_update = anchor_time + interval
        next_telemetry = anchor_time + AUTO_ADJUST_TELEMETRY_SECONDS

        while True:
            wake_at = next_telemetry
            if model.pending:
                wake_at = min(wake_at, next_update)
            try:
                kind, data = self.events.get_nowait()
            except asyncio.QueueEmpty:
                wait = wake_at - loop.time()
                try:
                    if wait > 0:
                        kind, data = await asyncio.wait_for(self.events.get(), wait)
                    else:
                        kind, data = "timer", None
                except asyncio.TimeoutError:
                    kind, data = "timer", None
            now = loop.time()
            estimated_ts = timestamp + int((now - anchor_time) * 1e6)
            event_ts = estimated_ts
            update = bool(model.pending and now >= next_update)
            if kind == "di":
                changed, active, raw_ts = data
                event_ts = _unwrap_timestamp(raw_ts, estimated_ts)
                if last_event_ts is not None and event_ts < last_event_ts:
                    continue
                last_event_ts = event_ts
                # A contact can move while the first output is awaiting ACK.
                # Track its state, and accrue adjustment only after output starts.
                model.record(changed, active, max(event_ts, start_timestamp))
                if event_ts >= start_timestamp and changed & CLOSE:
                    return self._auto_adjust_report(history, model, event_ts)
                update = update or bool(changed & command_mask)
            if update:
                # Settle late returns at their measured duration. The applied output
                # stays on the configured DDS offset; the live angle is computed separately.
                target = model.target_at(max(event_ts, timestamp))
                if target != gen:
                    previous_update = history[-1]
                    gen.update(target)
                    raw_ts = await self._output(gen)
                    if raw_ts < 0:
                        raise RuntimeError("auto_adjust output not acknowledged")
                    anchor_after_ack = loop.time()
                    estimate = timestamp + int((anchor_after_ack - anchor_time) * 1e6)
                    applied_ts = _unwrap_timestamp(raw_ts, estimate)
                    if applied_ts < timestamp:
                        raise RuntimeError("auto_adjust output timestamp is out of order")
                    _, phase = self._auto_adjust_snapshot(previous_update, applied_ts)
                    applied = {**gen, "frequency": _effective_frequency(gen["frequency"])}
                    history.append((applied_ts, applied, phase))
                    timestamp, anchor_time = applied_ts, anchor_after_ack
                next_update = loop.time() + interval
            now = loop.time()
            if next_telemetry <= now:
                estimated_ts = timestamp + int((now - anchor_time) * 1e6)
                self._auto_adjust_telemetry(history[-1], estimated_ts)
                next_telemetry = now + AUTO_ADJUST_TELEMETRY_SECONDS

    async def _measure_pulses(self, project, gen):
        capture = _PulseCapture(PULSE_PROJECTS[project])
        start = await self._output(gen)
        complete = False
        while True:
            kind, data = await self.events.get()
            if kind != "di":
                continue
            changed, active, timestamp = data
            if ((timestamp - start) & MASK) >= 0x80000000:
                continue
            complete = capture.record(changed, active, timestamp)
            if complete or changed & CLOSE:
                break
        details = capture.report(complete)
        result = details.pop("result")
        self.measurement_details = details
        return result

    def onUpdate(self, nodeId, tick, hw_ts):
        if nodeId == self.node and tick == 0 and self.entry and not self.entry.done():
            self.entry.set_result(hw_ts)

    def _enqueue(self, event):
        try:
            self.events.put_nowait(event)
        except asyncio.QueueFull:
            self.ctrl.stopTest("auto_quasi_sync_test: input queue overflow")

    def onDi(self, di, hw_ts):
        self._observed_di = di
        if self.armed:
            changed = di ^ self.previous_di
            self.previous_di = di
            active = di ^ self.baseline
            if self.current and self.current[1] in ("auto_adjust", "action_angle", "lead_angle_time"):
                # Adjustment contacts integrate only while physically closed.
                # R completion is evaluated separately from its level.
                active = ~di & (ADJUST_MASK | CLOSE)
            if self.current and self.current[1] == "auto_adjust":
                logger.debug("Automatic adjustment DI: raw=%02X changed=%02X ts=%d", di, changed, hw_ts)
                changed &= ADJUST_MASK | CLOSE
                if not changed:
                    return
            self._enqueue(("di", (changed, active, hw_ts)))

    def onWebCommand(self, msg):
        if msg.get("cmd") != "update_static" or not self.armed or not self.current:
            return
        try:
            payload = msg["payload"]
            if (payload["id"] == self.current[0] and self.current[3]
                    and self.current[4] == [None]):
                self._enqueue(("manual", side(payload["generatorSide"])))
        except (KeyError, TypeError, ValueError):
            return

    def _onStop(self):
        self.armed = False
        if self.task:
            self.task.cancel()
