"""Tests for modbus_stress.web + the app LoopThread bridge.

Runs the real HTTP server (ephemeral port) against a stub Simulator
whose async start/stop are driven through the same LoopThread helper
shipped in modbus_stress.app. Stdlib unittest + urllib only.
"""
import json
import threading
import unittest
import urllib.error
import urllib.request

from modbus_stress.app import LoopThread
from modbus_stress.config import Config
from modbus_stress.server import Simulator
from modbus_stress.web import make_server


def _request(base, method, path, body=None):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


class WebApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.loop_thread = LoopThread().start()
        cfg = Config(
            device_count=2,
            total_tags=10,
            base_port=5502,  # device range 5502-5503; web port below is separate
            web_port=18080,
            value_update_ms=250,
        )
        cls.sim = Simulator(cfg)
        cls.httpd = make_server(cls.sim, ("127.0.0.1", 0), loop_runner=cls.loop_thread)
        cls.port = cls.httpd.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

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

    # 01 -----------------------------------------------------------------
    def test_01_dashboard(self):
        status, headers, body = _request(self.base, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type"))
        self.assertIn(b"Stress", body)
        self.assertIn(b"/api/stats", body)  # JS polling wired
        self.assertIn(b"/api/export/bundle.zip", body)
        self.assertIn(b"/api/export/tag-groups.zip", body)

    # 02 -----------------------------------------------------------------
    def test_02_get_config(self):
        status, _, body = _request(self.base, "GET", "/api/config")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["device_count"], 2)
        self.assertEqual(data["total_tags"], 10)
        self.assertEqual(data["base_port"], 5502)
        self.assertEqual(data["value_update_ms"], 250)
        self.assertIn("running", data)

    # 03 -----------------------------------------------------------------
    def test_03_put_config_invalid(self):
        status, _, body = _request(
            self.base, "PUT", "/api/config", {"total_tags": 1, "device_count": 4}
        )
        self.assertEqual(status, 400)
        data = json.loads(body)
        self.assertIn("error", data)
        # config must be unchanged after a rejected PUT
        status, _, body = _request(self.base, "GET", "/api/config")
        data = json.loads(body)
        self.assertEqual(data["device_count"], 2)
        self.assertEqual(data["total_tags"], 10)

    # 04 -----------------------------------------------------------------
    def test_04_start_and_status(self):
        status, _, body = _request(self.base, "POST", "/api/start")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["running"])
        status, _, body = _request(self.base, "GET", "/api/status")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["running"])
        self.assertEqual(len(data["devices"]), 2)
        self.assertEqual(data["devices"][0]["port"], 5502)
        self.assertEqual(data["devices"][1]["port"], 5503)

    # 05 -----------------------------------------------------------------
    def test_05_stats_shape(self):
        status, _, body = _request(self.base, "GET", "/api/stats")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertIn("totals", data)
        self.assertIn("devices", data)
        for key in ("requests", "requests_per_sec", "reads", "writes",
                    "errors", "active_connections"):
            self.assertIn(key, data["totals"])
        self.assertEqual(len(data["devices"]), 2)
        dev = data["devices"][0]
        self.assertEqual(dev["name"], "Stress01")
        self.assertIn("by_function_code", dev)

    # 06 -----------------------------------------------------------------
    def test_06_stats_device_filter(self):
        status, _, body = _request(self.base, "GET", "/api/stats?device=Stress02")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["name"], "Stress02")
        self.assertEqual(data["port"], 5503)
        status, _, body = _request(self.base, "GET", "/api/stats?device=Nope99")
        self.assertEqual(status, 404)
        self.assertIn("error", json.loads(body))

    # 07 -----------------------------------------------------------------
    def test_07_export_tags_json(self):
        status, headers, body = _request(self.base, "GET", "/api/export/tags.json")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers.get("Content-Type"))
        self.assertIn("tags.json", headers.get("Content-Disposition"))
        data = json.loads(body)
        self.assertIn("tags", data)

    # 08 -----------------------------------------------------------------
    def test_08_export_bundle_zip(self):
        status, headers, body = _request(self.base, "GET", "/api/export/bundle.zip")
        self.assertEqual(status, 200)
        self.assertIn("application/zip", headers.get("Content-Type"))
        self.assertTrue(body.startswith(b"PK"))

    # 08b ----------------------------------------------------------------
    def test_08b_export_tag_groups_zip(self):
        status, headers, body = _request(
            self.base, "GET", "/api/export/tag-groups.zip"
        )
        self.assertEqual(status, 200)
        self.assertIn("application/zip", headers.get("Content-Type"))
        self.assertIn("tag-groups.zip", headers.get("Content-Disposition"))
        self.assertTrue(body.startswith(b"PK"))

    # 09 -----------------------------------------------------------------
    def test_09_export_other_formats(self):
        for path, needle in (
            ("/api/export/tags.csv", b"device,tag"),
            ("/api/export/devices.json", b"Stress01"),
            ("/api/export/ignition_setup.py", b"ModbusTcp"),
        ):
            status, _, body = _request(self.base, "GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn(needle, body, path)

    # 10 -----------------------------------------------------------------
    def test_10_unknown_path_404(self):
        status, _, body = _request(self.base, "GET", "/no-such-thing")
        self.assertEqual(status, 404)
        self.assertIn("error", json.loads(body))
        status, _, _ = _request(self.base, "GET", "/api/export/nope.txt")
        self.assertEqual(status, 404)

    # 11 -----------------------------------------------------------------
    def test_11_wrong_method_405(self):
        status, _, body = _request(self.base, "GET", "/api/start")
        self.assertEqual(status, 405)
        self.assertIn("error", json.loads(body))
        status, _, _ = _request(self.base, "POST", "/api/config", {})
        self.assertEqual(status, 405)
        status, _, _ = _request(self.base, "DELETE", "/api/stats")
        self.assertEqual(status, 405)

    # 12 -----------------------------------------------------------------
    def test_12_put_config_valid_restarts_while_running(self):
        status, _, body = _request(
            self.base, "PUT", "/api/config", {"total_tags": 20}
        )
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["total_tags"], 20)
        self.assertTrue(data["running"])  # was running -> restarted
        self.assertEqual(sum(d["tag_count"] for d in data["plan"]), 20)
        # simulator still reports running afterwards
        status, _, body = _request(self.base, "GET", "/api/status")
        self.assertTrue(json.loads(body)["running"])

    # 13 -----------------------------------------------------------------
    def test_13_put_config_after_stop_reports_new_plan(self):
        # Regression (arbiter, Dec 8): after a start/stop cycle the stopped
        # simulator still holds the old plan; a PUT must report the NEW
        # config's plan, not the stale one.
        _request(self.base, "POST", "/api/start")
        _request(self.base, "POST", "/api/stop")
        status, _, body = _request(
            self.base,
            "PUT",
            "/api/config",
            {"device_count": 3, "total_tags": 30, "base_port": 5602},
        )
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertFalse(data["running"])
        self.assertEqual([d["port"] for d in data["plan"]], [5602, 5603, 5604])
        self.assertEqual(sum(d["tag_count"] for d in data["plan"]), 30)
        # restore the class config for later tests
        _request(
            self.base,
            "PUT",
            "/api/config",
            {"device_count": 2, "total_tags": 10, "base_port": 5502},
        )

    # 14 -----------------------------------------------------------------
    def test_14_restart_and_stop(self):
        status, _, body = _request(self.base, "POST", "/api/restart")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["running"])
        status, _, body = _request(self.base, "POST", "/api/stop")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["running"])
        status, _, body = _request(self.base, "GET", "/api/status")
        self.assertFalse(json.loads(body)["running"])


if __name__ == "__main__":
    unittest.main()
