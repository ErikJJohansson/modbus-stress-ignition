# REST API

Base: `http://<host>:8080/api` — same server as the web UI.
All bodies are JSON. The API can do everything the web UI can, so the
simulator can be driven headlessly (e.g. by Muse, CI, or a script).

## Configuration

### `GET /api/config`
Current configuration.

```json
{
  "device_count": 4,
  "total_tags": 10000,
  "base_port": 502,
  "host": "0.0.0.0",
  "value_update_ms": 250,
  "device_name_prefix": "Stress",
  "tag_group": "Default",
  "running": true
}
```

### `PUT /api/config`
Replace the configuration. If the server is running, it restarts with the
new configuration. Response: the applied config plus the computed plan
(per-device port and tag count).

Tag split rule: `total_tags / device_count` per device, remainder
distributed one extra tag to each of the first devices.
Example: 10,000 tags / 3 devices → 3334 / 3333 / 3333.

## Lifecycle

| Endpoint | Effect |
|---|---|
| `POST /api/start` | Start all device listeners with the current config |
| `POST /api/stop` | Stop all device listeners (web/API stays up) |
| `POST /api/restart` | Stop + start with the current config |
| `GET /api/status` | `running`, uptime, config, per-device listener state |

## Stats

### `GET /api/stats`
Aggregate + per-device counters, designed to answer
"how much is Ignition hitting the device?":

```json
{
  "totals": {
    "requests": 182345,
    "requests_per_sec": 412.5,
    "reads": 180001,
    "writes": 2344,
    "errors": 3,
    "active_connections": 4
  },
  "devices": [
    {
      "name": "Stress01",
      "port": 502,
      "tags": 2500,
      "requests": 45600,
      "requests_per_sec": 103.1,
      "by_function_code": {"3": 44000, "16": 1600},
      "active_connections": 1,
      "last_client": "192.168.1.50",
      "last_request_at": "2026-12-08T10:31:00Z"
    }
  ]
}
```

`requests_per_sec` is a rolling window (default 10 s), not a lifetime
average. `GET /api/stats?device=Stress01` returns one device only.

## Downloads (generated from the current config)

| Endpoint | Artifact |
|---|---|
| `GET /api/export/tags.json` | Ignition tag import JSON — one folder per device, OPC tags with `opcItemPath` like `[Stress01]HR1`, `[Stress01]HRI101`, `[Stress01]HRF201`, `[Stress01]C1` |
| `GET /api/export/tags.csv` | Flat manifest: device, tag name, type, Modbus address, OPC path |
| `GET /api/export/devices.json` | Device list: name, hostname, port, unit id, tag count |
| `GET /api/export/ignition_setup.py` | Jython script for Ignition: creates every device via `system.device.addDevice(deviceType="ModbusTcp", deviceProps={"hostname": ..., "port": ...})` and every tag via `system.tag.configure`. Paste into Designer Script Console / run as a gateway script. Idempotent-ish: re-running overwrites tags (collision policy `o`) and skips devices that already exist. |
| `GET /api/export/bundle.zip` | All of the above + a README with the manual fallback steps |

Downloads reflect the config at download time — change the config via
`PUT /api/config`, then download, and server, tags, and devices all match.

## Tag mapping (deterministic)

Per device, tags cycle through types in order, addresses allocated
sequentially per area:

| Cycle slot | Area | Ignition address | Ignition dataType | Registers |
|---|---|---|---|---|
| 0 | Holding | `HR<n>` | Int2 | 1 |
| 1 | Holding | `HRI<n>` | Int4 | 2 |
| 2 | Holding | `HRF<n>` | Float4 | 2 |
| 3 | Coil | `C<n>` | Boolean | 1 bit |
| 4 | Input | `IR<n>` | Int2 (read-only) | 1 |
| 5 | Discrete input | `DI<n>` | Boolean (read-only) | 1 bit |

Addresses are 1-based in Ignition paths; generated devices are configured
with one-based addressing to match (`zeroBasedAddressing` off).
Tag names: `<Device>_<Type>_<index>`, e.g. `Stress01_Int16_0001`.

## Errors

Standard HTTP codes; error body: `{"error": "<message>"}`.
Invalid config (e.g. port range collision with the web port, tag count
< device count) → `400` with the specific problem.
