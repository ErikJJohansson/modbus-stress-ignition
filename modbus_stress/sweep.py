"""Capacity sweep — find a gateway's Modbus polling knee automatically.

    python -m modbus_stress.sweep --sim http://127.0.0.1:18080 \
        --gateway-url http://127.0.0.1:8088 \
        --steps 10000,25000,50000,100000,250000 --devices 50 \
        --tag-group Stress_250ms --label mini-gateway --out reports/

The sweep steps the tag count upward at a fixed tag-group rate and
reports the **max sustainable values/sec** — the highest
values/sec among steps that held at/above the threshold. That
single number is the apples-to-apples capacity figure for
comparing gateways / industrial PCs. It stops after the first
step below the efficiency threshold plus exactly one confirming
step.

TWO MODES (chunk M, Erik's decision Dec 8 2026: keep both —
gating for quick checks, prune for official numbers). The mode is
recorded in the sweep's config snapshot, every step row, and both
report files; reports from different modes are NOT directly
comparable.

- ``gate`` (default) — DEVICE GATING (chunk L). The sweep is
  defined by a MAXIMUM configuration — the largest step's tag
  total spread evenly across the device count — and steps are
  selected by enabling whole devices, never by editing tags. A
  one-time setup (before step 1, and only when needed) ensures
  the device resources, reconfigures the simulator ONCE to the
  max configuration, and checks the gateway tag tree against the
  max plan via the tags export route, importing the full max
  plan to repair it when the counts differ. Per step, the first
  T / per-device-tags devices are enabled and the rest disabled
  through the resources API (GET the resource, PUT it back with
  only ``enabled`` flipped) — which takes effect LIVE (verified
  Dec 8: disabled devices stop polling immediately, no gateway
  restart). The step verifies the device states by re-reading
  them, resets the simulator's counters, scans + settles behind
  a zero-error gate — docs/SETUP.md §7 — and measures with the
  standard benchmark path (modbus_stress.benchmark.measure); the
  report, built by the sim from its max configuration, is
  rescoped to the step's enabled subset, so the demand/coverage
  math uses the STEP total. Granularity: steps are whole
  devices — the largest step must divide evenly across the
  device count and every step must be a multiple of the
  per-device tag count, validated at plan time (CLI, --dry-plan,
  dashboard, runner alike). Accepted trade-off: at low steps the
  gateway still carries all max-tree tag configs in its
  execution engine; tags on disabled devices evaluate cheaply
  (bad quality, no traffic) but not free, so low-step numbers
  read pessimistically (~20 efficiency points at the low end,
  measured Dec 8). The distortion is zero at the max step.

- ``prune`` — PER-STEP TAG PRUNE (chunk I/K, restored). Each step
  fully re-set-ups the gateway, in this order: stale-tag prune
  (export, diff, disable) FIRST, while the simulator still runs
  the previous configuration; device resources; simulator
  reconfigure to the step plan; chunked tag import; export-based
  enabled-count verification; a gateway restart when the prune
  disabled >0 tags; simulator stats reset; config scan + settle
  behind the zero-error gate; measure. This measures a TRUE
  N-tag gateway — the gateway's tree holds exactly the step's
  tags — which is why prune numbers are the official ones. Step
  totals are arbitrary (no whole-device granularity). The
  restart: disabling tags by import updates the gateway's config
  store, but — observed live on Ignition 8.3.10 — the running
  gateway KEEPS POLLING already-running disabled tags (~600
  error req/s indefinitely) until the gateway is restarted;
  after a restart the same config polls with zero errors. So a
  prune step whose prune disabled >0 tags restarts the gateway
  (via the operator-supplied ``--gateway-restart-cmd`` /
  ``GATEWAY_RESTART_CMD``) and waits for StatusPing to report
  RUNNING before measuring; without a restart command such a
  step fails loudly rather than measuring a contaminated tag
  set. Steps whose prune disabled nothing (the normal
  ascending-ladder case after step 1) never restart.

Transport hardening (chunk N): a gateway coming back from a
restart resets connections as a matter of course, and the
exception that surfaces is often http.client.RemoteDisconnected
— a ConnectionResetError, NOT a URLError. The sweep treats the
whole transient transport family (see TRANSPORT_ERRORS) as
retryable/convertible: the readiness wait retries resets inside
its 240 s window, the trial guard and the scan trigger get a
bounded retry, and any transport failure that still escapes a
step's execution is recorded as that step's failure with the
transport problem named — never a bare fatal with no step rows
(the Dec 8 prune smoke run died exactly that way, after an
otherwise perfect prune + restart).

Safety rails:
- Gateway writes need the session cookie + CSRF token, taken from
  the environment only (GATEWAY_COOKIE / GATEWAY_CSRF_TOKEN — the
  chunk G convention). They are never accepted on the command line
  and never written anywhere. A step that needs them and finds them
  absent fails before anything is changed.
- The gateway restart command is operator-supplied configuration
  (--gateway-restart-cmd / GATEWAY_RESTART_CMD, prune mode only),
  never derived from gateway or simulator data; it runs on the
  sweep host with shell=True, only when a prune step disabled tags.
- The sweep only ever touches Stress* device resources and the
  [default]StressSim tag tree. Device names/ports come from the
  simulator's own plan, never from CLI input.
- Device resources are created by CLONING an existing Stress
  device's complete settings tree (the resources API rejects
  partial trees — see docs/SETUP.md §3). If no Stress device exists
  to clone, the sweep aborts rather than guessing a tree.
- Before the one-time setup (gate) and every step (both modes), a
  trial guard checks the gateway's trial clock anonymously; too
  little trial left aborts the whole sweep.

Leave-state: gate mode leaves the simulator at the max
configuration and the gateway gated at the last executed step;
prune mode leaves sim + gateway configured at the last executed
step (pass or fail). The sweep report says so plainly.
"""

from __future__ import annotations

import argparse
import copy
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import benchmark as benchmark_mod
from . import export as export_mod
from . import report as report_mod
from .config import Config
from .plan import TAG_GROUPS, build_plan

SWEEP_VERSION = 1

_DEVICE_PATH = "/data/api/v1/resources/com.inductiveautomation.opcua/device"
_FIND_PATH = "/data/api/v1/resources/find/com.inductiveautomation.opcua/device"
_IMPORT_PATH = "/data/api/v1/tags/import"
# The tags family's COMPLETE route surface on 8.3.10 — verified
# against the gateway's authenticated OpenAPI spec on 2026-12-08:
# exactly two routes, export and import. There is NO tag delete
# route and NO tag browse route, so the one-time tree check/repair
# is built on export + import alone (export to count the tree,
# import the full max plan to repair it). Do not re-add
# delete/browse guesses here.
_EXPORT_PATH = "/data/api/v1/tags/export"
_SCAN_PATH = "/data/api/v1/scan/config"
_TRIAL_PATH = "/data/api/v1/trial"
_PING_PATH = "/StatusPing"
_TAG_ROOT = "StressSim"
# Gateway restart readiness (chunk K, prune mode): after a restart
# command, poll StatusPing every few seconds until it reports
# RUNNING; give up after this long and fail the step (a gateway
# that never comes back must not be measured, and must not hang
# the sweep forever).
RESTART_READY_TIMEOUT_S = 240.0
RESTART_POLL_INTERVAL_S = 3.0
# Trial margin on top of (settle + measure) per step: re-setup work
# (device writes, imports) also burns trial clock.
TRIAL_MARGIN_S = 120
# Bounded transport retry (chunk N): gateway calls where a
# transient transport failure is plausible (trial guard, scan
# trigger) are retried this many times with a short backoff
# before the step fails. The readiness wait has its own budget —
# the 240 s window above — not an attempt count.
TRANSPORT_RETRY_ATTEMPTS = 3
TRANSPORT_RETRY_DELAY_S = 1.0
# Settle error gate: any Modbus exception response during settle
# fails the step; the share form of the same rule, for the record.
ERROR_SHARE_LIMIT_PCT = 0.1
# How far past the needed device count to look for a clone template
# or extra devices from a previous, larger configuration.
_PROBE_EXTRA = 500

# The two sweep modes (chunk M). ``gate`` = device gating (quick
# checks); ``prune`` = per-step tag prune + conditional gateway
# restart (official numbers). The meanings are the one-liners the
# sweep Markdown prints next to the mode.
SWEEP_MODES = ("gate", "prune")
MODE_MEANINGS = {
    "gate": "full max tree resident; steps gate whole devices — "
            "low-step numbers read pessimistically",
    "prune": "true N-tag gateway (tree pruned to each step; "
             "gateway restarted when a prune disabled tags)",
}


def validate_mode(mode) -> str:
    """Normalise + validate a sweep mode, returning "gate" or
    "prune". Raises ValueError naming the valid modes — called at
    plan time by the CLI (including --dry-plan), the dashboard
    validator, and the runner itself, so an unknown mode fails
    loudly before anything is touched."""
    normalized = str(mode or "").strip().lower()
    if normalized not in SWEEP_MODES:
        raise ValueError(
            f"unknown sweep mode {mode!r}: must be one of "
            f"{', '.join(SWEEP_MODES)} (gate = quick device-gating "
            f"checks; prune = official true-N-tag numbers)"
        )
    return normalized


def _run_restart_command(command: str) -> int:
    """Run the operator-supplied gateway restart command on this
    host (shell=True: the command is an operator's own string, e.g.
    ``docker restart ignition-gateway`` or a systemctl line) and
    return its exit code."""
    return subprocess.run(command, shell=True).returncode


# Direct connections only: sim + gateway endpoints are local/LAN by
# design and must not be routed through any configured HTTP proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class SweepError(Exception):
    """Fatal sweep abort (trial guard, missing auth, no clone
    template, unreachable host). Recorded in the sweep report."""


class StepFailed(Exception):
    """One step could not be completed (import failure, no traffic,
    measurement error). The step is recorded as failed and the
    sweep stops."""


class _SweepStopped(Exception):
    """Internal: the caller's stop event fired during a wait. The
    runner converts it into a graceful "stopped" run result — it
    never escapes ``SweepRunner.run``."""


# The transient transport family (chunk N). A gateway that is
# mid-restart resets connections as a matter of course, and the
# exception that surfaces is NOT always a URLError:
# http.client.RemoteDisconnected (raised when the peer closes or
# resets the connection while the response is being read) is a
# ConnectionResetError AND an http.client.HTTPException, but not
# a URLError — the Dec 8 prune-mode smoke run died with exactly
# that, escaping the readiness wait's SweepError-only handling
# and aborting the sweep with a bare "Connection reset by peer"
# and no step rows. Every member of this family is retryable /
# convertible wherever the sweep talks to the gateway or the sim;
# genuine programming errors are deliberately NOT in it, so they
# still surface as bugs.
TRANSPORT_ERRORS = (
    ConnectionError,             # incl. ConnectionResetError,
                                 # BrokenPipeError, and (via
                                 # ConnectionResetError)
                                 # http.client.RemoteDisconnected
    TimeoutError,                # socket.timeout is an alias (3.10+)
    socket.timeout,
    http.client.HTTPException,   # incl. RemoteDisconnected,
                                 # IncompleteRead, BadStatusLine
    urllib.error.URLError,
)


class TransportError(SweepError):
    """A gateway/simulator call failed at the transport layer
    (connection reset, timeout, unreachable host). Raised by
    HttpClient in place of the raw exception — chained as
    ``__cause__`` — so runner code can tell a transient transport
    failure apart from a genuine fatal SweepError and apply the
    retry / step-failure conversion rules to it."""


# What the runner's retry + conversion logic treats as a
# transient transport failure: the raw family (what test fakes
# and unconverted call sites raise) plus TransportError (what
# the real HttpClient raises).
RETRYABLE_TRANSPORT = TRANSPORT_ERRORS + (TransportError,)


def _transport_label(exc: BaseException) -> str:
    """A short human label for a transport failure, naming the
    problem and the concrete exception, e.g. ``connection reset
    (RemoteDisconnected: Remote end closed connection without
    response)``. A TransportError is unwrapped to the raw
    exception it chains, so the label names what actually
    happened on the wire."""
    if isinstance(exc, TransportError) and exc.__cause__ is not None:
        exc = exc.__cause__
    if isinstance(exc, ConnectionResetError):
        # Includes http.client.RemoteDisconnected.
        kind = "connection reset"
    elif isinstance(exc, (TimeoutError, socket.timeout)):
        kind = "connection timed out"
    elif isinstance(exc, ConnectionError):
        kind = "connection error"
    elif isinstance(exc, http.client.HTTPException):
        kind = "HTTP transport error"
    elif isinstance(exc, urllib.error.URLError):
        kind = "connection error"
    else:
        kind = "transport error"
    return f"{kind} ({type(exc).__name__}: {exc})"


# Slice length for stop-aware waits: with a stop event attached, a
# long wait (settle, status poll) is slept in slices this long so a
# stop request lands within ~a slice instead of after the full wait.
_STOP_SLICE_S = 0.25


# ---------------------------------------------------------------------------
# HTTP client (real one; tests inject fakes with the same interface)
# ---------------------------------------------------------------------------


class HttpClient:
    """Minimal JSON HTTP client: request(method, path, body, params)
    -> (status, parsed_json_or_None). Transport failures raise
    TransportError (a SweepError) — the WHOLE transient family
    (see TRANSPORT_ERRORS), not just URLError: a peer that resets
    the connection mid-response raises RemoteDisconnected out of
    the response read, and that must arrive as a recognisable
    transport failure, not a raw exception. HTTP error statuses
    are returned, not raised."""

    def __init__(self, base_url: str, headers: dict | None = None,
                 timeout: float = 120.0, opener=None):
        self.base_url = base_url.rstrip("/")
        self.headers = dict(headers or {})
        self.timeout = timeout
        self._opener = opener or _OPENER

    def request(self, method: str, path: str, body=None, params=None):
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = None
        headers = dict(self.headers)
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        except TRANSPORT_ERRORS as exc:
            # HTTPError is a URLError subclass and was handled
            # above; everything else in the family is a transient
            # transport failure (URLError included).
            raise TransportError(
                f"cannot reach {self.base_url}: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                parsed = None
        return status, parsed

    def get(self, path, params=None):
        return self.request("GET", path, params=params)

    def post(self, path, body=None, params=None):
        return self.request("POST", path, body=body, params=params)

    def put(self, path, body=None, params=None):
        return self.request("PUT", path, body=body, params=params)


# ---------------------------------------------------------------------------
# Step list parsing
# ---------------------------------------------------------------------------


def parse_steps(text: str, device_count: int) -> list[int]:
    """Parse "10000,25000,50000" into a sorted, de-duplicated list of
    tag totals. Raises ValueError with a human-readable reason."""
    if text is None or not str(text).strip():
        raise ValueError("--steps is empty: give at least one tag total")
    steps = []
    for token in str(text).split(","):
        token = token.strip()
        if not token:
            continue
        try:
            value = int(token)
        except ValueError:
            raise ValueError(f"--steps entry {token!r} is not an integer")
        if value <= 0:
            raise ValueError(f"--steps entry {value} must be positive")
        if value < device_count:
            raise ValueError(
                f"--steps entry {value} is below the device count "
                f"({device_count}): every device needs at least one tag"
            )
        steps.append(value)
    if not steps:
        raise ValueError("--steps is empty: give at least one tag total")
    return sorted(set(steps))


def validate_step_ladder(steps: list[int], device_count: int) -> int:
    """Validate a parsed ladder against the device-gating model
    and return the per-device tag count (the granularity).

    The sweep's maximum configuration is the largest step spread
    evenly across ``device_count`` devices, and a step is selected
    by enabling whole devices — so the largest step must divide
    evenly across the devices, and every step must be a multiple
    of the per-device tag count. Raises ValueError naming the
    offending step; called at plan time by the CLI (including
    --dry-plan), the dashboard validator, and the runner itself,
    so an un-gateable ladder fails before anything is touched."""
    if not steps:
        raise ValueError("the step ladder is empty")
    max_total = max(steps)
    if max_total % device_count:
        raise ValueError(
            f"the largest step ({max_total} tags) does not divide "
            f"evenly across {device_count} device(s): device gating "
            f"enables whole devices only, so the max step must be a "
            f"whole number of devices — pick a max step divisible "
            f"by the device count"
        )
    per_device = max_total // device_count
    for total in steps:
        if total % per_device:
            raise ValueError(
                f"step {total} tags is not a whole number of "
                f"devices: the per-device granularity is "
                f"{per_device} tags/device (largest step {max_total} "
                f"across {device_count} devices), so every step "
                f"must be a multiple of {per_device}"
            )
    return per_device


# ---------------------------------------------------------------------------
# Gateway resource helpers
# ---------------------------------------------------------------------------


def extract_resource(payload):
    """Pull one resource object out of a resources/find response,
    tolerating the envelope shapes the 8.3 API uses: the resource
    itself, a one-element list, or {"resources": [...]}."""
    if isinstance(payload, list):
        return payload[0] if payload else None
    if isinstance(payload, dict):
        if "config" in payload or "signature" in payload or "name" in payload:
            return payload
        inner = payload.get("resources")
        if isinstance(inner, list):
            return inner[0] if inner else None
        if isinstance(inner, dict):
            return inner
    return None


def adapt_config(template_config: dict, port: int) -> dict:
    """Deep-copy a cloned device config with the port replaced —
    everything else (the complete settings tree) is preserved."""
    config = copy.deepcopy(template_config)
    settings = config.setdefault("settings", {})
    connectivity = settings.setdefault("connectivity", {})
    connectivity["port"] = port
    return config


def is_folder_node(node) -> bool:
    """True when a tag-tree node describes a folder, not a tag."""
    if not isinstance(node, dict):
        return False
    kind = str(node.get("tagType") or node.get("type") or "").lower()
    return kind == "folder" or node.get("isFolder") is True


def _export_is_folder(node) -> bool:
    """Folder detection for exported tag-tree nodes: the explicit
    folder markers win; a node with no tagType at all counts as a
    folder only when it carries a child list (a leaf tag in this
    format family always declares its tagType)."""
    if is_folder_node(node):
        return True
    if str(node.get("tagType") or "").strip():
        return False
    return isinstance(node.get("tags"), list)


def export_top_nodes(payload, root_name: str) -> list:
    """Normalise a tags-export payload into the list of nodes
    directly under the root folder. Two shapes occur in the import/
    export format family and both are accepted: the payload is a
    wrapper whose ``tags`` list holds the root's children (the root
    itself is not in the payload), or the root folder IS the top
    object — bare, as the single ``tags`` entry, or as a one-element
    list — in which case its children are the top nodes."""
    nodes = []
    if isinstance(payload, dict):
        if isinstance(payload.get("tags"), list):
            nodes = list(payload["tags"])
        elif "name" in payload:
            nodes = [payload]
    elif isinstance(payload, list):
        nodes = list(payload)
    if (
        len(nodes) == 1
        and isinstance(nodes[0], dict)
        and _export_is_folder(nodes[0])
        and nodes[0].get("name") == root_name
    ):
        return list(nodes[0].get("tags") or [])
    return nodes


def walk_export_tree(nodes, prefix: str = ""):
    """Yield (relative_path, config) for every real tag under
    ``nodes`` — folders are descended into, never yielded. Paths
    are relative to the export root ("Stress01/Stress01_Int16_0001"
    style, without the root's own name)."""
    for node in nodes:
        if not isinstance(node, dict):
            continue
        name = node.get("name")
        if not isinstance(name, str) or not name:
            continue
        path = f"{prefix}/{name}" if prefix else name
        if _export_is_folder(node):
            yield from walk_export_tree(node.get("tags") or [], path)
        else:
            yield path, node


def parse_export(payload, root_name: str) -> dict:
    """An export payload as {relative_tag_path: config} for every
    real tag under the root (folders excluded)."""
    return dict(walk_export_tree(export_top_nodes(payload, root_name)))


def tag_is_enabled(config) -> bool:
    """A tag polls unless its config disables it: ``enabled``
    absent (or anything but false) means enabled."""
    return not (isinstance(config, dict) and config.get("enabled") is False)


def count_tree(tree: dict) -> tuple[int, int]:
    """(total, enabled) tag counts for an exported tree as
    returned by parse_export ({relative_path: config})."""
    enabled = sum(1 for cfg in tree.values() if tag_is_enabled(cfg))
    return len(tree), enabled


def build_disable_import(stale: list) -> tuple[list, int]:
    """Build the import body nodes that disable ``stale`` tags
    (prune mode): [(relative_path, exported_config), ...] ->
    (nodes, folder_count). Each tag's exported config is preserved
    verbatim with ``enabled`` set to false, and the folder
    structure relative to the root is rebuilt, so the Overwrite
    import lands each config back on its own tag. ``folder_count``
    counts every folder node in the payload (the gateway counts
    each imported folder as one success — the convention the step
    import relies on)."""
    tree: dict = {}
    for rel_path, config in stale:
        parts = rel_path.split("/")
        node = tree
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node.setdefault("\x00tags", []).append((parts[-1], config))

    folder_count = 0

    def emit(name, subtree):
        nonlocal folder_count
        folder_count += 1
        folder = {"name": name, "tagType": "Folder", "tags": []}
        for _tag_name, config in subtree.get("\x00tags", []):
            disabled = copy.deepcopy(config)
            disabled["enabled"] = False
            folder["tags"].append(disabled)
        for child_name in sorted(k for k in subtree if k != "\x00tags"):
            folder["tags"].append(emit(child_name, subtree[child_name]))
        return folder

    nodes = []
    for _tag_name, config in tree.get("\x00tags", []):
        # A stale tag sitting directly under the root: the import
        # body's top-level list takes bare tag configs too.
        disabled = copy.deepcopy(config)
        disabled["enabled"] = False
        nodes.append(disabled)
    for name in sorted(k for k in tree if k != "\x00tags"):
        nodes.append(emit(name, tree[name]))
    return nodes, folder_count


# ---------------------------------------------------------------------------
# The sweep runner
# ---------------------------------------------------------------------------


class SweepRunner:
    """Drives one sweep. ``sim``/``gateway`` are HttpClient-shaped
    objects (request/get/post/put); ``measure_fn`` defaults to
    benchmark.measure; ``sleep`` is injectable so tests run instantly.

    Two optional collaborators (chunk J, the dashboard driver —
    the CLI passes neither and its behaviour is unchanged):

    - ``stop_event``: a threading.Event-shaped object (``is_set()``).
      It is checked between steps and during the settle/status
      waits; when set, the sweep ends gracefully at the current
      step boundary — no half-measured step — with the run's
      ``state`` recorded as ``"stopped"``.
    - ``progress``: a callable invoked with plain-dict snapshots
      at run start (``event="started"``), each step start
      (``"step_started"``), each step completion
      (``"step_completed"``, carrying the appended step row —
      whose ``status`` is ``"failed"`` for a failed step), and run
      finish (``"finished"``, carrying the final ``state`` and
      ``headline``). A progress callable that raises never breaks
      the sweep.

    Mode + gateway restart collaborators (chunk M):

    - ``mode``: ``"gate"`` (default) or ``"prune"`` — validated by
      :func:`validate_mode` at construction, so an unknown mode
      raises before anything runs. Gate mode uses the one-time
      max setup + per-step device gating; prune mode re-set-ups
      every step (prune, import, verify, conditional restart).
    - ``gateway_restart_cmd`` (prune mode only): shell command
      that restarts the gateway on the host running the sweep,
      run only by a step whose prune disabled tags (imports alone
      do not stop the gateway polling already-running disabled
      tags — see the module docstring). When not passed, the
      ``GATEWAY_RESTART_CMD`` environment variable (from ``env``)
      is the default. ``None`` when neither is set: such a step
      then fails loudly. Stored (unused) in gate mode.
    - ``restart_runner``: callable(cmd) -> exit code; defaults to
      a subprocess shell run. Tests inject a fake.

    Transport hardening (chunk N):

    - ``transport_retry_attempts`` / ``transport_retry_delay``:
      the bounded retry applied by :meth:`_with_transport_retry`
      to gateway calls where a transient transport failure is
      plausible (the per-step trial guard, the scan trigger).
      The post-restart readiness wait retries within its own
      240 s window instead. Any transport-family exception that
      still escapes a step's execution is converted by ``run``
      into a recorded failed step — never a bare fatal.
    """

    def __init__(self, sim, gateway, *, sim_url: str, gateway_url: str,
                 devices: int, tag_group: str, step_duration: float,
                 settle_seconds: float, threshold: float, label: str,
                 mode: str = "gate",
                 gateway_process: str = "ignition",
                 gateway_pid: int | None = None,
                 gateway_sample_interval: float = 2.0,
                 env: dict | None = None,
                 sleep=time.sleep, log=print, measure_fn=None,
                 status_timeout: float = 300.0,
                 traffic_interval: float = 3.0,
                 stop_event=None, progress=None,
                 gateway_restart_cmd: str | None = None,
                 restart_runner=None,
                 restart_ready_timeout: float = RESTART_READY_TIMEOUT_S,
                 restart_poll_interval: float = RESTART_POLL_INTERVAL_S,
                 transport_retry_attempts: int = TRANSPORT_RETRY_ATTEMPTS,
                 transport_retry_delay: float = TRANSPORT_RETRY_DELAY_S):
        self.sim = sim
        self.gateway = gateway
        self.sim_url = sim_url
        self.gateway_url = gateway_url
        self.mode = validate_mode(mode)
        self.devices = devices
        self.tag_group = tag_group
        self.step_duration = float(step_duration)
        self.settle_seconds = float(settle_seconds)
        self.threshold = float(threshold)
        self.label = label
        self.gateway_process = gateway_process
        self.gateway_pid = gateway_pid
        self.gateway_sample_interval = gateway_sample_interval
        self.env = os.environ if env is None else env
        self.sleep = sleep
        self.log = log
        self.measure_fn = measure_fn or benchmark_mod.measure
        self.status_timeout = float(status_timeout)
        self.traffic_interval = float(traffic_interval)
        self.stop_event = stop_event
        self.progress = progress
        # Prune-mode gateway restart (chunk K plumbing, restored
        # by chunk M for prune mode only): an explicit command
        # wins; the environment is the default (the dashboard
        # relies on this: GATEWAY_RESTART_CMD in the server
        # process's env, a per-run body field overrides it).
        self.gateway_restart_cmd = (
            gateway_restart_cmd or self.env.get("GATEWAY_RESTART_CMD") or None
        )
        self.restart_runner = restart_runner or _run_restart_command
        self.restart_ready_timeout = float(restart_ready_timeout)
        self.restart_poll_interval = float(restart_poll_interval)
        self.transport_retry_attempts = int(transport_retry_attempts)
        self.transport_retry_delay = float(transport_retry_delay)
        # Device-gating state (gate mode), established by run()
        # before the first step: the maximum configuration
        # (largest step), the per-device tag count (the step
        # granularity), the tag provider, and the max plan's
        # device list. The one-time setup fills the last two in.
        # In prune mode _per_device_tags stays None — prune steps
        # are arbitrary totals with no whole-device granularity.
        self._max_total: int | None = None
        self._per_device_tags: int | None = None
        self._provider: str = "default"
        self._max_devices: list = []
        self._setup_done = False

    # -- optional collaborators (chunk J) --------------------------------------
    def _stop_requested(self) -> bool:
        return self.stop_event is not None and self.stop_event.is_set()

    def _emit_progress(self, snapshot: dict) -> None:
        if self.progress is None:
            return
        try:
            self.progress(snapshot)
        except Exception:
            pass  # a broken observer must never break the sweep

    def _sleep(self, seconds: float) -> None:
        """Wait ``seconds``, honouring the stop event. With no stop
        event attached this is exactly ``self.sleep(seconds)`` —
        one call, CLI behaviour unchanged. With one, the wait is
        slept in slices and raises :class:`_SweepStopped` as soon
        as the event is set, so a stop lands at a step boundary
        instead of after the full settle."""
        if self.stop_event is None:
            self.sleep(seconds)
            return
        remaining = float(seconds)
        while remaining > 0:
            if self.stop_event.is_set():
                raise _SweepStopped()
            slice_s = min(remaining, _STOP_SLICE_S)
            self.sleep(slice_s)
            remaining -= slice_s
        if self.stop_event.is_set():
            raise _SweepStopped()

    # -- transport retry (chunk N) --------------------------------------------
    def _with_transport_retry(self, phase: str, fn):
        """Call ``fn()`` retrying transient transport failures a
        bounded number of times with a short backoff, and return
        its result. ``phase`` names where the call belongs in the
        step (e.g. "the scan trigger") for the failure reason.

        Used for gateway calls where a transport failure is
        plausible but the call itself is safe to repeat (idempotent
        reads, the scan trigger). Deliberately NOT used for POST
        tag imports: an import that fails mid-body at the
        transport layer fails the step cleanly instead (the
        step-level conversion in ``run`` records it) — blindly
        re-POSTing a large import body is not obviously safe.
        On exhaustion the last transport failure becomes a
        StepFailed naming the transport problem and the phase."""
        attempts = max(1, self.transport_retry_attempts)
        last_exc = None
        for attempt in range(1, attempts + 1):
            try:
                return fn()
            except RETRYABLE_TRANSPORT as exc:
                last_exc = exc
                if attempt >= attempts:
                    break
                self.log(
                    f"{phase}: {_transport_label(exc)} — retrying "
                    f"({attempt}/{attempts})"
                )
                self._sleep(self.transport_retry_delay * attempt)
        raise StepFailed(
            f"gateway {_transport_label(last_exc)} during {phase} "
            f"— all {attempts} attempt(s) failed at the transport "
            f"layer, so the step cannot proceed"
        ) from last_exc

    # -- auth ---------------------------------------------------------------
    def _auth_ok(self) -> bool:
        return bool(self.env.get("GATEWAY_COOKIE")) and bool(
            self.env.get("GATEWAY_CSRF_TOKEN")
        )

    def _require_auth(self) -> None:
        """Fail before ANYTHING is changed (sim included) when the
        gateway session credentials are absent."""
        if not self._auth_ok():
            raise SweepError(
                "gateway auth missing: GATEWAY_COOKIE and "
                "GATEWAY_CSRF_TOKEN must both be set in the environment "
                "(session cookie + CSRF token, docs/SETUP.md §0.3); "
                "refusing to change anything without them"
            )

    # -- top level ------------------------------------------------------------
    def run(self, steps: list[int]) -> tuple[dict, bool]:
        """Execute the sweep; return (sweep_report, completed_ok).

        The report carries a ``state``: ``"completed"`` when the
        sweep ran its stop-rule course, ``"stopped"`` when the
        caller's stop event ended it early (gracefully, at a step
        boundary), and ``"aborted"`` for the pre-existing early
        exits (a failed step or a fatal SweepError).
        ``completed_ok`` is True only for ``"completed"``."""
        steps = list(steps)
        # Plan-time ladder validation (gate mode only): an
        # un-gateable ladder aborts before anything is touched.
        # Prune mode has no whole-device granularity — its steps
        # are arbitrary totals, so the ladder rule does not apply.
        ladder_error = None
        per_device = None
        max_total = max(steps) if steps else None
        if self.mode == "gate":
            try:
                per_device = validate_step_ladder(steps, self.devices)
            except ValueError as exc:
                ladder_error = str(exc)
        self._max_total = max_total
        self._per_device_tags = per_device
        rate_ms = dict(TAG_GROUPS).get(self.tag_group, 1000)
        sweep = {
            "sweep_version": SWEEP_VERSION,
            "kind": "capacity-sweep",
            "label": self.label,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "profile": {
                "mode": self.mode,
                "device_count": self.devices,
                "tag_group": self.tag_group,
                "tag_group_rate_ms": rate_ms,
                "threshold_pct": self.threshold,
                "step_duration_seconds": self.step_duration,
                "settle_seconds": self.settle_seconds,
                "steps_planned": list(steps),
                "max_total_tags": max_total,
                "per_device_tags": per_device,
            },
            "sim_url": self.sim_url,
            "gateway_url": self.gateway_url,
            "steps": [],
            "headline": None,
            "aborted": None,
            "leave_state": None,
            "state": "running",
        }
        if self.mode == "prune":
            # Whether a restart command is available to prune
            # steps that disable tags (the command itself is never
            # recorded — see the dashboard's bool-only rule).
            sweep["profile"]["gateway_restart_cmd_configured"] = bool(
                self.gateway_restart_cmd
            )
        started_config = {
            "mode": self.mode,
            "devices": self.devices,
            "tag_group": self.tag_group,
            "threshold": self.threshold,
            "step_duration": self.step_duration,
            "settle_seconds": self.settle_seconds,
            "label": self.label,
            "max_total": max_total,
            "per_device_tags": per_device,
        }
        if self.mode == "prune":
            started_config["gateway_restart_cmd_configured"] = bool(
                self.gateway_restart_cmd
            )
        self._emit_progress({
            "event": "started",
            "state": "running",
            "total_steps": len(steps),
            "steps_planned": list(steps),
            "config": started_config,
        })
        ok = True
        state = "completed"
        confirm_next = False
        # One-time preparation: ladder check, then the guards and
        # the max-configuration setup. A terminal outcome here is
        # recorded into the sweep and the step loop never runs.
        terminal = None
        if ladder_error is not None:
            sweep["aborted"] = {
                "at_total_tags": steps[0] if steps else None,
                "reason": ladder_error,
            }
            sweep["leave_state"] = (
                "the step ladder cannot be device-gated; nothing "
                "was executed — sim + gateway untouched."
            )
            terminal = "aborted"
        elif self.mode == "gate":
            # Gate mode's one-time max setup. Prune mode has no
            # prepare phase — its per-step setup does everything
            # (auth + trial guard included) inside each step.
            terminal = self._prepare(sweep, steps)
        if terminal is not None:
            ok = False
            state = terminal
        else:
          for index, tags in enumerate(steps):
              if self._stop_requested():
                  state = "stopped"
                  ok = False
                  done = sweep["steps"][-1]["total_tags"] if sweep["steps"] else None
                  if done is not None:
                      sweep["leave_state"] = (
                          f"the sweep was stopped before the {tags}-tag "
                          f"step; simulator + gateway left at the last "
                          f"executed step ({done} tags) — still configured "
                          f"and polling."
                      )
                  elif self.mode == "gate":
                      sweep["leave_state"] = (
                          "the sweep was stopped before the first step; "
                          "the one-time max setup was applied (simulator "
                          "at the max configuration, gateway tag tree at "
                          "the max plan) but no step was measured."
                      )
                  else:
                      sweep["leave_state"] = (
                          "the sweep was stopped before the first step; "
                          "sim + gateway untouched."
                      )
                  break
              self._emit_progress({
                  "event": "step_started",
                  "index": index,
                  "total_steps": len(steps),
                  "total_tags": tags,
              })
              try:
                  row = self._run_step(tags)
              except _SweepStopped:
                  state = "stopped"
                  ok = False
                  sweep["leave_state"] = (
                      f"the sweep was stopped during setup of the "
                      f"{tags}-tag step, before it was measured; "
                      f"simulator + gateway left as that step's "
                      f"partial setup left them."
                  )
                  break
              except StepFailed as exc:
                  self._record_failed_step(
                      sweep, index, len(steps), tags, str(exc)
                  )
                  ok = False
                  break
              except RETRYABLE_TRANSPORT as exc:
                  # Chunk N: a transient transport failure anywhere
                  # inside a step's execution — the calls the
                  # bounded retries don't cover (exports, device
                  # writes, sim calls), or one that outlasted them —
                  # is recorded as THIS step's failure, with the
                  # transport problem named. It must never escape
                  # as a bare fatal: the Dec 8 prune smoke run died
                  # exactly that way (a raw ConnectionResetError,
                  # no step rows, sweep state just "failed").
                  self._record_failed_step(
                      sweep, index, len(steps), tags,
                      f"gateway {_transport_label(exc)} during the "
                      f"{tags}-tag step's execution — a transient "
                      f"transport failure; the step is recorded as "
                      f"failed rather than aborting the sweep with "
                      f"a raw transport error",
                  )
                  ok = False
                  break
              except SweepError as exc:
                  self.log(f"sweep aborted at step {tags} tags: {exc}")
                  sweep["aborted"] = {"at_total_tags": tags, "reason": str(exc)}
                  sweep["leave_state"] = (
                      f"simulator + gateway left as they were before the "
                      f"{tags}-tag step (the sweep aborted before "
                      f"completing it)."
                  )
                  ok = False
                  break
              sweep["steps"].append(row)
              self._emit_progress({
                  "event": "step_completed",
                  "index": index,
                  "total_steps": len(steps),
                  "step": row,
              })
              eff = row["poll_efficiency_pct"]
              self.log(
                  f"step {tags} tags: {row['values_read_per_sec']} values/s, "
                  f"efficiency {eff}% (threshold {self.threshold}%)"
              )
              if eff < self.threshold:
                  if confirm_next:
                      break  # this WAS the confirming step
                  confirm_next = True  # run exactly one more, then stop
              elif confirm_next:
                  break  # confirming step done (it passed — knee is soft)
          else:
              if self.mode == "gate":
                  sweep["leave_state"] = (
                      f"simulator + gateway left at the last executed step "
                      f"({steps[-1]} tags) — still configured and polling. "
                      f"The simulator stays at the max configuration "
                      f"({max_total} tags); the gateway is left gated to "
                      f"the last step's devices."
                  )
              else:
                  sweep["leave_state"] = (
                      f"simulator + gateway left at the last executed step "
                      f"({steps[-1]} tags) — still configured and polling."
                  )
        if sweep["leave_state"] is None:
            last = sweep["steps"][-1]["total_tags"] if sweep["steps"] else None
            sweep["leave_state"] = (
                f"simulator + gateway left at the last executed step "
                f"({last} tags) — still configured and polling."
                if last is not None else
                "nothing was executed; sim + gateway untouched."
            )
        if state == "completed" and not ok:
            state = "aborted"  # a failed step or a fatal abort above
        sweep["state"] = state
        sweep["headline"] = compute_headline(sweep)
        self._emit_progress({
            "event": "finished",
            "state": state,
            "ok": ok,
            "headline": sweep["headline"],
        })
        return sweep, ok

    def _record_failed_step(self, sweep: dict, index: int,
                            total_steps: int, tags: int,
                            reason: str) -> None:
        """Append a failed step row for ``tags`` with ``reason``,
        emit the step_completed progress snapshot, and set the
        sweep's leave-state. Shared by the StepFailed path and
        chunk N's transport-failure conversion, so both land in
        the report identically."""
        self.log(f"step {tags} tags: FAILED — {reason}")
        row = {
            "total_tags": tags,
            "device_count": self.devices,
            "mode": self.mode,
            "status": "failed",
            "failure_reason": reason,
        }
        sweep["steps"].append(row)
        self._emit_progress({
            "event": "step_completed",
            "index": index,
            "total_steps": total_steps,
            "step": row,
        })
        sweep["leave_state"] = (
            f"simulator + gateway left mid-setup for the "
            f"{tags}-tag step, which failed: {reason}"
        )

    # -- one-time preparation ---------------------------------------------------
    def _prepare(self, sweep: dict, steps: list[int]):
        """Guards + the one-time max setup, run before the step
        loop. Returns None on success, or the terminal state
        (``"aborted"`` / ``"stopped"``) after recording the reason
        into ``sweep`` — the loop then never runs. The auth check
        and trial guard run BEFORE the setup, so a sweep that
        cannot write to the gateway, or that hasn't the trial
        clock for even one step, changes nothing at all."""
        try:
            self._require_auth()
            self._trial_guard()
            self._setup_max_tree()
        except _SweepStopped:
            sweep["leave_state"] = (
                "the sweep was stopped during the one-time max "
                "setup, before any step was measured; simulator + "
                "gateway left as the partial setup left them."
            )
            return "stopped"
        except (SweepError, StepFailed) as exc:
            self.log(f"sweep aborted during one-time setup: {exc}")
            sweep["aborted"] = {
                "at_total_tags": steps[0] if steps else None,
                "reason": str(exc),
            }
            sweep["leave_state"] = (
                "the one-time max setup could not be completed; "
                "the sweep aborted before the first step."
            )
            return "aborted"
        except TRANSPORT_ERRORS as exc:
            # Chunk N: a raw transport failure during the one-time
            # setup (the real HttpClient converts these to
            # TransportError, caught above — this clause covers
            # unconverted call sites) is recorded as the setup's
            # abort reason, never a bare fatal out of run().
            reason = (
                f"gateway {_transport_label(exc)} during the "
                f"one-time max setup"
            )
            self.log(f"sweep aborted during one-time setup: {reason}")
            sweep["aborted"] = {
                "at_total_tags": steps[0] if steps else None,
                "reason": reason,
            }
            sweep["leave_state"] = (
                "the one-time max setup could not be completed; "
                "the sweep aborted before the first step."
            )
            return "aborted"
        self._setup_done = True
        return None

    def _setup_max_tree(self) -> None:
        """The one-time setup (chunk L): establish the MAXIMUM
        configuration the whole sweep gates within.

        1. Build the max plan locally from the sim's reported
           settings (base port, name prefix, provider).
        2. Ensure the device resources exist (clone-based) — all
           of them enabled.
        3. Reconfigure the simulator ONCE to the max total; it
           does not change per step afterwards.
        4. Check the gateway tag tree against the max plan via the
           tags export: if the (total, enabled) counts are not
           both exactly the max total, import the full max plan
           (chunked; Overwrite re-enables everything — this is
           the normal repair path for a tree the old prune design
           left mostly disabled) and re-export: the enabled count
           must then equal the max total, else abort loudly."""
        _folders, devices, provider = self._build_plan(self._max_total)
        self._provider = provider
        self._max_devices = devices
        self._ensure_devices(devices)
        sim_devices, _provider = self._configure_sim(self._max_total)
        folders = self._fetch_tag_folders(sim_devices)
        tree = self._export_tag_tree(provider)
        total, enabled = count_tree(tree)
        if total == self._max_total and enabled == self._max_total:
            self.log(
                f"setup: gateway tag tree already matches the max "
                f"plan ({self._max_total} tags, all enabled) — no "
                f"repair import needed"
            )
            return
        self.log(
            f"setup: gateway tag tree has {total} tag(s), {enabled} "
            f"enabled; the max plan needs {self._max_total} enabled "
            f"— importing the full max plan to repair it"
        )
        self._import_tags(sim_devices, folders, provider)
        tree = self._export_tag_tree(provider)
        total, enabled = count_tree(tree)
        if enabled != self._max_total:
            raise SweepError(
                f"setup: after the repair import the gateway tag "
                f"tree still does not match the max plan: {enabled} "
                f"enabled tag(s) under [{provider}]{_TAG_ROOT} "
                f"({total} total), expected {self._max_total} "
                f"enabled — tags outside the max plan are still "
                f"enabled, or the import landed somewhere else; "
                f"refusing to sweep against an unverified tree"
            )
        self.log(
            f"setup: tag tree repaired and verified — "
            f"{enabled} enabled tag(s), the full max plan"
        )

    def _build_plan(self, total_tags: int):
        """A plan for ``total_tags``, built locally: (tag folders,
        device list, provider). The simulator's running config is
        NOT changed — only its reported settings (base port, name
        prefix, provider) are read, via GET /api/status. Exports
        derive only from build_plan(cfg) (docs/CONTRACT.md), so
        the folders built here from those settings are exactly
        the ones the sim serves after its reconfigure;
        _fetch_tag_folders re-reads them from the sim afterwards
        as a cross-check."""
        status, st = self.sim.get("/api/status")
        if status != 200 or not isinstance(st, dict):
            raise StepFailed(
                f"GET /api/status on the simulator returned HTTP "
                f"{status}; cannot build the plan"
            )
        current = st.get("config") or {}
        try:
            base_port = int(current.get("base_port") or 502)
        except (TypeError, ValueError):
            base_port = 502
        cfg = Config(
            device_count=self.devices,
            total_tags=total_tags,
            base_port=base_port,
            tag_group=self.tag_group,
            device_name_prefix=current.get("device_name_prefix") or "Stress",
            tag_provider=current.get("tag_provider") or "default",
        )
        plans = build_plan(cfg)
        devices = [
            {"name": p.name, "port": p.port, "tag_count": p.tag_count}
            for p in plans
        ]
        folders = {}
        for folder in export_mod.tags_json(cfg).get("tags") or []:
            if isinstance(folder, dict) and folder.get("name"):
                folders[folder["name"]] = folder
        missing = [d["name"] for d in devices if d["name"] not in folders]
        if missing:
            raise StepFailed(
                f"locally built plan has no tag folder for device(s): "
                f"{', '.join(missing)}"
            )
        return folders, devices, cfg.tag_provider

    # -- one step -------------------------------------------------------------
    def _run_step(self, total_tags: int) -> dict:
        """Dispatch to the mode's step implementation. Both share
        the helpers below (auth, trial guard, plan building, device
        ensuring, sim reconfigure, import, stats reset, scan +
        settle, measure); they differ in how the step's tag set is
        established on the gateway."""
        if self.mode == "prune":
            return self._run_step_prune(total_tags)
        return self._run_step_gate(total_tags)

    def _run_step_gate(self, total_tags: int) -> dict:
        # 0. Auth first: a step that cannot write to the gateway must
        # fail before ANYTHING is changed (sim included).
        self._require_auth()
        # 1. Trial guard.
        self._trial_guard()
        # 2. Device gating: enable exactly the first K devices of
        # the max plan (K = step total / per-device tags), disable
        # the rest, then verify the states by re-reading them.
        # Device enable/disable takes effect live on the gateway —
        # no restart, no tag edits (chunk L).
        enabled_count = self._gate_devices(total_tags)
        # 3. Reset the sim's counters — AFTER the gating is
        # verified, so the settle check below sees only this
        # step's clean steady-state traffic and errors.
        self._reset_sim_stats()
        # 4. Scan trigger + settle + traffic/error confirmation.
        self._scan_and_settle()
        # 5. Measure with the standard benchmark path; the report
        # is rescoped to this step's enabled subset.
        report = self._measure(total_tags)
        return step_row(total_tags, enabled_count, report, self.mode)

    def _run_step_prune(self, total_tags: int) -> dict:
        """One prune-mode step (chunk K sequence, restored by
        chunk M): the gateway is fully re-set-up for exactly this
        step's tag set, so the measurement is of a TRUE N-tag
        gateway."""
        # 0. Auth first: a step that cannot write to the gateway must
        # fail before ANYTHING is changed (sim included).
        self._require_auth()
        # 1. Trial guard.
        self._trial_guard()
        # 2. Build the step plan locally (a read-only status read —
        # the sim keeps running its previous configuration).
        plan_folders, devices, provider = self._build_plan(total_tags)
        # 3. PRUNE FIRST: disable stale tags against the gateway's
        # current tree while the simulator still runs the previous
        # configuration, so there is never a window where the
        # gateway polls the old tag set against a smaller sim.
        # Overwrite imports never remove a previous, larger step's
        # tags, and the tags API has no delete route — the prune
        # disables every enabled tag that isn't in this step's plan
        # (export, diff, disable).
        disabled = self._disable_stale_tags(plan_folders, provider)
        # 4. Device resources on the gateway (clone-based).
        self._ensure_devices(devices)
        # 5. Reconfigure the simulator to the step plan, then read
        # the tag folders back from the sim (cross-check of the
        # locally built plan) for the import.
        devices, provider = self._configure_sim(total_tags)
        folders = self._fetch_tag_folders(devices)
        # 6. Chunked tag import.
        self._import_tags(devices, folders, provider)
        # 7. Verify via a fresh export: the ENABLED tag count under
        # the root must equal this step's plan exactly.
        self._verify_tag_count(folders, provider)
        # 8. If the prune disabled anything, restart the gateway and
        # wait for readiness: the import updated the config store,
        # but the running gateway keeps polling already-running
        # disabled tags until it restarts (observed on Ignition
        # 8.3.10 — see _restart_gateway). With nothing disabled
        # there is nothing stale executing, so no restart.
        if disabled > 0:
            self._restart_gateway(disabled)
        # 9. Reset the sim's counters — AFTER any restart, so the
        # settle check below sees only clean steady-state traffic
        # and errors (the error gate is meaningless against
        # transition leftovers).
        self._reset_sim_stats()
        # 10. Scan trigger + settle + traffic/error confirmation.
        self._scan_and_settle()
        # 11. Measure with the standard benchmark path. No rescope:
        # the sim runs THIS step's configuration, so the report
        # already describes the step exactly.
        report = self._measure(total_tags)
        return step_row(total_tags, self.devices, report, self.mode)

    def _gate_devices(self, total_tags: int) -> int:
        """Set the device enable states for a step and verify
        them. Returns the number of devices enabled (the step's
        device count). Only devices whose state actually differs
        are written: each write PUTs the device's full current
        resource back with only ``enabled`` flipped — every other
        field, the complete settings tree and the resource's
        current signature included, is preserved verbatim.
        Verification re-reads every device and compares the
        enabled set against the step's exactly; a mismatch fails
        the step before anything is measured."""
        want = total_tags // self._per_device_tags
        names = [d["name"] for d in self._max_devices]
        expected_enabled = set(names[:want])
        for name in names:
            resource = self._find_device(name)
            if resource is None:
                raise StepFailed(
                    f"device gating: device {name} no longer exists "
                    f"on the gateway (the one-time setup created "
                    f"it); cannot set the step's device states"
                )
            currently = resource.get("enabled") is not False
            desired = name in expected_enabled
            if currently != desired:
                updated = dict(resource)
                updated["name"] = name
                updated["enabled"] = desired
                self._write_devices(
                    "PUT", [updated],
                    f"{'enable' if desired else 'disable'} device {name}",
                )
                self.log(
                    f"devices: {'enabled' if desired else 'disabled'} "
                    f"{name} for the {total_tags}-tag step"
                )
        # Verify: re-read every device; the enabled set must be
        # exactly the step's first-K devices.
        actual_enabled = set()
        for name in names:
            resource = self._find_device(name)
            if resource is None:
                raise StepFailed(
                    f"device gating verification: device {name} "
                    f"vanished from the gateway mid-step"
                )
            if resource.get("enabled") is not False:
                actual_enabled.add(name)
        if actual_enabled != expected_enabled:
            raise StepFailed(
                f"device gating verification failed for the "
                f"{total_tags}-tag step: expected enabled devices "
                f"{sorted(expected_enabled)}, the gateway reports "
                f"{sorted(actual_enabled)} — refusing to measure "
                f"against unverified device states"
            )
        self.log(
            f"devices: verified {want} of {len(names)} device(s) "
            f"enabled for the {total_tags}-tag step"
        )
        return want

    def _trial_guard(self) -> None:
        # The GET goes through the bounded transport retry (chunk
        # N): at a step boundary right after a prune-mode gateway
        # restart, a reset/refused connection here is the gateway
        # still coming back, not a verdict on the trial clock. A
        # transport failure that outlasts the retry budget fails
        # the STEP (StepFailed) with the transport problem named;
        # a reachable gateway with a bad clock still aborts the
        # sweep (SweepError below), as before.
        status, data = self._with_transport_retry(
            "the trial guard check at step start",
            lambda: self.gateway.get(_TRIAL_PATH),
        )
        left = data.get("trialSecondsLeft") if isinstance(data, dict) else None
        if status != 200 or not isinstance(left, (int, float)):
            raise SweepError(
                f"trial guard: GET {_TRIAL_PATH} returned HTTP {status} "
                f"with no usable trialSecondsLeft — cannot verify the "
                f"trial clock, aborting before changing anything"
            )
        needed = self.step_duration + self.settle_seconds + TRIAL_MARGIN_S
        if left < needed:
            raise SweepError(
                f"trial guard: only {left:.0f}s of trial left, but a "
                f"step needs {needed:.0f}s (settle "
                f"{self.settle_seconds:.0f}s + measure "
                f"{self.step_duration:.0f}s + {TRIAL_MARGIN_S}s margin) "
                f"— aborting the sweep; wait for a trial reset"
            )
        self.log(f"trial guard: {left:.0f}s left (need {needed:.0f}s) — ok")

    def _configure_sim(self, total_tags: int):
        """PUT the step config to the sim; wait for its plan. Returns
        (device list [{name, port, tag_count}], tag provider)."""
        status, data = self.sim.put("/api/config", {
            "device_count": self.devices,
            "total_tags": total_tags,
            "tag_group": self.tag_group,
        })
        if status != 200 or not isinstance(data, dict):
            raise StepFailed(
                f"simulator rejected the step config (HTTP {status}): {data}"
            )
        provider = data.get("tag_provider") or "default"
        waited = 0.0
        while True:
            status, st = self.sim.get("/api/status")
            if status == 200 and isinstance(st, dict):
                cfg = st.get("config") or {}
                devices = st.get("devices") or []
                if (
                    cfg.get("total_tags") == total_tags
                    and cfg.get("device_count") == self.devices
                    and len(devices) == self.devices
                ):
                    if not st.get("running"):
                        # Config applied while stopped: start it once.
                        self.sim.post("/api/start")
                        st_running = self.sim.get("/api/status")[1] or {}
                        if not st_running.get("running"):
                            raise StepFailed(
                                "simulator did not start after POST /api/start"
                            )
                    return devices, provider
            if waited >= self.status_timeout:
                raise StepFailed(
                    f"simulator did not reach the {total_tags}-tag plan "
                    f"within {self.status_timeout:.0f}s"
                )
            self._sleep(1.0)
            waited += 1.0

    def _reset_sim_stats(self) -> None:
        status, _data = self.sim.post("/api/stats/reset")
        if status != 200:
            raise StepFailed(
                f"POST /api/stats/reset on the simulator returned "
                f"HTTP {status}; without a clean counter reset the "
                f"settle error gate cannot be trusted"
            )

    def _fetch_tag_folders(self, devices) -> dict:
        status, data = self.sim.get("/api/export/tags.json")
        if status != 200 or not isinstance(data, dict):
            raise StepFailed(f"GET /api/export/tags.json returned HTTP {status}")
        folders = {}
        for folder in data.get("tags") or []:
            if isinstance(folder, dict) and folder.get("name"):
                folders[folder["name"]] = folder
        missing = [d["name"] for d in devices if d["name"] not in folders]
        if missing:
            raise StepFailed(
                f"tag export has no folder for device(s): {', '.join(missing)}"
            )
        # Cross-check the device list export (names must agree).
        status, devs = self.sim.get("/api/export/devices.json")
        if status == 200 and isinstance(devs, list):
            exported = {d.get("name") for d in devs if isinstance(d, dict)}
            planned = {d["name"] for d in devices}
            if exported and exported != planned:
                raise StepFailed(
                    "devices.json disagrees with the sim plan: "
                    f"{sorted(exported)} vs {sorted(planned)}"
                )
        return folders

    # -- gateway devices -------------------------------------------------------
    def _find_device(self, name: str):
        """The device's resource object, or None when it doesn't exist."""
        status, data = self.gateway.get(f"{_FIND_PATH}/{name}")
        if status == 404:
            return None
        if status != 200:
            raise StepFailed(
                f"GET resources/find/device/{name} returned HTTP {status}"
            )
        return extract_resource(data)

    def _write_devices(self, method: str, resources: list[dict], what: str):
        fn = self.gateway.post if method == "POST" else self.gateway.put
        status, data = fn(_DEVICE_PATH, resources)
        if not (200 <= status < 300):
            raise StepFailed(f"{what}: {method} device resources returned "
                             f"HTTP {status}: {data}")
        if isinstance(data, dict) and data.get("success") is False:
            raise StepFailed(f"{what}: gateway reported failure: {data}")

    def _ensure_devices(self, devices) -> None:
        needed = {d["name"]: d for d in devices}
        existing = {}
        template = None
        for name in needed:
            resource = self._find_device(name)
            if resource is not None:
                existing[name] = resource
                if template is None:
                    template = resource
        prefix, _first_index = _name_scheme(needed)
        if template is None:
            # No needed device exists: probe upward for ANY existing
            # Stress device from an earlier, larger configuration.
            for idx in range(self.devices + 1, self.devices + 21):
                resource = self._find_device(f"{prefix}{idx:02d}")
                if resource is not None:
                    template = resource
                    break
        if template is None:
            raise SweepError(
                "no existing Stress device resource on the gateway to "
                "clone the complete settings tree from — the resources "
                "API rejects partial trees (docs/SETUP.md §3). Create "
                "one Stress device manually first, then re-run the sweep"
            )
        template_config = template.get("config")
        if not isinstance(template_config, dict) or not isinstance(
            (template_config.get("settings") or {}).get("connectivity"), dict
        ):
            raise SweepError(
                "the clone source device has no settings.connectivity "
                "tree to adapt — refusing to guess a device config"
            )
        collection = template.get("collection") or "core"

        # Create the missing ones from the clone.
        to_create = []
        for name, dev in needed.items():
            if name not in existing:
                to_create.append({
                    "name": name,
                    "collection": collection,
                    "enabled": True,
                    "config": adapt_config(template_config, dev["port"]),
                })
        if to_create:
            self._write_devices(
                "POST", to_create,
                f"create {len(to_create)} device(s)",
            )
            self.log(f"devices: created {len(to_create)} from clone of "
                     f"{template.get('name')}")

        # Fix up the existing ones: right port, enabled.
        for name, dev in needed.items():
            resource = existing.get(name)
            if resource is None:
                continue
            adapted = adapt_config(resource.get("config") or {}, dev["port"])
            if resource.get("enabled") is not True or adapted != resource.get("config"):
                updated = dict(resource)
                updated["name"] = name
                updated["enabled"] = True
                updated["config"] = adapted
                self._write_devices("PUT", [updated], f"update device {name}")

        # Disable extras from a previous, larger configuration
        # (sequential names past the needed count; stop at the first
        # name that doesn't exist — the plan's naming is contiguous).
        for idx in range(self.devices + 1, self.devices + 1 + _PROBE_EXTRA):
            name = f"{prefix}{idx:02d}"
            resource = self._find_device(name)
            if resource is None:
                break
            if resource.get("enabled") is not False:
                updated = dict(resource)
                updated["name"] = name
                updated["enabled"] = False
                self._write_devices("PUT", [updated], f"disable extra device {name}")
                self.log(f"devices: disabled extra {name}")

    # -- tags -------------------------------------------------------------------
    def _export_tag_tree(self, provider: str) -> dict:
        """The gateway's current tag tree under the root, as
        {relative_path: config} for every real tag (folders
        excluded), via GET tags/export — one of only two routes
        the 8.3 tags API has (see the note at ``_EXPORT_PATH``).
        A missing root (404) is an empty tree, not an error; any
        other failure fails the step, because the one-time tree
        check/repair is meaningless without a trustworthy export.
        Note the payload is the whole tree — at sweep scale that
        is a large response, acceptable because the setup exports
        at most twice per sweep (check + post-repair verify)."""
        status, data = self.gateway.get(
            _EXPORT_PATH,
            params={
                "provider": provider,
                "path": _TAG_ROOT,
                "type": "json",
                "recursive": "true",
            },
        )
        if status == 404:
            return {}
        if not (200 <= status < 300) or data is None:
            raise StepFailed(
                f"tag export of [{provider}]{_TAG_ROOT} returned "
                f"HTTP {status}: {data}"
            )
        return parse_export(data, _TAG_ROOT)

    def _import_tags(self, devices, folders, provider: str) -> None:
        for dev in devices:
            name = dev["name"]
            folder = folders[name]
            tag_count = len(folder.get("tags") or [])
            status, data = self.gateway.post(
                _IMPORT_PATH,
                {"tags": [folder]},
                params={
                    "provider": provider,
                    "type": "json",
                    "collisionPolicy": "Overwrite",
                    "path": _TAG_ROOT,
                },
            )
            failures = data.get("failureCount") if isinstance(data, dict) else None
            successes = data.get("successCount") if isinstance(data, dict) else None
            # Observed gateway behaviour (docs/SETUP.md §4): the
            # device folder itself counts as one success, so a clean
            # per-device chunk reports tag_count + 1 successes.
            if (
                not (200 <= status < 300)
                or failures != 0
                or successes != tag_count + 1
            ):
                raise StepFailed(
                    f"tag import for {name}: HTTP {status}, "
                    f"successCount={successes}, failureCount={failures} "
                    f"(expected {tag_count + 1}/0)"
                )
        self.log(f"tags: imported {len(devices)} device chunk(s) clean")

    # -- prune mode: stale-tag prune + verify + gateway restart -------------------
    def _disable_stale_tags(self, folders, provider: str) -> int:
        """The prune, "export, diff, disable": export the current
        tree, diff it against this step's plan, and disable every
        ENABLED tag that isn't in the plan by re-importing its
        exported config with ``enabled=false`` (the tags API has
        no delete route). ``collisionPolicy=Overwrite`` overwrites
        the tags an import is given but never removes tags from a
        previous, larger step — left enabled, those stale tags
        keep polling registers the sim no longer has and flood the
        step with exception responses (the live failure this
        fixes). Returns the number of tags disabled.

        Note the config/execution split the caller must handle:
        this import updates the config STORE (a fresh export shows
        the tags disabled), but the running gateway keeps EXECUTING
        already-running disabled tags until it restarts — so the
        return value drives the conditional gateway restart in
        _run_step_prune. Tags already disabled are left exactly as
        they are, and a later step whose plan includes them
        re-enables them via its normal import (the sim's export
        configs carry no ``enabled=false``)."""
        plan_paths = {
            f"{folder_name}/{tag['name']}"
            for folder_name, folder in folders.items()
            for tag in folder.get("tags") or []
            if isinstance(tag, dict) and "name" in tag
        }
        current = self._export_tag_tree(provider)
        stale = [
            (path, current[path])
            for path in sorted(current)
            if path not in plan_paths and tag_is_enabled(current[path])
        ]
        if not stale:
            self.log("tags: no stale enabled tags to disable")
            return 0
        nodes, folder_count = build_disable_import(stale)
        status, data = self.gateway.post(
            _IMPORT_PATH,
            {"tags": nodes},
            params={
                "provider": provider,
                "type": "json",
                "collisionPolicy": "Overwrite",
                "path": _TAG_ROOT,
            },
        )
        failures = data.get("failureCount") if isinstance(data, dict) else None
        successes = data.get("successCount") if isinstance(data, dict) else None
        # Same counting convention as the step import: every tag
        # and every folder in the payload counts as one success.
        expected_successes = len(stale) + folder_count
        if (
            not (200 <= status < 300)
            or failures != 0
            or successes != expected_successes
        ):
            raise StepFailed(
                f"stale-tag disable import: HTTP {status}, "
                f"successCount={successes}, failureCount={failures} "
                f"(expected {expected_successes}/0 for "
                f"{len(stale)} stale tag(s))"
            )
        self.log(
            f"tags: disabled {len(stale)} stale tag(s) not in this "
            f"step's plan"
        )
        return len(stale)

    def _count_enabled_tags(self, provider: str) -> int:
        """Enabled tags under the root in a fresh export (disabled
        tags don't poll, so they don't count toward the step's
        tag set)."""
        tree = self._export_tag_tree(provider)
        return sum(1 for cfg in tree.values() if tag_is_enabled(cfg))

    def _verify_tag_count(self, folders, provider: str) -> None:
        """Post-import gate (prune mode): the ENABLED tag count
        under the root (fresh export) must equal the step plan's
        tag total. A mismatch fails the step loudly with both
        counts — it means stale tags are still enabled despite
        the prune, or an import landed somewhere else."""
        expected = sum(len(f.get("tags") or []) for f in folders.values())
        actual = self._count_enabled_tags(provider)
        if actual != expected:
            raise StepFailed(
                f"gateway tag count mismatch after import: {actual} "
                f"enabled tag(s) under [{provider}]{_TAG_ROOT}, "
                f"expected {expected} — the enabled tag set is not "
                f"exactly this step's plan (stale tags still "
                f"enabled, or an import landed somewhere else); "
                f"stopping"
            )
        self.log(
            f"tags: verified {actual} enabled tag(s) under "
            f"{_TAG_ROOT} — exactly the step plan"
        )

    def _restart_gateway(self, disabled_count: int) -> None:
        """Restart the gateway after a prune that disabled tags,
        and wait until it reports ready. The disable import updated
        the config store, but — observed live on Ignition 8.3.10,
        Dec 8 2026 — the running gateway KEEPS POLLING the
        already-running disabled tags (~600 error req/s, a 75–95%
        error rate, indefinitely); only a restart stops them, after
        which the identical config polls with zero errors. Without
        a configured restart command the step fails loudly here:
        measuring anyway would record the stale tags' error flood
        as this step's result."""
        command = self.gateway_restart_cmd
        if not command:
            raise StepFailed(
                f"the prune disabled {disabled_count} stale tag(s), "
                f"and the gateway must be restarted before this step "
                f"can be measured: tag imports update the config "
                f"store but do NOT stop the gateway polling "
                f"already-running disabled tags (observed on "
                f"Ignition 8.3.10: the error flood continues until "
                f"a restart). No gateway restart command is "
                f"configured — set --gateway-restart-cmd (CLI) or "
                f"GATEWAY_RESTART_CMD in the server's environment "
                f"(dashboard) so the sweep can restart it; refusing "
                f"to measure a contaminated step"
            )
        self.log(
            f"gateway restart: the prune disabled {disabled_count} "
            f"stale tag(s); running the restart command so the "
            f"gateway stops polling them"
        )
        try:
            exit_code = self.restart_runner(command)
        except Exception as exc:
            raise StepFailed(
                f"gateway restart command could not be run "
                f"({command!r}): {exc}"
            )
        if exit_code != 0:
            raise StepFailed(
                f"gateway restart command failed with exit code "
                f"{exit_code} ({command!r}); the gateway may not "
                f"have restarted, so the disabled tags may still "
                f"be polling — refusing to measure this step"
            )
        self._wait_gateway_ready()

    def _wait_gateway_ready(self) -> None:
        """Poll StatusPing until the gateway reports RUNNING
        (the health route the benchmark path already samples).
        Connection failures — the whole transient transport
        family, chunk N — and non-RUNNING states are retried
        until the readiness timeout; then the step fails. A
        gateway mid-restart resetting connections is the NORMAL
        case here: RemoteDisconnected / ConnectionResetError
        out of a poll must never abort the wait (the Dec 8 smoke
        run died on exactly that, because only SweepError was
        caught)."""
        waited = 0.0
        last = "no answer yet"
        last_transport = None
        while True:
            try:
                status, data = self.gateway.get(_PING_PATH)
                state = data.get("state") if isinstance(data, dict) else None
                if status == 200 and state == "RUNNING":
                    self.log(
                        f"gateway restart: StatusPing reports RUNNING "
                        f"after {waited:.0f}s — gateway is ready"
                    )
                    return
                last = f"HTTP {status}, state={state!r}"
                last_transport = None
            except SweepError as exc:
                # Includes TransportError (the real HttpClient's
                # converted transport failures).
                last = str(exc)
                last_transport = (
                    exc if isinstance(exc, TransportError) else None
                )
            except TRANSPORT_ERRORS as exc:
                # The raw family — what an unconverted client (or
                # a test fake) raises when the peer resets the
                # connection mid-response.
                last = str(exc)
                last_transport = exc
            if waited >= self.restart_ready_timeout:
                if last_transport is not None:
                    raise StepFailed(
                        f"gateway {_transport_label(last_transport)} "
                        f"during the readiness wait after restart — "
                        f"the gateway did not become ready within "
                        f"{self.restart_ready_timeout:.0f}s (StatusPing "
                        f"never reported RUNNING); refusing to "
                        f"measure this step"
                    ) from last_transport
                raise StepFailed(
                    f"gateway did not become ready within "
                    f"{self.restart_ready_timeout:.0f}s after the "
                    f"restart command (last StatusPing result: "
                    f"{last}); refusing to measure this step"
                )
            self._sleep(self.restart_poll_interval)
            waited += self.restart_poll_interval

    # -- scan + settle + traffic --------------------------------------------------
    def _scan_and_settle(self) -> None:
        # The scan trigger is the first gateway write after a
        # possible restart + readiness wait, so it gets the
        # bounded transport retry (chunk N): a connection the
        # gateway resets just after reporting RUNNING is retried,
        # and only a failure that outlasts the budget fails the
        # step — with the transport problem named.
        status, data = self._with_transport_retry(
            "the scan trigger",
            lambda: self.gateway.post(_SCAN_PATH),
        )
        if not (200 <= status < 300):
            raise StepFailed(f"POST {_SCAN_PATH} returned HTTP {status}: {data}")
        self._sleep(self.settle_seconds)
        _s1, first = self.sim.get("/api/stats")
        r1 = ((first or {}).get("totals") or {}).get("requests")
        self._sleep(self.traffic_interval)
        _s2, second = self.sim.get("/api/stats")
        totals2 = (second or {}).get("totals") or {}
        r2 = totals2.get("requests")
        raw_errors = totals2.get("errors")
        errors = raw_errors if isinstance(raw_errors, (int, float)) else 0
        # Error gate — checked BEFORE the traffic gate: errors with
        # traffic climbing is exactly the tag/register mismatch
        # signature, and naming it beats a bare "no traffic". The
        # counters were reset earlier in this step (after the
        # device gating was verified), so they cover this step's
        # clean steady state alone, and the second sample is
        # cumulative (it includes the first).
        # A clean step has ZERO exception responses; any error means
        # the gateway is polling registers the sim doesn't have, or
        # the reverse.
        share = (
            errors / r2 * 100.0
            if isinstance(r2, (int, float)) and r2 > 0 else 0.0
        )
        if errors > 0 or share > ERROR_SHARE_LIMIT_PCT:
            hint = (
                "stale tags from a larger configuration?"
                if self.mode == "prune" else
                "a tag tree that doesn't match the gated device set?"
            )
            raise StepFailed(
                f"gateway reported {errors:g} error(s) in {r2} "
                f"request(s) during settle ({share:.3f}% errors) — "
                f"tag/register mismatch suspected: the gateway is "
                f"polling tags the simulator has no registers for "
                f"({hint}) or the reverse; stopping"
            )
        if not (isinstance(r2, (int, float)) and r2 > 0
                and isinstance(r1, (int, float)) and r2 > r1):
            raise StepFailed(
                f"no Modbus traffic from the gateway after scan + "
                f"{self.settle_seconds:.0f}s settle (sim requests "
                f"{r1} -> {r2}); tags imported but nothing is polling — "
                f"see docs/SETUP.md §5"
            )
        self.log(f"traffic: sim requests climbing ({r1} -> {r2}), 0 errors")

    # -- measurement ------------------------------------------------------------
    def _measure(self, total_tags: int) -> dict:
        try:
            report = self.measure_fn(
                self.sim_url,
                duration=self.step_duration,
                label=f"{self.label}-{total_tags}tags",
                gateway_url=self.gateway_url,
                gateway_process=self.gateway_process,
                gateway_pid=self.gateway_pid,
                gateway_sample_interval=self.gateway_sample_interval,
                log=self.log,
            )
        except benchmark_mod.MeasureError as exc:
            raise StepFailed(f"measurement failed: {exc}")
        except SystemExit as exc:  # benchmark._http on a vanished sim
            raise StepFailed(f"measurement failed: {exc}")
        if self.mode == "prune":
            # The sim runs this step's own configuration in prune
            # mode, so the report already describes the step.
            return report
        return self._rescope_report(report, total_tags)

    def _rescope_report(self, report: dict, total_tags: int) -> dict:
        """Rescope a benchmark report to the step's enabled subset.

        The sim runs the MAX configuration for the whole sweep,
        so the report it builds describes the max tree: its
        profile totals, values-per-poll-cycle and coverage are
        max-scoped. The traffic figures themselves (values read,
        requests, errors) are already step-true — disabled
        devices receive no connections, so only the enabled
        subset generated them. What must change is every
        denominator: profile totals, the demand basis
        (values_per_poll_cycle → efficiency → effective interval),
        per-tag rates, the per-device min/max (idle devices would
        pin the min to zero), and coverage's tag total. The even
        split the ladder validation guarantees makes every device
        identical, so scaling the report's own max figures by
        step/max is exact, not approximate. The scorecard is then
        re-finalised over the rescoped report. Reports without a
        sim profile total (test fakes) pass through untouched."""
        if not isinstance(report, dict):
            return report
        profile = report.get("profile")
        if not isinstance(profile, dict):
            return report
        max_total = profile.get("total_tags")
        if (
            not isinstance(max_total, (int, float))
            or max_total <= 0
            or max_total == total_tags
        ):
            return report
        rate_ms = profile.get("tag_group_rate_ms") or 1000
        cycle_s = rate_ms / 1000.0
        derived = report.get("derived")
        if not isinstance(derived, dict):
            derived = report["derived"] = {}

        step_vpc = None
        vpc = profile.get("values_per_poll_cycle")
        if isinstance(vpc, (int, float)) and vpc:
            step_vpc = int(round(vpc * total_tags / max_total))
            profile["values_per_poll_cycle"] = step_vpc
        profile["total_tags"] = total_tags
        if self._per_device_tags:
            profile["device_count"] = total_tags // self._per_device_tags
        profile["target_tag_updates_per_sec"] = round(
            total_tags * 1000.0 / rate_ms, 2
        )
        values_per_sec = derived.get("values_read_per_sec")
        if step_vpc and isinstance(values_per_sec, (int, float)):
            eff = round(values_per_sec * cycle_s / step_vpc * 100, 2)
            derived["poll_efficiency_pct"] = eff
            derived["effective_update_interval_ms"] = (
                round(rate_ms * 100.0 / eff, 2) if eff > 0 else None
            )
        results = report.get("results") or {}
        totals = results.get("totals") or {}
        duration = profile.get("duration_seconds")
        requests = totals.get("requests")
        if (
            isinstance(requests, (int, float))
            and isinstance(duration, (int, float)) and duration > 0
            and total_tags
        ):
            derived["requests_per_tag_per_sec"] = round(
                requests / duration / total_tags, 4
            )
        # Per-device rates: only devices that actually served
        # traffic belong in the step's min/max.
        device_rows = results.get("devices") or []
        active = [
            d for d in device_rows
            if isinstance(d, dict) and (d.get("requests") or 0) > 0
        ]
        if active and isinstance(duration, (int, float)) and duration > 0:
            rates = [
                round((d.get("values_returned") or 0) / duration, 2)
                for d in active
            ]
            derived["device_values_per_sec_min"] = min(rates)
            derived["device_values_per_sec_max"] = max(rates)
        coverage = results.get("coverage")
        if isinstance(coverage, dict) and isinstance(
            coverage.get("tags_read"), (int, float)
        ):
            coverage["tags_total"] = total_tags
            coverage["tags_never_read"] = total_tags - coverage["tags_read"]
            coverage["coverage_pct"] = (
                round(coverage["tags_read"] / total_tags * 100, 2)
                if total_tags else None
            )
        report_mod.finalize_scorecard(report)
        return report


def _name_scheme(devices: dict) -> tuple[str, int]:
    """(prefix, first index) from the plan's device names — names are
    <prefix><NN> with contiguous numbering (plan.build_plan)."""
    first = sorted(devices)[0]
    match = re.match(r"^(.*?)(\d+)$", first)
    if not match:
        return first, 1
    return match.group(1), int(match.group(2))


def step_row(total_tags: int, device_count: int, report: dict,
             mode: str = "gate") -> dict:
    """The sweep's per-step summary row from a benchmark report.
    ``mode`` is the sweep mode that produced the step — recorded
    on every row so a saved report is self-describing."""
    profile = report.get("profile") or {}
    derived = report.get("derived") or {}
    totals = (report.get("results") or {}).get("totals") or {}
    summary = (report.get("gateway_performance") or {}).get("summary") or {}
    rate_ms = profile.get("tag_group_rate_ms") or 1000
    vpc = profile.get("values_per_poll_cycle") or 0
    return {
        "total_tags": total_tags,
        "device_count": device_count,
        "mode": mode,
        "status": "measured",
        "demand_values_per_sec": round(vpc * 1000.0 / rate_ms, 2) if vpc else 0.0,
        "values_read_per_sec": derived.get("values_read_per_sec"),
        "poll_efficiency_pct": derived.get("poll_efficiency_pct"),
        "effective_update_interval_ms": derived.get("effective_update_interval_ms"),
        "errors": totals.get("errors"),
        "gateway_ping_ms_p95": summary.get("ping_ms_p95"),
        "report": report,
    }


def compute_headline(sweep: dict) -> dict:
    """Max sustainable values/sec: the highest values/sec among steps
    at/above the efficiency threshold, and the tag count it was
    achieved at. knee_reached is True when a measured step fell below
    the threshold (the sweep bracketed the knee); when every planned
    step passed, the knee lies above the largest step."""
    threshold = sweep["profile"]["threshold_pct"]
    measured = [r for r in sweep["steps"] if r.get("status") == "measured"]
    passing = [
        r for r in measured
        if isinstance(r.get("poll_efficiency_pct"), (int, float))
        and r["poll_efficiency_pct"] >= threshold
    ]
    below = [
        r for r in measured
        if isinstance(r.get("poll_efficiency_pct"), (int, float))
        and r["poll_efficiency_pct"] < threshold
    ]
    planned = sweep["profile"]["steps_planned"]
    # "Knee not reached" may only be claimed when every planned step
    # was actually measured — a failed/aborted tail means the sweep
    # merely stopped early.
    ran_all = (
        len(measured) == len(planned)
        and not any(r.get("status") == "failed" for r in sweep["steps"])
        and not sweep.get("aborted")
    )
    if passing:
        best = max(passing, key=lambda r: r["values_read_per_sec"] or 0)
        headline = {
            "max_sustainable_values_per_sec": best["values_read_per_sec"],
            "at_total_tags": best["total_tags"],
            "knee_reached": bool(below),
        }
        if below:
            headline["statement"] = (
                f"max sustainable throughput is "
                f"{best['values_read_per_sec']:,.2f} values/s at "
                f"{best['total_tags']:,} tags; the next step up fell "
                f"below {threshold:g}% efficiency, so the knee is "
                f"bracketed there"
            )
        elif ran_all:
            headline["statement"] = (
                f"every step held at/above {threshold:g}% efficiency — "
                f"the knee was not reached; max sustainable throughput "
                f"is at least {best['values_read_per_sec']:,.2f} "
                f"values/s (at {best['total_tags']:,} tags, the largest "
                f"step). Add bigger steps to find the ceiling"
            )
        else:
            headline["statement"] = (
                f"max sustainable throughput among completed steps is "
                f"{best['values_read_per_sec']:,.2f} values/s at "
                f"{best['total_tags']:,} tags (the sweep stopped early)"
            )
        return headline
    headline = {
        "max_sustainable_values_per_sec": None,
        "at_total_tags": None,
        "knee_reached": bool(below),
    }
    if below:
        headline["statement"] = (
            f"no step sustained {threshold:g}% efficiency — even the "
            f"smallest step ({below[0]['total_tags']:,} tags) fell "
            f"below threshold, so the knee is below the smallest step; "
            f"add smaller steps to bracket it"
        )
    elif sweep.get("aborted"):
        headline["statement"] = (
            f"the sweep aborted before any step was measured: "
            f"{sweep['aborted']['reason']}"
        )
    else:
        headline["statement"] = "no step was measured"
    return headline


# ---------------------------------------------------------------------------
# Sweep report rendering + saving
# ---------------------------------------------------------------------------


def sweep_stem(sweep: dict) -> str:
    """Filename stem: ``sweep-<YYYYMMDDTHHMMSSZ>-<label slug>`` (the
    timestamp/label scheme of report.report_stem, with the sweep-
    prefix so sweep files can never be mistaken for run reports)."""
    generated = str(sweep.get("generated_at") or "")
    try:
        moment = datetime.fromisoformat(generated.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        stamp = moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    except ValueError:
        stamp = "unknown-time"
    return f"sweep-{stamp}-{report_mod.slugify_label(sweep.get('label') or 'sweep')}"


def _fmt(value, digits: int = 2) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:,.{digits}f}"
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def render_sweep_markdown(sweep: dict) -> str:
    profile = sweep["profile"]
    headline = sweep.get("headline") or {}
    mode = profile.get("mode") or "gate"
    lines = [
        f"# Modbus Stress Capacity Sweep — {sweep['label']}",
        "",
        f"Generated: {sweep['generated_at']}  ",
        f"Sweep version: {sweep['sweep_version']}",
        "",
        f"**Mode: {mode}** — {MODE_MEANINGS.get(mode, '')}",
        "",
        "## Headline",
        "",
    ]
    if headline.get("max_sustainable_values_per_sec") is not None:
        lines.append(
            f"**Max sustainable: {_fmt(headline['max_sustainable_values_per_sec'])} "
            f"values/s at {_fmt(headline.get('at_total_tags'))} tags** "
            f"(≥ {_fmt(profile['threshold_pct'])}% poll efficiency)"
        )
    else:
        lines.append(
            f"**No step sustained {_fmt(profile['threshold_pct'])}% poll "
            f"efficiency** — no sustainable figure for this profile."
        )
    if headline.get("statement"):
        lines += ["", headline["statement"] + "."]
    lines += [
        "",
        "## Profile",
        "",
        "| Setting | Value |",
        "|---|---|",
        f"| Mode | {mode} |",
        f"| Devices | {_fmt(profile['device_count'])} |",
    ]
    if mode == "prune":
        lines.append(
            f"| Gateway restart command | "
            f"{'configured' if profile.get('gateway_restart_cmd_configured') else 'not configured'} |"
        )
    else:
        lines.append(
            f"| Max configuration | {_fmt(profile.get('max_total_tags'))} tags "
            f"({_fmt(profile.get('per_device_tags'))} per device, device-gated) |"
        )
    lines += [
        f"| Tag group | {profile['tag_group']} "
        f"({_fmt(profile['tag_group_rate_ms'])} ms) |",
        f"| Efficiency threshold | {_fmt(profile['threshold_pct'])}% |",
        f"| Step duration (s) | {_fmt(profile['step_duration_seconds'])} |",
        f"| Settle (s) | {_fmt(profile['settle_seconds'])} |",
        f"| Steps planned | "
        f"{', '.join(f'{n:,}' for n in profile['steps_planned'])} |",
        f"| Gateway | {sweep.get('gateway_url')} |",
        f"| Simulator | {sweep.get('sim_url')} |",
        "",
        "## Steps",
        "",
        "| Tags | Demand values/s | Values read/s | Efficiency | "
        "Effective interval (ms) | Errors | Gateway ping p95 (ms) | Status |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in sweep["steps"]:
        if row.get("status") == "measured":
            lines.append(
                f"| {_fmt(row['total_tags'])} | "
                f"{_fmt(row.get('demand_values_per_sec'))} | "
                f"{_fmt(row.get('values_read_per_sec'))} | "
                f"{_fmt(row.get('poll_efficiency_pct'))}% | "
                f"{_fmt(row.get('effective_update_interval_ms'))} | "
                f"{_fmt(row.get('errors'))} | "
                f"{_fmt(row.get('gateway_ping_ms_p95'), 3)} | measured |"
            )
        else:
            lines.append(
                f"| {_fmt(row['total_tags'])} | — | — | — | — | — | — | "
                f"FAILED: {row.get('failure_reason', '')} |"
            )
    if sweep.get("aborted"):
        lines += [
            "",
            f"**Sweep aborted** at the {sweep['aborted']['at_total_tags']:,}-tag "
            f"step: {sweep['aborted']['reason']}",
        ]
    lines += [
        "",
        "## Reading this",
        "",
        "Max sustainable values/s is the highest throughput among the "
        "steps that held at/above the efficiency threshold — the "
        "gateway's usable Modbus capacity for this device/tag-group "
        "shape. Run the same sweep on another PC and compare that one "
        "number (same steps, same threshold) for an apples-to-apples "
        "verdict.",
        "",
        "Modes are not interchangeable: a prune-mode sweep and a "
        "gate-mode sweep of the same gateway produce different "
        "numbers (gate reads low at small steps by design — see "
        "Mode above). Compare like with like.",
        "",
        f"Leave-state: {sweep.get('leave_state') or '—'}",
        "",
    ]
    return "\n".join(lines)


def save_sweep(sweep: dict, out_dir) -> tuple[Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = sweep_stem(sweep)
    json_path = out / f"{stem}.json"
    md_path = out / f"{stem}.md"
    json_path.write_text(json.dumps(sweep, indent=2), encoding="utf-8")
    md_path.write_text(render_sweep_markdown(sweep), encoding="utf-8")
    return json_path, md_path


# ---------------------------------------------------------------------------
# Dry plan
# ---------------------------------------------------------------------------


def dry_plan_lines(args, steps: list[int]) -> list[str]:
    """The --dry-plan rendering for the run's mode."""
    if getattr(args, "mode", "gate") == "prune":
        return _dry_plan_lines_prune(args, steps)
    return _dry_plan_lines_gate(args, steps)


def _dry_plan_lines_gate(args, steps: list[int]) -> list[str]:
    rate_ms = dict(TAG_GROUPS).get(args.tag_group, 1000)
    max_total = max(steps)
    per_device = max_total // args.devices
    lines = [
        f"Capacity sweep plan — {len(steps)} step(s), no changes will be made",
        f"  mode:       gate — {MODE_MEANINGS['gate']}",
        f"  simulator:  {args.sim} (reconfigured ONCE to the max "
        f"configuration, {max_total:,} tags)",
        f"  gateway:    {args.gateway_url} (Stress devices + StressSim tags only)",
        f"  devices:    {args.devices} devices, {per_device:,} tags each "
        f"(the max configuration); tag group {args.tag_group} "
        f"({rate_ms} ms), threshold {args.threshold:g}% efficiency",
        "  one-time:   auth + trial guard, clone/create the devices, "
        "PUT the sim max config, check the gateway tag tree against "
        "the max plan via export — if the counts differ, import the "
        "full max plan (Overwrite re-enables everything) and "
        "re-verify the enabled count",
        f"  per step:   trial guard (>= settle {args.settle_seconds:g}s + "
        f"measure {args.step_duration:g}s + {TRIAL_MARGIN_S}s margin), "
        f"device gating (enable the step's first devices, disable "
        f"the rest — resources API, takes effect live; verified by "
        f"re-reading), reset sim stats, scan, settle (zero-error "
        f"gate), measure {args.step_duration:g}s",
        "  gating:     steps are whole devices — every step must be "
        f"a multiple of the per-device granularity ({per_device:,} "
        "tags/device); device enable/disable applies live, no "
        "gateway restart and no per-step tag edits",
        "  steps:",
    ]
    for tags in steps:
        demand = tags * 1000.0 / rate_ms
        lines.append(
            f"    - {tags:,} tags = {tags // per_device} of "
            f"{args.devices} devices enabled "
            f"(demand ≈ {demand:,.0f} tag updates/s)"
        )
    lines += [
        "  stop rule:  run while efficiency >= threshold; after the "
        "first step below it, run exactly one more step to confirm "
        "the knee, then stop",
        "  auth:       GATEWAY_COOKIE + GATEWAY_CSRF_TOKEN must be in "
        "the environment (checked before the setup and per step)",
        "  leave-state: sim stays at the max configuration; gateway "
        "stays gated at the last executed step",
    ]
    return lines


def _dry_plan_lines_prune(args, steps: list[int]) -> list[str]:
    rate_ms = dict(TAG_GROUPS).get(args.tag_group, 1000)
    restart_configured = bool(
        getattr(args, "gateway_restart_cmd", None)
        or os.environ.get("GATEWAY_RESTART_CMD")
    )
    lines = [
        f"Capacity sweep plan — {len(steps)} step(s), no changes will be made",
        f"  mode:       prune — {MODE_MEANINGS['prune']}",
        f"  simulator:  {args.sim} (reconfigured per step)",
        f"  gateway:    {args.gateway_url} (Stress devices + StressSim tags only)",
        f"  devices:    {args.devices} per step, tag group {args.tag_group} "
        f"({rate_ms} ms), threshold {args.threshold:g}% efficiency",
        f"  per step:   trial guard (>= settle {args.settle_seconds:g}s + "
        f"measure {args.step_duration:g}s + {TRIAL_MARGIN_S}s margin), "
        f"prune (export the {_TAG_ROOT} tree, disable tags not in "
        f"the step plan) while the sim still runs the previous "
        f"configuration, clone/create devices, PUT sim config, "
        f"import tags per device, verify the enabled tag count via "
        f"export, restart the gateway if the prune disabled any "
        f"tags, reset sim stats, scan, settle (zero-error gate), "
        f"measure {args.step_duration:g}s",
        "  prune:      export the current tree, disable tags not in "
        "the step plan (the 8.3 tags API is export/import only — "
        "there is no delete route), so stale tags cannot poll or "
        "contaminate the step (Overwrite alone never removes them)",
    ]
    if restart_configured:
        lines.append(
            "  restart:    gateway restart command configured — run "
            "after any step whose prune disabled tags, then wait "
            "for StatusPing RUNNING (imports alone do not stop the "
            "gateway polling already-running disabled tags)"
        )
    else:
        lines.append(
            "  restart:    gateway restart command NOT configured — "
            "a step whose prune disables tags will fail loudly "
            "rather than measure a contaminated step; set "
            "--gateway-restart-cmd or GATEWAY_RESTART_CMD"
        )
    lines.append("  steps:")
    for tags in steps:
        demand = tags * 1000.0 / rate_ms
        lines.append(
            f"    - {tags:,} tags across {args.devices} devices "
            f"(demand ≈ {demand:,.0f} tag updates/s)"
        )
    lines += [
        "  stop rule:  run while efficiency >= threshold; after the "
        "first step below it, run exactly one more step to confirm "
        "the knee, then stop",
        "  auth:       GATEWAY_COOKIE + GATEWAY_CSRF_TOKEN must be in "
        "the environment (checked per step, before any change)",
        "  leave-state: sim + gateway stay at the last executed step",
    ]
    return lines


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="modbus_stress.sweep",
        description="Capacity sweep: step the tag count upward at a "
                    "fixed tag-group rate and report the max "
                    "sustainable values/sec at/above the efficiency "
                    "threshold. Two modes: gate (device gating "
                    "against one max configuration — quick checks) "
                    "and prune (per-step tag prune + conditional "
                    "gateway restart — official numbers).",
    )
    p.add_argument("--mode", default="gate",
                   help="sweep mode: gate (default — enable whole "
                        "devices against one max configuration; "
                        "quick checks) or prune (fully re-set-up "
                        "each step: prune the tag tree to the step, "
                        "import, verify, restart the gateway when "
                        "the prune disabled tags; official numbers)")
    p.add_argument("--sim", default="http://127.0.0.1:8080",
                   help="simulator base URL (default http://127.0.0.1:8080)")
    p.add_argument("--gateway-url", required=True,
                   help="base URL of the gateway under test "
                        "(e.g. http://127.0.0.1:8088)")
    p.add_argument("--steps", default="10000,25000,50000,100000,250000",
                   help="comma-separated tag totals, stepped upward "
                        "(default 10000,25000,50000,100000,250000)")
    p.add_argument("--devices", type=int, default=50,
                   help="simulated devices per step (default 50)")
    p.add_argument("--tag-group", default="Stress_250ms",
                   help="Ignition tag group every step polls through "
                        "(default Stress_250ms)")
    p.add_argument("--step-duration", type=float, default=30.0,
                   help="measurement seconds per step (default 30)")
    p.add_argument("--settle-seconds", type=float, default=20.0,
                   help="settle seconds after each re-setup, before "
                        "measuring (default 20)")
    p.add_argument("--threshold", type=float, default=95.0,
                   help="poll-efficiency %% that counts as sustainable "
                        "(default 95)")
    p.add_argument("--label", default="sweep",
                   help="sweep label, e.g. the gateway/PC name "
                        "(default 'sweep')")
    p.add_argument("--gateway-process", default="ignition",
                   help="command-line substring used to locate the "
                        "gateway's process for CPU/RSS sampling "
                        "during each step (default 'ignition')")
    p.add_argument("--gateway-pid", type=int, default=None,
                   help="explicit gateway process pid to sample")
    p.add_argument("--gateway-sample-interval", type=float, default=2.0,
                   help="gateway sampling interval in seconds (default 2)")
    p.add_argument("--gateway-restart-cmd", default=None,
                   help="prune mode only: shell command that restarts "
                        "the gateway on this host (e.g. 'docker restart "
                        "ignition-gateway' or a systemctl line); run "
                        "after any step whose prune disabled tags — "
                        "imports alone do not stop the gateway "
                        "polling already-running disabled tags. "
                        "Defaults to the GATEWAY_RESTART_CMD "
                        "environment variable; a step that needs a "
                        "restart without one fails loudly")
    p.add_argument("--out", default="reports",
                   help="output directory for the sweep report "
                        "(default reports/)")
    p.add_argument("--dry-plan", action="store_true",
                   help="print the plan and exit 0 without touching "
                        "the simulator or the gateway")
    return p


def main(argv=None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.tag_group not in dict(TAG_GROUPS) and args.tag_group != "Default":
        print(f"error: --tag-group must be one of: "
              f"{', '.join(name for name, _ in TAG_GROUPS)}, Default",
              file=sys.stderr)
        return 2
    if args.devices < 1:
        print("error: --devices must be >= 1", file=sys.stderr)
        return 2
    try:
        args.mode = validate_mode(args.mode)
        steps = parse_steps(args.steps, args.devices)
        if args.mode == "gate":
            # The whole-device ladder rule is gate mode's only;
            # prune steps are arbitrary totals.
            validate_step_ladder(steps, args.devices)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.dry_plan:
        for line in dry_plan_lines(args, steps):
            print(line)
        return 0

    env = os.environ
    gw_headers = {}
    if env.get("GATEWAY_COOKIE"):
        gw_headers["Cookie"] = env["GATEWAY_COOKIE"]
    if env.get("GATEWAY_CSRF_TOKEN"):
        gw_headers["X-CSRF-Token"] = env["GATEWAY_CSRF_TOKEN"]
    sim = HttpClient(args.sim)
    gateway = HttpClient(args.gateway_url, headers=gw_headers)
    runner = SweepRunner(
        sim, gateway,
        sim_url=args.sim, gateway_url=args.gateway_url,
        devices=args.devices, tag_group=args.tag_group,
        step_duration=args.step_duration, settle_seconds=args.settle_seconds,
        threshold=args.threshold, label=args.label, mode=args.mode,
        gateway_process=args.gateway_process, gateway_pid=args.gateway_pid,
        gateway_sample_interval=args.gateway_sample_interval,
        env=env,
        gateway_restart_cmd=args.gateway_restart_cmd,
    )
    sweep, ok = runner.run(steps)
    json_path, md_path = save_sweep(sweep, args.out)
    headline = sweep["headline"] or {}
    if headline.get("statement"):
        print(f"headline: {headline['statement']}")
    print(f"saved:    {json_path}")
    print(f"saved:    {md_path}")
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
