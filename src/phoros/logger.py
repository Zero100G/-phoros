"""The background logger: an independent process that owns the DAQ.

It runs three threads:

* acquisition: connects, identifies modules, configures channels, then scans
  at ``sample_rate_hz``. Any instrument error drops the link and reconnects
  with exponential backoff, so a cable pull or power cycle heals itself.
* writer: every ``flush_seconds`` moves new scans into the HDF5 file, so a
  slow disk never stalls acquisition.
* API: a small local HTTP server the dashboard polls (see ``api.py``).

Calibrations (see ``calibration.py``) are applied here, in software or on the
DAQ, so the buffer, the API and the HDF5 files hold calibrated values and the
raw values side by side. Changing a calibration starts a new HDF5 file, so
each file has a single calibration, recorded in its attributes.

The dashboard is only a viewer. Closing the browser, or stopping the
dashboard process, does not affect logging.

Run: ``phoros-logger --config config.toml``
"""

from __future__ import annotations

import argparse
import logging
import queue
import signal
import threading
import time

import numpy as np

from . import __version__
from .buffer import RingBuffer
from .calibration import CalibrationStore
from .config import Config, load
from .drivers import DaqConfigError, DaqConnectionError, DaqDriver, DaqError, create_driver
from .storage import Hdf5Writer

log = logging.getLogger("phoros.logger")

# Writer queue cap: about 10 minutes at 10 Hz. If the disk is gone for longer,
# oldest unsaved scans are dropped (and counted) rather than eating all RAM.
MAX_PENDING = 6000
ROTATE = "rotate"  # writer-queue marker: start a new file (calibration changed)


class _DaqCall:
    """A function to run on the acquisition thread, which owns the DAQ."""

    def __init__(self, fn):
        self.fn = fn
        self.done = threading.Event()
        self.result = None
        self.error: BaseException | None = None


class LoggerService:
    def __init__(self, cfg: Config, driver: DaqDriver | None = None):
        self.cfg = cfg
        self.driver = driver or create_driver(cfg.driver)
        n = len(cfg.channels)
        rate = cfg.acquisition.sample_rate_hz
        # Calibrated values (what everyone sees) and the raw DAQ readings.
        self.buffer = RingBuffer.for_duration(cfg.acquisition.buffer_seconds, rate, n)
        self.raw_buffer = RingBuffer.for_duration(cfg.acquisition.buffer_seconds, rate, n)
        self.writer = Hdf5Writer(cfg.storage, cfg.channels)
        self._pending: queue.Queue = queue.Queue(MAX_PENDING)
        self._calls: queue.Queue[_DaqCall] = queue.Queue()

        self.cal = CalibrationStore(
            cfg.calibration.file, [c.name for c in cfg.channels],
            {c.name: c.address for c in cfg.channels},
        )
        self.cal_mode = cfg.calibration.apply
        # The calibration in force, set only by the acquisition thread.
        self._gain = np.ones(n)
        self._offset = np.zeros(n)
        self._cal_changed = threading.Event()
        self.units = self.cal.units([c.units for c in cfg.channels])
        self.calibration_error = self.cal.load_error
        self.writer.units = list(self.units)
        self.writer.labels = self.cal.labels()
        self.writer.calibration = self._applied_info()
        if self.calibration_error:
            log.warning("calibration: %s", self.calibration_error)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._api = None

        self.started_at = time.time()
        self.state = "starting"  # connecting | connected | disconnected | config_error | stopped
        self.instrument: dict = {}
        self.last_error: str = ""
        self.last_error_time: float | None = None
        self.reconnects = 0
        self.samples = 0
        self.dropped = 0
        self.overruns = 0
        self.recording = cfg.storage.record_on_start
        self.storage_error: str = ""

    # ------------------------------------------------------------ control
    def start(self, with_api: bool = True) -> None:
        self._stop.clear()
        self._spawn(self._acquire_loop, "acquire")
        self._spawn(self._writer_loop, "writer")
        if with_api:
            from .api import ApiServer

            self._api = ApiServer(self, self.cfg.api.host, self.cfg.api.port)
            self._api.start()
        log.info("phoros logger %s started", __version__)

    def stop(self) -> None:
        self._stop.set()
        if self._api:
            self._api.stop()
        for t in self._threads:
            t.join(timeout=10)
        self._threads.clear()
        self.driver.close()
        self._flush_pending()
        self.writer.close()
        self._set_state("stopped")
        log.info("logger stopped")

    def wait(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(0.5)

    def set_recording(self, enabled: bool) -> None:
        with self._lock:
            self.recording = bool(enabled)
        log.info("recording %s", "enabled" if enabled else "disabled")

    def _spawn(self, target, name: str) -> None:
        t = threading.Thread(target=target, name=f"phoros-{name}", daemon=True)
        t.start()
        self._threads.append(t)

    def _set_state(self, state: str) -> None:
        with self._lock:
            self.state = state

    def _error(self, msg: str) -> None:
        log.error(msg)
        with self._lock:
            self.last_error = msg
            self.last_error_time = time.time()

    # ------------------------------------------------------------ acquisition
    def _acquire_loop(self) -> None:
        acq = self.cfg.acquisition
        backoff = acq.reconnect_initial_s
        first = True
        while not self._stop.is_set():
            self._set_state("connecting")
            try:
                self.driver.connect()
                info = self.driver.identify()
                self.instrument = info.as_dict()
                self.writer.instrument = self.instrument
                self.driver.configure(self.cfg.channels)
                self._apply_calibration()
            except DaqConfigError as exc:
                self.driver.close()
                self._set_state("config_error")
                self._error(f"configuration error: {exc}")
                self._stop.wait(acq.reconnect_max_s)
                continue
            except Exception as exc:  # noqa: BLE001 - any failure means retry
                self.driver.close()
                self._set_state("disconnected")
                self._error(f"connect failed: {exc}")
                self._stop.wait(backoff)
                backoff = min(backoff * 2, acq.reconnect_max_s)
                continue

            if not first:
                self.reconnects += 1
            first = False
            backoff = acq.reconnect_initial_s
            self._set_state("connected")
            log.info("acquiring %d channels at %.3g Hz", len(self.cfg.channels), acq.sample_rate_hz)
            try:
                self._scan_until_error()
            except DaqError as exc:
                self._error(f"acquisition error: {exc}")
            except Exception as exc:  # noqa: BLE001
                self._error(f"unexpected acquisition error: {exc!r}")
            self.driver.close()
            self._fail_calls()
            if not self._stop.is_set():
                self._set_state("disconnected")
                self._stop.wait(backoff)

    def _scan_until_error(self) -> None:
        period = 1.0 / self.cfg.acquisition.sample_rate_hz
        next_t = time.monotonic()
        while not self._stop.is_set():
            self._run_calls()
            if self._cal_changed.is_set():
                self._apply_calibration()
            reading = self.driver.read()
            t = time.time()
            if self.cal_mode == "daq":  # the DAQ already scaled it
                values = reading
                raw = (reading - self._offset) / self._gain
            else:
                raw = reading
                values = self._gain * reading + self._offset
            self.buffer.append(t, values)
            self.raw_buffer.append(t, raw)
            self.samples += 1
            self._enqueue((t, values, raw))
            next_t += period
            delay = next_t - time.monotonic()
            if delay > 0:
                self._stop.wait(delay)
            else:
                # The instrument is slower than the requested rate: re-anchor
                # instead of bursting to catch up.
                self.overruns += 1
                next_t = time.monotonic()

    def _enqueue(self, item) -> None:
        if not self.recording and item[0] != ROTATE:
            return
        try:
            self._pending.put_nowait(item)
        except queue.Full:
            try:
                self._pending.get_nowait()
            except queue.Empty:
                pass
            self.dropped += 1
            self._pending.put_nowait(item)

    # ------------------------------------------------------------ calibration
    def set_calibration(self, doc: dict) -> dict:
        """Validate, save and apply a calibration document (from the API).

        Raises CalibrationError if the document is invalid; nothing changes then.
        """
        stored = self.cal.replace(doc)
        with self._lock:
            self.units = self.cal.units([c.units for c in self.cfg.channels])
        self._cal_changed.set()
        log.info("calibration updated")
        return stored

    def _apply_calibration(self) -> None:
        """Put the stored calibration in force. Acquisition thread only."""
        self._cal_changed.clear()
        gain, offset = self.cal.arrays()
        units = self.cal.units([c.units for c in self.cfg.channels])
        errors = []
        if self.cal_mode == "daq":
            overrides = self.cal.channels
            for i, ch in enumerate(self.cfg.channels):
                wanted = ch.name in overrides and (overrides[ch.name].active or overrides[ch.name].units)
                try:
                    if wanted:
                        self.driver.set_scaling(ch, gain[i], offset[i], units[i])
                    else:
                        self.driver.clear_scaling(ch)
                except DaqConnectionError:
                    raise
                except DaqError as exc:
                    # Rejected: read this channel raw so values stay truthful.
                    errors.append(str(exc))
                    gain[i], offset[i] = 1.0, 0.0
                    try:
                        self.driver.clear_scaling(ch)
                    except DaqConnectionError:
                        raise
                    except DaqError:
                        pass
        changed = not (np.array_equal(gain, self._gain) and np.array_equal(offset, self._offset))
        self._gain, self._offset = gain, offset
        with self._lock:
            self.units = units
            self.calibration_error = "; ".join(errors) or self.cal.load_error
        for e in errors:
            self._error(f"DAQ scaling: {e}")
        info = self._applied_info()
        if changed or info["units"] != self.writer.units or info["labels"] != self.writer.labels:
            self._enqueue((ROTATE, info))

    def _applied_info(self) -> dict:
        """What the HDF5 file records about the calibration in force."""
        chans = self.cal.channels
        return {
            "apply": self.cal_mode,
            "units": list(self.units),
            "labels": self.cal.labels(),
            "channels": {
                c.name: {
                    "active": chans[c.name].active if c.name in chans else "",
                    "gain": float(self._gain[i]), "offset": float(self._offset[i]),
                    "units": self.units[i], "raw_units": c.units,
                } for i, c in enumerate(self.cfg.channels)
            },
            "document": self.cal.document(),
        }

    # ------------------------------------------------------------ DAQ calls
    def call_on_daq(self, fn, timeout: float = 10.0):
        """Run ``fn(driver)`` on the acquisition thread between scans."""
        if self.state != "connected":
            raise DaqError(f"DAQ not connected ({self.state})")
        call = _DaqCall(fn)
        self._calls.put(call)
        if not call.done.wait(timeout):
            raise DaqError("DAQ did not answer in time")
        if call.error:
            raise call.error
        return call.result

    def read_channel_setup(self, name: str) -> dict:
        ch = next((c for c in self.cfg.channels if c.name == name), None)
        if ch is None:
            raise KeyError(name)
        return self.call_on_daq(lambda d: d.read_channel_setup(ch))

    def _run_calls(self) -> None:
        while True:
            try:
                call = self._calls.get_nowait()
            except queue.Empty:
                return
            try:
                call.result = call.fn(self.driver)
            except BaseException as exc:  # noqa: BLE001 - handed back to the caller
                call.error = exc
            finally:
                call.done.set()
            if isinstance(call.error, DaqConnectionError):
                raise call.error

    def _fail_calls(self) -> None:
        while True:
            try:
                call = self._calls.get_nowait()
            except queue.Empty:
                return
            call.error = DaqError("DAQ disconnected")
            call.done.set()

    # ------------------------------------------------------------ writer
    def _writer_loop(self) -> None:
        while not self._stop.wait(self.cfg.storage.flush_seconds):
            self._flush_pending()
            if not self.recording and self.writer.is_open:
                self.writer.close()

    def _flush_pending(self) -> None:
        rows = []
        while True:
            try:
                item = self._pending.get_nowait()
            except queue.Empty:
                break
            if item[0] == ROTATE:
                self._write_rows(rows)
                rows = []
                self.writer.close()  # the next row opens a file with the new calibration
                self.writer.units = item[1]["units"]
                self.writer.labels = item[1]["labels"]
                self.writer.calibration = item[1]
            else:
                rows.append(item)
        self._write_rows(rows)

    def _write_rows(self, rows: list) -> None:
        if not rows:
            return
        t = np.array([r[0] for r in rows])
        v = np.vstack([r[1] for r in rows])
        raw = np.vstack([r[2] for r in rows])
        try:
            self.writer.write(t, v, raw)
            self.storage_error = ""
        except Exception as exc:  # noqa: BLE001 - disk full, permissions...
            self.storage_error = str(exc)
            self.dropped += len(rows)
            self._error(f"HDF5 write failed, {len(rows)} scans lost: {exc}")
            self.writer.close()

    # ------------------------------------------------------------ status
    def status(self) -> dict:
        latest = self.buffer.latest()
        latest_raw = self.raw_buffer.latest()
        chans = self.cal.channels
        shown = self.cal.labels()
        with self._lock:
            return {
                "version": __version__,
                "state": self.state,
                "connected": self.state == "connected",
                "driver": self.cfg.driver.type,
                "resource": self.cfg.driver.resource if self.cfg.driver.type != "simulated" else "",
                "instrument": self.instrument,
                "channels": [
                    {"name": c.name, "label": shown[i], "address": c.address, "function": c.function,
                     "units": self.units[i], "raw_units": c.units,
                     "calibration": chans[c.name].active if c.name in chans else "",
                     "gain": float(self._gain[i]), "offset": float(self._offset[i])}
                    for i, c in enumerate(self.cfg.channels)
                ],
                "calibration_apply": self.cal_mode,
                "calibration_error": self.calibration_error,
                "sample_rate_hz": self.cfg.acquisition.sample_rate_hz,
                "buffer_seconds": self.cfg.acquisition.buffer_seconds,
                "recording": self.recording,
                "current_file": str(self.writer.path) if self.writer.is_open else None,
                "rows_in_file": self.writer.rows_written if self.writer.is_open else 0,
                "storage_error": self.storage_error,
                "samples": self.samples,
                "dropped": self.dropped,
                "overruns": self.overruns,
                "reconnects": self.reconnects,
                "last_error": self.last_error,
                "last_error_time": self.last_error_time,
                "latest_time": latest[0] if latest else None,
                "latest_values": _nan_to_none(latest[1]) if latest else None,
                "latest_raw": _nan_to_none(latest_raw[1]) if latest_raw else None,
                "started_at": self.started_at,
                "now": time.time(),
            }


def _nan_to_none(a: np.ndarray) -> list:
    return [None if not np.isfinite(x) else float(x) for x in a]


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="phoros background DAQ logger")
    p.add_argument("--config", "-c", help="TOML config file (default: simulated DAQ)")
    p.add_argument("--simulate", action="store_true", help="force the simulated driver")
    p.add_argument("--log-level", default="INFO")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=args.log_level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    cfg = load(args.config)
    if args.simulate:
        cfg.driver.type = "simulated"

    service = LoggerService(cfg)

    def _shutdown(signum, _frame):
        log.info("signal %s received, stopping", signum)
        service._stop.set()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)
    service.start()
    log.info("API on %s", cfg.logger_url)
    service.wait()
    service.stop()


if __name__ == "__main__":
    main()
