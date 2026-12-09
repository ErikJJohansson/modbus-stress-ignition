"""Per-device request statistics with a rolling 10 s requests/sec window."""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timezone

from .plan import DevicePlan

WINDOW_SECONDS = 10.0
WRITE_FCS = frozenset({5, 6, 15, 16})
# Bounded reservoir of per-request processing durations (ms) used for
# the avg/p95/max latency summary — older samples fall off the left.
MAX_LATENCY_SAMPLES = 10_000


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def latency_summary(samples) -> dict:
    """avg/p95/max for a collection of durations (ms).

    p95 uses the nearest-rank method. Empty input -> all zeros so the
    JSON shape never changes.
    """
    values = sorted(samples)
    if not values:
        return {"avg": 0.0, "p95": 0.0, "max": 0.0}
    n = len(values)
    rank = max(1, -(-95 * n // 100))  # ceil(0.95 * n), 1-based
    return {
        "avg": round(sum(values) / n, 3),
        "p95": round(values[rank - 1], 3),
        "max": round(values[-1], 3),
    }


class DeviceStats:
    def __init__(self):
        self._lock = threading.Lock()
        self.requests = 0
        self.reads = 0
        self.writes = 0
        self.errors = 0
        self.values_returned = 0  # registers/bits delivered by reads
        self.values_written = 0  # registers/bits accepted by writes
        self.faults_injected = 0  # requests a fault altered (faults.py)
        self.by_fc: dict[int, int] = {}
        self.active_connections = 0
        self.total_connections = 0
        self.last_client: str | None = None
        self.last_request_at: float | None = None  # wall time
        self._stamps: deque[float] = deque()  # monotonic request times
        self._latencies: deque[float] = deque(maxlen=MAX_LATENCY_SAMPLES)

    def record(
        self,
        fc: int,
        is_write: bool,
        client: str,
        error: bool = False,
        duration_ms: float | None = None,
        values_returned: int = 0,
        values_written: int = 0,
    ):
        with self._lock:
            self.requests += 1
            if is_write:
                self.writes += 1
            else:
                self.reads += 1
            if error:
                self.errors += 1
            self.values_returned += values_returned
            self.values_written += values_written
            self.by_fc[fc] = self.by_fc.get(fc, 0) + 1
            self.last_client = client
            self.last_request_at = time.time()
            self._stamps.append(time.monotonic())
            if duration_ms is not None:
                self._latencies.append(float(duration_ms))

    def record_fault(self):
        """Count one request whose handling a fault injection altered.

        Called in addition to (never instead of) the normal record()
        for the same request. Lives in the stats registry, so a stats
        reset zeroes it — active faults themselves live elsewhere
        (FaultRegistry) and survive a reset.
        """
        with self._lock:
            self.faults_injected += 1

    def reset(self):
        """Zero every counter, timestamp and latency sample.

        Connection counters are cleared too; ``connection_closed``
        clamps at zero, so connections that span a reset cannot drive
        ``active_connections`` negative.
        """
        with self._lock:
            self.requests = 0
            self.reads = 0
            self.writes = 0
            self.errors = 0
            self.values_returned = 0
            self.values_written = 0
            self.faults_injected = 0
            self.by_fc = {}
            self.active_connections = 0
            self.total_connections = 0
            self.last_client = None
            self.last_request_at = None
            self._stamps.clear()
            self._latencies.clear()

    def latency_samples(self) -> list[float]:
        with self._lock:
            return list(self._latencies)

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
                "values_returned": self.values_returned,
                "values_written": self.values_written,
                "faults_injected": self.faults_injected,
                "latency_ms": latency_summary(self._latencies),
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

    def reset(self):
        with self._lock:
            devices = list(self._devices.values())
        for dev in devices:
            dev.reset()

    def snapshot_all(self, plans) -> dict:
        devices = [self.get(p.name).snapshot(p) for p in plans]
        all_latencies: list[float] = []
        for p in plans:
            all_latencies.extend(self.get(p.name).latency_samples())
        totals = {
            "requests": sum(d["requests"] for d in devices),
            "requests_per_sec": round(sum(d["requests_per_sec"] for d in devices), 2),
            "reads": sum(d["reads"] for d in devices),
            "writes": sum(d["writes"] for d in devices),
            "errors": sum(d["errors"] for d in devices),
            "values_returned": sum(d["values_returned"] for d in devices),
            "values_written": sum(d["values_written"] for d in devices),
            "faults_injected": sum(d["faults_injected"] for d in devices),
            "latency_ms": latency_summary(all_latencies),
            "active_connections": sum(d["active_connections"] for d in devices),
            "total_connections": sum(d["total_connections"] for d in devices),
        }
        return {"totals": totals, "devices": devices}
