"""Child-process crash isolation; the fake VISA module never touches instruments."""
import json
import os
import queue
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from logic.VisaWorker import FRAME, ResourceManager, VisaOperationError, usb_resources, _installTransportTrace, _recoverUsb
from types import SimpleNamespace
from logic.VisaWorker import (_dm3068Interface, _dm3068Query, _dm3068Frame,
                              _LostReply, _UsbQueryTimeout)

FAKE = """
import os
class VisaIOError(Exception):
    error_code = -1073807339
class Instrument:
    def query(self, command):
        if command == 'DISCONNECT':
            error = OSError(19, 'No such device')
            error.backend_error_code = -4
            raise VisaIOError('wrapped') from error
        if command == ':MEAS?':
            if os.environ.get('RELAY_FAKE_DM3068') == '1':
                return 'TRUE'
            raise VisaIOError('VI_ERROR_TMO (-1073807339)')
        if command.startswith('ECHO '):
            return command
        return 'RIGOL,DM858,FAKE,1' if command == '*IDN?' else '1.25'
    def write(self, command): return len(command)
    def read(self): return 'LATE RESPONSE'
    def close(self): pass
class ResourceManager:
    def __init__(self, backend): assert backend == '@py'
    @staticmethod
    def list_resources():
        marker = os.environ.get('RELAY_TEST_CRASH_ONCE')
        if marker and not os.path.exists(marker):
            open(marker, 'w').close()
            os._exit(139)
        if os.environ.get('RELAY_FAKE_VISA_CRASH') == '1': os._exit(139)
        os.write(1, b'Native discovery diagnostic, not JSON' + bytes([10]))
        return ['USB::FAKE::INSTR']
    def open_resource(self, resource): return Instrument()
    def close(self): pass
import sys, types
class Session:
    @staticmethod
    def iter_valid_session_classes():
        for bus in ('usb', 'tcpip'):
            if bus == 'tcpip' and os.environ.get('FAKE_LAN') != '1':
                continue
            backend = ResourceManager if bus == 'usb' else types.SimpleNamespace(
                list_resources=lambda: ['TCPIP0::mock::INSTR'])
            yield (types.SimpleNamespace(name=bus), 'INSTR'), backend
sys.modules['pyvisa_py'] = sys.modules['pyvisa_py.sessions'] = sys.modules[__name__]
"""
class VisaWorkerTests(unittest.TestCase):
    def query_fixture(self, replies):
        instrument, interface = self.usb_recovery_fixture(
            [b'\x83\x00', b'\x01'+bytes(7), b'\x01', b'\x01\x00']*4)
        interface.usb_dev.idVendor = 0x1ab1
        interface.usb_dev.idProduct = 0x0c94
        interface._btag = 0
        interface.usb_send_ep.write = Mock(return_value=12)
        interface.usb_recv_ep.wMaxPacketSize = 64
        interface.usb_recv_ep.read.side_effect = replies
        instrument.timeout = 5000
        def write(command):
            interface._btag = interface._btag % 255 + 1
        instrument.write = Mock(side_effect=write)
        return instrument, interface

    @staticmethod
    def frame(tag, text):
        data = text.encode() + b'\n'
        return bytes([2, tag, 255-tag, 0, len(data), 0, 0, 0, 1, 0, 0, 0]) + data

    def test_usb_profile_only_for_matching_device(self):
        d, i = self.query_fixture([])
        self.assertIs(_dm3068Interface(d, 'USB0::TEST'), i)
        self.assertIsNone(_dm3068Interface(d, 'TCPIP::TEST'))
        i.usb_dev.idProduct = 1
        self.assertIsNone(_dm3068Interface(d, 'USB0::TEST'))
        with self.assertRaises(ValueError):
            _dm3068Query(d, i, '*RST', {})
        d.write.assert_not_called()

    def test_usb_rejects_tail_mismatch_no_eom_and_short_message(self):
        ok = self.frame(5, '0.2')
        for bad in (b'11.00\n', self.frame(4,'1'), ok[:2]+b'\0'+ok[3:],
                    ok[:8]+bytes(1)+ok[9:], ok[:-1], ok+b'1234'):
            with self.assertRaises(_LostReply):
                _dm3068Frame(bad, 5)
        self.assertEqual(_dm3068Frame(ok,5), '0.2')

    def test_bad_identity_tail_is_never_accepted(self):
        ident = 'Rigol Technologies,DM3068,SN,01.11.00'
        d, i = self.query_fixture([b'11.00\n', self.frame(4, ident)])
        i.usb_dev.ctrl_transfer.side_effect = [b'\x01'+bytes(7), b'\x01', b'\x01\x00']
        with patch('logic.VisaWorker._trace'):
            self.assertEqual(_dm3068Query(d, i, '*IDN?', {}), ident)
        self.assertEqual(d.timeout, 5000)
        self.assertEqual(d.write.call_count, 2)

    def test_value_retry_needs_fresh_readiness_and_matching_tag(self):
        for q in (':MEAS:CURR:AC?', ':MEAS:VOLT:DC?'):
            d, i = self.query_fixture([OSError(110, 'lost'), self.frame(4, 'TRUE'), self.frame(6, '+2.01E-1')])
            with patch('logic.VisaWorker._trace'), patch('logic.VisaWorker.time.sleep'):
                self.assertEqual(_dm3068Query(d, i, q, {'command':q}), '+2.01E-1')
            self.assertEqual([c.args[0] for c in d.write.call_args_list], [q, ':MEAS?', q])
            self.assertEqual([c.args[1] for c in i.usb_dev.ctrl_transfer.call_args_list], [3,4,5,6])
            self.assertEqual(i.usb_dev.ctrl_transfer.call_args_list[0].args[2], 2)
            i.usb_dev.reset.assert_not_called()
            self.assertEqual(d.timeout, 5000)

    def test_value_loss_waits_for_a_fresh_sample_after_false(self):
        d, i = self.query_fixture([TimeoutError(), self.frame(4, 'FALSE'),
                                   self.frame(6, 'TRUE'), self.frame(8, '0.199')])
        with patch('logic.VisaWorker._trace'), patch('logic.VisaWorker.time.sleep'):
            self.assertEqual(_dm3068Query(d, i, ':MEAS:CURR:AC?', {}), '0.199')
        self.assertEqual([c.args[0] for c in d.write.call_args_list],
                         [':MEAS:CURR:AC?', ':MEAS?', ':MEAS?', ':MEAS:CURR:AC?'])

    def test_lost_readiness_or_value_cannot_be_treated_as_an_idle_poll(self):
        for command in (':MEAS?', ':MEAS:VOLT:AC?'):
            d, i = self.query_fixture([TimeoutError(), *[self.frame(tag, 'FALSE') for tag in (4, 6, 8)]])
            with patch('logic.VisaWorker._trace'), patch('logic.VisaWorker.time.sleep'), \
                    self.assertRaisesRegex(_UsbQueryTimeout, 'No fresh reading'):
                _dm3068Query(d, i, command, {})
            self.assertEqual(d.write.call_count, 4)
            i.usb_send_ep.clear_halt.assert_called_once()
        d, i = self.query_fixture([self.frame(2, 'FALSE')])
        self.assertEqual(_dm3068Query(d, i, ':MEAS?', {}), 'FALSE')
        d.write.assert_called_once()

    def test_short_budget_cannot_sleep_past_query_deadline(self):
        d, i = self.query_fixture([TimeoutError()])
        d.timeout = 40
        with patch('logic.VisaWorker.time.sleep') as sleep, patch('logic.VisaWorker._trace'), \
                self.assertRaises(_UsbQueryTimeout):
            _dm3068Query(d, i, ':MEAS?', {})
        sleep.assert_not_called()
        self.assertEqual(d.timeout, 40)

    def test_usb_watchdog_marks_worker_unusable_before_offline_cleanup(self):
        m = ResourceManager.__new__(ResourceManager)
        m._retired = False
        m._lock = MagicMock()
        m.process, m.responses = Mock(), Mock()
        m.process.poll.return_value = None
        m.responses.get.side_effect = queue.Empty
        with self.assertRaises(_UsbQueryTimeout):
            m._exchange({'action':'query', 'dm3068_usb':True})
        m.responses.get.assert_called_once_with(timeout=5)
        m.process.kill.assert_called_once()
        m.process.wait.assert_not_called()
        self.assertFalse(m.alive)
        m.close()
        m.process.wait.assert_called_once()

    def test_config_retry_exhaustion_never_resets_or_writes_settings(self):
        d, i = self.query_fixture([TimeoutError()]*4)
        with patch('logic.VisaWorker._trace'), patch('logic.VisaWorker.time.sleep'), \
                self.assertRaises(_UsbQueryTimeout) as raised:
            _dm3068Query(d, i, ':TRIG:AUTO:HOLD?', {})
        self.assertEqual([c.args[0] for c in d.write.call_args_list], [':TRIG:AUTO:HOLD?']*4)
        self.assertEqual(raised.exception.error_code, -1073807339)
        self.assertEqual(d.timeout, 5000)
        i.usb_dev.reset.assert_not_called()

    def test_rejected_abort_requires_status_and_confirmed_clear(self):
        d, i = self.query_fixture([TimeoutError(), self.frame(4, 'OFF')])
        i.usb_dev.ctrl_transfer.side_effect = [b'\x80\x00', b'\x01'+bytes(7), b'\x01', b'\x01\x00']
        with patch('logic.VisaWorker._trace'), patch('logic.VisaWorker.time.sleep'):
            self.assertEqual(_dm3068Query(d, i, ':TRIG:AUTO:HOLD?', {}), 'OFF')
        self.assertEqual([c.args[1] for c in i.usb_dev.ctrl_transfer.call_args_list], [3,4,5,6])
        i.usb_send_ep.clear_halt.assert_called_once()
        self.assertEqual(d.write.call_count, 2)
        i.usb_dev.reset.assert_not_called()

    def test_rejected_abort_cannot_bypass_status_or_clear(self):
        for replies in ([b'\x80'+bytes(7)], [b'\x01'+bytes(7), b'\x01', b'\x80\x00']):
            d, i = self.query_fixture([TimeoutError()])
            i.usb_dev.ctrl_transfer.side_effect = [b'\x80\x00', *replies]
            with patch('logic.VisaWorker._trace'), self.assertRaises(_UsbQueryTimeout):
                _dm3068Query(d, i, ':MEAS?', {})
            d.write.assert_called_once()
            i.usb_dev.reset.assert_not_called()
            i.usb_send_ep.clear_halt.assert_not_called()

    def test_auto_discovery_skips_board_uarts_and_pinned_open_skips_discovery(self):
        from logic.AutoCal import AutoCal
        a = AutoCal(None, None, None)
        a._options = {}
        a._rm = Mock()
        a._rm.list_resources.return_value = ['ASRL/dev/ttyAMA0::INSTR', 'ASRL/dev/ttyAMA10::INSTR']
        with self.assertRaisesRegex(RuntimeError, 'No VISA DMM'):
            a._connectDmm()
        a._rm.open_resource.assert_not_called()
        a._rm.open_resource.return_value.query.return_value = 'RIGOL,DM3068,TEST,1'
        self.assertTrue(a._connectDmm(pinned_resource='USB::TEST'))
        a._rm.open_resource.assert_called_once_with('USB::TEST')
        a._rm.list_resources.assert_called_once()

    def test_uncertain_clear_does_not_reissue_or_reset(self):
        d, i = self.query_fixture([TimeoutError()])
        i.usb_dev.ctrl_transfer.side_effect = [b'\x83\x00', b'\x01']
        with patch('logic.VisaWorker._trace'), self.assertRaises(_UsbQueryTimeout):
            _dm3068Query(d, i, ':MEAS?', {})
        d.write.assert_called_once_with(':MEAS?')
        i.usb_dev.reset.assert_not_called()

    def test_deadline_expired_does_not_start_query(self):
        d, i = self.query_fixture([])
        with patch('logic.VisaWorker.time.monotonic', side_effect=[0, 5]), \
                self.assertRaises(_UsbQueryTimeout):
            _dm3068Query(d, i, ':FUNC?', {})
        d.write.assert_not_called()
        self.assertEqual(d.timeout, 5000)

    def test_bad_reading_or_disconnection_does_not_trigger_retry(self):
        for data, exc in ((self.frame(2,'1,bad'),ValueError), (OSError(19,'device gone'),OSError)):
            d, i = self.query_fixture([data])
            with self.assertRaises(exc):
                _dm3068Query(d, i, ':MEAS:VOLT:AC?', {})
            d.write.assert_called_once()
            i.usb_dev.ctrl_transfer.assert_not_called()
            self.assertEqual(d.timeout, 5000)

    def usb_recovery_fixture(self, responses):
        device = SimpleNamespace(ctrl_transfer=Mock(side_effect=responses), reset=Mock())
        incoming = SimpleNamespace(bEndpointAddress=130, read=Mock(return_value=b'old'))
        outgoing = SimpleNamespace(clear_halt=Mock())
        interface = SimpleNamespace(usb_dev=device, usb_recv_ep=incoming,
                                    usb_send_ep=outgoing, usb_intf=SimpleNamespace(index=0))
        session = SimpleNamespace(interface=interface)
        return SimpleNamespace(visalib=SimpleNamespace(sessions={7:session}), session=7), interface

    def test_usb_pending_abort_and_clear_complete_before_reuse(self):
        instrument, interface = self.usb_recovery_fixture([
            bytes([2,1,0,0,0,0,0,0]), bytes([1,0,0,0,0,0,0,0]),
            bytes([0x83]), bytes([2,1]), bytes([1,0])])
        with patch('logic.VisaWorker.time.sleep'), patch('logic.VisaWorker._trace'):
            self.assertEqual(_recoverUsb(instrument, {}), {'route':'clear','reopen':False})
        self.assertEqual([c.args[1] for c in interface.usb_dev.ctrl_transfer.call_args_list], [4,4,5,6,6])
        self.assertEqual(interface.usb_recv_ep.read.call_count, 2)
        interface.usb_send_ep.clear_halt.assert_called_once()
        interface.usb_dev.reset.assert_not_called()

    def test_usb_invalid_status_resets_only_current_device_and_requires_reopen(self):
        instrument, interface = self.usb_recovery_fixture([bytes([0x83,0,0,0,0,0,0,0])])
        with patch('logic.VisaWorker._trace'):
            self.assertEqual(_recoverUsb(instrument, {}), {'route':'device-reset','reopen':True})
        interface.usb_dev.reset.assert_called_once()
        interface.usb_send_ep.clear_halt.assert_not_called()

    def test_usb_pending_recovery_has_bounded_attempts(self):
        instrument, interface = self.usb_recovery_fixture([bytes([2,0,0,0,0,0,0,0])]*20)
        with patch('logic.VisaWorker.time.sleep'), patch('logic.VisaWorker._trace'):
            self.assertTrue(_recoverUsb(instrument, {})['reopen'])
        self.assertEqual(interface.usb_dev.ctrl_transfer.call_count,20)
        interface.usb_dev.reset.assert_called_once()

    def test_usb_repeated_timeout_escalates_to_reset_without_more_clear_requests(self):
        instrument, interface = self.usb_recovery_fixture([])
        with patch('logic.VisaWorker._trace'):
            self.assertTrue(_recoverUsb(instrument, {}, force_reset=True)['reopen'])
        interface.usb_dev.reset.assert_called_once()
        interface.usb_dev.ctrl_transfer.assert_not_called()

    def test_transport_trace_preserves_partial_bytes_status_and_exception(self):
        session = SimpleNamespace(read=Mock(return_value=(b'12.3', -1073807339)),
                                  write=Mock(return_value=(4, 0)))
        endpoint = SimpleNamespace(read=Mock(side_effect=TimeoutError('usb timeout')))
        session.interface = SimpleNamespace(usb_recv_ep=endpoint)
        instrument = SimpleNamespace(visalib=SimpleNamespace(sessions={7: session}), session=7)
        context = dict(request_id=24, action='query', command=':MEAS?')
        with patch.dict(os.environ, {'RELAY_VISA_TRACE': '1'}), patch('logic.VisaWorker._trace') as trace:
            _installTransportTrace(instrument, context)
            self.assertEqual(session.read(1024), (b'12.3', -1073807339))
            record = [c.kwargs for c in trace.call_args_list if c.args == ('return',)][0]
            self.assertEqual(record['head_hex'], b'12.3'.hex())
            self.assertEqual(record['status'], '-1073807339')
            context['request_id'] = 25
            with self.assertRaisesRegex(TimeoutError, 'usb timeout'):
                endpoint.read(1024)
            record = [c.kwargs for c in trace.call_args_list if c.args == ('error',)][0]
            self.assertEqual(record['request_id'], 25)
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

    def test_native_disconnect_survives_wrapped_timeout(self):
        meter = self.worker().open_resource('USB::FAKE::INSTR')
        with self.assertRaises(VisaOperationError) as caught:
            meter.query('DISCONNECT')
        self.assertEqual(caught.exception.errno, 19)
        self.assertEqual(caught.exception.backend_error_code, -4)
        self.assertEqual(caught.exception.error_code, -1073807339)

    def test_instrument_protocol_roundtrip(self):
        manager = self.worker()
        self.assertEqual(manager.list_resources(), ['USB::FAKE::INSTR'])
        dmm = manager.open_resource('USB::FAKE::INSTR')
        dmm.timeout = 5000; dmm.read_termination = '\n'
        self.assertEqual(dmm.query('*IDN?'), 'RIGOL,DM858,FAKE,1')
        self.assertEqual(dmm.write('CONF:VOLT'), 9)
        self.assertEqual(dmm.read(), 'LATE RESPONSE')
        dmm.close()

    def test_delayed_usb_avoids_native_discovery(self):
        resources = ['USB0::0x1AB1::0x0C94::DM3068::0::INSTR']
        manager = self.worker()
        with patch('logic.VisaWorker.usb_resources', side_effect=[[], [], resources]), \
                patch('logic.VisaWorker.ResourceManager', side_effect=AssertionError), patch('time.sleep'):
            self.assertEqual(manager.list_resources(), resources)

    def test_native_discovery_recovers_on_second_process(self):
        marker = str(Path(self.folder.name, 'crashed'))
        with patch.dict(os.environ, {'RELAY_TEST_CRASH_ONCE': marker}), patch('time.sleep'):
            manager = self.worker()
            self.assertEqual(manager.list_resources(), ['USB::FAKE::INSTR'])
            self.assertTrue(Path(marker).exists())
            self.assertTrue(manager.alive)

    def test_native_crash_keeps_other_buses_and_measurement_worker(self):
        with patch.dict(os.environ, {'RELAY_FAKE_VISA_CRASH': '1', 'FAKE_LAN': '1'}), patch('time.sleep'):
            manager = self.worker()
            self.assertEqual(manager.list_resources(), ['TCPIP0::mock::INSTR'])
            self.assertEqual(manager.call('ping'), 'pong')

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
            input=json.dumps({'action':'list', 'bus':'usb'})+'\n', capture_output=True, text=True, timeout=10)
        self.assertEqual(response.returncode, 0, response.stderr)
        self.assertTrue(response.stdout.startswith(FRAME))
        self.assertEqual(json.loads(response.stdout[len(FRAME):])['value'], ['USB::FAKE::INSTR'])
