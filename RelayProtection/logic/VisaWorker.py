"""Crash-contained VISA RPC. This entry never imports serial/GPIO or the engine."""
import faulthandler
import json
import logging
import os
from pathlib import Path
import queue
import re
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
        self._last_ok = None
        threading.Thread(target=self._read, daemon=True).start()

    @property
    def alive(self):
        return self.process.poll() is None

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
            reply = self.responses.get(timeout=25)
        except (OSError, queue.Empty) as exc:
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
        # Safe sysfs reads only; the fallback enumeration and ALL instrument I/O
        # take place in the isolated child process.
        return usb_resources() or self.call('list')

    def open_resource(self, resource):
        self.call('open', resource=resource)
        return Instrument(self)

    def close(self):
        with self._lock:
            if self.alive:
                self.process.kill()
            self.process.wait(timeout=5)
            for pipe in (self.process.stdin, self.process.stdout):
                if pipe:
                    pipe.close()

class Instrument:
    def __init__(self, manager):
        object.__setattr__(self, '_manager', manager)

    def __setattr__(self, name, value):
        if name not in ATTRIBUTES:
            raise AttributeError(name)
        self._manager.call('set', name=name, value=value)

    def query(self, command):
        return self._manager.call('query', command=command)

    def write(self, command):
        return self._manager.call('write', command=command)

    def close(self):
        return self._manager.call('close')

def main():
    # Native libraries can write directly to fd 1 (not just Python's sys.stdout).
    protocol = os.fdopen(os.dup(1), 'w', encoding='utf-8')
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    faulthandler.enable()
    manager = instrument = None
    try:
        for line in sys.stdin:
            started = time.monotonic()
            request_id = None
            try:
                request = json.loads(line)
                request_id = request.get('id')
                action = request['action']
                # ping is a packaging/IPC check: no import or hardware enumeration.
                if manager is None and action != 'ping':
                    import pyvisa
                    manager = pyvisa.ResourceManager('@py')
                if action == 'ping':
                    value = 'pong'
                elif action == 'list':
                    value = manager.list_resources()
                elif action == 'open':
                    instrument = manager.open_resource(request['resource'])
                    value = None
                elif action == 'set' and request['name'] in ATTRIBUTES:
                    setattr(instrument, request['name'], request['value'])
                    value = None
                elif action in {'query', 'write'}:
                    value = getattr(instrument, action)(request['command'])
                elif action == 'close':
                    if instrument:
                        instrument.close()
                    instrument = None
                    value = None
                else:
                    raise ValueError('Invalid VISA worker operation')
                reply = {'ok': True, 'value': value}
            except Exception as exc:
                code = getattr(exc, 'error_code', None)
                reply = {'ok': False, 'error': str(exc), 'error_type': type(exc).__name__,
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
