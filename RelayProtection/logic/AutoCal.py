import asyncio
import copy
import datetime
import json
import math
import os
import statistics
import sys
import time

from utils.SysLogger import GetLogger
from logic.FPGACodec import HWCodec, HWConfig
from logic.Calibration import Calibration, calib

logger = GetLogger("AutoCal")


class _Stopped(Exception):
    pass


class _PointQueryTimeout(RuntimeError):
    """The whole point must be discarded before a bounded retry."""


class AutoCal:
    # Verified native-command families only: DM30xx is not one SCPI dialect.
    _RIGOL_NATIVE_MODELS = frozenset({"DM3058", "DM3058E", "DM3068"})
    _AGILENT_3441X = frozenset({"34410A", "34411A", "L4411A"})
    _TRUEVOLT_6_5 = frozenset({"34460A", "34461A", "34465A"})
    _KEYSIGHT_MODELS = _AGILENT_3441X | _TRUEVOLT_6_5 | {"34401A"}
    _FLUKE_MODELS = frozenset({"8845A", "8846A"})
    _CONF_READ_MODELS = _KEYSIGHT_MODELS | _FLUKE_MODELS
    _SUPPORTED_MODELS = _RIGOL_NATIVE_MODELS | _CONF_READ_MODELS | {"DM858", "DM858E", "MP730889"}
    # Seconds. Host polling is independent of the meter's AUTO trigger delay.
    _DM3068_SWITCH_WAIT = 0.30
    _DM3068_CONFIG_WAIT = 1.0
    _DM3068_COMMAND_GAP = 0.020
    _DM3068_POLL = 0.30
    _DM3068_NOT_READY = (0.20, 0.30, 0.50)
    DEFAULT_FREQUENCIES = (
        47, 55, 105, 155, 205, 255, 305, 405, 505, 755, 1000,
        1505, 2005, 2505, 3000,
    )

    def __init__(self, send_func, hwSendBytes, setAmplifier, *,
                 send_frames=None, can_start=None, state_update=None, on_saved=None):
        self._send = send_func
        self._sendBytesFunc = hwSendBytes
        self._sendFramesFunc = send_frames
        self._setAmplifier = setAmplifier
        self._canStart = can_start
        self._stateUpdate = state_update
        self._onSaved = on_saved
        self._running = False
        self._stop_flag = False
        self._authenticated = False
        self._dmm = None
        self._rm = None
        self._dmmModel = None
        self._dmmIdn = None
        self._dmmResource = None
        self._requiredMeter = None
        self._dmmLock = asyncio.Lock()
        self._options = {}

        if "__compiled__" in globals():
            base = os.path.dirname(os.path.abspath(sys.argv[0]))
        else:
            base = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        self._calib_path = os.path.join(base, "config", "calibration.json")
        self._frequency_path = os.path.join(base, "config", "calibration_ac_frequency.json")

    def is_running(self) -> bool:
        return self._running

    def handle_command(self, msg: dict):
        action = msg.get("action")
        if action == "auth":
            self._authenticated = str(msg.get("password")) == "100200"
            self._send({"module": "autoCal", "type": "authResult", "success": int(self._authenticated)})
            return
        if not self._authenticated:
            self._sendError("Unauthorized, please enter the calibration password first")
            return
        if action in ("start", "verify"):
            # Reserve synchronously: stop/another start may arrive before the
            # scheduled coroutine gets its first turn on the event loop.
            ch = self._begin(msg)
            if ch is not None:
                job = self._start if action == "start" else self._startVerify
                asyncio.ensure_future(job(dict(msg), _reserved_ch=ch))
        elif action == "stop":
            self._stop()

    def _sendStatus(self, progress: int, value=None, **details):
        self._send({
            "module": "autoCal", "type": "calStatus",
            "progress": progress, "value": value, **details,
        })

    def _sendError(self, msg: str):
        self._send({"module": "autoCal", "type": "calError", "msg": msg})

    def _checkStop(self):
        if self._stop_flag:
            raise _Stopped()

    async def _io(self, func, *args):
        # No VISA call or time.sleep may block WebSocket/stop handling.
        async with self._dmmLock:
            return await asyncio.to_thread(func, *args)

    async def _sendFrames(self, frames, cleanup=False):
        if not cleanup:
            self._checkStop()
        if self._sendFramesFunc:
            timestamp = await self._sendFramesFunc(frames)
            if timestamp is not None and timestamp < 0:
                raise RuntimeError("FPGA did not acknowledge calibration output")
        else:
            # Backward-compatible injection for standalone/mock users.
            for frame in frames:
                if not cleanup:
                    self._checkStop()
                self._sendBytesFunc(frame)
        if not cleanup:
            self._checkStop()

    async def _resetFpga(self):
        await self._sendFrames([HWCodec.FRAME_SYS_RESET])
        if self._stateUpdate:
            self._stateUpdate()
        await asyncio.sleep(0.01)
        await self._sendFrames([HWCodec.FRAME_SYS_START])

    async def _writeOutput(self, ch, dc, ac=None):
        frames = [HWCodec.BuildParamFrame(HWCodec.DDS_WR_SHADOW, 0xFF, 1 << ch, *dc)]
        if ac is not None:
            frames.append(HWCodec.BuildParamFrame(HWCodec.DDS_WR_SHADOW, 0x00, 1 << ch, *ac))
        await self._sendFrames(frames + [HWCodec.FRAME_SYS_UPDATE])
        if self._stateUpdate:
            self._stateUpdate(ch, 0, dc)
            if ac is not None:
                self._stateUpdate(ch, 1, ac)

    async def _outputDc(self, ch, reg16):
        if not -32768 <= reg16 <= 32767:
            raise ValueError("Raw DC amplitude exceeds DAC range")
        await self._writeOutput(ch, ((reg16 << 16) & 0xFFFFFFFF, HWConfig.ConvertFreqToReg(50.0)))

    async def _outputAc(self, ch, reg16, frequency_hz=50.0):
        if not 0 < reg16 <= 32767:
            raise ValueError("Raw AC amplitude exceeds DAC range")
        await self._writeOutput(
            ch, (0, HWConfig.ConvertFreqToReg(frequency_hz)), ((reg16 << 16) & 0xFFFFFFFF, 0)
        )

    async def _outputCalib(self, ch, amplitude, is_ac, frequency_hz=50.0, snapshot=None):
        frequency = HWConfig.ConvertFreqToReg(frequency_hz) / HWConfig.FREQ
        layer, scale = (1, math.sqrt(2.0)) if is_ac else (0, 1.0)
        amp, phase = calib.PhysToReg(
            ch, layer, amplitude * scale, 0.0 if is_ac else frequency,
            fundamentalHz=frequency, snapshot=snapshot,
        )
        amp &= 0xFFFF0000  # Match the old calibration's high-16-bit target.
        if is_ac:
            dc = calib.PhysToReg(ch, 0, 0.0, frequency, snapshot=snapshot)
            await self._writeOutput(ch, dc, (amp, phase))
        else:
            await self._writeOutput(ch, (amp, phase))
        target, _ = calib.RegToPhys(
            ch, layer, amp, phase, fundamentalHz=frequency,
            snapshot=snapshot, rounded=False,
        )
        return target / scale

    def _connectDmm(self, pinned_resource=None) -> bool:
        """Run in the VISA worker; report errors only after returning to asyncio.

        Preserve the old connection criterion: a nonempty *IDN? response.
        Model-specific SCPI configuration is a separate measurement step.
        """
        resource = pinned_resource or self._options.get("visaResource")
        # Only a new user-initiated run may re-arm after a disconnect.
        # Never fall through to another meter while the original is absent.
        expected = None
        if self._requiredMeter:
            previous, expected = self._requiredMeter
            if resource and resource != previous:
                raise RuntimeError("Reconnect the original meter before restarting calibration")
            resource = previous
        failures = []
        if self._dmm and (expected is not None or (resource and resource != self._dmmResource)):
            self._closeDmm()
        try:
            if self._dmm:
                identification = self._dmm.query("*IDN?").strip()
                self._acceptDmm(identification)
                return True
        except Exception as exc:
            failures.append(f"cached {self._dmmResource}: {exc}")
            if self._dmmResource and self._dmmModel in self._SUPPORTED_MODELS:
                resource, expected = self._dmmResource, self._dmmIdn
                self._requiredMeter = (resource, expected)
            self._discardFailedSession()
        try:
            from logic.VisaWorker import ResourceManager
            if self._rm is not None and not self._rm.alive:
                self._rm.close()
                self._rm = None
            self._rm = self._rm or ResourceManager()
            # Never probe the Pi's onboard UARTs while the USB bus re-enumerates.
            # Explicit serial resources and USB-to-serial adapters remain supported.
            resources = [resource] if resource else [
                name for name in self._rm.list_resources()
                if not name.upper().startswith(("ASRL/DEV/TTYAMA", "ASRL/DEV/SERIAL0::",
                                                "ASRL/DEV/SERIAL1::"))]
            # Keep the previously working preference for the local USB/GPIB DMM.
            resources = sorted(resources, key=lambda name: not any(
                token in name.upper() for token in ("6833", "0X1AB1", "USB", "GPIB")
            ))
            logger.info("DMM VISA resources: %s", resources)
            if not resources:
                raise RuntimeError("No VISA DMM resources found; check USB connection/permissions and PyUSB/libusb")
            # Keep every legacy probe first. Retry USB serial adapters only,
            # never the Pi UART or an unrelated instrument after reconnect.
            serial_mp = [name for name in resources if name.upper().startswith(
                ("ASRL/DEV/TTYUSB", "ASRL/DEV/TTYACM"))]
            if resource and resource.upper().startswith("ASRL"):
                serial_mp = [resource]
            probes = [(name, False) for name in resources]
            if expected is None or self._isMp730889(expected):
                probes.extend((name, True) for name in serial_mp)
            for resource, mp_serial in probes:
                self._checkStop()
                instrument = None
                try:
                    instrument = self._rm.open_resource(resource)
                    instrument.timeout = 5000
                    if resource.upper().endswith("::SOCKET"):
                        instrument.read_termination = "\n"
                        instrument.write_termination = "\n"
                    elif resource.upper().startswith("ASRL"):
                        if mp_serial:
                            instrument.baud_rate = 115200
                        # Preserve DM3068 default 9600 / 8-N-1 with CRLF on the first pass.
                        instrument.read_termination = "\n"
                        instrument.write_termination = "\n" if mp_serial else "\r\n"
                    identification = instrument.query("*IDN?").strip()
                    logger.info("DMM %s *IDN?: %r", resource, identification)
                    if mp_serial and not self._isMp730889(identification):
                        raise ValueError("115200 probe did not identify MP730889")
                    if expected is not None:
                        fields = identification.split(",")
                        if identification != expected or len(fields) < 3 or not fields[2].strip(' "'):
                            raise RuntimeError("DMM identity mismatch after reconnection")
                    self._acceptDmm(identification)
                    self._requiredMeter = None
                    self._dmm = instrument
                    self._dmmResource = resource
                    logger.info("Connected DMM: %s", identification)
                    return True
                except Exception as exc:
                    failures.append(f"{resource}: {type(exc).__name__}: {exc}")
                    logger.warning("DMM probe failed: %s", failures[-1])
                    if instrument:
                        try:
                            instrument.close()
                        except Exception:
                            logger.warning("Failed to close VISA resource %s", resource, exc_info=True)
            raise RuntimeError("; ".join(failures))
        except _Stopped:
            raise
        except Exception as exc:
            # EngineCtrl._send schedules coroutines on the main event loop.
            # Calling it here would mask the VISA error with 'no current event loop'.
            raise RuntimeError(f"DMM connection failed: {exc}") from exc

    def _closeDmm(self):
        try:
            self._dmm.close()
        except Exception:
            logger.warning("Failed to close cached DMM", exc_info=True)
        finally:
            self._dmm = None
            self._dmmModel = None
            self._dmmIdn = None
            self._dmmResource = None

    def _discardFailedSession(self):
        # Called under _dmmLock with the amplifier off. Never repeat a
        # measurement on a timed-out session or resume a partial point.
        if self._dmm is not None:
            self._closeDmm()
        if self._rm is not None:
            manager, self._rm = self._rm, None
            try:
                manager.close()
                logger.info("DMM worker retired; next connection requires fresh *IDN?")
            except Exception:
                logger.exception("DMM worker cleanup failed; manager detached")

    @staticmethod
    def _isMp730889(identification):
        fields = [part.strip().strip('"').upper() for part in identification.split(",")]
        return (len(fields) >= 2 and fields[0].replace(" ", "") in {"MULTICOMP", "MULTICOMPPRO"}
                and fields[1] == "MP730889")

    def _acceptDmm(self, identification):
        if not identification:
            raise ValueError("Empty *IDN? response")
        fields = [field.strip().strip('\"').upper() for field in identification.split(",")]
        self._dmmIdn = identification
        model = fields[1] if len(fields) >= 2 else None
        self._dmmModel = model if "RIGOL" in fields[0] and model in self._RIGOL_NATIVE_MODELS | {"DM858", "DM858E"} else None
        if model in self._KEYSIGHT_MODELS and any(brand in fields[0] for brand in ("AGILENT", "KEYSIGHT")):
            self._dmmModel = model
        if model == "34401A" and fields[0] in {"HEWLETT-PACKARD", "HP"}:
            self._dmmModel = model
        if model in self._FLUKE_MODELS and fields[0] in {"FLUKE", "FLUKE CORPORATION"}:
            self._dmmModel = model
        if self._isMp730889(identification):
            self._dmmModel = "MP730889"
        elif model == "MP730889":
            raise ValueError("Unrecognized MP730889 manufacturer")
        if self._dmmModel is None:
            logger.warning("DMM identification %r uses legacy SCPI configuration; frequency calibration requires DM858/DM858E/DM3058/DM3058E/DM3068/34401A/34410A/34411A/L4411A/34460A/34461A/34465A/8845A/8846A/MP730889",
                           identification)

    def _configureDmm(self, commands, is_ac):
        if self._dmmModel == "MP730889":
            self._configureMp730889(commands[0])
            return
        # Preserve the proven workflow: configure, settle, then READ?. No
        # additional range/NPLC/trigger readback or error-queue gate. Firmware
        # may round a requested range (e.g. 0.1 -> 1); readings remain in V/A.
        if self._dmmModel == "DM3068":
            self._configureDm3068(commands, is_ac)
            return
        if self._dmmModel in {"DM3058", "DM3058E"}:
            self._configureDm3058(commands)
            return
        if self._dmmModel in self._CONF_READ_MODELS:
            self._configureConfRead(commands, is_ac)
            return
        for command in commands:
            if self._dmmModel == "DM858" and command.startswith(":CONF:CURR:") and command.endswith(" 3"):
                command = command[:-1] + "10"  # DM858E has 3 A; DM858 has 10 A.
            self._dmm.write(command)
        if not is_ac:
            function = commands[0].split()[0].replace(":CONF:", ":SENS:")
            nplc = 20 if self._dmmModel in {"DM858", "DM858E"} else 10
            self._dmm.write(f"{function}:NPLC {nplc}")
        time.sleep(0.5)  # VISA worker only; stop handling stays responsive.

    def _mpReadCommand(self):
        profile = self._options.get("mp730889Protocol", "primary")
        if profile not in ("primary", "standard"):
            raise ValueError("mp730889Protocol must be primary or standard")
        return "MEAS1?" if profile == "primary" else ":READ?"

    def _configureMp730889(self, command):
        # Distinct SCPI profile. Confirm primary function with output disabled.
        function, limit = command.split()
        _, _, quantity, mode = function.split(":")
        read_command = self._mpReadCommand()
        if quantity == "CURR" and read_command == "MEAS1?":
            self._selectMpCurrent(mode, limit)
        else:
            self._dmm.write(command)
            time.sleep(0.5)
            query = "FUNC1?" if read_command == "MEAS1?" else ":CONF?"
            reply = self._dmm.query(query).strip().strip('"').upper()
            if query == ":CONF?":
                # Standard response can include a range and resolution.
                reply = reply.replace('"', '').replace(',', ' ').split()[0]
            if not self._mpFunctionMatches(reply, quantity, mode):
                raise ValueError(f"MP730889 expected {quantity}:{mode}, got {reply!r}")
        self._mpLimit = float(limit)
        # Confirm scalar query support before enabling the amplifier.
        self._readDmm(read_command)

    @staticmethod
    def _mpFunctionMatches(reply, quantity, mode):
        actual = "".join(reply.strip().strip('"').upper().split()).replace(":", "")
        allowed = {quantity + mode, mode + ("V" if quantity == "VOLT" else "I")}
        if mode == "DC":
            allowed.add(quantity)
        return actual in allowed

    def _selectMpCurrent(self, mode, limit):
        # Primary dialect uses bare commands. FUNC1? alone cannot distinguish
        # the mA input from the high-current input. RANGE takes an index.
        index = {"5": 5, "10": 6}[limit]
        reply = ""
        # Some firmware may accept a primary function selector but ignore
        # CONF. Try these only for mode mismatch, never for a range-only error.
        selectors = ('FUNC1 "CURR"', 'FUNC1 "CURR DC"') if mode == "DC" else ('FUNC1 "CURR AC"',)
        commands = (f"CONF:CURR:{mode} {limit}", f"CONF:CURR:{mode} AUTO", *selectors)
        for command in commands:
            if command in selectors and self._mpFunctionMatches(reply, "CURR", mode):
                break
            last_range = None
            self._checkStop()
            self._dmm.write(command)
            for _ in range(4):
                time.sleep(0.3)
                self._checkStop()
                reply = self._dmm.query("FUNC1?").strip()
                if self._mpFunctionMatches(reply, "CURR", mode):
                    break
            else:
                logger.warning("MP730889 %s still reports %r", command, reply)
                continue
            self._checkStop()
            self._dmm.write(f"RANGE {index}")
            for _ in range(4):
                time.sleep(0.3)
                self._checkStop()
                reply = self._dmm.query("FUNC1?").strip()
                if not self._mpFunctionMatches(reply, "CURR", mode):
                    continue
                last_range = self._dmm.query("RANGE?").strip().strip('"')
                unit = "".join(last_range.upper().split())
                logger.info("MP730889 %s, RANGE %d: FUNC1=%r RANGE=%r", command, index, reply, last_range)
                if unit.endswith("A"):
                    try:
                        if float(unit[:-1]) == float(limit):
                            return
                    except ValueError:
                        pass  # e.g. 500mA must never be treated as 500 A
        raise ValueError(f"MP730889 expected CURR:{mode} {limit} A, got FUNC1={reply!r}, "
                         f"RANGE={last_range!r}; check Run/Stop and 10 A input")

    def _configureConfRead(self, commands, is_ac):
        # Shared SCPI configuration for 3441x, L4411A and six-and-a-half digit Truevolt.
        # Truevolt CONF:CURR with a range <= 3 A also selects its 3 A terminals.
        # Its separate 10 A input is deliberately not selected by this workflow.
        # Unlike DM3068, these meters use CONF + READ? without CMDSet.
        self._dmm.write_termination = "\n"
        self._dmm.read_termination = "\n"
        for command in commands:
            self._dmm.write(command)
        function = commands[0].split()[0].replace(":CONF:", ":SENS:")
        if is_ac and self._dmmModel == "34401A":
            function = ":DET"  # 34401A has one shared AC detector filter.
        self._dmm.write(f"{function}:BAND 20" if is_ac else f"{function}:NPLC 10")
        for command in (":TRIG:SOUR IMM", ":TRIG:COUN 1", ":SAMP:COUN 1", ":TRIG:DEL:AUTO ON"):
            self._dmm.write(command)
        # No RANG?/SYST:ERR? gate: the 34410A may report 1000 for AC 750 V.
        # Readings are still physical V/A; do not rescale them by the range.
        time.sleep(0.5)

    def _configureDm3068(self, commands, is_ac):
        # Follow the DM3068 guide's native FUNC/MEAS example, not the
        # Agilent READ? trigger/buffer path that times out on the field unit.
        # USB/LAN examples terminate text with LF; RS232 requires CRLF.
        serial = (self._dmmResource or "").upper().startswith("ASRL")
        self._dmm.write_termination = "\r\n" if serial else "\n"
        self._dmm.read_termination = "\n"

        # Only the filter / 10 PLC setters need the Agilent dialect: native
        # RATE:...:AC is documented as a no-op, and native DC S means 100 PLC.
        # Keep these measurement settings unchanged; never query READ? here.
        function = commands[0].removeprefix(":FUNC:")

        def write(command, wait=self._DM3068_COMMAND_GAP):
            self._checkStop()
            try:
                self._dmm.write(command)
            except Exception as exc:
                raise RuntimeError(f"DM3068 config write={command} failed: {exc}") from exc
            time.sleep(wait)

        def confirm(command, expected, *, max_range=None):
            actual = self._queryDm3068(command, "config").strip().upper()
            # Preserve the previous tolerance for a meter selecting a larger
            # supported range. Never rescale the physical reading by the range.
            if max_range is not None and actual in {str(i) for i in range(int(expected) + 1, max_range + 1)}:
                logger.warning("DM3068 %s requested range=%s, using larger range=%s", command, expected, actual)
            elif actual != expected:
                raise RuntimeError(f"DM3068 config query={command} expected={expected} got={actual!r}")
            time.sleep(self._DM3068_COMMAND_GAP)

        write("CMDSet AGILENT", self._DM3068_SWITCH_WAIT)
        confirm("CMDSet?", "AGILENT")
        write("SENS:DET:BAND 20" if is_ac else f"SENS:{function}:NPLC 10")
        write("CMDSet RIGOL", self._DM3068_SWITCH_WAIT)
        confirm("CMDSet?", "RIGOL")
        for command in (*commands, ":CALC:FUNC NONE", ":TRIG:SOUR AUTO",
                        ":TRIG:AUTO:HOLD OFF"):
            write(command)
        write(":TRIG:AUTO:INTE 0.2", self._DM3068_CONFIG_WAIT)
        # DM3068 programming guide: FUNC? returns ACV/DCV/ACI/DCI, RANG?
        # returns an index. All confirmations happen before enabling output.
        voltage = function.startswith("VOLT")
        confirm(":FUNC?", ("AC" if is_ac else "DC") + ("V" if voltage else "I"))
        confirm(f":MEAS:{function}:RANG?", commands[-1].split()[-1], max_range=4 if voltage else 5)
        confirm(":TRIG:SOUR?", "AUTO")
        confirm(":TRIG:AUTO:HOLD?", "OFF")

    def _queryDm3068(self, command, stage):
        self._checkStop()
        started = time.monotonic()
        try:
            return self._dmm.query(command)
        except Exception as exc:
            elapsed = (time.monotonic() - started) * 1000
            raise RuntimeError(f"DM3068 {stage} query={command} failed after {elapsed:.1f}ms: {exc}") from exc

    def _configureDm3058(self, commands):
        # DM3058/DM3058E guide §§3-24, 3-27, 3-46..48, 3-57..58.
        # Unlike DM3068, native AC RATE works and trigger interval is integer
        # milliseconds. Agilent SENS:DET:BAND is accepted but has no effect.
        serial = (self._dmmResource or "").upper().startswith("ASRL")
        self._dmm.write_termination = "\r\n" if serial else "\n"
        self._dmm.read_termination = "\n"
        self._dmm.write("CMDSet RIGOL")
        time.sleep(0.1)
        function = commands[0].removeprefix(":FUNC:")
        # Native scalar MEAS queries are unavailable in double-display mode.
        for command in (":FUNCtion2:CLEar", *commands, f":RATE:{function} S",
                        ":CALC:FUNC NONE", ":TRIG:SOUR AUTO",
                        ":TRIG:AUTO:HOLD OFF", ":TRIG:AUTO:INTE 400"):
            self._dmm.write(command)
        time.sleep(0.5)

    def _readDmm(self, read_command):
        if self._dmmModel == "MP730889":
            raw = self._dmm.query(read_command).strip()
            if not raw or any(c not in "0123456789.eE+-" for c in raw):
                raise ValueError(f"Expected one MP730889 scalar, got {raw!r}")
            value = float(raw)
            if not math.isfinite(value) or abs(value) > self._mpLimit * 1.1:
                raise ValueError(f"Invalid MP730889 reading: {raw!r}")
            return raw
        if self._dmmModel in self._RIGOL_NATIVE_MODELS:
            # In native mode MEAS? returns TRUE/FALSE, NOT a measurement.
            # Poll readiness instead of counting the same cached sample again.
            if self._dmmModel == "DM3068":
                ready = self._queryDm3068(":MEAS?", "data-ready").strip().upper()
            else:
                try:
                    ready = self._dmm.query(":MEAS?").strip().upper()
                except Exception as exc:
                    raise RuntimeError(f"{self._dmmModel} :MEAS? data-ready query failed: {exc}") from exc
            if ready in {"FALSE", "0"}:
                return None
            if ready not in {"TRUE", "1"}:
                raise ValueError(f"Unexpected {self._dmmModel} :MEAS? data-ready response: {ready!r}")
            if self._dmmModel == "DM3068":
                time.sleep(self._DM3068_COMMAND_GAP)
                return self._queryDm3068(read_command, "value")
        return self._dmm.query(read_command)

    @staticmethod
    def _parseReadings(response):
        readings = []
        for field in response.strip().split(","):
            try:
                value = float(field)
            except ValueError:
                continue
            # Instrument overload markers (e.g. 9.9E37) are not measurements.
            if math.isfinite(value) and abs(value) < 1e30:
                readings.append(value)
        if not readings:
            raise ValueError("No finite, non-overload DMM readings")
        return readings

    @staticmethod
    def _wls_fit(x_pos, x_neg, x_zero, y_pos, y_neg, y_zero, var_pos, var_neg, var_zero):
        points = ((x_pos, y_pos, var_pos), (x_neg, y_neg, var_neg), (x_zero, y_zero, var_zero))
        if any(not math.isfinite(v) for point in points for v in point) or any(point[2] < 0 for point in points):
            raise ValueError("Invalid DC fitting samples")
        weights = [1 / (point[2] + 1e-12) for point in points]
        maximum = max(weights)
        weights = [weight / maximum for weight in weights]
        total = sum(weights)
        mean_x = sum(w * p[0] for w, p in zip(weights, points)) / total
        mean_y = sum(w * p[1] for w, p in zip(weights, points)) / total
        denominator = sum(w * (p[0] - mean_x) ** 2 for w, p in zip(weights, points))
        if denominator <= 0:
            raise ValueError("Degenerate DC fitting points")
        gain = sum(w * (p[0] - mean_x) * (p[1] - mean_y) for w, p in zip(weights, points)) / denominator
        return gain, mean_y - gain * mean_x

    def _stop(self):
        if self._running:
            self._stop_flag = True
            # Query may take seconds; amplifier disable must not wait for it.
            self._setAmplifier(False)
            logger.info("AutoCal stop requested; amplifier disabled")

    def _begin(self, msg):
        if self._running:
            self._sendError("Calibration is already running")
            return None
        if self._canStart and not self._canStart():
            self._sendError("Please stop the running experiment before calibration")
            return None
        try:
            if isinstance(msg.get("ch"), bool):
                raise ValueError("boolean channel")
            ch = HWConfig.MapChannel(msg.get("ch", -1))
            if ch not in HWConfig.ACTIVE_CHANNELS:
                raise ValueError("inactive channel")
        except (IndexError, TypeError, ValueError):
            self._sendError(f"Invalid channel: {msg.get('ch')}")
            return None
        self._options = dict(msg)  # Ignore unrelated frontend fields.
        self._running = True
        self._stop_flag = False
        return ch

    async def _finish(self):
        try:
            self._setAmplifier(False)
            await self._sendFrames([HWCodec.FRAME_SYS_RESET], cleanup=True)
            if self._stateUpdate:
                self._stateUpdate()
        except Exception:
            logger.exception("Failed to reset FPGA after calibration")
        finally:
            try:
                # Release the instrument and its worker before accepting another channel.
                if self._dmmResource or self._rm is not None:
                    await self._io(self._discardFailedSession)
            finally:
                self._running = False
                self._stop_flag = False

    async def _start(self, msg, *, _reserved_ch=None):
        ch = self._begin(msg) if _reserved_ch is None else _reserved_ch
        if ch is None:
            return
        try:
            self._checkStop()
            if not await self._io(self._connectDmm):
                return
            self._checkStop()
            mode = msg.get("calibrationMode", "ac_frequency" if "frequenciesHz" in msg else "legacy")
            if mode == "ac_frequency":
                await self._runFrequencyCalibration(ch, msg.get("currMode", 0))
            elif mode == "legacy":
                await self._runCalibration(ch, msg.get("currMode", 0))
            else:
                raise ValueError("calibrationMode must be legacy or ac_frequency")
        except _Stopped:
            self._sendStatus(0, stage="stopped")
        except Exception as exc:
            logger.error("AutoCal error: %s", exc, exc_info=True)
            self._sendError(f"Calibration exception: {exc}")
        finally:
            await self._finish()

    def _shuntImpedance(self, frequency_hz, is_ac):
        profile = self._options.get("shuntProfile") or {}
        resistance = Calibration._number(profile.get("dcOhms", self._options.get("shuntOhms", 0.075)), "shunt resistance")
        if resistance <= 0:
            raise ValueError("Shunt resistance must be positive")
        if not is_ac or not profile.get("points"):
            return resistance
        points = profile["points"]
        normalized = [{"freqHz": point["freqHz"], "factorAc": point["ohmsMagnitude"]} for point in points]
        snapshot = calib.WithAcCurve(0, normalized)
        lsb = 1 / HWConfig.FREQ
        if not normalized[0]["freqHz"] - lsb <= frequency_hz <= normalized[-1]["freqHz"] + lsb:
            raise ValueError("Frequency outside the supplied shunt impedance calibration")
        return calib.AcFactor(0, frequency_hz, snapshot)

    async def _measurePoint(self, ch, curr_mode, is_ac, amplitude, commands, *,
                            frequency_hz=50.0, calibrated=False, snapshot=None,
                            settle_sec=5.0, sample_sec=10.0, progress_start=0.0, progress_span=1.0):
        for attempt in range(3):
            try:
                return await self._measurePointAttempt(
                    ch, curr_mode, is_ac, amplitude, commands,
                    frequency_hz=frequency_hz, calibrated=calibrated, snapshot=snapshot,
                    settle_sec=settle_sec, sample_sec=sample_sec,
                    progress_start=progress_start, progress_span=progress_span)
            except _PointQueryTimeout:
                self._setAmplifier(False)
                if attempt == 2:
                    await self._io(self._discardFailedSession)
                    raise
                try:
                    self._checkStop()
                    self._sendStatus(int(progress_start), stage="recovering",
                                     retry=attempt + 1, ch=HWConfig.UnmapChannel(ch))
                    if self._dmmModel == "DM3068":
                        await self._io(self._recoverDm3068, attempt == 1)
                    else:
                        await self._io(self._reopenMeter)
                except Exception:
                    await self._io(self._discardFailedSession)
                    raise
                logger.warning("DMM retrying entire point attempt=%d; old samples discarded",
                               attempt + 2)

    def _checkDisconnect(self, exc, context):
        if not self._dmmResource:
            return
        transport = self._dmmResource.split("::", 1)[0].upper().rstrip("0123456789")
        cause, seen = exc, set()
        while cause is not None and id(cause) not in seen:
            seen.add(id(cause))
            # Linux ENODEV, libusb NO_DEVICE or VISA connection lost.
            if (getattr(cause, "errno", None) == 19
                    or getattr(cause, "backend_error_code", None) == -4
                    or getattr(cause, "error_code", None) == -1073807194):
                self._requiredMeter = (self._dmmResource, self._dmmIdn)
                logger.error("DMM disconnected resource=%r idn=%r %s: %s",
                             self._dmmResource, self._dmmIdn, context, exc)
                raise RuntimeError(
                    f"{self._dmmModel} {transport} disconnected; {context}; {exc}; output disabled, point discarded. "
                    "Reconnect the same meter and restart this channel.") from exc
            cause = cause.__cause__

    @staticmethod
    def _isVisaTimeout(exc):
        seen = set()
        while exc is not None and id(exc) not in seen:
            seen.add(id(exc))
            if isinstance(exc, TimeoutError) or getattr(exc, "error_code", None) == -1073807339:
                return True
            exc = exc.__cause__
        return False

    def _reopenMeter(self):
        # Only use standard VISA close/open and *IDN? here. The old worker
        # may still hold a late reply. Reconfigure and settle a whole new point.
        self._checkStop()
        resource, identity = self._dmmResource, self._dmmIdn
        self._requiredMeter = (resource, identity)
        self._discardFailedSession()
        self._checkStop()
        if not self._connectDmm(pinned_resource=resource):
            raise RuntimeError("DMM reconnection failed")
        self._checkStop()

    def _recoverDm3068(self, force_reset=False):
        # Output is already disabled. A late response belongs ONLY to the
        # failed query: discard it, never count it as a calibration sample.
        self._checkStop()
        expected_identity = self._dmmIdn
        expected_resource = self._dmmResource
        # An ordinary VISA read on USB sends another REQUEST_DEV_DEP_MSG_IN.
        # Finish the outstanding transaction before allowing any new requests.
        if not (self._dmmResource or '').upper().startswith('USB'):
            try:
                raw = self._dmm.read()
                logger.warning("DM3068 recovery discarded pending raw=%r", raw)
                self._checkStop()
                identity = self._dmm.query("*IDN?").strip()
                if identity != expected_identity:
                    raise RuntimeError("DMM identity mismatch after draining pending response")
                logger.info("DM3068 pending response drained; retaining VISA session")
                return
            except _Stopped:
                raise
            except Exception:
                logger.warning("DM3068 drain failed; rebuilding VISA session", exc_info=True)
        else:
            try:
                recovery = self._dmm.recover_usb(force_reset=force_reset)
                logger.warning("DM3068 USB transport recovery: %r", recovery)
                self._checkStop()
                if not recovery['reopen']:
                    identity = self._dmm.query('*IDN?').strip()
                    if identity != expected_identity:
                        raise RuntimeError('DMM identity mismatch after USB clear')
                    return
            except _Stopped:
                raise
            except Exception as exc:
                self._checkDisconnect(exc, "USB recovery")
                logger.warning("DM3068 USB transport recovery failed", exc_info=True)
        self._checkStop()
        self._discardFailedSession()
        self._checkStop()
        if expected_resource:
            self._requiredMeter = (expected_resource, expected_identity)
        if (expected_resource or '').upper().startswith('USB'):
            # Reopen only the meter that was in use, even during a bus reset.
            time.sleep(0.5)
            self._checkStop()
            connected = self._connectDmm(pinned_resource=expected_resource)
        elif expected_resource:
            connected = self._connectDmm(pinned_resource=expected_resource)
        else:
            connected = self._connectDmm()
        if not connected:
            raise RuntimeError("DM3068 reconnection failed")
        if self._dmmIdn != expected_identity:
            self._discardFailedSession()
            raise RuntimeError("DMM identity mismatch after reconnection")

    async def _measurePointAttempt(self, ch, curr_mode, is_ac, amplitude, commands, *,
                            frequency_hz=50.0, calibrated=False, snapshot=None,
                            settle_sec=5.0, sample_sec=10.0, progress_start=0.0, progress_span=1.0):
        self._checkStop()
        minimum = self._options.get("minSamples", 5)
        if isinstance(minimum, bool) or not isinstance(minimum, int) or minimum < 2:
            raise ValueError("minSamples must be an integer >= 2")
        measurement_mode = ("current_shunt" if curr_mode == 0 else "current_direct") if ch in HWConfig.I_CHANNELS else "voltage_direct"
        quantity = "CURR" if measurement_mode == "current_direct" else "VOLT"
        dm3068 = self._dmmModel == "DM3068"
        read_command = f":MEAS:{quantity}:{'AC' if is_ac else 'DC'}?" if self._dmmModel in self._RIGOL_NATIVE_MODELS else ":READ?"
        if self._dmmModel == "MP730889":
            read_command = self._mpReadCommand()
        context = (f"model={self._dmmModel}, ch={HWConfig.UnmapChannel(ch)}, "
                   f"mode={measurement_mode}, function={'AC' if is_ac else 'DC'}, "
                   f"config={commands!r}")
        if not dm3068:
            context += f", query={read_command}"
        logger.info("DMM measurement: %s, resource=%r, idn=%r, requested=%s, frequency=%s",
                    context, self._dmmResource, self._dmmIdn, amplitude, frequency_hz)
        self._setAmplifier(False)
        await self._resetFpga()
        try:
            await self._io(self._configureDmm, commands, is_ac)
        except _Stopped:
            raise
        except Exception as exc:
            if self._dmmModel not in self._SUPPORTED_MODELS:
                raise
            self._checkDisconnect(exc, context)
            if (dm3068 or self._dmmResource) and self._isVisaTimeout(exc):
                raise _PointQueryTimeout(
                    f"DMM configuration timeout; {context}; {exc}; "
                    "output disabled; point discarded") from exc
            await self._io(self._discardFailedSession)
            raise RuntimeError(f"DMM configuration failed; {context}; {exc}; output disabled") from exc
        self._checkStop()
        frequency = HWConfig.ConvertFreqToReg(frequency_hz) / HWConfig.FREQ
        if calibrated:
            target = await self._outputCalib(ch, amplitude, is_ac, frequency, snapshot)
        else:
            scale = (HWConfig.CURRENT if ch in HWConfig.I_CHANNELS else HWConfig.VOLTAGE) / 65536
            reg16 = round(amplitude * (math.sqrt(2) if is_ac else 1) * scale)
            if is_ac:
                await self._outputAc(ch, reg16, frequency)
            else:
                await self._outputDc(ch, reg16)
            target = reg16 / scale / (math.sqrt(2) if is_ac else 1)
        self._checkStop()
        impedance = self._shuntImpedance(frequency, is_ac) if ch in HWConfig.I_CHANNELS and curr_mode == 0 else None
        self._setAmplifier(True)
        started = time.monotonic()
        details = {"ch": HWConfig.UnmapChannel(ch), "frequencyHz": frequency if is_ac else 0.0,
                   "stage": "verify" if calibrated else "measure"}
        while time.monotonic() - started < settle_sec:
            self._checkStop()
            self._sendStatus(min(99, int(progress_start)), **details)
            await asyncio.sleep(0.2)
        samples = []
        last_raw = None
        last_error = None
        nonpositive_count = 0
        check_current = (self._dmmModel == "MP730889" and measurement_mode == "current_direct"
                         and amplitude != 0)
        missing_current = 0
        polls = not_ready = 0
        started = time.monotonic()
        # 20 PLC/auto-zero and USB latency can yield fewer than five readings
        # during the legacy 3 s verify window. Allow bounded time to finish them.
        sample_limit = sample_sec + max(5.0, minimum * 1.0)
        while (time.monotonic() - started < sample_sec or
               (len(samples) < minimum and time.monotonic() - started < sample_limit)):
            self._checkStop()
            query_failed = False
            polls += 1
            delay = self._DM3068_POLL if dm3068 else 0.2
            try:
                try:
                    raw = await self._io(self._readDmm, read_command)
                except Exception:
                    query_failed = True
                    raise
                self._checkStop()
                if dm3068:
                    if raw is None:
                        delay = self._DM3068_NOT_READY[not_ready]
                        not_ready = min(not_ready + 1, len(self._DM3068_NOT_READY) - 1)
                    else:
                        not_ready = 0
                last_raw = str(raw)[:160] if raw is not None else ":MEAS?=FALSE (no new reading)"
                values = self._parseReadings(raw) if raw is not None else []
                if impedance is not None:
                    values = [value / impedance for value in values]
                if is_ac:
                    nonpositive_count += sum(value <= 0 for value in values)
                    values = [value for value in values if value > 0]
                if check_current:
                    # DC zero is a legitimate calibration point only at zero output.
                    if not values or values[0] == 0:
                        missing_current += 1
                        samples.clear()  # Never fit across a break in the loop.
                        values = []
                    else:
                        missing_current = 0
                samples.extend(values)
                if dm3068:
                    logger.debug("DM3068 ch=%s poll=%d valid=%d raw=%r wait_ms=%.0f",
                                 details["ch"], polls, len(samples), last_raw, delay * 1000)
                value = round(values[-1], 6) if values else None
            except _Stopped:
                raise
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if query_failed and self._dmmModel in self._SUPPORTED_MODELS:
                    # A timed-out query may still be pending in the instrument.
                    # Do not pile more queries onto it while current flows.
                    # Discard this point even if earlier readings were valid.
                    self._setAmplifier(False)
                    logger.error("DMM query failed: %s; poll=%d valid=%d previous_raw=%r; %s",
                                 context, polls, len(samples), last_raw, last_error)
                    self._checkDisconnect(exc, f"{context}; target={target}; valid={len(samples)}")
                    if (dm3068 or self._dmmResource) and self._isVisaTimeout(exc):
                        raise _PointQueryTimeout(
                            f"DMM query timeout; {context}; valid={len(samples)}; "
                            f"{last_error}; output disabled; point discarded") from exc
                    await self._io(self._discardFailedSession)
                    raise RuntimeError(f"DMM query failed; {context}; valid={len(samples)}; {last_error}; "
                                       "output disabled, VISA session closed") from exc
                logger.warning("DMM read error: %s; raw=%r; %s", context, last_raw, last_error)
                value = None
            if missing_current >= 10:
                self._setAmplifier(False)
                raise ValueError(
                    f"MP730889 ch={details['ch']} {amplitude:g} A: no current for 10 samples; "
                    f"output disabled. Check 10 A/COM, selected phase, current loop, fuse and Run/Stop. "
                    f"Last reading={last_raw!r}; {context}")
            fraction = min(1.0, (time.monotonic() - started) / sample_sec)
            self._sendStatus(min(99, int(progress_start + progress_span * fraction)), value, **details)
            await asyncio.sleep(delay)
        self._setAmplifier(False)
        self._checkStop()
        if len(samples) < minimum:
            raise ValueError(f"Too few valid samples: {len(samples)} < {minimum}; {context}; "
                             f"last_raw={last_raw!r}; AC zero/nonpositive readings={nonpositive_count}; "
                             f"last_error={last_error or 'none'}")
        mean = statistics.mean(samples)
        variance = statistics.pvariance(samples, mean)
        logger.info("Cal ch=%s f=%.6f target=%.8f mean=%.8f var=%.3e N=%s",
                    ch, frequency if is_ac else 0, target, mean, variance, len(samples))
        return mean, variance, len(samples), target

    def _commands(self, ch, curr_mode, is_ac, amplitude, frequency_hz=50.0):
        suffix = "AC" if is_ac else "DC"
        if self._dmmModel == "MP730889":
            if is_ac and not 20 - 1 / HWConfig.FREQ <= frequency_hz <= 1000 + 1 / HWConfig.FREQ:
                raise ValueError("MP730889 requires 20-1000 Hz")
            value = abs(amplitude)
            if ch in HWConfig.I_CHANNELS and curr_mode != 0:
                # Keep all direct points on the 10 A jack, including zero.
                if not value <= 7:
                    raise ValueError("MP730889 continuous direct measurement limited to 7 A")
                return [f":CONF:CURR:{suffix} {5 if value <= 5 else 10}"]
            if ch in HWConfig.I_CHANNELS:
                value *= self._shuntImpedance(frequency_hz, is_ac)
            ranges = (0.5, 5, 50, 500, 750) if is_ac else (0.05, 0.5, 5, 50, 500, 1000)
            for limit in ranges:
                if value <= limit:
                    return [f":CONF:VOLT:{suffix} {limit}"]
            raise ValueError("MP730889 voltage exceeds range")
        if self._dmmModel in self._CONF_READ_MODELS and ch in HWConfig.I_CHANNELS and curr_mode != 0 and abs(amplitude) > 3:
            raise ValueError(f"{self._dmmModel} direct-current measurement is limited to 3 A (RMS for AC)")
        if self._dmmModel in self._RIGOL_NATIVE_MODELS:
            # DM3058/E and DM3068 native MEAS parameters are indices, NOT V/A.
            # Keep direct current on the 2/10 A high-current ranges, including
            # DC zero (DM3068's lower ranges have a separate 250 mA fuse).
            direct_current = ch in HWConfig.I_CHANNELS and curr_mode != 0
            value = abs(amplitude)
            if ch in HWConfig.I_CHANNELS and not direct_current:
                value *= self._shuntImpedance(frequency_hz, is_ac)
            ranges = (2, 10) if direct_current else (0.2, 2, 20, 200, 750 if is_ac else 1000)
            selected = next((r for r in ranges if value <= r), None)
            if selected is None:
                raise ValueError(f"Measurement exceeds {self._dmmModel} range")
            if not is_ac and amplitude == 0 and ch not in HWConfig.I_CHANNELS:
                selected = 2  # DC offset headroom; direct current already uses 2 A.
            quantity = "CURR" if direct_current else "VOLT"
            range_index = (4 if selected == 2 else 5) if direct_current else ranges.index(selected)
            if direct_current and is_ac and self._dmmModel in {"DM3058", "DM3058E"}:
                range_index -= 2  # DM3058/E AC has no 200 uA / 2 mA ranges.
            return [f":FUNC:{quantity}:{suffix}", ":MEAS MANU",
                    f":MEAS:{quantity}:{suffix} {range_index}"]
        if ch in HWConfig.I_CHANNELS:
            if curr_mode == 0:
                voltage = abs(amplitude) * self._shuntImpedance(frequency_hz, is_ac)
                ranges = (0.1, 1, 10, 100, 750 if is_ac else 1000)
                selected = next((r for r in ranges if voltage * 1.05 <= r * (1.2 if r != ranges[-1] else 1)), None)
                if selected is None:
                    raise ValueError("Shunt voltage exceeds multimeter range")
                return [f":CONF:VOLT:{suffix} {selected}"]
            # Keep every Fluke point on the 10 A input, including zero.
            if self._dmmModel in self._FLUKE_MODELS:
                return [f":CONF:CURR:{suffix} 3"]
            if self._dmmModel == "34401A":
                return [f":CONF:CURR:{suffix} {1 if abs(amplitude) <= 1 else 3}"]
            if not is_ac and amplitude == 0:
                return [":CONF:CURR:DC 0.1"]  # Retain legacy zero-offset resolution.
            high_range = 10 if self._dmmModel == "DM858" else 3
            return [f":CONF:CURR:{suffix} {1 if abs(amplitude) <= 1 else high_range}"]
        if is_ac:
            return [f":CONF:VOLT:AC {10 if abs(amplitude) <= 10 else 100 if abs(amplitude) <= 100 else 750}"]
        return [f":CONF:VOLT:DC {1 if amplitude == 0 else 10 if abs(amplitude) <= 10 else 100 if abs(amplitude) <= 100 else 1000}"]

    async def _runCalibration(self, ch, curr_mode):
        is_current = ch in HWConfig.I_CHANNELS
        ac = 0.5 if is_current else 57.735
        dc = 0.5 if is_current else 100.0
        results = []
        for index, (is_ac, amplitude) in enumerate(((True, ac), (False, 0.0), (False, dc), (False, -dc))):
            results.append(await self._measurePoint(
                ch, curr_mode, is_ac, amplitude, self._commands(ch, curr_mode, is_ac, amplitude),
                sample_sec=30 if is_current else 10, progress_start=index * 24, progress_span=24,
            ))
        ac_result, zero, positive, negative = results
        gain, offset = self._wls_fit(
            positive[3], negative[3], zero[3], positive[0], negative[0], zero[0],
            positive[1], negative[1], zero[1],
        )
        ac_gain = ac_result[0] / ac_result[3]
        if not 0.5 <= abs(gain) <= 1.5 or not 0.5 <= ac_gain <= 1.5:
            raise ValueError(f"Abnormal gains: DC={gain}, AC={ac_gain}; check amplifier/wiring")
        self._checkStop()
        self._saveCalib(ch, -offset / gain, 1 / gain, 1 / ac_gain)
        self._sendStatus(100, revision=calib.GetSnapshot().revision)

    def _loadFrequencyData(self):
        try:
            with open(self._frequency_path, encoding="utf-8") as stream:
                data = json.load(stream)
        except FileNotFoundError:
            data = Calibration.EmptyFrequencyData()
        Calibration.ValidateFrequencyData(data)
        return data

    def _saved(self):
        if not calib.LoadCalib():
            raise RuntimeError("Saved calibration could not be reloaded")
        if self._onSaved:
            self._onSaved()

    def _saveCalib(self, ch, bias, f_dc, f_ac):
        # Never replace all other channels with {} on a read failure.
        with open(self._calib_path, encoding="utf-8") as stream:
            original = json.load(stream)
        Calibration.ValidateLegacy(original)
        self._loadFrequencyData()
        data = copy.deepcopy(original)
        data[str(ch)] = [round(bias, 8), round(f_dc, 8), round(f_ac, 8)]
        Calibration.ValidateLegacy(data)
        Calibration.AtomicWriteJson(self._calib_path + ".bak", original)
        Calibration.AtomicWriteJson(self._calib_path, data)
        self._saved()

    def _frequencies(self, default=None):
        if self._dmmModel == "MP730889" and default is None:
            default = [freq for freq in self.DEFAULT_FREQUENCIES if freq <= 1000]
        values = self._options.get("frequenciesHz", default if default is not None else self.DEFAULT_FREQUENCIES)
        if not isinstance(values, (list, tuple)) or len(values) < 2:
            raise ValueError("frequenciesHz needs at least two points")
        requested = sorted({Calibration._number(value, "frequency") for value in values})
        if len(requested) < 2 or not 0 < requested[0] or requested[-1] > Calibration.MAX_CALIBRATION_HZ + 1 / HWConfig.FREQ:
            raise ValueError("Frequency points must be distinct and in (0, 3000] Hz")
        quantized = [HWConfig.ConvertFreqToReg(value) / HWConfig.FREQ for value in requested]
        if quantized[0] < 20 - 1 / HWConfig.FREQ or any(a >= b for a, b in zip(quantized, quantized[1:])):
            raise ValueError("AC points must be >= 20 Hz and distinct after DDS quantization")
        if self._dmmModel == "MP730889" and requested[-1] > 1000 + 1 / HWConfig.FREQ:
            raise ValueError("MP730889 requires 20-1000 Hz")
        return quantized

    def _frequencyOptions(self, ch, curr_mode):
        if self._dmmModel not in self._SUPPORTED_MODELS:
            raise ValueError(f"Frequency calibration requires RIGOL DM858/DM858E/DM3058/DM3058E/DM3068, Agilent/Keysight 34401A/34410A/34411A/L4411A/34460A/34461A/34465A, Fluke 8845A/8846A or Multicomp Pro MP730889; connected *IDN?={self._dmmIdn!r}")
        amplitude = Calibration._number(self._options.get("referenceRms", 0.5 if ch in HWConfig.I_CHANNELS else 57.735), "referenceRms")
        if amplitude <= 0:
            raise ValueError("referenceRms must be positive")
        if ch in HWConfig.I_CHANNELS and curr_mode != 0:
            maximum = 3 if self._dmmModel in self._CONF_READ_MODELS | {"DM858E"} else 7
            if amplitude > maximum:
                raise ValueError(f"Automatic direct-current measurement is limited to {maximum} A RMS")
        settle = Calibration._number(self._options.get("settleMs", 5000), "settleMs") / 1000
        sample = Calibration._number(self._options.get("sampleMs", 30000 if ch in HWConfig.I_CHANNELS else 10000), "sampleMs") / 1000
        tolerance = Calibration._number(self._options.get("maxErrorPct", 2.0), "maxErrorPct")
        if settle < 3.1 or sample <= 0 or tolerance <= 0:
            raise ValueError("Need settleMs >= 3100, sampleMs > 0, maxErrorPct > 0")
        return amplitude, settle, sample, tolerance

    async def _runFrequencyCalibration(self, ch, curr_mode):
        frequencies = self._frequencies()
        amplitude, settle, sample, tolerance = self._frequencyOptions(ch, curr_mode)
        points = []
        for index, frequency in enumerate(frequencies):
            mean, variance, count, target = await self._measurePoint(
                ch, curr_mode, True, amplitude,
                self._commands(ch, curr_mode, True, amplitude, frequency), frequency_hz=frequency,
                settle_sec=settle, sample_sec=sample,
                progress_start=index * 50 / len(frequencies), progress_span=50 / len(frequencies),
            )
            gain = mean / target
            if not math.isfinite(gain) or not 0.2 <= gain <= 2.0:
                raise ValueError(f"Abnormal AC gain {gain} at {frequency} Hz")
            points.append({"freqHz": frequency, "factorAc": 1 / gain,
                           "measuredRms": mean, "rawTargetRms": target,
                           "variance": variance, "sampleCount": count})
        candidate = calib.WithAcCurve(ch, points)
        for index, frequency in enumerate(frequencies):
            result = await self._measurePoint(
                ch, curr_mode, True, amplitude,
                self._commands(ch, curr_mode, True, amplitude, frequency), frequency_hz=frequency,
                calibrated=True, snapshot=candidate, settle_sec=settle, sample_sec=sample,
                progress_start=50 + index * 49 / len(frequencies), progress_span=49 / len(frequencies),
            )
            error = self._reportVerification(ch, True, amplitude, frequency, result)
            if error > tolerance:
                raise ValueError(f"Verification failed at {frequency} Hz: {error:.3f}% > {tolerance}%")
        self._checkStop()
        data = self._loadFrequencyData()
        original = copy.deepcopy(data)
        data["channels"][str(ch)] = {
            "points": points, "referenceRms": amplitude,
            "measurement": {
                "mode": "current_shunt" if ch in HWConfig.I_CHANNELS and curr_mode == 0 else "current_direct" if ch in HWConfig.I_CHANNELS else "voltage_direct",
                "instrumentModel": self._dmmModel, "instrumentIdn": self._dmmIdn,
                "shuntProfile": self._options.get("shuntProfile"),
                "shuntOhms": self._options.get("shuntOhms", 0.075),
                "shuntAcModel": "supplied_impedance" if (self._options.get("shuntProfile") or {}).get("points") else "assumed_resistive",
                "loadDescription": self._options.get("loadDescription"),
                "completedUtc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            },
        }
        Calibration.ValidateFrequencyData(data)
        with open(self._calib_path, encoding="utf-8") as stream:
            Calibration.ValidateLegacy(json.load(stream))
        Calibration.AtomicWriteJson(self._frequency_path + ".bak", original)
        Calibration.AtomicWriteJson(self._frequency_path, data)
        self._saved()
        self._sendStatus(100, stage="saved", revision=calib.GetSnapshot().revision)

    def _reportVerification(self, ch, is_ac, requested, frequency, result):
        mean, variance, count, target = result
        error = abs(mean - target) / abs(target) * 100 if target else 0.0
        self._send({
            "module": "autoCal", "type": "verifyPoint",
            "target": round(target, 4), "measured": round(mean, 4), "error": round(error, 2),
            "requested": requested, "frequencyHz": frequency if is_ac else 0.0,
            "ch": HWConfig.UnmapChannel(ch), "unit": "A" if ch in HWConfig.I_CHANNELS else "V",
            "amplitudeConvention": "rms" if is_ac else "dc",
            "sampleCount": count, "variance": variance,
        })
        return error

    async def _startVerify(self, msg, *, _reserved_ch=None):
        ch = self._begin(msg) if _reserved_ch is None else _reserved_ch
        if ch is None:
            return
        try:
            self._checkStop()
            if not calib.LoadCalib():
                raise RuntimeError("Cannot verify invalid calibration files")
            if not await self._io(self._connectDmm):
                return
            self._checkStop()
            mode = msg.get("calibrationMode", "ac_frequency" if "frequenciesHz" in msg else "legacy")
            if mode == "legacy":
                await self._runVerify(ch, msg.get("currMode", 0))
            elif mode == "ac_frequency":
                snapshot = calib.GetSnapshot()
                curve = snapshot.acCurves[ch]
                if not curve:
                    raise ValueError("This channel has no AC frequency calibration")
                frequencies = self._frequencies([point[0] for point in curve])
                amplitude, settle, sample, _ = self._frequencyOptions(ch, msg.get("currMode", 0))
                for index, frequency in enumerate(frequencies):
                    if not curve[0][0] <= frequency <= curve[-1][0]:
                        raise ValueError("Verification frequency is outside the calibrated range")
                    result = await self._measurePoint(
                        ch, msg.get("currMode", 0), True, amplitude,
                        self._commands(ch, msg.get("currMode", 0), True, amplitude, frequency),
                        frequency_hz=frequency, calibrated=True, snapshot=snapshot,
                        settle_sec=settle, sample_sec=sample,
                        progress_start=index * 99 / len(frequencies), progress_span=99 / len(frequencies),
                    )
                    self._reportVerification(ch, True, amplitude, frequency, result)
                self._sendStatus(100, stage="verified", revision=snapshot.revision)
            else:
                raise ValueError("calibrationMode must be legacy or ac_frequency")
        except _Stopped:
            self._sendStatus(0, stage="stopped")
        except Exception as exc:
            logger.error("Verify error: %s", exc, exc_info=True)
            self._sendError(f"Verify exception: {exc}")
        finally:
            await self._finish()

    async def _runVerify(self, ch, curr_mode):
        levels = (0.2, 1.1, 2.0) if ch in HWConfig.I_CHANNELS else (10.0, 60.0, 110.0)
        points = [(True, value) for value in levels]
        points.extend((False, value * sign) for value in levels for sign in (1, -1))
        snapshot = calib.GetSnapshot()
        for index, (is_ac, amplitude) in enumerate(points):
            result = await self._measurePoint(
                ch, curr_mode, is_ac, amplitude, self._commands(ch, curr_mode, is_ac, amplitude),
                calibrated=True, snapshot=snapshot, sample_sec=3.0,
                progress_start=index * 99 / len(points), progress_span=99 / len(points),
            )
            self._reportVerification(ch, is_ac, amplitude, 50.0, result)
        self._sendStatus(100, stage="verified", revision=snapshot.revision)
