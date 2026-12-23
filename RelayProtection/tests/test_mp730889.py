"""MP730889 simulations only. No VISA device, FPGA or calibration file access."""
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from logic.AutoCal import AutoCal

IDN = "Multicomp Pro,MP730889,SERIAL,1"
PORT = "ASRL/dev/ttyUSB0::INSTR"


class MpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.a = AutoCal(Mock(), Mock(), Mock())
        self.a._acceptDmm(IDN)
        self.meter = self.a._dmm = Mock()

    def test_identity(self):
        self.a._acceptDmm('"MULTICOMP","mp730889",123,1')
        self.assertEqual(self.a._dmmModel, "MP730889")
        self.a._acceptDmm("Multicomp Pro,MP7308890,123,1")
        self.assertIsNone(self.a._dmmModel)
        with self.assertRaises(ValueError):
            self.a._acceptDmm("Other,MP730889,123,1")

    def test_serial_fallback(self):
        self.a._dmm = None
        self.a._rm = rm = Mock()
        rm.list_resources.return_value = [PORT, "ASRL/dev/ttyAMA0::INSTR"]
        old = Mock()
        old.query.side_effect = TimeoutError()
        rm.open_resource.side_effect = [old, self.meter]
        self.meter.query.return_value = IDN
        self.assertTrue(self.a._connectDmm())
        self.assertEqual(self.a._dmmModel, "MP730889")
        self.assertEqual(self.meter.baud_rate, 115200)
        self.assertEqual(self.meter.write_termination, "\n")
        old.close.assert_called_once()
        self.assertEqual([c.args for c in rm.open_resource.call_args_list], [(PORT,), (PORT,)])

    def test_ranges(self):
        for ch, direct, ac, level, cmd in [
            (0, 1, True, 57.735, "VOLT:AC 500"), (0, 0, False, -100, "VOLT:DC 500"),
            (1, 1, False, 0, "CURR:DC 5"), (1, 1, True, 7, "CURR:AC 10"),
            (1, 0, True, 0.5, "VOLT:AC 0.5"), (1, 0, False, -0.5, "VOLT:DC 0.05")]:
            self.assertEqual(self.a._commands(ch, direct, ac, level), [":CONF:" + cmd])
        for ch, level in [(1, 7.1), (0, 751)]:
            with self.assertRaises(ValueError):
                self.a._commands(ch, 1, True, level)

    def test_frequency_limits(self):
        self.assertEqual(len(self.a._frequencies()), 11)
        self.a._options = {"frequenciesHz": [50, 1505]}
        with self.assertRaises(ValueError):
            self.a._frequencies()
        self.a._acceptDmm("RIGOL,DM3068,123,1")
        self.assertEqual(len(self.a._frequencies()), 2)

    @patch("logic.AutoCal.time.sleep")
    def test_commands_and_scalar(self, sleep):
        for kind, mode in [("VOLT", "AC"), ("VOLT", "DC")]:
            command = f":CONF:{kind}:{mode} 5"
            self.meter.query.side_effect = [f'"{kind} {mode}"', "0", "-1.23E-2"]
            self.a._configureDmm([command], mode == "AC")
            self.meter.write.assert_called_with(command)
            self.assertEqual(self.a._readDmm("MEAS1?"), "-1.23E-2")
        self.assertEqual([c.args[0] for c in self.meter.query.call_args_list],
                         ["FUNC1?", "MEAS1?", "MEAS1?"] * 2)

    @patch("logic.AutoCal.time.sleep")
    def test_invalid_readings(self, sleep):
        for raw in ["0.1,50", "OL", "9.9E37", "nan", "inf", "1.2 mV", "12"]:
            self.meter.query.side_effect = ["DCI", "DCI", "5 A", raw]
            with self.assertRaises(ValueError):
                self.a._configureDmm([":CONF:CURR:DC 5"], False)

    async def test_no_output_if_mode_wrong(self):
        self.a._resetFpga = AsyncMock()
        self.a._outputAc = AsyncMock()
        self.meter.query.return_value = "CURR"
        with patch("logic.AutoCal.time.sleep"), self.assertRaisesRegex(RuntimeError, "expected VOLT"):
            await self.a._measurePoint(0, 1, True, 10, [":CONF:VOLT:AC 50"])
        self.a._outputAc.assert_not_awaited()
        self.a._setAmplifier.assert_called_once_with(False)

    @patch("logic.AutoCal.time.sleep")
    def test_standard_profile(self, sleep):
        self.a._options = {"mp730889Protocol": "standard"}
        self.meter.query.side_effect = ['"VOLT:AC 5,0.001"', "0"]
        self.a._configureDmm([":CONF:VOLT:AC 5"], True)
        self.assertEqual([c.args[0] for c in self.meter.query.call_args_list], [":CONF?", ":READ?"])

    async def test_shunt_point(self):
        self.a._resetFpga = self.a._outputAc = AsyncMock()
        self.a._sendStatus = Mock()
        self.meter.query.side_effect = ['"VOLT AC"', "0"] + ["3.75E-2"] * 8
        commands = self.a._commands(1, 0, True, 0.5)
        with patch("logic.AutoCal.time.sleep"), patch("logic.AutoCal.asyncio.sleep", new=AsyncMock()):
            result = await self.a._measurePoint(1, 0, True, 0.5, commands, settle_sec=0, sample_sec=1e-12)
        self.assertEqual(result[:3], (0.5, 0, 5))
        self.assertEqual(self.meter.query.call_args.args, ("MEAS1?",))

    @patch("logic.AutoCal.time.sleep")
    def test_ib_stale_ac_then_dc(self, sleep):
        self.meter.query.side_effect = ["CURR AC", "CURR AC", "CURR", "CURR", '"5.000 A"', "0"]
        self.a._configureDmm([":CONF:CURR:DC 5"], False)
        self.assertEqual([c.args[0] for c in self.meter.write.call_args_list],
                         ["CONF:CURR:DC 5", "RANGE 5"])

    @patch("logic.AutoCal.time.sleep")
    def test_ib_retry_mode_before_range(self, sleep):
        self.meter.query.side_effect = ["CURR AC"] * 4 + ["CURR DC", "CURR DC", "5A", "0"]
        self.a._configureDmm([":CONF:CURR:DC 5"], False)
        self.assertEqual([c.args[0] for c in self.meter.write.call_args_list],
                         ["CONF:CURR:DC 5", "CONF:CURR:DC AUTO", "RANGE 5"])

    @patch("logic.AutoCal.time.sleep")
    def test_10a_index_and_slow_range(self, sleep):
        self.meter.query.side_effect = ["CURR AC", "CURR AC", "500 mA", "CURR AC", "10 A", "0"]
        self.a._configureDmm([":CONF:CURR:AC 10"], True)
        self.meter.write.assert_called_with("RANGE 6")

    async def test_wrong_function_or_milliamp_range_never_energizes(self):
        for replies in [["CURR AC"] * 16, (["CURR"] + ["CURR", "500 mA"] * 4) * 2]:
            self.a._acceptDmm(IDN)
            self.a._dmm = self.meter = Mock()
            self.a._setAmplifier.reset_mock()
            self.a._resetFpga = AsyncMock()
            self.a._outputDc = AsyncMock()
            self.meter.query.side_effect = replies
            with patch("logic.AutoCal.time.sleep"), self.assertRaisesRegex(RuntimeError, "expected CURR:DC"):
                await self.a._measurePoint(3, 1, False, 0, [":CONF:CURR:DC 5"])
            self.a._setAmplifier.assert_called_once_with(False)
            self.assertNotIn("MEAS1?", [c.args[0] for c in self.meter.query.call_args_list])

    async def test_ia_fails_early_on_persistent_zero(self):
        self.a._resetFpga = self.a._outputAc = AsyncMock()
        self.a._sendStatus = Mock()
        self.meter.query.side_effect = ["CURR AC", "CURR AC", "5A"] + ["0.000000E+00"] * 165
        with patch("logic.AutoCal.time.sleep"), patch("logic.AutoCal.asyncio.sleep", new=AsyncMock()):
            with self.assertRaisesRegex(ValueError, "10 A/COM"):
                await self.a._measurePoint(1, 1, True, 0.5, [":CONF:CURR:AC 5"], settle_sec=0)
        self.assertEqual(self.meter.query.call_count, 14)
        self.a._setAmplifier.assert_called_with(False)

    async def test_direct_dc_zero_point_valid(self):
        self.a._resetFpga = self.a._outputDc = AsyncMock()
        self.a._sendStatus = Mock()
        self.meter.query.side_effect = ["CURR", "CURR", "5 A"] + ["0"] * 6
        with patch("logic.AutoCal.time.sleep"), patch("logic.AutoCal.asyncio.sleep", new=AsyncMock()):
            result = await self.a._measurePoint(3, 1, False, 0, [":CONF:CURR:DC 5"],
                                                settle_sec=0, sample_sec=1e-12)
        self.assertEqual(result[:3], (0, 0, 5))

    @patch("logic.AutoCal.time.sleep")
    def test_primary_selector_after_ignored_conf(self, sleep):
        for mode, stale, expected, selectors in [
            ("DC", "CURR AC", "CURR", ['FUNC1 "CURR"']),
            ("DC", "CURR AC", "CURR DC", ['FUNC1 "CURR"', 'FUNC1 "CURR DC"']),
            ("AC", "CURR", "CURR AC", ['FUNC1 "CURR AC"']),
        ]:
            with self.subTest(mode=mode, selectors=selectors):
                self.meter.reset_mock()
                self.meter.query.side_effect = ([stale] * (4 * (1 + len(selectors)))
                                                + [expected, expected, "5 A", "0"])
                self.a._configureDmm([f":CONF:CURR:{mode} 5"], mode == "AC")
                self.assertEqual([c.args[0] for c in self.meter.write.call_args_list],
                                 [f"CONF:CURR:{mode} 5", f"CONF:CURR:{mode} AUTO", *selectors, "RANGE 5"])
                self.assertEqual(self.meter.query.call_args.args, ("MEAS1?",))

    @patch("logic.AutoCal.time.sleep")
    def test_selector_timeout_does_not_send_more_commands(self, sleep):
        self.meter.query.side_effect = ["CURR AC"] * 8 + [TimeoutError("late response")]
        with self.assertRaises(TimeoutError):
            self.a._configureDmm([":CONF:CURR:DC 5"], False)
        self.meter.write.assert_called_with('FUNC1 "CURR"')
        self.assertEqual(self.meter.write.call_count, 3)
