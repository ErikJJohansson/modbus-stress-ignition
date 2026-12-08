"""Tests for the capacity sweep (modbus_stress.sweep) — chunk I
originally, reworked for chunk L's device gating, then chunk M's
dual mode: the gate tests stay as the default mode, and the chunk
K prune + gateway-restart tests are restored as mode-scoped
classes (TestPruneMode, TestGatewayRestart, TestModeDispatch).

All network is faked: FakeSim and FakeGateway implement the same
request() interface as sweep.HttpClient and record every call, so
tests can assert exactly what the sweep would have written. The
measurement step is a scripted fake benchmark.measure. Stdlib
unittest only — nothing here touches a real gateway or simulator.
"""
import copy
import http.client
import io
import json
import tempfile
import threading
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from modbus_stress import export as export_mod
from modbus_stress import sweep
from modbus_stress.app import LoopThread
from modbus_stress.config import Config
from modbus_stress.plan import build_plan
from modbus_stress.server import Simulator
from modbus_stress.web import make_server

AUTH_ENV = {"GATEWAY_COOKIE": "session-cookie", "GATEWAY_CSRF_TOKEN": "csrf"}


def _full_settings(port, marker=None):
    """A complete ModbusTcp settings tree, like a real device's."""
    settings = {
        "connectivity": {"hostname": "host.docker.internal", "port": port},
        "requestOptimization": {"enabled": True},
        "readRequests": {"maxGap": 0},
        "writeRequests": {},
        "advanced": {},
        "stringHandling": {},
    }
    if marker is not None:
        settings["advanced"]["marker"] = marker
    return {"profile": {"type": "ModbusTcp"}, "settings": settings}


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeSim:
    """The simulator's HTTP API, scripted. ``stats_series`` is the
    sequence of totals successive GET /api/stats calls return (the
    last one repeats); an entry is either an int (requests, zero
    errors) or a {"requests": n, "errors": e} dict."""

    def __init__(self, stats_series=(), running=True):
        self.calls = []  # (method, path, body)
        # Optional shared event log: when a test assigns the same
        # list to the sim and the gateway, it can assert
        # cross-object call order (chunk L's step order).
        self.timeline = None
        self.config = {
            "device_count": 2, "total_tags": 6, "base_port": 502,
            "tag_group": "Stress_250ms", "tag_provider": "default",
            "device_name_prefix": "Stress",
        }
        self.running = running
        self._stats = list(stats_series)
        self._totals = {"requests": 0, "errors": 0}

    # -- client interface -----------------------------------------------------
    def request(self, method, path, body=None, params=None):
        self.calls.append((method, path, copy.deepcopy(body)))
        if self.timeline is not None:
            self.timeline.append((method, path))
        if method == "PUT" and path == "/api/config":
            self.config.update(body or {})
            return 200, dict(self.config)
        if method == "POST" and path == "/api/start":
            self.running = True
            return 200, self._status()
        if method == "GET" and path == "/api/status":
            return 200, self._status()
        if method == "GET" and path == "/api/export/tags.json":
            return 200, export_mod.tags_json(self._cfg())
        if method == "GET" and path == "/api/export/devices.json":
            return 200, export_mod.devices_json(self._cfg())
        if method == "POST" and path == "/api/stats/reset":
            self._totals = {"requests": 0, "errors": 0}
            return 200, {"ok": True}
        if method == "GET" and path == "/api/stats":
            if self._stats:
                entry = self._stats.pop(0)
                if isinstance(entry, dict):
                    self._totals = {
                        "requests": entry.get("requests", 0),
                        "errors": entry.get("errors", 0),
                    }
                else:
                    self._totals = {"requests": entry, "errors": 0}
            return 200, {"totals": dict(self._totals), "devices": []}
        raise AssertionError(f"FakeSim: unexpected {method} {path}")

    def get(self, path, params=None):
        return self.request("GET", path, params=params)

    def post(self, path, body=None, params=None):
        return self.request("POST", path, body=body, params=params)

    def put(self, path, body=None, params=None):
        return self.request("PUT", path, body=body, params=params)

    # -- helpers ----------------------------------------------------------------
    def _cfg(self):
        return Config(
            device_count=self.config["device_count"],
            total_tags=self.config["total_tags"],
            base_port=self.config["base_port"],
            tag_group=self.config["tag_group"],
            web_port=18081,
        )

    def _status(self):
        plans = build_plan(self._cfg())
        return {
            "running": self.running,
            "config": dict(self.config),
            "devices": [
                {"name": p.name, "port": p.port, "tag_count": p.tag_count,
                 "running": self.running}
                for p in plans
            ],
        }

    def calls_to(self, method, path):
        return [c for c in self.calls if c[0] == method and c[1] == path]


def _node_is_folder(node):
    return isinstance(node, dict) and (
        str(node.get("tagType") or "").lower() == "folder"
        or (not node.get("tagType") and isinstance(node.get("tags"), list))
    )


def _count_import_nodes(nodes):
    """(tags, folders) in an import payload, recursively — the
    gateway counts every tag and every folder as one success."""
    tags = folders = 0
    for node in nodes or []:
        if _node_is_folder(node):
            folders += 1
            t, f = _count_import_nodes(node.get("tags"))
            tags += t
            folders += f
        elif isinstance(node, dict):
            tags += 1
    return tags, folders


class FakeGateway:
    """The gateway's REST API, scripted: trial, resources find /
    create / update, tag import + export (the COMPLETE 8.3 tags
    surface — there are no delete/browse routes), config scan.
    Imported tag configs are actually stored in import format
    (``tag_root``), and exports are generated from the store, so
    the one-time tree check/repair behaviour is exercised for
    real, not just call-counted."""

    def __init__(self, trial_seconds=100_000):
        self.calls = []  # (method, path, body, params)
        self.timeline = None  # optional shared event log (see FakeSim)
        self.devices = {}  # name -> resource dict
        self.trial_seconds = trial_seconds
        # StatusPing scripting (prune-mode readiness polls): entries
        # are consumed one per GET /StatusPing — "RUNNING"/other
        # state strings answer 200 with that state, "error" raises
        # SweepError (connection refused mid-restart), an int
        # answers with that HTTP status. When the script runs out,
        # ping_default answers.
        self.ping_script = []
        self.ping_default = "RUNNING"
        # Device names whose resource PUTs report success but are
        # silently dropped (not stored) — simulates a gateway that
        # doesn't apply a gating write, for the verification test.
        self.drop_device_puts_for = set()
        self.import_failure_for = set()
        self.fail_imports_from_call = None  # 1-based import call index
        self._import_calls = 0
        # The stored tag tree under the root, in import format:
        # {"name": root, "tagType": "Folder", "tags": [...]}.
        self.tag_root = None
        # Export payload shape: "wrapped" ({"tags": [children]}) or
        # "root" (the root folder object itself).
        self.export_shape = "wrapped"
        # Folders whose import reports success but stores nothing —
        # simulates an import landing somewhere else (count check).
        self.lose_imported_tags_for = set()

    def add_device(self, name, port, enabled=True, marker=None):
        self.devices[name] = {
            "name": name,
            "collection": "core",
            "enabled": enabled,
            "config": _full_settings(port, marker),
            "signature": f"sig-{name}-1",
        }

    # -- tag store helpers ------------------------------------------------------
    def _ensure_root(self):
        if self.tag_root is None:
            self.tag_root = {"name": sweep._TAG_ROOT,
                             "tagType": "Folder", "tags": []}
        return self.tag_root

    def _find_folder(self, children, name):
        for node in children:
            if _node_is_folder(node) and node.get("name") == name:
                return node
        return None

    def add_stale_tags(self, folder, names, enabled=True):
        """Pre-populate the tag tree, as a previous, larger
        configuration would have left it. ``enabled=False`` stores
        the tags with an explicit enabled=false config."""
        root = self._ensure_root()
        node = self._find_folder(root["tags"], folder)
        if node is None:
            node = {"name": folder, "tagType": "Folder", "tags": []}
            root["tags"].append(node)
        for name in names:
            config = {
                "name": name, "tagType": "AtomicTag",
                "valueSource": "opc", "dataType": "Int2",
                "opcServer": "Ignition OPC UA Server",
                "opcItemPath": f"ns=1;s=[{folder}]HR1",
                "tagGroup": "Stress_250ms",
            }
            if not enabled:
                config["enabled"] = False
            node["tags"].append(config)

    def tag_config(self, folder, name):
        """The stored config of one tag, or None."""
        if self.tag_root is None:
            return None
        node = self._find_folder(self.tag_root["tags"], folder)
        if node is None:
            return None
        for tag in node.get("tags") or []:
            if isinstance(tag, dict) and tag.get("name") == name:
                return tag
        return None

    def _walk_paths(self, nodes, prefix=""):
        for node in nodes or []:
            if not isinstance(node, dict) or "name" not in node:
                continue
            path = f"{prefix}/{node['name']}" if prefix else node["name"]
            if _node_is_folder(node):
                yield from self._walk_paths(node.get("tags"), path)
            else:
                yield path, node

    def tag_paths(self):
        """Every stored tag as "Folder/TagName"."""
        if self.tag_root is None:
            return set()
        return {p for p, _ in self._walk_paths(self.tag_root["tags"])}

    def enabled_tag_paths(self):
        """Stored tags that would poll (enabled absent or true)."""
        if self.tag_root is None:
            return set()
        return {
            p for p, cfg in self._walk_paths(self.tag_root["tags"])
            if cfg.get("enabled") is not False
        }

    @property
    def mutating_calls(self):
        return [c for c in self.calls if c[0] in ("POST", "PUT")]

    # -- request handling ---------------------------------------------------------
    def request(self, method, path, body=None, params=None):
        self.calls.append((method, path, copy.deepcopy(body), params))
        if self.timeline is not None:
            self.timeline.append((method, path))
        if method == "GET" and path == sweep._PING_PATH:
            outcome = (
                self.ping_script.pop(0) if self.ping_script
                else self.ping_default
            )
            if outcome == "error":
                raise sweep.SweepError("connection refused (restarting)")
            if isinstance(outcome, int):
                return outcome, None
            return 200, {"state": outcome}
        if method == "GET" and path == "/data/api/v1/trial":
            return 200, {"trialSecondsLeft": self.trial_seconds,
                         "licenseMode": "Trial"}
        if method == "GET" and path.startswith(sweep._FIND_PATH + "/"):
            name = path.rsplit("/", 1)[1]
            resource = self.devices.get(name)
            if resource is None:
                return 404, {"error": f"no such device: {name}"}
            return 200, copy.deepcopy(resource)
        if method in ("POST", "PUT") and path == sweep._DEVICE_PATH:
            for item in body or []:
                if (method == "PUT"
                        and item["name"] in self.drop_device_puts_for):
                    continue  # reported success, never applied
                stored = copy.deepcopy(item)
                stored.setdefault("signature", f"sig-{item['name']}-1")
                self.devices[item["name"]] = stored
            return 200, {"success": True, "changes": []}
        if method == "POST" and path == sweep._IMPORT_PATH:
            return self._handle_import(body)
        if method == "GET" and path == sweep._EXPORT_PATH:
            if self.tag_root is None:
                return 404, {"error": f"no such tag path: {sweep._TAG_ROOT}"}
            if self.export_shape == "root":
                return 200, copy.deepcopy(self.tag_root)
            return 200, {"tags": copy.deepcopy(self.tag_root["tags"])}
        if method == "POST" and path == sweep._SCAN_PATH:
            return 200, {}
        raise AssertionError(f"FakeGateway: unexpected {method} {path}")

    def _handle_import(self, body):
        self._import_calls += 1
        failing = (
            self.fail_imports_from_call is not None
            and self._import_calls >= self.fail_imports_from_call
        )
        successes = failures = 0
        for node in (body or {}).get("tags") or []:
            tags, folders = _count_import_nodes([node])
            name = node.get("name") if isinstance(node, dict) else None
            if failing or name in self.import_failure_for:
                failures += tags
                continue
            successes += tags + folders
            if name not in self.lose_imported_tags_for:
                self._apply_node(self._ensure_root()["tags"], node)
        return 200, {"successCount": successes, "failureCount": failures}

    def _apply_node(self, siblings, node):
        """Merge one imported node into a stored child list:
        folders merge by name, tag configs replace by name (the
        Overwrite semantics the sweep relies on — a re-imported
        step config carries no enabled=false, so it re-enables)."""
        if _node_is_folder(node):
            folder = self._find_folder(siblings, node["name"])
            if folder is None:
                folder = {"name": node["name"], "tagType": "Folder",
                          "tags": []}
                siblings.append(folder)
            for child in node.get("tags") or []:
                self._apply_node(folder["tags"], child)
            return
        if isinstance(node, dict) and "name" in node:
            for idx, existing in enumerate(siblings):
                if (isinstance(existing, dict)
                        and not _node_is_folder(existing)
                        and existing.get("name") == node["name"]):
                    siblings[idx] = copy.deepcopy(node)
                    return
            siblings.append(copy.deepcopy(node))

    def get(self, path, params=None):
        return self.request("GET", path, params=params)

    def post(self, path, body=None, params=None):
        return self.request("POST", path, body=body, params=params)

    def put(self, path, body=None, params=None):
        return self.request("PUT", path, body=body, params=params)


def make_measure(script):
    """A fake benchmark.measure: script is [(efficiency, values/s), ...]
    consumed in call order. The fabricated report's profile makes
    demand exactly 4000 values/s (1000 values/cycle at 250 ms)."""
    calls = []

    def measure(sim_url, duration, label, **kwargs):
        calls.append({"sim_url": sim_url, "duration": duration,
                      "label": label, **kwargs})
        eff, vps = script[len(calls) - 1]
        return {
            "profile": {"values_per_poll_cycle": 1000,
                        "tag_group_rate_ms": 250},
            "derived": {
                "values_read_per_sec": vps,
                "poll_efficiency_pct": eff,
                "effective_update_interval_ms": round(250 * 100 / eff, 2),
            },
            "results": {"totals": {"errors": 0}},
            "gateway_performance": {"summary": {"ping_ms_p95": 12.5}},
        }

    measure.calls = calls
    return measure


def make_runner(sim, gateway, measure, **overrides):
    kwargs = dict(
        sim_url="http://sim:18080", gateway_url="http://gw:8088",
        devices=2, tag_group="Stress_250ms", step_duration=10,
        settle_seconds=5, threshold=95, label="test",
        env=dict(AUTH_ENV), sleep=lambda _s: None,
        log=lambda *a: None, measure_fn=measure,
    )
    kwargs.update(overrides)
    return sweep.SweepRunner(sim, gateway, **kwargs)


def make_restart_runner(exit_code=0, timeline=None):
    """A fake gateway-restart callable: records the commands it was
    asked to run, optionally appends ("RESTART", cmd) to a shared
    timeline, and returns the scripted exit code."""
    calls = []

    def run(cmd):
        calls.append(cmd)
        if timeline is not None:
            timeline.append(("RESTART", cmd))
        return exit_code

    run.calls = calls
    return run


def _import_bodies_with_disabled(gw):
    """Import-call bodies (in call order) that carry at least one
    enabled=false tag — i.e. stale-tag disable imports (the prune
    machinery; gate mode must never produce one)."""
    bodies = []
    for method, path, body, _params in gw.calls:
        if method != "POST" or path != sweep._IMPORT_PATH:
            continue
        names = {
            cfg["name"]
            for _p, cfg in sweep.walk_export_tree((body or {}).get("tags") or [])
            if cfg.get("enabled") is False
        }
        if names:
            bodies.append((body, names))
    return bodies


def climbing_stats(steps):
    """Enough strictly-climbing request counts for ``steps`` steps
    (two samples per step)."""
    series = []
    value = 0
    for _ in range(steps * 2):
        value += 100
        series.append(value)
    return series


# ---------------------------------------------------------------------------
# Plan parsing
# ---------------------------------------------------------------------------


class TestParseSteps(unittest.TestCase):
    def test_sorted_and_deduped(self):
        self.assertEqual(
            sweep.parse_steps("100,50,50,25", device_count=2), [25, 50, 100]
        )

    def test_single_step(self):
        self.assertEqual(sweep.parse_steps(" 5000 ", device_count=2), [5000])

    def test_bad_token(self):
        with self.assertRaises(ValueError):
            sweep.parse_steps("100,abc", device_count=2)

    def test_non_positive(self):
        for text in ("0", "-5", "100,0"):
            with self.assertRaises(ValueError, msg=text):
                sweep.parse_steps(text, device_count=2)

    def test_below_device_count(self):
        with self.assertRaises(ValueError):
            sweep.parse_steps("10", device_count=50)

    def test_empty(self):
        for text in ("", "   ", ","):
            with self.assertRaises(ValueError, msg=repr(text)):
                sweep.parse_steps(text, device_count=2)


# ---------------------------------------------------------------------------
# Dry plan
# ---------------------------------------------------------------------------


class TestDryPlan(unittest.TestCase):
    def test_dry_plan_prints_and_exits_zero(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = sweep.main([
                "--gateway-url", "http://gw:8088",
                "--steps", "100,50", "--devices", "2", "--dry-plan",
            ])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("50 tags", text)
        self.assertIn("100 tags", text)
        self.assertIn("stop rule", text)
        self.assertIn("no changes will be made", text)

    def test_dry_plan_describes_device_gating(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = sweep.main([
                "--gateway-url", "http://gw:8088",
                "--steps", "100,50", "--devices", "2", "--dry-plan",
            ])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("device gating", text)
        self.assertIn("one-time", text)
        # per-step device counts: 50 tags = 1 of 2 devices,
        # 100 tags = 2 of 2 devices (per-device granularity 50)
        self.assertIn("50 tags = 1 of 2 devices enabled", text)
        self.assertIn("100 tags = 2 of 2 devices enabled", text)
        self.assertNotIn("prune", text)
        self.assertNotIn("restart command", text)
        self.assertNotIn("--gateway-restart-cmd", text)

    def test_dry_plan_ungateable_ladder_exits_2(self):
        err = io.StringIO()
        with redirect_stderr(err):
            rc = sweep.main([
                "--gateway-url", "http://gw:8088",
                # max 100 across 2 devices -> granularity 50;
                # 75 is not a multiple of 50
                "--steps", "100,75", "--devices", "2", "--dry-plan",
            ])
        self.assertEqual(rc, 2)
        self.assertIn("75", err.getvalue())
        self.assertIn("per-device", err.getvalue())

    def test_dry_plan_bad_steps_exit_2(self):
        err = io.StringIO()
        with redirect_stderr(err):
            rc = sweep.main([
                "--gateway-url", "http://gw:8088",
                "--steps", "banana", "--dry-plan",
            ])
        self.assertEqual(rc, 2)
        self.assertIn("banana", err.getvalue())

    def test_dry_plan_shows_gate_mode(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = sweep.main([
                "--gateway-url", "http://gw:8088",
                "--steps", "100,50", "--devices", "2", "--dry-plan",
            ])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("mode:", text)
        self.assertIn("gate", text)

    def test_dry_plan_prune_describes_prune_and_unconfigured_restart(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = sweep.main([
                "--gateway-url", "http://gw:8088",
                "--mode", "prune",
                "--steps", "100", "--devices", "2", "--dry-plan",
            ])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("mode:", text)
        self.assertIn("prune", text)
        self.assertIn("restart", text)
        # no restart command configured (flag unset, env unset):
        # the plan says so, so the operator isn't surprised mid-run
        self.assertIn("NOT configured", text)

    def test_dry_plan_prune_restart_configured_without_echoing_it(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = sweep.main([
                "--gateway-url", "http://gw:8088",
                "--mode", "prune",
                "--steps", "100", "--devices", "2", "--dry-plan",
                "--gateway-restart-cmd", "docker restart secret-gw",
            ])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        # the plan shows WHETHER a restart command is configured,
        # never the command itself
        self.assertIn("restart command configured", text)
        self.assertNotIn("secret-gw", text)

    def test_dry_plan_prune_ignores_gate_granularity(self):
        # max 250 across 2 devices -> gate granularity 125; the
        # 100-tag step is un-gateable but perfectly valid for prune
        out = io.StringIO()
        with redirect_stdout(out):
            rc = sweep.main([
                "--gateway-url", "http://gw:8088",
                "--mode", "prune",
                "--steps", "100,250", "--devices", "2", "--dry-plan",
            ])
        self.assertEqual(rc, 0)
        self.assertIn("250 tags", out.getvalue())

    def test_unknown_mode_exits_2(self):
        err = io.StringIO()
        with redirect_stderr(err):
            rc = sweep.main([
                "--gateway-url", "http://gw:8088",
                "--mode", "bogus", "--dry-plan",
            ])
        self.assertEqual(rc, 2)
        self.assertIn("mode", err.getvalue())
        self.assertIn("bogus", err.getvalue())


# ---------------------------------------------------------------------------
# Stop rule + headline
# ---------------------------------------------------------------------------


class TestStopRule(unittest.TestCase):
    def _gateway(self):
        gw = FakeGateway()
        gw.add_device("Stress01", 502)
        return gw

    def test_below_then_confirm_then_stop(self):
        sim = FakeSim(stats_series=climbing_stats(4))
        gw = self._gateway()
        measure = make_measure([(100, 4000), (90, 3600), (88, 3520),
                                (99, 3960)])
        # 4 devices -> per-device granularity 6, so 6/12/18/24 are
        # all whole-device steps (1/2/3/4 devices)
        runner = make_runner(sim, gw, measure, devices=4)
        report, ok = runner.run([6, 12, 18, 24])
        self.assertTrue(ok)
        # step 2 dipped -> step 3 confirmed -> step 4 never started
        self.assertEqual(len(measure.calls), 3)
        # device gating: the sim was configured ONCE, to the max
        config_puts = sim.calls_to("PUT", "/api/config")
        self.assertEqual(len(config_puts), 1)
        self.assertEqual(config_puts[0][2]["total_tags"], 24)
        self.assertEqual(
            [r["total_tags"] for r in report["steps"]], [6, 12, 18]
        )
        headline = report["headline"]
        self.assertEqual(headline["max_sustainable_values_per_sec"], 4000)
        self.assertEqual(headline["at_total_tags"], 6)
        self.assertTrue(headline["knee_reached"])
        # the sweep never uploads anything to the sim's report store
        self.assertEqual(sim.calls_to("POST", "/api/reports"), [])

    def test_all_pass_knee_not_reached(self):
        sim = FakeSim(stats_series=climbing_stats(3))
        gw = self._gateway()
        measure = make_measure([(96, 3840), (97, 3880), (98, 3920)])
        runner = make_runner(sim, gw, measure, devices=3)
        report, ok = runner.run([6, 12, 18])
        self.assertTrue(ok)
        self.assertEqual(len(measure.calls), 3)
        headline = report["headline"]
        self.assertEqual(headline["max_sustainable_values_per_sec"], 3920)
        self.assertEqual(headline["at_total_tags"], 18)
        self.assertFalse(headline["knee_reached"])
        self.assertIn("not reached", headline["statement"])

    def test_first_step_below_headline_null(self):
        sim = FakeSim(stats_series=climbing_stats(3))
        gw = self._gateway()
        measure = make_measure([(50, 2000), (40, 1600), (99, 3960)])
        runner = make_runner(sim, gw, measure, devices=3)
        report, ok = runner.run([6, 12, 18])
        self.assertTrue(ok)
        # first step below -> exactly one confirming step, then stop
        self.assertEqual(len(measure.calls), 2)
        headline = report["headline"]
        self.assertIsNone(headline["max_sustainable_values_per_sec"])
        self.assertIsNone(headline["at_total_tags"])
        self.assertIn("below the smallest step", headline["statement"])

    def test_step_rows_carry_required_fields(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        measure = make_measure([(100, 4000)])
        runner = make_runner(sim, gw, measure)
        report, _ok = runner.run([6])
        row = report["steps"][0]
        self.assertEqual(row["demand_values_per_sec"], 4000.0)
        self.assertEqual(row["values_read_per_sec"], 4000)
        self.assertEqual(row["poll_efficiency_pct"], 100)
        self.assertEqual(row["effective_update_interval_ms"], 250.0)
        self.assertEqual(row["errors"], 0)
        self.assertEqual(row["gateway_ping_ms_p95"], 12.5)
        self.assertEqual(report["profile"]["tag_group"], "Stress_250ms")
        self.assertIn("left at the last executed step",
                      report["leave_state"])


# ---------------------------------------------------------------------------
# Guards: trial + auth
# ---------------------------------------------------------------------------


class TestGuards(unittest.TestCase):
    def test_trial_guard_aborts_before_any_change(self):
        sim = FakeSim()
        gw = FakeGateway(trial_seconds=100)  # needs 10 + 5 + 120 = 135
        gw.add_device("Stress01", 502)
        runner = make_runner(sim, gw, make_measure([(100, 4000)]))
        report, ok = runner.run([6])
        self.assertFalse(ok)
        self.assertIn("trial guard", report["aborted"]["reason"])
        self.assertEqual(sim.calls, [])  # sim never reconfigured
        self.assertEqual(gw.mutating_calls, [])

    def test_missing_auth_aborts_before_any_call(self):
        sim = FakeSim()
        gw = FakeGateway()
        gw.add_device("Stress01", 502)
        runner = make_runner(sim, gw, make_measure([(100, 4000)]), env={})
        report, ok = runner.run([6])
        self.assertFalse(ok)
        self.assertIn("GATEWAY_COOKIE", report["aborted"]["reason"])
        self.assertEqual(sim.calls, [])
        self.assertEqual(gw.calls, [])  # not even the trial read

    def test_partial_auth_aborts(self):
        sim = FakeSim()
        gw = FakeGateway()
        runner = make_runner(sim, gw, make_measure([(100, 4000)]),
                             env={"GATEWAY_COOKIE": "only-cookie"})
        report, ok = runner.run([6])
        self.assertFalse(ok)
        self.assertEqual(sim.calls, [])


# ---------------------------------------------------------------------------
# Device management
# ---------------------------------------------------------------------------


class TestDevices(unittest.TestCase):
    def test_clone_creates_missing_with_full_tree(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = FakeGateway()
        gw.add_device("Stress01", 502, marker="CLONE-ME")
        runner = make_runner(sim, gw, make_measure([(100, 4000)]))
        _report, ok = runner.run([6])
        self.assertTrue(ok)
        created = gw.devices["Stress02"]
        cfg = created["config"]
        # the complete tree came across, only the port changed
        self.assertEqual(cfg["settings"]["advanced"]["marker"], "CLONE-ME")
        self.assertEqual(
            cfg["settings"]["connectivity"]["hostname"], "host.docker.internal"
        )
        self.assertEqual(cfg["settings"]["connectivity"]["port"], 503)
        self.assertIn("requestOptimization", cfg["settings"])
        self.assertTrue(created["enabled"])
        # and the clone source itself was not rewritten
        posts = [c for c in gw.calls if c[0] == "POST"
                 and c[1] == sweep._DEVICE_PATH]
        self.assertEqual(len(posts), 1)
        self.assertEqual([i["name"] for i in posts[0][2]], ["Stress02"])

    def test_extras_disabled_and_needed_reenabled(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = FakeGateway()
        gw.add_device("Stress01", 502)
        gw.add_device("Stress02", 503, enabled=False)  # within count
        gw.add_device("Stress03", 504)                 # extra
        runner = make_runner(sim, gw, make_measure([(100, 4000)]))
        _report, ok = runner.run([6])
        self.assertTrue(ok)
        self.assertTrue(gw.devices["Stress02"]["enabled"])
        self.assertFalse(gw.devices["Stress03"]["enabled"])
        # nothing was deleted
        self.assertEqual(set(gw.devices),
                         {"Stress01", "Stress02", "Stress03"})

    def test_no_clone_template_aborts(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = FakeGateway()  # no devices at all
        runner = make_runner(sim, gw, make_measure([(100, 4000)]))
        report, ok = runner.run([6])
        self.assertFalse(ok)
        self.assertIn("no existing Stress device", report["aborted"]["reason"])
        self.assertEqual(gw.mutating_calls, [])

    def test_adapt_config_deep_copies(self):
        template = _full_settings(502)
        adapted = sweep.adapt_config(template, 511)
        self.assertEqual(adapted["settings"]["connectivity"]["port"], 511)
        adapted["settings"]["connectivity"]["hostname"] = "changed"
        self.assertEqual(
            template["settings"]["connectivity"]["hostname"],
            "host.docker.internal",
        )
        self.assertEqual(template["settings"]["connectivity"]["port"], 502)


# ---------------------------------------------------------------------------
# Step failures
# ---------------------------------------------------------------------------


class TestStepFailures(unittest.TestCase):
    def _gateway(self):
        gw = FakeGateway()
        gw.add_device("Stress01", 502)
        return gw

    def test_failed_last_step_does_not_claim_knee_not_reached(self):
        # step 1 measures clean; step 2's settle sees Modbus
        # errors, so the step fails and the sweep stops early
        sim = FakeSim(stats_series=[
            100, 200,
            {"requests": 300, "errors": 0},
            {"requests": 400, "errors": 5},
        ])
        gw = self._gateway()
        runner = make_runner(sim, gw, make_measure([(100, 4000)]))
        report, ok = runner.run([6, 12])
        self.assertFalse(ok)
        self.assertEqual(report["steps"][1]["status"], "failed")
        headline = report["headline"]
        self.assertEqual(headline["max_sustainable_values_per_sec"], 4000)
        self.assertFalse(headline["knee_reached"])
        self.assertIn("stopped early", headline["statement"])
        self.assertNotIn("not reached", headline["statement"])

    def test_zero_traffic_fails_step(self):
        sim = FakeSim(stats_series=[0, 0])
        gw = self._gateway()
        measure = make_measure([(100, 4000)])
        runner = make_runner(sim, gw, measure)
        report, ok = runner.run([6, 12])
        self.assertFalse(ok)
        self.assertEqual(report["steps"][0]["status"], "failed")
        self.assertIn("no Modbus traffic",
                      report["steps"][0]["failure_reason"])
        self.assertEqual(measure.calls, [])


# ---------------------------------------------------------------------------
# The tags export parser (kept from chunk I-fix-2: the 8.3 tags
# surface is export/import only; the one-time setup check/repair
# is built on the export)
# ---------------------------------------------------------------------------


class TestExportParsing(unittest.TestCase):
    """The tolerant export parser: both payload shapes + nesting."""

    def _children(self):
        cfg = Config(device_count=2, total_tags=6, base_port=502,
                     tag_group="Stress_250ms", web_port=18081)
        return export_mod.tags_json(cfg)["tags"]

    def _expected(self):
        return {
            f"{folder['name']}/{tag['name']}": tag
            for folder in self._children() for tag in folder["tags"]
        }

    def test_wrapped_shape(self):
        payload = {"tags": self._children()}
        self.assertEqual(
            sweep.parse_export(payload, sweep._TAG_ROOT), self._expected()
        )

    def test_root_object_shape(self):
        root = {"name": sweep._TAG_ROOT, "tagType": "Folder",
                "tags": self._children()}
        self.assertEqual(
            sweep.parse_export(root, sweep._TAG_ROOT), self._expected()
        )

    def test_root_wrapped_in_tags_list(self):
        root = {"name": sweep._TAG_ROOT, "tagType": "Folder",
                "tags": self._children()}
        self.assertEqual(
            sweep.parse_export({"tags": [root]}, sweep._TAG_ROOT),
            self._expected(),
        )

    def test_root_as_bare_list(self):
        root = {"name": sweep._TAG_ROOT, "tagType": "Folder",
                "tags": self._children()}
        self.assertEqual(
            sweep.parse_export([root], sweep._TAG_ROOT), self._expected()
        )

    def test_nested_folders_parse(self):
        payload = {"tags": [
            {"name": "A", "tagType": "Folder", "tags": [
                {"name": "B", "tagType": "Folder", "tags": [
                    {"name": "Deep", "tagType": "AtomicTag",
                     "valueSource": "opc"},
                ]},
                {"name": "Shallow", "tagType": "AtomicTag",
                 "valueSource": "opc", "enabled": False},
            ]},
        ]}
        parsed = sweep.parse_export(payload, sweep._TAG_ROOT)
        self.assertEqual(set(parsed), {"A/B/Deep", "A/Shallow"})
        self.assertFalse(sweep.tag_is_enabled(parsed["A/Shallow"]))
        self.assertTrue(sweep.tag_is_enabled(parsed["A/B/Deep"]))
        self.assertEqual(sweep.count_tree(parsed), (2, 1))
        # the prune's disable payload preserves the nesting (A > B > Deep)
        nodes, folder_count = sweep.build_disable_import(
            [("A/B/Deep", parsed["A/B/Deep"])]
        )
        self.assertEqual(folder_count, 2)
        self.assertEqual(nodes[0]["name"], "A")
        inner = nodes[0]["tags"][0]
        self.assertEqual(inner["name"], "B")
        deep = inner["tags"][0]
        self.assertEqual(deep["name"], "Deep")
        self.assertIs(deep["enabled"], False)
        self.assertEqual(deep["valueSource"], "opc")  # config preserved

    def test_root_level_stale_tag_disable_payload(self):
        nodes, folder_count = sweep.build_disable_import(
            [("Loose", {"name": "Loose", "tagType": "AtomicTag"})]
        )
        self.assertEqual(folder_count, 0)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0]["name"], "Loose")
        self.assertIs(nodes[0]["enabled"], False)

    def test_tag_is_enabled_semantics(self):
        self.assertTrue(sweep.tag_is_enabled({}))
        self.assertTrue(sweep.tag_is_enabled({"enabled": True}))
        self.assertFalse(sweep.tag_is_enabled({"enabled": False}))


# ---------------------------------------------------------------------------
# Ladder validation (device-gating granularity, plan time)
# ---------------------------------------------------------------------------


class TestValidateLadder(unittest.TestCase):
    def test_default_ladder_granularity(self):
        self.assertEqual(
            sweep.validate_step_ladder(
                [10000, 25000, 50000, 100000, 250000], 50),
            5000,
        )

    def test_max_step_must_divide_across_devices(self):
        with self.assertRaises(ValueError) as ctx:
            sweep.validate_step_ladder([100], 3)
        self.assertIn("100", str(ctx.exception))
        self.assertIn("whole number of devices", str(ctx.exception))

    def test_step_must_be_a_multiple_of_the_granularity(self):
        with self.assertRaises(ValueError) as ctx:
            # max 250 across 2 devices -> granularity 125
            sweep.validate_step_ladder([100, 250], 2)
        self.assertIn("step 100", str(ctx.exception))
        self.assertIn("125", str(ctx.exception))
        self.assertIn("per-device", str(ctx.exception))

    def test_runner_aborts_before_touching_anything(self):
        sim = FakeSim()
        gw = FakeGateway()
        gw.add_device("Stress01", 502)
        runner = make_runner(sim, gw, make_measure([(100, 4000)]))
        report, ok = runner.run([100, 250])
        self.assertFalse(ok)
        self.assertEqual(report["state"], "aborted")
        self.assertIn("step 100", report["aborted"]["reason"])
        self.assertEqual(report["profile"]["max_total_tags"], 250)
        self.assertIsNone(report["profile"]["per_device_tags"])
        self.assertEqual(sim.calls, [])
        self.assertEqual(gw.calls, [])


# ---------------------------------------------------------------------------
# One-time setup: tag-tree check + repair (chunk L)
# ---------------------------------------------------------------------------


def _planned_tag_paths(total_tags, devices=2):
    cfg = Config(device_count=devices, total_tags=total_tags,
                 base_port=502, tag_group="Stress_250ms",
                 web_port=18081)
    planned = set()
    for folder in export_mod.tags_json(cfg)["tags"]:
        for tag in folder["tags"]:
            planned.add(f"{folder['name']}/{tag['name']}")
    return planned


def _prepopulate_tree(gw, total_tags, devices=2, disable_all=False,
                      disabled_names=()):
    """Store a complete plan tree on the fake gateway (as a
    previous configuration would have left it), optionally with
    some/all tags disabled. Clears the gateway's call log so the
    test sees only the sweep's own calls."""
    cfg = Config(device_count=devices, total_tags=total_tags,
                 base_port=502, tag_group="Stress_250ms",
                 web_port=18081)
    status, data = gw.post(sweep._IMPORT_PATH, export_mod.tags_json(cfg))
    assert status == 200 and data["failureCount"] == 0, data
    if disable_all or disabled_names:
        for folder in gw.tag_root["tags"]:
            for tag in folder["tags"]:
                if disable_all or tag["name"] in disabled_names:
                    tag["enabled"] = False
    gw.calls.clear()


class TestSetupRepair(unittest.TestCase):
    def _gateway(self):
        gw = FakeGateway()
        gw.add_device("Stress01", 502)
        return gw

    def _import_calls(self, gw):
        return [c for c in gw.calls
                if c[0] == "POST" and c[1] == sweep._IMPORT_PATH]

    def test_repairs_tree_left_mostly_disabled(self):
        # THE normal case (chunk L): the old prune design left the
        # live gateway's 250k tree mostly disabled — here, all of
        # the max plan's tags are stored but disabled.
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        _prepopulate_tree(gw, 6, disable_all=True)
        self.assertEqual(gw.enabled_tag_paths(), set())
        runner = make_runner(sim, gw, make_measure([(100, 4000)]))
        _report, ok = runner.run([6])
        self.assertTrue(ok)
        # the repair imported the full max plan (one chunk per
        # device), re-enabling everything
        self.assertEqual(len(self._import_calls(gw)), 2)
        self.assertEqual(gw.enabled_tag_paths(), _planned_tag_paths(6))

    def test_no_repair_when_tree_already_matches(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        _prepopulate_tree(gw, 6)
        runner = make_runner(sim, gw, make_measure([(100, 4000)]))
        _report, ok = runner.run([6])
        self.assertTrue(ok)
        self.assertEqual(self._import_calls(gw), [])
        self.assertEqual(gw.enabled_tag_paths(), _planned_tag_paths(6))

    def test_missing_root_export_triggers_repair(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()  # no tags stored: export answers 404
        runner = make_runner(sim, gw, make_measure([(100, 4000)]))
        _report, ok = runner.run([6])
        self.assertTrue(ok)
        self.assertEqual(len(self._import_calls(gw)), 2)
        self.assertEqual(gw.enabled_tag_paths(), _planned_tag_paths(6))

    def test_empty_root_export_triggers_repair(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        gw.tag_root = {"name": sweep._TAG_ROOT, "tagType": "Folder",
                       "tags": []}
        runner = make_runner(sim, gw, make_measure([(100, 4000)]))
        _report, ok = runner.run([6])
        self.assertTrue(ok)
        self.assertEqual(gw.enabled_tag_paths(), _planned_tag_paths(6))

    def test_setup_check_parses_root_shaped_export(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        gw.export_shape = "root"  # root folder IS the payload
        _prepopulate_tree(gw, 6)
        runner = make_runner(sim, gw, make_measure([(100, 4000)]))
        _report, ok = runner.run([6])
        self.assertTrue(ok)
        self.assertEqual(self._import_calls(gw), [])

    def test_repair_import_failure_aborts_before_any_step(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        gw.import_failure_for = {"Stress01"}
        measure = make_measure([(100, 4000)])
        runner = make_runner(sim, gw, measure)
        report, ok = runner.run([6, 12])
        self.assertFalse(ok)
        self.assertEqual(report["steps"], [])  # no step ever ran
        self.assertIn("tag import for Stress01",
                      report["aborted"]["reason"])
        self.assertEqual(measure.calls, [])

    def test_repair_verification_mismatch_aborts(self):
        sim = FakeSim(stats_series=climbing_stats(2))
        gw = self._gateway()
        # the repair import "succeeds" but Stress02's tags land
        # nowhere — the post-repair export can't reach the max
        gw.lose_imported_tags_for = {"Stress02"}
        measure = make_measure([(100, 4000)])
        runner = make_runner(sim, gw, measure)
        report, ok = runner.run([6, 12])
        self.assertFalse(ok)
        self.assertEqual(report["steps"], [])
        reason = report["aborted"]["reason"]
        self.assertIn("6 enabled tag(s)", reason)   # only Stress01's
        self.assertIn("expected 12 enabled", reason)
        self.assertEqual(measure.calls, [])


# ---------------------------------------------------------------------------
# Device gating (chunk L): per-step enable/disable via the
# resources API, verified by re-reading
# ---------------------------------------------------------------------------


class TestDeviceGating(unittest.TestCase):
    def _gateway(self):
        gw = FakeGateway()
        gw.add_device("Stress01", 502, marker="ONE")
        gw.add_device("Stress02", 503, marker="TWO")
        return gw

    def _device_puts(self, gw):
        """[(name, enabled, resource)] for every device PUT, in
        call order."""
        puts = []
        for method, path, body, _params in gw.calls:
            if method == "PUT" and path == sweep._DEVICE_PATH:
                for item in body or []:
                    puts.append((item["name"], item.get("enabled"), item))
        return puts

    def test_puts_flip_only_enabled_preserving_config_and_signature(self):
        sim = FakeSim(stats_series=climbing_stats(2))
        gw = self._gateway()
        _prepopulate_tree(gw, 12)  # max tree in place: no repair
        runner = make_runner(sim, gw, make_measure([(100, 4000),
                                                    (100, 4000)]))
        _report, ok = runner.run([6, 12])
        self.assertTrue(ok)
        puts = self._device_puts(gw)
        # step 1 (6 tags = 1 device) disables Stress02; step 2
        # (12 tags = 2 devices) re-enables it. Stress01 is never
        # written — its state was already right at every step.
        self.assertEqual(
            [(name, enabled) for name, enabled, _ in puts],
            [("Stress02", False), ("Stress02", True)],
        )
        _name, _enabled, resource = puts[0]
        # the full resource went back: complete settings tree
        # untouched (marker + every section), the resource's
        # current signature carried, collection/name preserved
        self.assertEqual(resource["config"], _full_settings(503, "TWO"))
        self.assertEqual(resource["signature"], "sig-Stress02-1")
        self.assertEqual(resource["collection"], "core")

    def test_verification_mismatch_fails_step(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        _prepopulate_tree(gw, 12)
        gw.drop_device_puts_for = {"Stress02"}  # PUT "succeeds", no-op
        measure = make_measure([(100, 4000)])
        runner = make_runner(sim, gw, measure)
        report, ok = runner.run([6, 12])
        self.assertFalse(ok)
        self.assertEqual(len(report["steps"]), 1)  # sweep stopped
        row = report["steps"][0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("device gating verification failed",
                      row["failure_reason"])
        self.assertIn("Stress02", row["failure_reason"])
        self.assertEqual(measure.calls, [])  # nothing was measured

    def test_stats_reset_after_gating_verified(self):
        timeline = []
        sim = FakeSim(stats_series=climbing_stats(2))
        gw = self._gateway()
        sim.timeline = timeline
        gw.timeline = timeline
        _prepopulate_tree(gw, 12)
        runner = make_runner(sim, gw, make_measure([(100, 4000),
                                                    (100, 4000)]))
        _report, ok = runner.run([6, 12])
        self.assertTrue(ok)
        put_idx = timeline.index(("PUT", sweep._DEVICE_PATH))
        reset_idx = timeline.index(("POST", "/api/stats/reset"))
        verify_idx = max(
            i for i, entry in enumerate(timeline[:reset_idx])
            if entry == ("GET", f"{sweep._FIND_PATH}/Stress02")
        )
        # gating write -> verification re-read -> stats reset
        self.assertLess(put_idx, verify_idx)
        self.assertLess(verify_idx, reset_idx)

    def test_ascending_ladder_enables_progressively(self):
        # the default ladder's shape at a fake-friendly scale:
        # 50 devices, 50 tags each -> steps enable 2/5/10/20/50
        sim = FakeSim(stats_series=climbing_stats(5))
        gw = FakeGateway()
        gw.add_device("Stress01", 502)
        enabled_at_measure = []

        def measure(sim_url, duration, label, **kwargs):
            enabled_at_measure.append(sorted(
                name for name, dev in gw.devices.items()
                if dev.get("enabled") is not False
            ))
            return {
                "profile": {"values_per_poll_cycle": 1000,
                            "tag_group_rate_ms": 250},
                "derived": {
                    "values_read_per_sec": 4000,
                    "poll_efficiency_pct": 100,
                    "effective_update_interval_ms": 250.0,
                },
                "results": {"totals": {"errors": 0}},
                "gateway_performance": {"summary": {"ping_ms_p95": 12.5}},
            }

        runner = make_runner(sim, gw, measure, devices=50)
        report, ok = runner.run([100, 250, 500, 1000, 2500])
        self.assertTrue(ok)
        self.assertEqual(
            [len(names) for names in enabled_at_measure],
            [2, 5, 10, 20, 50],
        )
        # and the enabled sets are always the FIRST K devices
        for names, k in zip(enabled_at_measure, [2, 5, 10, 20, 50]):
            self.assertEqual(
                names, [f"Stress{i:02d}" for i in range(1, k + 1)])
        # the sim was reconfigured exactly once, to the max
        config_puts = sim.calls_to("PUT", "/api/config")
        self.assertEqual(len(config_puts), 1)
        self.assertEqual(config_puts[0][2]["total_tags"], 2500)
        self.assertEqual(report["profile"]["max_total_tags"], 2500)
        self.assertEqual(report["profile"]["per_device_tags"], 50)

    def test_zero_error_gate_still_enforced(self):
        sim = FakeSim(stats_series=[
            {"requests": 100, "errors": 3},
            {"requests": 200, "errors": 9},
        ])
        gw = self._gateway()
        _prepopulate_tree(gw, 12)
        measure = make_measure([(100, 4000)])
        runner = make_runner(sim, gw, measure)
        report, ok = runner.run([6, 12])
        self.assertFalse(ok)
        self.assertEqual(len(report["steps"]), 1)
        row = report["steps"][0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("tag/register mismatch suspected",
                      row["failure_reason"])
        self.assertEqual(measure.calls, [])  # nothing was measured
        # and the sim counters were reset before the settle samples,
        # so the errors seen were this step's alone
        sim_paths = [(c[0], c[1]) for c in sim.calls]
        self.assertLess(sim_paths.index(("POST", "/api/stats/reset")),
                        sim_paths.index(("GET", "/api/stats")))

    def test_step_row_device_count_is_the_gated_count(self):
        sim = FakeSim(stats_series=climbing_stats(2))
        gw = self._gateway()
        _prepopulate_tree(gw, 12)
        runner = make_runner(sim, gw, make_measure([(100, 4000),
                                                    (100, 4000)]))
        report, ok = runner.run([6, 12])
        self.assertTrue(ok)
        self.assertEqual(report["steps"][0]["device_count"], 1)
        self.assertEqual(report["steps"][1]["device_count"], 2)


# ---------------------------------------------------------------------------
# Prune mode (chunk K, restored by chunk M): per-step "export,
# diff, disable" prune + export-based count verification + the
# settle error gate. The 8.3 tags surface is export/import only;
# there is no delete or browse route.
# ---------------------------------------------------------------------------


class TestPruneMode(unittest.TestCase):
    def _gateway(self):
        gw = FakeGateway()
        gw.add_device("Stress01", 502)
        return gw

    def _planned_tag_paths(self, total_tags=6):
        return _planned_tag_paths(total_tags, devices=2)

    def test_stale_tags_disabled_to_exact_step_set(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        # leftovers of a previous, larger configuration: extra tags
        # in a live folder, a whole stale device folder, and one
        # stale tag that is ALREADY disabled (must be left alone)
        gw.add_stale_tags("Stress01", ["Stale_A", "Stale_B"])
        gw.add_stale_tags("StressOld", ["Legacy_1", "Legacy_2", "Legacy_3"])
        gw.add_stale_tags("Stress01", ["Old_Disabled"], enabled=False)
        restart = make_restart_runner()
        runner = make_runner(
            sim, gw, make_measure([(100, 4000)]), mode="prune",
            gateway_restart_cmd="fake-restart", restart_runner=restart,
        )
        _report, ok = runner.run([6])
        self.assertTrue(ok)
        # the prune disabled tags, so the gateway was restarted once
        # (imports alone don't stop disabled tags polling)
        self.assertEqual(restart.calls, ["fake-restart"])
        # the ENABLED tag set is now EXACTLY the step plan...
        self.assertEqual(gw.enabled_tag_paths(), self._planned_tag_paths(6))
        # ...the stale tags are still stored, just disabled...
        for folder, name in (("Stress01", "Stale_A"),
                             ("StressOld", "Legacy_2")):
            self.assertIs(gw.tag_config(folder, name)["enabled"], False)
        # ...and the already-disabled tag was not touched
        self.assertIs(
            gw.tag_config("Stress01", "Old_Disabled")["enabled"], False)
        # exactly one disable import, carrying exactly the stale
        # ENABLED tags (not Old_Disabled, not plan tags), with the
        # exported configs preserved apart from enabled=false
        disables = _import_bodies_with_disabled(gw)
        self.assertEqual(len(disables), 1)
        body, names = disables[0]
        self.assertEqual(
            names,
            {"Stale_A", "Stale_B", "Legacy_1", "Legacy_2", "Legacy_3"},
        )
        stale_a = next(
            cfg for _p, cfg in sweep.walk_export_tree(body["tags"])
            if cfg["name"] == "Stale_A"
        )
        self.assertIn("opcItemPath", stale_a)
        self.assertIs(stale_a["enabled"], False)
        # ordering: an export came first, the disable import landed
        # before the scan (and therefore before the measurement)
        sequence = [(c[0], c[1]) for c in gw.calls]
        disable_idx = next(
            i for i, c in enumerate(gw.calls)
            if c[0] == "POST" and c[1] == sweep._IMPORT_PATH
            and c[2] is body
        )
        self.assertLess(
            sequence.index(("GET", sweep._EXPORT_PATH)), disable_idx)
        self.assertLess(
            disable_idx, sequence.index(("POST", sweep._SCAN_PATH)))

    def test_ascending_step_reenables_and_disables_nothing_new(self):
        sim = FakeSim(stats_series=climbing_stats(2))
        gw = self._gateway()
        # tags that belong to the 12-tag plan only: stale (and so
        # disabled) at the 6-tag step, plan members at the 12 step
        gw.add_stale_tags("Stress01", ["Stress01_Coil_0004"])
        gw.add_stale_tags("Stress02", ["Stress02_Coil_0004"])
        measure = make_measure([(100, 4000), (100, 4000)])
        restart = make_restart_runner()
        runner = make_runner(
            sim, gw, measure, mode="prune",
            gateway_restart_cmd="fake-restart", restart_runner=restart,
        )
        _report, ok = runner.run([6, 12])
        self.assertTrue(ok)
        self.assertEqual(len(measure.calls), 2)
        # step 1's prune disabled 2 tags -> one restart; step 2's
        # prune disabled nothing -> no second restart
        self.assertEqual(restart.calls, ["fake-restart"])
        # final enabled set is exactly the larger plan: the step-2
        # import re-enabled the tags step 1 disabled
        self.assertEqual(gw.enabled_tag_paths(), self._planned_tag_paths(12))
        cfg = gw.tag_config("Stress01", "Stress01_Coil_0004")
        self.assertIsNotNone(cfg)
        self.assertIsNot(cfg.get("enabled"), False)
        # and across the whole run there was exactly ONE disable
        # import (step 1's two tags) — step 2 disabled nothing new
        disables = _import_bodies_with_disabled(gw)
        self.assertEqual(len(disables), 1)
        self.assertEqual(
            disables[0][1], {"Stress01_Coil_0004", "Stress02_Coil_0004"}
        )

    def test_step_runs_with_root_shaped_export(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        gw.export_shape = "root"  # root folder IS the payload
        gw.add_stale_tags("Stress01", ["Stale_A"])
        runner = make_runner(
            sim, gw, make_measure([(100, 4000)]), mode="prune",
            gateway_restart_cmd="fake-restart",
            restart_runner=make_restart_runner(),
        )
        _report, ok = runner.run([6])
        self.assertTrue(ok)
        self.assertEqual(gw.enabled_tag_paths(), self._planned_tag_paths(6))
        self.assertIs(gw.tag_config("Stress01", "Stale_A")["enabled"], False)

    def test_missing_root_export_is_empty_tree(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()  # no tags stored: export answers 404
        runner = make_runner(sim, gw, make_measure([(100, 4000)]),
                             mode="prune")
        _report, ok = runner.run([6])
        self.assertTrue(ok)
        exports = [c for c in gw.calls if c[1] == sweep._EXPORT_PATH]
        # prune export + verify export, both treated as usable
        self.assertGreaterEqual(len(exports), 2)
        self.assertEqual(gw.enabled_tag_paths(), self._planned_tag_paths(6))

    def test_empty_root_export_proceeds(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        gw.tag_root = {"name": sweep._TAG_ROOT, "tagType": "Folder",
                       "tags": []}
        runner = make_runner(sim, gw, make_measure([(100, 4000)]),
                             mode="prune")
        _report, ok = runner.run([6])
        self.assertTrue(ok)
        self.assertEqual(gw.enabled_tag_paths(), self._planned_tag_paths(6))

    def test_count_mismatch_fails_step_and_stops_sweep(self):
        sim = FakeSim(stats_series=climbing_stats(2))
        gw = self._gateway()
        gw.lose_imported_tags_for = {"Stress02"}  # import "succeeds"
        measure = make_measure([(100, 4000)])
        runner = make_runner(sim, gw, measure, mode="prune")
        report, ok = runner.run([6, 12])
        self.assertFalse(ok)
        self.assertEqual(len(report["steps"]), 1)  # sweep stopped
        row = report["steps"][0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("tag count mismatch", row["failure_reason"])
        self.assertIn("3 enabled tag(s)", row["failure_reason"])  # actual
        self.assertIn("expected 6", row["failure_reason"])  # expected
        self.assertEqual(measure.calls, [])

    def test_settle_errors_fail_step_with_mismatch_reason(self):
        sim = FakeSim(stats_series=[
            {"requests": 100, "errors": 3},
            {"requests": 200, "errors": 9},
        ])
        gw = self._gateway()
        measure = make_measure([(100, 4000)])
        runner = make_runner(sim, gw, measure, mode="prune")
        report, ok = runner.run([6, 12])
        self.assertFalse(ok)
        self.assertEqual(len(report["steps"]), 1)
        row = report["steps"][0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("tag/register mismatch suspected",
                      row["failure_reason"])
        self.assertIn("stale tags from a larger configuration",
                      row["failure_reason"])
        self.assertEqual(measure.calls, [])  # nothing was measured
        # and the sim counters were reset before the settle samples,
        # so the errors seen were this step's alone
        sim_paths = [(c[0], c[1]) for c in sim.calls]
        self.assertLess(sim_paths.index(("POST", "/api/stats/reset")),
                        sim_paths.index(("GET", "/api/stats")))


# ---------------------------------------------------------------------------
# Prune mode: prune-triggered gateway restart (chunk K)
# (imports update the config store but do NOT stop the gateway
# polling already-running disabled tags — observed live on Ignition
# 8.3.10; only a restart does)
# ---------------------------------------------------------------------------


class TestGatewayRestart(unittest.TestCase):
    def _gateway(self):
        gw = FakeGateway()
        gw.add_device("Stress01", 502)
        return gw

    def test_restart_once_after_prune_with_order_and_readiness(self):
        timeline = []
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        sim.timeline = timeline
        gw.timeline = timeline
        gw.add_stale_tags("Stress01", ["Stale_A", "Stale_B"])
        # readiness: connection refused, then not-yet-RUNNING, then up
        gw.ping_script = ["error", "STARTING", "RUNNING"]
        restart = make_restart_runner(timeline=timeline)
        measure = make_measure([(100, 4000)])
        runner = make_runner(
            sim, gw, measure, mode="prune",
            gateway_restart_cmd="fake-restart", restart_runner=restart,
        )
        _report, ok = runner.run([6])
        self.assertTrue(ok)
        self.assertEqual(restart.calls, ["fake-restart"])
        self.assertEqual(len(measure.calls), 1)
        # readiness really was polled through the rough patch
        pings = [c for c in gw.calls if c[1] == sweep._PING_PATH]
        self.assertEqual(len(pings), 3)

        def idx(entry, occurrence=0):
            hits = [i for i, e in enumerate(timeline) if e == entry]
            return hits[occurrence]

        disable_idx = next(
            i for i, (m, p) in enumerate(timeline)
            if (m, p) == ("POST", sweep._IMPORT_PATH)
        )
        restart_idx = idx(("RESTART", "fake-restart"))
        # prune (disable import) BEFORE the sim reconfigure — the
        # no-mismatch-window property
        self.assertLess(disable_idx, idx(("PUT", "/api/config")))
        # the restart lands after the verify export (the second
        # export of the step) and before the stats reset, and the
        # reset precedes the settle stats samples
        self.assertLess(idx(("GET", sweep._EXPORT_PATH), 1), restart_idx)
        self.assertLess(restart_idx, idx(("POST", "/api/stats/reset")))
        self.assertLess(
            idx(("POST", "/api/stats/reset")), idx(("GET", "/api/stats"))
        )

    def test_prune_without_restart_cmd_fails_loudly_no_measure(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        gw.add_stale_tags("Stress01", ["Stale_A", "Stale_B", "Stale_C"])
        restart = make_restart_runner()
        measure = make_measure([(100, 4000)])
        runner = make_runner(sim, gw, measure, mode="prune",
                             restart_runner=restart)
        report, ok = runner.run([6, 12])
        self.assertFalse(ok)
        self.assertEqual(len(report["steps"]), 1)  # sweep stopped
        row = report["steps"][0]
        self.assertEqual(row["status"], "failed")
        reason = row["failure_reason"]
        self.assertIn("disabled 3 stale tag(s)", reason)
        self.assertIn("must be restarted", reason)
        self.assertIn("GATEWAY_RESTART_CMD", reason)
        # nothing was measured, the restart was never attempted,
        # and the sim counters were never reset for a measurement
        self.assertEqual(measure.calls, [])
        self.assertEqual(restart.calls, [])
        self.assertEqual(sim.calls_to("POST", "/api/stats/reset"), [])

    def test_no_prune_no_restart_even_with_cmd(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()  # no stale tags anywhere
        restart = make_restart_runner()
        measure = make_measure([(100, 4000)])
        runner = make_runner(
            sim, gw, measure, mode="prune",
            gateway_restart_cmd="fake-restart", restart_runner=restart,
        )
        _report, ok = runner.run([6])
        self.assertTrue(ok)
        self.assertEqual(restart.calls, [])
        self.assertEqual(
            [c for c in gw.calls if c[1] == sweep._PING_PATH], []
        )
        self.assertEqual(len(measure.calls), 1)

    def test_restart_cmd_nonzero_exit_fails_step(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        gw.add_stale_tags("Stress01", ["Stale_A"])
        restart = make_restart_runner(exit_code=3)
        measure = make_measure([(100, 4000)])
        runner = make_runner(
            sim, gw, measure, mode="prune",
            gateway_restart_cmd="fake-restart", restart_runner=restart,
        )
        report, ok = runner.run([6])
        self.assertFalse(ok)
        row = report["steps"][0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("restart command failed", row["failure_reason"])
        self.assertIn("exit code 3", row["failure_reason"])
        self.assertEqual(measure.calls, [])
        # readiness was never polled after a failed restart command
        self.assertEqual(
            [c for c in gw.calls if c[1] == sweep._PING_PATH], []
        )

    def test_readiness_timeout_fails_step(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        gw.add_stale_tags("Stress01", ["Stale_A"])
        gw.ping_default = "STARTING"  # never comes back
        measure = make_measure([(100, 4000)])
        runner = make_runner(
            sim, gw, measure, mode="prune",
            gateway_restart_cmd="fake-restart",
            restart_runner=make_restart_runner(),
            restart_ready_timeout=0.6, restart_poll_interval=0.2,
        )
        report, ok = runner.run([6])
        self.assertFalse(ok)
        row = report["steps"][0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("did not become ready", row["failure_reason"])
        self.assertIn("StatusPing", row["failure_reason"])
        self.assertEqual(measure.calls, [])
        pings = [c for c in gw.calls if c[1] == sweep._PING_PATH]
        self.assertGreaterEqual(len(pings), 3)

    def test_restart_cmd_defaults_from_env(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        gw.add_stale_tags("Stress01", ["Stale_A"])
        restart = make_restart_runner()
        env = dict(AUTH_ENV, GATEWAY_RESTART_CMD="env-restart")
        runner = make_runner(
            sim, gw, make_measure([(100, 4000)]), mode="prune",
            env=env, restart_runner=restart,
        )
        _report, ok = runner.run([6])
        self.assertTrue(ok)
        self.assertEqual(restart.calls, ["env-restart"])


# ---------------------------------------------------------------------------
# Mode dispatch (chunk M): the mode selects the per-step sequence,
# the granularity rule is gate-only, and the mode is recorded in
# the profile, every step row, and both report files
# ---------------------------------------------------------------------------


class TestModeDispatch(unittest.TestCase):
    def _gateway(self):
        gw = FakeGateway()
        gw.add_device("Stress01", 502)
        return gw

    def test_validate_mode(self):
        self.assertEqual(sweep.validate_mode("gate"), "gate")
        self.assertEqual(sweep.validate_mode(" Prune "), "prune")
        for bad in ("bogus", "", None, "gating"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                sweep.validate_mode(bad)

    def test_runner_rejects_unknown_mode(self):
        with self.assertRaises(ValueError):
            make_runner(FakeSim(), FakeGateway(),
                        make_measure([]), mode="bogus")

    def test_gate_never_touches_prune_machinery(self):
        # a disabled stale tag sits in the tree (gate's setup
        # repair imports over it) and a restart command IS
        # configured: gate mode must still never disable-import,
        # ping StatusPing, or run a restart
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        gw.add_stale_tags("Stress01", ["Stale_A"], enabled=False)
        restart = make_restart_runner()
        runner = make_runner(
            sim, gw, make_measure([(100, 4000)]),
            gateway_restart_cmd="fake-restart", restart_runner=restart,
        )
        report, ok = runner.run([6])
        self.assertTrue(ok)
        self.assertEqual(restart.calls, [])
        self.assertEqual(
            [c for c in gw.calls if c[1] == sweep._PING_PATH], [])
        self.assertEqual(_import_bodies_with_disabled(gw), [])
        # the sim was configured exactly once — to the max
        self.assertEqual(len(sim.calls_to("PUT", "/api/config")), 1)
        self.assertEqual(report["profile"]["mode"], "gate")
        self.assertEqual(report["steps"][0]["mode"], "gate")

    def test_prune_reconfigures_sim_per_step(self):
        sim = FakeSim(stats_series=climbing_stats(2))
        gw = self._gateway()
        runner = make_runner(
            sim, gw, make_measure([(100, 4000), (100, 4000)]),
            mode="prune",
        )
        report, ok = runner.run([6, 12])
        self.assertTrue(ok)
        puts = sim.calls_to("PUT", "/api/config")
        self.assertEqual([c[2]["total_tags"] for c in puts], [6, 12])
        self.assertEqual(report["profile"]["mode"], "prune")
        self.assertIsNone(report["profile"]["per_device_tags"])
        self.assertIs(
            report["profile"]["gateway_restart_cmd_configured"], False)
        self.assertEqual(
            [r["mode"] for r in report["steps"]], ["prune", "prune"])
        # rows carry the full device count (no gating subset)
        self.assertEqual(
            [r["device_count"] for r in report["steps"]], [2, 2])

    def test_prune_ignores_gate_granularity(self):
        # devices=2, max 250 -> gate granularity would be 125 and
        # the 100-tag step is not a multiple; prune runs it fine
        sim = FakeSim(stats_series=climbing_stats(2))
        gw = self._gateway()
        runner = make_runner(
            sim, gw, make_measure([(100, 4000), (100, 4000)]),
            mode="prune",
        )
        report, ok = runner.run([100, 250])
        self.assertTrue(ok)
        self.assertEqual(len(report["steps"]), 2)

    def test_gate_rejects_the_ungateable_ladder(self):
        sim = FakeSim()
        gw = self._gateway()
        runner = make_runner(sim, gw, make_measure([(100, 4000)]))
        report, ok = runner.run([100, 250])
        self.assertFalse(ok)
        self.assertEqual(report["state"], "aborted")
        self.assertEqual(sim.calls, [])
        self.assertEqual(gw.calls, [])

    def test_prune_mode_recorded_in_saved_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = FakeSim(stats_series=climbing_stats(1))
            gw = FakeGateway()
            gw.add_device("Stress01", 502)
            runner = make_runner(
                sim, gw, make_measure([(100, 4000)]), mode="prune")
            report, ok = runner.run([6])
            self.assertTrue(ok)
            json_path, md_path = sweep.save_sweep(report, Path(tmp))
            saved = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["profile"]["mode"], "prune")
            self.assertEqual(saved["steps"][0]["mode"], "prune")
            md = md_path.read_text(encoding="utf-8")
            self.assertIn("**Mode: prune**", md)
            self.assertIn("true N-tag gateway", md)
            self.assertIn("| Mode | prune |", md)

    def test_gate_mode_recorded_in_saved_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = FakeSim(stats_series=climbing_stats(1))
            gw = FakeGateway()
            gw.add_device("Stress01", 502)
            runner = make_runner(sim, gw, make_measure([(100, 4000)]))
            report, ok = runner.run([6])
            self.assertTrue(ok)
            json_path, md_path = sweep.save_sweep(report, Path(tmp))
            saved = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["profile"]["mode"], "gate")
            self.assertEqual(saved["steps"][0]["mode"], "gate")
            md = md_path.read_text(encoding="utf-8")
            self.assertIn("**Mode: gate**", md)
            self.assertIn("full max tree resident", md)


# ---------------------------------------------------------------------------
# Report rescoping (chunk L): the sim reports against its MAX
# configuration; the sweep rescopes the step's report to the
# step's enabled subset
# ---------------------------------------------------------------------------


class TestRescopeReport(unittest.TestCase):
    def _report(self, vpc=2600, total_tags=1000, values=6500.0,
                coverage_reads=200):
        return {
            "profile": {
                "device_count": 50, "total_tags": total_tags,
                "tag_group_rate_ms": 250, "duration_seconds": 10.0,
                "values_per_poll_cycle": vpc,
                "target_tag_updates_per_sec": 4000.0,
            },
            "derived": {
                "values_read_per_sec": values,
                "poll_efficiency_pct": 62.5,   # max-scoped, wrong
                "effective_update_interval_ms": 400.0,
                "requests_per_tag_per_sec": 0.5,
                "device_values_per_sec_min": 0.0,   # idle devices
                "device_values_per_sec_max": 900.0,
            },
            "results": {
                "totals": {"requests": 5000, "errors": 0},
                "devices": [
                    {"name": "Stress01", "requests": 2500,
                     "values_returned": 32500},
                    {"name": "Stress02", "requests": 2500,
                     "values_returned": 32500},
                    {"name": "Stress03", "requests": 0,
                     "values_returned": 0},
                ],
                "coverage": {
                    "tags_total": total_tags,
                    "tags_read": coverage_reads,
                    "tags_never_read": total_tags - coverage_reads,
                    "coverage_pct": 20.0,
                },
            },
        }

    def _runner(self):
        runner = make_runner(FakeSim(), FakeGateway(),
                             make_measure([(100, 4000)]))
        runner._per_device_tags = 500
        return runner

    def test_rescope_to_step(self):
        report = self._runner()._rescope_report(self._report(), 500)
        profile = report["profile"]
        self.assertEqual(profile["total_tags"], 500)
        self.assertEqual(profile["device_count"], 1)
        # demand basis halved: 2600 -> 1300 values/cycle
        self.assertEqual(profile["values_per_poll_cycle"], 1300)
        derived = report["derived"]
        # efficiency recomputed on the step basis: 6500 values/s
        # against 1300 values per 250 ms cycle = 125%
        self.assertEqual(derived["poll_efficiency_pct"], 125.0)
        self.assertEqual(derived["effective_update_interval_ms"], 200.0)
        # coverage now reads against the step's 500 tags
        coverage = report["results"]["coverage"]
        self.assertEqual(coverage["tags_total"], 500)
        self.assertEqual(coverage["coverage_pct"], 40.0)
        # per-device min ignores the idle device
        self.assertEqual(derived["device_values_per_sec_min"], 3250.0)
        # scorecard was re-finalised over the rescoped figures
        self.assertEqual(report["scorecard"]["poll_efficiency_pct"], 125.0)
        self.assertEqual(report["scorecard"]["coverage_pct"], 40.0)

    def test_max_step_report_untouched(self):
        original = self._report()
        report = self._runner()._rescope_report(original, 1000)
        self.assertIs(report, original)
        self.assertEqual(report["derived"]["poll_efficiency_pct"], 62.5)

    def test_profileless_report_untouched(self):
        # the fake benchmark reports in the other tests carry no
        # sim profile total — they pass through as-is
        fake = {"profile": {"values_per_poll_cycle": 1000,
                            "tag_group_rate_ms": 250},
                "derived": {"poll_efficiency_pct": 100}}
        report = self._runner()._rescope_report(fake, 6)
        self.assertIs(report, fake)
        self.assertEqual(report["derived"]["poll_efficiency_pct"], 100)




# ---------------------------------------------------------------------------
# Sweep files + /api/reports compatibility
# ---------------------------------------------------------------------------


class TestSweepFiles(unittest.TestCase):
    def _run_one_step_sweep(self, tmp: Path):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = FakeGateway()
        gw.add_device("Stress01", 502)
        runner = make_runner(sim, gw, make_measure([(100, 4000)]))
        report, ok = runner.run([6])
        self.assertTrue(ok)
        json_path, md_path = sweep.save_sweep(report, tmp)
        return report, json_path, md_path

    def test_save_and_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            report, json_path, md_path = self._run_one_step_sweep(Path(tmp))
            self.assertTrue(json_path.name.startswith("sweep-"))
            self.assertTrue(json_path.exists() and md_path.exists())
            saved = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["kind"], "capacity-sweep")
            md = md_path.read_text(encoding="utf-8")
            self.assertIn("Max sustainable", md)
            self.assertIn("4,000", md)
            self.assertIn("Leave-state", md)
            self.assertEqual(
                sweep.sweep_stem(report), json_path.stem
            )

    def test_sweep_file_does_not_break_reports_listing(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        reports_dir = Path(tmp.name)
        self._run_one_step_sweep(reports_dir)
        # a normal benchmark report next to the sweep file
        bench = {
            "report_version": 1, "label": "bench-run",
            "generated_at": "2026-12-08T10:00:00+00:00",
            "profile": {"duration_seconds": 10},
            "simulator_host": {}, "gateway": {"label": "IPC A"},
            "results": {"totals": {"requests": 5}},
            "derived": {"values_read_per_sec": 42.0},
            "definitions": {},
        }
        (reports_dir / "20261208T100000Z-bench-run.json").write_text(
            json.dumps(bench), encoding="utf-8"
        )
        loop_thread = LoopThread().start()
        self.addCleanup(loop_thread.stop)
        cfg = Config(device_count=1, total_tags=6, base_port=5599,
                     web_port=18082)
        httpd = make_server(Simulator(cfg), ("127.0.0.1", 0),
                            loop_runner=loop_thread, reports_dir=reports_dir)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        import urllib.request
        with urllib.request.urlopen(base + "/api/reports", timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            listing = json.loads(resp.read())
        by_label = {r["label"]: r for r in listing["reports"]}
        # the benchmark report still summarises properly...
        self.assertEqual(by_label["bench-run"]["values_read_per_sec"], 42.0)
        # ...and the sweep file is listed (with nulls) instead of 500ing
        self.assertIn("test", by_label)
        self.assertIsNone(by_label["test"]["values_read_per_sec"])


# ---------------------------------------------------------------------------
# Chunk J hooks: stop_event + progress callback
# ---------------------------------------------------------------------------


class TestHooks(unittest.TestCase):
    def _gateway(self):
        gw = FakeGateway()
        gw.add_device("Stress01", 502)
        return gw

    def test_progress_sequence_and_completed_state(self):
        sim = FakeSim(stats_series=climbing_stats(2))
        gw = self._gateway()
        measure = make_measure([(100, 4000), (99, 3960)])
        snapshots = []
        runner = make_runner(sim, gw, measure, progress=snapshots.append)
        report, ok = runner.run([6, 12])
        self.assertTrue(ok)
        self.assertEqual(report["state"], "completed")
        self.assertEqual(
            [s["event"] for s in snapshots],
            ["started", "step_started", "step_completed",
             "step_started", "step_completed", "finished"],
        )
        started = snapshots[0]
        self.assertEqual(started["steps_planned"], [6, 12])
        self.assertEqual(started["config"]["devices"], 2)
        step_done = snapshots[2]
        self.assertEqual(step_done["index"], 0)
        self.assertEqual(step_done["step"]["total_tags"], 6)
        self.assertEqual(step_done["step"]["status"], "measured")
        finished = snapshots[-1]
        self.assertEqual(finished["state"], "completed")
        self.assertEqual(
            finished["headline"]["max_sustainable_values_per_sec"], 4000
        )

    def test_stop_between_steps(self):
        sim = FakeSim(stats_series=climbing_stats(3))
        gw = self._gateway()
        measure = make_measure([(100, 4000), (99, 3960), (98, 3920)])
        stop_event = threading.Event()

        def stop_after_first(snapshot):
            if snapshot["event"] == "step_completed":
                stop_event.set()

        runner = make_runner(
            sim, gw, measure, devices=3,
            stop_event=stop_event, progress=stop_after_first,
        )
        report, ok = runner.run([6, 12, 18])
        self.assertFalse(ok)
        self.assertEqual(report["state"], "stopped")
        # the second step never started: one config PUT, one measure
        self.assertEqual(len(measure.calls), 1)
        self.assertEqual(len(sim.calls_to("PUT", "/api/config")), 1)
        self.assertEqual(
            [r["total_tags"] for r in report["steps"]], [6]
        )
        self.assertIn("stopped", report["leave_state"])
        # the headline is still computed from the completed step
        self.assertEqual(
            report["headline"]["max_sustainable_values_per_sec"], 4000
        )

    def test_stop_during_settle(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        measure = make_measure([(100, 4000)])
        stop_event = threading.Event()

        def setting_sleep(_seconds):
            stop_event.set()

        runner = make_runner(
            sim, gw, measure,
            stop_event=stop_event, sleep=setting_sleep,
        )
        report, ok = runner.run([6])
        self.assertFalse(ok)
        self.assertEqual(report["state"], "stopped")
        # stopped mid-setup: the step was never measured or recorded
        self.assertEqual(len(measure.calls), 0)
        self.assertEqual(report["steps"], [])
        self.assertIn("stopped during setup", report["leave_state"])

    def test_state_aborted_on_trial_guard(self):
        sim = FakeSim()
        gw = FakeGateway(trial_seconds=100)
        gw.add_device("Stress01", 502)
        runner = make_runner(sim, gw, make_measure([(100, 4000)]))
        report, ok = runner.run([6])
        self.assertFalse(ok)
        self.assertEqual(report["state"], "aborted")
        self.assertIn("trial guard", report["aborted"]["reason"])

    def test_broken_progress_observer_never_breaks_the_sweep(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        measure = make_measure([(100, 4000)])

        def bad_progress(_snapshot):
            raise RuntimeError("observer exploded")

        runner = make_runner(sim, gw, measure, progress=bad_progress)
        report, ok = runner.run([6])
        self.assertTrue(ok)
        self.assertEqual(report["state"], "completed")
        self.assertEqual(len(measure.calls), 1)


class FlakyClient:
    """Wraps a fake client; raises scripted exceptions for the
    first calls matching (method, path), then delegates. Script:
    ``{(method, path): [exception-or-None, ...]}`` — entries are
    consumed one per matching call, None means "delegate this
    one". Every raised exception is recorded in ``raised``."""

    def __init__(self, inner, script):
        self.inner = inner
        self.script = {key: list(value) for key, value in script.items()}
        self.raised = []

    def request(self, method, path, body=None, params=None):
        queue = self.script.get((method, path))
        if queue:
            exc = queue.pop(0)
            if exc is not None:
                self.raised.append(exc)
                raise exc
        return self.inner.request(method, path, body=body, params=params)

    def get(self, path, params=None):
        return self.request("GET", path, params=params)

    def post(self, path, body=None, params=None):
        return self.request("POST", path, body=body, params=params)

    def put(self, path, body=None, params=None):
        return self.request("PUT", path, body=body, params=params)


# ---------------------------------------------------------------------------
# Transport hardening (chunk N): a gateway mid-restart resets
# connections as a matter of course, and the exception that
# surfaces is often http.client.RemoteDisconnected — a
# ConnectionResetError, NOT a URLError. The Dec 8 prune-mode
# smoke run died with exactly that escaping every handler: the
# sweep aborted with a bare "Connection reset by peer", state
# "failed", and no step rows, after an otherwise perfect prune +
# restart. These tests pin the hardened behaviour.
# ---------------------------------------------------------------------------


class TestTransportHardening(unittest.TestCase):
    def _gateway(self):
        gw = FakeGateway()
        gw.add_device("Stress01", 502)
        return gw

    def test_readiness_retries_remote_disconnected_then_running(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        gw.add_stale_tags("Stress01", ["Stale_A"])
        flaky = FlakyClient(gw, {
            ("GET", sweep._PING_PATH): [
                http.client.RemoteDisconnected(
                    "Remote end closed connection without response"),
                ConnectionResetError(54, "Connection reset by peer"),
                None,  # delegate -> RUNNING
            ],
        })
        restart = make_restart_runner()
        measure = make_measure([(100, 4000)])
        runner = make_runner(
            sim, flaky, measure, mode="prune",
            gateway_restart_cmd="fake-restart", restart_runner=restart,
        )
        report, ok = runner.run([6])
        self.assertTrue(ok)
        self.assertEqual(restart.calls, ["fake-restart"])
        self.assertEqual(len(flaky.raised), 2)
        self.assertEqual(len(measure.calls), 1)
        self.assertEqual(report["steps"][0]["status"], "measured")

    def test_readiness_only_resets_fails_step_with_transport_reason(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        gw.add_stale_tags("Stress01", ["Stale_A"])
        flaky = FlakyClient(gw, {
            ("GET", sweep._PING_PATH): [
                http.client.RemoteDisconnected("reset") for _ in range(20)
            ],
        })
        measure = make_measure([(100, 4000)])
        runner = make_runner(
            sim, flaky, measure, mode="prune",
            gateway_restart_cmd="fake-restart",
            restart_runner=make_restart_runner(),
            restart_ready_timeout=0.6, restart_poll_interval=0.2,
        )
        report, ok = runner.run([6])
        self.assertFalse(ok)
        # a recorded failed step, NOT a bare fatal abort
        self.assertIsNone(report["aborted"])
        self.assertEqual(len(report["steps"]), 1)
        row = report["steps"][0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("connection reset", row["failure_reason"])
        self.assertIn("readiness wait", row["failure_reason"])
        self.assertEqual(measure.calls, [])

    def test_scan_trigger_reset_retried_then_step_proceeds(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()  # no stale tags -> no restart involved
        flaky = FlakyClient(gw, {
            ("POST", sweep._SCAN_PATH): [
                ConnectionResetError(54, "Connection reset by peer"),
            ],
        })
        measure = make_measure([(100, 4000)])
        runner = make_runner(sim, flaky, measure, mode="prune")
        report, ok = runner.run([6])
        self.assertTrue(ok)
        self.assertEqual(len(flaky.raised), 1)
        self.assertEqual(len(measure.calls), 1)
        self.assertEqual(report["steps"][0]["status"], "measured")

    def test_scan_trigger_reset_beyond_budget_fails_step(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        flaky = FlakyClient(gw, {
            ("POST", sweep._SCAN_PATH): [
                ConnectionResetError(54, "Connection reset by peer")
                for _ in range(10)
            ],
        })
        measure = make_measure([(100, 4000)])
        runner = make_runner(sim, flaky, measure, mode="prune")
        report, ok = runner.run([6])
        self.assertFalse(ok)
        self.assertIsNone(report["aborted"])
        self.assertEqual(len(report["steps"]), 1)
        row = report["steps"][0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("connection reset", row["failure_reason"])
        self.assertIn("scan trigger", row["failure_reason"])
        # the bounded retry spent exactly its budget, no more
        self.assertEqual(len(flaky.raised), sweep.TRANSPORT_RETRY_ATTEMPTS)
        self.assertEqual(measure.calls, [])

    def test_trial_guard_reset_is_a_failed_step_not_an_abort(self):
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        flaky = FlakyClient(gw, {
            ("GET", sweep._TRIAL_PATH): [
                http.client.RemoteDisconnected("reset") for _ in range(10)
            ],
        })
        measure = make_measure([(100, 4000)])
        runner = make_runner(sim, flaky, measure, mode="prune")
        report, ok = runner.run([6, 12])
        self.assertFalse(ok)
        # the sweep-level error stays clean: a failed STEP row
        # carries the outcome, not the bare "failed" abort
        self.assertIsNone(report["aborted"])
        self.assertEqual(len(report["steps"]), 1)
        row = report["steps"][0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("connection reset", row["failure_reason"])
        self.assertIn("trial guard", row["failure_reason"])
        self.assertEqual(len(flaky.raised), sweep.TRANSPORT_RETRY_ATTEMPTS)
        # the step failed before anything was changed on the sim
        self.assertEqual(sim.calls_to("PUT", "/api/config"), [])
        self.assertEqual(measure.calls, [])

    def test_transport_error_mid_step_becomes_failed_row(self):
        # The prune's export GET is not one of the bounded-retry
        # calls: the step-level conversion must catch the raw
        # transport error and record the step as failed.
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        gw.add_stale_tags("Stress01", ["Stale_A"])
        flaky = FlakyClient(gw, {
            ("GET", sweep._EXPORT_PATH): [
                ConnectionResetError(54, "Connection reset by peer"),
            ],
        })
        measure = make_measure([(100, 4000)])
        runner = make_runner(
            sim, flaky, measure, mode="prune",
            gateway_restart_cmd="fake-restart",
            restart_runner=make_restart_runner(),
        )
        report, ok = runner.run([6])
        self.assertFalse(ok)
        self.assertIsNone(report["aborted"])
        self.assertEqual(len(report["steps"]), 1)
        row = report["steps"][0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("connection reset", row["failure_reason"])
        self.assertIn("step's execution", row["failure_reason"])
        self.assertEqual(measure.calls, [])

    def test_converted_transport_error_mid_step_becomes_failed_row(self):
        # What the REAL HttpClient raises after conversion is a
        # TransportError — a SweepError subclass. The conversion
        # clause must win over the generic fatal-abort clause, or
        # the live bug returns through the front door.
        sim = FakeSim(stats_series=climbing_stats(1))
        gw = self._gateway()
        gw.add_stale_tags("Stress01", ["Stale_A"])
        converted = sweep.TransportError(
            "cannot reach http://gw:8088: ConnectionResetError: "
            "[Errno 54] Connection reset by peer"
        )
        converted.__cause__ = ConnectionResetError(
            54, "Connection reset by peer")
        flaky = FlakyClient(gw, {
            ("GET", sweep._EXPORT_PATH): [converted],
        })
        measure = make_measure([(100, 4000)])
        runner = make_runner(
            sim, flaky, measure, mode="prune",
            gateway_restart_cmd="fake-restart",
            restart_runner=make_restart_runner(),
        )
        report, ok = runner.run([6])
        self.assertFalse(ok)
        self.assertIsNone(report["aborted"])
        self.assertEqual(len(report["steps"]), 1)
        row = report["steps"][0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("connection reset", row["failure_reason"])
        self.assertEqual(measure.calls, [])


class _ScriptedOpener:
    """A urllib opener stand-in: open() raises the scripted
    exception, or returns the scripted response object."""

    def __init__(self, outcome):
        self.outcome = outcome

    def open(self, req, timeout=None):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class _FakeHttpResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestHttpClientTransport(unittest.TestCase):
    def test_remote_disconnected_becomes_transport_error(self):
        client = sweep.HttpClient(
            "http://gw:8088",
            opener=_ScriptedOpener(
                http.client.RemoteDisconnected("closed")),
        )
        with self.assertRaises(sweep.TransportError) as ctx:
            client.get("/StatusPing")
        # still a SweepError for existing handlers, with the raw
        # exception chained for the label/diagnostics
        self.assertIsInstance(ctx.exception, sweep.SweepError)
        self.assertIsInstance(ctx.exception.__cause__,
                              http.client.RemoteDisconnected)

    def test_url_error_becomes_transport_error(self):
        client = sweep.HttpClient(
            "http://gw:8088",
            opener=_ScriptedOpener(
                urllib.error.URLError("connection refused")),
        )
        with self.assertRaises(sweep.TransportError) as ctx:
            client.get("/StatusPing")
        self.assertIsInstance(ctx.exception.__cause__,
                              urllib.error.URLError)

    def test_timeout_becomes_transport_error(self):
        client = sweep.HttpClient(
            "http://gw:8088",
            opener=_ScriptedOpener(TimeoutError("timed out")),
        )
        with self.assertRaises(sweep.TransportError):
            client.get("/StatusPing")

    def test_http_error_status_still_returned_not_raised(self):
        err = urllib.error.HTTPError(
            "http://gw:8088/x", 503, "unavailable", {},
            io.BytesIO(b'{"state": "STARTING"}'),
        )
        client = sweep.HttpClient(
            "http://gw:8088", opener=_ScriptedOpener(err))
        status, data = client.get("/x")
        self.assertEqual(status, 503)
        self.assertEqual(data, {"state": "STARTING"})

    def test_successful_response_unchanged(self):
        client = sweep.HttpClient(
            "http://gw:8088",
            opener=_ScriptedOpener(
                _FakeHttpResponse(200, b'{"state": "RUNNING"}')),
        )
        status, data = client.get("/StatusPing")
        self.assertEqual(status, 200)
        self.assertEqual(data, {"state": "RUNNING"})


if __name__ == "__main__":
    unittest.main()
