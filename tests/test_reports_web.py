"""Tests for chunk F: benchmark reports served by the web server.

Covers the stored-report endpoints (GET /api/reports list, GET one
JSON / Markdown, POST upload), report-id traversal rejection, the
shared filename scheme in report.report_stem, and the dashboard's
Reports section. Real HTTP server on an ephemeral port, temp reports
dir, stdlib unittest + urllib only — same style as test_web.py.
"""
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from modbus_stress.app import LoopThread
from modbus_stress.config import Config
from modbus_stress.plan import build_plan
from modbus_stress.report import build_report, render_markdown, report_stem, slugify_label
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
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def _fabricated_report(label, generated_at, gateway=None):
    """A real build_report dict (45 requests, 100% efficiency over 10 s)
    with a pinned generated_at so filenames/ordering are deterministic."""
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
    report = build_report(sim, 10.0, label, gateway or {"label": "IPC A"})
    report["generated_at"] = generated_at
    return report


class TestReportStem(unittest.TestCase):
    def test_stem_scheme(self):
        report = _fabricated_report("Mini Gateway 250k!", "2026-12-08T12:44:27+00:00")
        self.assertEqual(report_stem(report), "20261208T124427Z-Mini-Gateway-250k")

    def test_slug(self):
        self.assertEqual(slugify_label("ipc a/b"), "ipc-a-b")
        self.assertEqual(slugify_label(""), "run")
        self.assertEqual(slugify_label("250k"), "250k")


class StoredReportsApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.reports_dir = Path(cls.tmp.name)

        cls.report_a = _fabricated_report("older-run", "2026-12-08T10:00:00+00:00")
        cls.id_a = report_stem(cls.report_a)
        (cls.reports_dir / f"{cls.id_a}.json").write_text(
            json.dumps(cls.report_a, indent=2), encoding="utf-8"
        )
        (cls.reports_dir / f"{cls.id_a}.md").write_text(
            render_markdown(cls.report_a), encoding="utf-8"
        )
        # Newer report WITHOUT its .md half: the server must render it
        # on the fly from the JSON.
        cls.report_b = _fabricated_report("newer-run", "2026-12-08T11:00:00+00:00")
        cls.id_b = report_stem(cls.report_b)
        (cls.reports_dir / f"{cls.id_b}.json").write_text(
            json.dumps(cls.report_b, indent=2), encoding="utf-8"
        )
        # Malformed neighbours must be skipped, never a 500.
        (cls.reports_dir / "broken.json").write_text("{not json", encoding="utf-8")
        (cls.reports_dir / "alist.json").write_text("[1, 2, 3]", encoding="utf-8")

        cls.loop_thread = LoopThread().start()
        cfg = Config(device_count=1, total_tags=6, base_port=5599, web_port=18081)
        cls.sim = Simulator(cfg)
        cls.httpd = make_server(
            cls.sim, ("127.0.0.1", 0),
            loop_runner=cls.loop_thread, reports_dir=cls.reports_dir,
        )
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=10)
        cls.loop_thread.stop()
        cls.tmp.cleanup()

    # 01 -----------------------------------------------------------------
    def test_01_list_skips_malformed_and_sorts_newest_first(self):
        status, _, body = _request(self.base, "GET", "/api/reports")
        self.assertEqual(status, 200)
        reports = json.loads(body)["reports"]
        self.assertEqual([r["id"] for r in reports], [self.id_b, self.id_a])
        top = reports[0]
        self.assertEqual(top["label"], "newer-run")
        self.assertEqual(top["generated_at"], "2026-12-08T11:00:00+00:00")
        self.assertEqual(top["duration_s"], 10.0)
        self.assertEqual(top["total_requests"], 45)
        self.assertEqual(top["avg_requests_per_sec"], 4.5)
        self.assertEqual(top["values_read_per_sec"], 32.0)
        self.assertEqual(top["poll_efficiency_pct"], 100.0)
        self.assertEqual(top["error_rate_pct"], round(4 / 45 * 100, 3))
        self.assertEqual(top["gateway"], {"label": "IPC A"})

    # 02 -----------------------------------------------------------------
    def test_02_get_report_json(self):
        status, headers, body = _request(self.base, "GET", f"/api/reports/{self.id_a}")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers.get("Content-Type"))
        data = json.loads(body)
        self.assertEqual(data["label"], "older-run")
        self.assertEqual(data["profile"]["total_tags"], 6)
        self.assertIn("definitions", data)

    # 03 -----------------------------------------------------------------
    def test_03_get_report_markdown(self):
        status, headers, body = _request(self.base, "GET", f"/api/reports/{self.id_a}.md")
        self.assertEqual(status, 200)
        self.assertIn("text/markdown", headers.get("Content-Type"))
        self.assertIn(b"# Modbus Stress Benchmark", body)
        self.assertIn(b"older-run", body)
        # .md half missing on disk -> rendered from the JSON on the fly
        status, _, body = _request(self.base, "GET", f"/api/reports/{self.id_b}.md")
        self.assertEqual(status, 200)
        self.assertIn(b"newer-run", body)

    # 04 -----------------------------------------------------------------
    def test_04_unknown_and_traversal_ids_rejected(self):
        for path in (
            "/api/reports/no-such-report",
            "/api/reports/no-such-report.md",
            "/api/reports/%2e%2e%2fsecret",
            "/api/reports/..%2f..%2fetc%2fpasswd",
            "/api/reports/a/b",
            "/api/reports/..",
        ):
            status, _, body = _request(self.base, "GET", path)
            self.assertEqual(status, 404, path)
            self.assertIn("error", json.loads(body), path)

    # 05 -----------------------------------------------------------------
    def test_05_upload_round_trip(self):
        report = _fabricated_report("uploaded-run", "2026-12-08T12:00:00+00:00")
        expected_id = report_stem(report)
        status, _, body = _request(self.base, "POST", "/api/reports", report)
        self.assertEqual(status, 201)
        summary = json.loads(body)
        self.assertEqual(summary["id"], expected_id)
        self.assertEqual(summary["label"], "uploaded-run")
        # files landed on disk as a pair
        self.assertTrue((self.reports_dir / f"{expected_id}.json").exists())
        self.assertTrue((self.reports_dir / f"{expected_id}.md").exists())
        # ... and the list + detail endpoints see it (newest first)
        status, _, body = _request(self.base, "GET", "/api/reports")
        ids = [r["id"] for r in json.loads(body)["reports"]]
        self.assertEqual(ids[0], expected_id)
        status, _, body = _request(self.base, "GET", f"/api/reports/{expected_id}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["label"], "uploaded-run")
        status, _, body = _request(self.base, "GET", f"/api/reports/{expected_id}.md")
        self.assertEqual(status, 200)
        self.assertIn(b"uploaded-run", body)

    # 06 -----------------------------------------------------------------
    def test_06_upload_invalid_bodies_400(self):
        status, _, body = _request(self.base, "POST", "/api/reports", {"label": "x"})
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))
        status, _, body = _request(
            self.base, "POST", "/api/reports", raw=b"{not json"
        )
        self.assertEqual(status, 400)
        status, _, body = _request(self.base, "POST", "/api/reports", [1, 2])
        self.assertEqual(status, 400)

    # 07 -----------------------------------------------------------------
    def test_07_wrong_methods_405(self):
        status, _, _ = _request(self.base, "DELETE", "/api/reports")
        self.assertEqual(status, 405)
        status, _, _ = _request(
            self.base, "POST", f"/api/reports/{self.id_a}", {}
        )
        self.assertEqual(status, 405)

    # 08 -----------------------------------------------------------------
    def test_08_dashboard_has_reports_section(self):
        status, _, body = _request(self.base, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Benchmark reports", body)
        self.assertIn(b"/api/reports", body)
        self.assertIn(b"reportrows", body)

    # 09 -----------------------------------------------------------------
    def test_09_delete_report_pair(self):
        report = _fabricated_report("delete-me", "2026-12-08T13:00:00+00:00")
        rid = report_stem(report)
        (self.reports_dir / f"{rid}.json").write_text(
            json.dumps(report, indent=2), encoding="utf-8"
        )
        (self.reports_dir / f"{rid}.md").write_text(
            render_markdown(report), encoding="utf-8"
        )
        status, _, body = _request(self.base, "DELETE", f"/api/reports/{rid}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"deleted": rid})
        # both halves are gone ...
        self.assertFalse((self.reports_dir / f"{rid}.json").exists())
        self.assertFalse((self.reports_dir / f"{rid}.md").exists())
        # ... the listing no longer contains it ...
        status, _, body = _request(self.base, "GET", "/api/reports")
        ids = [r["id"] for r in json.loads(body)["reports"]]
        self.assertNotIn(rid, ids)
        # ... and the detail endpoints 404
        status, _, _ = _request(self.base, "GET", f"/api/reports/{rid}")
        self.assertEqual(status, 404)
        status, _, _ = _request(self.base, "GET", f"/api/reports/{rid}.md")
        self.assertEqual(status, 404)

    # 10 -----------------------------------------------------------------
    def test_10_delete_single_half_reports(self):
        # json-only
        report = _fabricated_report("json-only", "2026-12-08T13:05:00+00:00")
        rid = report_stem(report)
        (self.reports_dir / f"{rid}.json").write_text(
            json.dumps(report, indent=2), encoding="utf-8"
        )
        status, _, body = _request(self.base, "DELETE", f"/api/reports/{rid}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"deleted": rid})
        self.assertFalse((self.reports_dir / f"{rid}.json").exists())
        # md-only (never listed — listing globs *.json — but deletable)
        md_id = "20261208T130600Z-md-only"
        (self.reports_dir / f"{md_id}.md").write_text(
            "# stray markdown\n", encoding="utf-8"
        )
        status, _, body = _request(self.base, "DELETE", f"/api/reports/{md_id}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"deleted": md_id})
        self.assertFalse((self.reports_dir / f"{md_id}.md").exists())

    # 11 -----------------------------------------------------------------
    def test_11_delete_unknown_id_404(self):
        status, _, body = _request(
            self.base, "DELETE", "/api/reports/no-such-report"
        )
        self.assertEqual(status, 404)
        self.assertIn("error", json.loads(body))

    # 12 -----------------------------------------------------------------
    def test_12_delete_traversal_rejected_sentinel_survives(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        sentinel_json = Path(outside.name) / "secret.json"
        sentinel_md = Path(outside.name) / "secret.md"
        sentinel_json.write_text("{}", encoding="utf-8")
        sentinel_md.write_text("# secret\n", encoding="utf-8")
        rel = os.path.relpath(sentinel_json, self.reports_dir)  # ../<dir>/secret
        self.assertTrue(rel.startswith(".."))
        for path in (
            f"/api/reports/{rel}",
            "/api/reports/" + rel.replace("/", "%2f"),
            "/api/reports/%2e%2e%2fsecret",
            "/api/reports/..%2f..%2fetc%2fpasswd",
            "/api/reports/..",
            "/api/reports/..%5csecret",
            "/api/reports/a/b",
        ):
            status, _, _ = _request(self.base, "DELETE", path)
            self.assertIn(status, (400, 404), path)
        self.assertTrue(sentinel_json.exists())
        self.assertTrue(sentinel_md.exists())

    # 13 -----------------------------------------------------------------
    def test_13_delete_route_wrong_methods_405(self):
        for method in ("PUT", "POST", "PATCH"):
            status, _, _ = _request(
                self.base, method, f"/api/reports/{self.id_a}", {}
            )
            self.assertEqual(status, 405, method)
        # the fixture report survived the rejected writes
        status, _, _ = _request(self.base, "GET", f"/api/reports/{self.id_a}")
        self.assertEqual(status, 200)

    # 14 -----------------------------------------------------------------
    def test_14_dashboard_delete_button_wiring(self):
        status, _, body = _request(self.base, "GET", "/")
        self.assertEqual(status, 200)
        page = body.decode("utf-8")
        # a Delete button is rendered per report row ...
        self.assertIn("data-delete-report", page)
        self.assertIn(">Delete</button>", page)
        # ... wired to deleteReport, which confirms first, then issues
        # the DELETE, then refreshes the list
        start = page.index("async function deleteReport")
        fn = page[start:page.index("\n}", start)]
        self.assertIn("confirm('Delete report '", fn)
        self.assertLess(
            fn.index("confirm("),
            fn.index("api('DELETE', '/api/reports/'"),
        )
        self.assertIn("encodeURIComponent(id)", fn)
        self.assertIn("loadReports();", fn)
        # deleting the report open in the detail view clears it
        self.assertIn("openReportId === id", fn)


if __name__ == "__main__":
    unittest.main()
