"""Web UI + REST API for the Modbus stress simulator.

Stdlib only: ``http.server.ThreadingHTTPServer``. Implements every
endpoint in docs/API.md plus the dashboard at ``GET /``.

Threading / async bridging: HTTP handlers run on ThreadingHTTPServer
worker threads, while the Simulator's ``start``/``stop`` are coroutines
that must run on the application's asyncio loop. Handlers therefore
submit coroutines to that loop with
``asyncio.run_coroutine_threadsafe`` (via the LoopThread helper in
app.py, or any object exposing ``run(coro)``) and block on the result.

Exports derive only from the current Config (via modbus_stress.export),
never from live server state, so downloads work whether or not the
simulator is running.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import export as export_mod
from . import report as report_mod
from . import soak as soak_mod
from . import sweep as sweep_mod
from .config import Config
from .faults import validate_fault
from .gateway import GatewaySampler
from .plan import TAG_GROUPS, build_plan

# A report id is a bare filename stem (``<timestamp>-<label slug>``):
# letters/digits plus . _ - and never a path separator or dot-dot.
_REPORT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _valid_report_id(report_id: str) -> bool:
    return bool(_REPORT_ID_RE.match(report_id)) and ".." not in report_id


def _report_summary(report_id: str, report: dict) -> dict:
    """Headline fields for one stored report (GET /api/reports list).

    Benchmark reports carry the metric fields; sweep and soak
    files carry a ``kind`` instead (their metrics live in their
    own shapes) and list with null metrics plus their headline /
    verdict line, so the three kinds are distinguishable in one
    list."""
    profile = report.get("profile") or {}
    totals = (report.get("results") or {}).get("totals") or {}
    derived = report.get("derived") or {}
    verdict = None
    summary = report.get("summary")
    if isinstance(summary, dict):
        verdict = summary.get("verdict")  # endurance soak
    if verdict is None:
        card = report.get("scorecard")
        if isinstance(card, dict):
            verdict = card.get("verdict")  # benchmark report
    if verdict is None:
        headline = report.get("headline")
        if isinstance(headline, dict):
            verdict = headline.get("statement")  # capacity sweep
    return {
        "id": report_id,
        "kind": report.get("kind"),
        "label": report.get("label"),
        "generated_at": report.get("generated_at"),
        "duration_s": profile.get("duration_seconds"),
        "total_requests": totals.get("requests"),
        "avg_requests_per_sec": derived.get("avg_requests_per_sec"),
        "values_read_per_sec": derived.get("values_read_per_sec"),
        "poll_efficiency_pct": derived.get("poll_efficiency_pct"),
        "error_rate_pct": derived.get("error_rate_pct"),
        "gateway": report.get("gateway") or {},
        "verdict": verdict,
    }

# ---------------------------------------------------------------------------
# Dashboard-driven capacity sweeps (chunk J)
#
# The sweep runner drives the simulator through its own HTTP API
# (PUT /api/config, GET /api/status, ...). That is safe here — and
# only here — because the server is a ThreadingHTTPServer: every
# request, including the runner's self-calls, is handled on its own
# worker thread, so the background sweep thread can never deadlock
# against the handler thread that started it.
# ---------------------------------------------------------------------------


def _default_sweep_runner_factory(sim, gateway, **kwargs):
    return sweep_mod.SweepRunner(sim, gateway, **kwargs)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_sweep_body(body: dict, default_gateway_url: str | None):
    """Validate a POST /api/sweep/start body. Returns (config, None)
    or (None, error_message). Field defaults mirror the sweep CLI;
    step parsing/validation is sweep.parse_steps itself (not forked)."""
    if not isinstance(body, dict):
        return None, "sweep body must be a JSON object"

    # Sweep mode (chunk M): "gate" (default, device gating — quick
    # checks) or "prune" (per-step tag prune + conditional gateway
    # restart — official numbers). Validated by the sweep module's
    # own validate_mode, like the CLI and the runner.
    mode_raw = body.get("mode", "gate")
    if not isinstance(mode_raw, str):
        return None, "mode must be a string"
    try:
        mode = sweep_mod.validate_mode(mode_raw)
    except ValueError as exc:
        return None, str(exc)

    devices = body.get("devices", 50)
    if isinstance(devices, bool) or not isinstance(devices, int) or devices < 1:
        return None, "devices must be a positive integer"

    steps_raw = body.get("steps", "10000,25000,50000,100000,250000")
    if isinstance(steps_raw, list):
        if not steps_raw or any(
            isinstance(s, bool) or not isinstance(s, int) for s in steps_raw
        ):
            return None, "steps must be a comma-separated string or a list of integers"
        steps_text = ",".join(str(s) for s in steps_raw)
    elif isinstance(steps_raw, str):
        steps_text = steps_raw
    else:
        return None, "steps must be a comma-separated string or a list of integers"
    try:
        steps = sweep_mod.parse_steps(steps_text, devices)
        # The whole-device ladder rule is gate mode's only; prune
        # steps are arbitrary totals and skip it entirely.
        per_device_tags = (
            sweep_mod.validate_step_ladder(steps, devices)
            if mode == "gate" else None
        )
    except ValueError as exc:
        return None, str(exc)

    tag_group = body.get("tag_group", "Stress_250ms")
    valid_groups = [name for name, _rate in TAG_GROUPS] + ["Default"]
    if tag_group not in valid_groups:
        return None, (
            f"tag_group must be one of: {', '.join(valid_groups)}"
        )

    def _number(name, default, minimum, exclusive):
        value = body.get(name, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None, f"{name} must be a number"
        if exclusive and not value > minimum:
            return None, f"{name} must be > {minimum:g}"
        if not exclusive and not value >= minimum:
            return None, f"{name} must be >= {minimum:g}"
        return float(value), None

    threshold, err = _number("threshold", 95.0, 0, True)
    if err:
        return None, err
    step_duration, err = _number("step_duration", 30.0, 0, True)
    if err:
        return None, err
    settle_seconds, err = _number("settle_seconds", 20.0, 0, False)
    if err:
        return None, err

    # Knee refinement (chunk P): after the ladder, bisect the
    # pass/fail bracket. `refine` is a plain on/off bool; the two
    # knobs are integers, range-checked by the sweep module's own
    # validate_refine_settings (like the CLI and the runner).
    refine = body.get("refine", True)
    if not isinstance(refine, bool):
        return None, "refine must be a boolean"
    refine_tolerance_tags = body.get("refine_tolerance_tags", 5000)
    if isinstance(refine_tolerance_tags, bool) or not isinstance(
        refine_tolerance_tags, int
    ):
        return None, "refine_tolerance_tags must be an integer"
    refine_max_steps = body.get("refine_max_steps", 4)
    if isinstance(refine_max_steps, bool) or not isinstance(
        refine_max_steps, int
    ):
        return None, "refine_max_steps must be an integer"
    try:
        sweep_mod.validate_refine_settings(
            refine_tolerance_tags, refine_max_steps
        )
    except ValueError as exc:
        return None, str(exc)

    # Prune repair (chunk S): the settle wait before a restart
    # and the post-restart repair budget. Validated by the sweep
    # module's own validate_prune_repair_settings (like the CLI
    # and the runner); recorded in the config for prune mode
    # only (gate mode never restarts and never repairs).
    prune_settle_seconds = body.get("prune_settle_seconds", 30)
    if isinstance(prune_settle_seconds, bool) or not isinstance(
        prune_settle_seconds, (int, float)
    ):
        return None, "prune_settle_seconds must be a number"
    prune_repair_rounds = body.get("prune_repair_rounds", 2)
    if isinstance(prune_repair_rounds, bool) or not isinstance(
        prune_repair_rounds, int
    ):
        return None, "prune_repair_rounds must be an integer"
    try:
        sweep_mod.validate_prune_repair_settings(
            prune_settle_seconds, prune_repair_rounds
        )
    except ValueError as exc:
        return None, str(exc)

    label = body.get("label", "sweep")
    if not isinstance(label, str) or not label.strip():
        return None, "label must be a non-empty string"

    gateway_url = body.get("gateway_url") or default_gateway_url
    if gateway_url is not None and not isinstance(gateway_url, str):
        return None, "gateway_url must be a string"

    config = {
        "steps": steps,
        "devices": devices,
        "tag_group": tag_group,
        "threshold": threshold,
        "step_duration": step_duration,
        "settle_seconds": settle_seconds,
        "label": label,
        "gateway_url": gateway_url,
        # The sweep mode (chunk M), recorded in the status config
        # alongside the run's own fields.
        "mode": mode,
        # The sweep's maximum configuration (the largest step).
        # per_device_tags is the whole-device granularity — a
        # gate-mode concept; it is None in prune mode, whose steps
        # are arbitrary totals.
        "max_total": steps[-1],
        "per_device_tags": per_device_tags,
        # Knee refinement settings (chunk P), recorded in the
        # status config alongside the run's own fields.
        "refine": refine,
        "refine_tolerance_tags": refine_tolerance_tags,
        "refine_max_steps": refine_max_steps,
    }
    if mode == "prune":
        # Optional gateway restart command (chunk K plumbing,
        # prune mode only): run by the sweep after a step whose
        # prune disabled tags. Blank means omitted — the server's
        # GATEWAY_RESTART_CMD env var is then the default. In gate
        # mode the field is not part of the contract and is
        # ignored entirely.
        restart_cmd = body.get("gateway_restart_cmd")
        if restart_cmd is not None:
            if not isinstance(restart_cmd, str):
                return None, "gateway_restart_cmd must be a string"
            restart_cmd = restart_cmd.strip() or None
        config["gateway_restart_cmd"] = restart_cmd
        # Prune repair knobs (chunk S): the settle wait before a
        # restart and the post-restart repair budget.
        config["prune_settle_seconds"] = float(prune_settle_seconds)
        config["prune_repair_rounds"] = prune_repair_rounds
    # Optional gateway re-auth (chunk R, BOTH modes — the gateway
    # client is shared): the command that re-logs-in and rewrites
    # the auth file, and the auth file's path. Blank means
    # omitted — the server's GATEWAY_REAUTH_CMD /
    # GATEWAY_AUTH_FILE env vars are then the defaults. Like the
    # restart command, neither value is ever stored in the status
    # or echoed back; the snapshot reports only the
    # gateway_reauth_configured bool.
    for field in ("gateway_reauth_cmd", "gateway_auth_file"):
        value = body.get(field)
        if value is not None:
            if not isinstance(value, str):
                return None, f"{field} must be a string"
            value = value.strip() or None
        config[field] = value
    return config, None


def _default_soak_runner_factory(sim, **kwargs):
    return soak_mod.SoakRunner(sim, **kwargs)


def validate_soak_body(body: dict, default_gateway_url: str | None):
    """Validate a POST /api/soak/start body. Returns (config, None)
    or (None, error_message). The duration may be given as
    ``duration_seconds`` or ``duration_minutes`` (seconds win when
    both are present); range rules are the soak module's own
    validate_soak_settings (not forked). Unlike a sweep, a soak
    needs NO gateway auth — it changes nothing anywhere; the
    gateway is only sampled, read-only, when a URL is known."""
    if not isinstance(body, dict):
        return None, "soak body must be a JSON object"

    if "duration_seconds" in body:
        duration = body.get("duration_seconds")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            return None, "duration_seconds must be a number"
        duration_seconds = float(duration)
    elif "duration_minutes" in body:
        minutes = body.get("duration_minutes")
        if isinstance(minutes, bool) or not isinstance(minutes, (int, float)):
            return None, "duration_minutes must be a number"
        duration_seconds = float(minutes) * 60.0
    else:
        duration_seconds = 7200.0  # 2h — the dashboard's default

    sample = body.get("sample_seconds", 60)
    if isinstance(sample, bool) or not isinstance(sample, (int, float)):
        return None, "sample_seconds must be a number"
    sample_seconds = float(sample)

    try:
        soak_mod.validate_soak_settings(duration_seconds, sample_seconds)
    except ValueError as exc:
        return None, str(exc)

    label = body.get("label", "soak")
    if not isinstance(label, str) or not label.strip():
        return None, "label must be a non-empty string"

    gateway_url = body.get("gateway_url") or default_gateway_url
    if gateway_url is not None and not isinstance(gateway_url, str):
        return None, "gateway_url must be a string"

    return {
        "duration_seconds": duration_seconds,
        "sample_seconds": sample_seconds,
        "label": label,
        "gateway_url": gateway_url,
    }, None


def _strip_step_row(row: dict) -> dict:
    """A sweep step row for the status JSON: the row exactly as it
    lands in the sweep report, minus the embedded full benchmark
    report (``report``) — that payload is megabytes at scale and
    the status endpoint is polled every 2 s; the complete rows
    live in the saved sweep report file."""
    return {k: v for k, v in row.items() if k != "report"}


class SweepControl:
    """Status store + background-thread driver for dashboard sweeps.

    One sweep at a time. The runner is built by ``runner_factory``
    (tests inject a fake); it runs in a daemon thread and feeds
    this store through the runner's progress callback. Gateway
    credentials are read from the server process's environment at
    start time — they are never accepted from the request body
    and never stored in the status. The gateway restart command
    (prune mode, chunk K/M) may come from the request body or the
    server env, but it is likewise never stored in the status:
    snapshots carry only the ``gateway_restart_cmd_configured``
    bool. The gateway re-auth pair (chunk R, both modes) follows
    the same rule: body fields or server env in, only the
    ``gateway_reauth_configured`` bool out.
    """

    def __init__(self, server, runner_factory=None):
        self._server = server
        self._factory = runner_factory or _default_sweep_runner_factory
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event: threading.Event | None = None
        self._status = self._idle_status()
        # Whether the current/last run had a gateway restart command
        # (body field or server env). The command itself is never
        # stored in the status — it can embed host details — only
        # this bool is ever exposed (see snapshot()).
        self._restart_cmd_configured = False
        # Whether the current/last run had a usable gateway
        # re-auth pair (command AND auth file, body fields or
        # server env). Neither value is stored — bool only, like
        # the restart command above.
        self._reauth_configured = False

    @staticmethod
    def _idle_status() -> dict:
        return {
            "state": "idle",
            "config": None,
            "current_step": None,
            "steps": [],
            "headline": None,
            "error": None,
            "started_at": None,
            "finished_at": None,
        }

    @staticmethod
    def auth_configured() -> bool:
        return bool(os.environ.get("GATEWAY_COOKIE")) and bool(
            os.environ.get("GATEWAY_CSRF_TOKEN")
        )

    @staticmethod
    def restart_cmd_configured() -> bool:
        return bool(os.environ.get("GATEWAY_RESTART_CMD"))

    @staticmethod
    def reauth_configured() -> bool:
        # Usable only as a pair: the command performs the
        # re-login, the file is where it leaves the credentials.
        return bool(os.environ.get("GATEWAY_REAUTH_CMD")) and bool(
            os.environ.get("GATEWAY_AUTH_FILE")
        )

    def is_running(self) -> bool:
        with self._lock:
            return self._status["state"] == "running"

    def snapshot(self) -> dict:
        with self._lock:
            status = copy.deepcopy(self._status)
            run_configured = self._restart_cmd_configured
            run_reauth = self._reauth_configured
        return {
            "available": True,
            "auth_configured": self.auth_configured(),
            # A restart command is usable (by a prune-mode sweep)
            # when the server env has one or the current/last run
            # supplied one. The command string itself is never
            # exposed here.
            "gateway_restart_cmd_configured": (
                self.restart_cmd_configured() or run_configured
            ),
            # Gateway re-auth (chunk R) is usable when the pair
            # (command + auth file) is available from the server
            # env or the current/last run supplied the missing
            # half. Neither value is ever exposed here.
            "gateway_reauth_configured": (
                self.reauth_configured() or run_reauth
            ),
            **status,
        }

    def start(self, config: dict):
        """Launch the sweep. Returns (True, snapshot) or
        (False, error_message) when one is already running."""
        with self._lock:
            if self._status["state"] == "running":
                return False, "a sweep is already running"
            self._stop_event = threading.Event()
            self._restart_cmd_configured = bool(
                config.get("gateway_restart_cmd")
            ) or self.restart_cmd_configured()
            # The run's effective re-auth pair: each half may come
            # from the body or fall back to the server env; usable
            # only when both halves resolve.
            self._reauth_configured = bool(
                (config.get("gateway_reauth_cmd")
                 or os.environ.get("GATEWAY_REAUTH_CMD"))
                and (config.get("gateway_auth_file")
                     or os.environ.get("GATEWAY_AUTH_FILE"))
            )
            # The status copy of the config omits the restart
            # command and the re-auth pair: snapshots must never
            # echo them back.
            display_config = {
                k: v for k, v in config.items()
                if k not in ("gateway_restart_cmd",
                             "gateway_reauth_cmd",
                             "gateway_auth_file")
            }
            self._status = {
                "state": "running",
                "config": copy.deepcopy(display_config),
                "current_step": None,
                "steps": [],
                "headline": None,
                "error": None,
                "started_at": _utc_now(),
                "finished_at": None,
            }
            stop_event = self._stop_event
        thread = threading.Thread(
            target=self._run_thread,
            args=(config, stop_event),
            name="modbus-stress-sweep",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        return True, self.snapshot()

    def stop(self):
        """Request a graceful stop. Returns (True, snapshot) or
        (False, error_message) when nothing is running."""
        with self._lock:
            if self._status["state"] != "running" or self._stop_event is None:
                return False, "no sweep is running"
            self._stop_event.set()
        return True, self.snapshot()

    def shutdown(self) -> None:
        """Server close: ask any running sweep to stop and give
        its thread a brief chance to wind down (it is a daemon
        thread, so a slow gateway call can never hang shutdown)."""
        with self._lock:
            if self._stop_event is not None:
                self._stop_event.set()
            thread = self._thread
        if thread is not None:
            thread.join(timeout=5)

    # -- background thread -----------------------------------------------------
    def _run_thread(self, config: dict, stop_event: threading.Event):
        server = self._server
        try:
            gw_headers = {}
            if os.environ.get("GATEWAY_COOKIE"):
                gw_headers["Cookie"] = os.environ["GATEWAY_COOKIE"]
            if os.environ.get("GATEWAY_CSRF_TOKEN"):
                gw_headers["X-CSRF-Token"] = os.environ["GATEWAY_CSRF_TOKEN"]
            sim_client = sweep_mod.HttpClient(server.self_url)
            gateway_client = sweep_mod.HttpClient(
                config["gateway_url"], headers=gw_headers
            )
            runner = self._factory(
                sim_client, gateway_client,
                sim_url=server.self_url,
                gateway_url=config["gateway_url"],
                devices=config["devices"],
                tag_group=config["tag_group"],
                step_duration=config["step_duration"],
                settle_seconds=config["settle_seconds"],
                threshold=config["threshold"],
                label=config["label"],
                mode=config.get("mode", "gate"),
                refine=config.get("refine", True),
                refine_tolerance_tags=config.get(
                    "refine_tolerance_tags", 5000
                ),
                refine_max_steps=config.get("refine_max_steps", 4),
                # Prune repair (chunk S, prune mode only): the
                # settle wait before a restart and the repair
                # budget. Defaults mirror the CLI.
                prune_settle_seconds=config.get(
                    "prune_settle_seconds", 30
                ),
                prune_repair_rounds=config.get(
                    "prune_repair_rounds", 2
                ),
                env=os.environ,
                # Prune mode's restart command: the run's own field
                # wins; the server env (GATEWAY_RESTART_CMD) is the
                # default. The runner also falls back to the env
                # itself — passing it explicitly keeps the effective
                # value in one place. Inert in gate mode.
                gateway_restart_cmd=(
                    config.get("gateway_restart_cmd")
                    or os.environ.get("GATEWAY_RESTART_CMD")
                    or None
                ),
                # Gateway re-auth (chunk R, both modes): the run's
                # fields win; the server env is the default. The
                # runner also falls back to the env itself.
                gateway_reauth_cmd=(
                    config.get("gateway_reauth_cmd")
                    or os.environ.get("GATEWAY_REAUTH_CMD")
                    or None
                ),
                gateway_auth_file=(
                    config.get("gateway_auth_file")
                    or os.environ.get("GATEWAY_AUTH_FILE")
                    or None
                ),
                stop_event=stop_event,
                progress=self._on_progress,
                log=lambda *args: None,
            )
            sweep, _ok = runner.run(list(config["steps"]))
        except Exception as exc:  # runner construction / unexpected failure
            self._finish_error(exc)
            return
        save_error = None
        try:
            sweep_mod.save_sweep(sweep, server.reports_dir)
        except Exception as exc:
            save_error = f"sweep finished but saving its report failed: {exc}"
        self._finish(sweep, save_error)

    def _on_progress(self, snap: dict) -> None:
        event = snap.get("event")
        with self._lock:
            if event == "step_started":
                self._status["current_step"] = {
                    "tags": snap.get("total_tags"),
                    "index": snap.get("index"),
                    "total_steps": snap.get("total_steps"),
                }
            elif event == "step_completed":
                row = snap.get("step")
                if isinstance(row, dict):
                    self._status["steps"].append(_strip_step_row(row))
                self._status["current_step"] = None

    def _finish(self, sweep: dict, save_error: str | None = None) -> None:
        state = sweep.get("state") or "completed"
        error = None
        if state == "completed":
            web_state = "completed"
        elif state == "stopped":
            web_state = "stopped"
        elif sweep.get("aborted"):
            web_state = "aborted"
            error = (sweep["aborted"] or {}).get("reason")
        else:
            web_state = "failed"
            failed = next(
                (r for r in sweep.get("steps", [])
                 if r.get("status") == "failed"),
                None,
            )
            error = (failed or {}).get("failure_reason") or "sweep failed"
        if save_error:
            error = f"{error} ({save_error})" if error else save_error
        with self._lock:
            # The finished sweep dict is authoritative for the rows
            # (a runner that skips progress events still lands them).
            self._status["steps"] = [
                _strip_step_row(r) for r in sweep.get("steps", [])
            ]
            self._status["state"] = web_state
            self._status["headline"] = sweep.get("headline")
            self._status["error"] = error
            self._status["current_step"] = None
            self._status["finished_at"] = _utc_now()

    def _finish_error(self, exc: Exception) -> None:
        with self._lock:
            self._status["state"] = "failed"
            self._status["error"] = f"{type(exc).__name__}: {exc}"
            self._status["current_step"] = None
            self._status["finished_at"] = _utc_now()


# ---------------------------------------------------------------------------
# Dashboard-driven endurance soaks (chunk Q)
#
# The soak runner only ever READS this server (GET /api/status,
# POST /api/stats/reset, GET /api/stats through its own HTTP API),
# so — exactly like the sweep — the background thread cannot
# deadlock against the handler thread that started it
# (ThreadingHTTPServer: one thread per request). No gateway auth
# is involved: a soak changes nothing, and the gateway is only
# sampled read-only.
# ---------------------------------------------------------------------------


class SoakControl:
    """Status store + background-thread driver for dashboard soaks.

    One soak at a time. The runner is built by ``runner_factory``
    (tests inject a fake); it runs in a daemon thread and feeds
    this store through the runner's progress callback. Window
    rows are small (no embedded payloads), so the status carries
    them whole."""

    def __init__(self, server, runner_factory=None):
        self._server = server
        self._factory = runner_factory or _default_soak_runner_factory
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event: threading.Event | None = None
        self._status = self._idle_status()
        self._started_mono: float | None = None
        self._finished_mono: float | None = None

    @staticmethod
    def _idle_status() -> dict:
        return {
            "state": "idle",
            "config": None,
            "elapsed_s": 0.0,
            "windows_so_far": 0,
            "windows": [],
            "latest_window": None,
            "drift_pct_per_hour": None,
            "verdict": None,
            "error": None,
            "started_at": None,
            "finished_at": None,
        }

    def is_running(self) -> bool:
        with self._lock:
            return self._status["state"] == "running"

    def snapshot(self) -> dict:
        with self._lock:
            status = copy.deepcopy(self._status)
            started = self._started_mono
            finished = self._finished_mono
        if started is not None:
            end = finished if finished is not None else time.monotonic()
            status["elapsed_s"] = round(max(end - started, 0.0), 1)
        windows = status["windows"]
        status["windows_so_far"] = len(windows)
        status["latest_window"] = windows[-1] if windows else None
        # Live drift estimate once there are enough windows to
        # fit a slope to — the same pure analysis the final
        # report uses.
        if len(windows) >= 3:
            status["drift_pct_per_hour"] = soak_mod.analyze_windows(
                windows
            )["throughput_drift_pct_per_hour"]
        else:
            status["drift_pct_per_hour"] = None
        return {"available": True, **status}

    def start(self, config: dict):
        """Launch the soak. Returns (True, snapshot) or
        (False, error_message) when one is already running."""
        with self._lock:
            if self._status["state"] == "running":
                return False, "a soak is already running"
            self._stop_event = threading.Event()
            self._status = {
                "state": "running",
                "config": copy.deepcopy(config),
                "elapsed_s": 0.0,
                "windows_so_far": 0,
                "windows": [],
                "latest_window": None,
                "drift_pct_per_hour": None,
                "verdict": None,
                "error": None,
                "started_at": _utc_now(),
                "finished_at": None,
            }
            self._started_mono = time.monotonic()
            self._finished_mono = None
            stop_event = self._stop_event
        thread = threading.Thread(
            target=self._run_thread,
            args=(config, stop_event),
            name="modbus-stress-soak",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        return True, self.snapshot()

    def stop(self):
        """Request a graceful stop. Returns (True, snapshot) or
        (False, error_message) when nothing is running."""
        with self._lock:
            if self._status["state"] != "running" or self._stop_event is None:
                return False, "no soak is running"
            self._stop_event.set()
        return True, self.snapshot()

    def shutdown(self) -> None:
        """Server close: ask any running soak to stop and give its
        thread a brief chance to wind down (it is a daemon thread,
        so a slow window can never hang shutdown)."""
        with self._lock:
            if self._stop_event is not None:
                self._stop_event.set()
            thread = self._thread
        if thread is not None:
            thread.join(timeout=5)

    # -- background thread -----------------------------------------------------
    def _run_thread(self, config: dict, stop_event: threading.Event):
        server = self._server
        try:
            sim_client = sweep_mod.HttpClient(server.self_url)
            runner = self._factory(
                sim_client,
                sim_url=server.self_url,
                gateway_url=config["gateway_url"],
                duration_seconds=config["duration_seconds"],
                sample_seconds=config["sample_seconds"],
                label=config["label"],
                stop_event=stop_event,
                progress=self._on_progress,
                log=lambda *args: None,
            )
            soak, _ok = runner.run()
        except Exception as exc:  # runner construction / unexpected failure
            self._finish_error(exc)
            return
        save_error = None
        try:
            soak_mod.save_soak(soak, server.reports_dir)
        except Exception as exc:
            save_error = f"soak finished but saving its report failed: {exc}"
        self._finish(soak, save_error)

    def _on_progress(self, snap: dict) -> None:
        event = snap.get("event")
        with self._lock:
            if event == "window_completed":
                row = snap.get("window")
                if isinstance(row, dict):
                    self._status["windows"].append(copy.deepcopy(row))

    def _finish(self, soak: dict, save_error: str | None = None) -> None:
        state = soak.get("state") or "failed"
        if state not in ("completed", "stopped", "failed"):
            state = "failed"
        error = soak.get("error")
        if save_error:
            error = f"{error} ({save_error})" if error else save_error
        summary = soak.get("summary") or {}
        with self._lock:
            # The finished soak dict is authoritative for the rows
            # (a runner that skips progress events still lands them).
            self._status["windows"] = copy.deepcopy(soak.get("windows") or [])
            self._status["state"] = state
            self._status["verdict"] = summary.get("verdict")
            self._status["error"] = error
            self._status["finished_at"] = _utc_now()
            self._finished_mono = time.monotonic()

    def _finish_error(self, exc: Exception) -> None:
        with self._lock:
            self._status["state"] = "failed"
            self._status["error"] = f"{type(exc).__name__}: {exc}"
            self._status["finished_at"] = _utc_now()
            self._finished_mono = time.monotonic()


# ---------------------------------------------------------------------------
# Dashboard (single self-contained page; __TOKENS__ filled at render time)
# ---------------------------------------------------------------------------

_DASHBOARD = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Modbus Stress — Ignition Simulator</title>
<style>
  body { font-family: system-ui, sans-serif; margin: 2rem auto; max-width: 960px;
         padding: 0 1rem; color: #1c2733; background: #f7f9fb; }
  h1 { font-size: 1.4rem; } h2 { font-size: 1.05rem; margin-top: 1.6rem; }
  .card { background: #fff; border: 1px solid #d8e0e8; border-radius: 8px;
          padding: 1rem 1.2rem; margin-bottom: 1rem; }
  label { display: inline-block; min-width: 11rem; margin: .25rem 0; }
  input[type=number] { width: 8rem; padding: .3rem; }
  input[type=text] { width: 20rem; padding: .3rem; }
  select { padding: .3rem; }
  button:disabled { background: #9db4c8; cursor: default; }
  button { padding: .45rem 1rem; margin-right: .5rem; border: 0; border-radius: 6px;
           background: #1463d8; color: #fff; cursor: pointer; }
  button.stop { background: #b3261e; } button.neutral { background: #5a6b7c; }
  table { border-collapse: collapse; width: 100%; }
  th, td { border-bottom: 1px solid #e2e8f0; padding: .35rem .5rem; text-align: right; }
  th:first-child, td:first-child { text-align: left; }
  .muted { color: #5a6b7c; } #msg { min-height: 1.2em; }
  a.dl { margin-right: 1rem; }
  .switch input { opacity: 0; width: 0; height: 0; }
  .switch .slider { display: inline-block; width: 2.4rem; height: 1.3rem;
    border-radius: 1rem; background: #9db4c8; vertical-align: middle;
    margin-left: .5rem; position: relative; cursor: pointer; }
  .switch .slider::before { content: ""; position: absolute; width: 1rem;
    height: 1rem; border-radius: 50%; background: #fff; top: .15rem;
    left: .15rem; transition: left .15s; }
  .switch input:checked + .slider { background: #b3261e; }
  .switch input:checked + .slider::before { left: 1.25rem; }
</style>
</head>
<body>
<h1>Modbus Stress — Ignition Simulator</h1>
<p class="muted">Simulated Modbus TCP devices for stress-testing Ignition.
Status: <strong id="runstate">?</strong></p>

<div class="card">
  <h2>Configuration</h2>
  <form id="cfgform">
    <label>Devices <input type="number" id="device_count" min="1" value="__DEVICE_COUNT__"></label><br>
    <label>Total tags <input type="number" id="total_tags" min="1" value="__TOTAL_TAGS__"></label><br>
    <label>Base port <input type="number" id="base_port" min="1" max="65535" value="__BASE_PORT__"></label><br>
    <label>Value update (ms) <input type="number" id="value_update_ms" min="1" value="__VALUE_UPDATE_MS__"></label><br>
    <p>
      <button type="submit">Apply config</button>
      <button type="button" id="btn-start">Start</button>
      <button type="button" id="btn-stop" class="stop">Stop</button>
      <button type="button" id="btn-restart" class="neutral">Restart</button>
    </p>
    <p id="msg" class="muted"></p>
  </form>
</div>

<div class="card">
  <h2>Load — how hard Ignition is hitting the devices</h2>
  <p id="totals" class="muted">loading…</p>
  <table>
    <thead><tr><th>Device</th><th>Port</th><th>Tags</th><th>Requests</th>
    <th>Req/s</th><th>Reads</th><th>Writes</th><th>Errors</th>
    <th>Connections</th><th>Last client</th></tr></thead>
    <tbody id="devrows"></tbody>
  </table>
</div>

<div class="card">
  <h2>Fault injection</h2>
  <p class="muted">Make a device misbehave on purpose and watch how the
  gateway degrades and recovers. Configure the fault, then flip the
  switch on — flipping it off clears it. The switch follows the
  server's real state (polled with the stats refresh), so a fault set
  through the API shows up here, and a blackout flips itself off when
  it expires. Settings are locked while a fault is on: switch it off
  to change them.</p>
  <form id="faultform">
    <label>Device <select id="fault_device">
      <option value="all">All devices</option>
    </select></label><br>
    <label>Fault <select id="fault_type" class="fparam">
      <option value="latency">Latency — slow responses</option>
      <option value="exception">Exception — Modbus error replies</option>
      <option value="no_response">No response — requests hang</option>
      <option value="drop">Drop — connection closed</option>
      <option value="malformed">Malformed — corrupt replies</option>
      <option value="blackout">Blackout — dead for a while, then back</option>
    </select></label><br>
    <div class="fgroup" data-types="latency">
      <label>Delay (ms) <input type="number" id="fault_delay_ms" class="fparam" min="0" step="any" value="300"></label><br>
      <label>Jitter ±(ms) <input type="number" id="fault_jitter_ms" class="fparam" min="0" step="any" value="0"></label><br>
    </div>
    <div class="fgroup" data-types="exception">
      <label>Exception code <input type="number" id="fault_exception_code" class="fparam" min="1" max="255" value="4"></label><br>
    </div>
    <div class="fgroup" data-types="exception no_response drop malformed">
      <label>Percent of requests <input type="number" id="fault_percent" class="fparam" min="0" max="100" step="any" value="100"></label><br>
    </div>
    <div class="fgroup" data-types="malformed">
      <label>Variant <select id="fault_variant" class="fparam">
        <option value="bad_txid">Wrong transaction id</option>
        <option value="truncated">Truncated frame, then close</option>
        <option value="garbage">Garbage bytes</option>
        <option value="bad_length">Wrong length field (+5)</option>
      </select></label><br>
    </div>
    <div class="fgroup" data-types="blackout">
      <label>Duration (s) <input type="number" id="fault_duration_s" class="fparam" min="0" step="any" value="30"></label><br>
    </div>
    <p>
      <label class="switch">Fault active
        <input type="checkbox" id="fault_toggle">
        <span class="slider"></span>
      </label>
      <span id="faultmsg" class="muted"></span>
    </p>
  </form>
  <table>
    <thead><tr><th>Scope</th><th>Active fault</th><th>On</th></tr></thead>
    <tbody id="faultrows"></tbody>
  </table>
</div>

__GATEWAY_CARD__
<div class="card">
  <h2>Capacity sweep</h2>
  <p class="muted">Step the tag count upward at a fixed tag-group rate
  and report the max sustainable values/s (docs/SETUP.md §7). Two
  modes: <b>Gate</b> — quick checks; the tag tree is built once at
  the largest step and each step enables only the devices it needs
  (steps are whole devices, so every step must be a multiple of the
  per-device tag count; low steps read pessimistically). <b>Prune</b>
  — official numbers; every step prunes the tag tree to exactly its
  own tags, so the gateway measured is a true N-tag gateway. The
  sweep drives this server's own API and the gateway's; it only
  touches Stress devices and the StressSim tag tree.</p>
  <p id="sweepauth" class="muted" style="display:none">Gateway auth not
  configured — set GATEWAY_COOKIE and GATEWAY_CSRF_TOKEN in the server's
  environment</p>
  <form id="sweepform">
    <label>Steps (tags) <input type="text" id="sweep_steps" value="10000,25000,50000,100000,250000"></label><br>
    <label>Devices <input type="number" id="sweep_devices" min="1" value="50"></label><br>
    <label>Mode <select id="sweep_mode">
      <option value="gate" selected>Gate — quick check</option>
      <option value="prune">Prune — official numbers</option>
    </select></label><br>
    <label>Tag group <select id="sweep_tag_group">
      <option>Stress_100ms</option>
      <option selected>Stress_250ms</option>
      <option>Stress_500ms</option>
      <option>Default</option>
    </select></label><br>
    <label>Threshold (%) <input type="number" id="sweep_threshold" min="1" max="100" step="any" value="95"></label><br>
    <label>Step duration (s) <input type="number" id="sweep_step_duration" min="1" step="any" value="30"></label><br>
    <label>Settle (s) <input type="number" id="sweep_settle" min="0" step="any" value="20"></label><br>
    <label>Refine the knee <input type="checkbox" id="sweep_refine" checked></label>
    <span class="muted">After the ladder, bisect the pass/fail bracket
    with extra steps to pin the knee down (docs/SETUP.md §7).</span><br>
    <label>Refine tolerance (tags) <input type="number" id="sweep_refine_tolerance" min="0" step="1" value="5000"></label><br>
    <label>Label <input type="text" id="sweep_label" value="sweep"></label><br>
    <label>Gateway URL <input type="text" id="sweep_gateway_url" placeholder="blank = server default"></label><br>
    <div id="sweep_restart_row" style="display:none">
      <label>Gateway restart command <input type="text" id="sweep_gateway_restart_cmd" placeholder="optional — e.g. docker restart ignition-gateway"></label><br>
      <p class="muted">Prune mode only: the restart command runs on this
      server's host after any step whose prune disabled stale tags —
      imports alone do not stop the gateway polling already-running
      disabled tags (docs/SETUP.md §7). Leave blank to use the server's
      GATEWAY_RESTART_CMD when set.</p>
      <p class="muted" id="sweep_reauth_hint"></p>
    </div>
    <p>
      <button type="submit" id="btn-sweep-start">Start sweep</button>
      <button type="button" id="btn-sweep-stop" class="stop">Stop sweep</button>
    </p>
    <p id="sweepstatus" class="muted">idle</p>
  </form>
  <table>
    <thead><tr><th>Tags</th><th>Values read/s</th><th>Efficiency</th>
    <th>Effective interval (ms)</th><th>Errors</th><th>Status</th></tr></thead>
    <tbody id="sweeprows"></tbody>
  </table>
</div>

<div class="card">
  <h2>Endurance soak</h2>
  <p class="muted">Hold the simulator's <b>current</b> configuration —
  a stable tag count and device count — for a long time and watch
  for drift: throughput decay, error growth, gateway memory creep
  (docs/SETUP.md §9). Unlike the sweep, a soak changes nothing: it
  never reconfigures the simulator or the gateway, it only records
  one stats window after another and samples the gateway read-only.
  Set the devices/tags up first (a sweep's leave-state works well);
  if nothing is polling, the soak aborts on its first window and
  says so. The finished run lands in Benchmark reports below with
  its verdict.</p>
  <form id="soakform">
    <label>Duration (minutes) <input type="number" id="soak_duration_min" min="1" step="any" value="120"></label><br>
    <label>Sample window (s) <input type="number" id="soak_sample" min="1" max="3600" step="any" value="60"></label><br>
    <label>Label <input type="text" id="soak_label" value="soak"></label><br>
    <label>Gateway URL <input type="text" id="soak_gateway_url" placeholder="blank = server default"></label><br>
    <p>
      <button type="submit" id="btn-soak-start">Start soak</button>
      <button type="button" id="btn-soak-stop" class="stop">Stop soak</button>
    </p>
    <p id="soakstatus" class="muted">idle</p>
  </form>
  <table>
    <thead><tr><th>Window</th><th>Elapsed (s)</th><th>Values read/s</th>
    <th>Efficiency</th><th>Errors</th><th>Gateway RSS</th></tr></thead>
    <tbody id="soakrows"></tbody>
  </table>
</div>

<div class="card">
  <h2>Benchmark reports</h2>
  <p><button type="button" id="btn-reports" class="neutral">Refresh reports</button>
     <span class="muted">Stored on this server — newest first. The benchmark
     CLI uploads each run here automatically.</span></p>
  <table>
    <thead><tr><th>Label</th><th>Generated</th><th>Duration (s)</th>
    <th>Requests</th><th>Req/s</th><th>Values read/s</th><th>Efficiency</th>
    <th>Error %</th><th></th></tr></thead>
    <tbody id="reportrows"></tbody>
  </table>
  <div id="reportdetail"></div>
</div>

<div class="card">
  <h2>Ignition imports (generated from the current config)</h2>
  <p>
    <a class="dl" href="/api/export/tags.json">tags.json</a>
    <a class="dl" href="/api/export/tags.csv">tags.csv</a>
    <a class="dl" href="/api/export/devices.json">devices.json</a>
    <a class="dl" href="/api/export/ignition_setup.py">ignition_setup.py</a>
    <a class="dl" href="/api/export/tag-groups.zip">tag-groups.zip</a>
    <a class="dl" href="/api/export/bundle.zip">bundle.zip</a>
  </p>
  <p class="muted">Tip: add <code>?sim_host=&lt;ip-ignition-can-reach&gt;</code>
  to an export URL to override the hostname written into the device list
  and setup script.</p>
</div>

<script>
const msg = (t) => { document.getElementById('msg').textContent = t || ''; };
async function api(method, path, body) {
  const opts = {method, headers: {}};
  if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
  const r = await fetch(path, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || ('HTTP ' + r.status));
  return data;
}
document.getElementById('cfgform').addEventListener('submit', async (e) => {
  e.preventDefault();
  const body = {};
  for (const id of ['device_count','total_tags','base_port','value_update_ms'])
    body[id] = parseInt(document.getElementById(id).value, 10);
  try { const d = await api('PUT', '/api/config', body); msg('Config applied. Running: ' + d.running); refresh(); }
  catch (err) { msg('Error: ' + err.message); }
});
for (const [id, action] of [['btn-start','start'],['btn-stop','stop'],['btn-restart','restart']]) {
  document.getElementById(id).addEventListener('click', async () => {
    try { const d = await api('POST', '/api/' + action); msg(action + ' ok. Running: ' + d.running); refresh(); }
    catch (err) { msg('Error: ' + err.message); }
  });
}
function fmt(n) { return (n === null || n === undefined) ? '—' : n; }
function esc(s) { return String(s === null || s === undefined ? '' : s)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }
function num(n, digits) { return (n === null || n === undefined) ? '—' : Number(n).toFixed(digits); }
let openReportId = null;
async function loadReports() {
  try {
    const d = await api('GET', '/api/reports');
    const rows = document.getElementById('reportrows');
    if (!d.reports.length) {
      rows.innerHTML = '<tr><td colspan="9" class="muted">No reports stored yet.</td></tr>';
      return;
    }
    rows.innerHTML = d.reports.map(r =>
      '<tr><td>' + esc(r.label) + '</td><td>' + esc(r.generated_at) + '</td><td>' +
      num(r.duration_s, 1) + '</td><td>' + fmt(r.total_requests) + '</td><td>' +
      num(r.avg_requests_per_sec, 1) + '</td><td>' + num(r.values_read_per_sec, 1) +
      '</td><td>' + num(r.poll_efficiency_pct, 2) + '%</td><td>' +
      num(r.error_rate_pct, 3) + '</td>' +
      '<td><button type="button" class="neutral" data-report="' + esc(r.id) +
      '">View</button> <button type="button" class="neutral" data-delete-report="' +
      esc(r.id) + '">Delete</button></td></tr>').join('');
    for (const btn of rows.querySelectorAll('button[data-report]'))
      btn.addEventListener('click', () => viewReport(btn.dataset.report));
    for (const btn of rows.querySelectorAll('button[data-delete-report]'))
      btn.addEventListener('click', () => deleteReport(btn.dataset.deleteReport));
  } catch (e) { /* transient; Refresh button retries */ }
}
async function deleteReport(id) {
  if (!confirm('Delete report ' + id + '? This removes its JSON and Markdown files.'))
    return;
  try {
    await api('DELETE', '/api/reports/' + encodeURIComponent(id));
    if (openReportId === id) {
      openReportId = null;
      document.getElementById('reportdetail').innerHTML = '';
    }
    loadReports();
  } catch (err) {
    document.getElementById('reportdetail').innerHTML =
      '<p class="muted">Error: ' + esc(err.message) + '</p>';
  }
}
async function viewReport(id) {
  openReportId = id;
  const box = document.getElementById('reportdetail');
  try {
    const r = await api('GET', '/api/reports/' + encodeURIComponent(id));
    const p = r.profile || {}, t = (r.results || {}).totals || {}, d = r.derived || {};
    const lat = t.latency_ms || {};
    const profRows = Object.keys(p).map(k =>
      '<tr><td>' + esc(k) + '</td><td>' + esc(p[k]) + '</td></tr>').join('');
    const gw = r.gateway || {};
    const gwText = Object.keys(gw).length
      ? Object.keys(gw).map(k => esc(k) + ': ' + esc(gw[k])).join(', ') : '—';
    const sc = r.scorecard || {};
    const scRow = (name, v) => (v === null || v === undefined) ? '' :
      '<tr><td>' + name + '</td><td>' + v + '</td></tr>';
    const scorecardHtml = !Object.keys(sc).length ? '' :
      '<h2>Scorecard</h2>' +
      (sc.verdict ? '<p><strong>Verdict:</strong> ' + esc(sc.verdict) + '</p>' : '') +
      '<table><thead><tr><th>Metric</th><th>Value</th></tr></thead><tbody>' +
      scRow('Values read/s', num(sc.values_read_per_sec, 2)) +
      scRow('Poll efficiency', (sc.poll_efficiency_pct === null || sc.poll_efficiency_pct === undefined) ? null :
        num(sc.poll_efficiency_pct, 2) + '%' +
        ((sc.effective_update_interval_ms === null || sc.effective_update_interval_ms === undefined) ? '' :
          ' (effective interval ' + num(sc.effective_update_interval_ms, 1) + ' ms)')) +
      scRow('Worst-window values/s', num(sc.worst_bucket_values_per_sec, 2)) +
      scRow('Tag coverage', (sc.coverage_pct === null || sc.coverage_pct === undefined) ? null :
        num(sc.coverage_pct, 2) + '%') +
      scRow('Errors', (sc.errors === null || sc.errors === undefined) ? null :
        sc.errors + ' (' + num(sc.error_rate_pct, 3) + '%)') +
      scRow('Gateway CPU peak', (sc.gateway_cpu_pct_peak === null || sc.gateway_cpu_pct_peak === undefined) ? null :
        num(sc.gateway_cpu_pct_peak, 1) + '%') +
      scRow('Gateway memory peak', (sc.gateway_rss_bytes_peak === null || sc.gateway_rss_bytes_peak === undefined) ? null :
        fmtBytes(sc.gateway_rss_bytes_peak)) +
      scRow('Gateway ping p95', (sc.gateway_ping_ms_p95 === null || sc.gateway_ping_ms_p95 === undefined) ? null :
        num(sc.gateway_ping_ms_p95, 2) + ' ms') +
      '</tbody></table>';
    box.innerHTML =
      '<h2>Report — ' + esc(r.label) + '</h2>' +
      '<p class="muted">Generated ' + esc(r.generated_at) + ' · gateway: ' + gwText +
      ' · <a href="/api/reports/' + encodeURIComponent(id) + '.md">raw Markdown</a></p>' +
      scorecardHtml +
      '<table><thead><tr><th>Metric</th><th>Value</th></tr></thead><tbody>' +
      '<tr><td>Duration (s)</td><td>' + num(p.duration_seconds, 2) + '</td></tr>' +
      '<tr><td>Total requests</td><td>' + fmt(t.requests) + '</td></tr>' +
      '<tr><td>Avg requests/s</td><td>' + num(d.avg_requests_per_sec, 2) + '</td></tr>' +
      '<tr><td>Values read/s</td><td>' + num(d.values_read_per_sec, 2) + '</td></tr>' +
      '<tr><td>Poll efficiency</td><td>' + num(d.poll_efficiency_pct, 2) + '%</td></tr>' +
      '<tr><td>Errors</td><td>' + fmt(t.errors) + ' (' + num(d.error_rate_pct, 3) + '%)</td></tr>' +
      '<tr><td>Latency avg / p95 / max (ms)</td><td>' + num(lat.avg, 3) + ' / ' +
      num(lat.p95, 3) + ' / ' + num(lat.max, 3) + '</td></tr>' +
      '</tbody></table>' +
      '<h2>Profile</h2>' +
      '<table><thead><tr><th>Setting</th><th>Value</th></tr></thead><tbody>' +
      profRows + '</tbody></table>' +
      (() => {
        const c = r.gateway_config || {};
        const bits = [];
        if (c.version) bits.push('Ignition ' + esc(c.version));
        if (c.runtime_version) bits.push('Java ' + esc(c.runtime_version));
        if (c.os) bits.push(esc(c.os));
        if (c.heap_max_mb !== null && c.heap_max_mb !== undefined)
          bits.push('heap max ' + c.heap_max_mb + ' MB' +
            (c.heap_source ? ' (' + esc(c.heap_source) + ')' : ''));
        if (c.host_cpu_count) bits.push(c.host_cpu_count + ' cores');
        if (c.host_ram_bytes) bits.push(fmtBytes(c.host_ram_bytes) + ' RAM');
        return bits.length ?
          '<p class="muted">Gateway config: ' + bits.join(' · ') + '</p>' : '';
      })();
  } catch (err) { box.innerHTML = '<p class="muted">Error: ' + esc(err.message) + '</p>'; }
}
document.getElementById('btn-reports').addEventListener('click', loadReports);
loadReports();
let sweepTimer = null;
function sweepModeChanged() {
  // The gateway restart command only applies to prune mode.
  const mode = document.getElementById('sweep_mode').value;
  document.getElementById('sweep_restart_row').style.display =
    mode === 'prune' ? '' : 'none';
}
document.getElementById('sweep_mode').addEventListener('change', sweepModeChanged);
sweepModeChanged();
function renderSweep(d) {
  document.getElementById('sweepauth').style.display =
    d.auth_configured ? 'none' : '';
  // Never prefill the server's own restart command into the page —
  // just note that one is configured (the value stays server-side).
  document.getElementById('sweep_gateway_restart_cmd').placeholder =
    d.gateway_restart_cmd_configured
      ? 'configured on server — leave blank to use it'
      : 'optional — e.g. docker restart ignition-gateway';
  // Gateway re-auth (chunk R): a restart can cost the sweep its
  // gateway session (HTTP 401) — say whether the server can
  // recover from that on its own.
  document.getElementById('sweep_reauth_hint').textContent =
    d.gateway_reauth_configured
      ? 'Gateway re-auth is configured on the server: if a restart '
        + 'costs the sweep its gateway session (HTTP 401), it '
        + 're-authenticates once and retries the failed call.'
      : 'Gateway re-auth is NOT configured on the server '
        + '(GATEWAY_REAUTH_CMD + GATEWAY_AUTH_FILE): a gateway '
        + 'session lost to a restart will fail the step.';
  document.getElementById('btn-sweep-start').disabled =
    !d.auth_configured || d.state === 'running';
  document.getElementById('btn-sweep-stop').disabled = d.state !== 'running';
  let line = 'State: ' + d.state;
  if (d.current_step) line += ' · step ' + (d.current_step.index + 1) +
    ' of ' + d.current_step.total_steps + ' (' + fmt(d.current_step.tags) +
    ' tags)';
  if (d.headline && d.headline.statement) line += ' · ' + d.headline.statement;
  if (d.error) line += ' · error: ' + d.error;
  document.getElementById('sweepstatus').textContent = line;
  // Display sorted by tag total (a copy — the snapshot itself
  // stays in execution order, refinement steps last); refined
  // rows are marked "(refine)".
  const stepRows = (d.steps || []).slice()
    .sort((a, b) => a.total_tags - b.total_tags);
  document.getElementById('sweeprows').innerHTML = stepRows.map(r =>
    '<tr><td>' + fmt(r.total_tags) + '</td><td>' +
    num(r.values_read_per_sec, 1) + '</td><td>' +
    (r.poll_efficiency_pct === null || r.poll_efficiency_pct === undefined
      ? '—' : num(r.poll_efficiency_pct, 2) + '%') + '</td><td>' +
    num(r.effective_update_interval_ms, 1) + '</td><td>' + fmt(r.errors) +
    '</td><td>' + esc(r.status) + (r.refined ? ' (refine)' : '') +
    (r.failure_reason ? ': ' + esc(r.failure_reason) : '') +
    '</td></tr>').join('');
}
async function refreshSweep() {
  try {
    const d = await api('GET', '/api/sweep');
    renderSweep(d);
    return d.state;
  } catch (e) { return null; }
}
function sweepEnsurePolling() {
  if (sweepTimer !== null) return;
  sweepTimer = setInterval(async () => {
    const state = await refreshSweep();
    if (state !== 'running' && sweepTimer !== null) {
      clearInterval(sweepTimer);
      sweepTimer = null;
      loadReports();  // the finished sweep's files land in the store
    }
  }, 2000);
}
document.getElementById('sweepform').addEventListener('submit', async (e) => {
  e.preventDefault();
  const gwUrl = document.getElementById('sweep_gateway_url').value.trim();
  const body = {
    steps: document.getElementById('sweep_steps').value,
    devices: parseInt(document.getElementById('sweep_devices').value, 10),
    mode: document.getElementById('sweep_mode').value,
    tag_group: document.getElementById('sweep_tag_group').value,
    threshold: parseFloat(document.getElementById('sweep_threshold').value),
    step_duration: parseFloat(document.getElementById('sweep_step_duration').value),
    settle_seconds: parseFloat(document.getElementById('sweep_settle').value),
    refine: document.getElementById('sweep_refine').checked,
    refine_tolerance_tags: parseInt(document.getElementById('sweep_refine_tolerance').value, 10),
    label: document.getElementById('sweep_label').value,
  };
  if (gwUrl) body.gateway_url = gwUrl;
  if (body.mode === 'prune') {
    const restartCmd =
      document.getElementById('sweep_gateway_restart_cmd').value.trim();
    if (restartCmd) body.gateway_restart_cmd = restartCmd;
  }
  try {
    renderSweep(await api('POST', '/api/sweep/start', body));
    sweepEnsurePolling();
  } catch (err) {
    document.getElementById('sweepstatus').textContent = 'Error: ' + err.message;
  }
});
document.getElementById('btn-sweep-stop').addEventListener('click', async () => {
  try { renderSweep(await api('POST', '/api/sweep/stop')); }
  catch (err) {
    document.getElementById('sweepstatus').textContent = 'Error: ' + err.message;
  }
});
refreshSweep().then(state => { if (state === 'running') sweepEnsurePolling(); });
// -- Endurance soak ------------------------------------------------------
let soakTimer = null;
function renderSoak(d) {
  document.getElementById('btn-soak-start').disabled = d.state === 'running';
  document.getElementById('btn-soak-stop').disabled = d.state !== 'running';
  let line = 'State: ' + d.state;
  if (d.config) line += ' · ' + fmt(d.windows_so_far) + ' window(s), ' +
    num(d.elapsed_s, 0) + 's elapsed';
  const latest = d.latest_window;
  if (latest) line += ' · latest ' + num(latest.values_read_per_sec, 1) +
    ' values/s';
  if (d.drift_pct_per_hour !== null && d.drift_pct_per_hour !== undefined)
    line += ' · drift ' + num(d.drift_pct_per_hour, 2) + '%/hour';
  if (d.verdict) line += ' · verdict: ' + d.verdict;
  if (d.error) line += ' · error: ' + d.error;
  document.getElementById('soakstatus').textContent = line;
  document.getElementById('soakrows').innerHTML =
    (d.windows || []).map(w =>
      '<tr><td>' + fmt((w.index || 0) + 1) + '</td><td>' +
      num(w.t_offset_s, 0) + '</td><td>' +
      num(w.values_read_per_sec, 1) + '</td><td>' +
      (w.poll_efficiency_pct === null || w.poll_efficiency_pct === undefined
        ? '—' : num(w.poll_efficiency_pct, 2) + '%') + '</td><td>' +
      fmt(w.errors) + '</td><td>' + fmtBytes(w.gateway_rss_bytes) +
      '</td></tr>').join('');
}
async function refreshSoak() {
  try {
    const d = await api('GET', '/api/soak');
    renderSoak(d);
    return d.state;
  } catch (e) { return null; }
}
function soakEnsurePolling() {
  if (soakTimer !== null) return;
  soakTimer = setInterval(async () => {
    const state = await refreshSoak();
    if (state !== 'running' && soakTimer !== null) {
      clearInterval(soakTimer);
      soakTimer = null;
      loadReports();  // the finished soak's files land in the store
    }
  }, 2000);
}
document.getElementById('soakform').addEventListener('submit', async (e) => {
  e.preventDefault();
  const gwUrl = document.getElementById('soak_gateway_url').value.trim();
  const body = {
    duration_minutes: parseFloat(document.getElementById('soak_duration_min').value),
    sample_seconds: parseFloat(document.getElementById('soak_sample').value),
    label: document.getElementById('soak_label').value,
  };
  if (gwUrl) body.gateway_url = gwUrl;
  try {
    renderSoak(await api('POST', '/api/soak/start', body));
    soakEnsurePolling();
  } catch (err) {
    document.getElementById('soakstatus').textContent = 'Error: ' + err.message;
  }
});
document.getElementById('btn-soak-stop').addEventListener('click', async () => {
  try { renderSoak(await api('POST', '/api/soak/stop')); }
  catch (err) {
    document.getElementById('soakstatus').textContent = 'Error: ' + err.message;
  }
});
refreshSoak().then(state => { if (state === 'running') soakEnsurePolling(); });
// -- Fault injection ---------------------------------------------------
// The toggle is a view of the server's state, never local click state:
// every refresh re-reads GET /api/faults and re-checks (or unchecks)
// the switch for the selected scope, so API-set faults appear here
// and an expired blackout flips its own switch off.
let faultState = {devices: {}, all: null};
let faultDevices = [];
function faultDescribe(f) {
  if (!f) return 'none';
  if (f.type === 'latency')
    return 'latency ' + f.delay_ms + ' ms' + (f.jitter_ms ? ' ±' + f.jitter_ms + ' ms' : '');
  if (f.type === 'exception')
    return 'exception code ' + f.exception_code + ', ' + f.percent + '% of requests';
  if (f.type === 'no_response') return 'no response, ' + f.percent + '% of requests';
  if (f.type === 'drop') return 'drop connection, ' + f.percent + '% of requests';
  if (f.type === 'malformed')
    return 'malformed (' + f.variant + '), ' + f.percent + '% of requests';
  if (f.type === 'blackout')
    return 'blackout ' + f.duration_s + ' s' +
      (f.seconds_remaining !== undefined && f.seconds_remaining !== null
        ? ' (' + f.seconds_remaining + ' s left)' : '');
  return String(f.type);
}
function faultScope() { return document.getElementById('fault_device').value; }
function faultForScope(scope) {
  return scope === 'all' ? faultState.all : (faultState.devices[scope] || null);
}
function faultTypeChanged() {
  const type = document.getElementById('fault_type').value;
  for (const g of document.querySelectorAll('.fgroup'))
    g.style.display = g.dataset.types.split(' ').includes(type) ? '' : 'none';
}
document.getElementById('fault_type').addEventListener('change', faultTypeChanged);
function faultFillForm(f) {
  document.getElementById('fault_type').value = f.type;
  if (f.type === 'latency') {
    document.getElementById('fault_delay_ms').value = f.delay_ms;
    document.getElementById('fault_jitter_ms').value = f.jitter_ms;
  }
  if (f.type === 'exception')
    document.getElementById('fault_exception_code').value = f.exception_code;
  if (f.percent !== undefined)
    document.getElementById('fault_percent').value = f.percent;
  if (f.type === 'malformed')
    document.getElementById('fault_variant').value = f.variant;
  if (f.type === 'blackout')
    document.getElementById('fault_duration_s').value = f.duration_s;
  faultTypeChanged();
}
function faultSyncForm() {
  const f = faultForScope(faultScope());
  const toggle = document.getElementById('fault_toggle');
  toggle.checked = !!f;
  if (f) faultFillForm(f);
  // Settings lock while a fault is on for the selected scope:
  // flip the switch off to change them.
  for (const el of document.querySelectorAll('#faultform .fparam'))
    el.disabled = !!f;
  faultTypeChanged();
  renderFaultRows();
}
function renderFaultRows() {
  const entries = [];
  if (faultState.all) entries.push(['all', 'All devices', faultState.all]);
  for (const name of Object.keys(faultState.devices || {}))
    if (faultState.devices[name]) entries.push([name, name, faultState.devices[name]]);
  const rows = document.getElementById('faultrows');
  if (!entries.length) {
    rows.innerHTML = '<tr><td colspan="3" class="muted">No faults active.</td></tr>';
    return;
  }
  rows.innerHTML = entries.map(([scope, label, f]) =>
    '<tr><td>' + esc(label) + '</td><td>' + esc(faultDescribe(f)) + '</td>' +
    '<td><input type="checkbox" class="fault-row-toggle" data-scope="' +
    esc(scope) + '" checked></td></tr>').join('');
  for (const box of rows.querySelectorAll('.fault-row-toggle'))
    box.addEventListener('change', async () => {
      if (!box.checked) await faultPost(box.dataset.scope, null);
    });
}
function faultFromForm() {
  const type = document.getElementById('fault_type').value;
  const num = (id) => parseFloat(document.getElementById(id).value);
  if (type === 'latency')
    return {type, delay_ms: num('fault_delay_ms'), jitter_ms: num('fault_jitter_ms')};
  if (type === 'exception')
    return {type,
            exception_code: parseInt(document.getElementById('fault_exception_code').value, 10),
            percent: num('fault_percent')};
  if (type === 'no_response' || type === 'drop')
    return {type, percent: num('fault_percent')};
  if (type === 'malformed')
    return {type, variant: document.getElementById('fault_variant').value,
            percent: num('fault_percent')};
  return {type, duration_s: num('fault_duration_s')};
}
async function faultPost(scope, fault) {
  const msgEl = document.getElementById('faultmsg');
  try {
    faultState = await api('POST', '/api/faults', {device: scope, fault});
    msgEl.textContent = fault ? 'Fault on: ' + scope : 'Fault cleared: ' + scope;
  } catch (err) {
    msgEl.textContent = 'Error: ' + err.message;
  }
  faultSyncForm();
}
document.getElementById('fault_toggle').addEventListener('change', async (e) => {
  await faultPost(faultScope(), e.target.checked ? faultFromForm() : null);
});
document.getElementById('fault_device').addEventListener('change', faultSyncForm);
async function refreshFaults() {
  try {
    faultState = await api('GET', '/api/faults');
    // Keep the device select in step with the configured devices.
    const st = await api('GET', '/api/status');
    const names = (st.devices || []).map(d => d.name);
    if (names.join() !== faultDevices.join()) {
      faultDevices = names;
      const sel = document.getElementById('fault_device');
      const current = sel.value;
      sel.innerHTML = '<option value="all">All devices</option>' +
        names.map(n => '<option value="' + esc(n) + '">' + esc(n) + '</option>').join('');
      if (current === 'all' || names.includes(current)) sel.value = current;
    }
    faultSyncForm();
  } catch (e) { /* transient; next poll retries */ }
}
faultTypeChanged();
function fmtBytes(n) {
  if (n === null || n === undefined) return '—';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let v = Number(n), i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return v.toFixed(i ? 2 : 0) + ' ' + units[i];
}
async function refreshGateway() {
  const el = document.getElementById('gwinfo');
  if (!el) return;
  try {
    const g = await api('GET', '/api/gateway');
    el.textContent =
      'State: ' + fmt(g.state) +
      ' · StatusPing: ' + num(g.ping_ms, 1) + ' ms' +
      ' · Trial left: ' + fmt(g.trial_seconds_left) + ' s' +
      ' · Process: ' + (g.proc_pid ? ('pid ' + g.proc_pid) : 'not found on this host') +
      ' · Process CPU: ' + num(g.proc_cpu_pct, 1) + '%' +
      ' · Process RSS: ' + fmtBytes(g.proc_rss_bytes) +
      ((g.gateway_config && g.gateway_config.heap_max_mb !== null &&
        g.gateway_config.heap_max_mb !== undefined)
        ? ' · Heap max: ' + g.gateway_config.heap_max_mb + ' MB' : '') +
      ' · sampled: ' + fmt(g.sampled_at);
  } catch (e) { /* transient; next poll retries */ }
}
async function refresh() {
  refreshGateway();
  refreshFaults();
  try {
    const s = await api('GET', '/api/stats');
    const t = s.totals;
    document.getElementById('totals').textContent =
      'Total: ' + t.requests + ' requests, ' + Number(t.requests_per_sec).toFixed(1) +
      ' req/s, ' + t.reads + ' reads, ' + t.writes + ' writes, ' + t.errors +
      ' errors, ' + t.active_connections + ' active connections';
    document.getElementById('devrows').innerHTML = s.devices.map(d =>
      '<tr><td>' + d.name + '</td><td>' + d.port + '</td><td>' + d.tags + '</td><td>' +
      d.requests + '</td><td>' + Number(d.requests_per_sec).toFixed(1) + '</td><td>' +
      fmt(d.reads) + '</td><td>' + fmt(d.writes) + '</td><td>' + fmt(d.errors) + '</td><td>' +
      d.active_connections + '</td><td>' + fmt(d.last_client) + '</td></tr>').join('');
    const st = await api('GET', '/api/status');
    document.getElementById('runstate').textContent = st.running ? 'RUNNING' : 'stopped';
  } catch (e) { /* transient; next poll retries */ }
}
refresh();
setInterval(refresh, 2000);
</script>
</body>
</html>
"""


# Shown only when the server was started with --gateway-url: live
# gateway health from GET /api/gateway (fed by a background sampler).
_GATEWAY_CARD = """<div class="card">
  <h2>Gateway under test — live</h2>
  <p id="gwinfo" class="muted">loading…</p>
  <p class="muted">State, StatusPing latency and trial clock come from
  the gateway itself; process CPU/RSS come from same-host sampling of
  the gateway's Java process (bare-metal style) and stay blank when
  the process isn't visible from this host.</p>
</div>

"""


def render_dashboard(cfg: Config, gateway_enabled: bool = False) -> str:
    return (
        _DASHBOARD.replace("__DEVICE_COUNT__", str(cfg.device_count))
        .replace("__TOTAL_TAGS__", str(cfg.total_tags))
        .replace("__BASE_PORT__", str(cfg.base_port))
        .replace("__VALUE_UPDATE_MS__", str(cfg.value_update_ms))
        .replace("__GATEWAY_CARD__", _GATEWAY_CARD if gateway_enabled else "")
    )


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


class WebHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying the simulator + its event-loop bridge."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, sim, loop_runner, reports_dir=None,
                 gateway_url=None, gateway_process="ignition",
                 gateway_pid=None, gateway_sampler=None, gateway_conf=None,
                 sweep_runner_factory=None, soak_runner_factory=None):
        """loop_runner: object with run(coro, timeout=None) -> result,
        e.g. app.LoopThread; or an asyncio loop (run_coroutine_threadsafe
        is used); or None (a private LoopThread is created lazily).

        reports_dir: directory holding stored benchmark reports
        (``<id>.json`` + ``<id>.md`` pairs); default ./reports.
        It is read fresh on every request, so report files dropped in
        externally appear without a restart.

        gateway_url/process/pid: when gateway_url is set, a background
        GatewaySampler (5 s interval) polls the gateway under test and
        GET /api/gateway serves its latest sample; the dashboard grows
        a Gateway card. gateway_sampler injects a prebuilt sampler
        (tests); it wins over the URL arguments. gateway_url is also
        the default target for dashboard-launched sweeps.

        sweep_runner_factory: builds the SweepRunner for dashboard
        sweeps (tests inject a fake); defaults to the real runner.

        soak_runner_factory: builds the SoakRunner for dashboard
        endurance soaks (tests inject a fake); defaults to the
        real runner."""
        self.sim = sim
        self.loop_runner = loop_runner
        self.reports_dir = Path(reports_dir) if reports_dir else Path("reports")
        self.gateway_url = gateway_url
        self.sim_started_at: float | None = None
        super().__init__(server_address, _Handler)
        # The address this server is actually bound to, as a loopback
        # URL — the sweep runner's sim client points here (its
        # self-calls are safe: ThreadingHTTPServer, one thread per
        # request).
        self.self_url = f"http://127.0.0.1:{self.server_address[1]}"
        self.sweep_control = SweepControl(
            self, runner_factory=sweep_runner_factory
        )
        self.soak_control = SoakControl(
            self, runner_factory=soak_runner_factory
        )
        self.gateway_sampler = gateway_sampler
        if self.gateway_sampler is None and gateway_url:
            self.gateway_sampler = GatewaySampler(
                gateway_url=gateway_url,
                process_match=gateway_process,
                process_pid=gateway_pid,
                interval=5.0,
                gateway_conf=gateway_conf,
            ).start()

    def server_close(self):
        if getattr(self, "sweep_control", None) is not None:
            try:
                self.sweep_control.shutdown()
            except Exception:
                pass
        if getattr(self, "soak_control", None) is not None:
            try:
                self.soak_control.shutdown()
            except Exception:
                pass
        if getattr(self, "gateway_sampler", None) is not None:
            try:
                self.gateway_sampler.stop()
            except Exception:
                pass
            self.gateway_sampler = None
        super().server_close()

    # -- live gateway view ----------------------------------------------------
    def gateway_dict(self) -> dict | None:
        """Latest gateway sample in /api/gateway shape, or None when
        gateway monitoring is not configured on this server."""
        sampler = getattr(self, "gateway_sampler", None)
        if sampler is None:
            return None
        latest = sampler.latest or {}
        result = {
            "state": latest.get("state"),
            "ping_ms": latest.get("ping_ms"),
            "trial_seconds_left": latest.get("trial_s"),
            "proc_pid": latest.get("proc_pid"),
            "proc_cpu_pct": latest.get("proc_cpu_pct"),
            "proc_rss_bytes": latest.get("proc_rss_bytes"),
            "sampled_at": latest.get("sampled_at"),
        }
        config_fn = getattr(sampler, "gateway_config", None)
        if callable(config_fn):
            try:
                result["gateway_config"] = config_fn()
            except Exception:
                pass  # static config is additive; never fail the sample
        return result

    # -- stored benchmark reports ---------------------------------------------
    def list_reports(self) -> list[dict]:
        """Headline summaries of every parseable report, newest first."""
        summaries = []
        try:
            paths = sorted(self.reports_dir.glob("*.json"))
        except OSError:
            return summaries
        for path in paths:
            try:
                report = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue  # malformed report file: skip, never a 500
            if not isinstance(report, dict):
                continue
            summaries.append(_report_summary(path.stem, report))
        summaries.sort(
            key=lambda s: (str(s.get("generated_at") or ""), s["id"]),
            reverse=True,
        )
        return summaries

    def read_report(self, report_id: str) -> dict | None:
        """Full report JSON for an id, or None if there is no such file."""
        path = self.reports_dir / f"{report_id}.json"
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return report if isinstance(report, dict) else None

    def read_report_markdown(self, report_id: str) -> str | None:
        """Stored Markdown rendering for an id (rendered on the fly from
        the JSON if the .md half of the pair is missing)."""
        path = self.reports_dir / f"{report_id}.md"
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            pass
        report = self.read_report(report_id)
        if report is None:
            return None
        try:
            kind = report.get("kind")
            if kind == "endurance-soak":
                return soak_mod.render_soak_markdown(report)
            if kind == "capacity-sweep":
                return sweep_mod.render_sweep_markdown(report)
            return report_mod.render_markdown(report)
        except (KeyError, TypeError):
            return None

    def delete_report(self, report_id: str) -> bool:
        """Remove a stored report's <id>.json + <id>.md files (either
        half may exist alone). True when at least one file was removed.
        The caller validates the id with _valid_report_id first, so the
        paths built here can never leave the reports directory."""
        removed = False
        for suffix in (".json", ".md"):
            try:
                (self.reports_dir / f"{report_id}{suffix}").unlink()
                removed = True
            except OSError:
                pass
        return removed

    def save_report(self, report: dict) -> dict:
        """Store a report dict as <stem>.json + <stem>.md; return its summary."""
        stem = report_mod.report_stem(report)
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        (self.reports_dir / f"{stem}.json").write_text(
            json.dumps(report, indent=2), encoding="utf-8"
        )
        (self.reports_dir / f"{stem}.md").write_text(
            report_mod.render_markdown(report), encoding="utf-8"
        )
        return _report_summary(stem, report)

    # -- async bridging -----------------------------------------------------
    def run_sim_coro(self, coro, timeout: float | None = 120):
        runner = self.loop_runner
        if runner is None:
            from .app import LoopThread

            runner = self.loop_runner = LoopThread()
            runner.start()
        if hasattr(runner, "run"):
            return runner.run(coro, timeout=timeout)
        # Bare event loop.
        fut = asyncio.run_coroutine_threadsafe(coro, runner)
        return fut.result(timeout)

    # -- simulator lifecycle (called from handler threads) ------------------
    def sim_start(self) -> None:
        if not self.sim.running:
            self.run_sim_coro(self.sim.start())
        if self.sim.running and self.sim_started_at is None:
            self.sim_started_at = time.time()

    def sim_stop(self) -> None:
        if self.sim.running:
            self.run_sim_coro(self.sim.stop())
        self.sim_started_at = None

    def sim_restart(self) -> None:
        self.sim_stop()
        self.sim_start()

    # -- shared views --------------------------------------------------------
    def current_plans(self):
        # The simulator's plan is authoritative only while it is running;
        # a stopped simulator may still hold the previous run's plan,
        # which must not shadow the current config (arbiter fix, Dec 8:
        # PUT /api/config after stop reported the old plan).
        if getattr(self.sim, "running", False):
            plans = getattr(self.sim, "plan", None)
            if plans:
                return list(plans)
        return build_plan(self.sim.config)

    def plan_summary(self) -> list[dict]:
        return [
            {"name": p.name, "port": p.port, "tag_count": p.tag_count}
            for p in self.current_plans()
        ]

    # -- fault injection ---------------------------------------------------
    def _fault_registry(self):
        return getattr(self.sim, "faults", None)

    def faults_dict(self) -> dict:
        """GET /api/faults shape: each device's own fault slot plus the
        ``all`` slot. Simulators without a registry report no faults."""
        names = [p.name for p in self.current_plans()]
        registry = self._fault_registry()
        if registry is None or not hasattr(registry, "snapshot"):
            return {"devices": {name: None for name in names}, "all": None}
        return registry.snapshot(names)

    def faults_summary(self) -> dict:
        """Compact *effective* fault view for /api/status and reports:
        what each device will actually do, plus the ``all`` slot."""
        names = [p.name for p in self.current_plans()]
        registry = self._fault_registry()
        if registry is None or not hasattr(registry, "effective_snapshot"):
            return {"devices": {name: None for name in names}, "all": None}
        return registry.effective_snapshot(names)

    def status_dict(self) -> dict:
        running = bool(self.sim.running)
        if running and self.sim_started_at is None:
            self.sim_started_at = time.time()
        uptime = (
            round(time.time() - self.sim_started_at, 3)
            if running and self.sim_started_at is not None
            else None
        )
        return {
            "running": running,
            "uptime_seconds": uptime,
            "config": self.sim.config.to_dict(),
            "devices": [
                {**d, "running": running} for d in self.plan_summary()
            ],
            "faults": self.faults_summary(),
        }

    def stats_dict(self) -> dict:
        plans = self.current_plans()
        registry = getattr(self.sim, "stats", None)
        if registry is not None and hasattr(registry, "snapshot_all"):
            data = registry.snapshot_all(plans)
            coverage_fn = getattr(self.sim, "coverage", None)
            if callable(coverage_fn):
                try:
                    data["coverage"] = coverage_fn()
                except Exception:
                    pass  # coverage is additive; never fail stats over it
            return data
        return {
            "totals": {
                "requests": 0,
                "requests_per_sec": 0.0,
                "reads": 0,
                "writes": 0,
                "errors": 0,
                "values_returned": 0,
                "values_written": 0,
                "faults_injected": 0,
                "latency_ms": {"avg": 0.0, "p95": 0.0, "max": 0.0},
                "active_connections": 0,
                "total_connections": 0,
            },
            "devices": [
                {
                    "name": p.name,
                    "port": p.port,
                    "tags": p.tag_count,
                    "requests": 0,
                    "requests_per_sec": 0.0,
                    "by_function_code": {},
                    "active_connections": 0,
                    "last_client": None,
                    "last_request_at": None,
                }
                for p in plans
            ],
        }


def make_server(sim, server_address, loop_runner=None, reports_dir=None,
                gateway_url=None, gateway_process="ignition", gateway_pid=None,
                gateway_sampler=None, gateway_conf=None,
                sweep_runner_factory=None,
                soak_runner_factory=None) -> WebHTTPServer:
    """Build (but do not start) the web server for a Simulator instance."""
    return WebHTTPServer(
        server_address, sim, loop_runner, reports_dir=reports_dir,
        gateway_url=gateway_url, gateway_process=gateway_process,
        gateway_pid=gateway_pid, gateway_sampler=gateway_sampler,
        gateway_conf=gateway_conf, sweep_runner_factory=sweep_runner_factory,
        soak_runner_factory=soak_runner_factory,
    )


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

_EXPORTS = {
    "tags.json",
    "tags.csv",
    "devices.json",
    "ignition_setup.py",
    "tag-groups.zip",
    "bundle.zip",
}


class _Handler(BaseHTTPRequestHandler):
    server: WebHTTPServer
    protocol_version = "HTTP/1.1"

    # -- plumbing ------------------------------------------------------------
    def log_message(self, fmt, *args):  # keep stdout/test output clean
        pass

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def _send(self, status: int, body: bytes, content_type: str, filename: str | None = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, obj):
        self._send(status, json.dumps(obj).encode("utf-8"), "application/json")

    def _error(self, status: int, message: str):
        self._send_json(status, {"error": message})

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _sim_host(self, query: dict) -> str:
        override = query.get("sim_host", [None])[0]
        if override:
            return override
        host_header = self.headers.get("Host")
        if host_header:
            host_header = host_header.strip()
            if host_header.startswith("["):  # IPv6 literal
                end = host_header.find("]")
                if end > 0:
                    return host_header[1:end]
            host = host_header.rsplit(":", 1)[0] if ":" in host_header else host_header
            if host:
                return host
        return "127.0.0.1"

    # -- routing ---------------------------------------------------------------
    def _dispatch(self, method: str):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        try:
            if path == "/":
                if method != "GET":
                    return self._error(405, "method not allowed")
                body = render_dashboard(
                    self.server.sim.config,
                    gateway_enabled=self.server.gateway_sampler is not None,
                ).encode("utf-8")
                return self._send(200, body, "text/html; charset=utf-8")

            if path == "/api/gateway":
                if method != "GET":
                    return self._error(405, "method not allowed")
                gateway = self.server.gateway_dict()
                if gateway is None:
                    return self._error(
                        404,
                        "gateway monitoring is not configured on this "
                        "server (start it with --gateway-url)",
                    )
                return self._send_json(200, gateway)

            if path == "/api/sweep":
                if method != "GET":
                    return self._error(405, "method not allowed")
                return self._send_json(
                    200, self.server.sweep_control.snapshot()
                )

            if path == "/api/sweep/start":
                if method != "POST":
                    return self._error(405, "method not allowed")
                return self._sweep_start()

            if path == "/api/sweep/stop":
                if method != "POST":
                    return self._error(405, "method not allowed")
                ok, result = self.server.sweep_control.stop()
                if not ok:
                    return self._error(409, result)
                return self._send_json(200, result)

            if path == "/api/soak":
                if method != "GET":
                    return self._error(405, "method not allowed")
                return self._send_json(
                    200, self.server.soak_control.snapshot()
                )

            if path == "/api/soak/start":
                if method != "POST":
                    return self._error(405, "method not allowed")
                return self._soak_start()

            if path == "/api/soak/stop":
                if method != "POST":
                    return self._error(405, "method not allowed")
                ok, result = self.server.soak_control.stop()
                if not ok:
                    return self._error(409, result)
                return self._send_json(200, result)

            if path == "/api/config":
                if method == "GET":
                    return self._get_config()
                if method == "PUT":
                    return self._put_config()
                return self._error(405, "method not allowed")

            if path in ("/api/start", "/api/stop", "/api/restart"):
                if method != "POST":
                    return self._error(405, "method not allowed")
                return self._lifecycle(path.rsplit("/", 1)[1])

            if path == "/api/status":
                if method != "GET":
                    return self._error(405, "method not allowed")
                return self._send_json(200, self.server.status_dict())

            if path == "/api/stats":
                if method != "GET":
                    return self._error(405, "method not allowed")
                return self._stats(query)

            if path == "/api/stats/reset":
                if method != "POST":
                    return self._error(405, "method not allowed")
                return self._stats_reset()

            if path == "/api/faults":
                if method == "GET":
                    return self._send_json(200, self.server.faults_dict())
                if method == "POST":
                    return self._post_faults()
                return self._error(405, "method not allowed")

            if path == "/api/report":
                if method != "GET":
                    return self._error(405, "method not allowed")
                return self._report(query, markdown=False)

            if path == "/api/report.md":
                if method != "GET":
                    return self._error(405, "method not allowed")
                return self._report(query, markdown=True)

            if path == "/api/reports":
                if method == "GET":
                    return self._send_json(
                        200, {"reports": self.server.list_reports()}
                    )
                if method == "POST":
                    return self._post_report()
                return self._error(405, "method not allowed")

            if path.startswith("/api/reports/"):
                rest = path[len("/api/reports/"):]
                if method == "GET":
                    return self._get_stored_report(rest)
                if method == "DELETE":
                    return self._delete_stored_report(rest)
                return self._error(405, "method not allowed")

            if path.startswith("/api/export/"):
                if method != "GET":
                    return self._error(405, "method not allowed")
                name = path[len("/api/export/"):]
                if name not in _EXPORTS:
                    return self._error(404, f"unknown export: {name}")
                return self._export(name, query)

            return self._error(404, f"not found: {path}")
        except BrokenPipeError:
            raise
        except Exception as exc:  # validation errors surface as 400 via ValueError too
            return self._error(500, f"{type(exc).__name__}: {exc}")

    # -- endpoints -------------------------------------------------------------
    def _sweep_start(self):
        try:
            body = self._read_json_body()
        except (ValueError, UnicodeDecodeError) as exc:
            return self._error(400, f"invalid JSON body: {exc}")
        if not isinstance(body, dict):
            return self._error(400, "sweep body must be a JSON object")
        control = self.server.sweep_control
        if control.is_running():
            return self._error(409, "a sweep is already running")
        config, err = validate_sweep_body(body, self.server.gateway_url)
        if err:
            return self._error(400, err)
        if not control.auth_configured():
            return self._error(
                400,
                "gateway auth not configured: GATEWAY_COOKIE and "
                "GATEWAY_CSRF_TOKEN must both be set in the server's "
                "environment",
            )
        if not config["gateway_url"]:
            return self._error(
                400,
                "gateway_url is required: pass it in the request body "
                "or start the server with --gateway-url",
            )
        ok, result = control.start(config)
        if not ok:
            return self._error(409, result)
        return self._send_json(202, result)

    def _soak_start(self):
        try:
            body = self._read_json_body()
        except (ValueError, UnicodeDecodeError) as exc:
            return self._error(400, f"invalid JSON body: {exc}")
        if not isinstance(body, dict):
            return self._error(400, "soak body must be a JSON object")
        control = self.server.soak_control
        if control.is_running():
            return self._error(409, "a soak is already running")
        config, err = validate_soak_body(body, self.server.gateway_url)
        if err:
            return self._error(400, err)
        # No gateway-auth gate (unlike _sweep_start): a soak
        # changes nothing on the gateway — it only samples it,
        # read-only, when a gateway URL is known at all.
        ok, result = control.start(config)
        if not ok:
            return self._error(409, result)
        return self._send_json(202, result)

    def _get_config(self):
        data = self.server.sim.config.to_dict()
        data["running"] = bool(self.server.sim.running)
        self._send_json(200, data)

    def _put_config(self):
        try:
            body = self._read_json_body()
        except (ValueError, UnicodeDecodeError) as exc:
            return self._error(400, f"invalid JSON body: {exc}")
        if not isinstance(body, dict):
            return self._error(400, "config body must be a JSON object")
        sim = self.server.sim
        merged = sim.config.to_dict()
        merged.update(body)
        try:
            new_cfg = Config.from_dict(merged)
        except (TypeError, ValueError) as exc:
            return self._error(400, f"invalid config: {exc}")
        problems = new_cfg.validate()
        if problems:
            return self._error(400, "; ".join(problems))
        was_running = bool(sim.running)
        try:
            if was_running:
                self.server.sim_stop()
            sim.config = new_cfg
            if was_running:
                self.server.sim_start()
        except Exception as exc:
            return self._error(500, f"failed to apply config: {exc}")
        data = new_cfg.to_dict()
        data["running"] = bool(sim.running)
        data["plan"] = self.server.plan_summary()
        self._send_json(200, data)

    def _lifecycle(self, action: str):
        srv = self.server
        try:
            if action == "start":
                srv.sim_start()
            elif action == "stop":
                srv.sim_stop()
            else:
                srv.sim_restart()
        except Exception as exc:
            return self._error(500, f"{action} failed: {exc}")
        self._send_json(200, srv.status_dict())

    def _post_faults(self):
        try:
            body = self._read_json_body()
        except (ValueError, UnicodeDecodeError) as exc:
            return self._error(400, f"invalid JSON body: {exc}")
        if not isinstance(body, dict):
            return self._error(400, "fault body must be a JSON object")
        device = body.get("device")
        if not isinstance(device, str) or not device:
            return self._error(400, "fault body requires a 'device' name (or 'all')")
        names = [p.name for p in self.server.current_plans()]
        if device != "all" and device not in names:
            return self._error(404, f"unknown device: {device}")
        if "fault" not in body:
            return self._error(
                400, "fault body requires a 'fault' object (or null to clear)"
            )
        raw = body["fault"]
        registry = self.server._fault_registry()
        if registry is None:
            return self._error(500, "fault injection is not available on this server")
        if raw is None:
            registry.set_fault(device, None)
        else:
            try:
                fault = validate_fault(raw)
            except ValueError as exc:
                return self._error(400, str(exc))
            registry.set_fault(device, fault)
        self._send_json(200, self.server.faults_dict())

    def _stats_reset(self):
        sim = self.server.sim
        if hasattr(sim, "reset_stats"):
            sim.reset_stats()
        elif getattr(sim, "stats", None) is not None:
            sim.stats.reset()
        self._send_json(200, self.server.status_dict())

    def _report(self, query: dict, markdown: bool):
        sim = self.server.sim
        started = getattr(sim, "stats_started_at", None)
        if started is None:
            started = self.server.sim_started_at
        duration = max(time.time() - started, 0.0) if started else 0.0
        label = query.get("label", ["run"])[0] or "run"
        gateway_info = {}
        for param, key in (
            ("gateway_label", "label"),
            ("gateway_version", "version"),
            ("gateway_host", "host"),
        ):
            value = query.get(param, [None])[0]
            if value:
                gateway_info[key] = value
        report = report_mod.build_report(sim, duration, label, gateway_info)
        if markdown:
            body = report_mod.render_markdown(report).encode("utf-8")
            return self._send(
                200, body, "text/plain; charset=utf-8", "report.md"
            )
        self._send_json(200, report)

    def _get_stored_report(self, rest: str):
        markdown = rest.endswith(".md")
        report_id = rest[:-3] if markdown else rest
        if not _valid_report_id(report_id):
            return self._error(404, f"unknown report: {rest}")
        if markdown:
            text = self.server.read_report_markdown(report_id)
            if text is None:
                return self._error(404, f"unknown report: {report_id}")
            return self._send(200, text.encode("utf-8"), "text/markdown; charset=utf-8")
        report = self.server.read_report(report_id)
        if report is None:
            return self._error(404, f"unknown report: {report_id}")
        self._send_json(200, report)

    def _delete_stored_report(self, rest: str):
        # The id is validated exactly like the GET handlers validate
        # it, so a traversal attempt is a plain 404 and can never name
        # a file outside the reports directory.
        if not _valid_report_id(rest):
            return self._error(404, f"unknown report: {rest}")
        if not self.server.delete_report(rest):
            return self._error(404, f"unknown report: {rest}")
        return self._send_json(200, {"deleted": rest})

    def _post_report(self):
        try:
            body = self._read_json_body()
        except (ValueError, UnicodeDecodeError) as exc:
            return self._error(400, f"invalid JSON body: {exc}")
        if not isinstance(body, dict):
            return self._error(400, "report body must be a JSON object")
        missing = [k for k in report_mod.REQUIRED_KEYS if k not in body]
        if missing:
            return self._error(
                400, f"report is missing required keys: {', '.join(missing)}"
            )
        try:
            summary = self.server.save_report(body)
        except (KeyError, TypeError, ValueError) as exc:
            return self._error(400, f"report could not be stored: {exc}")
        self._send_json(201, summary)

    def _stats(self, query: dict):
        data = self.server.stats_dict()
        device = query.get("device", [None])[0]
        if device:
            for dev in data.get("devices", []):
                if dev.get("name") == device:
                    return self._send_json(200, dev)
            return self._error(404, f"unknown device: {device}")
        self._send_json(200, data)

    def _export(self, name: str, query: dict):
        cfg = self.server.sim.config
        sim_host = self._sim_host(query)
        if name == "tags.json":
            payload = json.dumps(export_mod.tags_json(cfg), indent=2).encode("utf-8")
            return self._send(200, payload, "application/json", "tags.json")
        if name == "tags.csv":
            return self._send(
                200, export_mod.tags_csv(cfg).encode("utf-8"), "text/csv", "tags.csv"
            )
        if name == "devices.json":
            payload = json.dumps(export_mod.devices_json(cfg), indent=2).encode("utf-8")
            return self._send(200, payload, "application/json", "devices.json")
        if name == "ignition_setup.py":
            return self._send(
                200,
                export_mod.ignition_setup_py(cfg, sim_host).encode("utf-8"),
                "text/x-python",
                "ignition_setup.py",
            )
        if name == "tag-groups.zip":
            return self._send(
                200,
                export_mod.tag_groups_zip(cfg),
                "application/zip",
                "tag-groups.zip",
            )
        # bundle.zip
        return self._send(
            200, export_mod.bundle_zip(cfg, sim_host), "application/zip", "bundle.zip"
        )
