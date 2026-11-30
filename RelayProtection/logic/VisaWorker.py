"""Crash-contained VISA RPC. This entry never imports serial/GPIO or the engine."""
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading

ATTRIBUTES = {'timeout', 'read_termination', 'write_termination', 'baud_rate', 'data_bits', 'parity', 'stop_bits'}

class ResourceManager:
    def __init__(self):
        command = [str(Path(sys.argv[0]).resolve()), '--visa-worker'] if '__compiled__' in globals() else [sys.executable, str(Path(__file__).resolve()), '--serve']
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding='utf-8', bufsize=1)
        self.responses = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    @property
    def alive(self):
        return self.process.poll() is None

    def _read(self):
        try:
            for line in self.process.stdout:
                self.responses.put(json.loads(line))
        except (ValueError, OSError):
            pass
        finally:
            self.responses.put(None)

    def call(self, action, **fields):
        if not self.alive:
            raise RuntimeError('VISA worker exited; reconnect the DMM and retry calibration')
        try:
            self.process.stdin.write(json.dumps({'action': action, **fields}) + '\n')
            self.process.stdin.flush()
            reply = self.responses.get(timeout=25)
        except (OSError, queue.Empty) as exc:
            self.close()
            raise RuntimeError('VISA worker timed out or disconnected; no measurement was accepted') from exc
        if reply is None:
            raise RuntimeError('VISA worker exited during instrument I/O; calibration was stopped')
        if not reply.get('ok'):
            raise RuntimeError(reply.get('error', 'VISA operation failed'))
        return reply.get('value')

    def list_resources(self):
        return self.call('list')

    def open_resource(self, resource):
        self.call('open', resource=resource)
        return Instrument(self)

    def close(self):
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
    # Library diagnostics cannot corrupt the JSON protocol on stdout.
    protocol = sys.stdout
    sys.stdout = sys.stderr
    manager = instrument = None
    try:
        for line in sys.stdin:
            try:
                request = json.loads(line)
                action = request['action']
                if manager is None:
                    import pyvisa
                    manager = pyvisa.ResourceManager('@py')
                if action == 'list':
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
                reply = {'ok': False, 'error': str(exc)}
            protocol.write(json.dumps(reply) + '\n')
            protocol.flush()
    finally:
        if instrument:
            instrument.close()
        if manager:
            manager.close()

if __name__ == '__main__':
    main()
