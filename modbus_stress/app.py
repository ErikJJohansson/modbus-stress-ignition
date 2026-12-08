"""Application entry point: asyncio loop thread + web server + simulator.

The Simulator is asyncio-based, but the web layer is a threading HTTP
server. LoopThread owns the one asyncio event loop (in a daemon thread);
both app startup and the web handlers submit simulator coroutines to it
via ``run()`` (asyncio.run_coroutine_threadsafe).
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import threading
import time

from .config import Config
from .server import Simulator
from .web import make_server


class LoopThread:
    """An asyncio event loop running in a daemon thread."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run, name="modbus-stress-loop", daemon=True
        )
        self._started = False

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def start(self) -> "LoopThread":
        if not self._started:
            self._thread.start()
            self._started = True
        return self

    def run(self, coro, timeout: float | None = None):
        """Submit a coroutine to the loop and block until it completes."""
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return fut.result(timeout)

    def stop(self) -> None:
        if not self._started:
            return
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=10)
        self.loop.close()
        self._started = False


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="modbus_stress",
        description="Modbus TCP stress-test simulator for Ignition",
    )
    p.add_argument("--web-port", type=int, default=8080,
                   help="port for the web UI / REST API (default 8080)")
    p.add_argument("--devices", type=int, default=Config.device_count,
                   help="number of simulated Modbus devices")
    p.add_argument("--tags", type=int, default=Config.total_tags,
                   help="total tags split across the devices")
    p.add_argument("--base-port", type=int, default=Config.base_port,
                   help="first Modbus TCP port; device i uses base-port + i")
    p.add_argument("--host", default=Config.host,
                   help="bind host for Modbus listeners and web server")
    p.add_argument("--value-update-ms", type=int, default=Config.value_update_ms,
                   help="how often register values animate, in ms")
    p.add_argument("--tag-group", default=Config.tag_group,
                   help="Ignition tag group the generated tags poll at "
                        "(Stress_100ms, Stress_250ms, Stress_500ms, Default)")
    p.add_argument("--reports-dir", default="reports",
                   help="directory where benchmark reports are stored and "
                        "served from (default ./reports)")
    p.add_argument("--gateway-url", default=None,
                   help="base URL of the Ignition gateway under test "
                        "(e.g. http://127.0.0.1:8088); when set, the "
                        "dashboard shows a live Gateway card fed by "
                        "GET /api/gateway")
    p.add_argument("--gateway-process", default="ignition",
                   help="command-line substring used to locate the "
                        "gateway's process on this host for CPU/RSS "
                        "sampling (default 'ignition')")
    p.add_argument("--gateway-pid", type=int, default=None,
                   help="explicit gateway process pid to sample "
                        "(overrides --gateway-process)")
    p.add_argument("--gateway-conf", default=None,
                   help="path to the gateway's ignition.conf; its heap "
                        "settings are shown in the dashboard Gateway card "
                        "and in GET /api/gateway as gateway_config")
    p.add_argument("--no-autostart", action="store_true",
                   help="serve the web UI without starting the simulator")
    return p


def config_from_args(args: argparse.Namespace) -> Config:
    return Config(
        device_count=args.devices,
        total_tags=args.tags,
        base_port=args.base_port,
        host=args.host,
        web_port=args.web_port,
        value_update_ms=args.value_update_ms,
        tag_group=args.tag_group,
    )


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    cfg = config_from_args(args)
    problems = cfg.validate()
    if problems:
        for problem in problems:
            print(f"config error: {problem}", file=sys.stderr)
        return 2

    loop_thread = LoopThread().start()
    sim = Simulator(cfg)
    httpd = make_server(
        sim, (cfg.host, cfg.web_port),
        loop_runner=loop_thread, reports_dir=args.reports_dir,
        gateway_url=args.gateway_url, gateway_process=args.gateway_process,
        gateway_pid=args.gateway_pid, gateway_conf=args.gateway_conf,
    )
    try:
        if not args.no_autostart:
            loop_thread.run(sim.start(), timeout=120)
            httpd.sim_started_at = time.time()
        print(
            f"modbus-stress web UI on http://{cfg.host}:{cfg.web_port} "
            f"(devices={cfg.device_count}, tags={cfg.total_tags}, "
            f"base_port={cfg.base_port}, autostart={not args.no_autostart}, "
            f"reports_dir={args.reports_dir}, gateway_url={args.gateway_url})",
            flush=True,
        )
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down…", flush=True)
    finally:
        try:
            if sim.running:
                loop_thread.run(sim.stop(), timeout=30)
        except Exception:
            pass
        httpd.shutdown()
        httpd.server_close()
        loop_thread.stop()
    return 0
