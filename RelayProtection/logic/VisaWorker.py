"""Crash-contained VISA RPC. This entry never imports serial/GPIO or the engine."""
import faulthandler
import json
import logging
import os
from pathlib import Path
import queue
import re
import struct
import subprocess
import sys
import threading
import time

ATTRIBUTES = {'timeout', 'read_termination', 'write_termination', 'baud_rate', 'data_bits', 'parity', 'stop_bits'}
FRAME = 'RELAY_VISA_1:'
logger = logging.getLogger('AutoCal')


class VisaOperationError(RuntimeError):
    """Keep the driver's exception details across the process boundary."""

    def __init__(self, reply):
        self.error_code = reply.get('error_code')
        self.errno = reply.get('errno')
        self.backend_error_code = reply.get('backend_error_code')
        self.driver_type = reply.get('error_type')
        self.request_id = reply['id']
        super().__init__(reply.get('error', 'VISA operation failed'))


def usb_resources(root=Path('/sys/bus/usb/devices')):
    """Read USBTMC interface descriptors without loading USB/network VISA drivers."""
    resources = []
    for interface in sorted(root.glob('*:*')):
        device = root / interface.name.split(':', 1)[0]
        try:
            if (int((interface / 'bInterfaceClass').read_text().strip(), 16),
                int((interface / 'bInterfaceSubClass').read_text().strip(), 16)) != (0xfe, 3):
                continue
            vendor = int((device / 'idVendor').read_text().strip(), 16)
            product = int((device / 'idProduct').read_text().strip(), 16)
            serial = (device / 'serial').read_text().strip()
            number = int((interface / 'bInterfaceNumber').read_text().strip(), 16)
            if re.fullmatch(r'[A-Za-z0-9_.-]+', serial):
                resources.append(f'USB0::0x{vendor:04X}::0x{product:04X}::{serial}::{number}::INSTR')
        except (ValueError, OSError):
            continue
    return resources

class ResourceManager:
    def __init__(self):
        command = [str(Path(sys.argv[0]).resolve()), '--visa-worker'] if '__compiled__' in globals() else [sys.executable, str(Path(__file__).resolve()), '--serve']
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, encoding='utf-8', errors='replace', bufsize=1)
        self.responses = queue.Queue()
        self._lock = threading.RLock()
        self._sequence = 0
        self._retired = False
        self._last_ok = None
        threading.Thread(target=self._read, daemon=True).start()

    @property
    def alive(self):
        return not self._retired and self.process.poll() is None

    def _read(self):
        try:
            for line in self.process.stdout:
                if line.startswith(FRAME):
                    self.responses.put(json.loads(line[len(FRAME):]))
        except (ValueError, OSError):
            pass
        finally:
            self.responses.put(None)

    def call(self, action, **fields):
        # Only one outstanding request may consume this pipe's next reply.
        with self._lock:
            self._sequence += 1
            request = {'id': self._sequence, 'action': action, **fields}
            started = time.monotonic()
            detail = fields.get('command', fields.get('name', fields.get('resource', '')))
            logger.debug('VISA tx pid=%d id=%d action=%s detail=%r time=%.3f',
                         self.process.pid, self._sequence, action, detail, time.time())
            try:
                reply = self._exchange(request)
            except Exception:
                logger.exception('VISA IPC failure pid=%d id=%d action=%s detail=%r elapsed_ms=%.1f last_ok=%r',
                                 self.process.pid, self._sequence, action, detail,
                                 (time.monotonic() - started) * 1000, self._last_ok)
                raise
            elapsed = (time.monotonic() - started) * 1000
            if not reply['ok']:
                logger.error('VISA error pid=%d id=%d action=%s detail=%r elapsed_ms=%.1f '
                             'driver_ms=%s type=%s code=%s error=%r last_ok=%r alive=%s',
                             self.process.pid, self._sequence, action, detail, elapsed,
                             reply.get('driver_ms'), reply.get('error_type'), reply.get('error_code'),
                             reply.get('error'), self._last_ok, self.alive)
                raise VisaOperationError(reply)
            self._last_ok = (self._sequence, action, detail)
            logger.debug('VISA rx pid=%d id=%d elapsed_ms=%.1f driver_ms=%s raw=%.160r',
                         self.process.pid, self._sequence, elapsed, reply.get('driver_ms'), reply.get('value'))
            return reply.get('value')

    def _exchange(self, request):
        action = request['action']
        if not self.alive:
            raise RuntimeError(f'VISA worker exited before {action}; exit={self.process.returncode}')
        try:
            self.process.stdin.write(json.dumps(request) + '\n')
            self.process.stdin.flush()
            # A native operation (including clear_halt) may ignore its timeout.
            # Never leave output waiting for the general 25 s IPC watchdog.
            reply = self.responses.get(timeout=5 if request.get('dm3068_usb') or action == 'list' else 25)
        except (OSError, queue.Empty) as exc:
            if isinstance(exc, queue.Empty) and request.get('dm3068_usb'):
                # Prevent reuse immediately. Let AutoCal turn output off before
                # waiting for the dead worker and closing its pipes.
                self._retired = True
                self.process.kill()
                raise _UsbQueryTimeout('DM3068 USB worker exceeded 5 s; worker retired') from exc
            self.close()
            raise RuntimeError(f'VISA worker timed out or disconnected during {action}; no measurement accepted') from exc
        if reply is None:
            try:
                status = self.process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                status = 'protocol closed while process still running'
            self.close()
            raise RuntimeError(f'VISA worker exited during {action}; exit={status}; see service journal')
        if (not isinstance(reply, dict) or reply.get('id') != request['id']
                or not isinstance(reply.get('ok'), bool)):
            self.close()
            raise RuntimeError(f'Invalid VISA response for {action} id={request["id"]}; worker discarded')
        return reply

    def list_resources(self):
        # sysfs descriptors and the serial number can appear at different
        # times during USB re-enumeration. Never scan unrelated buses first.
        for delay in (0, 0.2, 0.4, 0.8):
            if delay:
                time.sleep(delay)
            usb = usb_resources()
            if usb:
                return usb

        # A native discovery crash must not kill the measurement worker or
        # discard resources already found by another backend.
        found, errors = [], []
        for bus in ('usb', 'gpib', 'asrl', 'tcpip'):
            if bus == 'gpib' and sys.platform.startswith('linux') and not any(Path('/dev').glob('gpib*')):
                continue  # linux-gpib has no local board to probe
            for attempt in range(2):
                probe = ResourceManager()
                try:
                    found.extend(probe.call('list', bus=bus))
                    break
                except RuntimeError as exc:
                    logger.warning('VISA discovery failed on %s: %s', bus, exc)
                    if attempt or probe.alive or probe.process.returncode not in (-11, 139):
                        errors.append(f'{bus}: {exc}')
                        break
                    # Retry a native crash once in a fresh process, never
                    # replay a measurement, configuration or output command.
                    time.sleep(0.2)
                finally:
                    probe.close()
            usb = usb_resources()
            if usb:
                return usb
        if not found and errors:
            raise RuntimeError('No VISA instruments found. Discovery errors: ' + '; '.join(errors))
        return list(dict.fromkeys(found))

    def open_resource(self, resource):
        dm3068_usb = self.call('open', resource=resource)
        return Instrument(self, dm3068_usb)

    def close(self):
        with self._lock:
            if self.alive:
                self.process.kill()
            self.process.wait(timeout=5)
            for pipe in (self.process.stdin, self.process.stdout):
                if pipe:
                    pipe.close()

class Instrument:
    def __init__(self, manager, dm3068_usb=False):
        object.__setattr__(self, '_manager', manager)
        object.__setattr__(self, '_dm3068_usb', dm3068_usb)

    def __setattr__(self, name, value):
        if name not in ATTRIBUTES:
            raise AttributeError(name)
        self._manager.call('set', name=name, value=value)

    def query(self, command):
        if self._dm3068_usb and command in _DM3068_QUERIES:
            return self._manager.call('query', command=command, dm3068_usb=True)
        return self._manager.call('query', command=command)

    def write(self, command):
        return self._manager.call('write', command=command)

    def read(self):
        """Receive a pending response without sending another SCPI query."""
        return self._manager.call('read')

    def recover_usb(self, force_reset=False):
        return self._manager.call('recover_usb', force_reset=force_reset)

    def close(self):
        return self._manager.call('close')


def _trace(event, **fields):
    # Diagnostics must neither touch stdout's RPC framing nor affect I/O.
    try:
        print('VISA_LOWLEVEL ' + json.dumps(dict(event=event, pid=os.getpid(),
              time=time.time(), **fields), default=str), file=sys.stderr, flush=True)
    except Exception:
        pass


def _byteInfo(value):
    if isinstance(value, (bytes, bytearray, memoryview)) or hasattr(value, 'tobytes'):
        raw = bytes(value)
        info = {'bytes': len(raw), 'head_hex': raw[:64].hex(),
                'tail_hex': raw[-16:].hex()}
        if len(raw) >= 12 and raw[0] in (1, 2):
            info['usbtmc'] = {'message': raw[0], 'tag': raw[1],
                              'tag_inverse_ok': (raw[1] ^ raw[2]) == 255,
                              'transfer_size': int.from_bytes(raw[4:8], 'little'),
                              'attributes': raw[8], 'eom': bool(raw[8] & 1)}
        return info
    return {'value': repr(value)[:256]}


def _installTransportTrace(instrument, context):
    """Observe actual backend bytes/status and USB transfers, without extra I/O."""
    if os.environ.get('RELAY_VISA_TRACE') != '1':
        return
    def wrap(obj, name, layer):
        original = getattr(obj, name, None)
        if not callable(original):
            return
        def traced(*args, **kwargs):
            started = time.monotonic()
            try:
                result = original(*args, **kwargs)
            except Exception as exc:
                _trace('error', **context, layer=layer, operation=name,
                       elapsed_ms=round((time.monotonic()-started)*1000, 3),
                       arguments=repr(args[:5])[:256], timeout=kwargs.get('timeout'),
                       error=repr(exc), errno=getattr(exc, 'errno', None))
                raise
            try:
                data = result[0] if layer == 'visa-session' and isinstance(result, tuple) else result
                info = _byteInfo(args[0]) if name == 'write' and args else _byteInfo(data)
                if layer == 'usb-control':
                    info['args'] = repr(args[:5])[:256]
                if layer == 'visa-session' and isinstance(result, tuple):
                    info['status'] = str(result[-1])
                _trace('return', **context, layer=layer, operation=name,
                       elapsed_ms=round((time.monotonic()-started)*1000, 3), **info)
            except Exception:
                pass
            return result
        try:
            setattr(obj, name, traced)
            _trace('hook', **context, layer=layer, operation=name)
        except Exception as exc:
            _trace('hook-unavailable', **context, layer=layer, operation=name, error=repr(exc))
    try:
        session = instrument.visalib.sessions[instrument.session]
        wrap(session, 'read', 'visa-session')
        wrap(session, 'write', 'visa-session')
        interface = getattr(session, 'interface', None)
        for attr in ('usb_recv_ep', 'usb_send_ep'):
            endpoint = getattr(interface, attr, None)
            if endpoint is not None:
                wrap(endpoint, 'read' if attr == 'usb_recv_ep' else 'write', attr)
        device = getattr(interface, 'usb_dev', None)
        if device is not None:
            wrap(device, 'ctrl_transfer', 'usb-control')
    except Exception as exc:
        _trace('hook-unavailable', **context, layer='transport', error=repr(exc))

def _remainingMs(deadline, limit):
    remaining = int((deadline - time.monotonic()) * 1000)
    if remaining < 1:
        raise TimeoutError('USBTMC deadline exceeded')
    return min(remaining, limit)


def _waitWithin(deadline, seconds):
    if time.monotonic() + seconds >= deadline:
        raise TimeoutError('Insufficient USBTMC recovery time')
    time.sleep(seconds)


def _recoverUsb(instrument, context, force_reset=False, *, query_deadline=None, abort_tag=None):
    """Clear the current USBTMC transaction. Only an offline recovery may reset.

    A query may spend part of its original budget on a protocol clear. Any
    ambiguity here must propagate to AutoCal before a device reset or reopen.
    """
    interface = instrument.visalib.sessions[instrument.session].interface
    device = interface.usb_dev
    endpoint = interface.usb_recv_ep
    in_query = query_deadline is not None
    if force_reset and in_query:
        raise ValueError('Device reset is forbidden during a query')
    if force_reset:
        _trace('usb-recover-reset', **context, reason='clear did not prevent another point timeout')
        device.reset()
        _trace('usb-recover-result', **context, route='device-reset', reopen=True)
        return {'route': 'device-reset', 'reopen': True}
    deadline = min(query_deadline, time.monotonic() + 0.75) if in_query else time.monotonic() + 4.0
    def control(recipient, request, index, length, value=0):
        timeout = _remainingMs(deadline, 250 if in_query else 500)
        raw = bytes(device.ctrl_transfer(recipient, request, value, index, length, timeout=timeout))
        _trace('usb-recover-status', **context, request=request, raw=raw.hex())
        if len(raw) != length:
            raise RuntimeError('Short USBTMC control response')
        return raw
    def drain():
        try:
            raw = endpoint.read(4096, timeout=_remainingMs(deadline, 100))
            _trace('usb-recover-discard', **context, **_byteInfo(raw))
        except Exception as exc:
            if getattr(exc, 'errno', None) not in (110, -110):
                raise
    try:
        if abort_tag is not None:
            status = control(0xA2, 3, endpoint.bEndpointAddress, 2, abort_tag)
            # This DM3068 can reject INITIATE_ABORT with 80 00 after a lost
            # reply. That is NOT a successful abort. Probe the outstanding
            # state and require a separate, completed clear before reuse.
            if status == b'\x80\x00':
                _trace('usb-abort-rejected', **context, tag=abort_tag)
            elif status[0] not in (1, 0x81, 0x83) or (status[0] == 1 and status[1] != abort_tag):
                raise RuntimeError(f'USBTMC abort failed tag={abort_tag} status={status.hex()}')
            if status[0] == 1:
                drain()
        # Finish a previous abort rather than issuing another INITIATE on 0x83.
        for _ in range(20):
            status = control(0xA2, 4, endpoint.bEndpointAddress, 8)
            if status[0] in (1, 0x82):
                break
            if status[0] != 2:
                raise RuntimeError(f'USBTMC pending abort status={status.hex()}')
            if status[1] & 1:
                drain()
            _waitWithin(deadline, 0.05)
        else:
            raise TimeoutError('USBTMC pending abort did not complete')
        index = interface.usb_intf.index
        status = control(0xA1, 5, index, 1)
        if status[0] not in (1, 0x83):
            raise RuntimeError(f'USBTMC initiate clear status={status.hex()}')
        for _ in range(20):
            status = control(0xA1, 6, index, 2)
            if status[0] == 1:
                _remainingMs(deadline, 500)
                interface.usb_send_ep.clear_halt()
                _remainingMs(deadline, 500)
                _trace('usb-recover-result', **context, route='clear', reopen=False)
                return {'route': 'clear', 'reopen': False}
            if status[0] != 2:
                raise RuntimeError(f'USBTMC check clear status={status.hex()}')
            if status[1] & 1:
                drain()
            _waitWithin(deadline, 0.05)
        raise TimeoutError('USBTMC clear did not complete')
    except Exception as exc:
        if in_query or getattr(exc, 'errno', None) == 19 or getattr(exc, 'backend_error_code', None) == -4:
            _trace('usb-query-clear-failed', **context, reason=repr(exc))
            raise
        _trace('usb-recover-reset', **context, reason=repr(exc))
        device.reset()
        _trace('usb-recover-result', **context, route='device-reset', reopen=True)
        return {'route': 'device-reset', 'reopen': True}


_DM3068_VALUES = {f':MEAS:{function}:{mode}?' for function in ('VOLT', 'CURR')
                  for mode in ('AC', 'DC')}
_DM3068_QUERIES = _DM3068_VALUES | {q[:-1] + ':RANG?' for q in _DM3068_VALUES} | {
    '*IDN?', 'CMDSet?', ':FUNC?', ':TRIG:SOUR?', ':TRIG:AUTO:HOLD?', ':MEAS?'}


def _dm3068Interface(instrument, resource):
    """Opt in only for the actual Rigol USB device and pyvisa-py transport."""
    if not resource.upper().startswith('USB'):
        return None
    try:
        interface = instrument.visalib.sessions[instrument.session].interface
        device = interface.usb_dev
        if (device.idVendor, device.idProduct) == (0x1AB1, 0x0C94) and isinstance(interface._btag, int):
            return interface
    except (AttributeError, KeyError):
        pass
    return None


class _UsbQueryTimeout(TimeoutError):
    error_code = -1073807339


class _LostReply(Exception):
    def __init__(self, reason, abort_tag=None):
        super().__init__(reason)
        self.abort_tag = abort_tag


def _dm3068Frame(raw, tag):
    # A DM3068 identity ending in "11.00\n" has arrived without its first USB
    # packet. Never treat an unframed tail (even a plausible number) as data.
    size = int.from_bytes(raw[4:8], 'little')
    if (len(raw) < 12 or raw[:3] != bytes((2, tag, 255-tag)) or not raw[8] & 1
            or not 0 < size <= 256 or not 12 + size <= len(raw) <= 15 + size):
        raise _LostReply(f'invalid USBTMC frame tag={tag} bytes={len(raw)} head={raw[:16].hex()}')
    try:
        text = raw[12:12+size].decode('ascii').strip()
    except UnicodeDecodeError as exc:
        raise _LostReply('non-ASCII USBTMC response') from exc
    if not text or not text.isprintable():
        raise _LostReply('empty or multiline USBTMC response')
    return text


def _dm3068Read(instrument, interface, command, deadline):
    # Keep the VISA write path and its tag sequence. Inspect the raw response
    # before the backend can discard the header or accept a headerless tail.
    instrument.timeout = _remainingMs(deadline, 750)
    instrument.write(command)
    tag = interface._btag = interface._btag % 255 + 1
    size = 20480  # existing pyvisa-py transfer size, not a shorter device read
    request = struct.pack('<BBBBIBBBB', 2, tag, 255-tag, 0, size, 0, 0, 0, 0)
    if interface.usb_send_ep.write(request, timeout=_remainingMs(deadline, 500)) != len(request):
        raise _UsbQueryTimeout('Short USBTMC read request')
    endpoint = interface.usb_recv_ep
    packet = endpoint.wMaxPacketSize
    count = ((size + 12) // packet + 1) * packet
    try:
        raw = bytes(endpoint.read(count, timeout=_remainingMs(deadline, 750)))
    except OSError as exc:
        if getattr(exc, 'errno', None) not in (110, -110) and not isinstance(exc, TimeoutError):
            raise
        raise _LostReply(f'Bulk-IN timeout tag={tag}', tag) from exc
    _remainingMs(deadline, 1)
    return _dm3068Frame(raw, tag)


def _dm3068Query(instrument, interface, command, context):
    """Retry only scoped, read-only queries with a verified transaction boundary."""
    if command not in _DM3068_QUERIES:
        raise ValueError('Unexpected DM3068 USB query')
    original_timeout = instrument.timeout
    start = time.monotonic()
    deadline = start + min(4.75, original_timeout / 1000)
    try:
        for attempt in range(1, 5):
            try:
                if attempt > 1 and (command in _DM3068_VALUES or command == ':MEAS?'):
                    # The previous conversion may have been consumed. A new
                    # value must pass the same ready gate as a normal sample.
                    if command in _DM3068_VALUES or attempt > 2:
                        _waitWithin(deadline, 0.22)
                    context['command'] = ':MEAS?'
                    try:
                        ready = _dm3068Read(instrument, interface, ':MEAS?', deadline).upper()
                    finally:
                        context['command'] = command
                    if ready in ('FALSE', '0'):
                        _trace('usb-query-not-ready', **context, attempt=attempt)
                        # A lost sample is still outstanding. Do not let the
                        # sampling window expire successfully on earlier data.
                        if attempt == 4:
                            raise _UsbQueryTimeout('No fresh reading after USB recovery')
                        continue
                    if ready not in ('TRUE', '1'):
                        raise ValueError(f'Invalid DM3068 readiness: {ready!r}')
                    if command == ':MEAS?':
                        result = ready
                    else:
                        _waitWithin(deadline, 0.02)
                        result = _dm3068Read(instrument, interface, command, deadline)
                else:
                    result = _dm3068Read(instrument, interface, command, deadline)
                if command in _DM3068_VALUES and not re.fullmatch(
                        r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?', result):
                    raise ValueError(f'Invalid DM3068 single reading: {result!r}')
                if command == '*IDN?' and not re.fullmatch(
                        r'[^,]*RIGOL[^,]*,\s*DM3068\s*,[^,]+,[^,]+', result, re.I):
                    raise ValueError(f'Unexpected DM3068 USB identity: {result!r}')
                if attempt > 1:
                    _trace('usb-query-recovered', **context, attempt=attempt,
                           elapsed_ms=round((time.monotonic()-start)*1000, 1))
                return result
            except _LostReply as exc:
                _trace('usb-query-lost', **context, attempt=attempt, reason=str(exc))
                if attempt == 4:
                    raise _UsbQueryTimeout(f'{command} exhausted USB attempts: {exc}') from exc
                try:
                    _recoverUsb(instrument, context, query_deadline=deadline, abort_tag=exc.abort_tag)
                except Exception as error:
                    raise _UsbQueryTimeout(f'{command} USB synchronization failed: {error}') from error
                _waitWithin(deadline, 0.05)
    except TimeoutError as exc:
        raise _UsbQueryTimeout(f'DM3068 {command}: {exc}') from exc
    finally:
        instrument.timeout = original_timeout


def main():
    # Native libraries can write directly to fd 1 (not just Python's sys.stdout).
    protocol = os.fdopen(os.dup(1), 'w', encoding='utf-8')
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    faulthandler.enable()
    manager = instrument = dm3068 = None
    trace_context = {}
    try:
        for line in sys.stdin:
            started = time.monotonic()
            request_id = None
            try:
                request = json.loads(line)
                request_id = request.get('id')
                action = request['action']
                trace_context.clear()
                trace_context.update(request_id=request_id, action=action,
                                     command=request.get('command', ''))
                # ping is a packaging/IPC check: no import or hardware enumeration.
                if manager is None and action != 'ping':
                    import pyvisa
                    manager = pyvisa.ResourceManager('@py')
                if action == 'ping':
                    value = 'pong'
                elif action == 'list':
                    # PyVISA's query filter runs AFTER all native drivers
                    # have been scanned. Select the INSTR backend up front.
                    from pyvisa_py.sessions import Session
                    bus = request['bus']
                    value = [name for (interface, kind), backend in Session.iter_valid_session_classes()
                             if interface.name == bus and kind == 'INSTR'
                             for name in backend.list_resources()
                             if name.upper().endswith('::INSTR')]
                elif action == 'open':
                    instrument = manager.open_resource(request['resource'])
                    _installTransportTrace(instrument, trace_context)
                    dm3068 = _dm3068Interface(instrument, request['resource'])
                    value = dm3068 is not None
                    if value:
                        _trace('dm3068-usb-guard', **trace_context)
                elif action == 'set' and request['name'] in ATTRIBUTES:
                    setattr(instrument, request['name'], request['value'])
                    value = None
                elif action == 'query' and dm3068 is not None and request['command'] in _DM3068_QUERIES:
                    value = _dm3068Query(instrument, dm3068, request['command'], trace_context)
                elif action in {'query', 'write'}:
                    value = getattr(instrument, action)(request['command'])
                elif action == 'read':
                    value = instrument.read()
                elif action == 'recover_usb':
                    value = _recoverUsb(instrument, trace_context, request.get('force_reset', False))
                elif action == 'close':
                    if instrument:
                        instrument.close()
                    instrument = dm3068 = None
                    value = None
                else:
                    raise ValueError('Invalid VISA worker operation')
                reply = {'ok': True, 'value': value}
            except Exception as exc:
                # USB synchronization errors can wrap ENODEV inside a timeout.
                # Preserve native evidence even when the outer error is VISA.
                cause, seen = exc, set()
                native = {}
                while cause is not None and id(cause) not in seen:
                    seen.add(id(cause))
                    for key in ('errno', 'backend_error_code'):
                        number = getattr(cause, key, None)
                        if isinstance(number, int):
                            native[key] = number
                    cause = cause.__cause__ or cause.__context__
                code = getattr(exc, 'error_code', None)
                reply = {'ok': False, **native, 'error': str(exc), 'error_type': type(exc).__name__,
                         'error_code': int(code) if isinstance(code, int) else None}
            reply['id'] = request_id
            reply['driver_ms'] = round((time.monotonic() - started) * 1000, 2)
            protocol.write(FRAME + json.dumps(reply) + '\n')
            protocol.flush()
    finally:
        if instrument:
            instrument.close()
        if manager:
            manager.close()

if __name__ == '__main__':
    main()
