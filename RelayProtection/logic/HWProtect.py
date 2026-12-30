import asyncio
import threading
import time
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
                logger.info("GPIO20 protection enabled on both edges, debounce disabled")
            except Exception as e:
                logger.warning(f"Failed to initialize GPIO: {e}")
        else:
            logger.warning("Hardware protection DISABLED (debug mode).")

    def SetAmplifierEnable(self, active: bool):
        with self._outputLock:
            if active and (self._tripPending or (self._enabled and not self._gpioReady)):
                raise RuntimeError("Protection pending or GPIO not ready")
            if self.pinAmpEnable is not None:
                if active:
                    self.pinAmpEnable.on()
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
            if self._tripPending:
                return
            self._tripPending = True
            self.ampEnabled = False
            try:
                if self.pinAmpEnable is not None:
                    self.pinAmpEnable.off()
            except Exception:
                self._gpioReady = False
                logger.exception("GPIO21 disable failed; further starts blocked")
        self.loop.call_soon_threadsafe(self._finishProtection, reason)

    def _finishProtection(self, reason):
        try:
            if self.engineCtrl is not None:
                self.engineCtrl.stopTest(reason)
            logger.error("Output disabled by protection: %s", reason)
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
