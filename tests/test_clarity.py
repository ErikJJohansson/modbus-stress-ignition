"""Tests for chunk H: report clarity pack + gateway config capture.

Covers the derived metrics (effective interval, values/request,
per-device spread), throughput bucket derivation, per-tag read
coverage (bank bitmaps incl. 2-register tags + reset), gateway ping
p95, heap parsing from a process command line and from ignition.conf
(both the -Xmx form and the Tanuki wrapper.java.maxmemory form),
scorecard rendering with sparse fields, verdict selection, and
old-report compatibility.
"""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from modbus_stress import benchmark, gateway
from modbus_stress.config import Config
from modbus_stress.plan import build_plan
from modbus_stress.registers import RegisterBank
from modbus_stress.report import (
    build_report,
    build_scorecard,
    compute_verdict,
    render_markdown,
)
from modbus_stress.server import Simulator


def _sim_with_traffic(values_per_read=8, reads=40, errors=4, duration_ms=1.0):
    """One device / one tag cycle with fabricated traffic (as in
    test_report.py): `reads` FC3 reads of `values_per_read` values."""
    cfg = Config(
        device_count=1, total_tags=6, base_port=15090,
        host="127.0.0.1", tag_group="Stress_250ms",
    )
    sim = Simulator(cfg)
    sim.plan = build_plan(cfg)
    dev = sim.stats.get(sim.plan[0].name)
    for _ in range(reads):
        dev.record(3, False, "192.0.2.1", duration_ms=duration_ms,
                   values_returned=values_per_read)
    for _ in range(errors):
        dev.record(3, False, "192.0.2.1", error=True, duration_ms=0.5)
    return sim


# ---------------------------------------------------------------------------
# Part 1 — derived metrics
# ---------------------------------------------------------------------------


class TestDerivedMetrics(unittest.TestCase):
    def test_effective_interval_at_full_efficiency(self):
        report = build_report(_sim_with_traffic(), 10.0, "x", {})
        self.assertEqual(report["derived"]["poll_efficiency_pct"], 100.0)
        # 250 ms group rate at 100% -> tags really update every 250 ms
        self.assertEqual(report["derived"]["effective_update_interval_ms"], 250.0)

    def test_effective_interval_below_rate(self):
        # Half the traffic over the same window -> 50% -> 500 ms real interval
        report = build_report(_sim_with_traffic(reads=20), 10.0, "x", {})
        self.assertEqual(report["derived"]["poll_efficiency_pct"], 50.0)
        self.assertEqual(report["derived"]["effective_update_interval_ms"], 500.0)

    def test_effective_interval_zero_efficiency_is_null(self):
        sim = _sim_with_traffic(reads=0, errors=0)
        report = build_report(sim, 10.0, "x", {})
        self.assertEqual(report["derived"]["poll_efficiency_pct"], 0.0)
        self.assertIsNone(report["derived"]["effective_update_interval_ms"])

    def test_avg_values_per_request(self):
        report = build_report(_sim_with_traffic(), 10.0, "x", {})
        # 320 values over 45 requests (40 reads + 4 errors + 0 writes here)
        totals = report["results"]["totals"]
        self.assertEqual(
            report["derived"]["avg_values_per_request"],
            round(totals["values_returned"] / totals["requests"], 2),
        )

    def test_avg_values_per_request_no_requests(self):
        report = build_report(_sim_with_traffic(reads=0, errors=0), 10.0, "x", {})
        self.assertIsNone(report["derived"]["avg_values_per_request"])

    def test_device_values_per_sec_spread(self):
        report = build_report(_sim_with_traffic(), 10.0, "x", {})
        self.assertEqual(report["derived"]["device_values_per_sec_min"], 32.0)
        self.assertEqual(report["derived"]["device_values_per_sec_max"], 32.0)


class TestBuckets(unittest.TestCase):
    def test_bucket_derivation_from_cumulative_counters(self):
        samples = [(0.0, 0), (5.0, 1000), (10.0, 1500), (15.0, 1500)]
        buckets = benchmark.compute_buckets(samples)
        self.assertEqual(
            buckets,
            [
                {"t_offset_s": 5.0, "values_read_per_sec": 200.0},
                {"t_offset_s": 10.0, "values_read_per_sec": 100.0},
                {"t_offset_s": 15.0, "values_read_per_sec": 0.0},
            ],
        )
        worst = min(b["values_read_per_sec"] for b in buckets)
        self.assertEqual(worst, 0.0)

    def test_buckets_reconcile_with_totals(self):
        samples = [(0.0, 0), (5.0, 700), (10.0, 2000)]
        buckets = benchmark.compute_buckets(samples)
        total = sum(
            b["values_read_per_sec"] * 5.0 for b in buckets
        )
        self.assertEqual(total, 2000)

    def test_buckets_skip_nonpositive_intervals(self):
        self.assertEqual(benchmark.compute_buckets([(0.0, 0), (0.0, 5)]), [])
        self.assertEqual(benchmark.compute_buckets([(0.0, 0)]), [])


# ---------------------------------------------------------------------------
# Part 2 — per-tag coverage
# ---------------------------------------------------------------------------


def _bank(tags=6):
    (device,) = build_plan(Config(device_count=1, total_tags=tags))
    return RegisterBank(device, rng_seed=1), device


class TestCoverage(unittest.TestCase):
    def test_no_reads_no_coverage(self):
        bank, _ = _bank()
        self.assertEqual(bank.coverage(), (0, 6))

    def test_full_cycle_read_covers_all(self):
        bank, device = _bank()
        bank.read("holding", 0, device.holding_size)
        bank.read("coil", 0, device.coil_size)
        bank.read("input", 0, device.input_size)
        bank.read("discrete", 0, device.discrete_size)
        self.assertEqual(bank.coverage(), (6, 6))

    def test_two_register_tag_needs_both_halves(self):
        bank, device = _bank()
        int32 = next(t for t in device.tags if t.kind == "int32")
        # Read only the first half of the int32: not covered.
        bank.read("holding", int32.address, 1)
        covered, _ = bank.coverage()
        self.assertEqual(covered, 0)
        # Read the second half too: now it counts (plus nothing else).
        bank.read("holding", int32.address + 1, 1)
        covered, _ = bank.coverage()
        self.assertEqual(covered, 1)

    def test_failed_read_does_not_mark(self):
        bank, device = _bank()
        with self.assertRaises(ValueError):
            bank.read("holding", device.holding_size, 1)
        self.assertEqual(bank.coverage(), (0, 6))

    def test_reset_clears_marks(self):
        bank, device = _bank()
        bank.read("holding", 0, device.holding_size)
        bank.reset_read_marks()
        self.assertEqual(bank.coverage(), (0, 6))

    def test_simulator_coverage_and_reset_stats(self):
        cfg = Config(device_count=1, total_tags=6, base_port=15090,
                     host="127.0.0.1")
        sim = Simulator(cfg)
        sim.plan = build_plan(cfg)
        bank = RegisterBank(sim.plan[0], rng_seed=1)
        sim._banks = {sim.plan[0].name: bank}
        bank.read("coil", 0, sim.plan[0].coil_size)
        cov = sim.coverage()
        self.assertEqual(cov["tags_total"], 6)
        self.assertEqual(cov["tags_read"], 1)  # only the coil tag
        self.assertEqual(cov["tags_never_read"], 5)
        self.assertEqual(cov["coverage_pct"], round(1 / 6 * 100, 2))
        sim.reset_stats()
        self.assertEqual(sim.coverage()["tags_read"], 0)

    def test_report_carries_coverage(self):
        cfg = Config(device_count=1, total_tags=6, base_port=15090,
                     host="127.0.0.1", tag_group="Stress_250ms")
        sim = Simulator(cfg)
        sim.plan = build_plan(cfg)
        bank = RegisterBank(sim.plan[0], rng_seed=1)
        sim._banks = {sim.plan[0].name: bank}
        bank.read("holding", 0, sim.plan[0].holding_size)
        report = build_report(sim, 10.0, "x", {})
        cov = report["results"]["coverage"]
        # holding covers int16 + int32 + float32 = 3 of 6 tags
        self.assertEqual(cov["tags_read"], 3)
        self.assertEqual(report["scorecard"]["coverage_pct"], 50.0)


# ---------------------------------------------------------------------------
# Part 4a — gateway ping p95 + heap parsing
# ---------------------------------------------------------------------------


class TestPingP95(unittest.TestCase):
    def test_p95_nearest_rank(self):
        samples = [{"ping_ms": float(v)} for v in range(1, 101)]
        summary = gateway.summarize(samples)
        self.assertEqual(summary["ping_ms_p95"], 95.0)
        self.assertEqual(summary["ping_ms_max"], 100.0)

    def test_p95_empty_is_none(self):
        self.assertIsNone(gateway.summarize([])["ping_ms_p95"])


class TestHeapParsing(unittest.TestCase):
    def test_jvm_sizes(self):
        self.assertEqual(gateway.parse_jvm_size_mb("12g"), 12288)
        self.assertEqual(gateway.parse_jvm_size_mb("512m"), 512)
        self.assertEqual(gateway.parse_jvm_size_mb("1048576k"), 1024)
        self.assertEqual(gateway.parse_jvm_size_mb("1073741824"), 1024)
        self.assertEqual(gateway.parse_jvm_size_mb("12288"), 0.01)  # bytes
        self.assertIsNone(gateway.parse_jvm_size_mb("lots"))
        self.assertIsNone(gateway.parse_jvm_size_mb(None))

    def test_heap_from_cmdline(self):
        cmdline = ("/usr/bin/java -Xms256m -Xmx12g "
                   "-Dignition.home=/opt/ignition -jar launcher.jar")
        self.assertEqual(gateway.parse_heap_from_cmdline(cmdline), (256, 12288))
        self.assertEqual(gateway.parse_heap_from_cmdline("java -jar x.jar"),
                         (None, None))

    def test_conf_wrapper_memory_form(self):
        # The Mini gateway's real Ignition 8.3 shape: Tanuki wrapper
        # memory properties, plain MB numbers, no -Xmx anywhere.
        conf = (
            "wrapper.java.initmemory=256\n"
            "wrapper.java.maxmemory=12288\n"
            "wrapper.java.additional.1=-Dfoo=bar\n"
        )
        self.assertEqual(gateway.parse_ignition_conf(conf), (256, 12288))

    def test_conf_additional_xmx_wins_over_maxmemory(self):
        conf = (
            "wrapper.java.initmemory=256\n"
            "wrapper.java.maxmemory=4096\n"
            "wrapper.java.additional.3=-Xmx8192m\n"
            "wrapper.java.additional.4=-Xms512m\n"
        )
        self.assertEqual(gateway.parse_ignition_conf(conf), (512, 8192))

    def test_conf_ignores_comments_and_junk(self):
        conf = "# wrapper.java.maxmemory=1\nwrapper.java.maxmemory=2048\njunk\n"
        self.assertEqual(gateway.parse_ignition_conf(conf), (None, 2048))
        self.assertEqual(gateway.parse_ignition_conf(""), (None, None))
        self.assertEqual(gateway.parse_ignition_conf(None), (None, None))

    def test_cmdline_reader_via_process_sampler(self):
        sampler = gateway.ProcessSampler(
            pid=4242,
            lister=lambda: [],
            raw_reader=lambda pid: {"jiffies": None, "rss_bytes": 1,
                                    "ps_cpu_pct": None},
            cmdline_reader=lambda pid: "java -Xmx4g -jar launcher.jar",
        )
        self.assertEqual(sampler.cmdline(), "java -Xmx4g -jar launcher.jar")
        self.assertEqual(
            gateway.parse_heap_from_cmdline(sampler.cmdline()), (None, 4096)
        )


class TestGatewayConfig(unittest.TestCase):
    GWINFO = {
        "version": "8.3.10",
        "os": "Linux",
        "runtime_version": "17.0.20.1",
        "redundancy_status": "Independent",
        "platform_name": "Ignition-htch-runtime",
    }

    def test_cmdline_heap_wins_and_is_the_source(self):
        cfg = gateway.build_gateway_config(
            gwinfo=self.GWINFO,
            cmdline="java -Xms256m -Xmx12g",
            conf_text="wrapper.java.maxmemory=4096\n",
            host={"cpu_count": 4, "total_ram_bytes": 16 * 1024 ** 3},
        )
        self.assertEqual(cfg["heap_max_mb"], 12288)
        self.assertEqual(cfg["heap_init_mb"], 256)
        self.assertEqual(cfg["heap_source"], "process-cmdline")
        self.assertEqual(cfg["version"], "8.3.10")
        self.assertEqual(cfg["host_cpu_count"], 4)
        self.assertEqual(cfg["host_ram_bytes"], 16 * 1024 ** 3)

    def test_conf_heap_source(self):
        cfg = gateway.build_gateway_config(
            gwinfo=self.GWINFO,
            conf_text="wrapper.java.initmemory=256\nwrapper.java.maxmemory=12288\n",
        )
        self.assertEqual(cfg["heap_max_mb"], 12288)
        self.assertEqual(cfg["heap_source"], "ignition.conf")
        self.assertIsNone(cfg["host_cpu_count"])

    def test_no_heap_anywhere_is_null_not_guessed(self):
        cfg = gateway.build_gateway_config(gwinfo=self.GWINFO)
        self.assertIsNone(cfg["heap_max_mb"])
        self.assertIsNone(cfg["heap_init_mb"])
        self.assertIsNone(cfg["heap_source"])

    def test_meminfo_total(self):
        text = "MemTotal:       16384000 kB\nMemFree:         1000 kB\n"
        self.assertEqual(
            gateway.parse_meminfo_total_bytes(text), 16384000 * 1024
        )
        self.assertIsNone(gateway.parse_meminfo_total_bytes("nope"))


# ---------------------------------------------------------------------------
# Part 3 — scorecard + verdict
# ---------------------------------------------------------------------------


def _report_dict(eff=25.0, sim_p95=0.2, gw_summary=None, with_gw=True):
    report = {
        "report_version": 1,
        "label": "x",
        "generated_at": "2026-12-08T00:00:00+00:00",
        "profile": {"device_count": 1, "total_tags": 6, "base_port": 502,
                    "tag_group": "Stress_250ms", "tag_group_rate_ms": 250,
                    "value_update_ms": 250, "duration_seconds": 60.0,
                    "target_tag_updates_per_sec": 24.0,
                    "values_per_poll_cycle": 8},
        "simulator_host": {"hostname": "h", "platform": "p", "python": "3",
                           "cpu_count": 4},
        "gateway": {},
        "results": {
            "totals": {"requests": 100, "reads": 100, "writes": 0,
                       "errors": 0, "values_returned": 480,
                       "values_written": 0,
                       "latency_ms": {"avg": 0.1, "p95": sim_p95, "max": 1.0}},
            "devices": [],
            "coverage": {"tags_total": 6, "tags_read": 6,
                         "tags_never_read": 0, "coverage_pct": 100.0},
        },
        "derived": {"avg_requests_per_sec": 1.67, "values_read_per_sec": 8.0,
                    "values_written_per_sec": 0.0, "poll_efficiency_pct": eff,
                    "effective_update_interval_ms": 1000.0,
                    "avg_values_per_request": 4.8,
                    "error_rate_pct": 0.0, "requests_per_tag_per_sec": 0.28},
        "definitions": {},
    }
    if with_gw:
        report["gateway_performance"] = {
            "summary": gw_summary if gw_summary is not None else {},
            "samples": [],
        }
    return report


class TestVerdict(unittest.TestCase):
    def test_keeping_up(self):
        self.assertEqual(
            compute_verdict(_report_dict(eff=99.5)),
            "Keeping up: the gateway sustained the configured rate.",
        )

    def test_gateway_bound_cpu(self):
        verdict = compute_verdict(_report_dict(
            eff=25.0, gw_summary={"proc_cpu_pct_avg": 450.0,
                                  "proc_cpu_pct_peak": 520.0}))
        self.assertTrue(verdict.startswith("Gateway-bound: gateway CPU saturated"))
        self.assertIn("simulator latency stayed under 1 ms", verdict)

    def test_gateway_bound_ping_when_no_process(self):
        verdict = compute_verdict(_report_dict(
            eff=25.0, gw_summary={"ping_ms_p95": 80.0, "ping_ms_max": 120.0}))
        self.assertTrue(verdict.startswith("Gateway-bound: gateway StatusPing p95"))

    def test_gateway_bound_inferred_without_any_gateway_data(self):
        verdict = compute_verdict(_report_dict(eff=25.0, with_gw=False))
        self.assertTrue(verdict.startswith("Gateway-bound (inferred)"))
        self.assertIn("gateway CPU not visible from this host", verdict)

    def test_simulator_not_negligible_refuses_attribution(self):
        verdict = compute_verdict(_report_dict(
            eff=25.0, sim_p95=5.0,
            gw_summary={"proc_cpu_pct_avg": 450.0}))
        self.assertTrue(verdict.startswith("Below rate"))
        self.assertIn("cannot be attributed to the gateway alone", verdict)

    def test_below_rate_cpu_not_saturated(self):
        verdict = compute_verdict(_report_dict(
            eff=25.0, gw_summary={"proc_cpu_pct_avg": 100.0}))
        self.assertIn("gateway CPU was not saturated", verdict)

    def test_no_efficiency_no_verdict(self):
        report = _report_dict()
        report["derived"]["poll_efficiency_pct"] = None
        self.assertIsNone(compute_verdict(report))

    def test_no_traffic_verdict(self):
        report = _report_dict(eff=0.0)
        report["results"]["totals"]["requests"] = 0
        self.assertTrue(compute_verdict(report).startswith("No traffic"))


class TestScorecardRender(unittest.TestCase):
    def test_scorecard_first_with_sparse_fields(self):
        report = _report_dict(eff=25.0, gw_summary={
            "proc_cpu_pct_peak": 520.0, "proc_rss_bytes_peak": 1 << 30,
            "ping_ms_p95": 12.5, "proc_cpu_pct_avg": 450.0})
        report["scorecard"] = build_scorecard(report)
        md = render_markdown(report)
        self.assertLess(md.index("## Scorecard"), md.index("## Profile"))
        self.assertIn("**Verdict:**", md)
        self.assertNotIn("Worst-window values/s", md)  # no buckets recorded
        self.assertIn("Tag coverage", md)
        self.assertIn("Gateway ping p95", md)

    def test_scorecard_rows_absent_when_data_absent(self):
        report = _report_dict(eff=100.0, with_gw=False)
        report["scorecard"] = build_scorecard(report)
        md = render_markdown(report)
        scorecard_section = md.split("## Profile")[0]
        self.assertNotIn("Gateway CPU peak", scorecard_section)
        self.assertNotIn("Worst-window values/s", scorecard_section)
        self.assertIn("Values read/s", scorecard_section)

    def test_gateway_config_table_in_markdown(self):
        report = _report_dict(eff=100.0, with_gw=False)
        report["gateway_config"] = gateway.build_gateway_config(
            gwinfo=TestGatewayConfig.GWINFO,
            conf_text="wrapper.java.maxmemory=12288\n",
            host={"cpu_count": 8, "total_ram_bytes": 32 * 1024 ** 3},
        )
        md = render_markdown(report)
        self.assertIn("### Gateway configuration", md)
        self.assertIn("| Version | 8.3.10 |", md)
        self.assertIn("| Java | 17.0.20.1 |", md)
        self.assertIn("Heap max", md)
        self.assertIn("12,288 MB (from ignition.conf)", md)
        self.assertIn("| Host RAM | 32.00 GiB |", md)

    def test_finalize_recomputes_after_attachments(self):
        from modbus_stress.report import finalize_scorecard
        report = _report_dict(eff=25.0, with_gw=False)
        report["scorecard"] = build_scorecard(report)
        self.assertIsNone(report["scorecard"]["gateway_cpu_pct_peak"])
        report["gateway_performance"] = {
            "summary": {"proc_cpu_pct_peak": 400.0, "proc_cpu_pct_avg": 350.0},
            "samples": [],
        }
        report["derived"]["worst_bucket_values_per_sec"] = 5.5
        finalize_scorecard(report)
        self.assertEqual(report["scorecard"]["gateway_cpu_pct_peak"], 400.0)
        self.assertEqual(report["scorecard"]["worst_bucket_values_per_sec"], 5.5)
        self.assertTrue(
            report["scorecard"]["verdict"].startswith("Gateway-bound"))


# ---------------------------------------------------------------------------
# Old-report compatibility
# ---------------------------------------------------------------------------


class TestOldReportCompatibility(unittest.TestCase):
    def _old_report(self):
        """A chunk-G-era report: no scorecard, no new derived keys,
        no coverage, no buckets, gateway summary without p95."""
        report = _report_dict(eff=25.0, gw_summary={
            "ping_ms_avg": 3.0, "ping_ms_max": 9.0,
            "proc_cpu_pct_avg": 450.0, "proc_cpu_pct_peak": 500.0,
            "proc_rss_bytes_avg": 100, "proc_rss_bytes_peak": 200,
            "trial_seconds_start": 100, "trial_seconds_end": 40})
        for key in ("effective_update_interval_ms", "avg_values_per_request",
                    "device_values_per_sec_min", "device_values_per_sec_max",
                    "worst_bucket_values_per_sec"):
            report["derived"].pop(key, None)
        report["results"].pop("coverage", None)
        return report

    def test_old_report_renders(self):
        md = render_markdown(self._old_report())
        self.assertIn("## Scorecard", md)  # computed on the fly
        self.assertIn("## Headline results", md)

    def test_old_report_compare_runs(self):
        old = self._old_report()
        new = build_report(_sim_with_traffic(), 10.0, "new", {})
        # Align profiles so compare treats them as the same shape.
        new["profile"].update(old["profile"])
        with tempfile.TemporaryDirectory() as tmp:
            a = Path(tmp) / "a.json"
            b = Path(tmp) / "b.json"
            a.write_text(json.dumps(old), encoding="utf-8")
            b.write_text(json.dumps(new), encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                rc = benchmark.compare_reports(str(a), str(b))
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("Poll efficiency %", text)
        # New-only metrics are skipped, not crashed on.
        self.assertNotIn("Effective update interval", text)


if __name__ == "__main__":
    unittest.main()
