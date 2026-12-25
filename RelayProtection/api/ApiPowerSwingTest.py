"""Power swing and superimposed fault experiment."""
from api.BaseApi import ApiNodeData, BaseApi
from calc.calculation_engine import pack_channels
from calc.power_swing import PHASES, SwingModel
from calc.power_swing_protocol import integer, output_actions, parse_payload
from logic.FPGACodec import HWConfig

PRE, SWING, FAULT, OPEN, CLOSED, DONE, CLOSING = range(1, 8)
STOP = 0xFFFF
CHANNELS = ("0", "1", "2", "6", "7", "8")
ROLES = {"tripA", "tripB", "tripC", "tripABC", "reclose", "block"}


def elapsed(timestamp, origin):
    if origin is None:
        return None
    delta = (timestamp - origin) & 0xFFFFFFFF
    return delta / 1000 if delta < 0x80000000 else None


class ApiPowerSwingTest(BaseApi):
    MODULE_KEY = "power_swing_test"

    @staticmethod
    def hardware_debounce_ms(value):
        requested = integer(value)
        if requested > 60000:
            raise ValueError("开入防抖时间允许 0–60000 ms")
        return min(requested, int(HWConfig.MAX_DBNC))

    def _onSetup(self, params):
        self.started = False
        payload = params["payload"]
        self.reclose_test = payload.get("ctrl", {}).get("recloseTest", False)
        if type(self.reclose_test) is not bool or (self.reclose_test and not payload.get("fault")):
            raise ValueError("重合闸测试须启用故障并传入布尔开关")
        self.frontend = "motion" in payload["swing"] or "ratio" in payload["model"]
        self.manual = None
        self.outputs = None
        if self.frontend:
            self.hardware_debounce_ms(params["debounce"])
            config = payload["do"]
            payload, self.manual = parse_payload(payload)
            self.outputs = output_actions(config, payload.get("fault"))
        swing = payload["swing"]
        pre = payload["pre"]
        fault = payload.get("fault")
        breaker = payload.get("breaker", {})
        self.frequency = payload.get("frequencyHz", 50)
        if not 0 < self.frequency <= HWConfig.MAX_FREQ:
            raise ValueError("Invalid frequencyHz")
        self.step = integer(swing.get("stepMs", 1), 1)
        self.period = integer(swing["periodMs"], 1)
        self.cycles = integer(swing["cycles"], 1)
        self.model = SwingModel(payload["model"], swing, fault)
        if self.period % self.step or self.period <= self.step:
            raise ValueError("Swing period must align with stepMs")
        duration = self.period * self.cycles
        self.at = duration
        limit = 0
        if fault is not None:
            self.at = integer(fault["atMs"])
            limit = integer(fault["timeoutMs"], 1)
            if self.at >= duration or self.at % self.step or limit % self.step:
                raise ValueError("Invalid fault timing")
        self.trip_delay = integer(breaker.get("tripMs", 0))
        self.close_delay = integer(breaker.get("closeMs", 0))
        self.open_ms = integer(breaker.get("openMs", 1000), 1)
        self.close_ms = integer(breaker.get("holdMs", 100), 1)
        pre_ms = integer(pre["durationMs"])
        if self.at + limit + pre_ms + self.open_ms + self.close_ms + self.close_delay >= 2147483:
            raise ValueError("Experiment exceeds timestamp range")
        if (self.at + limit) // self.step > 100000:
            raise ValueError("Too many sweep samples")
        self.inputs = {}
        for item in payload.get("inputs", []):
            bit = integer(item["bit"])
            if bit > 7 or bit in self.inputs or item["role"] not in ROLES:
                raise ValueError("Invalid input assignment")
            if integer(item["activeLevel"]) > 1:
                raise ValueError("Invalid activeLevel")
            self.inputs[bit] = item

        self.events = []
        self.has_fault = fault is not None
        self.times = dict(id=1, tripA=None, tripB=None, tripC=None, reclose=None, postAccel=None)
        self.open_mask = 0
        self.swing_ts = self.fault_ts = self.trip_ts = None
        self.node = None
        self.stages = {}
        self.finishing = False
        self.time_base = None
        self.second_trip = dict(tripA=None, tripB=None, tripC=None)
        self.reason = "stopped"
        self.progress = 0
        self.statics = {str(k): v for k, v in params.get("statics", {}).items()}
        if any(key not in {str(i) for i in range(12)} for key in self.statics):
            raise ValueError("Invalid static channel")
        nodes = {DONE: ApiNodeData(mode=1, base={})}
        first = SWING if self.at else FAULT
        if pre["mode"] not in ("auto", "manual"):
            raise ValueError("Invalid pre mode")
        if pre_ms:
            initial = self._physical(*self.model.sample(0))
            if self.manual is not None:
                initial = self._physical(*self.manual)
            elif pre["mode"] == "manual":
                if not all(ch in self.statics for ch in CHANNELS):
                    raise ValueError("Missing manual pre-state")
                initial = self.statics
            nodes[PRE] = self._static(initial, pre_ms, first)
            first = PRE
        if self.at:
            nodes[SWING] = self._sweep(0, self.at, FAULT if limit else DONE)
        if limit:
            nodes[FAULT] = self._sweep(self.at, limit, DONE, faulted=True)
        if self.reclose_test:
            nodes[OPEN] = self._open_node(7)
            nodes[CLOSED] = self._static(self._physical(*self.model.sample(0)), self.close_ms, DONE)
            if self.close_delay:
                nodes[CLOSING] = ApiNodeData(mode=1, base={}, timeoutMs=self.close_delay, timeoutId=CLOSED)
        if self.outputs:
            initial_do, pulse = self.outputs
            nodes[first].doActions = [initial_do]
            if pulse:
                nodes[FAULT].doActions = (nodes[FAULT].doActions or []) + pulse
            elif self.reclose_test:
                nodes[CLOSED].doActions = [initial_do]
        self.di = self.ctrl.di
        self.initial_di = self.di
        if self.ctrl.upsertNodes(nodes):
            self.started = self.ctrl.trigNode(first)

    def _open_node(self, mask):
        voltages, currents = self.model.sample(0)
        for index, phase in enumerate(PHASES):
            voltages[index] = self.model.en * phase
            if mask & (1 << index):
                currents[index] = 0j
                if not self.model.bus_pt:
                    voltages[index] = 0j
        node = self._static(self._physical(voltages, currents), self.open_ms, DONE)
        if self.outputs and self.outputs[1] is None:
            node.doActions = [self.outputs[0] ^ 255]
        return node

    def _physical(self, voltages, currents):
        packed = pack_channels(voltages, currents, f=self.frequency)
        state = self.statics.copy()
        for ch in CHANNELS:
            state[ch] = {"0": [0, self.frequency], "1": packed[ch]["1"]}
        return state

    def _static(self, state, duration, target):
        return ApiNodeData(mode=1, base=self.physDictToReg(state),
                           timeoutMs=duration, timeoutId=target)

    def _sweep(self, start, duration, target, faulted=False):
        origin = self._physical(*self.model.sample(start, faulted))
        if duration == self.step:
            return self._static(origin, duration, target)
        base = self.physDictToReg(origin)
        steps = []
        previous = {}
        phases = {ch: origin[ch]["1"][1] for ch in CHANNELS}
        # Quantize cumulative offsets before differencing to avoid rounding drift.
        for ms in range(start + self.step, start + duration, self.step):
            state = self._physical(*self.model.sample(ms, faulted))
            offsets = {}
            for ch in CHANNELS:
                amp, phase = state[ch]["1"]
                limit = HWConfig.MAX_VOLTAGE if int(ch) < 6 else HWConfig.MAX_CURRENT
                if not 0 <= amp * self._calibrationSnapshot.factorsAc[HWConfig.MapChannel(int(ch))] <= limit:
                    raise ValueError(f"通道 {ch} 在 {ms} ms 超出峰值量程 {limit}")
                initial_amp, initial_phase = origin[ch]["1"]
                if amp > 1e-9:
                    phases[ch] = phase
                offsets[ch] = {1: [amp - initial_amp, phases[ch] - initial_phase]}
            cumulative = self.physDictToReg(offsets, is_delta=True)
            delta = {}
            for channel, layers in cumulative.items():
                old = previous.get(channel, (0, 0))
                delta[channel] = {1: [(a - b) & 0xFFFFFFFF for a, b in zip(layers[1], old)]}
                previous[channel] = layers[1]
            steps.append(delta)
        return ApiNodeData(mode=2, interval=self.step, steps=steps, base=base, countOverId=target)

    def onUpdate(self, nodeId, tick, hw_ts):
        if not getattr(self, "started", False):
            return
        if self.finishing:
            return
        if tick == 0:
            self.stages[nodeId] = hw_ts
        if nodeId == DONE:
            self.finishing = True
            if self.node == FAULT:
                self.progress += self.step
            self.reason = {SWING: "completed", FAULT: "faultTimeout",
                           OPEN: "tripped", CLOSED: "reclosed"}[self.node]
            self.ctrl.trigNode(STOP)
        self.node = nodeId
        if nodeId in (SWING, FAULT):
            if self.swing_ts is None:
                self.swing_ts = hw_ts
            self.progress = tick * self.step
            if nodeId == FAULT:
                if self.fault_ts is None:
                    self.fault_ts = hw_ts
                self.progress += self.at
                self._check_trip(hw_ts)

    def _check_trip(self, timestamp):
        delay = elapsed(timestamp, self.trip_ts)
        if delay is not None and delay >= self.trip_delay:
            self.trip_ts = None
            if self.ctrl.upsertNodes({OPEN: self._open_node(self.open_mask)}):
                self.ctrl.trigNode(OPEN)

    def _finish_trip(self, base):
        self.time_base = base
        self.reason = "tripped"
        self.finishing = True
        self.ctrl.trigNode(STOP)

    def onDi(self, di, hw_ts):
        if not getattr(self, "started", False) or self.finishing:
            return
        changed = di ^ self.di
        self.di = di
        # Debounce compensation can move an edge back across a stage boundary.
        for stage, name in ((FAULT, "fault"), (SWING, "swing"), (PRE, "pre")):
            action_ms = elapsed(hw_ts, self.stages.get(stage))
            if action_ms is not None:
                break
        else:
            return

        phases = set()
        reclose = False
        for bit, item in self.inputs.items():
            if not changed & (1 << bit):
                continue
            role = item["role"]
            active = (di >> bit) & 1 == item["activeLevel"]
            if not self.frontend:
                self.events.append(dict(bit=bit, role=role, active=active, hwTs=hw_ts,
                                        swingMs=elapsed(hw_ts, self.swing_ts),
                                        faultMs=elapsed(hw_ts, self.fault_ts)))
            if not active:
                continue
            if role == "reclose":
                reclose = True
            elif role == "tripABC":
                phases.update("ABC")
            elif role.startswith("trip"):
                phases.add(role[-1])

        second = self.node == CLOSED and elapsed(hw_ts, self.stages.get(CLOSED)) is not None
        times = self.second_trip if second else self.times
        previous_mask = self.open_mask
        for phase in phases:
            key = "trip" + phase
            if times[key] is None:
                times[key] = round(action_ms, 3)
            self.open_mask |= 1 << "ABC".index(phase)

        if phases and (not self.reclose_test or stage != FAULT or second):
            self._finish_trip(name)
            return
        if self.node == FAULT and phases:
            if self.trip_ts is None:
                self.trip_ts = hw_ts
            self._check_trip(hw_ts)
        elif self.node == OPEN:
            if reclose and elapsed(hw_ts, self.stages[OPEN]) is not None and self.times["reclose"] is None:
                self.times["reclose"] = round(action_ms, 3)
                self.ctrl.trigNode(CLOSING if self.close_delay else CLOSED)
            elif previous_mask != self.open_mask and self.times["reclose"] is None:
                node = self._open_node(self.open_mask)
                node.doActions = None
                if self.ctrl.upsertNodes({OPEN: node}):
                    self.ctrl.trigNode(OPEN)

    def _onStop(self):
        if getattr(self, "started", False):
            self.started = False
            if self.frontend:
                base = self.time_base
                if base is None:
                    base = "fault" if self.fault_ts is not None else "swing" if self.swing_ts is not None else None
                self.times.update(reason=self.reason, timeBase=base, faultEnabled=self.has_fault,
                                  recloseTest=self.reclose_test)
                if self.reclose_test:
                    self.times["secondTrip"] = self.second_trip
                self.ctrl.sendReport(self.times)
                return
            completed = self.cycles if self.reason == "completed" else self.progress // self.period
            self.ctrl.sendReport(dict(reason=self.reason, cycles=completed, initialDi=self.initial_di,
                                      swingTs=self.swing_ts, faultTs=self.fault_ts, events=self.events, **self.times))
