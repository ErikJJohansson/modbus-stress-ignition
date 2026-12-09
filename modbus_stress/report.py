"""Benchmark reports for apples-to-apples gateway comparisons.

A report captures one measured run: the exact simulator profile, the
host that ran the simulator, free-form info about the gateway under
test, the raw stats snapshot, and derived rates. Two reports with the
same profile (devices, tags, tag group, duration) are directly
comparable even when different industrial PCs hosted the gateway —
that is the whole point, so the math is defined here once and the
definitions travel inside every report.

Honesty notes (also embedded in each report under "definitions"):
- Modbus reads batch many registers per request, so "requests" is not
  "tag updates". The report therefore counts *values*: every register
  or bit a read returned. A tag's poll returns ``registers`` values
  (int16 1, int32/float32 2, coil/discrete/input 1), so one full poll
  of every tag returns ``values_per_poll_cycle`` values.
- ``values_read_per_sec`` is values_returned / measured duration.
- ``poll_efficiency_pct`` compares achieved values/sec against what
  one full poll cycle per tag-group interval would deliver:
  efficiency = values_read_per_sec * cycle_seconds /
  values_per_poll_cycle * 100. 100% means the gateway sustained the
  full tag set at the configured tag-group rate for the whole run.
"""

from __future__ import annotations

import os
import platform
import re
import socket
from datetime import datetime, timezone

from .faults import describe_fault
from .plan import TAG_GROUPS, build_plan

REPORT_VERSION = 1

# Top-level keys every report dict produced by build_report carries.
# The web layer requires these before it will store an uploaded report.
REQUIRED_KEYS = (
    "report_version",
    "label",
    "generated_at",
    "profile",
    "simulator_host",
    "gateway",
    "results",
    "derived",
    "definitions",
)


def slugify_label(label: str) -> str:
    """Filesystem-safe slug for a report label (benchmark filename scheme)."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(label)).strip("-")
    return slug or "run"


def report_stem(report: dict) -> str:
    """Filename stem for a report: ``<YYYYMMDDTHHMMSSZ>-<label slug>``.

    The timestamp comes from the report's own ``generated_at`` (UTC),
    so the benchmark CLI, an upload to the web server, and a file
    dropped into the reports directory all name the same run the
    same way. This is the one filename scheme — do not fork it.
    """
    generated = str(report.get("generated_at") or "")
    try:
        moment = datetime.fromisoformat(generated.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        stamp = moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    except ValueError:
        stamp = "unknown-time"
    return f"{stamp}-{slugify_label(report.get('label') or 'run')}"

_GROUP_RATES = dict(TAG_GROUPS)
_GROUP_RATES["Default"] = 1000  # Ignition's built-in tag group

DEFINITIONS = {
    "values_returned": (
        "Total registers/bits returned by successful reads "
        "(FC1/2: bit quantity; FC3/4: register quantity)."
    ),
    "values_written": (
        "Total registers/bits accepted by successful writes "
        "(FC5/6: 1; FC15: bit quantity; FC16: register quantity)."
    ),
    "values_per_poll_cycle": (
        "Sum over all tags of the values one poll of that tag returns "
        "(int16 1, int32/float32 2, coil/discrete/input16 1)."
    ),
    "values_read_per_sec": "values_returned / duration_seconds.",
    "target_tag_updates_per_sec": "total_tags * 1000 / tag_group_rate_ms.",
    "poll_efficiency_pct": (
        "values_read_per_sec * (tag_group_rate_ms / 1000) / "
        "values_per_poll_cycle * 100. 100% = the gateway polled every "
        "tag once per tag-group interval for the entire run."
    ),
    "error_rate_pct": "errors / requests * 100.",
    "effective_update_interval_ms": (
        "tag_group_rate_ms / (poll_efficiency_pct / 100): the average "
        "interval at which each tag was actually refreshed. Null when "
        "efficiency is 0 (nothing was delivered to average over)."
    ),
    "avg_values_per_request": (
        "values_returned / requests: how many registers/bits the "
        "gateway's reads carried on average — the driver's request "
        "packing fingerprint."
    ),
    "device_values_per_sec_min_max": (
        "Slowest/fastest device's values_returned / duration: whether "
        "the load was shared evenly or one device lagged."
    ),
    "worst_bucket_values_per_sec": (
        "Lowest values/sec of any 5 s bucket in the run (buckets are "
        "derived from the simulator's cumulative counters by the "
        "benchmark CLI). Catches fading throughput — throttling, GC "
        "pauses — that a single run average hides."
    ),
    "coverage": (
        "Per-tag read coverage for the window: a tag counts as read "
        "when every register it occupies was read at least once since "
        "the last stats reset."
    ),
    "requests_per_tag_per_sec": "(requests / duration_seconds) / total_tags.",
    "latency_ms": (
        "Simulator-side request processing time (full request read to "
        "response written), avg/p95/max over a bounded reservoir of "
        "the last 10,000 requests per device. This measures the "
        "simulator, not gateway or network latency."
    ),
}


def tag_group_rate_ms(tag_group: str) -> int:
    return _GROUP_RATES.get(tag_group, 1000)


def values_per_poll_cycle(plans) -> int:
    return sum(tag.registers for plan in plans for tag in plan.tags)


def build_report(sim, duration_seconds: float, label: str, gateway_info: dict) -> dict:
    """Assemble the report dict for a simulator's current stats window.

    ``duration_seconds`` is the measured length of the window the
    stats cover (time since start() / last reset_stats()).
    """
    cfg = sim.config
    plans = list(sim.plan) if getattr(sim, "plan", None) else build_plan(cfg)
    snapshot = sim.stats.snapshot_all(plans)
    coverage_fn = getattr(sim, "coverage", None)
    if callable(coverage_fn):
        try:
            snapshot["coverage"] = coverage_fn()
        except Exception:
            pass  # coverage is additive; never fail a report over it
    totals = snapshot["totals"]

    duration = max(float(duration_seconds), 0.0)
    rate_ms = tag_group_rate_ms(cfg.tag_group)
    cycle_seconds = rate_ms / 1000.0
    vpc = values_per_poll_cycle(plans)
    requests = totals["requests"]
    values_read = totals["values_returned"]

    def per_sec(amount: float) -> float:
        return round(amount / duration, 2) if duration > 0 else 0.0

    values_read_per_sec = per_sec(values_read)
    efficiency = (
        round(values_read_per_sec * cycle_seconds / vpc * 100, 2) if vpc else 0.0
    )
    # The real average refresh interval per tag: at 100% efficiency it
    # equals the tag-group rate; at 25% tags actually update 4x slower.
    effective_interval = (
        round(rate_ms * 100.0 / efficiency, 2) if efficiency > 0 else None
    )
    device_rates = [per_sec(d["values_returned"]) for d in snapshot["devices"]]

    report = {
        "report_version": REPORT_VERSION,
        "label": label,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "profile": {
            "device_count": cfg.device_count,
            "total_tags": cfg.total_tags,
            "base_port": cfg.base_port,
            "tag_group": cfg.tag_group,
            "tag_group_rate_ms": rate_ms,
            "value_update_ms": cfg.value_update_ms,
            "duration_seconds": round(duration, 3),
            "target_tag_updates_per_sec": round(cfg.total_tags * 1000.0 / rate_ms, 2),
            "values_per_poll_cycle": vpc,
        },
        "simulator_host": {
            "hostname": socket.gethostname(),
            "platform": platform.platform(),
            "python": platform.python_version(),
            "cpu_count": os.cpu_count(),
        },
        "gateway": dict(gateway_info or {}),
        "faults": _faults_snapshot(sim, plans),
        "results": snapshot,
        "derived": {
            "avg_requests_per_sec": per_sec(requests),
            "values_read_per_sec": values_read_per_sec,
            "values_written_per_sec": per_sec(totals["values_written"]),
            "poll_efficiency_pct": efficiency,
            "effective_update_interval_ms": effective_interval,
            "avg_values_per_request": (
                round(values_read / requests, 2) if requests else None
            ),
            "device_values_per_sec_min": min(device_rates) if device_rates else None,
            "device_values_per_sec_max": max(device_rates) if device_rates else None,
            "worst_bucket_values_per_sec": None,  # filled by the benchmark CLI
            "error_rate_pct": (
                round(totals["errors"] / requests * 100, 3) if requests else 0.0
            ),
            "requests_per_tag_per_sec": (
                round(per_sec(requests) / cfg.total_tags, 4) if cfg.total_tags else 0.0
            ),
        },
        "definitions": DEFINITIONS,
    }
    report["scorecard"] = build_scorecard(report)
    return report


def _faults_snapshot(sim, plans) -> dict:
    """Snapshot of active fault injections at report build time:
    the *effective* fault per device plus the ``all`` slot. Simulators
    without a fault registry (older fakes) report no faults."""
    registry = getattr(sim, "faults", None)
    if registry is None or not hasattr(registry, "effective_snapshot"):
        return {"devices": {}, "all": None}
    try:
        return registry.effective_snapshot([p.name for p in plans])
    except Exception:
        return {"devices": {}, "all": None}


def faults_line(report: dict) -> str:
    """The scorecard's one-line fault summary: 'none', or the active
    faults as 'Device: description' entries. When the ``all`` slot is
    set it is named once instead of repeated for every device."""
    faults = report.get("faults") or {}
    devices = faults.get("devices") or {}
    shared = faults.get("all")
    if shared:
        return f"all devices: {describe_fault(shared)}"
    active = [
        f"{name}: {describe_fault(fault)}"
        for name, fault in devices.items()
        if fault
    ]
    return "; ".join(active) if active else "none"


def compute_verdict(report: dict) -> str | None:
    """One plain sentence about the run, from the evidence present.

    Rules (only claims the fields support are made):
    - efficiency >= 98% -> the gateway kept up, full stop.
    - Below that, "gateway straining" evidence is a gateway process
      CPU average >= 300% (process CPU is %-of-one-core, so 300% =
      three cores busy) OR a gateway StatusPing p95 >= 50 ms (max is
      used when no p95 was recorded). Simulator latency p95 < 1 ms
      rules the simulator out as the bottleneck.
    - Straining evidence + simulator ruled out -> "Gateway-bound: ...".
    - No process visibility at all (CPU null — e.g. the sampler ran
      on a different host than a containerised gateway) -> the same
      conclusion, labelled "(inferred)", with the gap stated.
    - Simulator latency not negligible -> attribution refused.
    - Otherwise -> below rate, cause not determined by the fields.
    Returns None when there is no efficiency figure to judge.
    """
    derived = report.get("derived") or {}
    eff = derived.get("poll_efficiency_pct")
    if not isinstance(eff, (int, float)):
        return None
    totals = (report.get("results") or {}).get("totals") or {}
    if not totals.get("requests"):
        return (
            "No traffic: the gateway made no requests during the "
            "window, so there is nothing to judge."
        )
    if eff >= 98.0:
        return "Keeping up: the gateway sustained the configured rate."
    sim_p95 = (totals.get("latency_ms") or {}).get("p95")
    summary = (report.get("gateway_performance") or {}).get("summary") or {}
    cpu_avg = summary.get("proc_cpu_pct_avg")
    ping_p95 = summary.get("ping_ms_p95")
    if ping_p95 is None:
        ping_p95 = summary.get("ping_ms_max")
    sim_ok = isinstance(sim_p95, (int, float)) and sim_p95 < 1.0
    cpu_hot = isinstance(cpu_avg, (int, float)) and cpu_avg >= 300.0
    ping_hot = isinstance(ping_p95, (int, float)) and ping_p95 >= 50.0
    if (cpu_hot or ping_hot) and sim_ok:
        if cpu_hot:
            return (
                "Gateway-bound: gateway CPU saturated "
                f"(avg {_fmt(cpu_avg)}% of one core) while simulator "
                "latency stayed under 1 ms."
            )
        return (
            "Gateway-bound: gateway StatusPing p95 latency reached "
            f"{_fmt(ping_p95)} ms while simulator latency stayed under 1 ms."
        )
    if not sim_ok:
        return (
            f"Below rate: the gateway delivered {_fmt(eff)}% of the "
            "configured rate, but simulator latency was not negligible "
            f"(p95 {_fmt(sim_p95)} ms), so the bottleneck cannot be "
            "attributed to the gateway alone."
        )
    if cpu_avg is None:
        return (
            "Gateway-bound (inferred): the gateway delivered "
            f"{_fmt(eff)}% of the configured rate with simulator latency "
            "under 1 ms; gateway CPU not visible from this host."
        )
    return (
        f"Below rate: the gateway delivered {_fmt(eff)}% of the "
        f"configured rate; gateway CPU was not saturated "
        f"(avg {_fmt(cpu_avg)}% of one core) and simulator latency "
        "stayed under 1 ms — cause not determined by the sampled fields."
    )


def build_scorecard(report: dict) -> dict:
    """The concise headline block: the few numbers a reader needs,
    pulled from wherever they live in the report. Every field is
    None when its source data is absent (old or partial reports)."""
    derived = report.get("derived") or {}
    results = report.get("results") or {}
    totals = results.get("totals") or {}
    coverage = results.get("coverage") or {}
    summary = (report.get("gateway_performance") or {}).get("summary") or {}
    return {
        "values_read_per_sec": derived.get("values_read_per_sec"),
        "poll_efficiency_pct": derived.get("poll_efficiency_pct"),
        "effective_update_interval_ms": derived.get("effective_update_interval_ms"),
        "worst_bucket_values_per_sec": derived.get("worst_bucket_values_per_sec"),
        "coverage_pct": coverage.get("coverage_pct"),
        "errors": totals.get("errors"),
        "error_rate_pct": derived.get("error_rate_pct"),
        "gateway_cpu_pct_peak": summary.get("proc_cpu_pct_peak"),
        "gateway_rss_bytes_peak": summary.get("proc_rss_bytes_peak"),
        "gateway_ping_ms_p95": summary.get("ping_ms_p95"),
        "verdict": compute_verdict(report),
    }


def finalize_scorecard(report: dict) -> dict:
    """(Re)compute ``report['scorecard']`` in place and return the report.

    build_report calls this with what the simulator knows; the
    benchmark CLI calls it again after attaching the sections only it
    has (throughput buckets, gateway performance/config), so the
    stored scorecard reflects the complete report.
    """
    report["scorecard"] = build_scorecard(report)
    return report


def _fmt(value, digits: int = 2) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:,.{digits}f}"
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def _fmt_bytes(value) -> str:
    """Human-readable byte count (GiB/MiB/KiB), '—' for missing values."""
    if not isinstance(value, (int, float)):
        return "—"
    amount = float(value)
    for unit, factor in (("GiB", 1024 ** 3), ("MiB", 1024 ** 2), ("KiB", 1024)):
        if abs(amount) >= factor:
            return f"{amount / factor:,.2f} {unit}"
    return f"{amount:,.0f} B"


def _scorecard_lines(report: dict) -> list[str]:
    """Scorecard section: the headline numbers, one row each, only
    rows whose value exists. Falls back to computing the scorecard
    for reports stored before it was a report field."""
    card = report.get("scorecard") or build_scorecard(report)
    rows = []

    def row(name, value):
        if value is not None:
            rows.append(f"| {name} | {value} |")

    row("Values read/s", _fmt(card.get("values_read_per_sec")))
    eff = card.get("poll_efficiency_pct")
    if eff is not None:
        interval = card.get("effective_update_interval_ms")
        suffix = (
            f" (effective interval {_fmt(interval)} ms)"
            if interval is not None else ""
        )
        row("Poll efficiency", f"{_fmt(eff)}%{suffix}")
    if card.get("worst_bucket_values_per_sec") is not None:
        row("Worst-window values/s", _fmt(card["worst_bucket_values_per_sec"]))
    coverage_pct = card.get("coverage_pct")
    if coverage_pct is not None:
        coverage = (report.get("results") or {}).get("coverage") or {}
        detail = ""
        if coverage.get("tags_total") is not None:
            detail = (
                f" ({_fmt(coverage.get('tags_read'))} of "
                f"{_fmt(coverage.get('tags_total'))} tags)"
            )
        row("Tag coverage", f"{_fmt(coverage_pct)}%{detail}")
    if card.get("errors") is not None:
        row(
            "Errors",
            f"{_fmt(card['errors'])} ({_fmt(card.get('error_rate_pct'), 3)}%)",
        )
    if card.get("gateway_cpu_pct_peak") is not None:
        row("Gateway CPU peak", f"{_fmt(card['gateway_cpu_pct_peak'])}%")
    if card.get("gateway_rss_bytes_peak") is not None:
        row("Gateway memory peak", _fmt_bytes(card["gateway_rss_bytes_peak"]))
    if card.get("gateway_ping_ms_p95") is not None:
        row("Gateway ping p95", f"{_fmt(card['gateway_ping_ms_p95'], 3)} ms")
    # Always shown (unlike the evidence rows above): a run measured
    # under fault injection must never read as a clean run.
    row("Faults active", faults_line(report))

    lines = ["## Scorecard", "", "| Metric | Value |", "|---|---|"] + rows
    verdict = card.get("verdict")
    if verdict:
        lines += ["", f"**Verdict:** {verdict}"]
    lines.append("")
    return lines


def _gateway_config_lines(report: dict) -> list[str]:
    """Gateway configuration table (version, Java, heap, host specs) —
    only rows with values; empty when no config was captured."""
    cfg = report.get("gateway_config") or {}
    rows = []

    def row(name, value):
        if value is not None:
            rows.append(f"| {name} | {value} |")

    row("Version", cfg.get("version"))
    row("Java", cfg.get("runtime_version"))
    row("OS", cfg.get("os"))
    heap_max = cfg.get("heap_max_mb")
    if heap_max is not None:
        source = cfg.get("heap_source")
        suffix = f" (from {source})" if source else ""
        row("Heap max", f"{_fmt(heap_max, 0)} MB{suffix}")
    heap_init = cfg.get("heap_init_mb")
    if heap_init is not None:
        row("Heap init", f"{_fmt(heap_init, 0)} MB")
    if cfg.get("host_cpu_count") is not None:
        row("Host CPU cores", _fmt(cfg["host_cpu_count"]))
    if cfg.get("host_ram_bytes") is not None:
        row("Host RAM", _fmt_bytes(cfg["host_ram_bytes"]))
    if not rows:
        return []
    return ["", "### Gateway configuration", "",
            "| Setting | Value |", "|---|---|"] + rows


def render_markdown(report: dict) -> str:
    profile = report["profile"]
    totals = report["results"]["totals"]
    derived = report["derived"]
    latency = totals.get("latency_ms", {})
    gateway = report.get("gateway") or {}
    host = report["simulator_host"]

    lines = [
        f"# Modbus Stress Benchmark — {report['label']}",
        "",
        f"Generated: {report['generated_at']}  ",
        f"Report version: {report['report_version']}",
        "",
    ]
    lines += _scorecard_lines(report)
    lines += [
        "## Profile",
        "",
        "| Setting | Value |",
        "|---|---|",
        f"| Devices | {_fmt(profile['device_count'])} |",
        f"| Total tags | {_fmt(profile['total_tags'])} |",
        f"| Base port | {_fmt(profile['base_port'])} |",
        f"| Tag group | {profile['tag_group']} ({_fmt(profile['tag_group_rate_ms'])} ms) |",
        f"| Value update (ms) | {_fmt(profile['value_update_ms'])} |",
        f"| Duration (s) | {_fmt(profile['duration_seconds'])} |",
        f"| Target tag updates/s | {_fmt(profile['target_tag_updates_per_sec'])} |",
        f"| Values per poll cycle | {_fmt(profile['values_per_poll_cycle'])} |",
        "",
        "## Gateway under test",
        "",
    ]
    if gateway:
        lines += ["| Field | Value |", "|---|---|"]
        for key in sorted(gateway):
            lines.append(f"| {key} | {gateway[key]} |")
    else:
        lines.append("_(no gateway info recorded)_")
    lines += _gateway_config_lines(report)
    lines += [
        "",
        "## Simulator host",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Hostname | {host['hostname']} |",
        f"| Platform | {host['platform']} |",
        f"| Python | {host['python']} |",
        f"| CPUs | {_fmt(host['cpu_count'])} |",
        "",
        "## Headline results",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Duration (s) | {_fmt(profile['duration_seconds'])} |",
        f"| Total requests | {_fmt(totals['requests'])} |",
        f"| Avg requests/s | {_fmt(derived['avg_requests_per_sec'])} |",
        f"| Reads / writes | {_fmt(totals['reads'])} / {_fmt(totals['writes'])} |",
        f"| Values read | {_fmt(totals['values_returned'])} |",
        f"| Values read/s | {_fmt(derived['values_read_per_sec'])} |",
        f"| Values written | {_fmt(totals['values_written'])} |",
        f"| Poll efficiency | {_fmt(derived['poll_efficiency_pct'])}% |",
        f"| Effective update interval | "
        f"{_fmt(derived.get('effective_update_interval_ms'))} ms |",
        f"| Avg values/request | {_fmt(derived.get('avg_values_per_request'))} |",
        f"| Device values/s (min / max) | "
        f"{_fmt(derived.get('device_values_per_sec_min'))} / "
        f"{_fmt(derived.get('device_values_per_sec_max'))} |",
        f"| Worst 5 s window values/s | "
        f"{_fmt(derived.get('worst_bucket_values_per_sec'))} |",
        f"| Errors | {_fmt(totals['errors'])} ({_fmt(derived['error_rate_pct'], 3)}%) |",
        f"| Requests/tag/s | {_fmt(derived['requests_per_tag_per_sec'], 4)} |",
        f"| Latency avg / p95 / max (ms) | {_fmt(latency.get('avg', 0.0), 3)} / "
        f"{_fmt(latency.get('p95', 0.0), 3)} / {_fmt(latency.get('max', 0.0), 3)} |",
        "",
        "## Per device",
        "",
        "| Device | Port | Tags | Requests | Req/s (10 s window) | Reads | Writes | "
        "Errors | Values read | Values written | Latency avg / p95 / max (ms) |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for dev in report["results"]["devices"]:
        lat = dev.get("latency_ms", {})
        lines.append(
            f"| {dev['name']} | {_fmt(dev['port'])} | {_fmt(dev['tags'])} | "
            f"{_fmt(dev['requests'])} | {_fmt(dev['requests_per_sec'])} | "
            f"{_fmt(dev['reads'])} | {_fmt(dev['writes'])} | {_fmt(dev['errors'])} | "
            f"{_fmt(dev['values_returned'])} | {_fmt(dev['values_written'])} | "
            f"{_fmt(lat.get('avg', 0.0), 3)} / {_fmt(lat.get('p95', 0.0), 3)} / "
            f"{_fmt(lat.get('max', 0.0), 3)} |"
        )
    gw_perf = report.get("gateway_performance")
    if gw_perf:
        summary = gw_perf.get("summary") or {}
        samples = gw_perf.get("samples") or []
        info = gw_perf.get("gateway_info") or {}
        proc_pids = sorted(
            {s.get("proc_pid") for s in samples if s.get("proc_pid") is not None}
        )
        proc_desc = (
            ", ".join(str(p) for p in proc_pids)
            if proc_pids else "not found on the benchmark host"
        )
        lines += [
            "",
            "## Gateway performance",
            "",
            "| Metric | Value |",
            "|---|---|",
            f"| Gateway URL | {gw_perf.get('gateway_url') or '—'} |",
            f"| Gateway version | {info.get('version') or '—'} |",
            f"| Samples | {_fmt(len(samples))} "
            f"(every {_fmt(gw_perf.get('sample_interval_s'))} s) |",
            f"| StatusPing avg | {_fmt(summary.get('ping_ms_avg'), 3)} ms |",
            f"| StatusPing p95 | {_fmt(summary.get('ping_ms_p95'), 3)} ms |",
            f"| StatusPing max | {_fmt(summary.get('ping_ms_max'), 3)} ms |",
            f"| Trial seconds (start → end) | "
            f"{_fmt(summary.get('trial_seconds_start'))} → "
            f"{_fmt(summary.get('trial_seconds_end'))} |",
            f"| Gateway process (pid) | {proc_desc} |",
            f"| Process CPU avg | {_fmt(summary.get('proc_cpu_pct_avg'))}% |",
            f"| Process CPU peak | {_fmt(summary.get('proc_cpu_pct_peak'))}% |",
            f"| Process RSS avg | {_fmt_bytes(summary.get('proc_rss_bytes_avg'))} |",
            f"| Process RSS peak | {_fmt_bytes(summary.get('proc_rss_bytes_peak'))} |",
            "",
            "_Ping is the gateway's StatusPing response latency; trial is "
            "the gateway's own trial clock. Process CPU/RSS come from "
            "same-host sampling of the gateway's Java process (the "
            "bare-metal case: the benchmark ran on the gateway machine). "
            "Ignition 8.3 exposes no CPU/heap counters over its REST API, "
            "so no heap figures appear here. A '—' (or 'not found') means "
            "that source could not be sampled during the run._",
            "",
        ]
    lines += [
        "",
        "_Poll efficiency: 100% means the gateway polled every tag once per "
        "tag-group interval for the whole run. Latency is simulator-side "
        "processing time, not gateway or network latency. Full definitions "
        "are in the JSON report._",
        "",
    ]
    return "\n".join(lines)
