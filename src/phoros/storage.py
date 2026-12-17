"""HDF5 storage with time-based file rotation and retention.

File layout (one file per ``rotate_minutes``)::

    /time      float64 [N]      UNIX time, seconds
    /values    float32 [N, C]   one column per channel, calibrated (NaN = overload/invalid)
    /raw       float32 [N, C]   the same readings before calibration
    attrs:     channel_names, channel_labels (names shown on the dashboard), channel_units, channel_raw_units, channel_addresses,
               channel_functions, instrument (JSON), calibration (JSON: per
               channel active calibration name, gain, offset; and the whole
               calibration document), created, phoros_version

A change of calibration or units starts a new file, so each file has one.

Files are written ``<prefix>_YYYYmmdd_HHMMSS.h5`` and kept open while
recording; data is flushed every ``flush_seconds``. A file that is still open
can be read with ``h5py.File(path, "r", swmr=True)``.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import h5py
import numpy as np

from . import __version__
from .config import ChannelConfig, StorageConfig

log = logging.getLogger(__name__)


@dataclass
class FileInfo:
    path: Path
    size: int
    mtime: float


class Hdf5Writer:
    def __init__(self, cfg: StorageConfig, channels: list[ChannelConfig]):
        self.cfg = cfg
        self.channels = channels
        self.directory = Path(cfg.directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._file: h5py.File | None = None
        self._opened_at = 0.0
        self.path: Path | None = None
        self.instrument: dict = {}
        self.units: list[str] | None = None  # None = configured units
        self.labels: list[str] | None = None  # None = configured names
        self.calibration: dict = {}
        self.rows_written = 0  # in current file

    # ------------------------------------------------------------ files
    def _new_path(self, now: float) -> Path:
        stamp = datetime.fromtimestamp(now).strftime("%Y%m%d_%H%M%S")
        path = self.directory / f"{self.cfg.file_prefix}_{stamp}.h5"
        n = 1
        while path.exists():
            path = self.directory / f"{self.cfg.file_prefix}_{stamp}_{n}.h5"
            n += 1
        return path

    def _open(self, now: float) -> None:
        self.path = self._new_path(now)
        n = len(self.channels)
        f = h5py.File(self.path, "w", libver="latest")
        chunk = 1024
        f.create_dataset("time", shape=(0,), maxshape=(None,), dtype="f8", chunks=(chunk,))
        for name in ("values", "raw"):
            f.create_dataset(
                name, shape=(0, n), maxshape=(None, n), dtype="f4", chunks=(chunk, n),
                fillvalue=np.nan,
            )
        f.attrs["channel_names"] = [c.name for c in self.channels]
        f.attrs["channel_labels"] = list(self.labels or [c.name for c in self.channels])
        f.attrs["channel_units"] = list(self.units or [c.units for c in self.channels])
        f.attrs["channel_raw_units"] = [c.units for c in self.channels]
        f.attrs["calibration"] = json.dumps(self.calibration)
        f.attrs["channel_addresses"] = [c.address for c in self.channels]
        f.attrs["channel_functions"] = [c.function for c in self.channels]
        f.attrs["instrument"] = json.dumps(self.instrument)
        f.attrs["created"] = datetime.fromtimestamp(now).isoformat()
        f.attrs["phoros_version"] = __version__
        f.swmr_mode = True  # readers may open the live file
        self._file = f
        self._opened_at = now
        self.rows_written = 0
        log.info("recording to %s", self.path)

    def close(self) -> None:
        if self._file is not None:
            try:
                self._file.flush()
                self._file.close()
            finally:
                log.info("closed %s (%d rows)", self.path, self.rows_written)
                self._file = None

    @property
    def is_open(self) -> bool:
        return self._file is not None

    # ------------------------------------------------------------ data
    def write(self, t: np.ndarray, v: np.ndarray, raw: np.ndarray | None = None) -> None:
        """Append a block of rows, rotating files when due. ``raw`` defaults to ``v``."""
        if not len(t):
            return
        now = float(t[-1])
        if self._file is None or now - self._opened_at >= self.cfg.rotate_minutes * 60:
            self.close()
            self._open(now)
            self.enforce_retention()
        f = self._file
        n0 = f["time"].shape[0]
        n1 = n0 + len(t)
        f["time"].resize((n1,))
        f["values"].resize((n1, v.shape[1]))
        f["raw"].resize((n1, v.shape[1]))
        f["time"][n0:n1] = t
        f["values"][n0:n1] = v.astype(np.float32)
        f["raw"][n0:n1] = (v if raw is None else raw).astype(np.float32)
        f.flush()
        self.rows_written += len(t)

    # ------------------------------------------------------------ retention
    def list_files(self) -> list[FileInfo]:
        out = []
        for p in self.directory.glob(f"{self.cfg.file_prefix}_*.h5"):
            try:
                st = p.stat()
            except FileNotFoundError:
                continue
            out.append(FileInfo(p, st.st_size, st.st_mtime))
        return sorted(out, key=lambda f: f.mtime)

    def enforce_retention(self, now: float | None = None) -> list[Path]:
        """Delete the oldest closed files above the size/age limits."""
        now = time.time() if now is None else now
        files = [f for f in self.list_files() if f.path != self.path]
        removed: list[Path] = []
        if self.cfg.max_age_days > 0:
            cutoff = now - self.cfg.max_age_days * 86400
            for f in list(files):
                if f.mtime < cutoff:
                    removed.append(f.path)
                    files.remove(f)
        if self.cfg.max_total_gb > 0:
            limit = self.cfg.max_total_gb * 1024**3
            current = self.path.stat().st_size if self.path and self.path.exists() else 0
            total = current + sum(f.size for f in files)
            while files and total > limit:
                f = files.pop(0)
                removed.append(f.path)
                total -= f.size
        for p in removed:
            try:
                os.remove(p)
                log.info("retention: deleted %s", p)
            except OSError as exc:
                log.warning("retention: cannot delete %s: %s", p, exc)
        return removed


def read_file(path: str | Path) -> dict:
    """Load a whole recording (for tests, export and analysis)."""
    with h5py.File(path, "r", swmr=True) as f:
        return {
            "time": f["time"][:],
            "values": f["values"][:],
            "raw": f["raw"][:] if "raw" in f else f["values"][:],
            "channel_names": [str(s) for s in f.attrs["channel_names"]],
            "channel_units": [str(s) for s in f.attrs["channel_units"]],
            "channel_labels": [str(s) for s in f.attrs.get("channel_labels", f.attrs["channel_names"])],
            "calibration": json.loads(f.attrs.get("calibration", "{}")),
            "instrument": json.loads(f.attrs["instrument"]),
        }
