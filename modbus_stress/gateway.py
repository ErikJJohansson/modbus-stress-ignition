"""Gateway performance sampling — for benchmark reports + the dashboard.

Part 0 discovery (Dec 8, 2026, against the Mini container gateway,
Ignition 8.3.10) — what the gateway itself exposes, regardless of how
it is installed:

Anonymous (no auth):
- ``GET /StatusPing`` -> ``{"state": "RUNNING"}`` (200)
- ``GET /system/gwinfo`` -> 200, semicolon-delimited context:
  ``ContextStatus=RUNNING; PlatformName=...; Version=8.3.10; OS=Linux;
  RuntimeVersion=17.0.20.1; RedundancyStatus=Independent; ...``
  Context metadata only — no performance counters.
- ``GET /data/api/v1/trial`` -> ``trialSecondsLeft`` etc. (200)
- ``GET /data/api/v1/overview/banners`` -> 200 (trial banner; not perf)

Auth-gated (401 anonymous; session + CSRF required):
- ``GET /data/api/v1/gateway-info`` (exists; fields not readable
  without a session), ``GET /data/api/v1/logs``,
  ``GET /data/api/v1/modules/healthy``, ``GET /data/api/v1/mode``,
  ``GET /data/app/session``; ``GET /openapi.json`` is 403 anonymous.
  (The authenticated spec could not be re-fetched for this chunk: the
  stored session had expired and the Dec 5 curl login script no
  longer yields a session /data/app/session accepts.)

No route at all (404): every ``/data/api/v1/diagnostics/*`` variant,
``/data/api/v1/{status,metrics,performance,diagnostics,health,
modules,system/status,gateway/status,gateway/metrics,gateway/info,
gateway/health}``, ``/metrics``, and tag-read routes
(``/data/api/v1/tags{,/browse,/read,/values}``).

The gateway web UI does have Diagnostics pages (client routes
``/app/diagnostics/metrics-dashboard``, ``/diagnostics/performance``,
``/diagnostics/threads``), but its JS bundles (IgnitionGatewayLib.js,
ia-gateway.js, IgnitionWebUi.js — all read for this chunk) call no
REST diagnostics/metrics endpoints; the only /data/ calls are logs,
resources, trial, gateway-info and session/navigation. Gateway
performance system tags exist inside the gateway's System tag
provider (Designer / OPC UA), but there is no REST tag-read route,
and the OPC UA server rejects untrusted clients.

**Conclusion: Ignition 8.3.10 exposes no CPU / heap / thread counters
over its REST API.** So this sampler combines:

1. Ignition-native, install-agnostic signals: StatusPing state +
   latency, the trial clock, and gwinfo context (version/OS).
2. Same-host process sampling as the portable CPU/memory source —
   the bare-metal case, where the benchmark tool runs on the gateway
   machine itself (an industrial PC): the gateway's Java process is
   located by command-line match (or explicit pid) and sampled with
   stdlib only (Linux /proc, POSIX ps, Windows CIM best-effort).

Every source is independently optional and failure-tolerant: a failed
poll records nulls for that source, never raises, and never stops a
benchmark or the dashboard. Where the process cannot be found (e.g.
the sampler runs on a different host than a containerised gateway),
process fields simply stay null.

Optional auth: credentials, if ever needed for a richer gateway
endpoint, come from the environment only — ``GATEWAY_COOKIE`` (sent
as the ``Cookie`` header) and ``GATEWAY_CSRF_TOKEN`` (sent as
``X-CSRF-Token``). They are applied to gateway API requests when
present and are never written into any report or sample.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# Direct connections only: gateway endpoints are local/LAN by design
# and must not be routed through any configured HTTP proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def auth_headers_from_env(env: dict | None = None) -> dict:
    """Optional gateway auth headers from the environment (see module doc)."""
    env = os.environ if env is None else env
    headers = {}
    cookie = env.get("GATEWAY_COOKIE")
    if cookie:
        headers["Cookie"] = cookie
    csrf = env.get("GATEWAY_CSRF_TOKEN")
    if csrf:
        headers["X-CSRF-Token"] = csrf
    return headers


def _get_text(url: str, timeout: float, headers: dict | None = None):
    """GET a URL; return (text_or_None, elapsed_ms). Never raises."""
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    started = time.monotonic()
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            body = resp.read()
        return body.decode("utf-8", errors="replace"), (time.monotonic() - started) * 1000.0
    except Exception:
        return None, (time.monotonic() - started) * 1000.0


def _get_json(url: str, timeout: float, headers: dict | None = None):
    text, elapsed = _get_text(url, timeout, headers)
    if text is None:
        return None, elapsed
    try:
        return json.loads(text), elapsed
    except ValueError:
        return None, elapsed


def fetch_ping(gateway_url: str, timeout: float, headers: dict | None = None):
    """StatusPing: return (state_or_None, ping_ms). Ping latency is the
    round-trip of the StatusPing request itself, measured even when the
    response cannot be parsed (state is then None)."""
    data, elapsed = _get_json(
        gateway_url.rstrip("/") + "/StatusPing", timeout, headers
    )
    state = data.get("state") if isinstance(data, dict) else None
    return state, round(elapsed, 3)


def fetch_trial_seconds(gateway_url: str, timeout: float,
                        headers: dict | None = None):
    """Trial seconds left from GET /data/api/v1/trial, or None."""
    data, _elapsed = _get_json(
        gateway_url.rstrip("/") + "/data/api/v1/trial", timeout, headers
    )
    if isinstance(data, dict):
        value = data.get("trialSecondsLeft")
        if isinstance(value, (int, float)):
            return value
    return None


def parse_gwinfo(text: str) -> dict:
    """Parse the /system/gwinfo ``k=v;k=v;`` payload into a dict."""
    info = {}
    for part in (text or "").split(";"):
        if "=" in part:
            key, value = part.split("=", 1)
            info[key.strip()] = value.strip()
    return info


def fetch_gwinfo(gateway_url: str, timeout: float,
                 headers: dict | None = None) -> dict:
    """Gateway context from GET /system/gwinfo ({} on any failure)."""
    text, _elapsed = _get_text(
        gateway_url.rstrip("/") + "/system/gwinfo", timeout, headers
    )
    return parse_gwinfo(text) if text else {}


# ---------------------------------------------------------------------------
# Same-host process sampling (the bare-metal CPU/memory source)
# ---------------------------------------------------------------------------


def parse_proc_stat(text: str):
    """(utime, stime) jiffies from /proc/<pid>/stat content, or None.

    The comm field (field 2, in parens) may contain spaces and parens,
    so fields are counted from the last ')' — utime/stime are fields
    14/15 overall, i.e. indexes 11/12 of the post-comm remainder.
    """
    try:
        rparen = text.rfind(")")
        if rparen < 0:
            return None
        fields = text[rparen + 2:].split()
        return int(fields[11]), int(fields[12])
    except (ValueError, IndexError):
        return None


def parse_proc_status_rss(text: str):
    """RSS in bytes from /proc/<pid>/status content (VmRSS line), or None."""
    for line in (text or "").splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            try:
                return int(parts[1]) * 1024  # VmRSS is reported in kB
            except (ValueError, IndexError):
                return None
    return None


def parse_ps_cpu_rss(text: str):
    """(cpu_pct, rss_bytes) from ``ps -o %cpu=,rss= -p <pid>`` output
    (rss is in KiB). (None, None) on unparseable output."""
    try:
        parts = (text or "").split()
        return float(parts[0]), int(parts[1]) * 1024
    except (ValueError, IndexError):
        return None, None


def parse_ps_listing(text: str):
    """[(pid, command), ...] from ``ps -eo pid=,command=`` output."""
    processes = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        try:
            pid = int(parts[0])
        except (ValueError, IndexError):
            continue
        processes.append((pid, parts[1] if len(parts) > 1 else ""))
    return processes


def choose_pid(processes, match: str, exclude_pid: int | None = None):
    """Pick the gateway pid from a process listing: command lines
    containing ``match`` (case-insensitive), Java processes first
    (the gateway runs on a JVM; its launcher/wrapper may also match),
    then lowest pid for determinism. None when nothing matches."""
    needle = (match or "").lower()
    if not needle:
        return None
    candidates = [
        (pid, cmd) for pid, cmd in processes
        if needle in cmd.lower() and pid != exclude_pid
    ]
    if not candidates:
        return None
    java_first = sorted(candidates, key=lambda pc: ("java" not in pc[1].lower(), pc[0]))
    return java_first[0][0]


def _run_capture(argv, timeout: float = 5.0):
    """Run a command, return its stdout text or None. Never raises."""
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout
        )
        return done.stdout if done.returncode == 0 else None
    except Exception:
        return None


def list_processes_posix():
    out = _run_capture(["ps", "-eo", "pid=,command="])
    return parse_ps_listing(out) if out else []


def list_processes_windows():
    """Best-effort Windows process listing via PowerShell CIM."""
    out = _run_capture([
        "powershell", "-NoProfile", "-Command",
        "Get-CimInstance Win32_Process | ForEach-Object { "
        "\"$($_.ProcessId)`t$($_.CommandLine)\" }",
    ], timeout=10.0)
    processes = []
    for line in (out or "").splitlines():
        if "\t" in line:
            pid_text, cmd = line.split("\t", 1)
            try:
                processes.append((int(pid_text.strip()), cmd.strip()))
            except ValueError:
                continue
    return processes


def list_processes():
    if sys.platform.startswith("win"):
        return list_processes_windows()
    return list_processes_posix()


def raw_read_linux(pid: int) -> dict:
    """Raw counters for one pid from /proc: total jiffies + RSS."""
    raw = {"jiffies": None, "rss_bytes": None, "ps_cpu_pct": None}
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            parsed = parse_proc_stat(fh.read())
        if parsed:
            raw["jiffies"] = parsed[0] + parsed[1]
    except OSError:
        pass
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as fh:
            raw["rss_bytes"] = parse_proc_status_rss(fh.read())
    except OSError:
        pass
    return raw


def raw_read_ps(pid: int) -> dict:
    """Raw counters via ps (macOS / other POSIX): %cpu is ps's own
    (decaying-average) figure; RSS is exact."""
    out = _run_capture(["ps", "-o", "%cpu=,rss=", "-p", str(pid)])
    cpu, rss = parse_ps_cpu_rss(out) if out else (None, None)
    return {"jiffies": None, "rss_bytes": rss, "ps_cpu_pct": cpu}


def raw_read_windows(pid: int) -> dict:
    """Best-effort Windows counters via PowerShell CIM perf data."""
    out = _run_capture([
        "powershell", "-NoProfile", "-Command",
        f"$p = Get-CimInstance Win32_PerfFormattedData_PerfProc_Process "
        f"-Filter \"IDProcess={pid}\" -ErrorAction SilentlyContinue; "
        f"if ($p) {{ \"$($p.PercentProcessorTime)`t$($p.WorkingSet)\" }}",
    ], timeout=10.0)
    raw = {"jiffies": None, "rss_bytes": None, "ps_cpu_pct": None}
    if out:
        parts = out.strip().split("\t")
        try:
            raw["ps_cpu_pct"] = float(parts[0])
            raw["rss_bytes"] = int(parts[1])
        except (ValueError, IndexError):
            pass
    return raw


def raw_read_process(pid: int) -> dict:
    if sys.platform.startswith("linux"):
        return raw_read_linux(pid)
    if sys.platform.startswith("win"):
        return raw_read_windows(pid)
    return raw_read_ps(pid)


def parse_cmdline(raw):
    """Normalise a raw command line (NUL-separated bytes from /proc,
    or plain text) into a single-space string, or None."""
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    return raw.replace("\x00", " ").strip() or None


def read_cmdline_linux(pid: int):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return parse_cmdline(fh.read())
    except OSError:
        return None


def read_cmdline_ps(pid: int):
    out = _run_capture(["ps", "-o", "command=", "-p", str(pid)])
    return parse_cmdline(out) if out else None


def read_cmdline_windows(pid: int):
    out = _run_capture([
        "powershell", "-NoProfile", "-Command",
        f"(Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\" "
        f"-ErrorAction SilentlyContinue).CommandLine",
    ], timeout=10.0)
    return parse_cmdline(out) if out else None


def read_cmdline(pid: int):
    """Full command line of a pid, best-effort per platform."""
    if sys.platform.startswith("linux"):
        return read_cmdline_linux(pid)
    if sys.platform.startswith("win"):
        return read_cmdline_windows(pid)
    return read_cmdline_ps(pid)


class ProcessSampler:
    """Locates the gateway's process on this host and samples its
    CPU % / RSS. All reads are best-effort: anything unavailable
    degrades to nulls. ``lister``/``raw_reader``/``clock`` are
    injectable for tests."""

    def __init__(self, match: str = "ignition", pid: int | None = None,
                 lister=None, raw_reader=None, clock=None, cmdline_reader=None):
        self.match = match
        self.explicit_pid = pid
        self._lister = lister or list_processes
        self._raw_reader = raw_reader or raw_read_process
        self._cmdline_reader = cmdline_reader or read_cmdline
        self._clock = clock or time.monotonic
        try:
            self._clk_tck = os.sysconf("SC_CLK_TCK")
        except (ValueError, OSError, AttributeError):
            self._clk_tck = 100
        self._pid: int | None = pid
        self._prev: tuple[float, int] | None = None  # (monotonic, jiffies)

    def find_pid(self):
        if self.explicit_pid:
            return self.explicit_pid
        if self._pid is not None:
            return self._pid
        try:
            processes = self._lister()
        except Exception:
            return None
        self._pid = choose_pid(processes, self.match, exclude_pid=os.getpid())
        return self._pid

    def sample(self) -> dict:
        """One process sample: {proc_pid, proc_cpu_pct, proc_rss_bytes}."""
        result = {"proc_pid": None, "proc_cpu_pct": None, "proc_rss_bytes": None}
        pid = self.find_pid()
        if pid is None:
            return result
        result["proc_pid"] = pid
        try:
            raw = self._raw_reader(pid)
        except Exception:
            return result
        result["proc_rss_bytes"] = raw.get("rss_bytes")
        jiffies = raw.get("jiffies")
        if jiffies is not None:
            now = self._clock()
            if self._prev is not None:
                prev_t, prev_j = self._prev
                dt = now - prev_t
                if dt > 0 and jiffies >= prev_j:
                    result["proc_cpu_pct"] = round(
                        (jiffies - prev_j) / (dt * self._clk_tck) * 100.0, 2
                    )
            self._prev = (now, jiffies)
        elif raw.get("ps_cpu_pct") is not None:
            result["proc_cpu_pct"] = raw["ps_cpu_pct"]
        return result

    def cmdline(self):
        """Command line of the located process (for heap-flag parsing),
        or None when the process can't be found or read."""
        pid = self.find_pid()
        if pid is None:
            return None
        try:
            return self._cmdline_reader(pid)
        except Exception:
            return None


# ---------------------------------------------------------------------------
# Gateway configuration capture (heap size, host specs)
# ---------------------------------------------------------------------------

_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)([kKmMgGtT]?)$")
_SIZE_TO_MB = {"": 1.0 / (1024 * 1024), "k": 1.0 / 1024, "m": 1.0,
               "g": 1024.0, "t": 1024.0 * 1024}


def parse_jvm_size_mb(text):
    """Parse a JVM size (``-Xmx`` argument: ``12288``, ``512m``,
    ``12g``, ``1048576k``) into MB. No suffix means bytes. None when
    unparseable. Whole numbers come back as ints."""
    if text is None:
        return None
    match = _SIZE_RE.match(str(text).strip())
    if not match:
        return None
    mb = float(match.group(1)) * _SIZE_TO_MB[match.group(2).lower()]
    return int(mb) if mb == int(mb) else round(mb, 2)


def parse_heap_from_cmdline(cmdline):
    """(heap_init_mb, heap_max_mb) from -Xms/-Xmx in a command line.
    Either side is None when its flag is absent."""
    init = maxm = None
    for token in (cmdline or "").split():
        if token.startswith("-Xms"):
            value = parse_jvm_size_mb(token[4:])
            if value is not None:
                init = value
        elif token.startswith("-Xmx"):
            value = parse_jvm_size_mb(token[4:])
            if value is not None:
                maxm = value
    return init, maxm


def parse_ignition_conf(text):
    """(heap_init_mb, heap_max_mb) from an Ignition ``ignition.conf``.

    On Ignition 8.3 the heap is set with Tanuki wrapper properties —
    ``wrapper.java.initmemory`` / ``wrapper.java.maxmemory``, plain
    numbers in MB — while ``wrapper.java.additional.*`` parameters
    *may* carry explicit ``-Xms``/``-Xmx`` flags. Both forms are
    honoured; explicit -Xms/-Xmx win when present (they override the
    wrapper memory properties on the actual java command line).
    """
    init = maxm = None
    flag_init = flag_max = None
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if key == "wrapper.java.initmemory":
            try:
                init = int(float(value))
            except ValueError:
                pass
        elif key == "wrapper.java.maxmemory":
            try:
                maxm = int(float(value))
            except ValueError:
                pass
        elif key.startswith("wrapper.java.additional"):
            f_init, f_max = parse_heap_from_cmdline(value)
            if f_init is not None:
                flag_init = f_init
            if f_max is not None:
                flag_max = f_max
    if flag_init is not None:
        init = flag_init
    if flag_max is not None:
        maxm = flag_max
    return init, maxm


def parse_meminfo_total_bytes(text):
    """Total RAM in bytes from /proc/meminfo content (MemTotal), or None."""
    for line in (text or "").splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            try:
                return int(parts[1]) * 1024  # MemTotal is reported in kB
            except (ValueError, IndexError):
                return None
    return None


def host_specs() -> dict:
    """Best-effort specs of *this* host: {cpu_count, total_ram_bytes}.

    Only meaningful when the sampler runs on the gateway's own host
    (the bare-metal case); every value degrades to None on failure.
    """
    specs = {"cpu_count": os.cpu_count(), "total_ram_bytes": None}
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/meminfo", encoding="utf-8") as fh:
                specs["total_ram_bytes"] = parse_meminfo_total_bytes(fh.read())
        elif sys.platform == "darwin":
            out = _run_capture(["sysctl", "-n", "hw.memsize"])
            if out:
                specs["total_ram_bytes"] = int(out.strip())
        elif sys.platform.startswith("win"):
            out = _run_capture([
                "powershell", "-NoProfile", "-Command",
                "(Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory",
            ], timeout=10.0)
            if out:
                specs["total_ram_bytes"] = int(out.strip())
    except (OSError, ValueError):
        pass
    return specs


def build_gateway_config(gwinfo: dict | None = None, cmdline: str | None = None,
                         conf_text: str | None = None,
                         host: dict | None = None) -> dict:
    """Assemble the report's ``gateway_config`` object.

    Sources, in precedence order for the heap: the running process's
    own ``-Xms``/``-Xmx`` (ground truth — what the JVM actually
    started with), then the gateway's ``ignition.conf``. ``heap_source``
    names where heap_max came from (falling back to heap_init's
    source): "process-cmdline", "ignition.conf", or None. Values that
    no source provided stay None — never guessed.
    """
    gwinfo = gwinfo or {}
    conf_init = conf_max = None
    if conf_text:
        conf_init, conf_max = parse_ignition_conf(conf_text)
    cmd_init = cmd_max = None
    if cmdline:
        cmd_init, cmd_max = parse_heap_from_cmdline(cmdline)
    heap_init = cmd_init if cmd_init is not None else conf_init
    heap_max = cmd_max if cmd_max is not None else conf_max
    if cmd_max is not None:
        heap_source = "process-cmdline"
    elif conf_max is not None:
        heap_source = "ignition.conf"
    elif cmd_init is not None:
        heap_source = "process-cmdline"
    elif conf_init is not None:
        heap_source = "ignition.conf"
    else:
        heap_source = None
    host = host or {}
    return {
        "version": gwinfo.get("version"),
        "os": gwinfo.get("os"),
        "runtime_version": gwinfo.get("runtime_version"),
        "redundancy_status": gwinfo.get("redundancy_status"),
        "platform_name": gwinfo.get("platform_name"),
        "heap_init_mb": heap_init,
        "heap_max_mb": heap_max,
        "heap_source": heap_source,
        "host_cpu_count": host.get("cpu_count"),
        "host_ram_bytes": host.get("total_ram_bytes"),
    }


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def _avg(values):
    return round(sum(values) / len(values), 2) if values else None


def _percentile(values, pct: int):
    """Nearest-rank percentile, or None for an empty series."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, -(-pct * len(ordered) // 100))  # ceil(pct/100 * n), 1-based
    return ordered[rank - 1]


def summarize(samples: list[dict]) -> dict:
    """Aggregate a sample series into the report summary block.

    Nulls are ignored per metric; trial start/end are the first/last
    non-null trial readings in the series.
    """
    def present(key):
        return [s[key] for s in samples if s.get(key) is not None]

    ping = present("ping_ms")
    trial = present("trial_s")
    proc_cpu = present("proc_cpu_pct")
    proc_rss = present("proc_rss_bytes")
    return {
        "ping_ms_avg": _avg(ping),
        "ping_ms_p95": _percentile(ping, 95),
        "ping_ms_max": max(ping) if ping else None,
        "trial_seconds_start": trial[0] if trial else None,
        "trial_seconds_end": trial[-1] if trial else None,
        "proc_cpu_pct_avg": _avg(proc_cpu),
        "proc_cpu_pct_peak": max(proc_cpu) if proc_cpu else None,
        "proc_rss_bytes_avg": int(round(sum(proc_rss) / len(proc_rss))) if proc_rss else None,
        "proc_rss_bytes_peak": max(proc_rss) if proc_rss else None,
    }


# ---------------------------------------------------------------------------
# The sampler
# ---------------------------------------------------------------------------


class GatewaySampler:
    """Polls a gateway (native signals) + its host process on an interval.

    Two driving modes share the same per-sample code:
    - ``collect(duration)`` — blocking loop, used by the benchmark CLI;
    - ``start()`` / ``stop()`` — daemon background thread keeping the
      latest sample, used by the web dashboard.

    Fetchers and the process sampler are injectable for tests; the
    defaults hit the real endpoints/process table and never raise.
    """

    def __init__(self, gateway_url: str | None = None,
                 process_match: str = "ignition",
                 process_pid: int | None = None,
                 interval: float = 2.0, timeout: float = 4.0,
                 headers: dict | None = None,
                 ping_fetcher=None, trial_fetcher=None, gwinfo_fetcher=None,
                 process_sampler=None, gateway_conf: str | None = None):
        self.gateway_url = gateway_url
        self.process_match = process_match
        self.process_pid = process_pid
        self.gateway_conf = gateway_conf
        self._gateway_config: dict | None = None
        self._gateway_config_key: str | None = None
        self.interval = float(interval)
        self.timeout = float(timeout)
        self.headers = auth_headers_from_env() if headers is None else headers
        self._ping_fetcher = ping_fetcher or (
            lambda: fetch_ping(self.gateway_url, self.timeout, self.headers)
        )
        self._trial_fetcher = trial_fetcher or (
            lambda: fetch_trial_seconds(self.gateway_url, self.timeout, self.headers)
        )
        self._gwinfo_fetcher = gwinfo_fetcher or (
            lambda: fetch_gwinfo(self.gateway_url, self.timeout, self.headers)
        )
        self._process = process_sampler or ProcessSampler(
            match=process_match, pid=process_pid
        )
        self._gateway_info: dict | None = None
        self.samples: list[dict] = []
        self._latest: dict | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._started_at: float | None = None

    # -- gateway context (fetched once, cached) ----------------------------
    def gateway_info(self) -> dict:
        """Context subset from /system/gwinfo ({} when unreachable)."""
        if self._gateway_info is None:
            info = {}
            if self.gateway_url:
                try:
                    info = self._gwinfo_fetcher() or {}
                except Exception:
                    info = {}
            self._gateway_info = {
                "context_status": info.get("ContextStatus"),
                "version": info.get("Version"),
                "os": info.get("OS"),
                "runtime_version": info.get("RuntimeVersion"),
                "platform_name": info.get("PlatformName"),
                "redundancy_status": info.get("RedundancyStatus"),
            }
        return self._gateway_info

    # -- gateway configuration (static, captured once) -----------------------
    def process_cmdline(self):
        """Command line of the located gateway process, or None."""
        try:
            return self._process.cmdline()
        except Exception:
            return None

    def process_found(self) -> bool:
        try:
            return self._process.find_pid() is not None
        except Exception:
            return False

    def gateway_config(self, conf_path: str | None = None) -> dict:
        """Static gateway configuration for reports / the dashboard:
        gwinfo context, heap (process cmdline first, then the
        ignition.conf at ``conf_path`` or the constructor's
        ``gateway_conf``), and — when this sampler plausibly runs on
        the gateway's own host (process found, or a conf path was
        given) — host CPU/RAM specs. Cached after the first call."""
        conf_path = conf_path if conf_path is not None else self.gateway_conf
        cache_key = conf_path or ""
        if self._gateway_config is not None and self._gateway_config_key == cache_key:
            return self._gateway_config
        conf_text = None
        if conf_path:
            try:
                conf_text = Path(conf_path).read_text(encoding="utf-8")
            except OSError:
                conf_text = None
        include_host = self.process_found() or bool(conf_path)
        config = build_gateway_config(
            gwinfo=self.gateway_info(),
            cmdline=self.process_cmdline(),
            conf_text=conf_text,
            host=host_specs() if include_host else None,
        )
        self._gateway_config = config
        self._gateway_config_key = cache_key
        return config

    # -- one sample ----------------------------------------------------------
    def sample_once(self, t_offset_s: float = 0.0) -> dict:
        """Take one sample. Every source is attempted independently;
        any failure leaves that source's fields null."""
        sample = {
            "t_offset_s": round(float(t_offset_s), 3),
            "state": None,
            "ping_ms": None,
            "trial_s": None,
            "proc_pid": None,
            "proc_cpu_pct": None,
            "proc_rss_bytes": None,
        }
        if self.gateway_url:
            try:
                state, ping_ms = self._ping_fetcher()
                sample["state"] = state
                sample["ping_ms"] = ping_ms
            except Exception:
                pass
            try:
                sample["trial_s"] = self._trial_fetcher()
            except Exception:
                pass
        try:
            sample.update(self._process.sample())
        except Exception:
            pass
        return sample

    # -- blocking collection (benchmark) --------------------------------------
    def collect(self, duration: float) -> list[dict]:
        """Sample for ``duration`` seconds; returns the series (also
        kept on ``self.samples``). Always takes at least one sample."""
        self.samples = []
        started = time.monotonic()
        while True:
            elapsed = time.monotonic() - started
            sample = self.sample_once(elapsed)
            self.samples.append(sample)
            self._set_latest(sample)
            remaining = float(duration) - (time.monotonic() - started)
            if remaining <= 0:
                break
            time.sleep(min(self.interval, remaining))
        return self.samples

    # -- background mode (dashboard) -------------------------------------------
    def start(self) -> "GatewaySampler":
        if self._thread is not None:
            return self
        self._stop_event.clear()
        self._started_at = time.monotonic()
        self._thread = threading.Thread(
            target=self._run, name="gateway-sampler", daemon=True
        )
        self._thread.start()
        return self

    def _run(self):
        while not self._stop_event.is_set():
            offset = (
                time.monotonic() - self._started_at
                if self._started_at is not None else 0.0
            )
            sample = self.sample_once(offset)
            self.samples.append(sample)
            self._set_latest(sample)
            self._stop_event.wait(self.interval)

    def stop(self) -> None:
        self._stop_event.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5)

    def _set_latest(self, sample: dict) -> None:
        latest = dict(sample)
        latest["sampled_at"] = datetime.now(timezone.utc).isoformat()
        self._latest = latest

    @property
    def latest(self) -> dict | None:
        """Most recent sample (plus ``sampled_at``), or None before the
        first poll completes."""
        return self._latest

    # -- report section ---------------------------------------------------------
    def section(self) -> dict:
        """The ``gateway_performance`` report section for the samples
        collected so far."""
        return {
            "gateway_url": self.gateway_url,
            "gateway_info": self.gateway_info(),
            "process_match": self.process_match,
            "process_pid": self.process_pid,
            "sample_interval_s": self.interval,
            "samples": list(self.samples),
            "summary": summarize(self.samples),
        }
