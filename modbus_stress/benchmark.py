"""Benchmark runner + report comparison CLI.

Run a measured benchmark against a running simulator:

    python -m modbus_stress.benchmark --label ipc-a --duration 60 \
        --gateway-label "IPC A" --gateway-version "8.3.10" \
        --gateway-host 192.168.1.50 --out reports/

Flow: check the simulator is running, zero its stats, wait the
duration, then download the report JSON and save it plus a locally
rendered Markdown twin under <out>/<timestamp>-<label>.{json,md}
(rendering locally from the same dict keeps the pair consistent —
the server's /api/report.md renders a second, separately-timestamped
build). Afterwards it best-effort POSTs the report JSON to the
simulator's own report store (``POST /api/reports``) so the run shows
up in the dashboard's Reports section; a failed upload only warns.

With ``--gateway-url`` set, the gateway under test is also sampled
for the whole duration (StatusPing state/latency, trial clock, and
same-host CPU/RSS of the gateway's Java process — located by
``--gateway-process`` command-line match or ``--gateway-pid``; see
modbus_stress.gateway) and the report gains a
``gateway_performance`` section. Without it, reports are exactly
as before.

During the window the runner also polls the simulator's cumulative
counters every 5 s, so the report carries ``throughput_buckets``
(how throughput held up over time) and a ``worst_bucket_values_per_sec``.
With ``--gateway-url`` or ``--gateway-conf PATH`` (the gateway's
ignition.conf), a ``gateway_config`` block records the gateway's
version/Java/OS and its configured heap (process -Xmx/-Xms first,
then the conf's wrapper memory properties). Every report ends with
a ``scorecard`` — the concise headline metrics plus a one-line
verdict — recomputed over the complete report before saving.

Compare two saved reports (no simulator contact):

    python -m modbus_stress.benchmark --compare a.json b.json

prints a side-by-side Markdown table and warns loudly when the two
profiles differ — those runs are NOT apples-to-apples.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import gateway as gateway_mod
from . import report as report_mod

# Profile fields that must match for a comparison to be apples-to-apples.
_PROFILE_KEYS = ("device_count", "total_tags", "tag_group", "base_port")
# Throughput buckets: the measurement window is sliced into intervals
# of this length; each bucket's rate comes from the simulator's
# cumulative values_returned counter, so buckets always reconcile
# with the run totals.
BUCKET_INTERVAL_S = 5.0


def compute_buckets(samples) -> list[dict]:
    """Bucket rates from [(t_offset_s, cumulative_values), ...].

    Each bucket covers (prev_t, t] and carries the values/sec achieved
    across it. Non-positive intervals are skipped."""
    buckets = []
    for (t0, v0), (t1, v1) in zip(samples, samples[1:]):
        dt = t1 - t0
        if dt <= 0:
            continue
        buckets.append({
            "t_offset_s": round(t1, 3),
            "values_read_per_sec": round((v1 - v0) / dt, 2),
        })
    return buckets
# Measured durations never match to the millisecond; two runs count as
# the same duration when they are within this tolerance.
_DURATION_TOLERANCE_S = 1.0
_DURATION_TOLERANCE_FRAC = 0.02


def _http(base: str, method: str, path: str):
    req = urllib.request.Request(base.rstrip("/") + path, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except urllib.error.URLError as exc:
        raise SystemExit(f"cannot reach simulator at {base}: {exc.reason}")


def _http_json(base: str, method: str, path: str):
    status, body = _http(base, method, path)
    try:
        return status, json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return status, {}


def _slug(label: str) -> str:
    # The filename scheme lives in report.py (report_stem/slugify_label);
    # this stays as a thin delegate so nothing forks it.
    return report_mod.slugify_label(label)


def _upload_report(base: str, report: dict) -> None:
    """Best-effort POST of the report to the simulator's report store.

    A failed upload warns but never fails the run — the local files
    are the record; the server copy just makes the report visible on
    the dashboard.
    """
    url = base.rstrip("/") + "/api/reports"
    req = urllib.request.Request(
        url,
        data=json.dumps(report).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        print(f"uploaded:         report '{payload.get('id')}' on the simulator "
              f"(dashboard Reports section)")
    except Exception as exc:  # HTTPError, URLError, bad JSON, ...
        print(f"warning: could not upload report to {url}: {exc} "
              f"(local files are saved; the run is unaffected)",
              file=sys.stderr)


class MeasureError(Exception):
    """A benchmark measurement could not be taken (bad simulator
    state, unreachable endpoint, ...). The CLI turns this into its
    usual ``error: ...`` + exit 2; the capacity sweep turns it into
    a failed step."""


def measure(sim: str, duration: float, label: str,
            gateway_label: str | None = None,
            gateway_version: str | None = None,
            gateway_host: str | None = None,
            gateway_url: str | None = None,
            gateway_process: str = "ignition",
            gateway_pid: int | None = None,
            gateway_sample_interval: float = 2.0,
            gateway_conf: str | None = None,
            log=print) -> dict:
    """Take one benchmark measurement against a running simulator and
    return the complete report dict (scorecard finalised, nothing
    saved or uploaded). This is the single measurement path: the CLI
    below wraps it with file saving + upload, and the capacity sweep
    (modbus_stress.sweep) calls it once per step. Raises MeasureError
    when the measurement cannot be taken."""
    status, data = _http_json(sim, "GET", "/api/status")
    if status != 200:
        raise MeasureError(f"GET /api/status returned HTTP {status}")
    if not data.get("running"):
        raise MeasureError(
            "simulator is not running — start it first "
            "(POST /api/start or the dashboard), then re-run."
        )

    status, _ = _http(sim, "POST", "/api/stats/reset")
    if status != 200:
        raise MeasureError(f"POST /api/stats/reset returned HTTP {status}")

    sampler = None
    if gateway_url:
        sampler = gateway_mod.GatewaySampler(
            gateway_url=gateway_url,
            process_match=gateway_process,
            process_pid=gateway_pid,
            interval=gateway_sample_interval,
        )
        sampler.start()
        log(f"sampling gateway {gateway_url} every "
            f"{gateway_sample_interval}s during the run ...")

    log(f"benchmark '{label}': measuring for {duration}s ...")
    # Poll the sim's cumulative counters every BUCKET_INTERVAL_S so the
    # report can show throughput over time, not just the run average.
    # Stats were reset above, so the series starts at (0, 0). A failed
    # poll just skips that bucket boundary — never fails the run.
    stat_samples = [(0.0, 0)]
    started = time.monotonic()
    try:
        while True:
            remaining = duration - (time.monotonic() - started)
            if remaining <= 0:
                break
            time.sleep(min(BUCKET_INTERVAL_S, remaining))
            elapsed = time.monotonic() - started
            try:
                status, sdata = _http_json(sim, "GET", "/api/stats")
            except (Exception, SystemExit):
                continue
            if status == 200:
                values = (sdata.get("totals") or {}).get("values_returned")
                if isinstance(values, (int, float)):
                    stat_samples.append((elapsed, values))
    finally:
        if sampler is not None:
            sampler.stop()
    buckets = compute_buckets(stat_samples)

    params = {"label": label}
    if gateway_label:
        params["gateway_label"] = gateway_label
    if gateway_version:
        params["gateway_version"] = gateway_version
    if gateway_host:
        params["gateway_host"] = gateway_host
    query = urllib.parse.urlencode(params)

    status, report = _http_json(sim, "GET", f"/api/report?{query}")
    if status != 200:
        raise MeasureError(f"GET /api/report returned HTTP {status}")

    if sampler is not None:
        report["gateway_performance"] = sampler.section()
        gw_summary = report["gateway_performance"]["summary"]
        log(f"gateway ping:     avg {gw_summary['ping_ms_avg']} ms / "
            f"max {gw_summary['ping_ms_max']} ms (StatusPing)")
        log(f"gateway process:  cpu avg {gw_summary['proc_cpu_pct_avg']}% / "
            f"peak {gw_summary['proc_cpu_pct_peak']}%, "
            f"rss peak {gw_summary['proc_rss_bytes_peak']} bytes "
            f"(same-host sampling)")

    if buckets:
        report["throughput_buckets"] = buckets
        report["derived"]["worst_bucket_values_per_sec"] = min(
            b["values_read_per_sec"] for b in buckets
        )

    if gateway_url or gateway_conf:
        config_sampler = sampler or gateway_mod.GatewaySampler(
            gateway_url=None,
            process_match=gateway_process,
            process_pid=gateway_pid,
        )
        report["gateway_config"] = config_sampler.gateway_config(
            conf_path=gateway_conf
        )
        gw_cfg = report["gateway_config"]
        log(f"gateway config:   version {gw_cfg.get('version')}, "
            f"heap max {gw_cfg.get('heap_max_mb')} MB "
            f"(source: {gw_cfg.get('heap_source')})")

    # Buckets / gateway sections change the headline picture — rebuild
    # the scorecard + verdict over the complete report before saving.
    report_mod.finalize_scorecard(report)
    return report


def run_benchmark(args) -> int:
    try:
        report = measure(
            args.sim,
            duration=args.duration,
            label=args.label,
            gateway_label=args.gateway_label,
            gateway_version=args.gateway_version,
            gateway_host=args.gateway_host,
            gateway_url=args.gateway_url,
            gateway_process=args.gateway_process,
            gateway_pid=args.gateway_pid,
            gateway_sample_interval=args.gateway_sample_interval,
            gateway_conf=args.gateway_conf,
        )
    except MeasureError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = report_mod.report_stem(report)
    json_path = out_dir / f"{stem}.json"
    md_path = out_dir / f"{stem}.md"
    json_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    md_path.write_text(report_mod.render_markdown(report), encoding="utf-8")

    totals = report["results"]["totals"]
    derived = report["derived"]
    latency = totals["latency_ms"]
    print(f"label:            {report['label']}")
    print(f"duration:         {report['profile']['duration_seconds']}s")
    print(f"requests:         {totals['requests']} "
          f"({derived['avg_requests_per_sec']}/s avg)")
    print(f"values read/s:    {derived['values_read_per_sec']}")
    print(f"poll efficiency:  {derived['poll_efficiency_pct']}%")
    print(f"effective interval: {derived.get('effective_update_interval_ms')} ms "
          f"(configured {report['profile']['tag_group_rate_ms']} ms)")
    if derived.get("worst_bucket_values_per_sec") is not None:
        print(f"worst 5s window:  {derived['worst_bucket_values_per_sec']} values/s")
    coverage = (report.get("results") or {}).get("coverage") or {}
    if coverage.get("coverage_pct") is not None:
        print(f"tag coverage:     {coverage['coverage_pct']}% "
              f"({coverage['tags_read']}/{coverage['tags_total']} tags read)")
    print(f"errors:           {totals['errors']} ({derived['error_rate_pct']}%)")
    verdict = (report.get("scorecard") or {}).get("verdict")
    if verdict:
        print(f"verdict:          {verdict}")
    print(f"latency ms:       avg {latency['avg']} / p95 {latency['p95']} "
          f"/ max {latency['max']}")
    print(f"saved:            {json_path}")
    print(f"saved:            {md_path}")
    _upload_report(args.sim, report)
    return 0


def _profiles_match(a: dict, b: dict) -> list[str]:
    """Return the list of profile mismatches (empty = apples-to-apples)."""
    problems = []
    pa, pb = a.get("profile", {}), b.get("profile", {})
    for key in _PROFILE_KEYS:
        if pa.get(key) != pb.get(key):
            problems.append(f"{key}: {pa.get(key)!r} != {pb.get(key)!r}")
    da, db = pa.get("duration_seconds"), pb.get("duration_seconds")
    if isinstance(da, (int, float)) and isinstance(db, (int, float)):
        tolerance = max(_DURATION_TOLERANCE_S, _DURATION_TOLERANCE_FRAC * max(da, db))
        if abs(da - db) > tolerance:
            problems.append(f"duration_seconds: {da} != {db}")
    else:
        problems.append(f"duration_seconds: {da!r} != {db!r}")
    return problems


def compare_reports(path_a: str, path_b: str) -> int:
    try:
        a = json.loads(Path(path_a).read_text(encoding="utf-8"))
        b = json.loads(Path(path_b).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"error: cannot load report: {exc}", file=sys.stderr)
        return 2

    problems = _profiles_match(a, b)
    if problems:
        print("=" * 70)
        print("WARNING: THESE RUNS ARE NOT APPLES-TO-APPLES — profiles differ:")
        for problem in problems:
            print(f"  - {problem}")
        print("Compare only runs with the same devices, tags, tag group")
        print("and duration if you want a fair gateway comparison.")
        print("=" * 70)
        print()

    def fmt(v, digits=2):
        if isinstance(v, float):
            return f"{v:,.{digits}f}"
        if isinstance(v, int):
            return f"{v:,}"
        return str(v)

    def row(name, fa, fb, digits=2):
        print(f"| {name} | {fmt(fa(a), digits)} | {fmt(fb(b), digits)} |")

    def prof(r, key):
        return r["profile"][key]

    def tot(r, key):
        return r["results"]["totals"][key]

    def der(r, key):
        return (r.get("derived") or {}).get(key)

    def lat(r, key):
        return r["results"]["totals"]["latency_ms"][key]

    print(f"| Metric | {a.get('label', path_a)} | {b.get('label', path_b)} |")
    print("|---|---|---|")
    row("Gateway", lambda r: (r.get("gateway") or {}).get("label", "—"),
        lambda r: (r.get("gateway") or {}).get("label", "—"))
    row("Gateway version", lambda r: (r.get("gateway") or {}).get("version", "—"),
        lambda r: (r.get("gateway") or {}).get("version", "—"))
    row("Duration (s)", lambda r: prof(r, "duration_seconds"),
        lambda r: prof(r, "duration_seconds"))
    row("Devices", lambda r: prof(r, "device_count"), lambda r: prof(r, "device_count"))
    row("Total tags", lambda r: prof(r, "total_tags"), lambda r: prof(r, "total_tags"))
    row("Tag group", lambda r: prof(r, "tag_group"), lambda r: prof(r, "tag_group"))
    row("Total requests", lambda r: tot(r, "requests"), lambda r: tot(r, "requests"))
    row("Avg requests/s", lambda r: der(r, "avg_requests_per_sec"),
        lambda r: der(r, "avg_requests_per_sec"))
    row("Values read", lambda r: tot(r, "values_returned"),
        lambda r: tot(r, "values_returned"))
    row("Values read/s", lambda r: der(r, "values_read_per_sec"),
        lambda r: der(r, "values_read_per_sec"))
    row("Poll efficiency %", lambda r: der(r, "poll_efficiency_pct"),
        lambda r: der(r, "poll_efficiency_pct"))

    def orow(name, fa, fb, digits=2):
        """Row printed only when BOTH reports carry the metric
        (newer derived fields are absent from older reports)."""
        va, vb = fa(a), fb(b)
        if va is None or vb is None:
            return
        print(f"| {name} | {fmt(va, digits)} | {fmt(vb, digits)} |")

    orow("Effective update interval (ms)",
         lambda r: der(r, "effective_update_interval_ms"),
         lambda r: der(r, "effective_update_interval_ms"))
    orow("Avg values/request", lambda r: der(r, "avg_values_per_request"),
         lambda r: der(r, "avg_values_per_request"))
    orow("Worst-window values/s",
         lambda r: der(r, "worst_bucket_values_per_sec"),
         lambda r: der(r, "worst_bucket_values_per_sec"))
    orow("Tag coverage %",
         lambda r: ((r.get("results") or {}).get("coverage") or {}).get("coverage_pct"),
         lambda r: ((r.get("results") or {}).get("coverage") or {}).get("coverage_pct"))
    row("Errors", lambda r: tot(r, "errors"), lambda r: tot(r, "errors"))
    row("Error rate %", lambda r: der(r, "error_rate_pct"),
        lambda r: der(r, "error_rate_pct"), digits=3)
    row("Latency avg (ms)", lambda r: lat(r, "avg"), lambda r: lat(r, "avg"), digits=3)
    row("Latency p95 (ms)", lambda r: lat(r, "p95"), lambda r: lat(r, "p95"), digits=3)
    row("Latency max (ms)", lambda r: lat(r, "max"), lambda r: lat(r, "max"), digits=3)

    def gw_summary(r):
        return (r.get("gateway_performance") or {}).get("summary") or {}

    ga, gb = gw_summary(a), gw_summary(b)
    if ga and gb:
        def gw(r, key):
            value = gw_summary(r).get(key)
            return value if value is not None else "—"

        row("Gateway ping avg (ms)", lambda r: gw(r, "ping_ms_avg"),
            lambda r: gw(r, "ping_ms_avg"), digits=3)
        row("Gateway ping p95 (ms)", lambda r: gw(r, "ping_ms_p95"),
            lambda r: gw(r, "ping_ms_p95"), digits=3)
        row("Gateway process CPU avg %", lambda r: gw(r, "proc_cpu_pct_avg"),
            lambda r: gw(r, "proc_cpu_pct_avg"))
        row("Gateway process CPU peak %", lambda r: gw(r, "proc_cpu_pct_peak"),
            lambda r: gw(r, "proc_cpu_pct_peak"))
        row("Gateway process RSS peak (bytes)", lambda r: gw(r, "proc_rss_bytes_peak"),
            lambda r: gw(r, "proc_rss_bytes_peak"))
        row("Gateway ping max (ms)", lambda r: gw(r, "ping_ms_max"),
            lambda r: gw(r, "ping_ms_max"), digits=3)
    elif ga or gb:
        labelled = a if ga else b
        print()
        print(f"Note: gateway performance data is present in only one "
              f"report ({labelled.get('label', '?')}) — gateway "
              f"performance is not compared.")
    if not problems:
        print()
        print("Profiles match — this comparison is apples-to-apples.")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="modbus_stress.benchmark",
        description="Run a measured Modbus stress benchmark and save a "
                    "comparable report, or compare two saved reports.",
    )
    p.add_argument("--sim", default="http://127.0.0.1:8080",
                   help="simulator base URL (default http://127.0.0.1:8080)")
    p.add_argument("--duration", type=float, default=60.0,
                   help="measurement duration in seconds (default 60)")
    p.add_argument("--label", default="run",
                   help="report label, e.g. the gateway/PC name (default 'run')")
    p.add_argument("--gateway-label", default=None)
    p.add_argument("--gateway-version", default=None)
    p.add_argument("--gateway-host", default=None)
    p.add_argument("--gateway-url", default=None,
                   help="base URL of the gateway under test (e.g. "
                        "http://127.0.0.1:8088); when set, the gateway is "
                        "sampled during the run and the report gains a "
                        "gateway_performance section")
    p.add_argument("--gateway-process", default="ignition",
                   help="command-line substring used to locate the "
                        "gateway's process on this host for CPU/RSS "
                        "sampling (default 'ignition'; Java processes "
                        "are preferred when several match)")
    p.add_argument("--gateway-pid", type=int, default=None,
                   help="explicit gateway process pid to sample "
                        "(overrides --gateway-process)")
    p.add_argument("--gateway-sample-interval", type=float, default=2.0,
                   help="gateway sampling interval in seconds (default 2)")
    p.add_argument("--gateway-conf", default=None,
                   help="path to the gateway's ignition.conf; its heap "
                        "settings (wrapper.java.maxmemory/initmemory or "
                        "-Xmx/-Xms in wrapper.java.additional.*) are "
                        "recorded in the report's gateway_config")
    p.add_argument("--out", default="reports", help="output directory (default reports/)")
    p.add_argument("--compare", nargs=2, metavar=("A.json", "B.json"),
                   help="compare two saved report JSONs and exit "
                        "(does not contact the simulator)")
    return p


def main(argv=None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.compare:
        return compare_reports(args.compare[0], args.compare[1])
    return run_benchmark(args)


if __name__ == "__main__":
    sys.exit(main())
