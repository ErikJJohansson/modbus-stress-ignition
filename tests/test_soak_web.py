"""Tests for chunk Q: dashboard endurance-soak controls.

Covers GET /api/soak (status snapshot), POST /api/soak/start
(validation, 202/409 semantics, NO gateway-auth gate — a soak
changes nothing), POST /api/soak/stop, the dashboard Soak card,
and the report files a finished web soak saves + how they list
via GET /api/reports (kind "endurance-soak", with verdict). The
runner is injected through make_server's soak_runner_factory, so
no real soak runs: the fake runner honours the real runner's
progress/stop_event contract and — like the sweep fake — performs
a real HTTP GET of the server's own /api/status through the sim
client it was handed, proving the background thread cannot
deadlock the server. Stdlib unittest + urllib only, same style
as test_sweep_web.py.
"""
import contextlib
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from modbus_stress.app import LoopThread
from modbus_stress.config import Config
from modbus_stress.server import Simulator
from modbus_stress.web import make_server


def _request(base, method, path, body=None, raw=None):
    data = raw
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif raw is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


# ---------------------------------------------------------------------------
# Fake runner (the factory product)
# ---------------------------------------------------------------------------


def _window_row(index, vps=64.0):
    return {
        "index": index,
        "t_offset_s": 60.0 * (index + 1),
        "window_seconds": 60.0,
        "requests": 480,
        "errors": 0,
        "values_returned": 3840,
        "values_read_per_sec": vps,
        "poll_efficiency_pct": 100.0,
        "sim_latency_p95_ms": 0.2,
        "gateway_state": "RUNNING",
        "gateway_ping_ms": 10.0,
        "gateway_cpu_pct": None,
        "gateway_rss_bytes": None,
        "dead": False,
    }


VERDICT = "Stable: throughput drift +0.0% across the run (+0.0%/hour), " \
          "0 errors in 0 of 3 window(s)."


def _soak_dict(runner, state, windows, verdict=VERDICT, error=None):
    kwargs = runner.kwargs
    return {
        "soak_version": 1,
        "kind": "endurance-soak",
        "label": kwargs["label"],
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "state": state,
        "profile": {
            "device_count": 2,
            "total_tags": 12,
            "tag_group": "Stress_250ms",
            "tag_group_rate_ms": 250,
            "values_per_poll_cycle": 16,
            "duration_seconds": kwargs["duration_seconds"],
            "sample_seconds": kwargs["sample_seconds"],
            "windows_planned": 3,
        },
        "sim_url": kwargs["sim_url"],
        "gateway_url": kwargs["gateway_url"],
        "windows": windows,
        "summary": {
            "windows_recorded": len(windows),
            "verdict": verdict,
        },
        "error": error,
        "leave_state": "the soak changed nothing",
    }


def quick_behavior(runner):
    """Runs to completion immediately, emitting the full progress
    sequence. Also self-calls the server's own /api/status through
    the real sim HttpClient — the no-deadlock proof."""
    status, data = runner.sim.get("/api/status")
    runner.self_call = (status, (data or {}).get("running"))
    runner.emit({"event": "started", "state": "running",
                 "total_windows": 3, "config": {}})
    rows = []
    for index in range(3):
        row = _window_row(index)
        rows.append(row)
        runner.emit({"event": "window_completed", "index": index,
                     "total_windows": 3, "window": row,
                     "elapsed_s": row["t_offset_s"]})
    runner.emit({"event": "finished", "state": "completed",
                 "ok": True, "verdict": VERDICT})
    return _soak_dict(runner, "completed", rows), True


def blocking_behavior(runner):
    """Emits one window, then waits for the stop event — for the
    double-start (409) and stop-flow tests."""
    runner.emit({"event": "started", "state": "running",
                 "total_windows": 3, "config": {}})
    row = _window_row(0)
    runner.emit({"event": "window_completed", "index": 0,
                 "total_windows": 3, "window": row,
                 "elapsed_s": row["t_offset_s"]})
    runner.stop_event.wait(timeout=30)
    return _soak_dict(runner, "stopped", [row]), False


class FakeSoakRunner:
    instances = []

    def __init__(self, sim, behavior, **kwargs):
        self.sim = sim
        self.kwargs = kwargs
        self.behavior = behavior
        self.progress = kwargs.get("progress")
        self.stop_event = kwargs.get("stop_event")
        self.self_call = None
        FakeSoakRunner.instances.append(self)

    def emit(self, snapshot):
        if self.progress is not None:
            self.progress(snapshot)

    def run(self):
        return self.behavior(self)


def soak_factory_for(behavior):
    def factory(sim, **kwargs):
        return FakeSoakRunner(sim, behavior, **kwargs)
    return factory


# ---------------------------------------------------------------------------
# Server fixture
# ---------------------------------------------------------------------------


class SoakWebBase(unittest.TestCase):
    behavior = staticmethod(quick_behavior)

    def setUp(self):
        FakeSoakRunner.instances = []
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.reports_dir = Path(self.tmp.name)
        self.loop_thread = LoopThread().start()
        self.addCleanup(self.loop_thread.stop)
        cfg = Config(device_count=1, total_tags=6, base_port=5599,
                     web_port=18085)
        self.sim = Simulator(cfg)
        self.httpd = make_server(
            self.sim, ("127.0.0.1", 0),
            loop_runner=self.loop_thread,
            reports_dir=self.reports_dir,
            soak_runner_factory=soak_factory_for(self.behavior),
        )
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True
        )
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=10)

    def wait_for_state(self, want, timeout=15):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            status, _, body = _request(self.base, "GET", "/api/soak")
            self.assertEqual(status, 200)
            last = json.loads(body)
            if last["state"] == want:
                return last
            time.sleep(0.05)
        self.fail(f"soak state never became {want!r}: {last}")


VALID_BODY = {
    "duration_seconds": 180,
    "sample_seconds": 60,
    "label": "websoak",
    "gateway_url": "http://127.0.0.1:8088",
}


# ---------------------------------------------------------------------------
# Status + dashboard + methods
# ---------------------------------------------------------------------------


class TestSoakStatus(SoakWebBase):
    def test_idle_snapshot_shape(self):
        status, _, body = _request(self.base, "GET", "/api/soak")
        self.assertEqual(status, 200)
        snap = json.loads(body)
        self.assertTrue(snap["available"])
        self.assertEqual(snap["state"], "idle")
        self.assertIsNone(snap["config"])
        self.assertEqual(snap["windows"], [])
        self.assertEqual(snap["windows_so_far"], 0)
        self.assertIsNone(snap["latest_window"])
        self.assertIsNone(snap["drift_pct_per_hour"])
        self.assertIsNone(snap["verdict"])
        self.assertIsNone(snap["error"])
        self.assertIsNone(snap["started_at"])
        self.assertIsNone(snap["finished_at"])

    def test_stop_when_idle_is_409(self):
        status, _, body = _request(self.base, "POST", "/api/soak/stop")
        self.assertEqual(status, 409)
        self.assertIn("error", json.loads(body))

    def test_wrong_methods_405(self):
        for method, path in (
            ("POST", "/api/soak"),
            ("DELETE", "/api/soak"),
            ("GET", "/api/soak/start"),
            ("PUT", "/api/soak/start"),
            ("GET", "/api/soak/stop"),
        ):
            status, _, _ = _request(
                self.base, method, path,
                body={} if method in ("POST", "PUT") else None,
            )
            self.assertEqual(status, 405, f"{method} {path}")

    def test_dashboard_has_soak_card(self):
        status, _, body = _request(self.base, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Endurance soak", body)
        self.assertIn(b"/api/soak", body)
        self.assertIn(b"soak_duration_min", body)
        self.assertIn(b"soak_sample", body)
        self.assertIn(b"btn-soak-start", body)
        self.assertIn(b"btn-soak-stop", body)
        self.assertIn(b"soakstatus", body)
        self.assertIn(b"soakrows", body)
        # the soak card sits after the sweep card
        self.assertLess(body.index(b"Capacity sweep"),
                        body.index(b"Endurance soak"))


# ---------------------------------------------------------------------------
# Start validation
# ---------------------------------------------------------------------------


class TestSoakStartValidation(SoakWebBase):
    def test_duration_must_cover_two_windows(self):
        minutes_body = {k: v for k, v in VALID_BODY.items()
                        if k != "duration_seconds"}
        minutes_body.update(duration_minutes=1, sample_seconds=60)
        for body in (
            dict(VALID_BODY, duration_seconds=60, sample_seconds=60),
            dict(VALID_BODY, duration_seconds=119, sample_seconds=60),
            minutes_body,  # 60s total via minutes: still one window
        ):
            status, _, resp = _request(
                self.base, "POST", "/api/soak/start", body)
            self.assertEqual(status, 400, body)
            self.assertIn("two sample windows", json.loads(resp)["error"])
        self.assertEqual(FakeSoakRunner.instances, [])

    def test_sample_out_of_range_is_400(self):
        for sample in (0, 0.5, 3601, "abc", True):
            body = dict(VALID_BODY, sample_seconds=sample)
            status, _, resp = _request(
                self.base, "POST", "/api/soak/start", body)
            self.assertEqual(status, 400, f"sample={sample!r}")
            self.assertIn("sample_seconds", json.loads(resp)["error"])
        self.assertEqual(FakeSoakRunner.instances, [])

    def test_bad_duration_forms_are_400(self):
        for extra in ({"duration_seconds": "abc"},
                      {"duration_seconds": True},
                      {"duration_minutes": "abc"},
                      {"duration_minutes": -5}):
            body = dict(VALID_BODY, **extra)
            # duration_seconds in VALID_BODY would shadow the
            # minutes cases; drop it when testing minutes.
            if "duration_minutes" in extra:
                body.pop("duration_seconds")
            status, _, resp = _request(
                self.base, "POST", "/api/soak/start", body)
            self.assertEqual(status, 400, extra)
            self.assertIn("error", json.loads(resp))
        self.assertEqual(FakeSoakRunner.instances, [])

    def test_bad_label_and_gateway_url_are_400(self):
        for extra, field in (({"label": ""}, "label"),
                             ({"label": 42}, "label"),
                             ({"gateway_url": 42}, "gateway_url")):
            body = dict(VALID_BODY, **extra)
            status, _, resp = _request(
                self.base, "POST", "/api/soak/start", body)
            self.assertEqual(status, 400, extra)
            self.assertIn(field, json.loads(resp)["error"])
        self.assertEqual(FakeSoakRunner.instances, [])

    def test_non_object_body_is_400(self):
        status, _, _ = _request(self.base, "POST", "/api/soak/start", [1, 2])
        self.assertEqual(status, 400)
        status, _, _ = _request(
            self.base, "POST", "/api/soak/start", raw=b"{not json")
        self.assertEqual(status, 400)

    def test_duration_minutes_accepted(self):
        body = {"duration_minutes": 3, "sample_seconds": 60,
                "label": "minutes-soak"}
        status, _, _ = _request(self.base, "POST", "/api/soak/start", body)
        self.assertEqual(status, 202)
        final = self.wait_for_state("completed")
        self.assertEqual(final["config"]["duration_seconds"], 180.0)
        self.assertEqual(final["config"]["sample_seconds"], 60.0)
        runner = FakeSoakRunner.instances[-1]
        self.assertEqual(runner.kwargs["duration_seconds"], 180.0)


# ---------------------------------------------------------------------------
# A full run through the web layer
# ---------------------------------------------------------------------------


class TestSoakRun(SoakWebBase):
    def test_start_run_completes_and_saves(self):
        # No gateway env is set and none is needed: a soak has no
        # auth gate (it changes nothing) — contrast the sweep.
        status, _, body = _request(
            self.base, "POST", "/api/soak/start", VALID_BODY)
        self.assertEqual(status, 202)
        snap = json.loads(body)
        self.assertIn(snap["state"], ("running", "completed"))

        final = self.wait_for_state("completed")
        self.assertEqual(final["config"]["duration_seconds"], 180.0)
        self.assertEqual(final["config"]["sample_seconds"], 60.0)
        self.assertEqual(final["config"]["label"], "websoak")
        self.assertEqual(final["windows_so_far"], 3)
        self.assertEqual(len(final["windows"]), 3)
        self.assertEqual(
            final["latest_window"]["values_read_per_sec"], 64.0)
        # flat series over 3 windows -> a live drift estimate exists
        self.assertEqual(final["drift_pct_per_hour"], 0.0)
        self.assertEqual(final["verdict"], VERDICT)
        self.assertIsNone(final["error"])
        self.assertIsNotNone(final["started_at"])
        self.assertIsNotNone(final["finished_at"])

        # the runner got the server's own loopback URL, a stop
        # event and the progress callback — and its self-call into
        # this server succeeded (no deadlock)
        runner = FakeSoakRunner.instances[-1]
        self.assertEqual(runner.kwargs["sim_url"], self.base)
        self.assertIsNotNone(runner.stop_event)
        self.assertIsNotNone(runner.progress)
        self.assertEqual(runner.self_call, (200, False))

        # the finished soak was saved into the reports dir and the
        # reports listing types it, with its verdict
        saved = sorted(p.name for p in self.reports_dir.glob("soak-*"))
        self.assertEqual(len(saved), 2)  # .json + .md
        status, _, body = _request(self.base, "GET", "/api/reports")
        self.assertEqual(status, 200)
        entries = [r for r in json.loads(body)["reports"]
                   if r["label"] == "websoak"]
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["kind"], "endurance-soak")
        self.assertEqual(entry["verdict"], VERDICT)
        # ... and both halves are fetchable
        status, _, body = _request(
            self.base, "GET", f"/api/reports/{entry['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["kind"], "endurance-soak")
        status, _, body = _request(
            self.base, "GET", f"/api/reports/{entry['id']}.md")
        self.assertEqual(status, 200)
        self.assertIn(b"Endurance Soak", body)


class TestSoakStopFlow(SoakWebBase):
    behavior = staticmethod(blocking_behavior)

    def test_double_start_409_and_stop_flow(self):
        status, _, _ = _request(
            self.base, "POST", "/api/soak/start", VALID_BODY)
        self.assertEqual(status, 202)

        # state flips to running at once; wait until the fake's
        # first window has actually landed in the status.
        deadline = time.time() + 15
        running = None
        while time.time() < deadline:
            status, _, body = _request(self.base, "GET", "/api/soak")
            running = json.loads(body)
            if running["state"] == "running" \
                    and running["windows_so_far"] == 1:
                break
            time.sleep(0.05)
        self.assertIsNotNone(running)
        self.assertEqual(running["state"], "running")
        self.assertEqual(running["windows_so_far"], 1)

        status, _, body = _request(
            self.base, "POST", "/api/soak/start", VALID_BODY)
        self.assertEqual(status, 409)
        self.assertIn("already running", json.loads(body)["error"])

        status, _, _ = _request(self.base, "POST", "/api/soak/stop")
        self.assertEqual(status, 200)

        final = self.wait_for_state("stopped")
        self.assertIsNotNone(final["finished_at"])
        self.assertEqual(final["verdict"], VERDICT)
        self.assertEqual(final["windows_so_far"], 1)

        # stopping again is a 409 — nothing is running anymore
        status, _, _ = _request(self.base, "POST", "/api/soak/stop")
        self.assertEqual(status, 409)


if __name__ == "__main__":
    unittest.main()
