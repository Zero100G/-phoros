"""Local HTTP API of the logger process (JSON).

GET  /status              connection, recording and counters
GET  /data?seconds=30     buffered scans: {"time": [...], "channels": {name: [...]}}
GET  /data?seconds=30&raw=1  the same, raw (uncalibrated) readings
GET  /files               HDF5 files on disk
POST /recording           body {"enabled": true|false}
GET  /calibration         calibration document (see calibration.py)
PUT  /calibration         replace it (validated; 400 with the reason if invalid)
GET  /channel_setup?name=CH1  units and scaling as the DAQ reports them

Bound to 127.0.0.1 by default. It has no authentication, so only bind it to
other interfaces on a trusted plant network.
"""

from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlparse

import numpy as np

from .calibration import CalibrationError
from .drivers import DaqError

if TYPE_CHECKING:
    from .logger import LoggerService

log = logging.getLogger(__name__)


def _clean(a: np.ndarray) -> list:
    return [None if not np.isfinite(x) else round(float(x), 9) for x in a]


class ApiServer:
    def __init__(self, service: "LoggerService", host: str, port: int):
        self.service = service
        handler = type("Handler", (_Handler,), {"service": service})
        self.httpd = ThreadingHTTPServer((host, port), handler)
        self.httpd.daemon_threads = True
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="phoros-api", daemon=True)

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class _Handler(BaseHTTPRequestHandler):
    service: "LoggerService"

    def log_message(self, fmt, *args):  # route to logging, quietly
        log.debug("%s - " + fmt, self.address_string(), *args)

    def _send(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        url = urlparse(self.path)
        if url.path == "/status":
            self._send(200, self.service.status())
        elif url.path == "/data":
            q = parse_qs(url.query)
            try:
                seconds = float(q.get("seconds", ["0"])[0]) or None
            except ValueError:
                return self._send(400, {"error": "seconds must be a number"})
            raw = q.get("raw", ["0"])[0] in ("1", "true")
            buf = self.service.raw_buffer if raw else self.service.buffer
            t, v = buf.snapshot(seconds)
            names = [c.name for c in self.service.cfg.channels]
            self._send(200, {
                "time": [float(x) for x in t],
                "channels": {n: _clean(v[:, i]) for i, n in enumerate(names)},
            })
        elif url.path == "/files":
            files = self.service.writer.list_files()
            self._send(200, {"files": [
                {"name": f.path.name, "size": f.size, "mtime": f.mtime} for f in reversed(files)
            ]})
        elif url.path == "/calibration":
            self._send(200, self.service.cal.document())
        elif url.path == "/channel_setup":
            name = parse_qs(url.query).get("name", [""])[0]
            try:
                self._send(200, self.service.read_channel_setup(name))
            except KeyError:
                self._send(404, {"error": f"no channel {name!r}"})
            except DaqError as exc:
                self._send(503, {"error": str(exc)})
        else:
            self._send(404, {"error": "not found"})

    def _body(self):
        length = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(length) or b"{}")

    def do_PUT(self):  # noqa: N802
        if urlparse(self.path).path != "/calibration":
            return self._send(404, {"error": "not found"})
        try:
            doc = self.service.set_calibration(self._body())
        except (ValueError, CalibrationError) as exc:  # JSON errors are ValueErrors too
            return self._send(400, {"error": str(exc)})
        except OSError as exc:
            return self._send(500, {"error": f"cannot save calibration file: {exc}"})
        self._send(200, doc)

    def do_POST(self):  # noqa: N802
        if urlparse(self.path).path == "/calibration":
            return self.do_PUT()
        if urlparse(self.path).path != "/recording":
            return self._send(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            enabled = body["enabled"]
            if not isinstance(enabled, bool):
                raise TypeError
        except (ValueError, KeyError, TypeError):
            return self._send(400, {"error": 'body must be {"enabled": true|false}'})
        self.service.set_recording(enabled)
        self._send(200, {"recording": self.service.recording})
