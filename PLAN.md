# Plan

> **Status: COMPLETE — built and live-verified Dec 8, 2026.**
> This document is the historical build plan, kept as written
> during the build (milestone notes and test counts below are
> as of their chunk, not current). The tool has since grown
> well past this plan — capacity sweeps with knee refinement,
> endurance soaks, fault injection. Current state lives in
> `README.md` and `docs/SETUP.md`.

## Goal
A single Python process that stress-tests Ignition's Modbus TCP driver:
N simulated devices, T total tags, live values, observable load, and
zero-hand-typing setup inside Ignition.

## Architecture
- `modbus_stress/server.py` — Modbus TCP listener per device (asyncio,
  no heavy deps; hand-rolled Modbus PDU handling for full stats hooks).
  One listener per port: base_port + device index, starting at 502.
- `modbus_stress/registers.py` — per-device register banks
  (coils, discrete inputs, holding, input) sized from the tag plan,
  plus the value-animation engine (sine / ramp / random walk per type).
- `modbus_stress/plan.py` — deterministic tag plan: split T across N,
  type cycle + address allocation. Single source of truth used by the
  server, the stats, and every export — they can never drift apart.
- `modbus_stress/stats.py` — thread-safe counters per device:
  requests, rps (rolling window), reads/writes, per-FC counts,
  connections, errors, last client.
- `modbus_stress/web.py` — web UI + REST API (see docs/API.md).
  Config form, live dashboard (polls /api/stats), download buttons.
- `modbus_stress/export.py` — generators: tags.json, tags.csv,
  devices.json, ignition_setup.py, bundle.zip.

## Milestones
1. **M1 — Core simulator**: ✅ DONE Dec 8, 2026 — plan + registers +
   Modbus server, CLI config, FC 1/2/3/4/5/6/15/16, animated values.
   Verified with raw-socket Modbus tests.
2. **M2 — Web UI + API**: ✅ DONE Dec 8, 2026 — config/start/stop/
   restart/status/stats, live dashboard, all export downloads.
   Live smoke: 3 devices on 502–504, 1,000 tags, ~1,100 req/s from a
   sequential single-connection-per-request client, stats exact.
3. **M3 — Ignition exports**: ✅ code DONE Dec 8, 2026 — tags.json +
   ignition_setup.py + bundle generated from the plan and unit-tested
   (incl. a 20,000-tag export). ⏳ Still to verify against a real
   Ignition gateway: run the setup script in a Designer, confirm the
   ModbusTcp devices connect and tag values go live.
4. **M4 — Scale check**: ◐ partial — 10 devices / 20,000 tags starts
   instantly and answers on all ports. Full 50,000-tag CPU/RAM and
   sustained-rate profiling still to do.
5. **M5 — Benchmark reporting**: ✅ DONE Dec 8, 2026 — per-request
   latency (avg/p95/max) and values read/written counters in stats,
   `POST /api/stats/reset`, `GET /api/report` + `/api/report.md`
   (profile + host + gateway info + derived poll-efficiency math,
   definitions embedded), and the `modbus_stress.benchmark` CLI
   runner with a `--compare` mode that warns when two runs are not
   apples-to-apples. Purpose: compare Ignition performance across
   different industrial PCs with identical profiles.

Merged test suite: 46 tests, all passing (Dec 8, 2026). Two arbiter
fixes during integration: a cross-chunk test expectation written
against a stub, and a stale-plan bug in PUT /api/config after stop
(regression test added).

## Decisions
- Python (matches Erik's other tooling repos; asyncio handles many
  listeners in one process).
- Ports from 502 upward require root/admin on some systems when <1024
  for the first port only — document `sudo`/cap_net_bind_service and
  the base-port override.
- Ignition devices cannot be imported natively (no device import/export
  in Ignition) — the generated Jython script using
  `system.device.addDevice(deviceType="ModbusTcp", ...)` is the
  first-class path; tag JSON import is the fallback for tags.
- License: MIT. Repo: public.
