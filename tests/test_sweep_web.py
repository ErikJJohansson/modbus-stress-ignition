"""Tests for chunk J: dashboard sweep controls on the web server.

Covers GET /api/sweep (status snapshot), POST /api/sweep/start
(validation, gateway-auth gate, 202/409 semantics), POST
/api/sweep/stop, the dashboard Sweep card, and the report files a
finished web sweep saves. Chunk M adds the mode surface: the
body's `mode` field (gate default / prune), mode-scoped ladder
validation, and the restored chunk K gateway-restart-command
plumbing for prune mode (TestSweepRestartCmd). Chunk P adds the
knee-refinement body fields (refine / refine_tolerance_tags /
refine_max_steps): validation 400s, defaults, and the fields
reaching the runner and the config snapshot. Chunk R adds the
gateway re-auth pair (TestSweepReauth): gateway_reauth_cmd /
gateway_auth_file accepted in both modes, env defaults, the
runner kwargs, and the bool-only snapshot rule. The runner is
injected through
make_server's sweep_runner_factory, so no real sweep runs: the
fake runner honours the real runner's progress/stop_event contract
and — to prove the background thread can call back into this same
server without deadlocking (ThreadingHTTPServer: one thread per
request) — performs a real HTTP GET of the server's own /api/status
through the sim client it was handed. Stdlib unittest + urllib
only, same style as test_reports_web.py.
"""
import contextlib
import json
import os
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


@contextlib.contextmanager
def gateway_env(present=True):
    """Set (or clear) the gateway session env vars, restoring the
    previous values afterwards."""
    keys = ("GATEWAY_COOKIE", "GATEWAY_CSRF_TOKEN")
    saved = {k: os.environ.get(k) for k in keys}
    if present:
        os.environ["GATEWAY_COOKIE"] = "session-cookie"
        os.environ["GATEWAY_CSRF_TOKEN"] = "csrf-token"
    else:
        for k in keys:
            os.environ.pop(k, None)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@contextlib.contextmanager
def restart_cmd_env(value=None):
    """Set (or clear) GATEWAY_RESTART_CMD in the server env,
    restoring the previous value afterwards."""
    saved = os.environ.get("GATEWAY_RESTART_CMD")
    if value is None:
        os.environ.pop("GATEWAY_RESTART_CMD", None)
    else:
        os.environ["GATEWAY_RESTART_CMD"] = value
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("GATEWAY_RESTART_CMD", None)
        else:
            os.environ["GATEWAY_RESTART_CMD"] = saved


@contextlib.contextmanager
def reauth_env(cmd=None, auth_file=None):
    """Set (or clear) the GATEWAY_REAUTH_CMD / GATEWAY_AUTH_FILE
    pair in the server env, restoring the previous values
    afterwards."""
    keys = ("GATEWAY_REAUTH_CMD", "GATEWAY_AUTH_FILE")
    saved = {k: os.environ.get(k) for k in keys}
    for key, value in (("GATEWAY_REAUTH_CMD", cmd),
                       ("GATEWAY_AUTH_FILE", auth_file)):
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ---------------------------------------------------------------------------
# Fake runner (the factory product)
# ---------------------------------------------------------------------------


def _sweep_dict(runner, steps, rows, state, headline, aborted=None):
    kwargs = runner.kwargs
    return {
        "sweep_version": 1,
        "kind": "capacity-sweep",
        "label": kwargs["label"],
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "profile": {
            "device_count": kwargs["devices"],
            "tag_group": kwargs["tag_group"],
            "tag_group_rate_ms": 250,
            "threshold_pct": kwargs["threshold"],
            "step_duration_seconds": kwargs["step_duration"],
            "settle_seconds": kwargs["settle_seconds"],
            "steps_planned": list(steps),
        },
        "sim_url": kwargs["sim_url"],
        "gateway_url": kwargs["gateway_url"],
        "steps": rows,
        "headline": headline,
        "aborted": aborted,
        "leave_state": "left at the last step",
        "state": state,
    }


def _measured_row(tags, devices):
    return {
        "total_tags": tags,
        "device_count": devices,
        "status": "measured",
        "demand_values_per_sec": 4000.0,
        "values_read_per_sec": 3900.0,
        "poll_efficiency_pct": 97.5,
        "effective_update_interval_ms": 256.4,
        "errors": 0,
        "gateway_ping_ms_p95": 12.5,
        # The status store must strip this embedded payload.
        "report": {"embedded": "full benchmark report"},
    }


def quick_behavior(runner, steps):
    """Runs to completion immediately, emitting the full progress
    sequence. Also self-calls the server's own /api/status through
    the real sim HttpClient — the no-deadlock proof."""
    status, data = runner.sim.get("/api/status")
    runner.self_call = (status, (data or {}).get("running"))
    runner.emit({"event": "started", "state": "running",
                 "total_steps": len(steps), "steps_planned": list(steps),
                 "config": {}})
    rows = []
    for index, tags in enumerate(steps):
        runner.emit({"event": "step_started", "index": index,
                     "total_steps": len(steps), "total_tags": tags})
        row = _measured_row(tags, runner.kwargs["devices"])
        rows.append(row)
        runner.emit({"event": "step_completed", "index": index,
                     "total_steps": len(steps), "step": row})
    headline = {
        "max_sustainable_values_per_sec": 3900.0,
        "at_total_tags": steps[-1],
        "knee_reached": False,
        "statement": "every step held at/above threshold",
    }
    runner.emit({"event": "finished", "state": "completed",
                 "ok": True, "headline": headline})
    return _sweep_dict(runner, steps, rows, "completed", headline), True


def blocking_behavior(runner, steps):
    """Starts step 0, then waits for the stop event — for the
    double-start (409) and stop-flow tests."""
    runner.emit({"event": "step_started", "index": 0,
                 "total_steps": len(steps), "total_tags": steps[0]})
    runner.stop_event.wait(timeout=30)
    headline = {
        "max_sustainable_values_per_sec": None,
        "at_total_tags": None,
        "knee_reached": False,
        "statement": "no step was measured",
    }
    return _sweep_dict(runner, steps, [], "stopped", headline), False


class FakeRunner:
    instances = []

    def __init__(self, sim, gateway, behavior, **kwargs):
        self.sim = sim
        self.gateway = gateway
        self.kwargs = kwargs
        self.behavior = behavior
        self.progress = kwargs.get("progress")
        self.stop_event = kwargs.get("stop_event")
        self.self_call = None
        FakeRunner.instances.append(self)

    def emit(self, snapshot):
        if self.progress is not None:
            self.progress(snapshot)

    def run(self, steps):
        return self.behavior(self, steps)


def factory_for(behavior):
    def factory(sim, gateway, **kwargs):
        return FakeRunner(sim, gateway, behavior, **kwargs)
    return factory


# ---------------------------------------------------------------------------
# Server fixture
# ---------------------------------------------------------------------------


class SweepWebBase(unittest.TestCase):
    # staticmethod: a plain function stored as a class attribute
    # would otherwise bind the test instance as its first argument.
    behavior = staticmethod(quick_behavior)
    server_gateway_url = None

    def setUp(self):
        FakeRunner.instances = []
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.reports_dir = Path(self.tmp.name)
        self.loop_thread = LoopThread().start()
        self.addCleanup(self.loop_thread.stop)
        cfg = Config(device_count=1, total_tags=6, base_port=5599,
                     web_port=18084)
        self.sim = Simulator(cfg)
        self.httpd = make_server(
            self.sim, ("127.0.0.1", 0),
            loop_runner=self.loop_thread,
            reports_dir=self.reports_dir,
            gateway_url=self.server_gateway_url,
            sweep_runner_factory=factory_for(self.behavior),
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
            status, _, body = _request(self.base, "GET", "/api/sweep")
            self.assertEqual(status, 200)
            last = json.loads(body)
            if last["state"] == want:
                return last
            time.sleep(0.05)
        self.fail(f"sweep state never became {want!r}: {last}")


VALID_BODY = {
    "steps": [6, 12],
    "devices": 2,
    "tag_group": "Stress_250ms",
    "threshold": 95,
    "step_duration": 5,
    "settle_seconds": 1,
    "label": "webtest",
    "gateway_url": "http://127.0.0.1:8088",
}


# ---------------------------------------------------------------------------
# Status + dashboard + methods
# ---------------------------------------------------------------------------


class TestSweepStatus(SweepWebBase):
    def test_idle_snapshot_shape(self):
        with gateway_env(False):
            status, _, body = _request(self.base, "GET", "/api/sweep")
            self.assertEqual(status, 200)
            snap = json.loads(body)
            self.assertTrue(snap["available"])
            self.assertFalse(snap["auth_configured"])
            self.assertEqual(snap["state"], "idle")
            self.assertIsNone(snap["config"])
            self.assertIsNone(snap["current_step"])
            self.assertEqual(snap["steps"], [])
            self.assertIsNone(snap["headline"])
            self.assertIsNone(snap["error"])
            self.assertIsNone(snap["started_at"])
            self.assertIsNone(snap["finished_at"])
        with gateway_env(True):
            status, _, body = _request(self.base, "GET", "/api/sweep")
            self.assertTrue(json.loads(body)["auth_configured"])

    def test_stop_when_idle_is_409(self):
        status, _, body = _request(self.base, "POST", "/api/sweep/stop")
        self.assertEqual(status, 409)
        self.assertIn("error", json.loads(body))

    def test_wrong_methods_405(self):
        for method, path in (
            ("POST", "/api/sweep"),
            ("DELETE", "/api/sweep"),
            ("GET", "/api/sweep/start"),
            ("PUT", "/api/sweep/start"),
            ("GET", "/api/sweep/stop"),
        ):
            status, _, _ = _request(
                self.base, method, path,
                body={} if method in ("POST", "PUT") else None,
            )
            self.assertEqual(status, 405, f"{method} {path}")

    def test_dashboard_has_sweep_card(self):
        status, _, body = _request(self.base, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Capacity sweep", body)
        self.assertIn(b"/api/sweep", body)
        self.assertIn(b"sweep_steps", body)
        self.assertIn(b"btn-sweep-start", body)
        self.assertIn(b"btn-sweep-stop", body)
        # chunk M: the card has a mode select (Gate — quick check /
        # Prune — official numbers) and the gateway restart command
        # field, restored for prune mode (shown only then)
        self.assertIn(b"sweep_mode", body)
        self.assertIn(b"Gate", body)
        self.assertIn(b"Prune", body)
        self.assertIn(b"sweep_restart_row", body)
        self.assertIn(b"sweep_gateway_restart_cmd", body)
        # the auth-not-configured notice the card toggles (its text
        # wraps across lines in the page source)
        self.assertIn(b"sweepauth", body)
        self.assertIn(b"Gateway auth not", body)
        self.assertIn(b"GATEWAY_COOKIE", body)
        # chunk P: the knee-refinement controls (checkbox checked
        # by default + tolerance input)
        self.assertIn(b"sweep_refine", body)
        self.assertIn(b"sweep_refine_tolerance", body)
        self.assertIn(b"Refine the knee", body)


# ---------------------------------------------------------------------------
# Start validation
# ---------------------------------------------------------------------------


class TestSweepStartValidation(SweepWebBase):
    def test_missing_auth_is_400(self):
        with gateway_env(False):
            status, _, body = _request(
                self.base, "POST", "/api/sweep/start", VALID_BODY
            )
            self.assertEqual(status, 400)
            self.assertIn(
                "gateway auth not configured", json.loads(body)["error"]
            )
        # nothing was started
        status, _, body = _request(self.base, "GET", "/api/sweep")
        self.assertEqual(json.loads(body)["state"], "idle")
        self.assertEqual(FakeRunner.instances, [])

    def test_missing_gateway_url_is_400(self):
        body = {k: v for k, v in VALID_BODY.items() if k != "gateway_url"}
        with gateway_env(True):
            status, _, resp = _request(
                self.base, "POST", "/api/sweep/start", body
            )
            self.assertEqual(status, 400)
            self.assertIn("gateway_url", json.loads(resp)["error"])
        self.assertEqual(FakeRunner.instances, [])

    def test_bad_steps_is_400(self):
        with gateway_env(True):
            for bad in ("banana", [6, "x"], [], 42):
                body = dict(VALID_BODY, steps=bad)
                status, _, resp = _request(
                    self.base, "POST", "/api/sweep/start", body
                )
                self.assertEqual(status, 400, f"steps={bad!r}")
                self.assertIn("error", json.loads(resp))
        self.assertEqual(FakeRunner.instances, [])

    def test_bad_tag_group_is_400(self):
        with gateway_env(True):
            body = dict(VALID_BODY, tag_group="Stress_999ms")
            status, _, resp = _request(
                self.base, "POST", "/api/sweep/start", body
            )
            self.assertEqual(status, 400)
            self.assertIn("tag_group", json.loads(resp)["error"])

    def test_step_below_device_count_is_400(self):
        with gateway_env(True):
            body = dict(VALID_BODY, steps=[6], devices=50)
            status, _, _ = _request(
                self.base, "POST", "/api/sweep/start", body
            )
            self.assertEqual(status, 400)

    def test_ungateable_steps_is_400(self):
        # device gating: max 18 across 2 devices -> granularity 9;
        # the 6-tag step is not a whole number of devices
        with gateway_env(True):
            body = dict(VALID_BODY, steps=[6, 18], devices=2)
            status, _, resp = _request(
                self.base, "POST", "/api/sweep/start", body
            )
            self.assertEqual(status, 400)
            self.assertIn("per-device", json.loads(resp)["error"])
        self.assertEqual(FakeRunner.instances, [])

    def test_unknown_mode_is_400(self):
        with gateway_env(True):
            for bad in ("bogus", 42, None):
                body = dict(VALID_BODY, mode=bad)
                status, _, resp = _request(
                    self.base, "POST", "/api/sweep/start", body
                )
                self.assertEqual(status, 400, f"mode={bad!r}")
                self.assertIn("mode", json.loads(resp)["error"])
        self.assertEqual(FakeRunner.instances, [])

    def test_prune_mode_skips_gate_granularity(self):
        # the same ladder test_ungateable_steps_is_400 rejects in
        # gate mode is valid for prune: no whole-device restriction
        with gateway_env(True):
            body = dict(VALID_BODY, steps=[6, 18], devices=2,
                        mode="prune")
            status, _, _ = _request(
                self.base, "POST", "/api/sweep/start", body
            )
            self.assertEqual(status, 202)
            final = self.wait_for_state("completed")
            self.assertEqual(final["config"]["mode"], "prune")
            self.assertEqual(final["config"]["max_total"], 18)
            self.assertIsNone(final["config"]["per_device_tags"])
            runner = FakeRunner.instances[-1]
            self.assertEqual(runner.kwargs["mode"], "prune")

    def test_bad_refine_settings_is_400(self):
        # chunk P: knee-refinement knobs validate like the rest of
        # the body — tolerance >= 0, max steps 0..10, refine a bool
        with gateway_env(True):
            cases = (
                ({"refine_tolerance_tags": -1}, "refine_tolerance_tags"),
                ({"refine_tolerance_tags": "abc"},
                 "refine_tolerance_tags"),
                ({"refine_tolerance_tags": True},
                 "refine_tolerance_tags"),
                ({"refine_max_steps": 11}, "refine_max_steps"),
                ({"refine_max_steps": -1}, "refine_max_steps"),
                ({"refine": "yes"}, "refine"),
            )
            for extra, field in cases:
                body = dict(VALID_BODY, **extra)
                status, _, resp = _request(
                    self.base, "POST", "/api/sweep/start", body
                )
                self.assertEqual(status, 400, extra)
                self.assertIn(field, json.loads(resp)["error"])
        self.assertEqual(FakeRunner.instances, [])

    def test_bad_prune_repair_settings_is_400(self):
        # chunk S: prune-repair knobs validate like the rest of
        # the body — settle 0..600 (a number), repair rounds an
        # integer 0..5
        with gateway_env(True):
            cases = (
                ({"prune_settle_seconds": -1},
                 "prune_settle_seconds"),
                ({"prune_settle_seconds": 601},
                 "prune_settle_seconds"),
                ({"prune_settle_seconds": "30"},
                 "prune_settle_seconds"),
                ({"prune_settle_seconds": True},
                 "prune_settle_seconds"),
                ({"prune_repair_rounds": -1}, "prune_repair_rounds"),
                ({"prune_repair_rounds": 6}, "prune_repair_rounds"),
                ({"prune_repair_rounds": 1.5}, "prune_repair_rounds"),
                ({"prune_repair_rounds": True}, "prune_repair_rounds"),
            )
            for extra, field in cases:
                body = dict(VALID_BODY, mode="prune", **extra)
                status, _, resp = _request(
                    self.base, "POST", "/api/sweep/start", body
                )
                self.assertEqual(status, 400, extra)
                self.assertIn(field, json.loads(resp)["error"])
        self.assertEqual(FakeRunner.instances, [])

    def test_non_object_body_is_400(self):
        with gateway_env(True):
            status, _, _ = _request(
                self.base, "POST", "/api/sweep/start", [1, 2]
            )
            self.assertEqual(status, 400)
            status, _, _ = _request(
                self.base, "POST", "/api/sweep/start", raw=b"{not json"
            )
            self.assertEqual(status, 400)


# ---------------------------------------------------------------------------
# A full run through the web layer
# ---------------------------------------------------------------------------


class TestSweepRun(SweepWebBase):
    server_gateway_url = "http://127.0.0.1:8088"

    def test_start_run_completes_and_saves(self):
        with gateway_env(True):
            status, _, body = _request(
                self.base, "POST", "/api/sweep/start", VALID_BODY
            )
            self.assertEqual(status, 202)
            snap = json.loads(body)
            self.assertIn(snap["state"], ("running", "completed"))
            self.assertTrue(snap["auth_configured"])

            final = self.wait_for_state("completed")
            self.assertEqual(final["config"]["steps"], [6, 12])
            self.assertEqual(final["config"]["label"], "webtest")
            # chunk L: the config snapshot records the gating model
            self.assertEqual(final["config"]["max_total"], 12)
            self.assertEqual(final["config"]["per_device_tags"], 6)
            self.assertNotIn("gateway_restart_cmd", final["config"])
            # chunk M: the mode is in the config snapshot and the
            # runner call; the default is gate
            self.assertEqual(final["config"]["mode"], "gate")
            runner0 = FakeRunner.instances[-1]
            self.assertEqual(runner0.kwargs["mode"], "gate")
            self.assertIsNone(final["current_step"])
            self.assertIsNone(final["error"])
            self.assertIsNotNone(final["started_at"])
            self.assertIsNotNone(final["finished_at"])
            self.assertEqual(
                final["headline"]["max_sustainable_values_per_sec"], 3900.0
            )
            # step rows landed, with the embedded reports stripped
            self.assertEqual(len(final["steps"]), 2)
            self.assertEqual(final["steps"][0]["total_tags"], 6)
            self.assertEqual(final["steps"][0]["values_read_per_sec"], 3900.0)
            self.assertNotIn("report", final["steps"][0])

            # the runner got the server's own loopback URL as its sim
            # target, plus a stop event and the progress callback —
            # and its self-call into this server succeeded (no deadlock)
            runner = FakeRunner.instances[-1]
            self.assertEqual(runner.kwargs["sim_url"], self.base)
            self.assertIsNotNone(runner.stop_event)
            self.assertIsNotNone(runner.progress)
            self.assertEqual(runner.self_call, (200, False))

            # the finished sweep was saved into the reports dir and
            # the reports listing still works with it there
            saved = sorted(p.name for p in self.reports_dir.glob("sweep-*"))
            self.assertEqual(len(saved), 2)  # .json + .md
            self.assertTrue(any(n.endswith(".json") for n in saved))
            self.assertTrue(any(n.endswith(".md") for n in saved))
            status, _, body = _request(self.base, "GET", "/api/reports")
            self.assertEqual(status, 200)
            labels = [r["label"] for r in json.loads(body)["reports"]]
            self.assertIn("webtest", labels)


    def test_refine_fields_reach_runner_and_snapshot(self):
        # chunk P: explicit refine fields land in the config
        # snapshot and the runner call; an omitted body gets the
        # defaults (on, 5000, 4)
        with gateway_env(True):
            body = dict(VALID_BODY, refine=False,
                        refine_tolerance_tags=1234,
                        refine_max_steps=2)
            status, _, _ = _request(
                self.base, "POST", "/api/sweep/start", body
            )
            self.assertEqual(status, 202)
            final = self.wait_for_state("completed")
            self.assertIs(final["config"]["refine"], False)
            self.assertEqual(final["config"]["refine_tolerance_tags"],
                             1234)
            self.assertEqual(final["config"]["refine_max_steps"], 2)
            runner = FakeRunner.instances[-1]
            self.assertIs(runner.kwargs["refine"], False)
            self.assertEqual(runner.kwargs["refine_tolerance_tags"],
                             1234)
            self.assertEqual(runner.kwargs["refine_max_steps"], 2)

            status, _, _ = _request(
                self.base, "POST", "/api/sweep/start", VALID_BODY
            )
            self.assertEqual(status, 202)
            final = self.wait_for_state("completed")
            self.assertIs(final["config"]["refine"], True)
            self.assertEqual(final["config"]["refine_tolerance_tags"],
                             5000)
            self.assertEqual(final["config"]["refine_max_steps"], 4)
            runner = FakeRunner.instances[-1]
            self.assertIs(runner.kwargs["refine"], True)
            self.assertEqual(runner.kwargs["refine_tolerance_tags"],
                             5000)
            self.assertEqual(runner.kwargs["refine_max_steps"], 4)

    def test_prune_repair_fields_reach_runner_and_snapshot(self):
        # chunk S: explicit prune-repair fields land in the
        # config snapshot and the runner call (prune mode
        # only); an omitted body gets the defaults (30 s, 2)
        with gateway_env(True):
            body = dict(VALID_BODY, mode="prune",
                        prune_settle_seconds=7,
                        prune_repair_rounds=1)
            status, _, _ = _request(
                self.base, "POST", "/api/sweep/start", body
            )
            self.assertEqual(status, 202)
            final = self.wait_for_state("completed")
            self.assertEqual(final["config"]["prune_settle_seconds"],
                             7.0)
            self.assertEqual(final["config"]["prune_repair_rounds"], 1)
            runner = FakeRunner.instances[-1]
            self.assertEqual(runner.kwargs["prune_settle_seconds"],
                             7.0)
            self.assertEqual(runner.kwargs["prune_repair_rounds"], 1)

            body = dict(VALID_BODY, mode="prune")
            status, _, _ = _request(
                self.base, "POST", "/api/sweep/start", body
            )
            self.assertEqual(status, 202)
            final = self.wait_for_state("completed")
            self.assertEqual(final["config"]["prune_settle_seconds"],
                             30.0)
            self.assertEqual(final["config"]["prune_repair_rounds"], 2)
            runner = FakeRunner.instances[-1]
            self.assertEqual(runner.kwargs["prune_settle_seconds"],
                             30.0)
            self.assertEqual(runner.kwargs["prune_repair_rounds"], 2)


class TestSweepStopFlow(SweepWebBase):
    behavior = staticmethod(blocking_behavior)

    def test_double_start_409_and_stop_flow(self):
        with gateway_env(True):
            status, _, _ = _request(
                self.base, "POST", "/api/sweep/start", VALID_BODY
            )
            self.assertEqual(status, 202)

            running = self.wait_for_state("running")
            self.assertEqual(
                running["current_step"],
                {"tags": 6, "index": 0, "total_steps": 2},
            )

            status, _, body = _request(
                self.base, "POST", "/api/sweep/start", VALID_BODY
            )
            self.assertEqual(status, 409)
            self.assertIn("already running", json.loads(body)["error"])

            status, _, body = _request(self.base, "POST", "/api/sweep/stop")
            self.assertEqual(status, 200)

            final = self.wait_for_state("stopped")
            self.assertIsNone(final["current_step"])
            self.assertIsNotNone(final["finished_at"])
            self.assertIsNotNone(final["headline"])

            # and stopping again is a 409 — nothing is running anymore
            status, _, _ = _request(self.base, "POST", "/api/sweep/stop")
            self.assertEqual(status, 409)


# ---------------------------------------------------------------------------
# Prune mode: the gateway restart command plumbing (chunk K,
# restored by chunk M — prune mode only)
# ---------------------------------------------------------------------------


class TestSweepRestartCmd(SweepWebBase):
    def setUp(self):
        super().setUp()
        self._env = restart_cmd_env(None)
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)

    def _start(self, body):
        with gateway_env(True):
            status, _, _ = _request(
                self.base, "POST", "/api/sweep/start", body
            )
            self.assertEqual(status, 202)
            return self.wait_for_state("completed")

    def test_body_restart_cmd_reaches_runner_but_not_snapshot(self):
        final = self._start(dict(
            VALID_BODY, mode="prune",
            gateway_restart_cmd="docker restart gw"))
        runner = FakeRunner.instances[-1]
        self.assertEqual(
            runner.kwargs["gateway_restart_cmd"], "docker restart gw")
        # the snapshot reports THAT one is configured, never the
        # command itself
        self.assertNotIn("gateway_restart_cmd", final["config"])
        self.assertTrue(final["gateway_restart_cmd_configured"])

    def test_env_restart_cmd_used_when_body_omits_it(self):
        with restart_cmd_env("docker restart env-gw"):
            final = self._start(dict(VALID_BODY, mode="prune"))
        runner = FakeRunner.instances[-1]
        self.assertEqual(
            runner.kwargs["gateway_restart_cmd"], "docker restart env-gw")
        self.assertTrue(final["gateway_restart_cmd_configured"])

    def test_restart_cmd_not_configured_anywhere(self):
        final = self._start(dict(VALID_BODY, mode="prune"))
        runner = FakeRunner.instances[-1]
        self.assertIsNone(runner.kwargs["gateway_restart_cmd"])
        self.assertFalse(final["gateway_restart_cmd_configured"])

    def test_blank_restart_cmd_is_none(self):
        final = self._start(dict(
            VALID_BODY, mode="prune", gateway_restart_cmd="  "))
        runner = FakeRunner.instances[-1]
        self.assertIsNone(runner.kwargs["gateway_restart_cmd"])
        self.assertFalse(final["gateway_restart_cmd_configured"])

    def test_non_string_restart_cmd_is_400(self):
        with gateway_env(True):
            body = dict(VALID_BODY, mode="prune", gateway_restart_cmd=42)
            status, _, resp = _request(
                self.base, "POST", "/api/sweep/start", body
            )
            self.assertEqual(status, 400)
            self.assertIn(
                "gateway_restart_cmd", json.loads(resp)["error"])
        self.assertEqual(FakeRunner.instances, [])

    def test_gate_mode_ignores_the_restart_cmd_field(self):
        # the field is prune-scoped: in gate mode it is not parsed,
        # not stored, and never reaches the runner
        final = self._start(dict(
            VALID_BODY, gateway_restart_cmd="docker restart gw"))
        runner = FakeRunner.instances[-1]
        self.assertIsNone(runner.kwargs["gateway_restart_cmd"])
        self.assertEqual(final["config"]["mode"], "gate")
        self.assertNotIn("gateway_restart_cmd", final["config"])


# ---------------------------------------------------------------------------
# Gateway re-auth (chunk R): the re-auth pair — command + auth
# file — is accepted in BOTH modes (the gateway client is
# shared), defaults from the server env, reaches the runner, and
# is never stored in the status: snapshots carry only the
# gateway_reauth_configured bool.
# ---------------------------------------------------------------------------


class TestSweepReauth(SweepWebBase):
    def setUp(self):
        super().setUp()
        self._env = reauth_env(None, None)
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)

    def _start(self, body):
        with gateway_env(True):
            status, _, _ = _request(
                self.base, "POST", "/api/sweep/start", body
            )
            self.assertEqual(status, 202)
            return self.wait_for_state("completed")

    def test_idle_snapshot_reports_reauth_unconfigured(self):
        status, _, body = _request(self.base, "GET", "/api/sweep")
        self.assertEqual(status, 200)
        self.assertIn("gateway_reauth_configured", json.loads(body))
        self.assertFalse(json.loads(body)["gateway_reauth_configured"])

    def test_body_reauth_reaches_runner_but_not_snapshot(self):
        final = self._start(dict(
            VALID_BODY, mode="prune",
            gateway_reauth_cmd="relogin.sh",
            gateway_auth_file="/tmp/gateway-auth.txt"))
        runner = FakeRunner.instances[-1]
        self.assertEqual(runner.kwargs["gateway_reauth_cmd"], "relogin.sh")
        self.assertEqual(
            runner.kwargs["gateway_auth_file"], "/tmp/gateway-auth.txt")
        # neither value is stored in the status config; only the
        # bool is reported
        self.assertNotIn("gateway_reauth_cmd", final["config"])
        self.assertNotIn("gateway_auth_file", final["config"])
        self.assertTrue(final["gateway_reauth_configured"])

    def test_env_reauth_pair_used_when_body_omits_it(self):
        with reauth_env("env-relogin.sh", "/tmp/env-auth.txt"):
            final = self._start(dict(VALID_BODY, mode="prune"))
        runner = FakeRunner.instances[-1]
        self.assertEqual(
            runner.kwargs["gateway_reauth_cmd"], "env-relogin.sh")
        self.assertEqual(
            runner.kwargs["gateway_auth_file"], "/tmp/env-auth.txt")
        self.assertTrue(final["gateway_reauth_configured"])

    def test_reauth_not_configured_anywhere(self):
        final = self._start(dict(VALID_BODY, mode="prune"))
        runner = FakeRunner.instances[-1]
        self.assertIsNone(runner.kwargs["gateway_reauth_cmd"])
        self.assertIsNone(runner.kwargs["gateway_auth_file"])
        self.assertFalse(final["gateway_reauth_configured"])

    def test_half_a_pair_is_not_configured(self):
        # the command alone (no auth file anywhere) cannot
        # recover a session: the bool stays false
        final = self._start(dict(
            VALID_BODY, mode="prune", gateway_reauth_cmd="relogin.sh"))
        runner = FakeRunner.instances[-1]
        self.assertEqual(runner.kwargs["gateway_reauth_cmd"], "relogin.sh")
        self.assertIsNone(runner.kwargs["gateway_auth_file"])
        self.assertFalse(final["gateway_reauth_configured"])

    def test_gate_mode_also_accepts_reauth(self):
        # unlike the prune-scoped restart command, the re-auth
        # pair is part of the contract in gate mode too — the
        # gateway client (and its setup calls) is shared
        final = self._start(dict(
            VALID_BODY,
            gateway_reauth_cmd="relogin.sh",
            gateway_auth_file="/tmp/gateway-auth.txt"))
        runner = FakeRunner.instances[-1]
        self.assertEqual(final["config"]["mode"], "gate")
        self.assertEqual(runner.kwargs["gateway_reauth_cmd"], "relogin.sh")
        self.assertEqual(
            runner.kwargs["gateway_auth_file"], "/tmp/gateway-auth.txt")
        self.assertTrue(final["gateway_reauth_configured"])

    def test_non_string_reauth_fields_are_400(self):
        with gateway_env(True):
            for field in ("gateway_reauth_cmd", "gateway_auth_file"):
                body = dict(VALID_BODY, mode="prune", **{field: 42})
                status, _, resp = _request(
                    self.base, "POST", "/api/sweep/start", body
                )
                self.assertEqual(status, 400, field)
                self.assertIn(field, json.loads(resp)["error"])
        self.assertEqual(FakeRunner.instances, [])

    def test_blank_reauth_fields_are_none(self):
        final = self._start(dict(
            VALID_BODY, mode="prune",
            gateway_reauth_cmd="  ", gateway_auth_file=""))
        runner = FakeRunner.instances[-1]
        self.assertIsNone(runner.kwargs["gateway_reauth_cmd"])
        self.assertIsNone(runner.kwargs["gateway_auth_file"])
        self.assertFalse(final["gateway_reauth_configured"])

    def test_dashboard_card_has_reauth_hint(self):
        status, _, body = _request(self.base, "GET", "/")
        self.assertEqual(status, 200)
        # the prune-mode hint element the status renderer fills
        # from gateway_reauth_configured
        self.assertIn(b"sweep_reauth_hint", body)
        self.assertIn(b"gateway_reauth_configured", body)


if __name__ == "__main__":
    unittest.main()
