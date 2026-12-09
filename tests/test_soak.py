"""Tests for chunk Q: the endurance soak (modbus_stress.soak).

Three layers, all on fakes — no live gateway or simulator:
- the pure drift analysis (analyze_windows) on crafted window
  series: flat -> Stable, declining -> Degrading, RSS climbing
  at 120 MB/h -> leak verdict, errors everywhere / a dead window
  -> Error-prone, missing RSS -> the verdict says memory was not
  visible;
- the SoakRunner against a scripted fake sim client (+ fake
  clock/sleep, fake gateway sampler): windows recorded at the
  simulator's fixed current configuration, first-window
  zero-traffic abort, a later dead window recorded (not an
  abort), stop mid-run still writing a stopped report, gateway
  samples attached to rows, and proof the runner never writes
  configuration anywhere;
- parse_duration / validate_soak_settings / the CLI (--dry-plan
  against a fake client, bad input -> exit 2).

The fake config is 2 devices x 6 tags on Stress_250ms: the plan's
values-per-poll-cycle is 16, so a 60 s window returning 3,840
values is exactly 64 values/s = 100% poll efficiency.
"""
import contextlib
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from modbus_stress import soak as soak_mod
from modbus_stress.config import Config

FAKE_CONFIG = Config(
    device_count=2, total_tags=12, base_port=15099,
    tag_group="Stress_250ms",
).to_dict()


def _totals(requests=480, errors=0, values=3840):
    return {
        "requests": requests,
        "reads": requests,
        "writes": 0,
        "errors": errors,
        "values_returned": values,
        "values_written": 0,
        "latency_ms": {"avg": 0.1, "p95": 0.2, "max": 0.9},
    }


class FakeSim:
    """HttpClient-shaped fake. ``windows`` is the list of totals
    dicts successive GET /api/stats calls return. Any PUT (a
    config write) fails the test outright — a soak must never
    reconfigure anything."""

    def __init__(self, windows=(), running=True, config=None):
        self.calls = []
        self._windows = list(windows)
        self._stats_reads = 0
        self._status = {
            "running": running,
            "config": config if config is not None else FAKE_CONFIG,
        }

    def get(self, path, params=None):
        self.calls.append(("GET", path))
        if path == "/api/status":
            return 200, self._status
        if path == "/api/stats":
            if self._windows:
                idx = min(self._stats_reads, len(self._windows) - 1)
                totals = self._windows[idx]
            else:
                totals = _totals()
            self._stats_reads += 1
            return 200, {"totals": totals, "devices": []}
        return 404, None

    def post(self, path, body=None, params=None):
        self.calls.append(("POST", path))
        if path == "/api/stats/reset":
            return 200, {}
        return 404, None

    def put(self, path, body=None, params=None):
        raise AssertionError(f"a soak must never PUT ({path})")


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeSampler:
    def __init__(self, rss=None, ping=12.0):
        self.rss = rss
        self.ping = ping
        self.calls = []

    def sample_once(self, t_offset_s=0.0):
        self.calls.append(t_offset_s)
        return {
            "t_offset_s": t_offset_s,
            "state": "RUNNING",
            "ping_ms": self.ping,
            "trial_s": None,
            "proc_pid": 4242,
            "proc_cpu_pct": 250.0,
            "proc_rss_bytes": self.rss,
        }


def _runner(sim, clock=None, **kwargs):
    clock = clock or FakeClock()
    kwargs.setdefault("sim_url", "http://sim.test")
    kwargs.setdefault("duration_seconds", 180.0)
    kwargs.setdefault("sample_seconds", 60.0)
    kwargs.setdefault("label", "test-soak")
    kwargs.setdefault("sleep", clock.sleep)
    kwargs.setdefault("clock", clock)
    kwargs.setdefault("log", lambda *a: None)
    return soak_mod.SoakRunner(sim, **kwargs)


# ---------------------------------------------------------------------------
# Duration parsing + settings validation
# ---------------------------------------------------------------------------


class TestParseDuration(unittest.TestCase):
    def test_suffixed_and_plain(self):
        self.assertEqual(soak_mod.parse_duration("90s"), 90.0)
        self.assertEqual(soak_mod.parse_duration("30m"), 1800.0)
        self.assertEqual(soak_mod.parse_duration("2h"), 7200.0)
        self.assertEqual(soak_mod.parse_duration("1.5h"), 5400.0)
        self.assertEqual(soak_mod.parse_duration("3600"), 3600.0)
        self.assertEqual(soak_mod.parse_duration(" 45m "), 2700.0)
        self.assertEqual(soak_mod.parse_duration(2700), 2700.0)
        self.assertEqual(soak_mod.parse_duration(90.5), 90.5)

    def test_junk_rejected(self):
        for bad in ("", "abc", "10x", "1d", "-5m", "0s", "0", "m",
                    None, True, "1.2.3h"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                soak_mod.parse_duration(bad)


class TestValidateSettings(unittest.TestCase):
    def test_ok(self):
        soak_mod.validate_soak_settings(7200, 60)
        soak_mod.validate_soak_settings(120, 60)   # exactly two windows
        soak_mod.validate_soak_settings(3600, 3600 / 2)

    def test_duration_must_cover_two_windows(self):
        with self.assertRaises(ValueError):
            soak_mod.validate_soak_settings(60, 60)
        with self.assertRaises(ValueError):
            soak_mod.validate_soak_settings(119, 60)

    def test_sample_range(self):
        with self.assertRaises(ValueError):
            soak_mod.validate_soak_settings(7200, 0)
        with self.assertRaises(ValueError):
            soak_mod.validate_soak_settings(7200, 0.5)
        with self.assertRaises(ValueError):
            soak_mod.validate_soak_settings(7200, 3601)

    def test_types(self):
        with self.assertRaises(ValueError):
            soak_mod.validate_soak_settings("2h", 60)
        with self.assertRaises(ValueError):
            soak_mod.validate_soak_settings(7200, True)


# ---------------------------------------------------------------------------
# Drift analysis
# ---------------------------------------------------------------------------


def _row(t, vps, errors=0, requests=100, rss=None):
    return {
        "index": 0,
        "t_offset_s": float(t),
        "window_seconds": 60.0,
        "requests": requests,
        "errors": errors,
        "values_returned": 0,
        "values_read_per_sec": float(vps),
        "poll_efficiency_pct": 0.0,
        "sim_latency_p95_ms": 0.2,
        "gateway_state": "RUNNING",
        "gateway_ping_ms": 10.0,
        "gateway_cpu_pct": None,
        "gateway_rss_bytes": rss,
        "dead": requests == 0,
    }


class TestAnalyzeWindows(unittest.TestCase):
    def test_flat_is_stable(self):
        rows = [_row(60 * (i + 1), 10000, rss=1_000_000_000)
                for i in range(10)]
        summary = soak_mod.analyze_windows(rows)
        self.assertEqual(summary["windows_recorded"], 10)
        self.assertEqual(summary["total_requests"], 1000)
        self.assertEqual(summary["total_errors"], 0)
        self.assertEqual(summary["throughput_drift_pct_run"], 0.0)
        self.assertEqual(summary["first_third_values_read_per_sec"], 10000.0)
        self.assertEqual(summary["last_third_values_read_per_sec"], 10000.0)
        self.assertEqual(summary["gateway_rss_slope_mb_per_hour"], 0.0)
        self.assertTrue(summary["gateway_memory_visible"])
        self.assertTrue(summary["verdict"].startswith("Stable"),
                        summary["verdict"])

    def test_declining_is_degrading(self):
        # 10,000 -> 9,000 values/s linearly across 10 windows.
        rows = [_row(60 * (i + 1), 10000 - i * (1000 / 9),
                     rss=1_000_000_000) for i in range(10)]
        summary = soak_mod.analyze_windows(rows)
        self.assertAlmostEqual(
            summary["first_third_values_read_per_sec"], 9888.89, places=1)
        self.assertAlmostEqual(
            summary["last_third_values_read_per_sec"], 9111.11, places=1)
        self.assertLess(summary["throughput_drift_pct_run"], -5.0)
        self.assertLess(summary["throughput_drift_pct_per_hour"], 0.0)
        self.assertIn("Degrading throughput", summary["verdict"])

    def test_rss_growth_is_a_leak_verdict(self):
        # RSS climbing at exactly 120 MB/hour, throughput flat.
        slope_bps = 120 * 1024 * 1024 / 3600
        rows = [_row(60 * (i + 1), 10000,
                     rss=int(1_000_000_000 + slope_bps * 60 * (i + 1)))
                for i in range(10)]
        summary = soak_mod.analyze_windows(rows)
        self.assertIsNotNone(summary["gateway_rss_slope_mb_per_hour"])
        self.assertGreater(summary["gateway_rss_slope_mb_per_hour"], 119.0)
        self.assertLess(summary["gateway_rss_slope_mb_per_hour"], 121.0)
        self.assertIn("possible leak", summary["verdict"])
        self.assertIn("memory growing", summary["verdict"].lower())

    def test_errors_in_most_windows_is_error_prone(self):
        rows = [_row(60 * (i + 1), 10000, errors=3 if i < 8 else 0,
                     rss=1_000_000_000) for i in range(10)]
        summary = soak_mod.analyze_windows(rows)
        self.assertEqual(summary["windows_with_errors"], 8)
        self.assertEqual(summary["total_errors"], 24)
        self.assertIn("Error-prone", summary["verdict"])
        self.assertIn("8 of 10 windows", summary["verdict"])

    def test_dead_window_after_first_is_error_prone(self):
        rows = [_row(60 * (i + 1), 10000, rss=1_000_000_000)
                for i in range(10)]
        rows[3] = _row(240, 0, requests=0, rss=1_000_000_000)
        summary = soak_mod.analyze_windows(rows)
        self.assertEqual(summary["dead_windows"], 1)
        self.assertEqual(summary["dead_windows_after_first"], 1)
        self.assertIn("Error-prone", summary["verdict"])
        self.assertIn("no traffic at all", summary["verdict"])

    def test_missing_rss_says_memory_not_visible(self):
        rows = [_row(60 * (i + 1), 10000) for i in range(6)]
        summary = soak_mod.analyze_windows(rows)
        self.assertFalse(summary["gateway_memory_visible"])
        self.assertIsNone(summary["gateway_rss_slope_mb_per_hour"])
        self.assertTrue(summary["verdict"].startswith("Stable"))
        self.assertIn("not visible", summary["verdict"])

    def test_stray_errors_stay_stable(self):
        rows = [_row(60 * (i + 1), 10000, errors=2 if i == 4 else 0,
                     rss=1_000_000_000) for i in range(10)]
        summary = soak_mod.analyze_windows(rows)
        self.assertTrue(summary["verdict"].startswith("Stable"),
                        summary["verdict"])
        self.assertIn("1 of 10", summary["verdict"])

    def test_no_windows(self):
        summary = soak_mod.analyze_windows([])
        self.assertEqual(summary["windows_recorded"], 0)
        self.assertIn("No windows", summary["verdict"])
        self.assertFalse(summary["gateway_memory_visible"])


# ---------------------------------------------------------------------------
# The runner, on fakes
# ---------------------------------------------------------------------------


class TestSoakRunner(unittest.TestCase):
    def test_windows_recorded_at_fixed_config(self):
        sim = FakeSim(windows=[_totals(), _totals(), _totals()])
        events = []
        runner = _runner(sim, progress=events.append)
        soak, ok = runner.run()
        self.assertTrue(ok)
        self.assertEqual(soak["state"], "completed")
        self.assertEqual(soak["kind"], "endurance-soak")
        self.assertEqual(len(soak["windows"]), 3)
        row = soak["windows"][0]
        self.assertEqual(row["values_read_per_sec"], 64.0)
        self.assertEqual(row["poll_efficiency_pct"], 100.0)
        self.assertEqual(row["requests"], 480)
        self.assertEqual(row["sim_latency_p95_ms"], 0.2)
        self.assertFalse(row["dead"])
        # profile = the simulator's current config, untouched
        profile = soak["profile"]
        self.assertEqual(profile["device_count"], 2)
        self.assertEqual(profile["total_tags"], 12)
        self.assertEqual(profile["tag_group"], "Stress_250ms")
        self.assertEqual(profile["values_per_poll_cycle"], 16)
        self.assertEqual(profile["windows_planned"], 3)
        # the ONLY calls made: status, then reset+stats per window
        paths = [f"{m} {p}" for m, p in sim.calls]
        self.assertEqual(paths, ["GET /api/status"] + [
            "POST /api/stats/reset", "GET /api/stats"] * 3)
        # progress contract: started, 3 windows, finished
        kinds = [e["event"] for e in events]
        self.assertEqual(kinds, ["started"] + ["window_completed"] * 3
                         + ["finished"])
        self.assertEqual(events[-1]["state"], "completed")
        self.assertIn("Stable", events[-1]["verdict"])
        self.assertIn("nothing", soak["leave_state"])

    def test_first_window_zero_traffic_aborts(self):
        sim = FakeSim(windows=[_totals(requests=0, values=0), _totals()])
        runner = _runner(sim)
        soak, ok = runner.run()
        self.assertFalse(ok)
        self.assertEqual(soak["state"], "failed")
        self.assertIn("no traffic", soak["error"])
        self.assertIn("does not appear to be polling", soak["error"])
        self.assertEqual(len(soak["windows"]), 1)
        self.assertTrue(soak["windows"][0]["dead"])
        # and it stopped there — no second window was attempted
        self.assertEqual(
            [p for m, p in sim.calls if p == "/api/stats/reset"],
            ["/api/stats/reset"])

    def test_later_dead_window_recorded_not_abort(self):
        sim = FakeSim(windows=[
            _totals(), _totals(requests=0, values=0), _totals()])
        runner = _runner(sim)
        soak, ok = runner.run()
        self.assertTrue(ok)
        self.assertEqual(soak["state"], "completed")
        self.assertEqual(len(soak["windows"]), 3)
        self.assertTrue(soak["windows"][1]["dead"])
        self.assertIn("Error-prone", soak["summary"]["verdict"])

    def test_stop_mid_run_still_writes_stopped_report(self):
        sim = FakeSim(windows=[_totals(), _totals(), _totals()])
        stop_event = threading.Event()

        def on_progress(snap):
            if snap.get("event") == "window_completed":
                stop_event.set()

        runner = _runner(sim, stop_event=stop_event, progress=on_progress)
        soak, ok = runner.run()
        self.assertFalse(ok)
        self.assertEqual(soak["state"], "stopped")
        self.assertEqual(len(soak["windows"]), 1)
        self.assertIsNotNone(soak["summary"])
        with tempfile.TemporaryDirectory() as tmp:
            json_path, md_path = soak_mod.save_soak(soak, tmp)
            self.assertTrue(json_path.name.startswith("soak-"))
            saved = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["state"], "stopped")
            self.assertEqual(saved["kind"], "endurance-soak")
            md = md_path.read_text(encoding="utf-8")
            self.assertIn("Endurance Soak", md)
            self.assertIn("Verdict", md)
            self.assertIn("| 1 |", md)

    def test_gateway_samples_attached_to_rows(self):
        sampler = FakeSampler(rss=1_500_000_000)
        sim = FakeSim(windows=[_totals(), _totals()])
        runner = _runner(sim, duration_seconds=120.0,
                           gateway_url="http://gw.test:8088",
                           gateway_sampler=sampler)
        soak, ok = runner.run()
        self.assertTrue(ok)
        self.assertEqual(len(sampler.calls), 2)
        row = soak["windows"][0]
        self.assertEqual(row["gateway_state"], "RUNNING")
        self.assertEqual(row["gateway_ping_ms"], 12.0)
        self.assertEqual(row["gateway_cpu_pct"], 250.0)
        self.assertEqual(row["gateway_rss_bytes"], 1_500_000_000)
        self.assertTrue(soak["summary"]["gateway_memory_visible"])

    def test_no_gateway_url_means_null_samples(self):
        sim = FakeSim(windows=[_totals()])
        runner = _runner(sim, duration_seconds=120.0)
        # one window only via a 120s duration / 60s sample = 2; use both
        soak, ok = runner.run()
        self.assertTrue(ok)
        for row in soak["windows"]:
            self.assertIsNone(row["gateway_ping_ms"])
            self.assertIsNone(row["gateway_rss_bytes"])
        self.assertFalse(soak["summary"]["gateway_memory_visible"])

    def test_sim_not_running_aborts_before_any_window(self):
        sim = FakeSim(running=False)
        runner = _runner(sim)
        soak, ok = runner.run()
        self.assertFalse(ok)
        self.assertEqual(soak["state"], "failed")
        self.assertIn("not running", soak["error"])
        self.assertEqual(soak["windows"], [])
        self.assertEqual([p for _, p in sim.calls], ["/api/status"])

    def test_unreachable_sim_aborts(self):
        class DownSim(FakeSim):
            def get(self, path, params=None):
                raise ConnectionError("refused")

        runner = _runner(DownSim())
        soak, ok = runner.run()
        self.assertFalse(ok)
        self.assertEqual(soak["state"], "failed")
        self.assertIn("cannot reach simulator", soak["error"])

    def test_constructor_validates(self):
        with self.assertRaises(ValueError):
            _runner(FakeSim(), duration_seconds=30.0)  # < 2 windows


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class TestSoakCli(unittest.TestCase):
    def test_dry_plan_reads_sim_status(self):
        fake = FakeSim()
        out = io.StringIO()
        with mock.patch.object(soak_mod, "HttpClient",
                               lambda url: fake):
            with contextlib.redirect_stdout(out):
                rc = soak_mod.main([
                    "--dry-plan", "--duration", "30m",
                    "--sample", "60", "--label", "cli-test",
                ])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("Endurance soak plan", text)
        self.assertIn("2 devices, 12 tags", text)
        self.assertIn("30 window(s)", text)
        self.assertIn("changes nothing", text)

    def test_bad_duration_is_exit_2(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = soak_mod.main(["--duration", "junk"])
        self.assertEqual(rc, 2)
        self.assertIn("invalid duration", err.getvalue())

    def test_too_short_duration_is_exit_2(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = soak_mod.main(["--duration", "90s", "--sample", "60"])
        self.assertEqual(rc, 2)
        self.assertIn("two sample windows", err.getvalue())


if __name__ == "__main__":
    unittest.main()
