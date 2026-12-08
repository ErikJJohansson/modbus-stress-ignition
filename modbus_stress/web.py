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
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import export as export_mod
from .config import Config
from .plan import build_plan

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
  button { padding: .45rem 1rem; margin-right: .5rem; border: 0; border-radius: 6px;
           background: #1463d8; color: #fff; cursor: pointer; }
  button.stop { background: #b3261e; } button.neutral { background: #5a6b7c; }
  table { border-collapse: collapse; width: 100%; }
  th, td { border-bottom: 1px solid #e2e8f0; padding: .35rem .5rem; text-align: right; }
  th:first-child, td:first-child { text-align: left; }
  .muted { color: #5a6b7c; } #msg { min-height: 1.2em; }
  a.dl { margin-right: 1rem; }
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
  <h2>Ignition imports (generated from the current config)</h2>
  <p>
    <a class="dl" href="/api/export/tags.json">tags.json</a>
    <a class="dl" href="/api/export/tags.csv">tags.csv</a>
    <a class="dl" href="/api/export/devices.json">devices.json</a>
    <a class="dl" href="/api/export/ignition_setup.py">ignition_setup.py</a>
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
async function refresh() {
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


def render_dashboard(cfg: Config) -> str:
    return (
        _DASHBOARD.replace("__DEVICE_COUNT__", str(cfg.device_count))
        .replace("__TOTAL_TAGS__", str(cfg.total_tags))
        .replace("__BASE_PORT__", str(cfg.base_port))
        .replace("__VALUE_UPDATE_MS__", str(cfg.value_update_ms))
    )


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


class WebHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying the simulator + its event-loop bridge."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, sim, loop_runner):
        """loop_runner: object with run(coro, timeout=None) -> result,
        e.g. app.LoopThread; or an asyncio loop (run_coroutine_threadsafe
        is used); or None (a private LoopThread is created lazily)."""
        self.sim = sim
        self.loop_runner = loop_runner
        self.sim_started_at: float | None = None
        super().__init__(server_address, _Handler)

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
        }

    def stats_dict(self) -> dict:
        plans = self.current_plans()
        registry = getattr(self.sim, "stats", None)
        if registry is not None and hasattr(registry, "snapshot_all"):
            return registry.snapshot_all(plans)
        return {
            "totals": {
                "requests": 0,
                "requests_per_sec": 0.0,
                "reads": 0,
                "writes": 0,
                "errors": 0,
                "active_connections": 0,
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


def make_server(sim, server_address, loop_runner=None) -> WebHTTPServer:
    """Build (but do not start) the web server for a Simulator instance."""
    return WebHTTPServer(server_address, sim, loop_runner)


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

_EXPORTS = {"tags.json", "tags.csv", "devices.json", "ignition_setup.py", "bundle.zip"}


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
                body = render_dashboard(self.server.sim.config).encode("utf-8")
                return self._send(200, body, "text/html; charset=utf-8")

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
        # bundle.zip
        return self._send(
            200, export_mod.bundle_zip(cfg, sim_host), "application/zip", "bundle.zip"
        )
