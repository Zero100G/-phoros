import pytest

from phoros.config import from_dict


@pytest.fixture
def cfg(tmp_path):
    return from_dict({
        "driver": {"type": "simulated", "options": {"seed": 1}},
        "acquisition": {"sample_rate_hz": 50, "buffer_seconds": 2,
                        "reconnect_initial_s": 0.05, "reconnect_max_s": 0.2},
        "storage": {"directory": str(tmp_path / "data"), "flush_seconds": 0.1},
        "api": {"port": 0},
        "calibration": {"file": str(tmp_path / "calibrations.json")},
    })
