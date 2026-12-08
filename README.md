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

Working — core simulator, web UI, REST API, and Ignition exports are
built and tested (46 tests). Not yet verified against a live Ignition
gateway; see `PLAN.md` milestones and `docs/API.md`.

## License

MIT
