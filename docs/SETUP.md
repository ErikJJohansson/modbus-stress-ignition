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

---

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

On the gateway's host machine (the Mini, per the architecture note):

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
device index. A `422` mentioning `ModbusTcp` means prerequisite §0.1
failed — the module isn't installed.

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
  comparisons — it produced the reference headline (266,345
  values/s at 50,000 tags on the Mini gateway). It is slower:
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
the command itself).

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
   starting from a larger standing configuration.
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
- The status snapshot's config records the mode plus the mode's
  own fields: gate runs record `max_total` (the largest step)
  and `per_device_tags` (the whole-device granularity every step
  must be a multiple of — an un-gateable ladder is rejected with
  a 400 before anything starts); prune runs record `max_total`
  with `per_device_tags: null`, and any step totals are accepted.


## Cleanup

Delete the `StressSim` tag folder and the `Stress01…` device resources
on the gateway, remove `Stress_*` from
`data/config/resources/external/ignition/tag-group/default/` (+ scan),
and stop the simulator (`POST /api/stop` or Ctrl-C). Nothing in this
procedure modifies any pre-existing gateway configuration.
