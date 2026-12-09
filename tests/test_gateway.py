"""Tests for chunk G: gateway performance instrumentation.

Covers the /proc + ps parsers, process discovery, the sampler's
failure tolerance and aggregation, the gateway_performance report
section (render + compare), and the live /api/gateway endpoint +
dashboard card. Stdlib unittest only; all gateway/process access is
faked — nothing here touches a real gateway or process table.
"""
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from modbus_stress import benchmark, gateway
from modbus_stress.app import LoopThread
from modbus_stress.config import Config
from modbus_stress.plan import build_plan
from modbus_stress.report import build_report, render_markdown
from modbus_stress.server import Simulator
from modbus_stress.web import make_server


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------


class TestProcParsers(unittest.TestCase):
    def test_proc_stat_plain(self):
        # fields after comm: state(3) ... utime(14) stime(15)
        tail = " ".join(["S"] + [str(i) for i in range(4, 53)])
        text = f"1234 (java) {tail}"
        # remainder indexes: 0=state, 11=utime(field14), 12=stime(field15)
        fields = text[text.rfind(")") + 2:].split()
        self.assertEqual(
            gateway.parse_proc_stat(text),
            (int(fields[11]), int(fields[12])),
        )

    def test_proc_stat_comm_with_spaces_and_parens(self):
        tail = " ".join(["R"] + ["0"] * 10 + ["111", "222"] + ["0"] * 30)
        text = f"99 (java (gateway) proc) {tail}"
        self.assertEqual(gateway.parse_proc_stat(text), (111, 222))

    def test_proc_stat_garbage(self):
        self.assertIsNone(gateway.parse_proc_stat("not a stat line"))
        self.assertIsNone(gateway.parse_proc_stat(""))

    def test_proc_status_rss(self):
        text = "Name:\tjava\nVmRSS:\t  204800 kB\nVmSwap:\t 0 kB\n"
        self.assertEqual(gateway.parse_proc_status_rss(text), 204800 * 1024)
        self.assertIsNone(gateway.parse_proc_status_rss("Name:\tjava\n"))

    def test_ps_cpu_rss(self):
        self.assertEqual(
            gateway.parse_ps_cpu_rss(" 245.3  1048576\n"),
            (245.3, 1048576 * 1024),
        )
        self.assertEqual(gateway.parse_ps_cpu_rss(""), (None, None))
        self.assertEqual(gateway.parse_ps_cpu_rss("garbage"), (None, None))

    def test_gwinfo_parse(self):
        info = gateway.parse_gwinfo(
            "ContextStatus=RUNNING;Version=8.3.10;OS=Linux;Plugins=;"
        )
        self.assertEqual(info["ContextStatus"], "RUNNING")
        self.assertEqual(info["Version"], "8.3.10")
        self.assertEqual(info["OS"], "Linux")
        self.assertEqual(gateway.parse_gwinfo(""), {})


class TestChoosePid(unittest.TestCase):
    PROCS = [
        (100, "/usr/bin/python3 -m modbus_stress"),
        (200, "/opt/ignition/wrapper --run"),
        (300, "java -jar /opt/ignition/lib/wrapper.jar ignition"),
        (400, "java -Dignition.home=/opt com.inductiveautomation.ignition"),
    ]

    def test_prefers_java(self):
        self.assertEqual(gateway.choose_pid(self.PROCS, "ignition"), 300)

    def test_case_insensitive(self):
        self.assertEqual(gateway.choose_pid(self.PROCS, "IGNITION"), 300)

    def test_excludes_self(self):
        self.assertEqual(
            gateway.choose_pid(self.PROCS, "ignition", exclude_pid=300), 400
        )

    def test_no_match(self):
        self.assertIsNone(gateway.choose_pid(self.PROCS, "postgres"))
        self.assertIsNone(gateway.choose_pid(self.PROCS, ""))
        self.assertIsNone(gateway.choose_pid([], "ignition"))


# ---------------------------------------------------------------------------
# Process sampler (fakes)
# ---------------------------------------------------------------------------


class TestProcessSampler(unittest.TestCase):
    def _sampler(self, readings, times):
        state = {"reads": 0, "times": 0}

        def raw_reader(pid):
            reading = readings[min(state["reads"], len(readings) - 1)]
            state["reads"] += 1
            return reading

        def clock():
            value = times[min(state["times"], len(times) - 1)]
            state["times"] += 1
            return value

        return gateway.ProcessSampler(
            match="ignition",
            lister=lambda: [(4242, "java -jar ignition-gateway")],
            raw_reader=raw_reader,
            clock=clock,
        )

    def test_jiffies_cpu_math(self):
        sampler = self._sampler(
            readings=[
                {"jiffies": 1000, "rss_bytes": 10_000, "ps_cpu_pct": None},
                {"jiffies": 1300, "rss_bytes": 11_000, "ps_cpu_pct": None},
            ],
            times=[0.0, 1.0],
        )
        first = sampler.sample()
        self.assertEqual(first["proc_pid"], 4242)
        self.assertIsNone(first["proc_cpu_pct"])  # no delta yet
        self.assertEqual(first["proc_rss_bytes"], 10_000)
        second = sampler.sample()
        expected = round(300 / (1.0 * sampler._clk_tck) * 100.0, 2)
        self.assertEqual(second["proc_cpu_pct"], expected)
        self.assertEqual(second["proc_rss_bytes"], 11_000)

    def test_ps_cpu_fallback(self):
        sampler = self._sampler(
            readings=[{"jiffies": None, "rss_bytes": 2048, "ps_cpu_pct": 42.5}],
            times=[0.0],
        )
        sample = sampler.sample()
        self.assertEqual(sample["proc_cpu_pct"], 42.5)
        self.assertEqual(sample["proc_rss_bytes"], 2048)

    def test_process_not_found_is_nulls(self):
        sampler = gateway.ProcessSampler(
            match="ignition", lister=lambda: [(1, "init")],
            raw_reader=lambda pid: {}, clock=lambda: 0.0,
        )
        self.assertEqual(
            sampler.sample(),
            {"proc_pid": None, "proc_cpu_pct": None, "proc_rss_bytes": None},
        )

    def test_reader_failure_is_nulls_not_exception(self):
        def boom(pid):
            raise RuntimeError("process vanished")

        sampler = gateway.ProcessSampler(
            match="ignition", pid=777, raw_reader=boom, clock=lambda: 0.0,
        )
        sample = sampler.sample()
        self.assertEqual(sample["proc_pid"], 777)
        self.assertIsNone(sample["proc_cpu_pct"])
        self.assertIsNone(sample["proc_rss_bytes"])

    def test_explicit_pid_skips_discovery(self):
        def lister():
            raise AssertionError("lister must not be called")

        sampler = gateway.ProcessSampler(
            pid=555, lister=lister,
            raw_reader=lambda pid: {"jiffies": None, "rss_bytes": 1,
                                    "ps_cpu_pct": 1.0},
            clock=lambda: 0.0,
        )
        self.assertEqual(sampler.sample()["proc_pid"], 555)


# ---------------------------------------------------------------------------
# Gateway sampler (fakes)
# ---------------------------------------------------------------------------


class _StubProcess:
    def __init__(self, sample=None):
        self._sample = sample or {
            "proc_pid": 4242, "proc_cpu_pct": 150.0, "proc_rss_bytes": 1 << 30,
        }

    def sample(self):
        return dict(self._sample)


class TestGatewaySampler(unittest.TestCase):
    def _sampler(self, **overrides):
        kwargs = dict(
            gateway_url="http://gw:8088",
            ping_fetcher=lambda: ("RUNNING", 5.0),
            trial_fetcher=lambda: 5000,
            gwinfo_fetcher=lambda: {
                "ContextStatus": "RUNNING", "Version": "8.3.10",
                "OS": "Linux", "RuntimeVersion": "17", "PlatformName": "Ignition",
            },
            process_sampler=_StubProcess(),
        )
        kwargs.update(overrides)
        return gateway.GatewaySampler(**kwargs)

    def test_sample_once_merges_sources(self):
        sample = self._sampler().sample_once(1.5)
        self.assertEqual(sample["t_offset_s"], 1.5)
        self.assertEqual(sample["state"], "RUNNING")
        self.assertEqual(sample["ping_ms"], 5.0)
        self.assertEqual(sample["trial_s"], 5000)
        self.assertEqual(sample["proc_pid"], 4242)
        self.assertEqual(sample["proc_cpu_pct"], 150.0)
        self.assertEqual(sample["proc_rss_bytes"], 1 << 30)

    def test_failing_sources_become_nulls(self):
        def boom():
            raise RuntimeError("gateway down")

        class BadProcess:
            def sample(self):
                raise RuntimeError("no process access")

        sampler = self._sampler(
            ping_fetcher=boom, trial_fetcher=boom, process_sampler=BadProcess()
        )
        sample = sampler.sample_once(0.0)  # must not raise
        self.assertIsNone(sample["state"])
        self.assertIsNone(sample["ping_ms"])
        self.assertIsNone(sample["trial_s"])
        self.assertIsNone(sample["proc_pid"])
        self.assertIsNone(sample["proc_cpu_pct"])

    def test_collect_and_summary(self):
        pings = iter([("RUNNING", 4.0), ("RUNNING", 8.0), ("RUNNING", 6.0),
                      ("RUNNING", 6.0), ("RUNNING", 6.0), ("RUNNING", 6.0)])
        trials = iter([6000, 5990, 5980, 5970, 5960, 5950])
        sampler = self._sampler(
            ping_fetcher=lambda: next(pings),
            trial_fetcher=lambda: next(trials),
            interval=0.01,
        )
        samples = sampler.collect(0.045)
        self.assertGreaterEqual(len(samples), 3)
        summary = gateway.summarize(samples)
        self.assertEqual(summary["ping_ms_max"], 8.0)
        self.assertEqual(summary["trial_seconds_start"], 6000)
        self.assertEqual(summary["trial_seconds_end"], samples[-1]["trial_s"])
        self.assertEqual(summary["proc_cpu_pct_avg"], 150.0)
        self.assertEqual(summary["proc_rss_bytes_peak"], 1 << 30)

    def test_section_shape(self):
        sampler = self._sampler()
        sampler.collect(0.0)
        section = sampler.section()
        self.assertEqual(section["gateway_url"], "http://gw:8088")
        self.assertEqual(section["gateway_info"]["version"], "8.3.10")
        self.assertEqual(section["process_match"], "ignition")
        self.assertIsNone(section["process_pid"])
        self.assertEqual(len(section["samples"]), 1)
        self.assertIn("summary", section)

    def test_summarize_empty(self):
        summary = gateway.summarize([])
        self.assertTrue(all(v is None for v in summary.values()))


# ---------------------------------------------------------------------------
# Report rendering + compare
# ---------------------------------------------------------------------------


def _gateway_section():
    return {
        "gateway_url": "http://127.0.0.1:8088",
        "gateway_info": {"version": "8.3.10", "context_status": "RUNNING",
                         "os": "Linux", "runtime_version": "17",
                         "platform_name": "Ignition"},
        "process_match": "ignition",
        "process_pid": None,
        "sample_interval_s": 2.0,
        "samples": [
            {"t_offset_s": 0.0, "state": "RUNNING", "ping_ms": 5.0,
             "trial_s": 6000, "proc_pid": 4242, "proc_cpu_pct": 120.0,
             "proc_rss_bytes": 1 << 30},
            {"t_offset_s": 2.0, "state": "RUNNING", "ping_ms": 9.0,
             "trial_s": 5940, "proc_pid": 4242, "proc_cpu_pct": 180.0,
             "proc_rss_bytes": 1 << 30},
        ],
        "summary": {
            "ping_ms_avg": 7.0, "ping_ms_max": 9.0,
            "trial_seconds_start": 6000, "trial_seconds_end": 5940,
            "proc_cpu_pct_avg": 150.0, "proc_cpu_pct_peak": 180.0,
            "proc_rss_bytes_avg": 1 << 30, "proc_rss_bytes_peak": 1 << 30,
        },
    }


def _fabricated_report(label):
    cfg = Config(device_count=1, total_tags=6, base_port=15090,
                 host="127.0.0.1", tag_group="Stress_250ms")
    sim = Simulator(cfg)
    sim.plan = build_plan(cfg)
    dev = sim.stats.get(sim.plan[0].name)
    dev.record(3, False, "192.0.2.1", duration_ms=1.0, values_returned=8)
    return build_report(sim, 10.0, label, {"label": "IPC A"})


class TestReportGatewaySection(unittest.TestCase):
    def test_markdown_with_section(self):
        report = _fabricated_report("with-gw")
        report["gateway_performance"] = _gateway_section()
        md = render_markdown(report)
        self.assertIn("## Gateway performance", md)
        self.assertIn("8.3.10", md)
        self.assertIn("150.00%", md)          # process CPU avg
        self.assertIn("1.00 GiB", md)         # process RSS
        self.assertIn("6,000 → 5,940", md)    # trial start -> end
        self.assertIn("4242", md)             # pid

    def test_markdown_without_section_unchanged(self):
        report = _fabricated_report("without-gw")
        md = render_markdown(report)
        self.assertNotIn("Gateway performance", md)


def _report_dict(label, with_gateway):
    report = {
        "report_version": 1,
        "label": label,
        "gateway": {"label": label.upper(), "version": "8.3.10"},
        "profile": {
            "device_count": 2, "total_tags": 100, "base_port": 502,
            "tag_group": "Stress_250ms", "duration_seconds": 60.0,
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
    if with_gateway:
        report["gateway_performance"] = _gateway_section()
    return report


class TestCompareGatewaySection(unittest.TestCase):
    def _compare(self, a, b):
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            pa = Path(tmp) / "a.json"
            pb = Path(tmp) / "b.json"
            pa.write_text(json.dumps(a), encoding="utf-8")
            pb.write_text(json.dumps(b), encoding="utf-8")
            with redirect_stdout(buf):
                rc = benchmark.compare_reports(str(pa), str(pb))
        return rc, buf.getvalue()

    def test_both_with_section_compared(self):
        rc, out = self._compare(_report_dict("a", True), _report_dict("b", True))
        self.assertEqual(rc, 0)
        self.assertIn("Gateway process CPU avg %", out)
        self.assertIn("Gateway ping avg (ms)", out)
        self.assertNotIn("only one report", out)

    def test_mixed_presence_noted_not_warned(self):
        rc, out = self._compare(_report_dict("a", True), _report_dict("b", False))
        self.assertEqual(rc, 0)
        self.assertIn("only one report", out)
        self.assertNotIn("Gateway process CPU avg %", out)
        self.assertNotIn("WARNING", out)  # profiles still match

    def test_neither_with_section(self):
        rc, out = self._compare(_report_dict("a", False), _report_dict("b", False))
        self.assertEqual(rc, 0)
        self.assertNotIn("Gateway process CPU", out)
        self.assertNotIn("only one report", out)


# ---------------------------------------------------------------------------
# Live endpoint + dashboard card
# ---------------------------------------------------------------------------


def _request(base, method, path):
    req = urllib.request.Request(base + path, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class _StubSampler:
    def __init__(self):
        self.latest = {
            "t_offset_s": 12.0, "state": "RUNNING", "ping_ms": 3.25,
            "trial_s": 4321, "proc_pid": 4242, "proc_cpu_pct": 88.0,
            "proc_rss_bytes": 1 << 29,
            "sampled_at": "2026-12-08T14:00:00+00:00",
        }

    def stop(self):
        pass


class GatewayEndpointTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.loop_thread = LoopThread().start()
        cfg = Config(device_count=1, total_tags=6, base_port=5599, web_port=18081)
        cls.sim = Simulator(cfg)
        cls.httpd = make_server(
            cls.sim, ("127.0.0.1", 0), loop_runner=cls.loop_thread,
            gateway_sampler=_StubSampler(),
        )
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.httpd_plain = make_server(
            cls.sim, ("127.0.0.1", 0), loop_runner=cls.loop_thread,
        )
        cls.base_plain = f"http://127.0.0.1:{cls.httpd_plain.server_address[1]}"
        cls.thread_plain = threading.Thread(
            target=cls.httpd_plain.serve_forever, daemon=True
        )
        cls.thread_plain.start()

    @classmethod
    def tearDownClass(cls):
        for httpd, thread in ((cls.httpd, cls.thread),
                              (cls.httpd_plain, cls.thread_plain)):
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=10)
        cls.loop_thread.stop()

    def test_gateway_endpoint_shape(self):
        status, body = _request(self.base, "GET", "/api/gateway")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["state"], "RUNNING")
        self.assertEqual(data["ping_ms"], 3.25)
        self.assertEqual(data["trial_seconds_left"], 4321)
        self.assertEqual(data["proc_pid"], 4242)
        self.assertEqual(data["proc_cpu_pct"], 88.0)
        self.assertEqual(data["proc_rss_bytes"], 1 << 29)
        self.assertEqual(data["sampled_at"], "2026-12-08T14:00:00+00:00")

    def test_gateway_endpoint_not_configured_404(self):
        status, body = _request(self.base_plain, "GET", "/api/gateway")
        self.assertEqual(status, 404)
        self.assertIn("error", json.loads(body))

    def test_gateway_endpoint_wrong_method_405(self):
        status, _ = _request(self.base, "POST", "/api/gateway")
        self.assertEqual(status, 405)

    def test_dashboard_card_only_when_configured(self):
        status, body = _request(self.base, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b'id="gwinfo"', body)
        self.assertIn(b"Gateway under test", body)
        status, body = _request(self.base_plain, "GET", "/")
        self.assertEqual(status, 200)
        self.assertNotIn(b'id="gwinfo"', body)


if __name__ == "__main__":
    unittest.main()
