# Build contract (arbiter: Muse, Dec 8, 2026)

All chunks build against these interfaces. Do not change a signature
without flagging it in your report — the arbiter reconciles.

## Config (`modbus_stress/config.py`)

```python
@dataclass
class Config:
    device_count: int = 2
    total_tags: int = 100
    base_port: int = 502
    host: str = "0.0.0.0"
    web_port: int = 8080
    value_update_ms: int = 250
    device_name_prefix: str = "Stress"
    tag_provider: str = "default"
    opc_server: str = "Ignition OPC UA Server"

    def validate(self) -> list[str]: ...   # human-readable problems, [] = ok
    def to_dict(self) -> dict: ...
    @classmethod
    def from_dict(cls, d: dict) -> "Config": ...
```

Validation rules: device_count >= 1; total_tags >= device_count;
base_port >= 1; base_port + device_count - 1 <= 65535; web_port must not
fall inside [base_port, base_port + device_count - 1]; prefix is
alphanumeric (Ignition device names).

## Tag plan (`modbus_stress/plan.py`) — single source of truth

```python
@dataclass(frozen=True)
class TagDef:
    name: str          # e.g. "Stress01_Int16_0001"
    device_name: str   # e.g. "Stress01"
    device_index: int  # 0-based
    port: int
    kind: str          # "int16" | "int32" | "float32" | "coil" | "input16" | "discrete"
    area: str          # "holding" | "coil" | "input" | "discrete"
    address: int       # 0-based Modbus address within its area
    registers: int     # 1 or 2 (bits = 1)
    ignition_address: str  # e.g. "HR1", "HRI101", "HRF201", "C1", "IR1", "DI1" (1-based)
    data_type: str     # Ignition: "Int2" | "Int4" | "Float4" | "Boolean"
    read_only: bool
    opc_item_path: str # "[Stress01]HR1"

@dataclass(frozen=True)
class DevicePlan:
    name: str; index: int; port: int; tag_count: int
    tags: tuple[TagDef, ...]
    # register bank sizes implied by tags:
    holding_size: int; input_size: int; coil_size: int; discrete_size: int

def build_plan(cfg: Config) -> list[DevicePlan]: ...
```

Split: base = total // n, first (total % n) devices get +1.
Type cycle per device, in tag order: int16, int32, float32, coil,
input16, discrete, repeat. Addresses allocated sequentially per area
per device, in tag order: holding area shared by int16 (1 reg),
int32 (2), float32 (2); input16 → input area; coil → coil area;
discrete → discrete area. Ignition address = area prefix + (address+1);
prefixes: int16 HR, int32 HRI, float32 HRF, coil C, input16 IR,
discrete DI. Tag name: f"{device}_{Label}_{seq:04d}" with Label
Int16/Int32/Float/Coil/Input/Discrete and seq = per-device tag index+1.
Device name: f"{prefix}{index+1:02d}".

## Register banks (`modbus_stress/registers.py`)

```python
class RegisterBank:
    def __init__(self, plan: DevicePlan, rng_seed: int): ...
    # arrays sized to plan; lock-protected
    def read(self, area: str, address: int, count: int) -> list[int | bool]: ...
    def write(self, area: str, address: int, values: list) -> None: ...
    def tick(self, now: float) -> None: ...
        # animate: for each tag, sine/ramp/random-walk by kind;
        # writes from clients are NOT protected from the animator for
        # holding/coil (animator owns them) EXCEPT a written value holds
        # for at least 5 s before animation resumes (write-hold).
```

Float32/int32 encode big-endian, word order high-word-first (Ignition
default, reverseWordOrder off).

## Stats (`modbus_stress/stats.py`)

```python
class DeviceStats:
    # counters: requests, reads, writes, errors, by_fc: dict[int,int],
    # active_connections, total_connections, last_client, last_request_at
    def record(self, fc: int, is_write: bool, client: str, error: bool=False): ...
    def snapshot(self, plan: DevicePlan) -> dict: ...  # shape per docs/API.md

class StatsRegistry:
    def get(self, device_name: str) -> DeviceStats: ...
    def snapshot_all(self, plans) -> dict: ...  # {"totals": {...}, "devices": [...]}
```

requests_per_sec: rolling 10 s window of request timestamps.

## Modbus server (`modbus_stress/server.py`)

```python
class Simulator:
    def __init__(self, cfg: Config): ...
    async def start(self) -> None: ...   # builds plan, banks, stats; one asyncio server per device
    async def stop(self) -> None: ...
    @property
    def running(self) -> bool: ...
    plan: list[DevicePlan]; stats: StatsRegistry; config: Config
```

Raw asyncio streams, hand-rolled MBAP+PDU. FC 1,2,3,4 (reads),
5,6,15,16 (writes). Exceptions: 01 illegal function, 02 illegal data
address (out-of-range read/write), 03 illegal data value (bad count).
Multiple outstanding requests per connection and multiple simultaneous
connections per device must work (Ignition pipelines). A background
task ticks banks every config.value_update_ms.
Zero external dependencies for the core (stdlib only).

## Exports (`modbus_stress/export.py`)

```python
def tags_json(cfg: Config) -> dict: ...        # Ignition import shape per docs/API.md research
def tags_csv(cfg: Config) -> str: ...
def devices_json(cfg: Config) -> list[dict]: ...
def ignition_setup_py(cfg: Config, sim_host: str) -> str: ...
    # Jython: for each device, try system.device.addDevice(deviceType="ModbusTcp",
    #   deviceName=..., deviceProps={"hostname": sim_host, "port": str(port)})
    #   wrapped so an existing device is skipped, not fatal;
    # then system.tag.configure("[<provider>]StressSim", [folder dicts], "o")
def bundle_zip(cfg: Config, sim_host: str) -> bytes: ...
    # tags.json, tags.csv, devices.json, ignition_setup.py, README.txt (manual steps)
```

All exports derive ONLY from build_plan(cfg) — never from live server
state — so downloads work whether or not the simulator is running.

## Web + API (`modbus_stress/web.py`)

Stdlib `http.server` ThreadingHTTPServer (no external deps in v1).
Implements every endpoint in docs/API.md plus:
- `GET /` — dashboard HTML: config form (posts to API), Start/Stop/Restart
  buttons, live per-device stats table refreshed by JS polling
  /api/stats every 2 s, download links for all exports.
- Holds one `Simulator` instance; PUT /api/config while running restarts
  it with the new config. API errors: JSON `{"error": msg}`, 400 for
  validation, 404 unknown path, 405 wrong method.
- sim_host for exports: the request's Host header hostname, fallback
  "127.0.0.1" (query param `?sim_host=` overrides).

## App entry (`modbus_stress/__main__.py`, `modbus_stress/app.py`)

`python -m modbus_stress [--web-port 8080] [--devices N] [--tags T]
[--base-port 502] [--no-autostart]` — starts web server; simulator
autostarts unless --no-autostart. Runs the asyncio loop in a thread.

## Tests

`tests/` with stdlib `unittest`, runnable: `python -m unittest discover`.
Each chunk ships tests for its own module. No pytest dependency.
