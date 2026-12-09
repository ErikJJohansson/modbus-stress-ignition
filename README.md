# modbus-stress-ignition

A Modbus TCP stress-test simulator built for Ignition.

Run one process, simulate **many** Modbus TCP devices with **many** tags,
and watch in real time how hard Ignition is hitting them.

- Specify how many devices to simulate and how many tags total
  (split evenly across the devices, remainder to the first devices).
- Each device gets its own port, starting at **502** (502, 503, 504, ...),
  Unit ID 1.
- Register values change continuously (sine / ramp / random walk), so
  Ignition polls return live data, not static zeros.
- Full Modbus read **and** write support: FC 1, 2, 3, 4, 5, 6, 15, 16.
- **Web UI** to configure, start/stop, and monitor load per device:
  connections, requests/sec, total requests, reads vs writes,
  per-function-code counts, last client, errors.
- **REST API** for everything the UI does — configure, start/stop/restart,
  read stats, and download generated artifacts.
- **Auto-generated Ignition imports** for the exact running config:
  - Tag import JSON (Tag Browser → Import Tags)
  - A Jython setup script that creates the **device connections and the
    tags** in Ignition in one paste (`system.device.addDevice` with
    `deviceType="ModbusTcp"` + `system.tag.configure`) — Ignition has no
    native device import/export, scripting is the supported route.
  - `devices.json` / CSV manifest for anything else that wants the list.
  - A single `bundle.zip` containing all of the above.
- **Benchmark reports** with gateway instrumentation: a scorecard
  (values read/sec, poll efficiency, tag coverage, errors, gateway
  CPU/memory, StatusPing latency), a one-line verdict, and a
  `--compare` mode that warns when two runs are not apples-to-apples —
  built to compare Ignition performance across industrial PCs.
- **Capacity sweeps** that find a gateway's throughput knee
  automatically, in two modes: *gate* (fast, device gating) and
  *prune* (official numbers, true N-tag tree) — with **automatic
  knee refinement** that bisects the pass/fail bracket down to a
  configurable tolerance.
- **Endurance soaks**: hold one fixed load for hours and get a drift
  verdict (stable / degrading / memory growing / error-prone).
- **Fault injection**: make a device misbehave on purpose — latency,
  exceptions, dropped connections, malformed frames, blackouts —
  from a dashboard toggle or the API, and watch the driver degrade
  and recover.
- **Stored reports** on the dashboard: benchmark, sweep, and soak
  reports listed, viewable, and deletable in one place.

## Test types

One line each; the full guide is `docs/SETUP.md` (overview table
before §0, report guide in §10).

- **Benchmark** (SETUP §6) — one fixed profile, measured once:
  how fast is this gateway, right now?
- **Capacity sweep — gate mode** (SETUP §7.1) — quick capacity
  check by enabling/disabling whole devices. Minutes, no restarts.
- **Capacity sweep — prune mode** (SETUP §7.2) — the gateway's
  tree pruned to each step's exact tag count; the citable number.
- **Knee refinement** (SETUP §7.4) — bisects the sweep's pass/fail
  bracket until the knee is pinned to a narrow tag range.
- **Endurance soak** (SETUP §9) — one fixed load held for hours;
  proves the gateway *stays* at a rate, and hunts leaks/drift.
- **Fault injection** (SETUP §8) — not a measurement: breaks
  devices deliberately to test driver/gateway resilience.

## Quick start

No dependencies — Python 3.10+ standard library only.

```bash
python -m modbus_stress --web-port 8080 --devices 4 --tags 10000
# open http://localhost:8080, adjust devices + tags, Start/Stop, download exports
```

Ports 502–1023 need root/admin on most systems; either run elevated,
pick `--base-port 1502`, or grant `cap_net_bind_service` (Linux).

Then in Ignition, either run the generated setup script, or create the
devices manually and import the tag JSON.

## Status

Built and **live-verified** on Dec 8, 2026 against a real Ignition
**8.3.10** gateway (Mac Mini container), end to end: module install,
device/tag setup with no Designer, polling at scale, sweeps, soaks,
and fault injection. Test suite: **400 tests**, all passing.

Headline result (prune sweep with knee refinement, 250 ms scan):
**max sustainable 479,855 values/s at 93,750 tags**, with the
capacity knee bracketed to 93,750–96,875 tags. See `docs/SETUP.md`
§10 for what the numbers mean and how to compare PCs fairly.

## Documentation

- `docs/SETUP.md` — the verified setup + test procedures, the
  test-type overview, and the consolidated report guide (§10).
- `docs/API.md` — the REST API and report-file reference.
- `PLAN.md` — the original build plan (historical; kept as built).

## License

MIT
