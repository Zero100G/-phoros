"""DAQ drivers. Use :func:`create_driver` to get one from config."""

from __future__ import annotations

from ..config import DriverConfig
from .base import (
    DaqConfigError,
    DaqConnectionError,
    DaqDriver,
    DaqError,
    InstrumentInfo,
    ModuleInfo,
)

__all__ = [
    "DaqConfigError",
    "DaqConnectionError",
    "DaqDriver",
    "DaqError",
    "InstrumentInfo",
    "ModuleInfo",
    "create_driver",
]


def create_driver(cfg: DriverConfig) -> DaqDriver:
    kind = cfg.type.lower()
    if kind == "daq970a":
        from .keysight_daq970a import Daq970aDriver

        return Daq970aDriver(cfg)
    if kind == "simulated":
        from .simulated import SimulatedDriver

        return SimulatedDriver(cfg)
    # Phase 5: "cdaq9189" -> NI-DAQmx driver goes here.
    raise ValueError(f"Unknown driver type {cfg.type!r} (expected 'daq970a' or 'simulated')")
