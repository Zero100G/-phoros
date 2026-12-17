"""Configuration loading.

All settings live in one TOML file (see ``config.example.toml``). The same file
is read by the logger process and by the dashboard, so both agree on where the
logger's API is and what the channels are called.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib


@dataclass
class ChannelConfig:
    """One measurement channel.

    ``address`` is the driver's own channel name: ``"101"`` for DAQ970A slot 1
    channel 01, and later e.g. ``"cDAQ1Mod1/ai0"`` for NI.
    """

    address: str
    name: str
    function: str = "VOLT:DC"
    range: str = "AUTO"
    units: str = "V"
    # Free-form extra options passed to the driver (e.g. thermocouple type).
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class DriverConfig:
    type: str = "simulated"  # "daq970a" or "simulated" ("cdaq9189" later)
    resource: str = ""  # VISA resource string, e.g. TCPIP0::192.168.1.50::5025::SOCKET
    timeout_ms: int = 5000
    nplc: float = 1.0
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class AcquisitionConfig:
    sample_rate_hz: float = 2.0
    buffer_seconds: float = 30.0
    reconnect_initial_s: float = 1.0
    reconnect_max_s: float = 30.0


@dataclass
class StorageConfig:
    directory: str = "data"
    file_prefix: str = "phoros"
    rotate_minutes: float = 60.0
    flush_seconds: float = 1.0
    record_on_start: bool = True
    # Retention: oldest files are deleted once either limit is exceeded.
    # 0 disables that limit.
    max_total_gb: float = 20.0
    max_age_days: float = 0.0


@dataclass
class ApiConfig:
    host: str = "127.0.0.1"
    port: int = 8765


@dataclass
class DashboardConfig:
    host: str = "127.0.0.1"
    port: int = 8050
    refresh_ms: int = 1000


@dataclass
class CalibrationConfig:
    # Channel calibrations and units overrides, edited on the dashboard's
    # Calibration page. Created on first save.
    file: str = "calibrations.json"
    # Where the active calibration (y = M*x + c) is applied:
    #   "logger": the DAQ returns raw readings and the logger scales them.
    #   "daq":    the DAQ scales its own readings (DAQ970A Mx+B scaling).
    apply: str = "logger"


@dataclass
class Config:
    driver: DriverConfig = field(default_factory=DriverConfig)
    acquisition: AcquisitionConfig = field(default_factory=AcquisitionConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    api: ApiConfig = field(default_factory=ApiConfig)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    calibration: CalibrationConfig = field(default_factory=CalibrationConfig)
    channels: list[ChannelConfig] = field(default_factory=list)

    @property
    def logger_url(self) -> str:
        host = "127.0.0.1" if self.api.host in ("0.0.0.0", "") else self.api.host
        return f"http://{host}:{self.api.port}"


def _build(cls, data: dict[str, Any] | None):
    data = dict(data or {})
    known = set(cls.__dataclass_fields__)
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"Unknown {cls.__name__} keys: {sorted(unknown)}")
    return cls(**data)


def default_channels() -> list[ChannelConfig]:
    """Five DC-voltage channels on slot 1 (the milestone's default setup)."""
    return [
        ChannelConfig(address=f"10{i}", name=f"CH{i}", function="VOLT:DC", units="V")
        for i in range(1, 6)
    ]


def from_dict(data: dict[str, Any]) -> Config:
    channels = [_build(ChannelConfig, c) for c in data.get("channels", [])]
    cfg = Config(
        driver=_build(DriverConfig, data.get("driver")),
        acquisition=_build(AcquisitionConfig, data.get("acquisition")),
        storage=_build(StorageConfig, data.get("storage")),
        api=_build(ApiConfig, data.get("api")),
        dashboard=_build(DashboardConfig, data.get("dashboard")),
        calibration=_build(CalibrationConfig, data.get("calibration")),
        channels=channels or default_channels(),
    )
    validate(cfg)
    return cfg


def load(path: str | Path | None) -> Config:
    if path is None:
        return from_dict({})
    with open(path, "rb") as fh:
        return from_dict(tomllib.load(fh))


def validate(cfg: Config) -> None:
    if cfg.acquisition.sample_rate_hz <= 0:
        raise ValueError("acquisition.sample_rate_hz must be > 0")
    if cfg.acquisition.buffer_seconds <= 0:
        raise ValueError("acquisition.buffer_seconds must be > 0")
    if not cfg.channels:
        raise ValueError("at least one channel is required")
    addrs = [c.address for c in cfg.channels]
    if len(set(addrs)) != len(addrs):
        raise ValueError(f"duplicate channel addresses: {addrs}")
    names = [c.name for c in cfg.channels]
    if len(set(names)) != len(names):
        raise ValueError(f"duplicate channel names: {names}")
    if cfg.calibration.apply not in ("logger", "daq"):
        raise ValueError('calibration.apply must be "logger" or "daq"')
    if cfg.driver.type == "daq970a" and not cfg.driver.resource:
        raise ValueError("driver.resource is required for the daq970a driver")
