"""Keysight DAQ970A driver (PyVISA, Ethernet).

Talks plain SCPI over a raw LAN socket (port 5025) or VXI-11. Each ``read()``
is one ``READ?``: the instrument scans every configured channel once and
returns the values.

NEEDS HARDWARE VERIFICATION. Written from the DAQ970A programming guide and
the 34970A/34980A family conventions, not yet run against a real unit. Items
to check on first connection are marked ``VERIFY`` below; ``phoros-probe``
exercises all of them.
"""

from __future__ import annotations

import logging

import numpy as np

from ..config import ChannelConfig, DriverConfig
from .base import (
    DaqConfigError,
    DaqConnectionError,
    DaqDriver,
    DaqError,
    InstrumentInfo,
    ModuleInfo,
)

log = logging.getLogger(__name__)

# The DAQ970A reports overloads as +/-9.9E+37.
OVERLOAD = 9.9e37

SLOTS = (1, 2, 3)

# Functions that accept an NPLC setting.
_NPLC_FUNCS = {"VOLT:DC", "CURR:DC", "RES", "FRES", "TEMP"}
# Functions whose CONFigure takes a range argument.
_RANGE_FUNCS = {"VOLT:DC", "VOLT:AC", "CURR:DC", "CURR:AC", "RES", "FRES"}

MODULE_DESCRIPTIONS = {
    "DAQM900A": "20-ch solid-state multiplexer",
    "DAQM901A": "20-ch armature multiplexer (+2 current)",
    "DAQM902A": "16-ch reed multiplexer",
    "DAQM903A": "20-ch actuator / GP switch",
    "DAQM904A": "4x8 two-wire matrix switch",
    "DAQM905A": "Dual 1:4 RF multiplexer",
    "DAQM907A": "Multifunction (DIO, totalizer, DAC)",
    "DAQM909A": "4-ch 24-bit digitizer",
}


def parse_idn(text: str) -> tuple[str, str, str, str]:
    parts = [p.strip() for p in text.strip().split(",")]
    parts += [""] * (4 - len(parts))
    return parts[0], parts[1], parts[2], parts[3]


def parse_ctype(slot: int, text: str) -> ModuleInfo | None:
    """Parse a ``SYST:CTYP? <slot>`` answer. None means an empty slot.

    VERIFY: expected ``Keysight Technologies,DAQM901A,<serial>,<fw>`` for a
    fitted module. Empty slots are taken to answer with model ``0`` (the
    34970A convention); any answer without a DAQM/34xxx model is treated as
    empty.
    """
    _, model, serial, fw = parse_idn(text)
    if not model or model == "0" or not any(ch.isalpha() for ch in model):
        return None
    return ModuleInfo(
        slot=slot,
        model=model,
        description=MODULE_DESCRIPTIONS.get(model, ""),
        serial=serial,
        firmware=fw,
    )


def parse_readings(text: str, expected: int) -> np.ndarray:
    """Parse a ``READ?`` reply with only values (no units/time/channel)."""
    try:
        vals = np.array([float(v) for v in text.strip().split(",") if v.strip()], dtype=float)
    except ValueError as exc:
        raise DaqError(f"unparseable reading: {text[:80]!r}") from exc
    if vals.size != expected:
        raise DaqError(f"expected {expected} readings, got {vals.size}: {text[:80]!r}")
    vals[np.abs(vals) >= OVERLOAD * 0.99] = np.nan
    return vals


def channel_slot(address: str) -> int:
    if len(address) != 3 or not address.isdigit():
        raise DaqConfigError(f"DAQ970A channel address must be 3 digits like '101', got {address!r}")
    return int(address[0])


def conf_commands(ch: ChannelConfig, nplc: float) -> list[str]:
    """SCPI commands that set up one channel."""
    func = ch.function.upper()
    at = f"(@{ch.address})"
    if func == "TEMP":
        transducer = str(ch.options.get("transducer", "TC")).upper()
        ttype = str(ch.options.get("type", "K")).upper()
        cmds = [f"CONF:TEMP {transducer},{ttype},{at}"]
        unit = {"DEGC": "C", "C": "C", "DEGF": "F", "F": "F", "K": "K"}.get(ch.units.upper())
        if unit:
            cmds.append(f"UNIT:TEMP {unit},{at}")
    elif func in _RANGE_FUNCS:
        cmds = [f"CONF:{func} {ch.range},{at}"]
    else:
        cmds = [f"CONF:{func} {at}"]
    if func in _NPLC_FUNCS:
        cmds.append(f"SENS:{func}:NPLC {nplc},{at}")
    return cmds


class Daq970aDriver(DaqDriver):
    def __init__(self, cfg: DriverConfig):
        super().__init__(cfg)
        self._rm = None
        self._inst = None
        self._modules: list[ModuleInfo] = []
        # READ? returns channels in ascending channel number, not config order.
        self._order: np.ndarray | None = None

    # ------------------------------------------------------------ link
    def connect(self) -> None:
        import pyvisa

        self.close()
        try:
            self._rm = pyvisa.ResourceManager(self.cfg.options.get("visa_library", ""))
            inst = self._rm.open_resource(self.cfg.resource)
            inst.timeout = self.cfg.timeout_ms
            if self.cfg.resource.upper().endswith("::SOCKET"):
                inst.read_termination = "\n"
                inst.write_termination = "\n"
            self._inst = inst
            self._write("*CLS")
            idn = self._query("*IDN?")
        except DaqError:
            self.close()
            raise
        except Exception as exc:  # pyvisa raises several types (VisaIOError, OSError...)
            self.close()
            raise DaqConnectionError(f"cannot open {self.cfg.resource}: {exc}") from exc
        if "DAQ970" not in idn.upper() and "DAQ973" not in idn.upper():
            log.warning("connected instrument is not a DAQ970A/973A: %s", idn)
        log.info("connected: %s", idn)

    def close(self) -> None:
        for obj in (self._inst, self._rm):
            if obj is not None:
                try:
                    obj.close()
                except Exception:  # noqa: BLE001 - closing a dead link must not raise
                    pass
        self._inst = None
        self._rm = None

    # ------------------------------------------------------------ setup
    def identify(self) -> InstrumentInfo:
        mfr, model, serial, fw = parse_idn(self._query("*IDN?"))
        modules = []
        for slot in SLOTS:
            info = parse_ctype(slot, self._query(f"SYST:CTYP? {slot}"))
            if info:
                modules.append(info)
        self._modules = modules
        return InstrumentInfo(mfr, model, serial, fw, modules)

    def configure(self, channels: list[ChannelConfig]) -> None:
        if not self._modules:
            self.identify()
        fitted = {m.slot for m in self._modules}
        for ch in channels:
            slot = channel_slot(ch.address)
            if slot not in fitted:
                raise DaqConfigError(
                    f"channel {ch.name} ({ch.address}) needs a module in slot {slot}; "
                    f"fitted slots: {sorted(fitted) or 'none'}"
                )

        self._write("*RST")
        self._write("*CLS")
        for ch in channels:
            for cmd in conf_commands(ch, self.cfg.nplc):
                self._write(cmd)
        scan = ",".join(ch.address for ch in channels)
        self._write(f"ROUT:SCAN (@{scan})")
        # Readings only: no units, channel numbers or timestamps in the reply.
        # VERIFY: FORM:READ:* names match the DAQ970A guide (34970A heritage).
        self._write("FORM:READ:UNIT OFF")
        self._write("FORM:READ:CHAN OFF")
        self._write("FORM:READ:TIME OFF")
        self._write("FORM:READ:ALAR OFF")
        self._write("TRIG:SOUR IMM")
        self._write("TRIG:COUN 1")
        errors = self.drain_errors()
        if errors:
            raise DaqConfigError("instrument rejected setup: " + "; ".join(errors))

        # Map scan (ascending) order back to config order.
        sorted_addrs = sorted(int(ch.address) for ch in channels)
        self._order = np.array([sorted_addrs.index(int(ch.address)) for ch in channels])
        self.channels = list(channels)

    def drain_errors(self, limit: int = 20) -> list[str]:
        errors = []
        for _ in range(limit):
            reply = self._query("SYST:ERR?")
            if reply.strip().startswith(("+0", "0")):
                break
            errors.append(reply.strip())
        return errors

    # ------------------------------------------------------------ data
    def read(self) -> np.ndarray:
        if self._order is None:
            raise DaqError("read() before configure()")
        # VERIFY: READ? on a scan list returns one comma-separated line with
        # all channels; with NPLC 1 and 5 channels expect ~0.1-0.2 s per call.
        vals = parse_readings(self._query("READ?"), len(self._order))
        return vals[self._order]

    # ------------------------------------------------------------ io
    def _require(self):
        if self._inst is None:
            raise DaqConnectionError("not connected")
        return self._inst

    def _write(self, cmd: str) -> None:
        inst = self._require()
        try:
            inst.write(cmd)
        except Exception as exc:
            raise DaqConnectionError(f"write {cmd!r} failed: {exc}") from exc

    def _query(self, cmd: str) -> str:
        inst = self._require()
        try:
            return inst.query(cmd)
        except Exception as exc:
            raise DaqConnectionError(f"query {cmd!r} failed: {exc}") from exc
