"""Endurance soak — hold ONE configuration and watch for drift.

    python -m modbus_stress.soak --duration 2h --sample 60 \
        --label overnight --sim-url http://127.0.0.1:18080 \
        --gateway-url http://127.0.0.1:8088 --out reports/

The capacity sweep (modbus_stress.sweep) varies the load to find a
gateway's ceiling. A soak is the opposite experiment: a STABLE tag
count and device count — the simulator's current configuration,
whatever it is — held for a long time (hours, overnight) while the
runner records one stats window after another and watches for
drift: throughput decay, error growth, and gateway memory creep
(leak hunting).

The soak changes NOTHING. It never reconfigures the simulator,
never writes to the gateway, never imports a tag: it only reads
the simulator's stats (resetting the counters each window, the
same counters a benchmark resets) and samples the gateway the
read-only way the benchmark does (StatusPing + same-host process
CPU/RSS via modbus_stress.gateway). Whatever is polling — set up
by hand, by a benchmark, by a sweep's leave-state — is what gets
soaked. If nothing is polling, the first window shows it and the
run aborts with that diagnosis instead of recording hours of
zeros.

Each window row carries the window's values/sec and poll
efficiency (the report module's formulas, applied to the window's
stats delta), the request/error counts, the simulator's latency
p95, and one gateway sample. At the end, :func:`analyze_windows`
turns the rows into drift figures (least-squares slopes, first-
vs last-third means) and a one-line, evidence-based verdict.
The report pair (``soak-<ts>-<label>.json`` + ``.md``) lands in
the reports directory next to benchmark and sweep reports, with
``kind: "endurance-soak"`` so the dashboard's report list can
type it.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import gateway as gateway_mod
from . import report as report_mod
from .config import Config
from .plan import build_plan
from .sweep import HttpClient, RETRYABLE_TRANSPORT

SOAK_VERSION = 1

# Sample-window bounds: below a second the window is mostly
# counter noise; above an hour the drift resolution is gone.
SAMPLE_MIN_S = 1.0
SAMPLE_MAX_S = 3600.0
# A soak is a long-watch tool, not a forever daemon: one week is
# the longest plan the validators accept.
DURATION_MAX_S = 7 * 24 * 3600.0

# Verdict thresholds (see analyze_windows).
DRIFT_DEGRADING_PCT = -5.0      # run drift at/below this = degrading
LEAK_MB_PER_HOUR = 50.0         # RSS slope above this = possible leak
ERROR_WINDOW_SHARE = 0.25       # errors in MORE than this share of
                                # windows = error-prone
_MB = 1024 * 1024

# Slice length for stop-aware waits (the sweep's convention): with
# a stop event attached, a window's wait is slept in slices this
# long so a stop lands within ~a slice instead of after the full
# window.
_STOP_SLICE_S = 0.25

_DURATION_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*([smh])?\s*$", re.IGNORECASE
)
_DURATION_MULTIPLIERS = {"s": 1.0, "m": 60.0, "h": 3600.0}


class SoakError(Exception):
    """Fatal soak abort (simulator not running, unreachable,
    first window dead). Recorded in the soak report."""


class _SoakStopped(Exception):
    """Internal: the caller's stop event fired during a wait. The
    runner converts it into a graceful "stopped" run result — it
    never escapes ``SoakRunner.run``."""


# ---------------------------------------------------------------------------
# Settings + duration parsing
# ---------------------------------------------------------------------------


def parse_duration(text) -> float:
    """Parse a soak duration into seconds: ``90s``, ``30m``,
    ``2h``, ``1.5h``, or a plain number of seconds (``3600``, or
    an int/float passed programmatically). Raises ValueError with
    a human-readable reason for anything else."""
    if isinstance(text, bool):
        raise ValueError(f"invalid duration {text!r}")
    if isinstance(text, (int, float)):
        seconds = float(text)
    else:
        match = _DURATION_RE.match(str(text))
        if not match:
            raise ValueError(
                f"invalid duration {text!r}: use seconds or a "
                f"suffixed value like 90s, 30m, 2h"
            )
        unit = (match.group(2) or "s").lower()
        seconds = float(match.group(1)) * _DURATION_MULTIPLIERS[unit]
    if seconds <= 0:
        raise ValueError(f"duration must be positive (got {text!r})")
    return seconds


def validate_soak_settings(duration_seconds, sample_seconds) -> None:
    """Validate the soak knobs, raising ValueError with a
    human-readable reason. Called at plan time by the CLI, the
    dashboard validator, and the runner itself, so bad values
    fail loudly before anything runs. Rules: the sample window
    is 1..3600 s; the duration covers at least two full windows
    (a one-window "soak" shows no drift) and at most a week."""
    for name, value in (("duration_seconds", duration_seconds),
                        ("sample_seconds", sample_seconds)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} must be a number (got {value!r})")
    duration = float(duration_seconds)
    sample = float(sample_seconds)
    if not SAMPLE_MIN_S <= sample <= SAMPLE_MAX_S:
        raise ValueError(
            f"sample_seconds must be between {SAMPLE_MIN_S:g} and "
            f"{SAMPLE_MAX_S:g} (got {sample:g})"
        )
    if duration < 2 * sample:
        raise ValueError(
            f"duration_seconds ({duration:g}) must cover at least "
            f"two sample windows of {sample:g}s "
            f"({2 * sample:g}s minimum) — a soak needs at least "
            f"two windows to show drift"
        )
    if duration > DURATION_MAX_S:
        raise ValueError(
            f"duration_seconds must be at most {DURATION_MAX_S:g} "
            f"(one week; got {duration:g})"
        )


# ---------------------------------------------------------------------------
# Drift analysis (pure — the verdict lives here)
# ---------------------------------------------------------------------------


def _least_squares_slope(xs, ys):
    """Slope of the least-squares line through (x, y) points, or
    None with fewer than 2 points or no x spread."""
    n = len(xs)
    if n < 2:
        return None
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    sxx = sum((x - mean_x) ** 2 for x in xs)
    if sxx == 0:
        return None
    return sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / sxx


def _mean(values):
    return sum(values) / len(values) if values else None


def analyze_windows(windows) -> dict:
    """Drift summary + verdict over a soak's window rows. Pure:
    the same function judges a finished run, a stopped run's
    partial rows, and the dashboard's live drift estimate.

    Verdict rules — strongest signal wins, in this order:
    1. a dead window (zero requests) AFTER the first -> Error-prone
       (polling stopped outright for a full window);
    2. gateway RSS slope > 50 MB/hour -> "Gateway memory growing —
       possible leak";
    3. errors in more than 25% of windows -> Error-prone;
    4. throughput drift across the run (first-third vs last-third
       mean values/sec) at or below -5% -> Degrading throughput;
    5. otherwise Stable — the verdict line still states the drift
       and error figures it was judged on.
    When no gateway RSS sample exists at all, memory growth
    cannot be judged and the verdict says so (except under rule
    2, which requires the samples to exist).
    """
    rows = list(windows)
    n = len(rows)
    total_requests = sum(int(r.get("requests") or 0) for r in rows)
    total_errors = sum(int(r.get("errors") or 0) for r in rows)
    windows_with_errors = sum(1 for r in rows if (r.get("errors") or 0) > 0)
    dead_windows = sum(1 for r in rows if (r.get("requests") or 0) == 0)
    dead_after_first = sum(
        1 for r in rows[1:] if (r.get("requests") or 0) == 0
    )

    values = [float(r.get("values_read_per_sec") or 0.0) for r in rows]
    times = [float(r.get("t_offset_s") or 0.0) for r in rows]
    mean_values = _mean(values)
    slope_per_s = _least_squares_slope(times, values)
    slope_per_hour = (
        round(slope_per_s * 3600.0, 2) if slope_per_s is not None else None
    )
    drift_pct_per_hour = (
        round(slope_per_hour / mean_values * 100.0, 3)
        if slope_per_hour is not None and mean_values
        else None
    )
    if n:
        third = max(1, n // 3)
        first_third = _mean(values[:third])
        last_third = _mean(values[-third:])
    else:
        first_third = last_third = None
    drift_pct_run = (
        round((last_third - first_third) / first_third * 100.0, 3)
        if first_third and last_third is not None
        else None
    )

    rss_points = [
        (float(r.get("t_offset_s") or 0.0), float(r["gateway_rss_bytes"]))
        for r in rows
        if r.get("gateway_rss_bytes") is not None
    ]
    memory_visible = bool(rss_points)
    rss_slope = (
        _least_squares_slope([p[0] for p in rss_points],
                             [p[1] for p in rss_points])
        if len(rss_points) >= 2 else None
    )
    rss_mb_per_hour = (
        round(rss_slope * 3600.0 / _MB, 3) if rss_slope is not None else None
    )

    verdict = _verdict(
        n=n,
        total_errors=total_errors,
        windows_with_errors=windows_with_errors,
        dead_after_first=dead_after_first,
        drift_pct_run=drift_pct_run,
        drift_pct_per_hour=drift_pct_per_hour,
        first_third=first_third,
        last_third=last_third,
        rss_mb_per_hour=rss_mb_per_hour,
        memory_visible=memory_visible,
    )
    return {
        "windows_recorded": n,
        "total_requests": total_requests,
        "total_errors": total_errors,
        "windows_with_errors": windows_with_errors,
        "dead_windows": dead_windows,
        "dead_windows_after_first": dead_after_first,
        "mean_values_read_per_sec": (
            round(mean_values, 2) if mean_values is not None else None
        ),
        "throughput_slope_values_per_sec_per_hour": slope_per_hour,
        "throughput_drift_pct_per_hour": drift_pct_per_hour,
        "first_third_values_read_per_sec": (
            round(first_third, 2) if first_third is not None else None
        ),
        "last_third_values_read_per_sec": (
            round(last_third, 2) if last_third is not None else None
        ),
        "throughput_drift_pct_run": drift_pct_run,
        "gateway_rss_slope_mb_per_hour": rss_mb_per_hour,
        "gateway_memory_visible": memory_visible,
        "verdict": verdict,
    }


def _verdict(*, n, total_errors, windows_with_errors, dead_after_first,
             drift_pct_run, drift_pct_per_hour, first_third, last_third,
             rss_mb_per_hour, memory_visible) -> str:
    if n == 0:
        return "No windows were recorded — nothing to judge."
    drift_run = drift_pct_run if drift_pct_run is not None else 0.0
    drift_hour = drift_pct_per_hour if drift_pct_per_hour is not None else 0.0
    if dead_after_first:
        core = (
            f"Error-prone: {dead_after_first} of {n} windows after "
            f"the first recorded no traffic at all — polling "
            f"stopped outright for a full window "
            f"({total_errors:,} errors in total)."
        )
    elif rss_mb_per_hour is not None and rss_mb_per_hour > LEAK_MB_PER_HOUR:
        core = (
            f"Gateway memory growing — possible leak: gateway RSS "
            f"climbed {rss_mb_per_hour:,.1f} MB/hour across the run "
            f"(throughput drift {drift_run:+.1f}% over the same "
            f"period, {total_errors:,} errors in total)."
        )
    elif windows_with_errors / n > ERROR_WINDOW_SHARE:
        core = (
            f"Error-prone: errors in {windows_with_errors} of {n} "
            f"windows ({windows_with_errors / n * 100:.0f}% of "
            f"windows), {total_errors:,} errors in total."
        )
    elif drift_pct_run is not None and drift_pct_run <= DRIFT_DEGRADING_PCT:
        core = (
            f"Degrading throughput: values read/s fell "
            f"{abs(drift_run):.1f}% across the run (first third "
            f"{first_third:,.0f}/s → last third {last_third:,.0f}/s; "
            f"{drift_hour:+.1f}%/hour)."
        )
    else:
        core = (
            f"Stable: throughput drift {drift_run:+.1f}% across "
            f"the run ({drift_hour:+.1f}%/hour), {total_errors:,} "
            f"errors in {windows_with_errors} of {n} window(s)"
        )
        if rss_mb_per_hour is not None:
            core += (
                f", gateway RSS slope {rss_mb_per_hour:+.1f} MB/hour."
            )
        else:
            core += "."
    if not memory_visible:
        core += (
            " Gateway memory was not visible from this host, so "
            "memory growth could not be judged."
        )
    return core


# ---------------------------------------------------------------------------
# The runner
# ---------------------------------------------------------------------------


class SoakRunner:
    """Drives one endurance soak. ``sim`` is an HttpClient-shaped
    object (get/post). The runner is read-only by construction:
    its only simulator calls are GET /api/status, POST
    /api/stats/reset and GET /api/stats, and the gateway is only
    ever sampled (StatusPing / process table) — no configuration
    of anything is touched, which is the soak's whole point.

    Optional collaborators (the sweep's chunk J pattern — the CLI
    passes neither):

    - ``stop_event``: threading.Event-shaped (``is_set()``);
      checked between windows and during window waits. When set,
      the run ends gracefully at the current window boundary —
      the partial window is discarded, never half-recorded — and
      the report is still produced, with state ``"stopped"``.
    - ``progress``: callable invoked with plain-dict snapshots at
      run start (``event="started"``, carrying the config), each
      completed window (``"window_completed"``, carrying the row)
      and run finish (``"finished"``, carrying the final state
      and verdict). A progress callable that raises never breaks
      the soak.

    ``sleep``/``clock`` are injectable so tests run instantly;
    ``gateway_sampler`` (an object with ``sample_once(t)``) or
    ``gateway_sampler_factory`` inject the gateway sampling for
    tests — by default a real GatewaySampler is built when
    ``gateway_url`` is set.
    """

    def __init__(self, sim, *, sim_url: str, gateway_url: str | None = None,
                 duration_seconds: float, sample_seconds: float = 60.0,
                 label: str = "soak",
                 gateway_process: str = "ignition",
                 gateway_pid: int | None = None,
                 sleep=time.sleep, clock=time.monotonic, log=print,
                 stop_event=None, progress=None,
                 gateway_sampler=None, gateway_sampler_factory=None):
        validate_soak_settings(duration_seconds, sample_seconds)
        self.sim = sim
        self.sim_url = sim_url
        self.gateway_url = gateway_url
        self.duration_seconds = float(duration_seconds)
        self.sample_seconds = float(sample_seconds)
        self.label = label
        self.gateway_process = gateway_process
        self.gateway_pid = gateway_pid
        self.sleep = sleep
        self.clock = clock
        self.log = log
        self.stop_event = stop_event
        self.progress = progress
        self.gateway_sampler = gateway_sampler
        self.gateway_sampler_factory = gateway_sampler_factory
        self.windows_planned = int(
            self.duration_seconds // self.sample_seconds
        )

    # -- optional collaborators ----------------------------------------------
    def _stop_requested(self) -> bool:
        return self.stop_event is not None and self.stop_event.is_set()

    def _emit_progress(self, snapshot: dict) -> None:
        if self.progress is None:
            return
        try:
            self.progress(snapshot)
        except Exception:
            pass  # a broken observer must never break the soak

    def _sleep(self, seconds: float) -> None:
        """Wait ``seconds``, honouring the stop event (the sweep's
        sliced-wait pattern): with no stop event this is exactly
        ``self.sleep(seconds)``; with one, the wait is slept in
        slices and raises :class:`_SoakStopped` as soon as the
        event is set."""
        if self.stop_event is None:
            self.sleep(seconds)
            return
        remaining = float(seconds)
        while remaining > 0:
            if self.stop_event.is_set():
                raise _SoakStopped()
            slice_s = min(remaining, _STOP_SLICE_S)
            self.sleep(slice_s)
            remaining -= slice_s
        if self.stop_event.is_set():
            raise _SoakStopped()

    # -- simulator reads (the only calls the soak ever makes) ------------------
    def _sim_call(self, method: str, path: str):
        try:
            if method == "GET":
                return self.sim.get(path)
            return self.sim.post(path)
        except RETRYABLE_TRANSPORT as exc:
            raise SoakError(
                f"cannot reach simulator at {self.sim_url} "
                f"({type(exc).__name__}: {exc})"
            ) from exc

    def _sim_status(self) -> dict:
        status, data = self._sim_call("GET", "/api/status")
        if status != 200 or not isinstance(data, dict):
            raise SoakError(f"GET /api/status returned HTTP {status}")
        if not data.get("running"):
            raise SoakError(
                "simulator is not running — start it first "
                "(POST /api/start or the dashboard), then re-run. "
                "A soak holds the simulator's current configuration; "
                "it does not start or configure anything."
            )
        return data

    def _make_sampler(self):
        if self.gateway_sampler is not None:
            return self.gateway_sampler
        if not self.gateway_url:
            return None
        if self.gateway_sampler_factory is not None:
            return self.gateway_sampler_factory(
                self.gateway_url, self.gateway_process, self.gateway_pid
            )
        return gateway_mod.GatewaySampler(
            gateway_url=self.gateway_url,
            process_match=self.gateway_process,
            process_pid=self.gateway_pid,
        )

    # -- top level -------------------------------------------------------------
    def run(self) -> tuple[dict, bool]:
        """Execute the soak; return (soak_report, completed_ok).

        The report's ``state`` is ``"completed"`` when every
        planned window was recorded, ``"stopped"`` when the stop
        event ended the run early (gracefully, at a window
        boundary), and ``"failed"`` for an abort (simulator not
        running/unreachable, or a dead first window).
        ``completed_ok`` is True only for ``"completed"``."""
        soak = {
            "soak_version": SOAK_VERSION,
            "kind": "endurance-soak",
            "label": self.label,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "state": "running",
            "profile": None,
            "sim_url": self.sim_url,
            "gateway_url": self.gateway_url,
            "windows": [],
            "summary": None,
            "error": None,
            "leave_state": None,
        }
        started_clock = self.clock()
        state = "completed"
        ok = True
        try:
            status = self._sim_status()
            profile = self._profile(status)
            soak["profile"] = profile
            self._emit_progress({
                "event": "started",
                "state": "running",
                "total_windows": self.windows_planned,
                "config": {
                    "duration_seconds": self.duration_seconds,
                    "sample_seconds": self.sample_seconds,
                    "label": self.label,
                    "gateway_url": self.gateway_url,
                    "device_count": profile["device_count"],
                    "total_tags": profile["total_tags"],
                    "tag_group": profile["tag_group"],
                },
            })
            sampler = self._make_sampler()
            self.log(
                f"soak '{self.label}': {profile['device_count']} "
                f"devices, {profile['total_tags']:,} tags "
                f"({profile['tag_group']}) held for "
                f"{self.duration_seconds:g}s in "
                f"{self.windows_planned} window(s) of "
                f"{self.sample_seconds:g}s — changing nothing ..."
            )
            for index in range(self.windows_planned):
                if self._stop_requested():
                    state, ok = "stopped", False
                    break
                try:
                    row = self._run_window(
                        index, started_clock, profile, sampler
                    )
                except _SoakStopped:
                    state, ok = "stopped", False
                    break
                soak["windows"].append(row)
                self._emit_progress({
                    "event": "window_completed",
                    "index": index,
                    "total_windows": self.windows_planned,
                    "window": row,
                    "elapsed_s": row["t_offset_s"],
                })
                self.log(
                    f"window {index + 1}/{self.windows_planned}: "
                    f"{row['values_read_per_sec']:,.1f} values/s, "
                    f"{row['poll_efficiency_pct']:.1f}% efficiency, "
                    f"{row['errors']} errors"
                )
                if index == 0 and row["requests"] == 0:
                    raise SoakError(
                        "no traffic in the first window: the "
                        "gateway made no requests against this "
                        "configuration, so it does not appear to "
                        "be polling it — set up the devices/tags "
                        "first (docs/SETUP.md §3–§5), then soak. "
                        "Aborting instead of recording hours of "
                        "zeros."
                    )
        except SoakError as exc:
            state, ok = "failed", False
            soak["error"] = str(exc)
        soak["state"] = state
        soak["elapsed_seconds"] = round(self.clock() - started_clock, 3)
        soak["summary"] = analyze_windows(soak["windows"])
        soak["leave_state"] = (
            "the soak changed nothing: no simulator or gateway "
            "configuration was touched — the gateway is still "
            "polling the same configuration it started with."
        )
        self._emit_progress({
            "event": "finished",
            "state": state,
            "ok": ok,
            "summary": soak["summary"],
            "verdict": soak["summary"]["verdict"],
        })
        return soak, ok

    def _profile(self, status: dict) -> dict:
        """The fixed configuration snapshot: the simulator's own
        current config, read from GET /api/status. The values-per-
        poll-cycle and tag-group rate come from the report
        module's own math over the plan the config implies — the
        same figures a benchmark report would carry."""
        cfg = Config.from_dict(status.get("config") or {})
        plans = build_plan(cfg)
        return {
            "device_count": cfg.device_count,
            "total_tags": cfg.total_tags,
            "base_port": cfg.base_port,
            "tag_group": cfg.tag_group,
            "tag_group_rate_ms": report_mod.tag_group_rate_ms(cfg.tag_group),
            "values_per_poll_cycle": report_mod.values_per_poll_cycle(plans),
            "duration_seconds": self.duration_seconds,
            "sample_seconds": self.sample_seconds,
            "windows_planned": self.windows_planned,
        }

    def _run_window(self, index: int, started_clock: float,
                    profile: dict, sampler) -> dict:
        """One window: reset the sim's counters, wait the sample
        length, then read the window's delta back. The efficiency
        math is report.build_report's, applied to the window:
        values/sec from the delta, efficiency against one full
        poll cycle per tag-group interval."""
        status, _ = self._sim_call("POST", "/api/stats/reset")
        if status != 200:
            raise SoakError(
                f"POST /api/stats/reset returned HTTP {status} "
                f"(window {index + 1})"
            )
        window_start = self.clock()
        self._sleep(self.sample_seconds)
        status, data = self._sim_call("GET", "/api/stats")
        if status != 200 or not isinstance(data, dict):
            raise SoakError(
                f"GET /api/stats returned HTTP {status} "
                f"(window {index + 1})"
            )
        elapsed = self.clock() - window_start
        total_elapsed = self.clock() - started_clock
        totals = data.get("totals") or {}
        values = totals.get("values_returned") or 0
        values_per_sec = round(values / elapsed, 2) if elapsed > 0 else 0.0
        vpc = profile["values_per_poll_cycle"]
        cycle_s = profile["tag_group_rate_ms"] / 1000.0
        efficiency = (
            round(values_per_sec * cycle_s / vpc * 100.0, 2) if vpc else 0.0
        )
        latency = totals.get("latency_ms") or {}
        sample = {}
        if sampler is not None:
            try:
                sample = sampler.sample_once(total_elapsed) or {}
            except Exception:
                sample = {}  # sampling is additive; never fail a window
        requests = totals.get("requests") or 0
        return {
            "index": index,
            "t_offset_s": round(total_elapsed, 3),
            "window_seconds": round(elapsed, 3),
            "requests": requests,
            "errors": totals.get("errors") or 0,
            "values_returned": values,
            "values_read_per_sec": values_per_sec,
            "poll_efficiency_pct": efficiency,
            "sim_latency_p95_ms": latency.get("p95"),
            "gateway_state": sample.get("state"),
            "gateway_ping_ms": sample.get("ping_ms"),
            "gateway_cpu_pct": sample.get("proc_cpu_pct"),
            "gateway_rss_bytes": sample.get("proc_rss_bytes"),
            "dead": requests == 0,
        }


# ---------------------------------------------------------------------------
# Report rendering + saving
# ---------------------------------------------------------------------------


def soak_stem(soak: dict) -> str:
    """Filename stem: ``soak-<YYYYMMDDTHHMMSSZ>-<label slug>`` (the
    timestamp/label scheme of report.report_stem, with the soak-
    prefix so soak files can never be mistaken for run reports or
    sweeps)."""
    generated = str(soak.get("generated_at") or "")
    try:
        moment = datetime.fromisoformat(generated.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        stamp = moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    except ValueError:
        stamp = "unknown-time"
    return f"soak-{stamp}-{report_mod.slugify_label(soak.get('label') or 'soak')}"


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


def render_soak_markdown(soak: dict) -> str:
    profile = soak.get("profile") or {}
    summary = soak.get("summary") or {}
    lines = [
        f"# Modbus Stress Endurance Soak — {soak.get('label')}",
        "",
        f"Generated: {soak.get('generated_at')}  ",
        f"Soak version: {soak.get('soak_version')}",
        "",
        "## Summary",
        "",
    ]
    if summary.get("verdict"):
        lines += [f"**Verdict:** {summary['verdict']}", ""]
    lines += [
        "| Metric | Value |",
        "|---|---|",
        f"| State | {soak.get('state')} |",
        f"| Configuration | {_fmt(profile.get('device_count'))} devices, "
        f"{_fmt(profile.get('total_tags'))} tags, "
        f"{profile.get('tag_group')} "
        f"({_fmt(profile.get('tag_group_rate_ms'))} ms) — held fixed |",
        f"| Duration | {_fmt(soak.get('elapsed_seconds'), 1)}s elapsed of "
        f"{_fmt(profile.get('duration_seconds'))}s planned, in "
        f"{_fmt(summary.get('windows_recorded'))} window(s) of "
        f"{_fmt(profile.get('sample_seconds'))}s |",
        f"| Mean values read/s | "
        f"{_fmt(summary.get('mean_values_read_per_sec'))} |",
        f"| Throughput drift | "
        f"{_fmt(summary.get('throughput_drift_pct_run'))}% across the run "
        f"({_fmt(summary.get('throughput_drift_pct_per_hour'))}%/hour; "
        f"first third {_fmt(summary.get('first_third_values_read_per_sec'))}/s "
        f"→ last third {_fmt(summary.get('last_third_values_read_per_sec'))}/s) |",
        f"| Errors | {_fmt(summary.get('total_errors'))} in "
        f"{_fmt(summary.get('windows_with_errors'))} of "
        f"{_fmt(summary.get('windows_recorded'))} window(s); "
        f"{_fmt(summary.get('dead_windows'))} dead window(s) |",
    ]
    if summary.get("gateway_memory_visible"):
        lines.append(
            f"| Gateway RSS slope | "
            f"{_fmt(summary.get('gateway_rss_slope_mb_per_hour'))} MB/hour |"
        )
    else:
        lines.append(
            "| Gateway RSS slope | not visible from this host |"
        )
    if soak.get("error"):
        lines += ["", f"**Run error:** {soak['error']}"]
    lines += [
        "",
        "## Windows",
        "",
        "| # | Elapsed (s) | Values read/s | Efficiency | Requests | "
        "Errors | Sim latency p95 (ms) | Gateway ping (ms) | "
        "Gateway CPU % | Gateway RSS |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in soak.get("windows") or []:
        lines.append(
            f"| {row.get('index', 0) + 1} | "
            f"{_fmt(row.get('t_offset_s'), 1)} | "
            f"{_fmt(row.get('values_read_per_sec'))} | "
            f"{_fmt(row.get('poll_efficiency_pct'))}% | "
            f"{_fmt(row.get('requests'))} | "
            f"{_fmt(row.get('errors'))} | "
            f"{_fmt(row.get('sim_latency_p95_ms'), 3)} | "
            f"{_fmt(row.get('gateway_ping_ms'), 3)} | "
            f"{_fmt(row.get('gateway_cpu_pct'))} | "
            f"{_fmt_bytes(row.get('gateway_rss_bytes'))} |"
        )
    lines += [
        "",
        "## Reading this",
        "",
        "A soak holds one configuration still and watches it: the "
        "question is never how fast the gateway is (that is the "
        "sweep's question) but whether it stays that fast — "
        "throughput drift, creeping gateway memory, errors that "
        "accumulate. Gateway CPU/RSS come from same-host sampling "
        "of the gateway's process and are null when the sampler "
        "cannot see the process (e.g. a containerised gateway "
        "sampled from another host); the verdict says when memory "
        "could not be judged.",
        "",
        f"Leave-state: {soak.get('leave_state') or '—'}",
        "",
    ]
    return "\n".join(lines)


def save_soak(soak: dict, out_dir) -> tuple[Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = soak_stem(soak)
    json_path = out / f"{stem}.json"
    md_path = out / f"{stem}.md"
    json_path.write_text(json.dumps(soak, indent=2), encoding="utf-8")
    md_path.write_text(render_soak_markdown(soak), encoding="utf-8")
    return json_path, md_path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _dry_plan(args, duration: float) -> int:
    """Print the plan (config read from the simulator's status)
    and make no changes."""
    sim = HttpClient(args.sim_url)
    try:
        status, data = sim.get("/api/status")
    except RETRYABLE_TRANSPORT as exc:
        print(f"error: cannot reach simulator at {args.sim_url}: {exc}",
              file=sys.stderr)
        return 2
    if status != 200 or not isinstance(data, dict):
        print(f"error: GET /api/status returned HTTP {status}",
              file=sys.stderr)
        return 2
    cfg = Config.from_dict(data.get("config") or {})
    windows = int(duration // args.sample)
    lines = [
        "Endurance soak plan — no changes will be made",
        f"  simulator:  {args.sim_url} "
        f"({'running' if data.get('running') else 'NOT RUNNING'})",
        f"  config:     {cfg.device_count} devices, "
        f"{cfg.total_tags:,} tags, tag group {cfg.tag_group} — the "
        f"simulator's CURRENT configuration; a soak holds it fixed "
        f"and changes nothing on the simulator or the gateway",
        f"  duration:   {duration:g}s in {windows} window(s) of "
        f"{args.sample:g}s (label '{args.label}')",
        f"  gateway:    {args.gateway_url} (sampled read-only once "
        f"per window)" if args.gateway_url else
        "  gateway:    not sampled (no --gateway-url)",
        f"  out:        {args.out}/ (soak-<timestamp>-"
        f"{report_mod.slugify_label(args.label)}.json + .md)",
    ]
    for line in lines:
        print(line)
    if not data.get("running"):
        print("warning: the simulator is not running — a real soak "
              "would abort; start it first.", file=sys.stderr)
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="modbus_stress.soak",
        description="Endurance soak: hold the simulator's current "
                    "configuration for a long time and watch for "
                    "drift (throughput decay, error growth, gateway "
                    "memory creep). Changes nothing on the "
                    "simulator or the gateway.",
    )
    p.add_argument("--duration", default="1h",
                   help="total run length: seconds or a suffixed "
                        "value like 90s, 30m, 2h (default 1h)")
    p.add_argument("--sample", type=float, default=60.0,
                   help="window length in seconds (default 60)")
    p.add_argument("--label", default="soak",
                   help="report label (default 'soak')")
    p.add_argument("--sim-url", "--sim", dest="sim_url",
                   default="http://127.0.0.1:8080",
                   help="simulator base URL (default "
                        "http://127.0.0.1:8080)")
    p.add_argument("--gateway-url", default=None,
                   help="base URL of the gateway under test; when "
                        "set, the gateway is sampled once per "
                        "window (StatusPing + same-host process "
                        "CPU/RSS)")
    p.add_argument("--gateway-process", default="ignition",
                   help="command-line substring used to locate the "
                        "gateway's process on this host for CPU/RSS "
                        "sampling (default 'ignition')")
    p.add_argument("--gateway-pid", type=int, default=None,
                   help="explicit gateway process pid to sample "
                        "(overrides --gateway-process)")
    p.add_argument("--out", default="reports",
                   help="output directory (default reports/)")
    p.add_argument("--dry-plan", action="store_true",
                   help="print the plan (configuration read from "
                        "the simulator's status) and exit without "
                        "running")
    return p


def main(argv=None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        duration = parse_duration(args.duration)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        validate_soak_settings(duration, args.sample)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.dry_plan:
        return _dry_plan(args, duration)

    sim = HttpClient(args.sim_url)
    runner = SoakRunner(
        sim,
        sim_url=args.sim_url,
        gateway_url=args.gateway_url,
        duration_seconds=duration,
        sample_seconds=args.sample,
        label=args.label,
        gateway_process=args.gateway_process,
        gateway_pid=args.gateway_pid,
    )
    soak, ok = runner.run()
    json_path, md_path = save_soak(soak, args.out)
    summary = soak.get("summary") or {}
    print(f"state:            {soak['state']}")
    print(f"windows:          {summary.get('windows_recorded')} recorded")
    if soak.get("error"):
        print(f"error:            {soak['error']}", file=sys.stderr)
    print(f"verdict:          {summary.get('verdict')}")
    print(f"saved:            {json_path}")
    print(f"saved:            {md_path}")
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
