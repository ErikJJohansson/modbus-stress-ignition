"""Unit tests for latency / values counters and stats reset."""
import unittest

from modbus_stress.config import Config
from modbus_stress.plan import build_plan
from modbus_stress.stats import DeviceStats, StatsRegistry, latency_summary


class TestLatencySummary(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(latency_summary([]), {"avg": 0.0, "p95": 0.0, "max": 0.0})

    def test_nearest_rank_p95(self):
        samples = [float(i) for i in range(1, 101)]  # 1..100
        summary = latency_summary(samples)
        self.assertEqual(summary["avg"], 50.5)
        self.assertEqual(summary["p95"], 95.0)
        self.assertEqual(summary["max"], 100.0)

    def test_single_sample(self):
        self.assertEqual(
            latency_summary([3.25]), {"avg": 3.25, "p95": 3.25, "max": 3.25}
        )


class TestDeviceStatsCounters(unittest.TestCase):
    def setUp(self):
        self.plan = build_plan(Config(device_count=1, total_tags=10))[0]
        self.stats = DeviceStats()

    def test_values_and_latency_recorded(self):
        self.stats.record(3, False, "10.0.0.1", duration_ms=2.0, values_returned=10)
        self.stats.record(4, False, "10.0.0.1", duration_ms=4.0, values_returned=5)
        self.stats.record(16, True, "10.0.0.1", duration_ms=6.0, values_written=7)
        snap = self.stats.snapshot(self.plan)
        self.assertEqual(snap["values_returned"], 15)
        self.assertEqual(snap["values_written"], 7)
        self.assertEqual(snap["latency_ms"], {"avg": 4.0, "p95": 6.0, "max": 6.0})
        self.assertEqual(snap["requests"], 3)
        self.assertEqual(snap["reads"], 2)
        self.assertEqual(snap["writes"], 1)

    def test_record_without_duration_keeps_latency_empty(self):
        self.stats.record(3, False, "10.0.0.1", values_returned=1)
        snap = self.stats.snapshot(self.plan)
        self.assertEqual(snap["latency_ms"], {"avg": 0.0, "p95": 0.0, "max": 0.0})

    def test_latency_reservoir_is_bounded(self):
        for i in range(10_500):
            self.stats.record(3, False, "c", duration_ms=float(i))
        self.assertEqual(len(self.stats.latency_samples()), 10_000)
        # oldest samples fell off: the smallest kept is 500
        self.assertEqual(min(self.stats.latency_samples()), 500.0)

    def test_reset_clears_everything(self):
        self.stats.connection_opened("10.0.0.1")
        self.stats.record(3, False, "10.0.0.1", duration_ms=1.5, values_returned=3)
        self.stats.record(6, True, "10.0.0.1", error=True, values_written=1)
        self.stats.reset()
        snap = self.stats.snapshot(self.plan)
        self.assertEqual(snap["requests"], 0)
        self.assertEqual(snap["reads"], 0)
        self.assertEqual(snap["writes"], 0)
        self.assertEqual(snap["errors"], 0)
        self.assertEqual(snap["values_returned"], 0)
        self.assertEqual(snap["values_written"], 0)
        self.assertEqual(snap["by_function_code"], {})
        self.assertEqual(snap["active_connections"], 0)
        self.assertEqual(snap["total_connections"], 0)
        self.assertIsNone(snap["last_client"])
        self.assertIsNone(snap["last_request_at"])
        self.assertEqual(snap["latency_ms"], {"avg": 0.0, "p95": 0.0, "max": 0.0})
        self.assertEqual(snap["requests_per_sec"], 0.0)


class TestRegistryTotals(unittest.TestCase):
    def test_totals_include_values_and_combined_latency(self):
        plans = build_plan(Config(device_count=2, total_tags=20))
        registry = StatsRegistry()
        registry.get(plans[0].name).record(
            3, False, "c", duration_ms=1.0, values_returned=4
        )
        registry.get(plans[1].name).record(
            3, False, "c", duration_ms=3.0, values_returned=6, values_written=0
        )
        snap = registry.snapshot_all(plans)
        self.assertEqual(snap["totals"]["values_returned"], 10)
        self.assertEqual(snap["totals"]["values_written"], 0)
        self.assertEqual(
            snap["totals"]["latency_ms"], {"avg": 2.0, "p95": 3.0, "max": 3.0}
        )

    def test_registry_reset(self):
        plans = build_plan(Config(device_count=1, total_tags=5))
        registry = StatsRegistry()
        registry.get(plans[0].name).record(3, False, "c", values_returned=2)
        registry.reset()
        snap = registry.snapshot_all(plans)
        self.assertEqual(snap["totals"]["requests"], 0)
        self.assertEqual(snap["totals"]["values_returned"], 0)


if __name__ == "__main__":
    unittest.main()
