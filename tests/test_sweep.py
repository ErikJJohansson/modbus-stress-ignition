"""Tests for the capacity sweep (modbus_stress.sweep) — chunk I
originally, reworked for chunk L's device gating (which replaced
the chunk I/K per-step tag prune + gateway restart).

All network is faked: FakeSim and FakeGateway implement the same
request() interface as sweep.HttpClient and record every call, so
tests can assert exactly what the sweep would have written. The
measurement step is a scripted fake benchmark.measure. Stdlib
unittest only — nothing here touches a real gateway or simulator.
"""
import copy
import io
import json
import tempfile
import threading
import unittest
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


if __name__ == "__main__":
    unittest.main()
