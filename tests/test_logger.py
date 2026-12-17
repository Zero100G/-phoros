"""End-to-end on the simulated DAQ: acquire, buffer, HDF5, API, reconnect."""

import json
import time
import urllib.error
import urllib.request

import numpy as np
import pytest

from phoros.drivers.simulated import SimulatedDriver
from phoros.logger import LoggerService
from phoros.storage import read_file


def wait_for(pred, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def get(svc, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{svc._api.port}{path}", timeout=2) as r:
        return json.loads(r.read())


def post(svc, path, body):
    req = urllib.request.Request(f"http://127.0.0.1:{svc._api.port}{path}",
                                 data=json.dumps(body).encode(), method="POST")
    with urllib.request.urlopen(req, timeout=2) as r:
        return json.loads(r.read())


def test_logs_to_hdf5_and_serves_api(cfg):
    svc = LoggerService(cfg)
    svc.start()
    try:
        assert wait_for(lambda: svc.samples >= 30)
        st = get(svc, "/status")
        assert st["connected"] and st["recording"]
        assert len(st["latest_values"]) == 5
        data = get(svc, "/data?seconds=1")
        assert set(data["channels"]) == {"CH1", "CH2", "CH3", "CH4", "CH5"}
        assert 0 < len(data["time"]) <= 52
        # buffer holds at most buffer_seconds * rate scans
        assert len(svc.buffer) <= 100
    finally:
        svc.stop()
    files = svc.writer.list_files()
    assert len(files) == 1
    d = read_file(files[0].path)
    assert d["values"].shape[1] == 5
    assert len(d["time"]) == svc.samples  # every scan saved
    assert np.all(np.diff(d["time"]) > 0)
    assert d["instrument"]["model"] == "SIM-DAQ"


def test_recording_toggle(cfg):
    svc = LoggerService(cfg)
    svc.start()
    try:
        assert wait_for(lambda: svc.writer.is_open)
        assert post(svc, "/recording", {"enabled": False}) == {"recording": False}
        assert wait_for(lambda: not svc.writer.is_open)
        assert get(svc, "/status")["current_file"] is None
        n = svc.samples
        assert wait_for(lambda: svc.samples > n + 5)  # still acquiring
    finally:
        svc.stop()


def test_reconnects_after_link_drop(cfg):
    cfg.driver.options["fail_after"] = 10
    svc = LoggerService(cfg, SimulatedDriver(cfg.driver))
    svc.start(with_api=False)
    try:
        assert wait_for(lambda: svc.reconnects == 1 and svc.state == "connected")
        assert "link dropped" in svc.last_error
        n = svc.samples
        assert wait_for(lambda: svc.samples > n + 5)
    finally:
        svc.stop()


def test_retries_while_daq_unreachable(cfg):
    cfg.driver.options["refuse_connect"] = True
    drv = SimulatedDriver(cfg.driver)
    svc = LoggerService(cfg, drv)
    svc.start(with_api=False)
    try:
        assert wait_for(lambda: svc.state == "disconnected")
        assert "connection refused" in svc.last_error
        drv.refuse_connect = False  # DAQ comes back
        assert wait_for(lambda: svc.state == "connected" and svc.samples > 0)
    finally:
        svc.stop()


def put(svc, path, body):
    req = urllib.request.Request(f"http://127.0.0.1:{svc._api.port}{path}",
                                 data=json.dumps(body).encode(), method="PUT")
    try:
        with urllib.request.urlopen(req, timeout=2) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


CAL = {"format": "phoros-calibration", "channels": {"CH1": {
    "units": "bar", "label": "Inlet pressure", "active": "A",
    "calibrations": [{"name": "A", "points": [[0, 1], [1, 3]]}]}}}


def _check_calibrated(svc):
    # the last 0.3 s: all taken after the calibration was applied
    cal = get(svc, "/data?seconds=0.3")
    raw = get(svc, "/data?seconds=0.3&raw=1")
    raw_at = dict(zip(raw["time"], raw["channels"]["CH1"]))
    pairs = [(v, raw_at[t]) for t, v in zip(cal["time"], cal["channels"]["CH1"]) if t in raw_at]
    assert len(pairs) > 5
    for v, r in pairs:
        assert v == pytest.approx(2 * r + 1, abs=1e-6)


@pytest.mark.parametrize("mode", ["logger", "daq"])
def test_calibration_applied_and_recorded(cfg, mode):
    cfg.calibration.apply = mode
    drv = SimulatedDriver(cfg.driver)
    svc = LoggerService(cfg, drv)
    svc.start()
    try:
        assert wait_for(lambda: svc.samples >= 5)
        code, body = put(svc, "/calibration", CAL)
        assert code == 200 and body["channels"]["CH1"]["active"] == "A"
        assert wait_for(lambda: get(svc, "/status")["channels"][0]["calibration"] == "A")
        n = svc.samples
        assert wait_for(lambda: svc.samples > n + 20)
        st = get(svc, "/status")
        assert st["channels"][0]["units"] == "bar" and st["channels"][0]["raw_units"] == "V"
        assert st["channels"][0]["label"] == "Inlet pressure" and st["channels"][1]["label"] == "CH2"
        assert st["latest_values"][0] == pytest.approx(2 * st["latest_raw"][0] + 1, abs=1e-6)
        assert st["latest_values"][1] == pytest.approx(st["latest_raw"][1])
        _check_calibrated(svc)
        setup = get(svc, "/channel_setup?name=CH1")
        assert setup["units"] == "V"
        assert setup["scaling"]["state"] is (mode == "daq")
        if mode == "daq":
            assert drv.scaling["101"] == (pytest.approx(2), pytest.approx(1), "bar")
        # an invalid document is refused and changes nothing
        code, body = put(svc, "/calibration", {"channels": {"CH1": {"active": "nope"}}})
        assert code == 400 and "does not exist" in body["error"]
        assert get(svc, "/calibration")["channels"]["CH1"]["active"] == "A"
    finally:
        svc.stop()
    # a calibration change starts a new file; the last one records it
    files = svc.writer.list_files()
    assert len(files) >= 2
    d = read_file(files[-1].path)
    assert d["channel_units"][0] == "bar"
    assert d["channel_labels"][:2] == ["Inlet pressure", "CH2"] and d["channel_names"][0] == "CH1"
    assert d["calibration"]["channels"]["CH1"]["gain"] == pytest.approx(2)
    np.testing.assert_allclose(d["values"][:, 0], 2 * d["raw"][:, 0] + 1, atol=1e-4)
    first = read_file(files[0].path)
    assert first["calibration"]["channels"]["CH1"]["gain"] == 1.0


def test_calibration_survives_restart(cfg):
    svc = LoggerService(cfg)
    svc.cal.replace(CAL)
    svc2 = LoggerService(cfg)
    assert svc2.units[0] == "bar"
    assert svc2.cal.arrays()[0][0] == pytest.approx(2)
