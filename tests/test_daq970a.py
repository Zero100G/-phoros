"""DAQ970A driver against a fake VISA instrument (no hardware)."""

import numpy as np
import pytest

from phoros.config import ChannelConfig, DriverConfig
from phoros.drivers import DaqConfigError, DaqConnectionError, create_driver
from phoros.drivers.keysight_daq970a import conf_commands, parse_ctype, parse_readings


class FakeInstrument:
    def __init__(self, slots=None, readings="+1.0E+00,+2.0E+00,+3.0E+00", errors=None):
        self.slots = slots or {1: "Keysight Technologies,DAQM901A,MY123,1.00"}
        self.readings = readings
        self.errors = list(errors or [])
        self.written = []
        self.timeout = None
        self.read_termination = self.write_termination = None
        self.closed = False
        self.dead = False

    def write(self, cmd):
        if self.dead:
            raise OSError("socket closed")
        self.written.append(cmd)

    def query(self, cmd):
        if self.dead:
            raise OSError("socket closed")
        self.written.append(cmd)
        if cmd == "*IDN?":
            return "Keysight Technologies,DAQ970A,MY58000001,A.03.02-01.00-03.02-00.02-02.00-02-02\n"
        if cmd.startswith("SYST:CTYP?"):
            return self.slots.get(int(cmd.split()[-1]), "Keysight Technologies,0,0,0")
        if cmd == "SYST:ERR?":
            return self.errors.pop(0) if self.errors else '+0,"No error"'
        if cmd == "READ?":
            return self.readings
        raise AssertionError(cmd)

    def close(self):
        self.closed = True


@pytest.fixture
def fake(monkeypatch):
    holder = {"inst": FakeInstrument()}

    class RM:
        def __init__(self, lib=""):
            pass

        def open_resource(self, res):
            if "bad" in res:
                raise OSError("no route to host")
            return holder["inst"]

        def close(self):
            pass

    import pyvisa

    monkeypatch.setattr(pyvisa, "ResourceManager", RM)
    return holder


def make(resource="TCPIP0::10.0.0.5::5025::SOCKET"):
    return create_driver(DriverConfig(type="daq970a", resource=resource, nplc=1))


def chans(*addrs):
    return [ChannelConfig(address=a, name=f"c{a}") for a in addrs]


def test_identify_lists_modules(fake):
    fake["inst"].slots = {1: "Keysight Technologies,DAQM901A,MY1,1.0",
                          3: "Keysight Technologies,DAQM907A,MY2,1.0"}
    d = make()
    d.connect()
    assert fake["inst"].read_termination == "\n"
    info = d.identify()
    assert info.model == "DAQ970A"
    assert [(m.slot, m.model) for m in info.modules] == [(1, "DAQM901A"), (3, "DAQM907A")]


def test_configure_and_read_reorders_to_config_order(fake):
    d = make()
    d.connect()
    d.configure(chans("103", "101", "102"))
    w = fake["inst"].written
    assert "ROUT:SCAN (@103,101,102)" in w
    assert "CONF:VOLT:DC AUTO,(@101)" in w
    # instrument returns ascending channel order: 101=1, 102=2, 103=3
    np.testing.assert_array_equal(d.read(), [3.0, 1.0, 2.0])


def test_overload_becomes_nan():
    v = parse_readings("+1.5E+00,+9.90000000E+37,-9.9E+37", 3)
    assert v[0] == 1.5 and np.isnan(v[1]) and np.isnan(v[2])


def test_wrong_count_raises():
    with pytest.raises(Exception):
        parse_readings("1,2", 3)


def test_missing_module_is_config_error(fake):
    d = make()
    d.connect()
    with pytest.raises(DaqConfigError, match="slot 2"):
        d.configure(chans("101", "201"))


def test_instrument_error_is_config_error(fake):
    fake["inst"].errors = ['-221,"Settings conflict"']
    d = make()
    d.connect()
    with pytest.raises(DaqConfigError, match="Settings conflict"):
        d.configure(chans("101"))


def test_connect_failure(fake):
    with pytest.raises(DaqConnectionError):
        make("TCPIP0::bad::5025::SOCKET").connect()


def test_dropped_link_raises_connection_error(fake):
    d = make()
    d.connect()
    d.configure(chans("101", "102", "103"))
    fake["inst"].dead = True
    with pytest.raises(DaqConnectionError):
        d.read()


def test_temperature_commands():
    ch = ChannelConfig(address="105", name="T", function="TEMP", units="degC",
                       options={"transducer": "TC", "type": "J"})
    assert conf_commands(ch, 2) == [
        "CONF:TEMP TC,J,(@105)", "UNIT:TEMP C,(@105)", "SENS:TEMP:NPLC 2,(@105)",
    ]


def test_empty_slot_parsing():
    assert parse_ctype(2, "Keysight Technologies,0,0,0") is None
    assert parse_ctype(2, "0,0,0,0") is None
    assert parse_ctype(1, "Keysight Technologies,DAQM901A,MY1,1.0").model == "DAQM901A"


def test_scaling_commands():
    from phoros.drivers.keysight_daq970a import scaling_commands, scpi_units

    assert scaling_commands("101", 2.5, -0.125, "bar") == [
        "CALC:SCAL:GAIN 2.5,(@101)", "CALC:SCAL:OFFS -0.125,(@101)",
        'CALC:SCAL:UNIT "bar",(@101)', "CALC:SCAL:STAT ON,(@101)",
    ]
    assert scpi_units('°C"x') == "Cx"
    assert len(scpi_units("mbar")) <= 3


def test_set_scaling_and_read_setup(fake):
    inst = fake["inst"]
    answers = {"SENS:FUNC? (@101)": '"VOLT"', "CALC:SCAL:STAT? (@101)": "1",
               "CALC:SCAL:GAIN? (@101)": "+2.0E+00", "CALC:SCAL:OFFS? (@101)": "-1.0E+00",
               "CALC:SCAL:UNIT? (@101)": '"bar"'}
    orig = inst.query
    inst.query = lambda cmd: answers.get(cmd) or orig(cmd)
    d = make()
    d.connect()
    ch = ChannelConfig(address="101", name="c101")
    d.set_scaling(ch, 2, -1, "bar")
    assert "CALC:SCAL:STAT ON,(@101)" in inst.written
    setup = d.read_channel_setup(ch)
    assert setup == {"function": "VOLT", "units": "V",
                     "scaling": {"state": True, "gain": 2.0, "offset": -1.0, "units": "bar"}}


def test_rejected_scaling_raises(fake):
    from phoros.drivers import DaqError

    d = make()
    d.connect()
    fake["inst"].errors = ['-113,"Undefined header"']
    with pytest.raises(DaqError, match="Undefined header"):
        d.set_scaling(ChannelConfig(address="101", name="c101"), 2, 0, "x")
