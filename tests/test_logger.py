"""End-to-end on the simulated DAQ: acquire, buffer, HDF5, API, reconnect."""

import json
import time
import urllib.request

import numpy as np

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
