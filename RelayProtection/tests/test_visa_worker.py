"""Child-process crash isolation; the fake VISA module never touches instruments."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from logic.VisaWorker import ResourceManager

FAKE = """
import os
class Instrument:
    def query(self, command): return 'RIGOL,DM858,FAKE,1' if command == '*IDN?' else '1.25'
    def write(self, command): return len(command)
    def close(self): pass
class ResourceManager:
    def __init__(self, backend): assert backend == '@py'
    def list_resources(self):
        if os.environ.get('RELAY_FAKE_VISA_CRASH') == '1': os._exit(139)
        return ['USB::FAKE::INSTR']
    def open_resource(self, resource): return Instrument()
    def close(self): pass
"""
class VisaWorkerTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        Path(self.folder.name, 'pyvisa.py').write_text(FAKE)
        env = patch.dict(os.environ, {'PYTHONPATH': self.folder.name, 'RELAY_FAKE_VISA_CRASH': '0'})
        env.start(); self.addCleanup(env.stop)

    def worker(self):
        manager = ResourceManager(); self.addCleanup(manager.close); return manager

    def test_instrument_protocol_roundtrip(self):
        manager = self.worker()
        self.assertEqual(manager.list_resources(), ['USB::FAKE::INSTR'])
        dmm = manager.open_resource('USB::FAKE::INSTR')
        dmm.timeout = 5000; dmm.read_termination = '\n'
        self.assertEqual(dmm.query('*IDN?'), 'RIGOL,DM858,FAKE,1')
        self.assertEqual(dmm.write('CONF:VOLT'), 9)
        dmm.close()

    def test_native_driver_exit_is_an_error_in_parent_not_a_parent_crash(self):
        with patch.dict(os.environ, {'RELAY_FAKE_VISA_CRASH': '1'}):
            manager = self.worker()
            with self.assertRaisesRegex(RuntimeError, 'VISA worker exited'):
                manager.list_resources()
        self.assertTrue(True, 'The test/engine process survived instrument discovery')

    def test_sysengine_worker_entry_does_not_import_hardware(self):
        engine = Path(__file__).resolve().parents[1] / 'SysEngine.py'
        response = subprocess.run([sys.executable, str(engine), '--visa-worker'],
            input=json.dumps({'action':'list'})+'\n', capture_output=True, text=True, timeout=10)
        self.assertEqual(response.returncode, 0, response.stderr)
        self.assertEqual(json.loads(response.stdout)['value'], ['USB::FAKE::INSTR'])
