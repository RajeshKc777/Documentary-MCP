"""Small thread-safe stage profiler for pipeline diagnostics."""
from __future__ import annotations

import contextlib
import threading
import time
from typing import Any, Iterator


class StageProfiler:
    def __init__(self) -> None:
        self._clock = time.perf_counter
        self._t0 = self._clock()
        self._lock = threading.Lock()
        self._stages: dict[str, dict[str, float]] = {}

    def record(self, name: str, seconds: float) -> None:
        sec = max(0.0, float(seconds))
        with self._lock:
            entry = self._stages.setdefault(name, {"calls": 0.0, "total_seconds": 0.0, "max_seconds": 0.0})
            entry["calls"] += 1.0
            entry["total_seconds"] += sec
            if sec > entry["max_seconds"]:
                entry["max_seconds"] = sec

    @contextlib.contextmanager
    def stage(self, name: str) -> Iterator[None]:
        t0 = self._clock()
        try:
            yield
        finally:
            self.record(name, self._clock() - t0)

    def snapshot(self) -> dict[str, Any]:
        wall = self._clock() - self._t0
        with self._lock:
            stages = {k: dict(v) for k, v in self._stages.items()}
        formatted: dict[str, dict[str, Any]] = {}
        for name, entry in stages.items():
            calls = int(entry["calls"])
            total = float(entry["total_seconds"])
            formatted[name] = {
                "calls": calls,
                "total_seconds": round(total, 3),
                "avg_seconds": round(total / calls, 3) if calls else 0.0,
                "max_seconds": round(float(entry["max_seconds"]), 3),
            }
        return {"wall_seconds": round(wall, 3), "stages": formatted}
