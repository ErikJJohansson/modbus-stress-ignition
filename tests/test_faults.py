"""Tests for fault injection (modbus_stress.faults + engine/API hooks).

Engine tests run a real Simulator on ephemeral localhost ports and
speak raw Modbus TCP, following tests/test_server.py's pattern.
API/dashboard tests run the real web server against a real simulator
via the app LoopThread, following tests/test_web.py's pattern.
"""
import asyncio
import json
import struct
import threading
import time
import unittest
import urllib.error
import urllib.request

from modbus_stress.app import LoopThread
from modbus_stress.config import Config
from modbus_stress.faults import FaultRegistry, validate_fault
from modbus_stress.server import Simulator
from modbus_stress.web import make_server

BASE_PORT = 16020


def frame(tid: int, pdu: bytes, unit: int = 1) -> bytes:
    return struct.pack(">HHHB", tid, 0, len(pdu) + 1, unit) + pdu


def read_pdu(fc: int, address: int = 0, count: int = 1) -> bytes:
    return bytes([fc]) + struct.pack(">HH", address, count)


async def send_and_read(reader, writer, pdu: bytes, tid: int = 1) -> bytes:
    """Send one frame, return the response PDU (strict framing)."""
    writer.write(frame(tid, pdu))
    await writer.drain()
    header = await reader.readexactly(7)
    _tid, _proto, length, _unit = struct.unpack(">HHHB", header)
    return await reader.readexactly(length - 1)


# ---------------------------------------------------------------------------
# Validation + registry semantics (no sockets)
# ---------------------------------------------------------------------------

class TestValidateFault(unittest.TestCase):
    def test_defaults_filled(self):
        self.assertEqual(
            validate_fault({"type": "exception"}),
            {"type": "exception", "exception_code": 4, "percent": 100.0},
        )
        self.assertEqual(
            validate_fault({"type": "malformed"}),
            {"type": "malformed", "variant": "bad_txid", "percent": 100.0},
        )
        self.assertEqual(
            validate_fault({"type": "drop"}), {"type": "drop", "percent": 100.0}
        )
        self.assertEqual(
            validate_fault({"type": "latency", "delay_ms": 250}),
            {"type": "latency", "delay_ms": 250.0, "jitter_ms": 0.0},
        )

    def test_rejections(self):
        bad = [
            None, "latency", [],
            {}, {"type": "explode"},
            {"type": "latency"},  # delay_ms required
            {"type": "latency", "delay_ms": -1},
            {"type": "latency", "delay_ms": 10, "jitter_ms": -5},
            {"type": "latency", "delay_ms": "fast"},
            {"type": "exception", "percent": 101},
            {"type": "exception", "percent": -1},
            {"type": "exception", "exception_code": 0},
            {"type": "exception", "exception_code": 256},
            {"type": "exception", "exception_code": 2.5},
            {"type": "no_response", "percent": "half"},
            {"type": "malformed", "variant": "scrambled"},
            {"type": "blackout"},  # duration_s required
            {"type": "blackout", "duration_s": 0},
            {"type": "blackout", "duration_s": -3},
            {"type": "drop", "speed": "fast"},  # unknown parameter
        ]
        for raw in bad:
            with self.assertRaises(ValueError, msg=repr(raw)):
                validate_fault(raw)


class TestFaultRegistry(unittest.TestCase):
    def test_device_overrides_all_and_clear(self):
        reg = FaultRegistry()
        reg.set_fault("all", validate_fault({"type": "exception", "exception_code": 4}))
        reg.set_fault("Stress01", validate_fault({"type": "exception", "exception_code": 11}))
        self.assertEqual(reg.effective("Stress01")["exception_code"], 11)
        self.assertEqual(reg.effective("Stress02")["exception_code"], 4)
        reg.set_fault("Stress01", None)
        self.assertEqual(reg.effective("Stress01")["exception_code"], 4)
        reg.set_fault("all", None)
        self.assertIsNone(reg.effective("Stress02"))
        self.assertFalse(reg.any_active)

    def test_blackout_overrides_and_expires(self):
        reg = FaultRegistry()
        reg.set_fault("all", validate_fault({"type": "latency", "delay_ms": 10}))
        reg.set_fault(
            "Stress01", validate_fault({"type": "blackout", "duration_s": 0.25})
        )
        eff = reg.effective("Stress01")
        self.assertEqual(eff["type"], "blackout")
        self.assertIn("seconds_remaining", eff)
        self.assertGreater(eff["seconds_remaining"], 0)
        # An all-scope blackout also beats a device fault.
        reg.set_fault("all", validate_fault({"type": "blackout", "duration_s": 0.25}))
        reg.set_fault("Stress02", validate_fault({"type": "drop"}))
        self.assertEqual(reg.effective("Stress02")["type"], "blackout")
        time.sleep(0.35)
        self.assertIsNone(reg.effective("Stress01"))
        self.assertEqual(reg.effective("Stress02")["type"], "drop")
        snap = reg.snapshot(["Stress01", "Stress02"])
        self.assertIsNone(snap["all"])
        self.assertIsNone(snap["devices"]["Stress01"])


# ---------------------------------------------------------------------------
# Engine behaviour over live sockets
# ---------------------------------------------------------------------------

class TestFaultEngine(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sim = Simulator(
            Config(
                device_count=2,
                total_tags=40,
                base_port=BASE_PORT,
                host="127.0.0.1",
                value_update_ms=50,
            )
        )
        await self.sim.start()
        self._writers = []

    async def asyncTearDown(self):
        for w in self._writers:
            w.close()
        self.sim.faults.clear_all()
        await self.sim.stop()

    async def connect(self, port=BASE_PORT):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        self._writers.append(writer)
        return reader, writer

    def set_fault(self, scope, raw):
        self.sim.faults.set_fault(scope, validate_fault(raw) if raw else None)

    async def test_latency_delays_only_that_device(self):
        self.set_fault("Stress01", {"type": "latency", "delay_ms": 150})
        reader, writer = await self.connect()
        started = time.perf_counter()
        resp = await send_and_read(reader, writer, read_pdu(3, 0, 2))
        elapsed = time.perf_counter() - started
        self.assertEqual(resp[0], 3)
        self.assertGreaterEqual(elapsed, 0.12)
        self.assertLess(elapsed, 2.0)
        # The other device answers immediately.
        reader2, writer2 = await self.connect(BASE_PORT + 1)
        started = time.perf_counter()
        resp = await send_and_read(reader2, writer2, read_pdu(3, 0, 2))
        elapsed = time.perf_counter() - started
        self.assertEqual(resp[0], 3)
        self.assertLess(elapsed, 0.1)

    async def test_exception_code_and_no_write_applied(self):
        reader, writer = await self.connect()
        self.set_fault("Stress01", {"type": "exception"})
        resp = await send_and_read(reader, writer, read_pdu(3, 0, 1))
        self.assertEqual(resp, bytes([3 | 0x80, 4]))
        # A faulted write is answered with the exception and NOT applied:
        # stats must show no accepted write values for it.
        resp = await send_and_read(
            reader, writer, bytes([6]) + struct.pack(">HH", 0, 4242)
        )
        self.assertEqual(resp, bytes([6 | 0x80, 4]))
        snap = self.sim.stats.snapshot_all(self.sim.plan)
        dev = snap["devices"][0]
        self.assertEqual(dev["values_written"], 0)
        self.assertEqual(dev["errors"], 2)
        self.assertEqual(dev["faults_injected"], 2)
        # Custom code.
        self.set_fault("Stress01", {"type": "exception", "exception_code": 11})
        resp = await send_and_read(reader, writer, read_pdu(3, 0, 1))
        self.assertEqual(resp, bytes([3 | 0x80, 11]))

    async def test_no_response_times_out(self):
        self.set_fault("Stress01", {"type": "no_response"})
        reader, writer = await self.connect()
        writer.write(frame(1, read_pdu(3, 0, 1)))
        await writer.drain()
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(reader.readexactly(7), timeout=0.4)

    async def test_drop_closes_connection(self):
        self.set_fault("Stress01", {"type": "drop"})
        reader, writer = await self.connect()
        writer.write(frame(1, read_pdu(3, 0, 1)))
        await writer.drain()
        with self.assertRaises(asyncio.IncompleteReadError):
            await asyncio.wait_for(reader.readexactly(7), timeout=2)

    async def test_malformed_bad_txid(self):
        self.set_fault("Stress01", {"type": "malformed", "variant": "bad_txid"})
        reader, writer = await self.connect()
        writer.write(frame(7, read_pdu(3, 0, 1)))
        await writer.drain()
        header = await reader.readexactly(7)
        tid, _proto, length, _unit = struct.unpack(">HHHB", header)
        self.assertEqual(tid, 8)  # sent 7, echoed 7+1
        await reader.readexactly(length - 1)  # body still well-formed

    async def test_malformed_bad_length(self):
        self.set_fault("Stress01", {"type": "malformed", "variant": "bad_length"})
        reader, writer = await self.connect()
        writer.write(frame(3, read_pdu(3, 0, 1)))
        await writer.drain()
        header = await reader.readexactly(7)
        _tid, _proto, length, _unit = struct.unpack(">HHHB", header)
        # True PDU is 4 bytes (fc + byte count + 1 register) -> length 5;
        # the fault inflates the field by 5.
        self.assertEqual(length, 5 + 5)
        await reader.readexactly(4)

    async def test_malformed_garbage(self):
        self.set_fault("Stress01", {"type": "malformed", "variant": "garbage"})
        reader, writer = await self.connect()
        writer.write(frame(0x1234, read_pdu(3, 0, 1)))
        await writer.drain()
        data = await asyncio.wait_for(reader.read(64), timeout=2)
        self.assertGreaterEqual(len(data), 9)
        tid = struct.unpack(">H", data[:2])[0]
        self.assertNotEqual(tid, 0x1234)  # guaranteed by construction

    async def test_malformed_truncated(self):
        self.set_fault("Stress01", {"type": "malformed", "variant": "truncated"})
        reader, writer = await self.connect()
        writer.write(frame(1, read_pdu(3, 0, 4)))
        await writer.drain()
        data = await asyncio.wait_for(reader.read(64), timeout=2)
        full = 7 + 1 + 8  # header + fc/byte-count + 4 registers
        self.assertGreater(len(data), 0)
        self.assertLess(len(data), full)
        # ... and then the connection is closed (EOF).
        rest = await asyncio.wait_for(reader.read(64), timeout=2)
        self.assertEqual(rest, b"")

    async def test_blackout_blocks_then_recovers(self):
        reader, writer = await self.connect()
        self.set_fault("Stress01", {"type": "blackout", "duration_s": 1.0})
        # Existing connection: the request is swallowed.
        writer.write(frame(1, read_pdu(3, 0, 1)))
        await writer.drain()
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(reader.readexactly(7), timeout=0.3)
        # New connections are dropped immediately.
        reader2, writer2 = await self.connect()
        dropped = await asyncio.wait_for(reader2.read(16), timeout=2)
        self.assertEqual(dropped, b"")
        # After the duration the device answers again — on the original
        # connection too (its swallowed request simply never replied).
        await asyncio.sleep(1.15)
        resp = await send_and_read(reader, writer, read_pdu(3, 0, 1), tid=2)
        self.assertEqual(resp[0], 3)
        # And the blackout slot has expired out of the registry.
        self.assertIsNone(self.sim.faults.effective("Stress01"))

    async def test_percent_zero_behaves_as_no_fault(self):
        self.set_fault("Stress01", {"type": "exception", "percent": 0})
        reader, writer = await self.connect()
        resp = await send_and_read(reader, writer, read_pdu(3, 0, 1))
        self.assertEqual(resp[0], 3)
        snap = self.sim.stats.snapshot_all(self.sim.plan)
        self.assertEqual(snap["devices"][0]["faults_injected"], 0)

    async def test_all_scope_and_device_override(self):
        self.set_fault("all", {"type": "exception", "exception_code": 4})
        self.set_fault("Stress01", {"type": "exception", "exception_code": 11})
        reader, writer = await self.connect()
        resp = await send_and_read(reader, writer, read_pdu(3, 0, 1))
        self.assertEqual(resp, bytes([3 | 0x80, 11]))
        reader2, writer2 = await self.connect(BASE_PORT + 1)
        resp = await send_and_read(reader2, writer2, read_pdu(3, 0, 1))
        self.assertEqual(resp, bytes([3 | 0x80, 4]))

    async def test_stats_counter_and_reset_keeps_fault(self):
        self.set_fault("Stress01", {"type": "exception"})
        reader, writer = await self.connect()
        for _ in range(3):
            await send_and_read(reader, writer, read_pdu(3, 0, 1))
        snap = self.sim.stats.snapshot_all(self.sim.plan)
        self.assertEqual(snap["devices"][0]["faults_injected"], 3)
        self.assertEqual(snap["totals"]["faults_injected"], 3)
        # Stats reset zeroes the counter but NOT the active fault.
        self.sim.reset_stats()
        snap = self.sim.stats.snapshot_all(self.sim.plan)
        self.assertEqual(snap["totals"]["faults_injected"], 0)
        resp = await send_and_read(reader, writer, read_pdu(3, 0, 1))
        self.assertEqual(resp[0], 3 | 0x80)
        snap = self.sim.stats.snapshot_all(self.sim.plan)
        self.assertEqual(snap["totals"]["faults_injected"], 1)


# ---------------------------------------------------------------------------
# HTTP API + dashboard
# ---------------------------------------------------------------------------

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


class TestFaultApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.loop_thread = LoopThread().start()
        cfg = Config(
            device_count=2,
            total_tags=10,
            base_port=16602,
            web_port=18081,
            value_update_ms=250,
        )
        cls.sim = Simulator(cfg)
        cls.httpd = make_server(cls.sim, ("127.0.0.1", 0), loop_runner=cls.loop_thread)
        cls.port = cls.httpd.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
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

    def setUp(self):
        self.sim.faults.clear_all()

    # 01 -----------------------------------------------------------------
    def test_01_faults_initially_empty(self):
        status, _, body = _request(self.base, "GET", "/api/faults")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data, {"devices": {"Stress01": None, "Stress02": None},
                                "all": None})

    # 02 -----------------------------------------------------------------
    def test_02_report_with_no_faults_says_none(self):
        status, _, body = _request(self.base, "GET", "/api/report")
        self.assertEqual(status, 200)
        report = json.loads(body)
        self.assertEqual(report["faults"]["devices"]["Stress01"], None)
        self.assertIsNone(report["faults"]["all"])
        status, _, body = _request(self.base, "GET", "/api/report.md")
        self.assertEqual(status, 200)
        self.assertIn(b"Faults active | none", body)

    # 03 -----------------------------------------------------------------
    def test_03_set_and_clear_device_fault(self):
        status, _, body = _request(
            self.base, "POST", "/api/faults",
            {"device": "Stress01", "fault": {"type": "latency", "delay_ms": 300}},
        )
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["devices"]["Stress01"]["type"], "latency")
        self.assertEqual(data["devices"]["Stress01"]["delay_ms"], 300.0)
        self.assertIsNone(data["devices"]["Stress02"])
        status, _, body = _request(self.base, "GET", "/api/faults")
        self.assertEqual(json.loads(body)["devices"]["Stress01"]["type"], "latency")
        status, _, body = _request(
            self.base, "POST", "/api/faults", {"device": "Stress01", "fault": None}
        )
        self.assertEqual(status, 200)
        self.assertIsNone(json.loads(body)["devices"]["Stress01"])

    # 04 -----------------------------------------------------------------
    def test_04_set_all_scope(self):
        status, _, body = _request(
            self.base, "POST", "/api/faults",
            {"device": "all", "fault": {"type": "drop", "percent": 50}},
        )
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["all"], {"type": "drop", "percent": 50.0})
        # Slot view: devices keep their own (empty) slots...
        self.assertIsNone(data["devices"]["Stress01"])
        # ...but the status summary shows the *effective* fault.
        status, _, body = _request(self.base, "GET", "/api/status")
        eff = json.loads(body)["faults"]
        self.assertEqual(eff["devices"]["Stress02"]["type"], "drop")
        self.assertEqual(eff["all"]["type"], "drop")

    # 05 -----------------------------------------------------------------
    def test_05_unknown_device_404(self):
        status, _, body = _request(
            self.base, "POST", "/api/faults",
            {"device": "Stress99", "fault": {"type": "drop"}},
        )
        self.assertEqual(status, 404)
        self.assertIn("unknown device", json.loads(body)["error"])

    # 06 -----------------------------------------------------------------
    def test_06_validation_400s(self):
        cases = [
            ({"fault": {"type": "drop"}}, "device"),          # missing device
            ({"device": "Stress01"}, "fault"),                # missing fault
            ({"device": "Stress01", "fault": "drop"}, "object"),
            ({"device": "Stress01", "fault": {"type": "explode"}}, "unknown fault type"),
            ({"device": "Stress01", "fault": {"type": "drop", "percent": 101}}, "percent"),
            ({"device": "Stress01", "fault": {"type": "drop", "percent": -1}}, "percent"),
            ({"device": "Stress01", "fault": {"type": "latency", "delay_ms": -5}}, "delay_ms"),
            ({"device": "Stress01", "fault": {"type": "malformed", "variant": "x"}}, "variant"),
            ({"device": "Stress01", "fault": {"type": "exception", "exception_code": 0}}, "exception_code"),
            ({"device": "Stress01", "fault": {"type": "blackout"}}, "duration_s"),
        ]
        for body, needle in cases:
            status, _, raw = _request(self.base, "POST", "/api/faults", body)
            self.assertEqual(status, 400, body)
            self.assertIn(needle, json.loads(raw)["error"], body)
        # Nothing was applied by any of the rejected calls.
        status, _, raw = _request(self.base, "GET", "/api/faults")
        data = json.loads(raw)
        self.assertIsNone(data["all"])
        self.assertTrue(all(v is None for v in data["devices"].values()))

    # 07 -----------------------------------------------------------------
    def test_07_wrong_method_405(self):
        status, _, _ = _request(self.base, "PUT", "/api/faults", {})
        self.assertEqual(status, 405)
        status, _, _ = _request(self.base, "DELETE", "/api/faults")
        self.assertEqual(status, 405)

    # 08 -----------------------------------------------------------------
    def test_08_status_and_report_carry_fault(self):
        _request(
            self.base, "POST", "/api/faults",
            {"device": "Stress02",
             "fault": {"type": "exception", "exception_code": 4, "percent": 100}},
        )
        status, _, body = _request(self.base, "GET", "/api/status")
        self.assertEqual(status, 200)
        faults = json.loads(body)["faults"]
        self.assertEqual(faults["devices"]["Stress02"]["type"], "exception")
        self.assertIsNone(faults["devices"]["Stress01"])
        status, _, body = _request(self.base, "GET", "/api/report")
        report = json.loads(body)
        self.assertEqual(report["faults"]["devices"]["Stress02"]["type"], "exception")
        status, _, body = _request(self.base, "GET", "/api/report.md")
        self.assertIn(b"Faults active", body)
        self.assertIn(b"Stress02: exception code 4", body)

    # 09 -----------------------------------------------------------------
    def test_09_dashboard_fault_card_and_toggle(self):
        status, _, body = _request(self.base, "GET", "/")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn("Fault injection", html)
        # The primary control is a toggle switch (checkbox), driven
        # from the polled server state — not Apply/Clear buttons and
        # not local click state.
        self.assertIn('type="checkbox" id="fault_toggle"', html)
        self.assertIn("/api/faults", html)
        self.assertIn("toggle.checked = !!f", html)
        # Per-scope list with its own clear toggles.
        self.assertIn('id="faultrows"', html)
        self.assertIn("fault-row-toggle", html)
        # Device + type selects with per-type parameter groups.
        self.assertIn('id="fault_device"', html)
        self.assertIn('id="fault_type"', html)
        for param in ("fault_delay_ms", "fault_jitter_ms", "fault_percent",
                      "fault_exception_code", "fault_variant", "fault_duration_s"):
            self.assertIn(f'id="{param}"', html)


if __name__ == "__main__":
    unittest.main()
