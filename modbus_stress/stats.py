"""Per-device request statistics with a rolling 10 s requests/sec window."""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timezone

from .plan import DevicePlan

WINDOW_SECONDS = 10.0
WRITE_FCS = frozenset({5, 6, 15, 16})


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


class DeviceStats:
    def __init__(self):
        self._lock = threading.Lock()
        self.requests = 0
        self.reads = 0
        self.writes = 0
        self.errors = 0
        self.by_fc: dict[int, int] = {}
        self.active_connections = 0
        self.total_connections = 0
        self.last_client: str | None = None
        self.last_request_at: float | None = None  # wall time
        self._stamps: deque[float] = deque()  # monotonic request times

    def record(self, fc: int, is_write: bool, client: str, error: bool = False):
        with self._lock:
            self.requests += 1
            if is_write:
                self.writes += 1
            else:
                self.reads += 1
            if error:
                self.errors += 1
            self.by_fc[fc] = self.by_fc.get(fc, 0) + 1
            self.last_client = client
            self.last_request_at = time.time()
            self._stamps.append(time.monotonic())

    def connection_opened(self, client: str):
        with self._lock:
            self.active_connections += 1
            self.total_connections += 1
            self.last_client = client

    def connection_closed(self):
        with self._lock:
            self.active_connections = max(0, self.active_connections - 1)

    def _rps_locked(self, now: float) -> float:
        cutoff = now - WINDOW_SECONDS
        while self._stamps and self._stamps[0] < cutoff:
            self._stamps.popleft()
        return round(len(self._stamps) / WINDOW_SECONDS, 2)

    def snapshot(self, plan: DevicePlan) -> dict:
        with self._lock:
            return {
                "name": plan.name,
                "port": plan.port,
                "tags": plan.tag_count,
                "requests": self.requests,
                "requests_per_sec": self._rps_locked(time.monotonic()),
                "reads": self.reads,
                "writes": self.writes,
                "errors": self.errors,
                "by_function_code": {str(k): v for k, v in sorted(self.by_fc.items())},
                "active_connections": self.active_connections,
                "total_connections": self.total_connections,
                "last_client": self.last_client,
                "last_request_at": _iso(self.last_request_at),
            }


class StatsRegistry:
    def __init__(self):
        self._lock = threading.Lock()
        self._devices: dict[str, DeviceStats] = {}

    def get(self, device_name: str) -> DeviceStats:
        with self._lock:
            if device_name not in self._devices:
                self._devices[device_name] = DeviceStats()
            return self._devices[device_name]

    def snapshot_all(self, plans) -> dict:
        devices = [self.get(p.name).snapshot(p) for p in plans]
        totals = {
            "requests": sum(d["requests"] for d in devices),
            "requests_per_sec": round(sum(d["requests_per_sec"] for d in devices), 2),
            "reads": sum(d["reads"] for d in devices),
            "writes": sum(d["writes"] for d in devices),
            "errors": sum(d["errors"] for d in devices),
            "active_connections": sum(d["active_connections"] for d in devices),
            "total_connections": sum(d["total_connections"] for d in devices),
        }
        return {"totals": totals, "devices": devices}
