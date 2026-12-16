"""Driver interface every DAQ backend implements.

The logger only talks to :class:`DaqDriver`, so swapping the Keysight DAQ970A
for an NI cDAQ-9189 (Phase 5) means adding one new module here and changing
``driver.type`` in the config. Nothing else changes.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field

import numpy as np

from ..config import ChannelConfig, DriverConfig


class DaqError(Exception):
    """Any instrument problem. The logger reacts by reconnecting."""


class DaqConnectionError(DaqError):
    """The instrument cannot be reached, or the link dropped."""


class DaqConfigError(DaqError):
    """The instrument rejected the channel setup (wrong module, bad function...).

    Retrying will not help, so the logger reports it and waits longer.
    """


@dataclass
class ModuleInfo:
    slot: int
    model: str
    description: str = ""
    serial: str = ""
    firmware: str = ""


@dataclass
class InstrumentInfo:
    manufacturer: str
    model: str
    serial: str
    firmware: str
    modules: list[ModuleInfo] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "manufacturer": self.manufacturer,
            "model": self.model,
            "serial": self.serial,
            "firmware": self.firmware,
            "modules": [m.__dict__.copy() for m in self.modules],
        }


class DaqDriver(abc.ABC):
    """Lifecycle: connect() -> identify() -> configure() -> read()* -> close()."""

    def __init__(self, cfg: DriverConfig):
        self.cfg = cfg
        self.channels: list[ChannelConfig] = []

    @abc.abstractmethod
    def connect(self) -> None:
        """Open the link. Raise DaqConnectionError on failure."""

    @abc.abstractmethod
    def close(self) -> None:
        """Release the link. Must be safe to call more than once."""

    @abc.abstractmethod
    def identify(self) -> InstrumentInfo:
        """Return instrument identity and installed modules."""

    @abc.abstractmethod
    def configure(self, channels: list[ChannelConfig]) -> None:
        """Set up the scan list. Raise DaqConfigError if the setup is invalid."""

    @abc.abstractmethod
    def read(self) -> np.ndarray:
        """Take one scan of all configured channels.

        Returns a float64 array, one value per channel, in configure() order.
        Overloads and invalid readings are NaN.
        """

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()
