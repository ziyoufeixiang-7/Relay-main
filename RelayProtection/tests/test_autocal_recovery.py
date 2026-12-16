"""Recovery state-machine tests; no engine imports or physical output."""
import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

source = Path(__file__).resolve().parents[1] / 'logic' / 'AutoCal.py'
tree = ast.parse(source.read_text(encoding='utf-8-sig'))
auto = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'AutoCal')
names = {'_checkDisconnect', '_measurePoint', '_measurePointAttempt', '_isVisaTimeout', '_recoverDm3068'}
auto.body = [n for n in auto.body if isinstance(n, ast.FunctionDef) or isinstance(n, ast.AsyncFunctionDef)]
auto.body = [n for n in auto.body if n.name in names]
nodes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name in {'_Stopped', '_PointQueryTimeout'}]
ns = {'logger': Mock(), 'time': Mock(), 'HWConfig': SimpleNamespace(UnmapChannel=lambda ch: ch, I_CHANNELS={6})}
exec(compile(ast.fix_missing_locations(ast.Module(body=nodes + [auto], type_ignores=[])), str(source), 'exec'), ns)
AutoCal, PointTimeout, Stopped = (ns[n] for n in ('AutoCal', '_PointQueryTimeout', '_Stopped'))


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_configuration_timeout_uses_same_three_attempt_budget(self):
        a = self.make()
        a._options = {}
        a._dmmModel = 'DM3068'
        a._RIGOL_NATIVE_MODELS = {'DM3068'}
        a._dmmResource = 'USB::TEST'
        a._dmmIdn = 'TEST'
        a._resetFpga = AsyncMock()
        a._configureDmm = Mock(side_effect=TimeoutError('configuration'))
        a._recoverDm3068 = Mock()
        with self.assertRaisesRegex(PointTimeout, 'configuration timeout'):
            await a._measurePoint(6, 1, True, 0.5, [])
        self.assertEqual(a._configureDmm.call_count, 3)
        self.assertEqual(a._recoverDm3068.call_count, 2)
        self.assertEqual([c.args for c in a._recoverDm3068.call_args_list], [(False,), (True,)])
        a._discardFailedSession.assert_called_once()

    def make(self):
        a = AutoCal()
        a._dmmModel = "DM3068"
        a._SUPPORTED_MODELS = {"DM3068"}
        a._dmmResource = None
        a._setAmplifier = Mock()
        a._checkStop = Mock()
        a._sendStatus = Mock()
        a._discardFailedSession = Mock()
        async def io(fn, *args):
            self.assertEqual(a._setAmplifier.call_args.args, (False,))
            return fn(*args)
        a._io = io
        return a

    async def test_restarts_whole_point_preserving_target_and_sampling_options(self):
        a = self.make()
        a._recoverDm3068 = Mock()
        result = (1.2, 0.01, 30, 1.2)
        a._measurePointAttempt = AsyncMock(side_effect=[PointTimeout('24 samples discarded'), result])
        self.assertEqual(await a._measurePoint(6, 1, True, .5, ['CURR'], sample_sec=30), result)
        calls = a._measurePointAttempt.call_args_list
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(calls[1].kwargs['sample_sec'], 30)
        a._recoverDm3068.assert_called_once()

    async def test_retry_exhaustion_discards_session(self):
        a = self.make()
        a._recoverDm3068 = Mock()
        a._measurePointAttempt = AsyncMock(side_effect=PointTimeout('timeout'))
        with self.assertRaises(PointTimeout):
            await a._measurePoint(0, 0, True, 57.735, [])
        self.assertEqual(a._measurePointAttempt.await_count, 3)
        self.assertEqual(a._recoverDm3068.call_count, 2)
        a._discardFailedSession.assert_called_once()

    async def test_non_timeout_and_stop_are_not_retried(self):
        for error in (ValueError('bad configuration'), Stopped()):
            a = self.make()
            a._recoverDm3068 = Mock()
            a._measurePointAttempt = AsyncMock(side_effect=error)
            with self.assertRaises(type(error)):
                await a._measurePoint(0, 0, True, 1, [])
            a._recoverDm3068.assert_not_called()

    async def test_late_response_is_discarded_without_repeating_query(self):
        a = self.make()
        a._dmmIdn = 'Rigol Technologies,DM3068,TEST,1'
        a._dmm = Mock()
        a._dmm.read.return_value = 'TRUE\n'
        a._dmm.query.return_value = a._dmmIdn
        a._recoverDm3068()
        a._dmm.read.assert_called_once_with()
        a._dmm.query.assert_called_once_with('*IDN?')
        a._discardFailedSession.assert_not_called()

    async def test_failed_drain_reconnects_and_honors_stop(self):
        a = self.make()
        a._dmmIdn = 'Rigol Technologies,DM3068,TEST,1'
        a._dmm = Mock()
        a._dmm.read.side_effect = TimeoutError()
        a._connectDmm = Mock(return_value=True)
        a._recoverDm3068()
        a._discardFailedSession.assert_called_once()
        a._connectDmm.assert_called_once()
        a._checkStop.side_effect = Stopped()
        with self.assertRaises(Stopped):
            a._recoverDm3068()

    async def test_usb_clear_checks_identity_before_reusing_session(self):
        a = self.make()
        a._dmmResource = 'USB::TEST'
        a._dmmIdn = 'Rigol Technologies,DM3068,TEST,1'
        a._dmm = Mock()
        a._dmm.read.side_effect = TimeoutError()
        a._dmm.recover_usb.return_value = {'route':'clear','reopen':False}
        a._dmm.query.return_value = a._dmmIdn
        a._recoverDm3068()
        a._dmm.recover_usb.assert_called_once()
        a._dmm.read.assert_not_called()
        a._dmm.query.assert_called_once_with('*IDN?')
        a._discardFailedSession.assert_not_called()

    async def test_usb_device_reset_reopens_before_measurement(self):
        a = self.make()
        a._dmmResource = 'USB::TEST'
        a._dmmIdn = 'Rigol Technologies,DM3068,TEST,1'
        a._dmm = Mock()
        a._dmm.read.side_effect = TimeoutError()
        a._dmm.recover_usb.return_value = {'route':'device-reset','reopen':True}
        a._connectDmm = Mock(return_value=True)
        a._recoverDm3068()
        a._discardFailedSession.assert_called_once()
        a._connectDmm.assert_called_once_with(pinned_resource='USB::TEST')
        a._dmm.read.assert_not_called()
        a._dmm.query.assert_not_called()

    async def test_stop_on_timeout_retires_unsynchronized_session(self):
        a = self.make()
        a._measurePointAttempt = AsyncMock(side_effect=PointTimeout('lost'))
        a._recoverDm3068 = Mock()
        a._checkStop.side_effect = Stopped()
        with self.assertRaises(Stopped):
            await a._measurePoint(0, 0, True, 1, [])
        a._discardFailedSession.assert_called_once()
        a._recoverDm3068.assert_not_called()

    async def test_reconnection_cannot_switch_to_another_instrument(self):
        a = self.make()
        a._dmmIdn = 'Rigol Technologies,DM3068,TEST,1'
        a._dmm = Mock()
        a._dmm.read.side_effect = TimeoutError()
        def reconnect():
            a._dmmIdn = 'Rigol Technologies,DM3068,OTHER,1'
            return True
        a._connectDmm = reconnect
        with self.assertRaisesRegex(RuntimeError, 'identity mismatch'):
            a._recoverDm3068()
        self.assertEqual(a._discardFailedSession.call_count, 2)

    async def test_timeout_detection_requires_typed_driver_evidence(self):
        driver = RuntimeError('driver')
        driver.error_code = -1073807339
        wrapped = RuntimeError('context')
        wrapped.__cause__ = driver
        self.assertTrue(AutoCal._isVisaTimeout(wrapped))
        self.assertFalse(AutoCal._isVisaTimeout(RuntimeError('text mentions timeout')))
