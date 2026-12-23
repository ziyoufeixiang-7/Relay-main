from unittest.mock import Mock
import pytest
from probe_mp730889 import probe


def test_serial_read():
    meter = Mock()
    meter.query.side_effect = ["Multicomp Pro,MP730889,SN,1", "1.2", "-1E-2", "0"]
    probe(meter, "ASRL3::INSTR", 115200, "\r\n", True)
    assert meter.baud_rate == 115200
    assert meter.write_termination == "\r\n"
    assert [c.args[0] for c in meter.query.call_args_list] == ["*IDN?"] + [":READ?"] * 3
    meter.write.assert_not_called()


@pytest.mark.parametrize("identity", ["", "X,MP7308890", "RIGOL,DM3068"])
def test_no_read_on_unknown_identity(identity):
    meter = Mock()
    meter.query.return_value = identity
    with pytest.raises(ValueError):
        probe(meter, "USB0::1::2::3::INSTR", 115200, "\n", True)
    meter.query.assert_called_once_with("*IDN?")


@pytest.mark.parametrize("raw", ["OL", "NaN", "9.9E37", "1.2 V"])
def test_invalid_read(raw):
    meter = Mock()
    meter.query.side_effect = ["MP730889", raw]
    with pytest.raises(ValueError):
        probe(meter, "ASRL3::INSTR", 115200, "\n", True)
