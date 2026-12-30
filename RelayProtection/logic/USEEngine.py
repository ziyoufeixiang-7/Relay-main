import asyncio
import sys
import os
import threading
import time
from dataclasses import dataclass
from typing import List, Optional
from logic.FPGACodec import HWCodec, HWConfig
from logic.Calibration import calib
from utils.SysLogger import GetLogger

logger = GetLogger("DDS")


@dataclass(slots=True)
class DdsTiming:
    """Host dispatch lateness, not measured analog phase or amplitude."""
    warnings: int = 0
    worst: float = 0.0
    late_preloads: int = 0

    def record(self, late, margin):
        self.worst = max(self.worst, late)
        if margin < 0:
            self.late_preloads += 1
        if late > .002 or margin < 0:
            self.warnings += 1
            return True
        return False


@dataclass(slots=True)
class USENode:
    mode: int
    
    interval: Optional[int] = None
    resetTime: Optional[int] = None

    baseFrame: Optional[List[bytes]] = None
    resetFrame: Optional[List[bytes]] = None
    stepFrames: Optional[List[List[bytes]]] = None
    gateFrames: Optional[List[List[bytes]]] = None

    resetDo: Optional[int] = None
    doActions: Optional[List[int]] = None

    countOverId: Optional[int] = None
    diMatchMask: Optional[int] = None
    diMatchId: Optional[int] = None
    timeoutMs: Optional[int] = None
    timeoutId: Optional[int] = None
    deadlinesMs: Optional[List[float]] = None
    preHz: Optional[float] = None

class USEEngine:
    def __init__(self, hwGateway, emitEvent):
        self._emit = emitEvent
        self._spawn = asyncio.create_task
        self._send = hwGateway.SendBytes
        
        self.triggerEvent = asyncio.Event()
        self._doTask = None

        self.nodes = {
            0x0000: USENode(mode=1, baseFrame=(
                [HWCodec.FRAME_SYS_RESET]
                + [HWCodec.BuildParamFrame(HWCodec.DDS_WR_SHADOW, 0xFF, 1 << ch, *calib.PhysToReg(ch, 0, 0.0, 50.0)) for ch in HWConfig.ACTIVE_CHANNELS]
                + [HWCodec.FRAME_SYS_START, HWCodec.BuildSystemFrame(HWCodec.SYS_SET_DBNC, 61)]
            )),
            0xFFFF: USENode(mode=1, baseFrame=[HWCodec.FRAME_SYS_RESET], doActions=[0x000000])
        }
        self.nodeId = 0xFFFF
        self.trigTarget = None

        self.ackEvent = asyncio.Event()
        self.ackTs = 0
        self.ackCounter = 0
        self.sentCount = 0
        self.hwLock = asyncio.Lock()

        self.diNow = 0
        self.diStart = 0
        self.diPrev = 0
        self.dbncUs = int(61 * 327.68)

        self._timeoutAt = None
        self._timeoutS = None
        self._timeoutId = 0
        self._diMask = 0
        self._diRef = 0
        self._diIsAnd = False
        self._diMatchId = 0

        self.errorReason = None
        self.upFrame = [HWCodec.FRAME_SYS_UPDATE]
        self.syncFrame = [HWCodec.FRAME_SYS_SYNC]

    def start(self):
        self._spawn(self.coreLoop())

    def setDebounce(self, dbnc: int, freeze_phase=False):
        # Keep the accumulator at zero from reset until the first DDS segment.
        if freeze_phase or getattr(self, "_freezePhase", False):
            self._freezePhase = freeze_phase
            self._setInitialFrequency(0.0 if freeze_phase else 50.0)
        self.dbncUs = int(dbnc * 327.68)
        self.nodes[0x0000].baseFrame[-1] = HWCodec.BuildSystemFrame(HWCodec.SYS_SET_DBNC, dbnc)

    def _setInitialFrequency(self, freq):
        self.nodes[0].baseFrame[1:-2] = [
            HWCodec.BuildParamFrame(HWCodec.DDS_WR_SHADOW, 0xFF, 1 << ch,
                                    *calib.PhysToReg(ch, 0, 0.0, freq))
            for ch in HWConfig.ACTIVE_CHANNELS]

    def upsertNodes(self, newNodes: dict):
        self.nodes.update(newNodes)

    def HandleHwFeedback(self, timestamp: int, statusCode: int) -> None:
        if statusCode == 0x0000:
            self.ackTs = timestamp
            self.ackCounter += 1
            self.ackEvent.set()
        elif statusCode == 0xFFFF:
            self.ackTs = -1
            self.ackEvent.set()
        else:
            self.diNow = statusCode & 0xFF
            self.triggerEvent.set()
            self._emitDi(self.diNow, timestamp - self.dbncUs)

    def flushNoAck(self, frames: List[bytes]):
        send = self._send
        for f in frames:
            send(f)
            self.sentCount += 1

    async def flush(self, frames: List[bytes]) -> int:
        if not frames: return self.ackTs
        async with self.hwLock:
            target = self.sentCount + len(frames)
            self.flushNoAck(frames)
            return await self.waitForAck(target)

    async def waitForAck(self, target: int) -> int:
        while self.ackCounter < target:
            self.ackEvent.clear()
            try:
                await asyncio.wait_for(self.ackEvent.wait(), timeout=0.1)
            except asyncio.TimeoutError:
                self.errorReason = "ACK timeout"
                if self.nodeId != 0xFFFF:
                    self.manualTrig(0xFFFF)
                return -1
            if self.ackTs < 0:
                self.errorReason = "HW communication error"
                if self.nodeId != 0xFFFF:
                    self.manualTrig(0xFFFF)
                return -1
        return self.ackTs

    def spawnDo(self, t0: float):
        if not self.node.doActions: return
        self._doTask = self._spawn(self._doLoop(t0))

    async def _doLoop(self, t0: float):
        for packed in self.node.doActions:
            if isinstance(packed, tuple):
                delay_ms, value = packed
            else:
                delay_ms, value = (packed >> 8) & 0xFFFF, packed & 0xFF
            wake = t0 + delay_ms / 1000.0
            remain = wake - time.perf_counter()
            if remain > 0.002:
                await asyncio.sleep(remain - 0.002)
            while time.perf_counter() < wake:
                await asyncio.sleep(0)
            self._emitDo(value, await asyncio.shield(self.setDo(value)))

    async def setDo(self, doValue: int) -> int:
        return await self.flush([HWCodec.BuildSystemFrame(HWCodec.SYS_SET_DO, doValue)])

    async def playbackDo(self, value, active):
        # Recheck ownership after any outstanding hardware write has finished.
        async with self.hwLock:
            if not active() or self.nodeId != 2 or self.trigTarget == 0xFFFF:
                return None
            self.flushNoAck([HWCodec.BuildSystemFrame(HWCodec.SYS_SET_DO, value)])
            return await self.waitForAck(self.sentCount)

    def cancelPlaybackActions(self):
        if self._doTask:
            self._doTask.cancel()
        self.triggerEvent.set()

    # emitEvent codes:
    # 0: VALUE_UPDATE  [0, nodeId, tick, timestamp]
    # 1: DI_CHANGE     [1, diMask, timestamp]
    # 2: DO_CHANGE     [2, doMask, timestamp]
    def _emitUp(self, tick: int, tUp: int):
        self._spawn(self._emit([0, self.nodeId, tick, tUp]))

    def _emitDo(self, doValue: int, timestamp: int):
        self._spawn(self._emit([2, doValue, timestamp]))

    def _emitDi(self, diValue: int, timestamp: int):
        self._spawn(self._emit([1, diValue, timestamp]))

    def startTimeout(self, t: float):
        self._timeoutAt = t + self._timeoutS if self._timeoutS else None

    async def sleepForever(self, t: float) -> int:
        return r if (r := await self.sleep(t + 100000)) is not None else 0xFFFF

    def manualTrig(self, targetId: int):
        if targetId == 0xFFFF:
            if self._doTask:
                self._doTask.cancel()
        elif self.trigTarget == 0xFFFF:
            return
        self.trigTarget = targetId
        if targetId == 0xFFFF:
            self.triggerEvent.set()

    def _popManualTrig(self) -> Optional[int]:
        if (tgt := self.trigTarget) is not None:
            self.trigTarget = None
            return tgt
        return None

    def _evalTrig(self) -> Optional[int]:
        if (tgt := self._popManualTrig()) is not None: return tgt
        if self._timeoutAt is not None and time.perf_counter() >= self._timeoutAt:
            return self._timeoutId
        if self._diMask:
            val = (self.diNow ^ self._diRef) & self._diMask
            if (val == self._diMask) if self._diIsAnd else val:
                return self._diMatchId
        return None

    async def sleepWait(self, wake: float) -> Optional[int]:
        while (remain := wake - time.perf_counter()) > 0.002:
            if (tgt := self._popManualTrig()) is not None: return tgt
            await asyncio.sleep(min(remain, 0.025))
        await asyncio.sleep(0)
        while time.perf_counter() < wake: pass
        return self._popManualTrig()

    async def sleep(self, wake: float) -> Optional[int]:
        if self._timeoutAt is not None and self._timeoutAt < wake:
            wake = self._timeoutAt
        while (remain := wake - time.perf_counter()) > 0.002:
            self.triggerEvent.clear()
            if (r := self._evalTrig()) is not None: return r
            try: await asyncio.wait_for(self.triggerEvent.wait(), timeout=min(remain, 0.025))
            except asyncio.TimeoutError: pass
        await asyncio.sleep(0)
        while time.perf_counter() < wake: pass
        return self._evalTrig()

    async def runStatic(self) -> int:
        stamp = await self.flush(self.node.baseFrame + self.upFrame)
        self._staticStamp = stamp
        self._emitUp(0, stamp)
        t = time.perf_counter()
        self.spawnDo(t)
        self.startTimeout(t)
        return await self.sleepForever(t)

    async def runSweep(self) -> int:
        if self.node.deadlinesMs:
            return await self.runDds()
        if not self.node.stepFrames: return await self.runStatic()
        count = len(self.node.stepFrames)
        iv = self.node.interval / 1000.0

        self._emitUp(0, await self.flush(self.node.baseFrame + self.upFrame))
        t = time.perf_counter()
        self.spawnDo(t)
        self.startTimeout(t)
        await self.flush(self.syncFrame + self.node.stepFrames[0])
        if (r := await self.sleep(t := t + iv)) is not None: return r

        for tick in range(1, count + 1):
            self._emitUp(tick, await self.flush(self.upFrame))
            if tick < count:
                await self.flush(self.node.stepFrames[tick])
            if (r := await self.sleep(t := t + iv)) is not None: return r

        if self.node.countOverId is not None:
            return self.node.countOverId
        return await self.sleepForever(t)

    async def runDds(self):
        # The gateway and the pinned hardware loop share one CPython GIL.
        # Bound the interpreter timeslice only during playback. This is a
        # scheduling hint, never a substitute for checking actual deadlines.
        previous = sys.getswitchinterval()
        change = previous > .0002
        nice = None
        try:
            # Linux nice applies to this native thread only. Stay in the
            # normal scheduler class; never change the UI or GPIO priority.
            if sys.platform == "linux" and threading.current_thread() is not threading.main_thread():
                try:
                    current = os.getpriority(os.PRIO_PROCESS, 0)
                    if current > -8:
                        os.setpriority(os.PRIO_PROCESS, 0, -8)
                        nice = current
                except OSError as exc:
                    logger.warning("DDS priority unchanged: %s", exc)
            if change:
                sys.setswitchinterval(.0002)
            return await self._runDdsSegments()
        finally:
            if change:
                sys.setswitchinterval(previous)
            if nice is not None:
                try:
                    os.setpriority(os.PRIO_PROCESS, 0, nice)
                except OSError as exc:
                    logger.warning("DDS priority restore failed: %s", exc)

    async def _runDdsSegments(self):
        node = self.node
        self._timeoutAt = None
        loaded = await self.flush(node.baseFrame)
        if loaded < 0 or self.trigTarget == 0xFFFF:
            return 0xFFFF
        if node.preHz:
            # The DDS phase accumulator keeps advancing during the wait.
            # Start at the next full cycle, using the FPGA's wrapped us clock.
            if self._staticStamp < 0:
                self.errorReason = "DDS 故障前状态未确认"
                return 0xFFFF
            elapsed = ((loaded - self._staticStamp) & 0xffffffff) / 1e6
            period = 1 / node.preHz
            align = (-elapsed) % period
            if align < .001:
                align += period
            if (target := await self.sleep(time.perf_counter() + align)) is not None:
                return target
        tick = 0
        count = len(node.deadlinesMs)
        timing = DdsTiming()
        deadline = None
        last_warning = -1.0
        shift = 0.0
        while True:
            offset = node.deadlinesMs[tick]
            if (target := self._evalTrig()) is not None:
                return target
            # Check again under the serial lock: a DO write may have held it.
            warning = None
            async with self.hwLock:
                if (target := self._evalTrig()) is not None:
                    return target
                if deadline is not None:
                    now = time.perf_counter()
                    late = now - deadline
                    # Do not dispatch a burst of stale updates. Preserve wall
                    # clock stop deadlines while allowing the waveform to slip.
                    if late > .005:
                        shift += late
                    if timing.record(late, margin) and now - last_warning >= 1:
                        detail = (f"DDS 第{boundary_tick}段 "
                                  f"预装余量 {margin*1000:.2f} ms，调度延迟 {late*1000:.2f} ms")
                        last_warning = now
                        warning = detail
                self.flushNoAck(self.upFrame)
                stamp = await self.waitForAck(self.sentCount)
            if warning:
                logger.warning("%s，已确认传输，继续回放，累计 %d 次，最大 %.2f ms，"
                               "预装迟到 %d 次，时间轴顺延 %.2f ms",
                               warning, timing.warnings, timing.worst*1000,
                               timing.late_preloads, shift*1000)
            if stamp < 0 or self.trigTarget == 0xFFFF:
                return 0xFFFF
            if tick == 0:
                origin = time.perf_counter()
                self.startTimeout(origin)
                self.spawnDo(origin)
            self._emitUp(tick, stamp)
            deadline = origin + shift + offset / 1000
            if self._timeoutAt is not None and self._timeoutAt <= deadline:
                target = await self.sleep(self._timeoutAt)
                self.cancelPlaybackActions()
                return target or 0xFFFF
            if tick + 1 < count:
                batch = (self.syncFrame if not tick else []) + node.stepFrames[tick]
                # Allow ACKs up to 20 ms beyond the nominal boundary. Never
                # flip the shadow bank until every frame is acknowledged.
                try:
                    async with asyncio.timeout(max(0, deadline+.020-time.perf_counter())
                                               + time.get_clock_info("monotonic").resolution):
                        if await self.flush(batch) < 0:
                            return 0xFFFF
                except TimeoutError:
                    self.errorReason = f"DDS 第{tick+1}段预装等待 20 ms 后仍未收到完整应答"
                    self.cancelPlaybackActions()
                    return 0xFFFF
            margin = deadline - time.perf_counter()
            boundary_tick = tick + 1
            # Use a timer for most of the interval and keep the loop responsive
            # to stop, DI and DO callbacks during the last 3 ms.
            if time.get_clock_info("monotonic").resolution <= .002:
                while (slack := deadline - time.perf_counter()) > .003:
                    self.triggerEvent.clear()
                    if (target := self._evalTrig()) is not None:
                        return target
                    try:
                        await asyncio.wait_for(self.triggerEvent.wait(), slack-.003)
                    except asyncio.TimeoutError:
                        pass
            while deadline - time.perf_counter() > .0002 and self.trigTarget is None:
                await asyncio.sleep(0)
            # Avoid another event loop round trip in the last 200 us.
            while time.perf_counter() < deadline and self.trigTarget is None:
                pass
            if (target := self._evalTrig()) is not None:
                return target
            tick += 1
            if tick == count:
                return 0xFFFF

    async def runReset(self) -> int:
        if not self.node.stepFrames or self.node.resetDo is None:
            return await self.runStatic()
        count = len(self.node.stepFrames)
        enterDo, exitDo = self.node.resetDo & 0xFF, (self.node.resetDo >> 8) & 0xFF
        iv, rt = self.node.interval / 1000.0, self.node.resetTime / 1000.0

        self._emitUp(-1, await self.flush(self.node.baseFrame + self.node.resetFrame + self.upFrame))
        t = time.perf_counter()
        self._emitDo(enterDo, await self.setDo(enterDo))
        await self.flush(self.node.baseFrame)
        self.startTimeout(t)
        # self.spawnDo(t)
        if (r := await self.sleepWait(t := t + rt)) is not None: return r

        self._emitUp(0, await self.flush(self.upFrame))
        self._emitDo(exitDo, await self.setDo(exitDo))
        if (r := await self.sleep(t := t + iv)) is not None: return r

        for tick in range(1, count + 1):
            self._emitUp(-1, await self.flush(self.upFrame))
            self._emitDo(enterDo, await self.setDo(enterDo))
            await self.flush(self.node.stepFrames[tick-1])
            if (r := await self.sleepWait(t := t + rt)) is not None: return r

            self._emitUp(tick, await self.flush(self.upFrame))
            self._emitDo(exitDo, await self.setDo(exitDo))
            if (r := await self.sleep(t := t + iv)) is not None: return r

        if self.node.countOverId is not None:
            return self.node.countOverId
        return await self.sleepForever(t)

    async def runDcComp(self) -> int:
        if not self.node.stepFrames or not self.node.gateFrames:
            return await self.runStatic()
        count = len(self.node.stepFrames)

        burst = self.node.baseFrame + self.node.stepFrames[0] + self.node.gateFrames[0]
        
        async with self.hwLock:
            target = self.sentCount + len(burst)
            full = burst + self.syncFrame + self.node.stepFrames[1]
            self.flushNoAck(full)
            self._emitUp(0, await self.waitForAck(target))

        t = time.perf_counter()
        self.startTimeout(t)
        self.spawnDo(t)

        if (r := self._evalTrig()) is not None: return r

        for N in range(2, count):
            async with self.hwLock:
                target = self.sentCount + len(self.node.gateFrames[N-1])
                batch = self.node.gateFrames[N-1] + self.node.stepFrames[N]
                self.flushNoAck(batch)
                self._emitUp(N - 1, await self.waitForAck(target))

            if (r := self._evalTrig()) is not None: return r

        async with self.hwLock:
            target = self.sentCount + len(self.node.gateFrames[count-1])
            self.flushNoAck(self.node.gateFrames[count-1])
            self._emitUp(count - 1, await self.waitForAck(target))

        return await self.sleepForever(t)

    async def coreLoop(self):
        while True:
            if (n := self.nodes.get(self.nodeId)) is None:
                self.nodeId = 0xFFFF
                n = self.nodes[0xFFFF]
            self.node = n

            if self._doTask and n.doActions:
                self._doTask.cancel()
                self._doTask = None

            self.triggerEvent.clear()

            await self.flush(self.syncFrame)

            self.diPrev = self.diNow

            if (tMs := n.timeoutMs) is not None:
                self._timeoutS = tMs / 1000.0
                self._timeoutId = n.timeoutId
            else:
                self._timeoutS = None

            if (dm := n.diMatchMask) is not None:
                self._diMask = dm & 0xFF
                self._diIsAnd = bool(dm & 0x100)
                self._diRef = (self.diPrev if dm & 0x200 else self.diStart) ^ (0xFF if dm & 0x400 else 0)
                self._diMatchId = n.diMatchId
            else:
                self._diMask = 0

            match n.mode:
                case 1: nextId = await self.runStatic()
                case 2: nextId = await self.runSweep()
                case 3: nextId = await self.runReset()
                # case 4: nextId = await self.runDcComp()
                case _: nextId = 0xFFFF

            if self.nodeId == 0x0000: self.diStart = self.diNow
            if nextId in (0x0000, 0xFFFF):
                self.nodes = {0x0000: self.nodes[0x0000], 0xFFFF: self.nodes[0xFFFF]}
                self.ackCounter = 0
                self.sentCount = 0
            self.nodeId = nextId
