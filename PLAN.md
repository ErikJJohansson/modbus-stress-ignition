# Plan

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
1. **M1 — Core simulator**: plan + registers + Modbus server, CLI config,
   FC 1/2/3/4/5/6/15/16, animated values. Verified with a Python Modbus
   client against 2 devices / 100 tags.
2. **M2 — Web UI + API**: config/start/stop/restart/status/stats,
   live dashboard.
3. **M3 — Ignition exports**: tags.json + ignition_setup.py + bundle,
   verified by importing into a real Ignition gateway (tag JSON imports,
   script creates ModbusTcp devices + tags, values go live).
4. **M4 — Scale check**: 10 devices / 50,000 tags, measure CPU/RAM and
   sustained request rate; fix hot spots.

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
