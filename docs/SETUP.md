# Setup: stress-testing an Ignition gateway (no Designer)

The complete, verified procedure for pointing an Ignition 8.3 gateway at
the simulator and proving it polls. Written from a live run against the
Mac Mini container gateway (Ignition 8.3.10) on Dec 8, 2026 — every step
below either worked exactly as written or is marked with what goes wrong
when it doesn't.

**Architecture for this setup**

- Gateway is the Mini Docker container `ignition-gateway`, reachable at
  `http://100.95.109.54:8088` (**8088, not 9088**), OPC UA on port 62542
- Simulator runs **on the Mini host itself**, Modbus devices on ports
  502, 503, … — device hostname in Ignition is `host.docker.internal`
- Why not the VM: the gateway container cannot open TCP connections to
  the VM's tailnet IP (`100.72.192.16`) — the VM's tailnet stack refuses
  inbound service connections (verified: connection refused from the
  Mini). Run the simulator on the gateway's host, or on another machine
  the gateway can actually route to, and set the device hostname
  accordingly. The gateway connects *to* the simulator.

## Deployment: same box or a separate simulator host

The simulator is a standalone process and the gateway connects
*to* it, so it can run in two shapes. They measure different
things — pick deliberately, and state the topology with any
results you share (§10 has the comparison rules).

### Same box — simulator on the gateway's host

How the Dec 8 Mini numbers were produced: the simulator runs on
the gateway's own host (the Mini host, next to the container),
or on the same machine as a bare-metal Ignition install.

- **Device hostname:** `host.docker.internal` for a Docker
  gateway; `localhost` for a bare-metal install (§3).
- **What it measures:** gateway + driver only. Loopback traffic
  removes the network from the measurement — this is the pure
  IPC-vs-IPC shape.
- **The catch — the simulator shares the box.** It is light but
  not free: measured on the Mini at 250,000 tags it used ~370 MB
  RSS, plus CPU under load. On a small IPC that footprint
  competes with the gateway you're measuring — which is itself a
  good reason to prefer the separate host on constrained
  hardware.

### Separate host — simulator on its own machine

The simulator runs on a different computer and the gateway
reaches it over the real network — the plant-realistic shape,
and the practical one when one sim box serves several gateways
under test.

- **Simulator host requirements:** Python 3.10+, nothing else —
  the simulator is standard-library only, on any OS. Give it a
  stable IP or DNS name; the gateway holds one connection per
  device.
- **Network requirements:** inbound TCP on the device ports —
  the base port plus one per device (default **502–551 for 50
  devices**) — open through the simulator host's firewall to the
  gateway. Nothing else needs to reach the simulator except you:
  the dashboard/API port (18080 here) is for the operator.
- **Device hostname:** the simulator host's IP or name, entered
  in the Ignition device connections instead of
  `host.docker.internal` (§3 cross-references this choice).
- **Start command:** identical to §1, run on the sim host. The
  simulator binds all interfaces by default (`--host 0.0.0.0`);
  pass `--host <address>` to pin it to one interface.
- **What it measures:** gateway + driver + the real network
  path — NICs, switch, and wire included. On a healthy LAN that
  extra term is small: the heaviest load measured on Dec 8
  (~486,000 values/s) is only ~2–3k Modbus requests/s, **well
  under 50 Mbps on the wire**, and LAN latency is sub-millisecond
  against a 250 ms scan class. On gigabit the network is not the
  bottleneck — the gateway CPU is. If a run's simulator-latency
  figures climb anyway, you're measuring a wire problem, not the
  gateway.

### Which to choose

- **Same box** for a pure IPC-vs-IPC comparison, when the IPC
  has CPU/RAM headroom to spare for the simulator.
- **Separate host** when the IPC is small (don't let the
  simulator eat the machine under test), when you want the
  plant-realistic path, or when one simulator box should serve
  several gateways in turn.
- Either way: keep the topology fixed *within* a comparison,
  and state it with the results — same-host and separate-host
  numbers are not strictly interchangeable (§10).

---

## What tests you can run

Six test types, all driven from the same simulator and the same
benchmark measurement path. Setup (§0–§5) is shared; pick the test
that answers your question. Report formats for all of them are
explained in §10.

| Test | Section | Varies / holds | What it proves | Typical duration | What you get |
|---|---|---|---|---|---|
| **Benchmark** | §6 | Holds one fixed profile (devices × tags × tag-group rate) | How one known load performs on this gateway, right now | 1 minute (configurable) | Benchmark report: scorecard + verdict, gateway CPU/RSS/ping (§10) |
| **Capacity sweep — gate mode** | §7.1 | Varies enabled *devices* (whole-device steps); the full max tag tree stays resident | A quick capacity check / regression signal | Minutes; no restarts | Sweep report (mode: `gate`); numbers are engine-state-dependent — not citable |
| **Capacity sweep — prune mode** | §7.2 | Varies the tag count; the gateway tree is pruned to exactly each step | The gateway's true capacity knee — the citable, cross-PC number | ~30–60 min for the default ladder (exports/imports + a restart per descending step) | Sweep report (mode: `prune`) with the max-sustainable headline |
| **Knee refinement** | §7.4 | Bisects the sweep's pass/fail bracket (part of a sweep, either mode) | Where the knee *is*, to within the tolerance (default ≤5,000 tags) | Up to 4 extra steps (configurable) | Refined steps in the same sweep report; headline names the final bracket |
| **Endurance soak** | §9 | Holds one fixed configuration; varies nothing | That the gateway *stays* at a load for hours — drift, error growth, memory creep (leak hunt) | Hours (overnight is the point; any duration works) | Soak report: per-window series + drift analysis + verdict |
| **Fault injection** | §8 | Holds the load; breaks devices (latency / exception / drop / malformed / blackout) | How the driver and gateway degrade and recover when devices misbehave | As long as you leave the fault on | No report of its own — faults are snapshotted into any benchmark run during the fault (`faults` section + scorecard line) |

**Which one when.** First run on a new PC: a **benchmark** (§6) to
prove the chain, then a **prune sweep with refinement** (§7.2 +
§7.4) for the official capacity number. Regression check after a
gateway change: a **gate sweep** (§7.1) — fast, and a shift in its
numbers is a real signal even if the absolute values aren't
citable. Confidence before trusting a PC in production: an
**overnight soak** (§9) at the refined knee's passing step. Use
**fault injection** (§8) whenever the question is resilience
rather than speed.

## 0. Prerequisites — check these first

1. **The Modbus driver module must be installed on the gateway.**
   Trimmed gateways (SpeedLogix/LXI test gateways) may not have it.

   ```bash
   docker exec ignition-gateway ls /usr/local/bin/ignition/user-lib/modules/ | grep -i modbus
   ```

   No match = stop here. Without the module, device creation fails with
   `422 Extension point 'ModbusTcp' not found`, and tags import happily
   but never poll. Install it **through the API — dropping the `.modl`
   into `user-lib/modules/` does NOT register a module on 8.3**
   (verified: file drop + restart left the module unloaded):

   ```bash
   # a) the gateway must be able to write its own module registry, or
   #    the install evaporates on restart (this bit the Mini gateway —
   #    a Dec 5 backup restore left modules.json owned by 501:root):
   docker exec --user root ignition-gateway \
     chown ignition:ignition /usr/local/bin/ignition/data/modules.json

   # b) upload + install (authenticated, see §0.3):
   #    POST /data/api/v1/modules/upload?fileName=<file>.modl   (raw .modl body)
   #    POST /data/api/v1/modules/install?moduleId=com.inductiveautomation.opcua.drivers.modbus
   #    → verify the module id now appears in data/modules.json

   # c) restart the gateway and verify ACTIVE:
   docker restart ignition-gateway        # ~60 s back to RUNNING
   #    GET /modules/healthy  → Modbus Driver ACTIVE
   ```

   A restart needs the gateway owner's go-ahead first (on shared
   gateways, also confirm no other program's verify/test is running
   against it). Note the OpenAPI spec is dynamic: it only contains the
   Modbus schemas *after* the module is installed, so a spec fetched
   before install proves nothing about Modbus support.

2. **Trial time.** Check before any gateway writes:

   ```
   GET http://<gateway>:8088/data/api/v1/trial      (anonymous)
   ```

   You want `trialSecondsLeft` comfortably above your test length
   (> 6,000 s is a good gate). If it's low, wait for a reset. Never POST
   a trial reset as part of setup.

3. **API auth pattern (8.3).** Session login alone gets `403` on
   writes. Every POST needs:
   - the session cookies from the gateway's IdP login flow, and
   - a CSRF token: `GET /data/app/session` → field `csrfToken`, sent as
     header `X-CSRF-Token`.
   Run API calls from the gateway host against `localhost:8088`.

## 1. Start the simulator

On the gateway's host machine (the Mini, per the architecture
note) — or on the separate simulator host, if you chose that
deployment (see "Deployment" above). The command is the same:

```bash
cd ~/modbus-stress-ignition
/usr/local/bin/python3 -m modbus_stress --web-port 18080 \
    --devices 2 --tags 500 --base-port 502 --tag-group Stress_250ms
```

On the Mini, launch it detached with a proper daemonizer (a Python
double-fork works) — plain `nohup … &` over SSH is unreliable there,
and long SSH sessions drop after ~20 s, so keep remote commands short.

Verify:

```bash
curl http://127.0.0.1:18080/api/status     # "running": true, devices on 502/503
```

Start small (2 devices / 500 tags). Scale after the chain is proven.

## 2. Install the fast tag groups

Tag groups cannot be created via the 8.3 REST API or scripting — they
are filesystem resources. The simulator generates them:

```bash
curl -OJ http://127.0.0.1:18080/api/export/tag-groups.zip
unzip tag-groups.zip        # contains external/ignition/tag-group/default/Stress_*
```

Copy into the gateway container. **Mind the `/.`** — plain
`docker cp <dir> <container>:…/resources/` nests the directory by name
(wrong); copying `<dir>/.` copies the *contents*:

```bash
docker cp /tmp/tag-groups-external/. \
  ignition-gateway:/usr/local/bin/ignition/data/config/resources/external/
docker exec --user root ignition-gateway \
  chown -R ignition:ignition /usr/local/bin/ignition/data/config/resources/external
```

(The `chown` matters: `docker cp` files arrive root-owned and the
gateway runs as `ignition`. Plain `docker exec` also runs as
`ignition`, so cleanup of a botched copy needs `--user root`.)

Then trigger a config scan (authenticated, see §0.3):

```
POST /data/api/v1/scan/config     → 200
```

This creates `Stress_100ms`, `Stress_250ms`, `Stress_500ms` under the
`default` provider. There is no API route to read tag groups back —
proof is indirect: a tag import naming the group succeeds (§4), and
tags then update at the group rate.

## 3. Create the device connections

One Modbus TCP device per simulator port. Preferred route, the
resources API (authenticated, see §0.3):

```
POST /data/api/v1/resources/com.inductiveautomation.opcua/device
```

```json
[{
  "name": "Stress01", "collection": "core", "enabled": true,
  "config": {
    "profile": {"type": "ModbusTcp"},
    "settings": {"connectivity": {"hostname": "host.docker.internal", "port": 502}}
  }
}, {
  "name": "Stress02", "collection": "core", "enabled": true,
  "config": {
    "profile": {"type": "ModbusTcp"},
    "settings": {"connectivity": {"hostname": "host.docker.internal", "port": 503}}
  }
}]
```

`hostname` = how the gateway reaches the simulator, `port` = 502 +
device index. The `hostname` value follows the deployment you
chose (see "Deployment: same box or a separate simulator host"
above): `host.docker.internal` (Docker) or `localhost` (bare
metal) when the simulator shares the gateway's box — as in the
examples above — or the simulator host's IP/name when it runs on
its own machine. A `422` mentioning `ModbusTcp` means
prerequisite §0.1 failed — the module isn't installed.

> **Warning — the resources route needs the COMPLETE settings tree.**
> The minimal payload above is the right *shape*, but this driver's
> `validate()` null-checks every settings section: a connectivity-only
> config fails with `Error deserializing resource … requestOptimization
> is null` and the device silently never instantiates. Before creating,
> fetch the authenticated `GET /openapi.json` (post-install it contains
> the Modbus schema) and fill in all six sections — `connectivity`,
> `requestOptimization`, `readRequests`, `writeRequests`, `advanced`,
> `stringHandling` — with the documented defaults, then create/update
> with `PUT /data/api/v1/resources/com.inductiveautomation.opcua/device`
> using each resource's current `signature` (from
> `GET /data/api/v1/resources/find/com.inductiveautomation.opcua/device/<name>`).
> The `system.device.addDevice` scripting route (§ fallback in the
> bundle's setup script) does not have this problem — it fills defaults
> itself.

**Fallback (no API):** write the same `config` object as `config.json`
plus a `resource.json`
(`{"scope":"A","version":1,"restricted":false,"overridable":true,"files":["config.json"],"attributes":{"enabled":true}}`)
into `data/config/resources/core/com.inductiveautomation.opcua/device/<DeviceName>/`
via `docker cp …/.` + `chown`, then `POST /data/api/v1/scan/config`.

## 4. Import the tags

```bash
curl http://127.0.0.1:18080/api/export/tags.json -o tags.json
```

```
POST /data/api/v1/tags/import?provider=default&type=json&collisionPolicy=Overwrite&path=StressSim
Body: the tags.json file, raw
```

Success looks like `{"successCount":502,"failureCount":0}` — 500 tags
plus the 2 device folders. The `path=StressSim` parameter roots
everything under `[default]StressSim/<DeviceName>/…`; omit it and the
device folders land at the provider root. Every imported tag carries
`tagGroup: Stress_250ms` (or whichever group the simulator is
configured with).

## 5. Verify it's actually polling

Devices alone don't poll — the imported tags drive the reads. Check
from the simulator side (the ground truth):

```bash
curl http://127.0.0.1:18080/api/stats
```

Requests should be climbing on every device. **Zero requests = the
tags aren't polling** — work the list: module installed *and ACTIVE*
(§0.1)? devices enabled and hostname/port right (§3)? device config
complete (the `requestOptimization` warning in §3)? tags imported
under a provider that exists (§4)? trial still alive (§0.2)?
One more trick, needed on the Mini run: if devices show **connected
but no traffic**, re-import a handful of the tags (same endpoint,
`collisionPolicy=Overwrite`, same `path`) — that re-triggers
tag/scan-class initialization and polling starts.

For gateway logs, use the API (`GET /data/api/v1/logs`) — do not grep
`wrapper.log` inside the container; full-log greps hang for minutes on
the volume mount.

Optional, external OPC UA reads of device nodes
(`ns=1;s=[Stress01]HR1`, …) require a client certificate the gateway
trusts — its OPC UA server rejects the None security policy and
untrusted certs (`BadSecurityChecksFailed`). Either trust your client
cert in the gateway's OPC UA security settings first, or skip OPC UA
and verify with sim stats + a tag export. If you do use a Python OPC UA
client, run it on the VM through an SSH forward
(`ssh -L 62542:localhost:62542 mac-mini`) — don't pip-install it on the
Mini; its crypto dependency won't build there.

## 6. Run a benchmark (apples-to-apples)

With polling verified, measure a fixed profile (run on the simulator
host):

```bash
python3 -m modbus_stress.benchmark --sim http://127.0.0.1:18080 \
  --duration 60 --label "mini-gateway-first-run" \
  --gateway-label "Mac Mini container gateway" \
  --gateway-version "8.3.10" --gateway-host "100.95.109.54" \
  --gateway-url http://127.0.0.1:8088 \
  --out reports/
```

This resets the simulator's counters, waits the duration, and saves a
JSON + Markdown report pair. The Markdown leads with a **Scorecard**
(values read/s, poll efficiency with the effective per-tag update
interval, worst 5 s window, tag coverage %, errors, gateway CPU /
memory peaks, gateway ping p95) and a one-line verdict, followed by
the detail: requests/sec, error rate, latency avg/p95/max, per-device
spread, the full profile and both hosts' specs. Tag coverage proves
every tag was actually polled — a tag only counts when all of its
registers were read at least once in the window.

`--gateway-url` also turns on **gateway performance sampling** for
the run (report section `gateway_performance`): the gateway's
StatusPing latency and trial clock, plus same-host CPU/RSS of the
gateway's Java process. Two deployment shapes:

- **Bare metal (industrial PCs):** run the benchmark **on the
  gateway machine itself**. Process sampling then covers the
  gateway's CPU/RSS (`--gateway-process` command-line match, default
  `ignition`, or `--gateway-pid` for an exact pid) — this is the
  primary CPU/memory source, because Ignition 8.3 exposes no
  CPU/heap counters over its REST API (checked thoroughly on
  8.3.10). The Ignition-native signals (StatusPing, trial, gwinfo
  version) work the same everywhere.
- **This Mini setup:** the benchmark runs on the Mini host with
  `--gateway-url http://127.0.0.1:8088`; the native signals
  populate, and the process fields stay null — the container's Java
  process is not visible from the Mini host, and the sampler
  degrades to nulls rather than erroring.

Starting the simulator itself with `--gateway-url
http://127.0.0.1:8088` likewise adds a live Gateway card to its
dashboard (backed by `GET /api/gateway`).

Reports also capture the gateway's **configuration** (`gateway_config`):
Ignition/Java versions from gwinfo, and the JVM heap — parsed from
the running process's `-Xmx`/`-Xms` when the process is visible
(bare metal), or from the gateway's `ignition.conf` when you pass
`--gateway-conf <path>`. On Ignition 8.3 that file lives at
`<install>/data/ignition.conf` and sets the heap via the Tanuki
wrapper properties `wrapper.java.initmemory` /
`wrapper.java.maxmemory` (plain MB numbers — the Mini gateway runs
256 / 12288); explicit `-Xmx`/`-Xms` in `wrapper.java.additional.*`
override them. The report records which source the heap came from
and leaves it blank when neither is available.

Compare two PCs by running the **same profile** on each and diffing
the reports:

```bash
python3 -m modbus_stress.benchmark --compare reports/A.json reports/B.json
```

It prints a side-by-side table and warns loudly if the profiles
differ — different tag counts, groups, or durations are not
apples-to-apples.

## 7. Capacity sweep (find the knee automatically)

A single benchmark tells you how one profile performed. The sweep
finds the gateway's **capacity knee**: it steps the tag count upward
at a fixed tag-group rate, measures with the same benchmark path as
§6, and reports the **max sustainable values/sec** — the highest
throughput among steps that held at/above the efficiency threshold
(default 95%).

The sweep has **two modes** (Erik's call, 2026-12-08 — keep both):

- **`gate` (default) — quick checks.** The max tag tree is imported
  once and the simulator runs the max configuration for the whole
  sweep; each step just enables the devices it needs and disables
  the rest. Fast (minutes, no restarts), but low-step numbers read
  pessimistically — the gateway still books every idle tag config
  (measured 2026-12-08: ~20 efficiency points low at the small
  steps; the distortion shrinks as steps climb and is zero at the
  max step). The size of the distortion depends on the gateway's
  *engine* history, not just its config: tag imports do not change
  what a running gateway executes until it restarts (see prune
  below), so if the resident tree was never live in the engine —
  e.g. gate runs right after a prune left the extra tags disabled
  and a repair import re-enabled them on paper only — the idle
  load is absent and gate numbers can match prune numbers. Treat
  gate readings as engine-state-dependent: fine for a quick check,
  not a citable capacity figure.
- **`prune` — official numbers.** Each step prunes the gateway's
  tag tree to exactly that step's tags, so the gateway under test
  is a true N-tag gateway. This is the mode for cross-PC
  comparisons — with knee refinement (§7.4) it produced the
  current reference headline on the Mini gateway: 479,855
  values/s at 93,750 tags (§10). It is slower:
  per-step exports/imports, and a gateway restart whenever a prune
  disabled tags (see below).

> **Reports from different modes are not directly comparable.**
> A gate-mode step and a prune-mode step at the same tag total
> measure different gateway states (full tree resident vs pruned
> tree). Every sweep report records its mode in the profile, in
> every step row, and at the top of the Markdown — compare like
> with like.

```bash
export GATEWAY_COOKIE='…'        # session cookie from the §0.3 login
export GATEWAY_CSRF_TOKEN='…'

# gate mode (default)
python3 -m modbus_stress.sweep --sim http://127.0.0.1:18080 \
  --gateway-url http://127.0.0.1:8088 \
  --steps 10000,25000,50000,100000,250000 --devices 50 \
  --tag-group Stress_250ms --label "mini-gateway" --out reports/

# prune mode (needs the gateway restart command — see below)
python3 -m modbus_stress.sweep --sim http://127.0.0.1:18080 \
  --gateway-url http://127.0.0.1:8088 --mode prune \
  --steps 10000,25000,50000,100000,250000 --devices 50 \
  --tag-group Stress_250ms --label "mini-gateway" --out reports/ \
  --gateway-restart-cmd "docker restart ignition-gateway"
```

Run `--dry-plan` first: it prints the mode, the steps, the setup
and per-step actions and the stop rule, and touches nothing. For
prune it also says whether a restart command is configured (never
the command itself) and the prune-repair settings (settle +
repair budget, §7.2). Knee refinement (§7.4) is on by default —
pass `--no-refine` for a ladder-only sweep.

Shared by both modes:

- **Auth check + trial guard** — both env vars must be present,
  and the anonymous trial read must show at least settle +
  measure + 120 s left. Both run *before* anything is changed,
  and the trial guard re-runs before every step. Credentials come
  from the environment only, never the command line.
- **Devices** — each needed Stress device is fetched via the
  resources find route. Missing ones are created by **cloning an
  existing Stress device's complete settings tree** (§3's warning
  applies: partial trees are rejected) with only the port adapted.
  If no Stress device exists to clone, the sweep aborts with that
  message — create one device by hand first. Devices beyond the
  count are **disabled, not deleted**; devices within count are
  enabled.
- **Stats reset, scan + settle + measure** — the sim's counters
  are reset (`POST /api/stats/reset`) only once the step's gateway
  state is final, so the settle checks see only clean
  steady-state traffic. Then config scan, the settle wait, a
  check that the sim actually sees requests climbing (zero
  traffic fails the step), and a normal benchmark measurement.
  The settle check also **gates on errors**: any Modbus exception
  responses during settle fail the step with a "tag/register
  mismatch suspected" reason — a clean step has zero.
- **Stop rule:** steps run while efficiency ≥ threshold. After
  the first step below it, exactly one more step runs to confirm
  the knee, then the sweep stops. If the first step is already
  below, the second still runs, and the headline reports that the
  knee is below the smallest step. If every step passes, the
  headline says the knee was not reached — add bigger steps.
  When the ladder leaves a pass/fail bracket, knee refinement
  (§7.4) then bisects inside it automatically.
- **Output:** `sweep-<timestamp>-<label>.json` + `.md` in `--out`
  (the Markdown leads with the headline, the mode line and the
  step table). Sweep files are a different shape from benchmark
  reports and are **not** uploaded to the dashboard's report
  store — but leaving them in `reports/` is safe: the reports
  listing shows them with empty metrics instead of erroring.

### 7.1 Gate mode — device gating

The sweep is defined by a *maximum configuration*: the largest
step's tag total spread evenly across the device count (250,000
tags over 50 devices = 5,000 tags per device). The gateway's tag
tree is built **once**, at that max plan, and the simulator runs
the max configuration for the whole sweep. Each step then simply
enables the devices it needs and disables the rest — a 10,000-tag
step enables the first 2 devices, 25,000 enables 5, and so on.
Steps are therefore **whole devices**: the largest step must
divide evenly across the device count, and every step must be a
multiple of the per-device tag count. An un-gateable ladder fails
at plan time (CLI, `--dry-plan` and dashboard alike) naming the
offending step and the granularity.

Why gating works at all: device enable/disable through the
resources API takes effect **live** — verified 2026-12-08, when
the seven bench devices were disabled and their reconnect storms
stopped immediately, no restart. Tag-level disabling by import
does not (that's prune mode's restart problem, §7.2).

One-time setup (before step 1, and only when needed):

- **Simulator** — `PUT /api/config` with the **max** tag total,
  once; the sweep waits for the max plan to be running. The sim
  does not change per step afterwards.
- **Tag tree check + repair** — the tree under `StressSim` is
  read via `GET /data/api/v1/tags/export` (recursive). If the
  total and enabled counts are both exactly the max total, the
  tree already matches and nothing is imported. Otherwise the
  full max plan is imported in per-device chunks (an `Overwrite`
  import re-enables tags a previous configuration disabled) and
  the tree is exported again: the enabled count must now equal
  the max total, or the sweep aborts loudly with both counts.
  (The 8.3 tags API surface is **export/import only** — exactly
  two routes — verified against the gateway's authenticated
  OpenAPI spec on 2026-12-08. There is no tag delete route and
  no tag browse route on 8.3.10.)

Per step, the sweep GETs each Stress device's current resource
and, when `enabled` differs from the step's need, PUTs the **full
resource back with only `enabled` flipped** — complete settings
tree, current signature and every other field preserved. It then
re-reads every device and verifies the enabled set is exactly the
step's first-K devices; a mismatch fails the step before anything
is measured. The benchmark report the sim builds describes its
(max) configuration, so the sweep **rescopes it to the step's
enabled subset** before recording it: demand, efficiency,
effective interval and tag coverage are all computed against the
step's tag total, not the max. (The traffic figures themselves
need no adjustment — disabled devices receive no connections, so
only the enabled subset generated them.)

**Leave-state (gate):** the simulator stays at the max
configuration and the gateway stays gated at the last executed
step, still polling. To go back to a small profile, re-run §1–§4
by hand or start a one-step sweep.

### 7.2 Prune mode — true N-tag gateway

Each step fully re-does the §1–§5 setup at that step's tag total,
in an order chosen so the gateway never polls a tag set the sim
isn't serving:

1. **Prune FIRST — "export, diff, disable".** The step's plan is
   built locally (only the sim's reported settings are read; the
   sim keeps running its previous configuration, so there is
   never a window where the gateway polls the old tag set against
   a smaller sim). The gateway's current tree is read via
   `GET /data/api/v1/tags/export` (recursive), every *enabled*
   tag that isn't in the step's plan is diffed out, and those
   tags are re-imported with their exported configs plus
   `enabled=false`. This matters: `Overwrite` imports never
   remove tags, so stepping down from a larger configuration
   otherwise leaves stale tags polling registers the sim no
   longer has — the first live sweep run hit exactly this
   (~240k stale tags, ~5,000 exception responses/sec, garbage
   measurements). Tags already disabled are left alone; a later
   step whose plan includes them re-enables them via its normal
   import. Why disable instead of delete: the export/import-only
   API surface (§7.1). Each export of a huge tree is a large
   payload; at a handful of exports per step that's acceptable.
2. **Devices** — as in the shared list above, sized to the step.
3. **Sim reconfigure + tag import + verify.** `PUT /api/config`
   with the step's tag total; the sweep waits for the new plan to
   be running. Then the per-device tag import exactly as in §4,
   with success/failure counts verified per chunk. Finally the
   tree is exported again and the **enabled** tag count under
   `StressSim` must equal the step's tag total, or the step fails
   with both counts.
4. **Gateway restart — only when the prune disabled tags.**
   Disabling by import updates the gateway's config store (the
   verify export in step 3 proves it: exactly the step's tags
   enabled), but it does **not** stop the running gateway from
   polling tags that were already executing. Observed live on
   Ignition 8.3.10 (2026-12-08): after a config-perfect prune
   (10,000 enabled / 240,000 disabled), the gateway kept polling
   the disabled tags at ~600 error req/s (a 75–95% error rate)
   indefinitely — until the gateway was restarted, after which
   the identical config polled with **zero** errors. So when the
   prune disabled >0 tags, the sweep runs the restart command
   (`--gateway-restart-cmd`, the `GATEWAY_RESTART_CMD` env var,
   or the dashboard field — the shell command that restarts the
   gateway on the host running the sweep; the example above is
   the Mini's Docker gateway, on bare metal use the service
   command, e.g. `systemctl restart ignition`) and polls
   `GET /StatusPing` until it reports `RUNNING` (240 s timeout;
   a failed command or a gateway that never comes back fails the
   step). If no restart command is configured, the step fails
   loudly at this point rather than measuring a contaminated tag
   set. When the prune disabled nothing there is nothing stale
   executing and no restart happens — so an ascending ladder
   restarts **at most once**, at its first step, and only when
   starting from a larger standing configuration. Before the
   restart command runs, the step waits the **prune settle**
   (`--prune-settle-seconds`, default 30 s) after the disable
   import, so the config write has time to land before the
   restart boundary (see below). After a restart, the step
   re-verifies the enabled count via a fresh export before
   measuring (post-restart verification + repair, below).
5. **Stats reset, scan + settle + measure** — as in the shared
   list above; the reset happens *after* any restart.

**Post-restart connection resets are expected — and retried.**
A gateway coming back from the restart resets connections while
it boots, and the error that surfaces is usually
`RemoteDisconnected` / `ConnectionResetError` (not a URLError).
The readiness poll retries those inside its 240 s window, the
trial-guard check and the scan trigger get a short bounded
retry, and any transport failure that still escapes a step is
recorded as that step's failure with the transport problem
named — a sweep never dies with a bare "Connection reset by
peer" and no step rows. (The first prune smoke run did exactly
that, after an otherwise perfect prune + restart; chunk N fixed
it.)

**A restart can also cost the sweep its session — re-auth.**
The readiness poll is anonymous, so it can pass while the
session behind the sweep's authenticated calls is already
dead: observed live (2026-12-08, a prune sweep with knee
refinement) — the step pruned, imported and verified cleanly,
the restart fired, readiness passed, and the next authenticated
call (`POST /data/api/v1/scan/config`) came back **HTTP 401**:
the cookie + CSRF the sweep was holding did not survive the
restart. Like the polling behaviour above, this is
intermittent — the identical flow succeeded twice earlier the
same day — so the sweep recovers instead of relying on luck.
When a **re-auth command** and an **auth file** are configured,
the sweep's gateway client handles any 401 centrally (every
call, both modes): it runs the command once — your re-login,
which must rewrite the auth file — reloads the credentials
from the file, and retries the failed call once. A second 401
fails the call as before; with no re-auth configured, a 401
fails as before. A re-auth command that exits non-zero aborts
the sweep naming the re-auth failure. Configuration:

- `--gateway-reauth-cmd "<cmd>"` (CLI) / `GATEWAY_REAUTH_CMD`
  (env — the dashboard uses this) / `gateway_reauth_cmd`
  (dashboard start body).
- `--gateway-auth-file <path>` (CLI) / `GATEWAY_AUTH_FILE`
  (env) / `gateway_auth_file` (dashboard start body).
- **Auth file contract:** exactly two lines — line 1 the
  Cookie header value, line 2 the CSRF token. The sweep reads
  it only after a 401, right after running the command.
  Credentials are never logged or recorded; reports and the
  dashboard snapshot carry only `gateway_reauth_configured`
  (true/false).

The Mini's arrangement is the worked example: the re-auth
command is a small script on the Mini that re-runs the §0.3
login helper (`mini_login.sh`, the form IdP flow) and then
rewrites the auth file from the fresh cookie jar plus the
`csrfToken` of a `GET /data/app/session` read. The simulator
server is launched with `GATEWAY_REAUTH_CMD` and
`GATEWAY_AUTH_FILE` in its environment, so dashboard-driven
sweeps recover the same way CLI ones do.

**Post-restart verification + repair.** The pre-restart verify (step 3)
proves the config *store* held the prune's disables. The same
live run showed why that is not enough: a later export found
the restarted gateway's tree **fully enabled again** — the
config the restarted gateway loaded did not reflect the
just-verified disable import (intermittent, like the session
loss). So a prune step that restarted now **re-exports the
tree after readiness and verifies the enabled count equals
the step plan** before the stats reset / scan / settle. A
mismatch fails the step with `post-restart config mismatch:
expected N enabled tags, found M — the prune's disable import
did not survive the gateway restart`, and nothing is measured.
The check runs only when a restart happened (a prune that
disabled nothing has nothing to lose across a restart it
didn't take). Relatedly, when a prune step fails from the
import phase onward — after the simulator was reconfigured —
the report's leave-state names both configurations (the sim's
tag total and the step's expected enabled total) and warns
that sim and gateway may be misaligned: that Dec 8 run left
the gateway polling 250k tags against a 50k sim, error-
storming until a human realigned them.

The same failure was **reproduced a second time** later on
Dec 8, on the hardened (re-auth armed) sweep — pre-restart
verify clean, restart, re-auth working, post-restart export
fully enabled again. The mechanism is still **unproven** (the
working theory is a config write lost or overwritten across
the restart boundary when the restart follows the import too
closely), so instead of depending on the theory the step now
heals itself:

- **Prune settle** — after a disable import, the step waits
  `--prune-settle-seconds` (default 30 s, range 0–600) before
  the restart command runs, so the config write has time to
  land. The wait applies to the initial restart and to every
  repair restart below, and is logged; with 0 the restart
  runs at once. No wait happens when nothing was disabled
  (there is no restart then at all).
- **Verify-and-repair loop** — when the post-restart check
  still finds a mismatch, the step repairs in a bounded loop
  (`--prune-repair-rounds`, default 2, range 0–5): too many
  enabled tags means re-export, re-diff and re-disable the
  stale ones; too few means re-import the step's plan
  (re-enabling what the restart lost) — then settle, restart,
  and re-verify. A repair round that changes nothing fails the
  step at once instead of burning restarts; a budget spent
  with the tree still mismatched fails the step with the same
  mismatch message plus the repair history (rounds attempted,
  enabled counts seen after each restart). With 0 rounds the
  loop is exactly the verify-once behaviour above. A step
  that measured after repairs carries `prune_repairs` (the
  rounds used) on its row and a ‡ mark in the Markdown
  report; the profile records `prune_settle_seconds` and
  `prune_repair_rounds`. The dashboard start body takes both
  fields (`prune_settle_seconds`, `prune_repair_rounds`); the
  dashboard card itself has no fields for them and uses the
  defaults unless an API caller overrides them.

Prune steps have **no granularity restriction**: any step totals
work, gateable or not.

**Leave-state (prune):** the gateway is left at the last executed
step's configuration, still polling.

### 7.3 From the dashboard instead

The simulator's web UI has a **Capacity sweep** card with the
same fields (steps, devices, tag group, threshold, step duration,
settle, label, gateway URL), a **Mode** select — *Gate — quick
check* / *Prune — official numbers* — Start/Stop buttons, and a
live step table that fills in as steps complete. Things to know:

- The credentials rule is identical, but the environment that
  matters is the **simulator server process's**: launch the
  simulator with `GATEWAY_COOKIE` / `GATEWAY_CSRF_TOKEN` exported
  (the §0.3 session), or the card shows "Gateway auth not
  configured" and Start stays disabled. Credentials are never
  typed into the page.
- The gateway URL defaults to the server's `--gateway-url` when
  it has one; the card's Gateway URL field overrides it. The
  finished sweep's report files land in the server's reports
  directory and show up in the dashboard's Reports list, exactly
  like CLI sweep files.
- The **Gateway restart command** field appears only when the
  mode is Prune. Following the same never-echo rule as the
  credentials, a configured value (from the field, the server's
  `GATEWAY_RESTART_CMD`, or a previous run) is never written back
  into the page — the field only shows a "configured — leave
  blank to keep it" placeholder. The status snapshot reports
  `gateway_restart_cmd_configured` (true/false), never the
  command.
- **Gateway re-auth** (§7.2) is env-driven on the dashboard:
  launch the server with `GATEWAY_REAUTH_CMD` +
  `GATEWAY_AUTH_FILE` set and prune sweeps recover from a
  session lost to a restart on their own. The snapshot reports
  `gateway_reauth_configured` (true/false — both halves of the
  pair present, from the env or a start body), and the Prune
  hint text under the restart-command field says which state
  the server is in. There is no page field for the pair; the
  start body fields `gateway_reauth_cmd` /
  `gateway_auth_file` exist for API callers.
- The status snapshot's config records the mode plus the mode's
  own fields: gate runs record `max_total` (the largest step)
  and `per_device_tags` (the whole-device granularity every step
  must be a multiple of — an un-gateable ladder is rejected with
  a 400 before anything starts); prune runs record `max_total`
  with `per_device_tags: null`, and any step totals are accepted,
  plus the prune-repair knobs `prune_settle_seconds` and
  `prune_repair_rounds` (§7.2).
- The card also has the knee-refinement controls (§7.4): a
  **Refine the knee** checkbox (checked by default) and a
  tolerance input. In the live step table, refinement rows are
  marked "(refine)" and the table is displayed sorted by tag
  total, even though the report keeps steps in execution order.

### 7.4 Knee refinement — bisect the bracket

The ladder only *brackets* the knee: it tells you the gateway
held at 50,000 tags and failed at 100,000, but the true knee is
anywhere in that 50,000-tag gap. With refinement on (the
default), the sweep keeps going after the ladder finishes and
bisects inside the bracket until the knee is pinned down.

**When it runs.** After the main ladder finishes — including
its confirmation step — the sweep looks at the measured steps
and finds the bracket: the highest passing step P and the lowest
failing step F, with F > P. Two cases:

- **Some step passed:** the bracket is (P, F) as above.
- **Every step failed:** the bracket is (0, smallest step). Zero
  tags trivially "passes", so P starts at 0 with no measurement
  and refinement bisects downward from the smallest step.

If every step passed, the knee was not reached and there is no
bracket — no refinement runs.

**The loop.** Each refinement step measures the midpoint of
(P, F) through exactly the same per-step machinery as a ladder
step (same mode runner, zero-error gate, trial guard, stop
hook). A midpoint at or above the efficiency threshold becomes
the new P; below it, the new F. The loop stops when
F − P ≤ the tolerance, or when the refinement-step budget is
spent, whichever comes first.

**Mode rounding.** In **prune** mode the midpoint is the plain
integer midpoint of (P, F); if it equals P or F the bracket
cannot narrow and refinement stops. In **gate** mode a step
must be a whole number of devices, so the midpoint is computed
in *device counts* — the integer midpoint of (devices at P,
devices at F) — and converted back to tags; if that device
count equals either end's, the bracket is one device wide and
refinement stops. (On the default ladder over 50 devices:
10 devices pass, 20 fail → 15 devices = 75,000 tags, then 12 or
17 devices, and so on.)

**The knobs.**

| Setting | CLI | Dashboard / API body | Default |
|---|---|---|---|
| on/off | `--refine` / `--no-refine` | `refine` | on |
| tolerance (tags) | `--refine-tolerance` | `refine_tolerance_tags` | 5000 |
| extra-step budget | `--refine-max-steps` | `refine_max_steps` | 4 |

Tolerance 0 means "refine until the bracket is adjacent (or
the budget runs out)". The budget is capped at 10. Invalid
values (negative tolerance, budget outside 0–10) fail loudly at
plan time on the CLI and with a 400 from the dashboard API —
before anything starts. All three are recorded in the sweep's
profile/config snapshot.

**Recording.** Refinement step rows carry `refined: true`
(ladder rows don't) and stay in the report's `steps` array in
execution order — they ran last. The headline recomputes over
*all* measured steps, and when refinement ran the statement
names the final bracket, e.g. "max sustainable throughput is X
values/s at P tags; knee refined to between P and F tags (W
apart)". In the Markdown report, refined rows are marked with a
† and explained in a footnote.

**The Mini example.** The first Dec 8, 2026 prune ladder on the
Mini bracketed the knee at 50,000–100,000 tags (99.83% at 50k,
85.63% at 100k) and stopped there — a 50,000-tag shrug. The
refined re-run later that day bisected for real: 75,000 tags at
100.01%, 87,500 at 97.37%, 93,750 at 95.93%, 96,875 at 92.12% —
ending with the knee bracketed to 93,750–96,875 (3,125 apart,
inside the 5,000 tolerance) and the headline at 479,855
values/s. Full numbers in §10.


## 8. Fault injection (make a device misbehave)

Everything so far polls *healthy* devices. Fault injection breaks
them on purpose, so you can watch how the Ignition gateway and the
Modbus driver degrade and recover: device diagnostics, tag quality,
reconnect behaviour, error counters. Faults are runtime state —
set them while a benchmark runs, clear them when you're done;
they are never saved into the config. Full schema:
docs/API.md §Fault injection.

Two ways to drive it:

- **Dashboard** — the **Fault injection** card. Pick the device
  (or *All devices*), pick the fault type, set its parameters,
  and flip the toggle switch on. Flip it off to clear. The switch
  always shows the server's real state (it re-reads it every
  refresh), and the card lists every active fault with its own
  switch for clearing just that scope.
- **API** — `POST /api/faults` with
  `{"device": "Stress07", "fault": {…}}`; `"fault": null` clears.

Three recipes (start a benchmark first, §6, so the run's report
records the fault in its `faults` snapshot and scorecard):

**Device reboot** — one device vanishes mid-run and comes back;
watch the driver reconnect and the device's tags go bad, then good:

```bash
curl -X POST localhost:18080/api/faults -H 'Content-Type: application/json' \
  -d '{"device": "Stress07", "fault": {"type": "drop", "percent": 100}}'
# …watch the gateway's device status for Stress07…
curl -X POST localhost:18080/api/faults -H 'Content-Type: application/json' \
  -d '{"device": "Stress07", "fault": null}'
```

(For an unattended version use `blackout` with `duration_s`
instead of `drop`: the device is dead for exactly that long, then
recovers on its own.)

**Slow device** — a few devices answer 300 ms late; watch poll
efficiency sag and the gateway's StatusPing latency climb while
the healthy devices keep up:

```bash
curl -X POST localhost:18080/api/faults -H 'Content-Type: application/json' \
  -d '{"device": "Stress03", "fault": {"type": "latency", "delay_ms": 300, "jitter_ms": 50}}'
curl -X POST localhost:18080/api/faults -H 'Content-Type: application/json' \
  -d '{"device": "Stress04", "fault": {"type": "latency", "delay_ms": 300, "jitter_ms": 50}}'
```

**Exception storm** — one device answers every request with a
Modbus exception; watch the gateway's error handling and whether
the error load spills onto the healthy devices:

```bash
curl -X POST localhost:18080/api/faults -H 'Content-Type: application/json' \
  -d '{"device": "Stress05", "fault": {"type": "exception", "exception_code": 4, "percent": 100}}'
```

Clear every fault with one call per scope, or check what's live
first: `GET /api/faults`. Per-device stats count the damage as
`faults_injected` (`GET /api/stats`).

## 9. Endurance soak (hold a load and watch for drift)

The sweep (§7) varies the load to find the gateway's ceiling. A
soak does the opposite: it holds **one fixed configuration** —
the devices and tags already set up, at their normal tag-group
rate — for a long time (hours, overnight) and watches for drift:
throughput decay, error growth, gateway memory creep. It is a
leak hunt and a stability check, not a capacity measurement.

Because it only ever *reads* (simulator stats windows + gateway
samples), a soak **changes nothing**: it does not reconfigure the
simulator, create or prune tags, flip device enable flags, or
restart anything. The configuration it soaks is whatever the
simulator is currently configured with — set the bench up first
(§3–§5), at the load you want to hold, then start the soak and
leave everything alone.

Two ways to run one:

- **Dashboard** — the **Endurance soak** card: duration in
  minutes, sample (window) length in seconds, a label, and
  optionally the gateway URL (so StatusPing latency + process
  samples ride along in the report). Start/Stop; the card shows
  elapsed time, windows so far, the latest window's values/s and
  efficiency, the drift estimate once ≥3 windows exist, and the
  verdict when the run ends. No gateway login is needed — the
  soak never writes to the gateway.
- **CLI** — on the simulator host (or anywhere that can reach
  it):

```bash
python -m modbus_stress.soak --duration 8h --sample 60 \
    --label overnight --sim-url http://127.0.0.1:18080 \
    --gateway-url http://127.0.0.1:8088 --out reports
```

`--duration` accepts `90s`, `30m`, `2h`, `1.5h` or plain seconds;
`--dry-plan` prints the plan (window count + the configuration it
will use, read from the simulator's status) without running.

How it works: each window, the soak resets the simulator's stats,
waits one sample interval, then records the window — values/s,
poll efficiency, requests, errors, simulator latency p95 — plus a
gateway sample (StatusPing latency; process CPU/RSS when the
sampler can see the gateway process — on a container gateway like
the Mini's, RSS is not visible from the host and reads null). If
the **first** window shows zero requests, the soak aborts: the
gateway is not polling this configuration, so there is nothing to
hold (set up §3–§5 first). A later all-zero window is recorded as
a *dead window*, not an abort — a mid-run outage is exactly the
kind of thing a soak exists to catch.

When the run ends (or is stopped — the report is still written,
marked `stopped`), the soak saves
`soak-<timestamp>-<label>.json` / `.md` into the reports
directory, listed in the dashboard's Reports section alongside
benchmark and sweep reports. The summary carries the drift
analysis:

- **Throughput drift** — least-squares slope of values/s against
  time (as %/hour) and the first-third vs last-third mean change
  across the run.
- **Memory** — gateway RSS slope in MB/hour, when RSS samples
  exist.
- **Errors** — total errors, how many windows contained any, and
  the dead-window count.

The one-line **verdict** (strongest signal wins, numbers stated):

- `Stable` — drift within ±5% across the run, no significant
  memory growth, errors in at most a stray window.
- `Degrading throughput` — throughput drift ≤ −5% across the run.
- `Gateway memory growing — possible leak` — RSS slope > 50
  MB/hour.
- `Error-prone` — errors in more than 25% of windows, or any dead
  window after the first.

If the gateway's process memory was not visible (container
gateways), the verdict says so explicitly — a "Stable" then means
stable *throughput*, with memory growth unjudged.

**Suggested Mini run:** after a prune sweep with knee refinement
(§7.4) names the knee, set the bench to the refined *passing*
step (the largest tag count that still held ≥95% efficiency),
leave it polling, and soak it overnight — `--duration 8h
--sample 60`. A gateway that holds its knee for eight hours with
a flat RSS slope is a very different claim from one that merely
touched it for 30 seconds.

## 10. The reports

Every test writes a report, and every report is a **pair of files**
in the simulator's reports directory (`./reports` by default,
`--reports-dir` on the app CLI): a `.json` (the data) and a `.md`
(the same content rendered for humans). The dashboard's **Reports**
card lists everything in that directory — view the Markdown, open
the JSON, or delete a report (per-row **Delete** button; it removes
both files). Schemas live in docs/API.md; this section is about
*reading* them.

### The four kinds

| Kind | `kind` field | Written by | File name |
|---|---|---|---|
| Benchmark | *(none — the original shape; it has `report_version` instead)* | §6 benchmark CLI (and `GET /api/report` on a running simulator) | `<timestamp>-<label>.json` / `.md` |
| Capacity sweep | `capacity-sweep` | §7 sweep CLI or dashboard sweep card | `sweep-<timestamp>-<label>.json` / `.md` |
| Endurance soak | `endurance-soak` | §9 soak CLI or dashboard soak card | `soak-<timestamp>-<label>.json` / `.md` |
| Compare | *(not a file)* | `benchmark --compare A.json B.json` | printed side-by-side table only |

In the dashboard listing, sweep and soak entries are typed by
their `kind` and soak entries show their verdict; benchmark
entries show their scorecard metrics directly (sweep metrics live
in the step rows, so a sweep lists with null headline metrics —
open it to read the steps).

### The benchmark scorecard, field by field

Every benchmark report — and every sweep step, which is measured
by the same path — leads with a **scorecard**. Plain meanings:

- **Values read/sec** — tag values the gateway actually read per
  second, counted at the simulator. This is the throughput number;
  everything else is context for it.
- **Poll efficiency %** — values read/sec ÷ the *demanded* rate
  (total tags ÷ tag-group rate: 93,750 tags at 250 ms demand
  375,000 updates/sec). 100% means the gateway is delivering every
  tag at its configured rate. **It can exceed 100%** — the
  demanded rate assumes one value per tag per cycle, but the
  driver packs many registers per request and poll cycles aren't
  phase-locked to the measurement window, so a healthy gateway can
  read slightly ahead of the nominal demand (the Mini has recorded
  100.15%).
- **Effective update interval** — the rate each tag *actually*
  experiences: tag-group rate ÷ efficiency. At 250 ms configured
  and 25% efficiency, your tags really update every ~1,000 ms
  whatever the configuration says. This is the number to quote
  when someone asks "how stale is my data at this load?"
- **Worst 5 s window** — the lowest values/sec of any 5-second
  bucket in the run. The average can hide a stall; this can't.
- **Tag coverage %** — share of tags read *completely* at least
  once in the window (a multi-register tag counts only when **all**
  its registers were read — the simulator tracks register-level
  read bitmaps). 100% proves every tag really polled; anything
  less means some tags never moved, however good the throughput
  looks.
- **Requests/s** (in the detail under the scorecard) — Modbus
  requests per second at the simulator; with avg values/request
  it shows how well the driver packs reads.
- **Errors** — requests the simulator answered with an exception
  or couldn't satisfy, plus the error rate %. A clean run is 0;
  the sweeps refuse to count a step with errors as a measurement.
- **Gateway CPU / RSS peaks** — the gateway Java process's peak
  CPU (% of one core, so 400% = four cores busy) and peak memory
  during the run, sampled on the gateway's host. **Null on
  container gateways** observed from outside (like the Mini's) —
  the process isn't visible from the host; the fields degrade to
  null rather than erroring. On bare-metal IPCs they are the
  primary saturation signal.
- **Gateway ping p95** — the 95th-percentile latency of the
  gateway's own StatusPing endpoint during the run: how responsive
  the gateway *itself* felt under load, independent of polling.
- **Simulator latency** (avg/p95/max in the detail) — how long the
  simulator took to answer. It should be ~0.2 ms; if it ever
  rivals the gateway's numbers, the simulator host is the
  bottleneck and the run says nothing about the gateway.

### The verdicts and headlines

**Benchmark verdict** (`scorecard.verdict`) — one sentence, built
only from evidence in the report: "Keeping up" at ≥98%
efficiency; "Gateway-bound" when below rate with the gateway CPU
saturated or its StatusPing p95 ≥ 50 ms while simulator latency
stayed under 1 ms (labelled "(inferred)" when gateway CPU wasn't
visible); an explicit refusal to attribute when the simulator
itself was slow; "No traffic" when the gateway never polled.

**Sweep headline** (`headline` in the JSON, top of the Markdown)
— **max sustainable values/sec**: the highest throughput among
steps that held at/above the efficiency threshold (default 95%),
and the tag count it was achieved at. When a step fell below the
threshold, the knee is bracketed; with refinement (§7.4) the
headline names the final bracket (`knee_bracket_tags`, e.g.
93,750–96,875). When every step passed, the headline says the
knee was *not reached* and the figure is a floor, not a ceiling.
Every sweep report is stamped with its **mode** (profile, every
step row, top of the Markdown).

> **Why gate and prune numbers must never be compared.** A
> gate-mode step measures a gateway with the *full max tag tree
> resident* and only some devices enabled — the gateway still
> books every idle tag, and its running engine's history changes
> what it executes. A prune-mode step measures a gateway whose
> tree contains *exactly* that step's tags. Same tag total, two
> different machines under test. Compare gate with gate (same
> setup) and prune with prune, never across.

**Soak verdict** (`summary.verdict`) — one line, strongest signal
wins, numbers stated:

- **Stable** — throughput drift within ±5% across the run, no
  significant memory growth, errors in at most a stray window.
- **Degrading throughput** — first-third vs last-third throughput
  fell ≥5% across the run.
- **Gateway memory growing — possible leak** — gateway RSS slope
  above 50 MB/hour.
- **Error-prone** — errors in more than 25% of windows, or any
  dead (zero-traffic) window after the first.

If gateway memory wasn't visible (container gateways), every
verdict says so — "Stable" then certifies throughput only.

### Comparing PCs apples-to-apples

The whole point of the exercise — and the reports are built to
keep you honest:

- **Same profile or it doesn't count.** Same devices, tag total,
  tag group, and duration. `benchmark --compare` prints the
  side-by-side table and warns loudly (**NOT APPLES-TO-APPLES**)
  when the profiles differ; sweep comparisons need the same
  ladder, threshold, and mode.
- **The environment fingerprint travels with the report.** Each
  report records the simulator host (hostname, platform, Python,
  CPUs), the gateway identity you passed (`--gateway-label`,
  `--gateway-version`, `--gateway-host`), the sampled gateway
  performance, and — in `gateway_config` — the gateway's
  Ignition/Java versions and its **JVM heap** (from the process
  command line on bare metal, or from `ignition.conf` via
  `--gateway-conf`: the Mini gateway runs 256 MB initial /
  12,288 MB max). A number without its heap and host is not a
  comparison, it's an anecdote.
- **Topology is part of the run's context too.** Every benchmark
  report records the simulator host (`simulator_host`: hostname,
  platform, Python, CPU count) — but *where* that host sits
  relative to the gateway is not a report field. Same-host runs
  measure the gateway alone; separate-host runs measure gateway
  + network, so results from different topologies are **not
  strictly apples-to-apples** either. Note the topology (and the
  sim host) alongside any report you hand over — the same spirit
  as the gate/prune mode stamp: if it isn't stated, it didn't
  happen the same way. (Setup for both shapes: "Deployment: same
  box or a separate simulator host" in the framing above §0.)
- **Quote the mode and the scan rate with the number.** "479,855
  values/s" means nothing without "prune mode, 250 ms scan" —
  both are in every headline's profile.

**Worked example — the Mini gateway, Dec 8, 2026** (Ignition
8.3.10 container, heap 256/12,288 MB, 50 devices, Stress_250ms).
The first prune ladder measured 50,000 tags at 99.83% and
100,000 at 85.63% — headline 266,345 values/s at 50,000 tags, knee
somewhere in a 50,000-tag gap. The refined prune sweep then
measured: 50,000 tags at **100.15%** (267,192 values/s), 100,000
at **91.11%** (485,981 values/s — the highest raw throughput ever
recorded from this gateway, but below the 95% bar), and bisected
75,000 (100.01%) → 87,500 (97.37%) → **93,750 (95.93%)** →
96,875 (92.12%). Final headline: **max sustainable 479,855
values/s at 93,750 tags, knee bracketed to 93,750–96,875**. A
5-minute soak at 93,750 tags the same day returned **Stable**
(~450,000 values/s across all five windows, zero errors — a few
points under the sweep's figure because the gateway had just
restarted — a cold JVM — while the sweep's gateway was warmed
up).

## Cleanup

Delete the `StressSim` tag folder and the `Stress01…` device resources
on the gateway, remove `Stress_*` from
`data/config/resources/external/ignition/tag-group/default/` (+ scan),
and stop the simulator (`POST /api/stop` or Ctrl-C). Nothing in this
procedure modifies any pre-existing gateway configuration.
