"""Fixed-size circular buffer of timestamped scans.

Holds the most recent ``buffer_seconds`` of data in memory. The dashboard
reads its live graphs from here, and Phase 4 will copy it into a test record
as the 30 s of pre-trigger data.
"""

from __future__ import annotations

import math
import threading

import numpy as np


class RingBuffer:
    def __init__(self, capacity: int, n_channels: int):
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self.capacity = capacity
        self.n_channels = n_channels
        self._t = np.zeros(capacity, dtype=np.float64)
        self._v = np.full((capacity, n_channels), np.nan, dtype=np.float64)
        self._head = 0  # next write index
        self._count = 0
        self._total = 0
        self._lock = threading.Lock()

    @classmethod
    def for_duration(cls, seconds: float, rate_hz: float, n_channels: int) -> "RingBuffer":
        return cls(max(1, math.ceil(seconds * rate_hz)), n_channels)

    def append(self, t: float, values: np.ndarray) -> None:
        with self._lock:
            self._t[self._head] = t
            self._v[self._head] = values
            self._head = (self._head + 1) % self.capacity
            self._count = min(self._count + 1, self.capacity)
            self._total += 1

    def __len__(self) -> int:
        return self._count

    @property
    def total_appended(self) -> int:
        return self._total

    def snapshot(self, seconds: float | None = None) -> tuple[np.ndarray, np.ndarray]:
        """Copy of the buffered data, oldest first, optionally only the last ``seconds``."""
        with self._lock:
            n = self._count
            start = (self._head - n) % self.capacity
            idx = (start + np.arange(n)) % self.capacity
            t = self._t[idx].copy()
            v = self._v[idx].copy()
        if seconds is not None and n:
            keep = t >= t[-1] - seconds
            t, v = t[keep], v[keep]
        return t, v

    def latest(self) -> tuple[float, np.ndarray] | None:
        with self._lock:
            if not self._count:
                return None
            i = (self._head - 1) % self.capacity
            return float(self._t[i]), self._v[i].copy()
