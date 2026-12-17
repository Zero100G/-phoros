"""A DAQ that needs no hardware: sine waves plus noise.

Used for development, tests and demos. It can also fake a dropped link
(``options = { fail_after = N }``) to exercise the logger's reconnect path.
"""

from __future__ import annotations

import math
import time

import numpy as np

from ..config import ChannelConfig, DriverConfig
from .base import DaqConnectionError, DaqDriver, InstrumentInfo, ModuleInfo, function_units


class SimulatedDriver(DaqDriver):
    def __init__(self, cfg: DriverConfig):
        super().__init__(cfg)
        self._connected = False
        self._rng = np.random.default_rng(cfg.options.get("seed"))
        self._reads = 0
        self._t0 = time.monotonic()
        self.fail_after: int | None = cfg.options.get("fail_after")
        self.refuse_connect: bool = bool(cfg.options.get("refuse_connect", False))
        # On-instrument scaling, like the DAQ970A's Mx+B: address -> (gain, offset, units).
        self.scaling: dict[str, tuple[float, float, str]] = {}

    supports_scaling = True

    def connect(self) -> None:
        if self.refuse_connect:
            raise DaqConnectionError("simulated: connection refused")
        self._connected = True
        self._reads = 0

    def close(self) -> None:
        self._connected = False

    def identify(self) -> InstrumentInfo:
        self._check()
        return InstrumentInfo(
            manufacturer="Simulated",
            model="SIM-DAQ",
            serial="SIM0001",
            firmware="0.1",
            modules=[ModuleInfo(slot=1, model="SIM-MUX20", description="Simulated 20-ch multiplexer")],
        )

    def configure(self, channels: list[ChannelConfig]) -> None:
        self._check()
        self.channels = list(channels)
        self.scaling.clear()  # like *RST on the real instrument

    def read(self) -> np.ndarray:
        self._check()
        if self.fail_after is not None and self._reads >= self.fail_after:
            self._connected = False
            self.fail_after = None  # fail once, then recover on reconnect
            raise DaqConnectionError("simulated: link dropped")
        self._reads += 1
        t = time.monotonic() - self._t0
        out = np.empty(len(self.channels))
        for i, ch in enumerate(self.channels):
            if ch.function.upper().startswith("TEMP"):
                base = 22.0 + 3.0 * math.sin(2 * math.pi * t / 60.0 + i)
                noise = 0.05
            else:
                base = (1.0 + i) * math.sin(2 * math.pi * t / (10.0 + 5 * i))
                noise = 0.01
            out[i] = base + self._rng.normal(0, noise)
            if ch.address in self.scaling:
                gain, offset, _ = self.scaling[ch.address]
                out[i] = gain * out[i] + offset
        return out

    def read_channel_setup(self, ch: ChannelConfig) -> dict:
        self._check()
        temp = {"DEGC": "C", "C": "C", "DEGF": "F", "F": "F", "K": "K"}.get(ch.units.upper(), "C")
        gain, offset, units = self.scaling.get(ch.address, (1.0, 0.0, ""))
        return {
            "function": ch.function.upper(),
            "units": function_units(ch.function, temp),
            "scaling": {"state": ch.address in self.scaling, "gain": gain, "offset": offset, "units": units},
        }

    def set_scaling(self, ch: ChannelConfig, gain: float, offset: float, units: str) -> None:
        self._check()
        self.scaling[ch.address] = (float(gain), float(offset), units)

    def clear_scaling(self, ch: ChannelConfig) -> None:
        self._check()
        self.scaling.pop(ch.address, None)

    def _check(self) -> None:
        if not self._connected:
            raise DaqConnectionError("simulated: not connected")
