"""Tests for the benchmark report model, markdown rendering, the
web report/reset endpoints, and the benchmark CLI compare mode."""
import asyncio
import io
import json
import socket
import struct
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from modbus_stress import benchmark
from modbus_stress.app import LoopThread
from modbus_stress.config import Config
from modbus_stress.plan import build_plan
from modbus_stress.report import build_report, render_markdown
from modbus_stress.server import Simulator
from modbus_stress.web import make_server


def _fabricated_sim():
    """One device, one full tag cycle (6 tags), fabricated traffic.

    40 successful FC3 reads returning 8 values each (320 values) plus
    4 error reads = 44 requests. Over a 10 s window that is exactly
    one full poll cycle (8 values) per 250 ms tag-group interval.
    """
    cfg = Config(
        device_count=1, total_tags=6, base_port=15090,
        host="127.0.0.1", tag_group="Stress_250ms",
    )
    sim = Simulator(cfg)
    sim.plan = build_plan(cfg)
    dev = sim.stats.get(sim.plan[0].name)
    for _ in range(40):
        dev.record(3, False, "192.0.2.1", duration_ms=1.0, values_returned=8)
    for _ in range(4):
        dev.record(3, False, "192.0.2.1", error=True, duration_ms=0.5)
    dev.record(16, True, "192.0.2.1", duration_ms=2.0, values_written=4)
    return sim


class TestReportMath(unittest.TestCase):
    def setUp(self):
        self.report = build_report(
            _fabricated_sim(), 10.0, "ipc-a", {"label": "IPC A", "version": "8.3.10"}
        )

    def test_profile(self):
        profile = self.report["profile"]
        self.assertEqual(profile["device_count"], 1)
        self.assertEqual(profile["total_tags"], 6)
        self.assertEqual(profile["tag_group"], "Stress_250ms")
        self.assertEqual(profile["tag_group_rate_ms"], 250)
        self.assertEqual(profile["duration_seconds"], 10.0)
        # 6 tags * 1000 / 250 ms
        self.assertEqual(profile["target_tag_updates_per_sec"], 24.0)
        # one cycle: 1 + 2 + 2 + 1 + 1 + 1 registers/bits
        self.assertEqual(profile["values_per_poll_cycle"], 8)

    def test_derived(self):
        derived = self.report["derived"]
        totals = self.report["results"]["totals"]
        self.assertEqual(totals["requests"], 45)
        self.assertEqual(totals["values_returned"], 320)
        self.assertEqual(totals["values_written"], 4)
        self.assertEqual(derived["values_read_per_sec"], 32.0)
        # 32 values/s * 0.25 s / 8 values per cycle = 100%
        self.assertEqual(derived["poll_efficiency_pct"], 100.0)
        self.assertEqual(derived["error_rate_pct"], round(4 / 45 * 100, 3))
        self.assertEqual(derived["requests_per_tag_per_sec"], round(4.5 / 6, 4))
        self.assertEqual(derived["avg_requests_per_sec"], 4.5)

    def test_structure(self):
        self.assertEqual(self.report["report_version"], 1)
        self.assertEqual(self.report["label"], "ipc-a")
        self.assertEqual(self.report["gateway"], {"label": "IPC A", "version": "8.3.10"})
        self.assertIn("hostname", self.report["simulator_host"])
        self.assertIn("cpu_count", self.report["simulator_host"])
        self.assertIn("poll_efficiency_pct", self.report["definitions"])
        self.assertIn("values_read_per_sec", self.report["definitions"])

    def test_zero_duration_is_safe(self):
        report = build_report(_fabricated_sim(), 0.0, "x", {})
        self.assertEqual(report["derived"]["values_read_per_sec"], 0.0)
        self.assertEqual(report["derived"]["poll_efficiency_pct"], 0.0)


class TestMarkdown(unittest.TestCase):
    def test_headline_numbers_present(self):
        report = build_report(_fabricated_sim(), 10.0, "ipc-a", {"label": "IPC A"})
        md = render_markdown(report)
        self.assertIn("# Modbus Stress Benchmark — ipc-a", md)
        self.assertIn("100.00%", md)          # poll efficiency
        self.assertIn("32.00", md)            # values read/s
        self.assertIn("| Total requests | 45 |", md)
        self.assertIn("Stress01", md)         # per-device table
        self.assertIn("IPC A", md)


def _raw_request(port: int, pdu: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(struct.pack(">HHHB", 1, 0, len(pdu) + 1, 1) + pdu)
        header = sock.recv(7)
        _tid, _proto, length, _unit = struct.unpack(">HHHB", header)
        body = b""
        while len(body) < length - 1:
            body += sock.recv(length - 1 - len(body))
        return body


def _http(base, method, path):
    req = urllib.request.Request(base + path, method=method)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, resp.headers, resp.read()


class TestWebReportEndpoints(unittest.TestCase):
    BASE_PORT = 15190

    @classmethod
    def setUpClass(cls):
        cls.loop_thread = LoopThread().start()
        cfg = Config(
            device_count=1, total_tags=20, base_port=cls.BASE_PORT,
            host="127.0.0.1", web_port=18080, value_update_ms=50,
        )
        cls.sim = Simulator(cfg)
        cls.httpd = make_server(cls.sim, ("127.0.0.1", 0), loop_runner=cls.loop_thread)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.loop_thread.run(cls.sim.start(), timeout=10)

    @classmethod
    def tearDownClass(cls):
        try:
            if cls.sim.running:
                cls.loop_thread.run(cls.sim.stop(), timeout=10)
        finally:
            cls.httpd.shutdown()
            cls.httpd.server_close()
            cls.thread.join(timeout=10)
            cls.loop_thread.stop()

    def test_reset_report_flow(self):
        # traffic -> counters nonzero, incl. values + latency
        _raw_request(self.BASE_PORT, bytes([3]) + struct.pack(">HH", 0, 4))
        _raw_request(self.BASE_PORT, bytes([6]) + struct.pack(">HH", 0, 7))
        _status, _h, body = _http(self.base, "GET", "/api/stats")
        stats = json.loads(body)
        self.assertGreaterEqual(stats["totals"]["requests"], 2)
        self.assertGreater(stats["totals"]["values_returned"], 0)
        self.assertGreater(stats["totals"]["values_written"], 0)
        self.assertGreater(stats["totals"]["latency_ms"]["max"], 0.0)

        # reset zeroes everything without a restart
        status, _h, body = _http(self.base, "POST", "/api/stats/reset")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["running"])
        _s, _h, body = _http(self.base, "GET", "/api/stats")
        stats = json.loads(body)
        self.assertEqual(stats["totals"]["requests"], 0)
        self.assertEqual(stats["totals"]["values_returned"], 0)
        self.assertEqual(stats["totals"]["latency_ms"]["max"], 0.0)
        self.assertTrue(self.sim.running)

        # fresh traffic, then the report reflects only the new window
        _raw_request(self.BASE_PORT, bytes([3]) + struct.pack(">HH", 0, 2))
        status, _h, body = _http(
            self.base, "GET",
            "/api/report?label=mini&gateway_label=MiniGW&gateway_version=8.3.10",
        )
        self.assertEqual(status, 200)
        report = json.loads(body)
        self.assertEqual(report["label"], "mini")
        self.assertEqual(report["gateway"]["label"], "MiniGW")
        self.assertEqual(report["gateway"]["version"], "8.3.10")
        self.assertIn("profile", report)
        self.assertIn("results", report)
        self.assertIn("derived", report)
        self.assertGreater(report["profile"]["duration_seconds"], 0.0)
        self.assertEqual(report["results"]["totals"]["requests"], 1)
        self.assertEqual(report["results"]["totals"]["values_returned"], 2)

        # markdown flavor
        status, headers, body = _http(self.base, "GET", "/api/report.md?label=mini")
        self.assertEqual(status, 200)
        self.assertIn("report.md", headers.get("Content-Disposition"))
        self.assertIn("# Modbus Stress Benchmark — mini", body.decode("utf-8"))

        # wrong method on reset is a 405
        req = urllib.request.Request(self.base + "/api/stats/reset", method="GET")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(ctx.exception.code, 405)


def _report_dict(label, total_tags=100, duration=60.0, tag_group="Stress_250ms"):
    return {
        "report_version": 1,
        "label": label,
        "gateway": {"label": label.upper(), "version": "8.3.10"},
        "profile": {
            "device_count": 2, "total_tags": total_tags, "base_port": 502,
            "tag_group": tag_group, "duration_seconds": duration,
        },
        "results": {"totals": {
            "requests": 1000, "reads": 990, "writes": 10, "errors": 1,
            "values_returned": 5000, "values_written": 10,
            "latency_ms": {"avg": 0.1, "p95": 0.3, "max": 1.0},
        }},
        "derived": {
            "avg_requests_per_sec": 16.67, "values_read_per_sec": 83.33,
            "poll_efficiency_pct": 50.0, "error_rate_pct": 0.1,
            "requests_per_tag_per_sec": 0.1667,
        },
    }


class TestBenchmarkCompare(unittest.TestCase):
    def _write(self, directory, name, data):
        path = Path(directory) / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def _compare(self, a, b):
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            pa = self._write(tmp, "a.json", a)
            pb = self._write(tmp, "b.json", b)
            with redirect_stdout(buf):
                rc = benchmark.compare_reports(pa, pb)
        return rc, buf.getvalue()

    def test_matching_profiles_no_warning(self):
        rc, out = self._compare(_report_dict("a"), _report_dict("b"))
        self.assertEqual(rc, 0)
        self.assertNotIn("WARNING", out)
        self.assertIn("apples-to-apples", out)
        self.assertIn("Poll efficiency %", out)

    def test_differing_profiles_warn_loudly(self):
        rc, out = self._compare(
            _report_dict("a"), _report_dict("b", total_tags=200)
        )
        self.assertEqual(rc, 0)
        self.assertIn("WARNING", out)
        self.assertIn("NOT APPLES-TO-APPLES", out)
        self.assertIn("total_tags", out)

    def test_duration_within_tolerance_still_matches(self):
        rc, out = self._compare(
            _report_dict("a", duration=60.0), _report_dict("b", duration=60.4)
        )
        self.assertEqual(rc, 0)
        self.assertNotIn("WARNING", out)

    def test_duration_mismatch_warns(self):
        _rc, out = self._compare(
            _report_dict("a", duration=60.0), _report_dict("b", duration=30.0)
        )
        self.assertIn("WARNING", out)


if __name__ == "__main__":
    unittest.main()
