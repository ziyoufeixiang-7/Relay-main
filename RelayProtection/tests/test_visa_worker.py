"""Child-process crash isolation; the fake VISA module never touches instruments."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from logic.VisaWorker import FRAME, ResourceManager, VisaOperationError, usb_resources

FAKE = """
import os
class VisaIOError(Exception):
    error_code = -1073807339
class Instrument:
    def query(self, command):
        if command == ':MEAS?':
            if os.environ.get('RELAY_FAKE_DM3068') == '1':
                return 'TRUE'
            raise VisaIOError('VI_ERROR_TMO (-1073807339)')
        if command.startswith('ECHO '):
            return command
        return 'RIGOL,DM858,FAKE,1' if command == '*IDN?' else '1.25'
    def write(self, command): return len(command)
    def close(self): pass
class ResourceManager:
    def __init__(self, backend): assert backend == '@py'
    def list_resources(self):
        if os.environ.get('RELAY_FAKE_VISA_CRASH') == '1': os._exit(139)
        os.write(1, b'Native discovery diagnostic, not JSON' + bytes([10]))
        return ['USB::FAKE::INSTR']
    def open_resource(self, resource): return Instrument()
    def close(self): pass
"""
class VisaWorkerTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        Path(self.folder.name, 'pyvisa.py').write_text(FAKE)
        env = patch.dict(os.environ, {'PYTHONPATH': self.folder.name, 'RELAY_FAKE_VISA_CRASH': '0',
                                      'RELAY_FAKE_DM3068': '0'})
        env.start(); self.addCleanup(env.stop)
        usb = patch('logic.VisaWorker.usb_resources', return_value=[])
        usb.start(); self.addCleanup(usb.stop)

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
            with self.assertRaisesRegex(RuntimeError, 'VISA worker exited during list; exit=139'):
                manager.list_resources()

    def test_timeout_keeps_original_code_request_id_and_timings(self):
        manager = self.worker()
        dmm = manager.open_resource('USB::FAKE::INSTR')
        with self.assertLogs('AutoCal', level='DEBUG') as logs:
            dmm.query('*IDN?')
            with self.assertRaisesRegex(VisaOperationError, 'VI_ERROR_TMO') as error:
                dmm.query(':MEAS?')
        self.assertEqual(error.exception.driver_type, 'VisaIOError')
        self.assertEqual(error.exception.error_code, -1073807339)
        self.assertEqual(error.exception.request_id, 3)
        for field in ('id=3', ':MEAS?', 'driver_ms=', 'elapsed_ms=', 'last_ok=', '*IDN?', '-1073807339'):
            self.assertIn(field, logs.output[-1])

    def test_out_of_order_reply_invalidates_worker(self):
        manager = self.worker()
        self.assertEqual(manager.call('ping'), 'pong')
        manager.responses.put({'id': 1, 'ok': True, 'value': 'stale'})
        with self.assertLogs('AutoCal', level='ERROR'), self.assertRaisesRegex(RuntimeError, 'Invalid VISA response'):
            manager.call('ping')
        self.assertFalse(manager.alive)

    def test_concurrent_calls_receive_their_own_replies(self):
        dmm = self.worker().open_resource('USB::FAKE::INSTR')
        commands = [f'ECHO {i}' for i in range(64)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(dmm.query, commands)), commands)

    def test_thousand_mock_ready_value_pairs_through_worker(self):
        from logic.AutoCal import AutoCal
        with patch.dict(os.environ, {'RELAY_FAKE_DM3068': '1'}):
            worker = self.worker()
        auto = AutoCal(None, None, None)
        auto._dmm = worker.open_resource('USB::FAKE::INSTR')
        auto._dmmModel = 'DM3068'
        # Stress real pipe framing with a fake driver, independent of physical latency.
        with patch("logic.AutoCal.time.sleep"):
            for _ in range(1000):
                self.assertEqual(auto._readDmm(":MEAS:VOLT:AC?"), "1.25")
        auto._dmm.close()

    def test_linux_usbtmc_descriptors_skip_native_enumeration(self):
        root = Path(self.folder.name)
        device = root / '1-2'
        iface = root / ('interface' if os.name == 'nt' else '1-2:1.0')
        device.mkdir(); iface.mkdir()
        for name, value in {'idVendor':'0957', 'idProduct':'0607', 'serial':'TEST01'}.items():
            (device/name).write_text(value)
        for name, value in {'bInterfaceClass':'fe','bInterfaceSubClass':'03','bInterfaceNumber':'00'}.items():
            (iface/name).write_text(value)
        if os.name == 'nt':
            # Windows cannot create a directory containing a colon. Only
            # emulate the sysfs path name; the descriptor files are real.
            sysfs = MagicMock()
            sysfs.__truediv__.side_effect = root.__truediv__
            entry = MagicMock()
            entry.name = '1-2:1.0'
            entry.__truediv__.side_effect = iface.__truediv__
            sysfs.glob.return_value = [entry]
            candidates = usb_resources(sysfs)
            sysfs.glob.assert_called_once_with('*:*')
        else:
            candidates = usb_resources(root)
        self.assertEqual(candidates, ['USB0::0x0957::0x0607::TEST01::0::INSTR'])
        with patch('logic.VisaWorker.usb_resources', return_value=candidates), patch.object(ResourceManager, 'call', side_effect=AssertionError):
            self.assertEqual(self.worker().list_resources(), candidates)

    def test_sysengine_worker_entry_does_not_import_hardware(self):
        engine = Path(__file__).resolve().parents[1] / 'SysEngine.py'
        response = subprocess.run([sys.executable, str(engine), '--visa-worker'],
            input=json.dumps({'action':'list'})+'\n', capture_output=True, text=True, timeout=10)
        self.assertEqual(response.returncode, 0, response.stderr)
        self.assertTrue(response.stdout.startswith(FRAME))
        self.assertEqual(json.loads(response.stdout[len(FRAME):])['value'], ['USB::FAKE::INSTR'])
