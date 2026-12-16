"""The background logger: an independent process that owns the DAQ.

It runs three threads:

* acquisition: connects, identifies modules, configures channels, then scans
  at ``sample_rate_hz``. Any instrument error drops the link and reconnects
  with exponential backoff, so a cable pull or power cycle heals itself.
* writer: every ``flush_seconds`` moves new scans into the HDF5 file, so a
  slow disk never stalls acquisition.
* API: a small local HTTP server the dashboard polls (see ``api.py``).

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
from .config import Config, load
from .drivers import DaqConfigError, DaqDriver, DaqError, create_driver
from .storage import Hdf5Writer

log = logging.getLogger("phoros.logger")

# Writer queue cap: about 10 minutes at 10 Hz. If the disk is gone for longer,
# oldest unsaved scans are dropped (and counted) rather than eating all RAM.
MAX_PENDING = 6000


class LoggerService:
    def __init__(self, cfg: Config, driver: DaqDriver | None = None):
        self.cfg = cfg
        self.driver = driver or create_driver(cfg.driver)
        self.buffer = RingBuffer.for_duration(
            cfg.acquisition.buffer_seconds, cfg.acquisition.sample_rate_hz, len(cfg.channels)
        )
        self.writer = Hdf5Writer(cfg.storage, cfg.channels)
        self._pending: queue.Queue[tuple[float, np.ndarray]] = queue.Queue(MAX_PENDING)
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
            if not self._stop.is_set():
                self._set_state("disconnected")
                self._stop.wait(backoff)

    def _scan_until_error(self) -> None:
        period = 1.0 / self.cfg.acquisition.sample_rate_hz
        next_t = time.monotonic()
        while not self._stop.is_set():
            values = self.driver.read()
            t = time.time()
            self.buffer.append(t, values)
            self.samples += 1
            self._enqueue(t, values)
            next_t += period
            delay = next_t - time.monotonic()
            if delay > 0:
                self._stop.wait(delay)
            else:
                # The instrument is slower than the requested rate: re-anchor
                # instead of bursting to catch up.
                self.overruns += 1
                next_t = time.monotonic()

    def _enqueue(self, t: float, values: np.ndarray) -> None:
        if not self.recording:
            return
        try:
            self._pending.put_nowait((t, values))
        except queue.Full:
            try:
                self._pending.get_nowait()
            except queue.Empty:
                pass
            self.dropped += 1
            self._pending.put_nowait((t, values))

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
                rows.append(self._pending.get_nowait())
            except queue.Empty:
                break
        if not rows:
            return
        t = np.array([r[0] for r in rows])
        v = np.vstack([r[1] for r in rows])
        try:
            self.writer.write(t, v)
            self.storage_error = ""
        except Exception as exc:  # noqa: BLE001 - disk full, permissions...
            self.storage_error = str(exc)
            self.dropped += len(rows)
            self._error(f"HDF5 write failed, {len(rows)} scans lost: {exc}")
            self.writer.close()

    # ------------------------------------------------------------ status
    def status(self) -> dict:
        latest = self.buffer.latest()
        with self._lock:
            return {
                "version": __version__,
                "state": self.state,
                "connected": self.state == "connected",
                "driver": self.cfg.driver.type,
                "resource": self.cfg.driver.resource if self.cfg.driver.type != "simulated" else "",
                "instrument": self.instrument,
                "channels": [
                    {"name": c.name, "address": c.address, "function": c.function, "units": c.units}
                    for c in self.cfg.channels
                ],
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
