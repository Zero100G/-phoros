import os
import time

import numpy as np

from phoros.config import StorageConfig, default_channels
from phoros.storage import Hdf5Writer, read_file


def test_write_and_read_back(tmp_path):
    w = Hdf5Writer(StorageConfig(directory=str(tmp_path)), default_channels())
    w.instrument = {"model": "SIM"}
    t0 = time.time()
    w.write(np.array([t0, t0 + 1]), np.array([[1, 2, 3, 4, 5], [6, 7, np.nan, 9, 10.0]]))
    w.write(np.array([t0 + 2]), np.arange(5.0)[None, :])
    path = w.path
    w.close()
    d = read_file(path)
    assert d["values"].shape == (3, 5)
    assert np.isnan(d["values"][1, 2])
    assert d["channel_names"] == ["CH1", "CH2", "CH3", "CH4", "CH5"]
    assert d["instrument"] == {"model": "SIM"}
    np.testing.assert_allclose(d["time"], [t0, t0 + 1, t0 + 2])


def test_rotation(tmp_path):
    w = Hdf5Writer(StorageConfig(directory=str(tmp_path), rotate_minutes=1), default_channels())
    t0 = time.time()
    w.write(np.array([t0]), np.zeros((1, 5)))
    first = w.path
    w.write(np.array([t0 + 30]), np.zeros((1, 5)))
    assert w.path == first
    w.write(np.array([t0 + 61]), np.zeros((1, 5)))
    assert w.path != first
    w.close()
    assert len(w.list_files()) == 2
    assert read_file(first)["values"].shape == (2, 5)


def test_retention_by_age_and_size(tmp_path):
    cfg = StorageConfig(directory=str(tmp_path), max_age_days=1, max_total_gb=0)
    w = Hdf5Writer(cfg, default_channels())
    now = time.time()
    for i, age_days in enumerate([3, 2, 0.5]):
        p = tmp_path / f"phoros_2026010{i}_000000.h5"
        p.write_bytes(b"x" * 1000)
        os.utime(p, (now - age_days * 86400,) * 2)
    removed = w.enforce_retention(now)
    assert sorted(p.name for p in removed) == ["phoros_20260100_000000.h5", "phoros_20260101_000000.h5"]

    cfg.max_age_days = 0
    cfg.max_total_gb = 1500 / 1024**3  # room for one 1000-byte file
    (tmp_path / "phoros_20260105_000000.h5").write_bytes(b"x" * 1000)
    removed = w.enforce_retention(now)
    assert len(removed) == 1 and len(w.list_files()) == 1
