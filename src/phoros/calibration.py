"""Channel calibrations: up to 10 points per calibration, fitted to y = M*x + c.

Each channel can hold several named calibrations; at most one is *active*.
The active one is applied to every reading, either by the logger in software
(``calibration.apply = "logger"``, the default) or by the DAQ itself using its
Mx+B scaling (``"daq"``). Either way the logger keeps both the raw and the
calibrated value, so the dashboard can show them side by side.

Each channel can also carry a units override (for example ``bar`` for a
pressure transducer read in volts), which becomes the channel's displayed and
logged unit, and a ``label``: the name people see (for example ``Inlet
pressure``). The channel's ``name`` in config.toml stays its fixed key.

The calibration document is plain JSON, and is also the file format for
upload and download::

    {
      "format": "phoros-calibration", "version": 1,
      "channels": {
        "CH1": {
          "label": "Inlet pressure",
          "units": "bar",
          "active": "Bench 2026-12-17",
          "calibrations": [
            {"name": "Bench 2026-12-17", "created": "2026-12-17T15:00:00",
             "note": "", "points": [{"raw": 0.01, "reference": 0.0}, ...],
             "gain": 2.5, "offset": -0.02}
          ]
        }
      }
    }

``gain`` and ``offset`` are written for people reading the file; on import
they are always recomputed from the points. A CSV with the columns
``channel, calibration, raw, reference`` (and optionally ``units`` and
``label``) can be imported too.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

FORMAT = "phoros-calibration"
VERSION = 1
MAX_POINTS = 10
MIN_POINTS = 2
MAX_NAME = 60
MAX_UNITS = 16


class CalibrationError(ValueError):
    """A calibration or calibration file is invalid. The message says why."""


# --------------------------------------------------------------------- fit
@dataclass
class Fit:
    gain: float  # M
    offset: float  # c
    r2: float
    max_error: float  # largest |fitted - reference|
    residuals: list[float]

    def apply(self, raw):
        return self.gain * raw + self.offset

    def as_dict(self) -> dict:
        return {
            "gain": self.gain, "offset": self.offset, "r2": self.r2,
            "max_error": self.max_error, "residuals": self.residuals,
        }


def fit_points(points: list[tuple[float, float]]) -> Fit:
    """Least-squares straight line through (raw, reference) points.

    Two points give an exact two-point calibration; more points average out
    the noise. Raises CalibrationError when no usable line exists.
    """
    pts = [(float(r), float(y)) for r, y in points]
    if len(pts) < MIN_POINTS:
        raise CalibrationError(f"need at least {MIN_POINTS} points, have {len(pts)}")
    if len(pts) > MAX_POINTS:
        raise CalibrationError(f"at most {MAX_POINTS} points per calibration, have {len(pts)}")
    if not all(math.isfinite(v) for p in pts for v in p):
        raise CalibrationError("points must be finite numbers")
    x = np.array([p[0] for p in pts])
    y = np.array([p[1] for p in pts])
    if np.ptp(x) == 0:
        raise CalibrationError("all raw readings are the same: spread the points over the range")
    if np.ptp(y) == 0:
        raise CalibrationError("all reference values are the same: the gain would be zero")
    gain, offset = np.polyfit(x, y, 1)
    if gain == 0 or not math.isfinite(gain) or not math.isfinite(offset):
        raise CalibrationError("the fitted gain is zero: check the reference values")
    fitted = gain * x + offset
    resid = fitted - y
    ss_tot = float(np.sum((y - y.mean()) ** 2))
    r2 = 1.0 - float(np.sum(resid**2)) / ss_tot if ss_tot > 0 else 1.0
    return Fit(
        gain=float(gain), offset=float(offset), r2=r2,
        max_error=float(np.max(np.abs(resid))), residuals=[float(r) for r in resid],
    )


# --------------------------------------------------------------------- model
@dataclass
class Calibration:
    name: str
    points: list[tuple[float, float]]
    created: str = ""
    note: str = ""

    def fit(self) -> Fit:
        return fit_points(self.points)

    def as_dict(self) -> dict:
        d = {
            "name": self.name, "created": self.created, "note": self.note,
            "points": [{"raw": r, "reference": y} for r, y in self.points],
        }
        try:
            f = self.fit()
            d["gain"], d["offset"] = f.gain, f.offset
        except CalibrationError:
            pass
        return d


@dataclass
class ChannelCal:
    units: str = ""  # "" = use the channel's configured units
    label: str = ""  # "" = use the channel's configured name
    active: str = ""  # "" = no calibration applied
    calibrations: list[Calibration] = field(default_factory=list)

    def get(self, name: str) -> Calibration | None:
        return next((c for c in self.calibrations if c.name == name), None)

    def active_fit(self) -> Fit | None:
        cal = self.get(self.active) if self.active else None
        return cal.fit() if cal else None

    def as_dict(self) -> dict:
        return {
            "label": self.label, "units": self.units, "active": self.active,
            "calibrations": [c.as_dict() for c in self.calibrations],
        }


def _clean_name(name: Any, what: str) -> str:
    s = str(name or "").strip()
    if not s:
        raise CalibrationError(f"{what} needs a name")
    if len(s) > MAX_NAME:
        raise CalibrationError(f"{what} name is longer than {MAX_NAME} characters: {s[:20]}...")
    return s


def _clean_units(units: Any) -> str:
    s = str(units or "").strip()
    if len(s) > MAX_UNITS:
        raise CalibrationError(f"units {s!r} are longer than {MAX_UNITS} characters")
    if any(ch in s for ch in "\"'\n\r"):
        raise CalibrationError(f"units {s!r} may not contain quotes or line breaks")
    return s


def _clean_label(label: Any) -> str:
    s = " ".join(str(label or "").split())
    if len(s) > MAX_NAME:
        raise CalibrationError(f"channel name {s[:20]!r}... is longer than {MAX_NAME} characters")
    if any(ch in s for ch in "\"'"):
        raise CalibrationError(f"channel name {s!r} may not contain quotes")
    return s


def _parse_point(p: Any) -> tuple[float, float]:
    if isinstance(p, dict):
        r, y = p.get("raw"), p.get("reference")
    elif isinstance(p, (list, tuple)) and len(p) == 2:
        r, y = p
    else:
        raise CalibrationError(f"a point must be {{'raw': x, 'reference': y}}, got {p!r}")
    try:
        r, y = float(r), float(y)
    except (TypeError, ValueError) as exc:
        raise CalibrationError(f"point values must be numbers, got {p!r}") from exc
    if not (math.isfinite(r) and math.isfinite(y)):
        raise CalibrationError(f"point values must be finite, got {p!r}")
    return r, y


def parse_calibration(d: Any, channel: str) -> Calibration:
    if not isinstance(d, dict):
        raise CalibrationError(f"{channel}: each calibration must be an object")
    name = _clean_name(d.get("name"), f"{channel}: calibration")
    points = [_parse_point(p) for p in d.get("points") or []]
    cal = Calibration(name=name, points=points, created=str(d.get("created") or ""),
                      note=str(d.get("note") or ""))
    try:
        cal.fit()
    except CalibrationError as exc:
        raise CalibrationError(f"{channel} / {name}: {exc}") from exc
    return cal


def parse_channel(d: Any, channel: str) -> ChannelCal:
    if not isinstance(d, dict):
        raise CalibrationError(f"{channel}: must be an object")
    cals = [parse_calibration(c, channel) for c in d.get("calibrations") or []]
    names = [c.name for c in cals]
    if len(set(names)) != len(names):
        raise CalibrationError(f"{channel}: calibration names must be unique")
    active = str(d.get("active") or "").strip()
    if active and active not in names:
        raise CalibrationError(f"{channel}: active calibration {active!r} does not exist")
    return ChannelCal(units=_clean_units(d.get("units")), active=active, calibrations=cals,
                      label=_clean_label(d.get("label")))


def parse_document(data: Any, channel_names: list[str], addresses: dict[str, str] | None = None,
                   strict: bool = True) -> tuple[dict[str, ChannelCal], list[str]]:
    """Validate a calibration document. Returns (channels, warnings).

    Channels may be keyed by name or by address (``"101"``). Unknown channels
    raise in strict mode and are skipped with a warning otherwise.
    """
    if not isinstance(data, dict):
        raise CalibrationError("a calibration file must be a JSON object")
    if data.get("format", FORMAT) != FORMAT:
        raise CalibrationError(f"not a {FORMAT} file (format is {data.get('format')!r})")
    chans = data.get("channels")
    if not isinstance(chans, dict):
        raise CalibrationError("missing 'channels' object")
    by_addr = {a: n for n, a in (addresses or {}).items()}
    out: dict[str, ChannelCal] = {}
    warnings: list[str] = []
    for key, value in chans.items():
        name = key if key in channel_names else by_addr.get(key)
        if name is None:
            msg = f"unknown channel {key!r} (channels: {', '.join(channel_names)})"
            if strict:
                raise CalibrationError(msg)
            warnings.append(msg + ": skipped")
            continue
        out[name] = parse_channel(value, name)
    check_labels(out, channel_names)
    return out, warnings


def labels(channels: dict[str, ChannelCal], channel_names: list[str]) -> list[str]:
    return [(channels[n].label if n in channels else "") or n for n in channel_names]


def check_labels(channels: dict[str, ChannelCal], channel_names: list[str]) -> None:
    """Shown channel names must be unique, or nobody can tell channels apart."""
    seen: dict[str, str] = {}
    for key, shown in zip(channel_names, labels(channels, channel_names)):
        other = seen.get(shown.casefold())
        if other:
            raise CalibrationError(f"two channels would both be called {shown!r} ({other} and {key})")
        seen[shown.casefold()] = key


def parse_csv(text: str, channel_names: list[str], addresses: dict[str, str] | None = None
              ) -> tuple[dict[str, ChannelCal], list[str]]:
    """Read ``channel,calibration,raw,reference[,units][,label]`` rows (header required)."""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    fields = {(f or "").strip().lower(): f for f in reader.fieldnames or []}
    need = ["channel", "calibration", "raw", "reference"]
    missing = [f for f in need if f not in fields]
    if missing:
        raise CalibrationError(f"CSV needs the columns {', '.join(need)}; missing {', '.join(missing)}")
    by_addr = {a: n for n, a in (addresses or {}).items()}
    chans: dict[str, dict] = {}
    for i, row in enumerate(reader, start=2):
        get = lambda k: (row.get(fields[k]) or "").strip() if k in fields else ""  # noqa: E731
        if not get("channel"):
            continue
        key = get("channel")
        key = key if key in channel_names else by_addr.get(key, key)
        ch = chans.setdefault(key, {"units": "", "label": "", "calibrations": {}})
        for k in ("units", "label"):
            if get(k):
                ch[k] = get(k)
        if not get("calibration"):
            continue  # a row that only sets units or name
        cal = ch["calibrations"].setdefault(get("calibration"), [])
        try:
            cal.append([float(get("raw")), float(get("reference"))])
        except ValueError as exc:
            raise CalibrationError(f"CSV line {i}: raw and reference must be numbers") from exc
    doc = {"channels": {
        ch: {
            "units": d["units"],
            "label": d["label"],
            "active": next(iter(d["calibrations"]), ""),
            "calibrations": [{"name": n, "points": p} for n, p in d["calibrations"].items()],
        } for ch, d in chans.items()
    }}
    return parse_document(doc, channel_names, addresses, strict=False)


def to_csv(channels: dict[str, ChannelCal]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["channel", "calibration", "raw", "reference", "units", "label"])
    for name, ch in channels.items():
        if not ch.calibrations:
            w.writerow([name, "", "", "", ch.units, ch.label])
        for cal in ch.calibrations:
            for r, y in cal.points:
                w.writerow([name, cal.name, repr(r), repr(y), ch.units, ch.label])
    return buf.getvalue()


def merge(base: dict[str, ChannelCal], incoming: dict[str, ChannelCal]) -> dict[str, ChannelCal]:
    """Imported calibrations are added; one with the same name replaces the old one.

    Imported units replace the channel's units when given. The channel's
    active calibration changes only if the file names one.
    """
    out = {k: ChannelCal(units=v.units, label=v.label, active=v.active, calibrations=list(v.calibrations))
           for k, v in base.items()}
    for name, new in incoming.items():
        cur = out.setdefault(name, ChannelCal())
        for cal in new.calibrations:
            cur.calibrations = [c for c in cur.calibrations if c.name != cal.name] + [cal]
        if new.units:
            cur.units = new.units
        if new.label:
            cur.label = new.label
        if new.active:
            cur.active = new.active
    return out


def document(channels: dict[str, ChannelCal]) -> dict:
    return {
        "format": FORMAT, "version": VERSION,
        "saved": datetime.now().isoformat(timespec="seconds"),
        "channels": {k: v.as_dict() for k, v in channels.items()},
    }


# --------------------------------------------------------------------- store
class CalibrationStore:
    """The calibration document for a fixed channel list, saved to a JSON file.

    Thread-safe. :meth:`arrays` gives per-channel gain/offset arrays (1 and 0
    where no calibration is active) for applying to a scan.
    """

    def __init__(self, path: str | Path | None, channel_names: list[str],
                 addresses: dict[str, str] | None = None):
        self.path = Path(path) if path else None
        self.names = list(channel_names)
        self.addresses = dict(addresses or {})
        self._lock = threading.Lock()
        self._channels: dict[str, ChannelCal] = {}
        self.load_error = ""
        if self.path and self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                self._channels, warnings = parse_document(data, self.names, self.addresses, strict=False)
                self.load_error = "; ".join(warnings)
            except (OSError, ValueError) as exc:
                # A broken file must not stop logging: run uncalibrated and say so.
                self.load_error = f"cannot load {self.path}: {exc}"

    @property
    def channels(self) -> dict[str, ChannelCal]:
        with self._lock:
            return dict(self._channels)

    def document(self) -> dict:
        with self._lock:
            return document(self._channels)

    def replace(self, data: Any) -> dict:
        """Validate and store a whole document (strict). Returns the stored document."""
        channels, _ = parse_document(data, self.names, self.addresses, strict=True)
        with self._lock:
            self._channels = channels
            doc = document(channels)
            self._save(doc)
        return doc

    def _save(self, doc: dict) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)  # never leaves a half-written file

    def units(self, configured: list[str]) -> list[str]:
        with self._lock:
            return [
                (self._channels.get(n).units if n in self._channels else "") or u
                for n, u in zip(self.names, configured)
            ]

    def labels(self) -> list[str]:
        with self._lock:
            return labels(self._channels, self.names)

    def arrays(self) -> tuple[np.ndarray, np.ndarray]:
        gain = np.ones(len(self.names))
        offset = np.zeros(len(self.names))
        with self._lock:
            for i, n in enumerate(self.names):
                ch = self._channels.get(n)
                fit = ch.active_fit() if ch else None
                if fit:
                    gain[i], offset[i] = fit.gain, fit.offset
        return gain, offset
