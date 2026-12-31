import asyncio
import threading
import time
import uuid
from utils.SysLogger import GetLogger
from logic.FPGACodec import HWConfig
from gpiozero import DigitalOutputDevice, DigitalInputDevice

logger = GetLogger("HWProtect")

GPIO_AMP_ENABLE = 21
GPIO_BEEP = 26
GPIO_HW_FAULT = 20

MAX_VIRTUAL_TEMP = 100.0
COEF_HEATING = 0.008 * (60.0 / 32767.0)**2
COEF_COOLING = 0.008

class HWProtect:
    def __init__(self, enable_protection: bool = False):
        self._enabled = enable_protection
        self.engineCtrl = None
        self.pinAmpEnable = None
        self.pinBeep = None
        self.pinHwFault = None
        self._outputLock = threading.Lock()
        self._tripPending = False
        self._gpioReady = False
        self.tripSequence = 0
        self.faultId = None
        self._session = uuid.uuid4().hex
        self._needsReset = False
        self.ampEnabled = False
        self._beepTask = None
        self.loop = asyncio.get_running_loop()
        self.monitorTask = asyncio.create_task(self._MonitorLoop())

        if enable_protection:
            try:
                self.pinAmpEnable = DigitalOutputDevice(GPIO_AMP_ENABLE, active_high=True, initial_value=False)
                self.pinBeep = DigitalOutputDevice(GPIO_BEEP, active_high=True, initial_value=False)
                self.pinHwFault = DigitalInputDevice(GPIO_HW_FAULT, pull_up=True, bounce_time=None)
                # With pull_up, activation is falling and deactivation is rising.
                self.pinHwFault.when_activated = lambda: self._TriggerProtection("GPIO20 HIGH->LOW")
                self.pinHwFault.when_deactivated = lambda: self._TriggerProtection("GPIO20 LOW->HIGH")
                self._gpioReady = True
                logger.info("GPIO20 both edges, debounce disabled; reset acknowledgement required")
            except Exception as e:
                logger.warning(f"Failed to initialize GPIO: {e}")
        else:
            logger.warning("Hardware protection DISABLED (debug mode).")

    def resetCompleted(self):
        with self._outputLock:
            self._needsReset = False

    def resetStatus(self):
        with self._outputLock:
            if not self.faultId:
                return {}
            try:
                off = self._gpioReady and not self.pinAmpEnable.is_active
            except Exception:
                off = False
            return dict(resetAck=not self._needsReset, ampOff=off)

    def acknowledgeFault(self, fault_id):
        with self._outputLock:
            if not fault_id or fault_id != self.faultId:
                return "保护状态已变化，请重新确认。"
            if self._tripPending or self._needsReset or self.ampEnabled:
                return "尚未确认停机复位完成，请检查设备。"
            if not self._gpioReady:
                return "GPIO 异常，禁止重新启动。"
            try:
                if self.pinAmpEnable.is_active or self.pinHwFault.is_active:
                    return "请确认功放已关闭且 GPIO20 已恢复高电平。"
            except Exception:
                return "读取 GPIO 失败，禁止重新启动。"
            self.faultId = None
            return None

    def faultInputHigh(self):
        # Read-only telemetry. Never drive the external fault line.
        with self._outputLock:
            if not self._gpioReady or self._tripPending:
                return None
            try:
                return not self.pinHwFault.is_active
            except Exception:
                return None

    def _checkFaultInput(self):
        # pull_up=True maps physical LOW to is_active. A held fault
        # produces no new falling edge when the amplifier is restarted.
        try:
            fault = self.pinHwFault.is_active
        except Exception as exc:
            self._gpioReady = False
            raise RuntimeError("GPIO20 读取失败，功放已锁定") from exc
        if fault:
            raise RuntimeError("GPIO20 故障信号仍为低电平，禁止开启功放")

    def SetAmplifierEnable(self, active: bool):
        with self._outputLock:
            if active and self.faultId:
                raise RuntimeError("GPIO20 保护尚未确认，禁止开启功放")
            if active and (self._tripPending or (self._enabled and not self._gpioReady)):
                raise RuntimeError("Protection pending or GPIO not ready")
            if self.pinAmpEnable is not None:
                if active:
                    try:
                        if self._enabled:
                            self._checkFaultInput()
                        self.pinAmpEnable.on()
                        # A callback arriving during on() must wait for this lock.
                        if self._enabled:
                            self._checkFaultInput()
                    except Exception:
                        self.ampEnabled = False
                        try:
                            self.pinAmpEnable.off()
                        except Exception:
                            self._gpioReady = False
                            raise
                        raise
                else:
                    self.pinAmpEnable.off()
            self.ampEnabled = active
        logger.info("Amplifier %s", "Enabled" if active else "Disabled")

    def Beep(self, duration_s: float):
        if self.pinBeep is None:
            return
        def _start_beep():
            if self._beepTask and not self._beepTask.done():
                self._beepTask.cancel()
            self._beepTask = self.loop.create_task(self._Beeping(duration_s))
        self.loop.call_soon_threadsafe(_start_beep)

    async def _Beeping(self, duration_s: float):
        try:
            self.pinBeep.on()
            await asyncio.sleep(duration_s)
        finally:
            self.pinBeep.off()

    def _TriggerProtection(self, reason: str):
        # gpiozero invokes callbacks off the asyncio thread. Cut power here,
        # before any logging, task cancellation or FPGA acknowledgement.
        with self._outputLock:
            self.tripSequence += 1
            was_enabled = self.ampEnabled
            pending = self._tripPending
            self._tripPending = True
            self.ampEnabled = False
            try:
                if self.pinAmpEnable is not None:
                    self.pinAmpEnable.off()
            except Exception:
                self._gpioReady = False
                try:
                    self.pinAmpEnable.off()
                except Exception:
                    self.ampEnabled = True  # Output state unknown; assume active.
                    logger.exception("GPIO21 cutoff retry failed; further starts blocked")
                else:
                    logger.error("GPIO21 cutoff required a retry; further starts blocked")
            if reason.startswith("GPIO20 ") and (was_enabled or self.faultId):
                # A return to HIGH belongs to the same incident.
                if was_enabled or reason == "GPIO20 HIGH->LOW":
                    self.faultId = f"{self._session}-{self.tripSequence}"
                self._needsReset |= was_enabled
        # Coalesce notifications only. Every edge retries the physical cutoff.
        if not pending:
            self.loop.call_soon_threadsafe(self._finishProtection, reason)

    def _finishProtection(self, reason):
        try:
            if self.engineCtrl is not None:
                self.engineCtrl.stopTest(reason)
            logger.error("Protection stop requested: %s", reason)
        finally:
            with self._outputLock:
                self._tripPending = False


    async def _MonitorLoop(self):
        I_CH = HWConfig.I_CHANNELS
        temps = {ch: 0.0 for ch in I_CH}
        monotonic = time.monotonic
        
        while not self.engineCtrl:
            await asyncio.sleep(0.1)
        ctrl = self.engineCtrl

        lastTs = monotonic()
        while self._enabled:
            await asyncio.sleep(0.2)
            now = monotonic()
            dt = now - lastTs
            lastTs = now
            coolMult = 1.0 - (COEF_COOLING * dt)
            maxT = 0.0

            if self.ampEnabled:
                state = ctrl.state
                heatFactor = COEF_HEATING * dt
                if state:
                    for ch in I_CH:
                        layers = state.get(ch)
                        power = 0.0
                        if layers:
                            for layer, vals in layers.items():
                                v = vals[0] >> 16
                                if v >= 32768:
                                    v -= 65536
                                power += v * v if layer == 0 else v * v * 0.5
                        T = temps[ch] * coolMult + power * heatFactor
                        temps[ch] = T
                        if T > maxT: maxT = T
                if maxT >= MAX_VIRTUAL_TEMP:
                    self._TriggerProtection("SOFTWARE_OVERHEAT_PROTECTION")
            else:
                for ch in I_CH:
                    T = temps[ch] * coolMult
                    temps[ch] = T
                    if T > maxT: maxT = T

            self.engineCtrl.sendLoad(round(maxT, 2), self.ampEnabled)
