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
  "tag_group": "Stress_250ms",
  "running": true
}
```

`tag_group` is the Ignition tag group every generated tag polls
through (its `tagGroup` property). It must be one of the generated
fast groups — `Stress_100ms` (100 ms), `Stress_250ms` (250 ms,
default), `Stress_500ms` (500 ms) — or `Default` (the gateway's
built-in 1000 ms group); any other value fails validation with a
`400`. All tags in a run share the one configured group. The fast
groups are not created by the config call: download
`tag-groups.zip`, install its resource files on the gateway (see
below), then import the tags.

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

Totals and each device also carry:

- `values_returned` — registers/bits delivered by successful reads
  (FC1/2 count the bit quantity, FC3/4 the register quantity)
- `values_written` — registers/bits accepted by successful writes
  (FC5/6 count 1, FC15 the bit quantity, FC16 the register quantity)
- `latency_ms`: `{"avg", "p95", "max"}` — simulator-side request
  processing time (full request read → response written), p95 by
  nearest-rank over a bounded reservoir of the last 10,000 requests
  per device. Totals aggregate the per-device reservoirs. This
  measures the simulator, not gateway or network latency.

The stats object also carries a top-level `coverage` block —
per-tag read coverage for the current window:

```json
"coverage": {"tags_total": 250000, "tags_read": 249812,
             "tags_never_read": 188, "coverage_pct": 99.92}
```

A tag counts as covered when *every* register it occupies has been
read at least once since the window started (a 2-register tag needs
both halves). Coverage is tracked with a per-bank bitmap in the
register layer, marked on successful reads only, and cleared by
`POST /api/stats/reset` along with the counters. `coverage_pct` is
`null` when the plan has no tags.

### `POST /api/stats/reset`
Zero all counters, timestamps and latency samples and restart the
stats clock, without restarting the device listeners. Returns the
status dict. Benchmark runs reset at t=0 so the report window covers
exactly the measured run.

## Fault injection

Make devices misbehave on purpose, to watch how the gateway/driver
degrades and recovers (recipes in docs/SETUP.md §8). Faults are
runtime state — never persisted in the config, settable while the
server runs, and they survive `POST /api/stats/reset` (the reset
zeroes the `faults_injected` counters, not the faults).

A fault attaches to one device or to every device (`device: "all"`).
A device has at most one fault of its own; the `all` fault applies
to every device without one. An active `blackout` — from either
slot — overrides any other fault on the device. Setting a new fault
replaces the old one.

### The fault object

```json
{"type": "latency", "delay_ms": 300, "jitter_ms": 50}
```

| `type` | Parameters | Behaviour |
|---|---|---|
| `latency` | `delay_ms` (≥ 0, required), `jitter_ms` (≥ 0, default 0) | Delay *every* response by `delay_ms` ± uniform jitter. |
| `exception` | `exception_code` (1–255, default 4), `percent` (0–100, default 100) | Answer with a Modbus exception response (`fc \| 0x80`, the code). The request is *not* dispatched — a faulted write changes nothing. |
| `no_response` | `percent` (default 100) | Accept the request, never answer; the connection stays open. |
| `drop` | `percent` (default 100) | Read the request, then close the connection without answering (device reboot / network drop). |
| `malformed` | `variant` (default `bad_txid`), `percent` (default 100) | Process normally, corrupt the frame on the wire: `bad_txid` echoes transaction id + 1; `truncated` sends half the frame then closes; `garbage` sends random bytes of a plausible length; `bad_length` inflates the MBAP length field by 5. |
| `blackout` | `duration_s` (> 0, required) | One-shot: for the duration, requests on existing connections are swallowed unanswered and new connections are dropped (the port stays bound). Overrides other faults; auto-expires, after which the device serves normally again. |

`percent` types draw per request: that share of requests is faulted,
the rest are served normally. Unknown types, unknown parameters,
and out-of-range values are `400`s.

### `GET /api/faults`
Active faults by slot — each device's *own* fault, plus the `all`
slot. Blackout entries carry `started_at` and `seconds_remaining`;
expired blackouts disappear.

```json
{
  "devices": {"Stress01": {"type": "latency", "delay_ms": 300.0, "jitter_ms": 0.0},
              "Stress02": null},
  "all": null
}
```

### `POST /api/faults`
Set or clear a fault. Body: `{"device": "Stress07" | "all",
"fault": {…} | null}` — `null` clears that scope. Responds `200`
with the full `GET /api/faults` state. Unknown device → `404`;
missing `device`/`fault` keys, an unknown type, or bad parameters
→ `400` with the specific problem. Other methods → `405`.

Fault state also surfaces in `GET /api/status` under `faults` —
the *effective* view (what each device will actually do, so an
`all` fault appears under every device) — and in every benchmark
report under `faults` (same effective snapshot, taken when the
report is built). The report Markdown scorecard always carries a
`Faults active` line: `none`, or the active faults with their key
parameters. Stats count faulted requests per device (and in totals)
as `faults_injected`, alongside the normal request record.

The dashboard's **Fault injection** card drives the same endpoints
with a toggle switch: configure the fault, flip on to apply, flip
off to clear. The switch state is re-read from `GET /api/faults` on
every dashboard refresh, so it stays truthful for API-set faults
and expired blackouts.

## Benchmark report

For apples-to-apples comparisons between gateways / industrial PCs:
same profile, same duration, comparable numbers. The math (and its
definitions) lives in the report itself under `definitions` —
notably, reads batch registers, so the report counts *values*
returned, and `poll_efficiency_pct` compares achieved values/sec
against one full poll of every tag per tag-group interval (100% =
the gateway sustained the full tag set at the configured rate).

### `GET /api/report?label=...&gateway_label=...&gateway_version=...&gateway_host=...`
JSON report for the current stats window (since start or the last
`POST /api/stats/reset`): `report_version`, `label`, `generated_at`,
`profile` (device_count, total_tags, base_port, tag_group +
tag_group_rate_ms, value_update_ms, duration_seconds,
target_tag_updates_per_sec, values_per_poll_cycle), `simulator_host`
(hostname, platform, python, cpu_count), `gateway` (the free-form
gateway_* query params), `faults` (snapshot of active fault
injections at report build time — see Fault injection above),
`results` (the stats snapshot, including
`coverage`), `derived`, and `definitions`. Beyond the original rates,
`derived` carries clarity metrics: `effective_update_interval_ms`
(the real average refresh interval per tag — tag-group rate /
efficiency; `null` at 0% efficiency), `avg_values_per_request` (the
driver's request-packing fingerprint), `device_values_per_sec_min` /
`_max` (slowest/fastest device — load fairness), and
`worst_bucket_values_per_sec` (lowest 5 s throughput window; filled
in by the benchmark CLI, `null` in a bare `/api/report`).

Every report also carries a `scorecard` object — the concise
headline block the Markdown rendering leads with: values read/s,
poll efficiency + effective interval, worst-window values/s, tag
coverage %, errors, gateway CPU/memory peaks, gateway ping p95, and
a one-line `verdict` composed only from evidence in the report
("Keeping up…", "Gateway-bound: …", "Gateway-bound (inferred): …"
when gateway CPU isn't visible from the sampling host, or a refusal
to attribute when simulator latency wasn't negligible). All new
fields are optional: pre-existing reports load, render, compare and
upload unchanged (the scorecard is computed on the fly for them at
render time).

### `GET /api/report.md`
The same report rendered as Markdown, restructured for a fast read:
**Scorecard** first (the headline metrics + the verdict line), then
profile, gateway (+ gateway configuration when captured), simulator
host, headline results, per-device table, gateway performance.

### CLI runner
`python -m modbus_stress.benchmark --label ipc-a --duration 60
--gateway-label "IPC A" --gateway-version 8.3.10 --out reports/`
checks the simulator is running, resets stats, waits the duration,
and saves `<timestamp>-<label>.json` + `.md`. While waiting it polls
the simulator's cumulative counters every 5 s, so the report gains
`throughput_buckets` (`[{t_offset_s, values_read_per_sec}]`, derived
from the counters so they reconcile with the run totals) and
`derived.worst_bucket_values_per_sec`. After saving, it best-effort
uploads the report JSON to the simulator's report store
(`POST /api/reports`, below) so the run appears in the dashboard's
Reports section; a failed upload prints a warning and does not fail
the run.
`--compare A.json B.json` prints a side-by-side table and warns
loudly when the profiles differ (not apples-to-apples); compare mode
never contacts the simulator. When both reports carry them, compare
also shows the newer headline metrics (effective interval, avg
values/request, worst window, tag coverage, gateway ping p95) and
silently skips the ones an older report lacks.

## Stored reports

The server keeps every benchmark report it is given in a reports
directory (`./reports` by default, `--reports-dir` on the app CLI):
one `<id>.json` + `<id>.md` pair per run, where the id is the
filename stem — `<YYYYMMDDTHHMMSSZ>-<label slug>`, derived from the
report's own `generated_at` + `label` (the same scheme the benchmark
CLI names its local files with; see `report.report_stem`). The
directory is read fresh on every request, so report files copied in
externally show up without a restart. The dashboard has a Reports
section backed by these endpoints.

### `GET /api/reports`
Headline summary of every stored report, newest first. A report file
that fails to parse is skipped, never a 500.

```json
{
  "reports": [
    {
      "id": "20261208T124427Z-mini-gateway-250k",
      "label": "mini-gateway-250k",
      "generated_at": "2026-12-08T12:44:27+00:00",
      "duration_s": 60.24,
      "total_requests": 117536,
      "avg_requests_per_sec": 1951.12,
      "values_read_per_sec": 302473.36,
      "poll_efficiency_pct": 22.68,
      "error_rate_pct": 0.0,
      "gateway": {"label": "Mac Mini container gateway", "version": "8.3.10"}
    }
  ]
}
```

### `GET /api/reports/{id}`
The full report JSON for one stored report. `404` for an unknown id.

### `GET /api/reports/{id}.md`
The report rendered as Markdown (`Content-Type: text/markdown`).
Served from the stored `.md` file; if only the `.json` half exists
it is rendered from the JSON on the fly.

### `POST /api/reports`
Store a report. The body is a complete report JSON — the exact dict
`GET /api/report` returns (required top-level keys: `report_version`,
`label`, `generated_at`, `profile`, `simulator_host`, `gateway`,
`results`, `derived`, `definitions`). The server writes the
`<id>.json` + rendered `<id>.md` pair and responds `201` with the
report's headline summary (including its `id`). Invalid JSON, a
non-object body, or missing keys → `400`.

Report ids are bare filename stems: anything containing a path
separator or `..` is rejected with `404`.

### `DELETE /api/reports/{id}`
Delete a stored report: removes its `<id>.json` and `<id>.md` files
from the reports directory (either half may exist alone; whichever
exist are removed). Responds `200` with `{"deleted": "<id>"}` when at
least one file was removed, `404` when neither exists. The id is
validated exactly like the GET routes above — a bare filename stem,
so a traversal attempt is a plain `404` and can never name a file
outside the reports directory. Any other method on
`/api/reports/{id}` → `405`. No auth, like the rest of the local API.
The dashboard's Benchmark reports card has a per-row Delete button
backed by this endpoint (with a browser confirmation first).

## Capacity sweep reports

`python -m modbus_stress.sweep` (see docs/SETUP.md §7) writes its
own report pair, `sweep-<YYYYMMDDTHHMMSSZ>-<label slug>.json` /
`.md`. A sweep report is **not** a benchmark report and is never
accepted by `POST /api/reports`; if a sweep file sits in the reports
directory, `GET /api/reports` lists it with null metrics (its shape
doesn't summarise) rather than failing.

Sweep JSON shape:

```json
{
  "sweep_version": 1,
  "kind": "capacity-sweep",
  "label": "mini-gateway",
  "generated_at": "2026-12-08T15:00:00+00:00",
  "profile": {"device_count": 50, "tag_group": "Stress_250ms",
              "tag_group_rate_ms": 250, "threshold_pct": 95,
              "step_duration_seconds": 30, "settle_seconds": 20,
              "steps_planned": [10000, 25000, 50000],
              "mode": "gate",
              "max_total_tags": 50000, "per_device_tags": 1000,
              "refine": true, "refine_tolerance_tags": 5000,
              "refine_max_steps": 4},
  "sim_url": "http://127.0.0.1:18080",
  "gateway_url": "http://127.0.0.1:8088",
  "steps": [
    {"total_tags": 10000, "device_count": 10, "mode": "gate",
     "status": "measured",
     "demand_values_per_sec": 53360.0, "values_read_per_sec": 51200.5,
     "poll_efficiency_pct": 95.94, "effective_update_interval_ms": 260.6,
     "errors": 0, "gateway_ping_ms_p95": 18.2,
     "report": { "...": "the full benchmark report for this step" }}
  ],
  "headline": {"max_sustainable_values_per_sec": 51200.5,
               "at_total_tags": 10000, "knee_reached": true,
               "statement": "…"},
  "aborted": null,
  "leave_state": "…"
}
```

A step that could not complete has `"status": "failed"` and a
`"failure_reason"` instead of metrics; a fatal abort (trial guard,
missing auth, no cloneable device) is recorded under `"aborted"`
with the step it stopped at. `headline.max_sustainable_values_per_sec`
is the highest `values_read_per_sec` among steps at/above
`threshold_pct` (`null` when no step sustained it), and
`headline.knee_reached` is false when every planned step passed.

**Knee refinement** (docs/SETUP.md §7.4): when enabled (profile
`refine`, default true) and the ladder leaves a pass/fail
bracket, the sweep bisects inside it for up to
`refine_max_steps` extra steps, stopping when the bracket is at
most `refine_tolerance_tags` wide. Those steps are ordinary
steps through the same machinery; their rows carry
`"refined": true` (ladder rows omit the key) and stay in the
`steps` array in **execution order** (they ran last — sort by
`total_tags` for display). The sweep dict also carries a
`refinement` record — `{"enabled", "tolerance_tags",
"max_steps", "ran", "steps" (the refined totals, in order),
"bracket": {"passing_tags", "failing_tags", "width_tags"} or
null}`. The headline recomputes over all measured steps; when
refinement ran, `headline` gains `"knee_bracket_tags": [P, F]`
and the statement reads "max sustainable throughput is X
values/s at P tags; knee refined to between P and F tags (W
apart)". In the Markdown report, refined rows are marked with a
†.

The sweep runs in one of two **modes** (docs/SETUP.md §7),
recorded in the profile's `mode`, in every step row's `mode`,
and at the top of the Markdown report. **Reports from different
modes are not directly comparable** — the modes measure
different gateway states.

In **gate** mode (the default — quick checks), the sweep works
by **device gating**: the profile's `max_total_tags` is the
largest step, spread evenly across `device_count` devices at
`per_device_tags` each, and a step's row records the number of
devices that step had enabled in its `device_count`. Before the
first step, a one-time setup ensures the device resources,
configures the simulator once to the max total, and checks the
gateway tag tree against the max plan via the tags export route
— importing the full max plan to repair it when the counts
differ (an `Overwrite` import re-enables tags a previous
configuration disabled) and re-verifying the enabled count
afterwards. Per step, the sweep sets the device enable states
through the resources API (GET each Stress device's resource;
PUT it back with only `enabled` flipped when it differs — the
full config, including its current signature, is preserved),
verifies the enabled set by re-reading every device, resets the
sim's counters, and settles behind a zero-error gate. Device
enable/disable takes effect live — no gateway restart. The
benchmark report the sim builds for a step describes its max
configuration, so the sweep rescopes it to the step's enabled
subset (profile totals, values-per-poll-cycle, efficiency,
coverage) before embedding it in the step row.

In **prune** mode (official numbers), each step instead prunes
the gateway's tag tree to exactly that step's tags — export,
diff, disable stale tags by import — then reconfigures the sim
to the step, imports the step's tags in per-device chunks, and
verifies the enabled count via a second export. Disabling
*tags* by import updates the config store but the running
gateway keeps executing already-running disabled tags until a
restart (observed live on Ignition 8.3.10, 2026-12-08), so when
a prune disabled >0 tags the sweep restarts the gateway via the
configured restart command and waits for `GET /StatusPing` to
report `RUNNING` before resetting the sim's counters; a prune
that needs a restart with no command configured fails the step
loudly. Before the restart the step waits the **prune settle**
(`prune_settle_seconds`, default 30 s, range 0–600) after the
disable import, so the config write has time to land. When a
restart happened, the step then **re-exports the tree and
verifies the enabled count again** (post-restart verification):
the restarted gateway intermittently loads a tree that does not
reflect a just-verified disable import (observed live
2026-12-08 — the tree came back fully enabled, reproduced
twice; the mechanism is unproven), and a mismatch is
**repaired** in a bounded loop (`prune_repair_rounds`, default
2, range 0–5; 0 is verify-once): too many enabled tags means
re-export, re-diff and re-disable the stale ones; too few
means re-import the step's plan — then settle, restart, and
re-verify. A repair round that changes nothing fails the step
at once; a budget spent with the tree still mismatched fails
the step with a `post-restart config mismatch: expected N
enabled tags, found M` reason plus the repair history, before
anything is measured. A measured step that needed repairs
carries `"prune_repairs"` (rounds used) on its row and a ‡ mark
in the Markdown report. The profile records
`gateway_restart_cmd_configured` (boolean — never the command),
`prune_settle_seconds` and `prune_repair_rounds`, and
`per_device_tags` is `null`: prune steps have no
whole-device granularity restriction, and a step row's
`device_count` is the full device count.

In **both** modes the sweep's gateway client recovers from an
HTTP 401 — a gateway session (cookie + CSRF) that did not
survive a restart, observed live 2026-12-08 on the first
authenticated call after readiness — when gateway re-auth is
configured: the client runs the re-auth command once (the
operator's re-login, which rewrites the auth file), reloads
the credentials from the auth file, and retries the failed
call once. The auth file holds exactly two lines (line 1: the
Cookie header value; line 2: the CSRF token). A second 401, or
a 401 with no re-auth configured, fails the call as before; a
re-auth command that exits non-zero aborts the sweep naming
the re-auth failure. The profile records
`gateway_reauth_configured` (boolean — never the command or
the credentials) in both modes.

Both modes settle behind the same zero-error gate (any error
responses during settle fail the step with a "tag/register
mismatch suspected" failure). The 8.3 tags API surface is
exactly two routes — `GET /data/api/v1/tags/export` (provider,
path, type, recursive, includeUdts) and
`POST /data/api/v1/tags/import` — verified against the gateway's
authenticated OpenAPI spec on 2026-12-08; there is no tag delete
and no tag browse route.

## Endurance soak reports

`python -m modbus_stress.soak` (see docs/SETUP.md §9) writes its
own report pair, `soak-<YYYYMMDDTHHMMSSZ>-<label slug>.json` /
`.md`, into the reports directory. Like a sweep report, a soak
report is **not** a benchmark report and is never accepted by
`POST /api/reports`; unlike a sweep, its listing entry is fully
typed: `GET /api/reports` lists it with `kind: "endurance-soak"`
and the soak's one-line `verdict` (the metric fields stay null —
a soak's numbers are per-window, in the file itself).
`GET /api/reports/{id}` returns the soak JSON; the `.md` form is
served from the stored file, or rendered from the JSON when only
the `.json` half exists.

Soak JSON shape:

```json
{
  "soak_version": 1,
  "kind": "endurance-soak",
  "label": "overnight",
  "generated_at": "2026-12-08T12:00:00+00:00",
  "state": "completed",
  "profile": {
    "device_count": 50, "total_tags": 50000,
    "base_port": 502, "tag_group": "Stress_250ms",
    "tag_group_rate_ms": 250, "values_per_poll_cycle": 66667,
    "duration_seconds": 28800, "sample_seconds": 60,
    "windows_planned": 480
  },
  "sim_url": "http://127.0.0.1:8080",
  "gateway_url": "http://127.0.0.1:8088",
  "windows": [
    {"index": 0, "t_offset_s": 60.0, "window_seconds": 60.0,
     "requests": 12000, "errors": 0, "values_returned": 16000080,
     "values_read_per_sec": 266668.0, "poll_efficiency_pct": 100.0,
     "sim_latency_p95_ms": 0.21, "gateway_state": "RUNNING",
     "gateway_ping_ms": 41.2, "gateway_cpu_pct": null,
     "gateway_rss_bytes": null, "dead": false}
  ],
  "summary": {
    "windows_recorded": 480, "total_requests": 5760000,
    "total_errors": 0, "windows_with_errors": 0,
    "dead_windows": 0, "dead_windows_after_first": 0,
    "throughput_slope_per_hour": -120.5,
    "throughput_drift_pct_per_hour": -0.05,
    "first_third_values_read_per_sec": 266700.0,
    "last_third_values_read_per_sec": 266620.0,
    "throughput_drift_pct_run": -0.03,
    "gateway_rss_slope_mb_per_hour": null,
    "gateway_memory_visible": false,
    "verdict": "Stable: …"
  },
  "error": null,
  "leave_state": "the soak changed nothing: …",
  "elapsed_seconds": 28800.0
}
```

`state` is `completed`, `stopped` (stop requested; report still
written), or `failed` (see `error` — e.g. the simulator was not
running, or the first window showed zero requests, meaning the
gateway is not polling this configuration). A later all-zero
window is recorded with `dead: true` instead of failing the run.

## Dashboard sweep

The capacity sweep (below, and docs/SETUP.md §7) can also be run
from the dashboard's **Capacity sweep** card, which is backed by
these endpoints. The sweep runs in a background thread of this
server and drives the simulator through this same API
(`PUT /api/config`, `GET /api/status`, …) — safe because the
server is threaded (one worker thread per request).

### `GET /api/sweep`
Current sweep status. Before any sweep has run, `state` is
`"idle"` and the run fields are empty/null.

```json
{
  "available": true,
  "auth_configured": true,
  "state": "running",
  "config": {"steps": [10000, 25000], "devices": 50,
             "tag_group": "Stress_250ms", "threshold": 95.0,
             "step_duration": 30.0, "settle_seconds": 20.0,
             "label": "mini-gateway",
             "gateway_url": "http://127.0.0.1:8088",
             "mode": "gate",
             "max_total": 25000, "per_device_tags": 500,
             "refine": true, "refine_tolerance_tags": 5000,
             "refine_max_steps": 4},
  "gateway_restart_cmd_configured": false,
  "gateway_reauth_configured": false,
  "current_step": {"tags": 10000, "index": 0, "total_steps": 2},
  "steps": [
    {"total_tags": 10000, "device_count": 20, "status": "measured",
     "demand_values_per_sec": 53360.0, "values_read_per_sec": 51200.5,
     "poll_efficiency_pct": 95.94, "effective_update_interval_ms": 260.6,
     "errors": 0, "gateway_ping_ms_p95": 18.2}
  ],
  "headline": null,
  "error": null,
  "started_at": "2026-12-08T15:00:00+00:00",
  "finished_at": null
}
```

`state` is one of `idle`, `running`, `completed`, `stopped`
(the Stop button's graceful stop), `aborted` (a fatal sweep
abort: trial guard, missing auth at step time, no cloneable
device) or `failed` (a step failed, or the runner itself
errored — see `error`). `steps` rows are the sweep report's step
rows **without** the embedded per-step benchmark report (that
payload is far too large to poll every 2 s; the complete rows
are in the saved sweep report file). `auth_configured` reports
whether both gateway credential env vars are present in the
**server's** environment right now. The config also records the
run's `mode` and the mode's model fields: gate runs record
`max_total` (the largest step — the sweep's maximum
configuration) and `per_device_tags` (the whole-device
granularity every step must be a multiple of); prune runs
record `max_total` with `per_device_tags: null`. The config
also records the knee-refinement settings (`refine`,
`refine_tolerance_tags`, `refine_max_steps`) and, for prune
runs, the prune-repair knobs (`prune_settle_seconds`,
`prune_repair_rounds`). The top-level
`gateway_restart_cmd_configured` reports whether a gateway
restart command is available to a prune run (from the start
body or the server's `GATEWAY_RESTART_CMD`) — the command
itself is never exposed. Likewise, `gateway_reauth_configured`
reports whether the gateway re-auth pair (command + auth file)
is fully available to the run (from the start body or the
server's `GATEWAY_REAUTH_CMD` / `GATEWAY_AUTH_FILE`) — neither
the command nor any credential is ever exposed.

### `POST /api/sweep/start`
Start a sweep. Body fields (defaults mirror the sweep CLI):

```json
{"steps": "10000,25000,50000,100000,250000", "devices": 50,
 "tag_group": "Stress_250ms", "threshold": 95, "step_duration": 30,
 "settle_seconds": 20, "label": "sweep",
 "gateway_url": "http://127.0.0.1:8088", "mode": "gate",
 "refine": true, "refine_tolerance_tags": 5000,
 "refine_max_steps": 4}
```

`mode` is `"gate"` (default) or `"prune"`; anything else is a
`400`. The knee-refinement fields are optional: `refine`
(boolean, default `true` — the CLI's `--refine`/`--no-refine`),
`refine_tolerance_tags` (integer ≥ 0, default 5000; 0 refines
until the bracket is adjacent or the budget is spent) and
`refine_max_steps` (integer 0–10, default 4; 0 disables
refinement). A non-boolean `refine` or an out-of-range /
non-integer refinement value is a `400` naming the field. In prune mode the body may also carry
`gateway_restart_cmd` (the shell command that restarts the
gateway, used only when a step's prune disabled tags; the
server's `GATEWAY_RESTART_CMD` env var is the fallback, and the
value is never echoed back — the snapshot only reports
`gateway_restart_cmd_configured`). In gate mode the field is
ignored. Also in prune mode only, the body may carry
`prune_settle_seconds` (number 0–600, default 30 — the wait
after a disable import before restarting) and
`prune_repair_rounds` (integer 0–5, default 2 — the
post-restart repair budget; 0 is verify-once); out-of-range or
wrong-typed values are a `400` naming the field, and both land
in the status config snapshot. The body may also carry `gateway_reauth_cmd` and
`gateway_auth_file` (the gateway re-auth pair, §"Capacity
sweep reports") in **either** mode — the gateway client is
shared — with the server's `GATEWAY_REAUTH_CMD` /
`GATEWAY_AUTH_FILE` env vars as the per-field fallbacks; a
non-string value for either is a `400` naming the field, and
neither value is echoed back (the snapshot only reports
`gateway_reauth_configured`).
`steps` accepts a comma-separated string or a list of integers
and is validated by the same parser as the CLI. The
device-gating ladder rule applies **in gate mode only**: the
largest step must divide evenly across `devices`, and every
step must be a multiple of the resulting per-device tag count;
an un-gateable ladder is a `400`. Prune mode accepts any step
totals. `gateway_url` may be omitted when the server was started
with `--gateway-url`.
Responses: `202` with the status snapshot on start; `409` when a
sweep is already running; `400` on invalid profile fields, when
`gateway_url` is missing entirely, or when gateway auth is not
configured — `GATEWAY_COOKIE` and `GATEWAY_CSRF_TOKEN` must both
be set in the **server process's** environment (never in the
request body; the dashboard card shows the same notice and
disables Start). On finish, the sweep report pair is saved into
the server's reports directory via the sweep's own save path,
so it appears in `GET /api/reports` like CLI sweep files do.

### `POST /api/sweep/stop`
Ask the running sweep to stop gracefully: the runner's stop
event is set, the sweep ends at the next step boundary (no
half-measured step), and its report is still saved. `200` with
the status snapshot; `409` when nothing is running.

## Dashboard soak

The endurance soak (docs/SETUP.md §9) is driven the same way as
the dashboard sweep, with one deliberate difference: **no gateway
authentication is involved at all** — a soak never writes to the
gateway or the simulator, so there is nothing to authorise. The
runner runs in a background thread of the web server (same
stop-event + progress-callback contract as the sweep runner),
reads the simulator through the server's own loopback URL, and
saves the soak report pair into the server's reports directory on
finish.

### `GET /api/soak`
Status snapshot. `state` is `idle`, `running`, `completed`,
`stopped`, or `failed`.

```json
{
  "available": true,
  "state": "running",
  "config": {"duration_seconds": 7200, "sample_seconds": 60,
             "label": "overnight",
             "gateway_url": "http://127.0.0.1:8088"},
  "elapsed_s": 1830.4,
  "windows_so_far": 30,
  "windows": [ /* window rows so far, same shape as the report's */ ],
  "latest_window": { /* the most recent window row, or null */ },
  "drift_pct_per_hour": -0.31,
  "verdict": null,
  "error": null,
  "started_at": "2026-12-08T12:00:00+00:00",
  "finished_at": null
}
```

`drift_pct_per_hour` is the live throughput-drift estimate
(least-squares over the windows so far) once at least 3 windows
exist, else `null`. `verdict` is set when the run finishes.

### `POST /api/soak/start`
Start a soak. Body fields:

| field | required | meaning |
|---|---|---|
| `duration_seconds` | one of the two | total run length in seconds |
| `duration_minutes` | one of the two | total run length in minutes (used only when `duration_seconds` is absent) |
| `sample_seconds` | no (default 60) | window length; must be 1–3600 |
| `label` | no (default `soak`) | report label; must be a non-empty string |
| `gateway_url` | no | gateway base URL for StatusPing/process samples; falls back to the server's `--gateway-url`; empty/absent = no gateway samples |

The duration must cover **at least two sample windows** (a
one-window "soak" has no drift to measure). Validation failures
→ `400` with `{"error": "…"}`. Success → `202` with the status
snapshot. Starting while a soak is already running → `409`.

### `POST /api/soak/stop`
Ask the running soak to stop: the stop event is set, the soak
ends after the current window (a partial window is discarded),
and its report is still saved, marked `stopped`. `200` with the
status snapshot; `409` when nothing is running.

### Soak CLI

```bash
python -m modbus_stress.soak --duration 2h --sample 60 \
    --label overnight --sim-url http://127.0.0.1:8080 \
    --gateway-url http://127.0.0.1:8088 --out reports
```

`--duration` accepts `90s`, `30m`, `2h`, `1.5h`, or plain
seconds. `--dry-plan` prints the plan (window count + the
configuration read from the simulator's status) and exits
without running. Exit code `0` on a completed soak, `2` on a
failed/stopped soak or bad arguments; the report pair is saved
either way once the run has started.

## Gateway performance

Benchmarks can also measure the gateway under test while a run is in
flight, so a report shows what the run cost the gateway, not just
what the simulator saw. Two source families, each independently
optional and failure-tolerant (a failed source records nulls, never
an error):

- **Ignition-native** (works however Ignition is installed):
  `GET /StatusPing` state + response latency, the trial clock from
  `GET /data/api/v1/trial`, and context (version, OS) from
  `GET /system/gwinfo`. Note: Ignition 8.3 exposes **no** CPU/heap/
  thread counters over its REST API — every
  `/data/api/v1/diagnostics/*` / `metrics` / `status` route 404s on
  8.3.10 (verified Dec 8, 2026), and the diagnostics web pages call
  no REST metrics endpoints. There is deliberately no heap figure.
- **Same-host process sampling** (the bare-metal case: the benchmark
  tool runs on the gateway machine itself, e.g. an industrial PC):
  the gateway's Java process is located by command-line match
  (`--gateway-process`, default `ignition`; Java processes preferred)
  or explicit `--gateway-pid`, and its CPU % / RSS are sampled with
  stdlib only (Linux `/proc`, POSIX `ps`, Windows CIM best-effort).
  When the process isn't visible from the sampling host (e.g. a
  containerised gateway), the fields stay null.

With `--gateway-url` set, the benchmark CLI samples every
`--gateway-sample-interval` seconds (default 2) for the run's
duration and the report gains a top-level `gateway_performance`
section — `gateway_url`, `gateway_info` (gwinfo subset),
`process_match`, `process_pid`, `sample_interval_s`, the raw
`samples` series (`t_offset_s`, `state`, `ping_ms`, `trial_s`,
`proc_pid`, `proc_cpu_pct`, `proc_rss_bytes`), and a `summary`
(`ping_ms_avg/p95/max`, `trial_seconds_start/end`,
`proc_cpu_pct_avg/peak`, `proc_rss_bytes_avg/peak`). The section is
optional everywhere: old reports load, render and compare unchanged;
`--compare` adds the gateway rows when both reports have the
section and notes it when only one does. The Markdown rendering
gains a matching "Gateway performance" section.

### Gateway configuration (`gateway_config`)

With `--gateway-url` (or `--gateway-conf PATH` alone), the report
also gains a top-level `gateway_config` object, captured once per
run: `version`, `os`, `runtime_version` (Java), `redundancy_status`
and `platform_name` from `/system/gwinfo`; the JVM heap as
`heap_init_mb` / `heap_max_mb` with a `heap_source`; and, when the
sampler runs on the gateway's own host (gateway process found, or a
conf path given), `host_cpu_count` / `host_ram_bytes`.

Heap resolution order: (1) `-Xms`/`-Xmx` parsed from the running
gateway process's command line — what the JVM actually started
with; (2) the gateway's `ignition.conf` (pass `--gateway-conf`):
on Ignition 8.3 the heap lives in the Tanuki wrapper properties
`wrapper.java.initmemory` / `wrapper.java.maxmemory` (plain MB
numbers — e.g. the Mini gateway runs 256 / 12288), and any
`-Xms`/`-Xmx` inside `wrapper.java.additional.*` values override
them. Sizes accept `k`/`m`/`g` suffixes (no suffix = bytes) and are
normalised to MB. `heap_source` is `"process-cmdline"`,
`"ignition.conf"`, or `null`; heap fields stay `null` when no
source yields them — they are never guessed. The Markdown report
renders the captured config as a small table in the Gateway section
(only rows with values), and the dashboard's report view shows it
as a summary line.

Optional gateway credentials (only if a future endpoint needs them)
come from the environment — `GATEWAY_COOKIE`, `GATEWAY_CSRF_TOKEN` —
never from CLI flags, and are never stored in a report.

### `GET /api/gateway`
Live gateway view on the simulator server, present only when the
server was started with `--gateway-url` (plus `--gateway-process` /
`--gateway-pid` with the same meaning as the benchmark flags). A
background sampler polls every ~5 s; the endpoint returns its latest
sample. The dashboard shows the same data in a Gateway card.
`404` when gateway monitoring is not configured.

```json
{
  "state": "RUNNING",
  "ping_ms": 3.25,
  "trial_seconds_left": 4321,
  "proc_pid": 4242,
  "proc_cpu_pct": 88.0,
  "proc_rss_bytes": 536870912,
  "sampled_at": "2026-12-08T14:00:00+00:00",
  "gateway_config": {"version": "8.3.10", "heap_max_mb": 12288,
                     "heap_source": "ignition.conf", "…": "…"}
}
```

`gateway_config` is the same static object reports carry (above);
on the sim it comes from the sampler's gwinfo + process command
line, plus the file given with the sim's `--gateway-conf` flag when
provided. The dashboard Gateway card shows the heap max when known.

## Downloads (generated from the current config)

| Endpoint | Artifact |
|---|---|
| `GET /api/export/tags.json` | Ignition tag import JSON — one folder per device, OPC tags with `opcItemPath` like `[Stress01]HR1`, `[Stress01]HRI101`, `[Stress01]HRF201`, `[Stress01]C1` |
| `GET /api/export/tags.csv` | Flat manifest: device, tag name, type, Modbus address, OPC path |
| `GET /api/export/devices.json` | Device list: name, hostname, port, unit id, tag count |
| `GET /api/export/ignition_setup.py` | Jython script for Ignition: creates every device via `system.device.addDevice(deviceType="ModbusTcp", deviceProps={"hostname": ..., "port": ...})` and every tag via `system.tag.configure`. Paste into Designer Script Console / run as a gateway script. Idempotent-ish: re-running overwrites tags (collision policy `o`) and skips devices that already exist. |
| `GET /api/export/tag-groups.zip` | Ignition 8.3 tag-group resources for `Stress_100ms` / `Stress_250ms` / `Stress_500ms`: an `external/ignition/tag-group/<provider>/<GroupName>/` tree of `config.json` + `resource.json` files, plus a README. Tag groups cannot be created via the 8.3 REST API or scripting — unzip, copy the `external/` tree into `<gateway>/data/config/resources/`, restart or scan the gateway config, and the groups load as immutable config. Install before importing tags. |
| `GET /api/export/bundle.zip` | All of the above (including the tag-group files under `tag-groups/`) + a README with the manual fallback steps |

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
Every generated tag also carries `"tagGroup": <config tag_group>` —
the fast polling group it subscribes through (see Configuration).
The group must exist on the gateway before the tags are imported;
install it from `tag-groups.zip`.

## Errors

Standard HTTP codes; error body: `{"error": "<message>"}`.
Invalid config (e.g. port range collision with the web port, tag count
< device count) → `400` with the specific problem.
