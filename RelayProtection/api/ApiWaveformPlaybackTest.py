"""Finite, original-rate COMTRADE playback. Input columns are secondary V/A."""
import asyncio

from api.BaseApi import ApiNodeData, BaseApi
from calc.waveform_playback import CHANNELS, mask, matches, output_actions, selection, validate

WAIT, PLAY, STOP = 1, 2, 0xFFFF


def elapsed(ts, origin):
    if origin is None or ts is None:
        return None
    us = (ts - origin) & 0xFFFFFFFF
    return us / 1000 if us < 0x80000000 else None


def bits(value):
    return [bool(value & (1 << bit)) for bit in range(8)]


class ApiWaveformPlaybackTest(BaseApi):
    MODULE_KEY = "waveform_playback"

    def preflight(self, ctrl, params, preview=None):
        self.ctrl = ctrl
        try:
            order = validate(params, self._calibrationSnapshot)
        except (KeyError, TypeError, OverflowError) as exc:
            raise ValueError(f"Invalid playback parameters: {exc}") from exc
        self.p = params
        self.total = len(order)
        self.output = params["output"]
        self.dds = None
        if params.get("playbackMode") == "dds":
            from calc.waveform_dds import fit
            states, self.edges, pre, self.dds = fit(params, order, preview)
        else:
            ctrl.checkPlayback(params["hz"], len(params["analog"]), self.output["mode"])
        self.trigger = params["trigger"]
        self.end = params.get("stopOnDi", {"inputs": [], "logic": 0})
        if self.dds:
            # Trip A/B/C are distinct from the close/reclose contact R.
            self.end = {"inputs": [0, 1, 2], "logic": 0}
        self.end_mask = selection(self.end, required=False)
        self.start_mask = selection(self.trigger, self.trigger["mode"] == 2)
        initial = mask(i for i, value in enumerate(self.output["initial"]) if value)
        self.target = initial
        zero = self.physDictToReg({i: {0: [0, 0 if self.dds else 50]} for i in range(12)}, previous_state={})
        if self.dds and pre:
            zero.update(self._ddsRegisters(pre))
        wait = ApiNodeData(mode=1, base=zero, doActions=[initial])
        if self.trigger["mode"] == 1 and self.trigger["waitMs"]:
            wait.timeoutMs, wait.timeoutId = self.trigger["waitMs"], PLAY

        # Difference quantized absolute registers to avoid drift and to allow
        # a full-scale sign reversal without overflowing a signed physical delta.
        columns = [(CHANNELS.index(name), data) for name, data in params["analog"].items()]
        steps = []
        if not self.dds:
            states = ({ch: {0: [data[index], 50]} for ch, data in columns} for index in order)
        for tick, physical in enumerate(states):
            current = (self._ddsRegisters(physical) if self.dds else
                       self.physDictToReg(physical, previous_state={}))
            if tick == 0:
                base = current
            else:
                steps.append({ch: {k: [(v - old) & 0xFFFFFFFF
                                     for v, old in zip(pair, previous[ch][k])]
                                 for k, pair in layers.items()}
                              for ch, layers in current.items()})
            previous = current
        interval = 1000 / params["hz"]
        actions = output_actions(params, order, initial)
        if self.dds and any(b[0]-a[0] < 22 for a,b in zip(actions, actions[1:])):
            raise ValueError("DDS 开出变位间隔小于 22 ms")
        if steps or self.dds:
            play = ApiNodeData(mode=2, base=base, interval=interval, steps=steps,
                               countOverId=STOP, doActions=actions,
                               preHz=params["fundamental"] if self.dds and pre else None,
                               deadlinesMs=[i*interval for i in self.edges] if self.dds else None)
        else:
            play = ApiNodeData(mode=1, base=base, timeoutMs=interval*self.total, timeoutId=STOP,
                               doActions=actions)
        self.plan = {WAIT: wait, PLAY: play}
        return params["input"]["debounceMs"]

    def _ddsRegisters(self, physical):
        current = self.physDictToReg(physical, previous_state={})
        for layers in current.values():
            bound = sum(abs((a ^ 0x80000000) - 0x80000000) for a, _ in layers.values())
            if bound > 0x7FFC0000:
                raise ValueError("DDS 校准后合成峰值超限，请降低倍率")
        return current

    def _onSetup(self, params):
        if not hasattr(self, "plan"):
            self.preflight(self.ctrl, params)
        self.di, self.do = self.ctrl.di, self.ctrl.do
        self.initial_di = self.di
        self.stage = self.played = 0
        self.pending = {}
        self.events = []
        self.start_ts = self.end_ts = self.reason = None
        self.trip = None
        self.started = self.ctrl.upsertNodes(self.plan) and self.ctrl.trigNode(WAIT)

    def _trigger(self):
        if self.stage == WAIT and self.ctrl.trigNode(PLAY):
            self.stage = None

    def onWebCommand(self, msg):
        if not getattr(self, "started", False):
            return
        if (msg.get("cmd") in ("trigger", "next_node") and
                msg.get("module", self.MODULE_KEY) == self.MODULE_KEY and
                self.stage == WAIT and self.trigger["mode"] == 0):
            self._trigger()
        else:
            self.ctrl.sendError("Playback is not waiting for a manual trigger")

    def onUpdate(self, nodeId, tick, hw_ts):
        if not getattr(self, "started", False) or self.reason:
            return
        if nodeId == WAIT:
            self.stage = WAIT
            t = self.trigger
            if ((t["mode"] == 1 and not t["waitMs"]) or
                    (t["mode"] == 2 and t["logic"] and self.di & self.start_mask == self.start_mask)):
                self._trigger()
        elif nodeId == PLAY:
            if tick == 0:
                self.start_ts = hw_ts
                self.initial_di = self.di
                self.stage = PLAY
            self.played = self.edges[tick-1]+1 if self.dds and tick else tick+1

    def _time(self, ts):
        ms = elapsed(ts, self.start_ts)
        relative = None if ms is None else (
            ms + self.p["first"] * 1000 / self.p["hz"] - self.p["input"]["originMs"])
        return dict(ms=0 if ms is None else ms, elapsedMs=relative, hwTs=ts)

    def _record(self, kind, old, new, ts):
        for bit in range(8):
            if (old ^ new) & (1 << bit):
                if len(self.events) >= 4096:
                    self.eventsTruncated = True
                    return
                self.events.append(dict(signal=f"{kind}{bit+1}", state=bool(new & (1 << bit)),
                                        source="input" if kind == "DI" else "commandAck",
                                        **self._time(ts)))

    def onDo(self, value, ts):
        if getattr(self, "started", False):
            self._record("DO", self.do, value, ts)
            self.do = value

    def onDi(self, di, hw_ts):
        if not getattr(self, "started", False) or self.reason:
            return
        old, self.di = self.di, di
        self._record("DI", old, di, hw_ts)
        if self.stage == WAIT and self.trigger["mode"] == 2:
            if matches(old, di, self.start_mask, self.trigger["logic"]):
                self._trigger()
        if self.stage != PLAY or elapsed(hw_ts, self.start_ts) is None:
            return
        # Same reference as a state-sequence DI flip: the state at node entry.
        changed = (di ^ self.initial_di) & self.end_mask
        if changed and (not self.end["logic"] or changed == self.end_mask):
            self.trip = dict(state=di, changed=changed, **self._time(hw_ts))
            self.reason = "tripped"
            self.cancelPlayback()
            self.ctrl.stopTest()
            return
        if self.stage == PLAY and self.output["mode"] == "follow_abc":
            rising = di & ~old
            for bit in range(3):
                close = bool(rising & 8)
                if close or rising & (1 << bit):
                    if bit in self.pending:
                        self.pending[bit].cancel()
                    delay = self.output["closeMs" if close else "tripMs"]
                    self.pending[bit] = asyncio.get_running_loop().call_later(
                        delay / 1000, self._follow, bit, close)

    def _follow(self, bit, close):
        self.pending.pop(bit, None)
        if self.isActive and not self.reason:
            self.target = (self.target & ~(1 << bit)) | (int(close) << bit)
            self.ctrl.playbackDo(self, self.target)

    def cancelPlayback(self):
        for timer in getattr(self, "pending", {}).values():
            timer.cancel()
        if getattr(self, "started", False):
            self.pending.clear()
            self.reason = self.reason or "stopped"

    def onTerminal(self, ts):
        if getattr(self, "started", False) and ts >= 0:
            if self.dds and self.stage == PLAY and not self.reason:
                self.played = self.total
            self.end_ts = ts
            self.onDo(0, ts)

    def _onStop(self):
        if not getattr(self, "started", False):
            return
        self.started = False
        for timer in self.pending.values():
            timer.cancel()
        reason = self.reason or ("completed" if self.played == self.total else "error")
        settings = {k: self.p[k] for k in ("hz", "first", "n", "repeats", "trigger",
                                          "input", "output")}
        settings["stopOnDi"] = self.end
        if self.dds:
            settings["dds"] = self.dds
        self.ctrl.sendReport(dict(source="device", reason=reason, settings=settings, trip=self.trip,
                                  file=self.p.get("file"), outputs=self.p.get("outputs"),
                                  analogChannels=list(self.p["analog"]), played=self.played,
                                  eventsTruncated=getattr(self,"eventsTruncated",False),
                                  total=self.total, durationMs=elapsed(self.end_ts, self.start_ts),
                                  # Raw DI is active low. Snapshot at PLAY entry, before any trip.
                                  initialInputs=bits(self.initial_di) if self.start_ts is not None else None,
                                  inputs=bits(self.di), contacts=bits(self.do), events=self.events,
                                  startTs=self.start_ts, terminalTs=self.end_ts))
