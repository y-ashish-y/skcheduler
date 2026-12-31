# Cronicle v1 parity checklist

Reference: Cronicle v1 `v0.9.150` (`e47e3dbbce82a87b4682e4dd7a81a6409dc3e30c`). Scope: single-machine desktop parity. Nothing here comes from xyOps.

Status: `done`, `partial` (working with a listed limitation), or `excluded` (out of scope by design).

## Scheduling and events

| Feature | Status | Notes / verification |
|---|---|---|
| Event CRUD through API and UI | done | `tests/e2e.py` scenario 04; desktop Schedule + editor |
| Enable/disable events | done | UI toggle + `update_event`; E2E 04 |
| Cronicle timing dimensions (years/months/days/weekdays/hours/minutes, AND semantics) | done | `core/timing_tests.blood`; API and UI editor use the same parser |
| IANA timezones, DST gap/fold behaviour | done | `core/timing_tests.blood` (UTC, America/New_York, spring-forward/fall-back) |
| One-minute scheduler ticks and cursor | done | E2E 13 real-minute tick; daemon tick supervisor |
| Run-now (enabled, disabled, and on-demand events) | done | `run_event` ignores event.enabled; UI Run Now; E2E 05/07 |
| Run-now with custom job clock (`now`) | done | E2E 05 (`JOB_NOW` override) |
| Crontab import | done | `core.crontab_to_timing`; UI "Import crontab"; API accepts `timing: {"crontab": "..."}` |
| Run-all / catch-up mode | done | `scheduler_tests.blood` (queues every missed matching minute); runtime queues catch-up jobs |
| Event Time Machine (cursor edit) | partial | `update_event {cursor}` + persisted cursor; returned cursor not surfaced in UI yet; no editor control |
| Event concurrency (`max_children`) | done | E2E 09 |
| Category concurrency | done | `state_can_start` + `state.blood` admission tests; used by the launcher tick |
| Queue / queue limit / flush queue | done | E2E 09 (queue, serialized execution, `flush_queue`); `queue_max` enforced at admission |
| Timeout | done | E2E 08 (kills plugin and grandchild); runtime re-checks every 100 ms |
| Retries and retry delay | done | E2E 07 (fails once then succeeds); `retry_delay` schedules a later pending retry |
| Abort job | done | E2E 08; active process group aborted via `IoChild.abort` |
| CPU / memory / log-size limits with sustain | done | CPU/RAM limits sum across the entire job process group (`pgrp == job.pid`, including shell children/grandchildren) via `/proc` every 500 ms; log-size uses `stat` (works with non-UTF-8 logs). Verified by E2E 08 (child process RSS cap + binary log cap) |
| Detached jobs | partial | `detached` flag, env and UI control are stored/passed; children survive a daemon crash, but restart reconciliation of detached job state is not implemented |
| Success / failure chain reactions | done | E2E 07 (`chain` and `chain_error` target jobs) |
| Per-event and universal webhooks | done | E2E 10 (`job_start`/`job_complete`, custom `[header: ...]`); universal webhook fallback and launch-failure payloads implemented |
| SMTP success/fail notifications | done | local SMTP capture check (subject + recipients); `curl`-backed SMTP/SMTPS; success/fail recipients |
| Event notes | done | Stored, returned, shown in editor, passed as `JOB_NOTES` |

## Plugins and jobs

| Feature | Status | Notes / verification |
|---|---|---|
| JSON plugin stdin/stdout protocol | done | E2E 06 (JSON job line in, progress/perf/complete out) |
| Progress updates | done | JSON progress + shell `NN%` shorthand; progress reaches 1 on completion |
| Performance metrics | done | E2E 06; object or query-string forms normalized to key=value string |
| Completion code/description | done | E2E 06/07 |
| Non-JSON stdout/stderr captured to log | done | E2E 05/06; every byte is appended to the job log |
| Plugin parameters, defaults, env variables | partial | Defaults, event values and upper-case env names work (E2E 05). Hidden parameters are not locked to defaults, and undeclared params are not stripped on `run_event` |
| `JOB_*` / `CRONICLE` environment | done | E2E 05/07; full set built in `runner.build_job_env` |
| Working directory and run-as user | done | `cwd` applied to the spawned command; non-empty `uid` wraps the command with `/usr/sbin/runuser -u` (needs the privilege to switch user) |
| Built-in Shell plugin | done | E2E 05/08; scripts are written as files so shebang languages work (verified with Python scripts in resource-limit checks). Editor supports loading a script from a local file via **Choose File** (folder browser + typed path, UTF-8 <= 1 MiB); MCP mirrors this with `script_path` on `create_schedule`/`update_schedule` (verified by desktop picker test, E2E 15 and mcp-check) |
| Built-in HTTP Request plugin | partial | Methods, URL, headers, body, timeout, redirects and success/error regex verified against a local HTTP server. SSL-cert bypass and Cronicle HTTP `chain_data` propagation/placeholder expansion are not implemented |
| Plugin chain overrides / job update messages | partial | Plugin JSON `chain` / `chain_error` overrides work; `update_job` / `update_jobs` API works; in-band plugin `update_job` control is not handled |
| Live job log, elapsed, CPU/memory fields | done | CPU/RAM summed across the job process group from `/proc` every 500 ms; log endpoint reads live files; UI refreshes active views |
| Completed jobs history and event history | done | E2E 05/14; newest-first pagination |
| Event stats (last 50, averages, success rate) | done | Verified manually via API; desktop Event Stats screen |
| Activity log | done | Mutations, scheduler toggles and job completions recorded; `get_activity` newest-first; UI screen |
| Retention (`list_row_max`, `job_data_expire_days`) | done | History trimmed in memory and SQLite; expiry applied on startup; activity capped |

## Administration, API and desktop

| Feature | Status | Notes / verification |
|---|---|---|
| Categories CRUD, defaults, colour | done | API checked; colour/default limits stored and applied; desktop Categories screen |
| Plugins CRUD and parameter schema editor | done | API + desktop Plugins screen (id/label/type/value rows) |
| API keys, active/disabled, privileges | done | E2E 12; full CRUD + privileges API; desktop list/create/disable/delete (editing privileges of an existing key is API-only) |
| Scheduler on/off state | done | E2E 11; desktop header toggle |
| Settings (SMTP, webhook, base URL, limits, env) | done | API checked; SMTP password never returned; desktop Settings screen; `base_app_url` defaults to the actual loopback listen port (including launcher-picked ports); settings and scheduler master state persist across restart (E2E 14) |
| Documented `/api/app/*/v1` calls | done | E2E 01-14 exercise status, schedule, events, histories, run, job status/active, update_job/update_jobs, abort, master state, logs, queues, categories/plugins/keys/settings; E2E 15 covers the local MCP endpoint |
| Localhost-only binding, API key auth | done | `http.serve_with` loopback only; header/query/body key forms; disabled and restricted keys rejected (E2E 02/12) |
| Backup export/import | done | `skchedulerd export FILE` / `import FILE`; JSON bundle of events/categories/plugins/keys/settings (no history/logs), verified by round-trip into a fresh data dir |
| Desktop UI screens | done | Dashboard, Schedule, Event editor, Jobs (active/completed/queue + detail/log), Event Stats, Categories, Plugins, Activity, API Keys, Settings, MCP (sidebar setup screen with Claude Code/Codex/OpenCode/generic configs and API-key hide/show). Refreshed native design system: layered dark surfaces, indigo accent, Inter-style system sans + monospace numerals, custom vector icons, the **Cron Prompt** brand mark painted natively in the sidebar header, grouped sidebar with connection footer, header scheduler pill + Refresh (R) + New Schedule (N) shortcuts, KPI hierarchy, balanced operations panels and empty states. Shell scripts use a line-by-line editor with a **Choose File** modal picker rather than a single textarea; Time Machine control is not exposed |
| Linux packaging | done | `scripts/build-linux.sh` builds `dist/skcheduler-linux-x86_64.tar.gz` with both binaries, wgpu-native, desktop entry, the new `skcheduler.svg` app icon (from `assets/brand/app-icon.svg`) and per-user `install.sh`; launcher auto-starts/reuses `skchedulerd` on a free loopback port and cleans up the daemon it started (verified) |
| Local MCP endpoint | done | `POST /mcp` on the daemon, implemented with Blood 0.0.28 `pkg/mcp` + `pkg/mcp/http` (ModernOnly, MCP 2026-07-28, stateless Streamable HTTP, JSON, per-request `_meta`, `server/discover`, no sessions/SSE); 10 schedule/job/log tools with `params.script` or `script_path` (local UTF-8 file loaded by the daemon, shell plugin only, max 1 MiB) shell scripts and Cronicle timing or `{"crontab":"..."}`; same API keys (`Authorization: Bearer` / `X-API-Key`, privileges enforced); loopback-only, Origin/Host checks, no CORS, 300 req/min; `<data-dir>/runtime.json` discovery; tool errors as `isError` results. Verified by E2E 15 and the Blood `pkg/mcp/http.Client` check (`build/mcp-check`, 33 checks, E2E 16). A skcheduler local automation feature, not xyOps |
| Python E2E test | done | `python3 tests/e2e.py`: 16/16 scenarios pass, including real-minute scheduling, raw MCP protocol checks and the Blood MCP client workflow |

## Deliberately excluded

Multi-server workers, server groups and targeting, auto-discovery, primary/backup failover, multiplexing/stagger and server-selection algorithms, user accounts/login/roles/sessions, Couchbase/S3/MySQL storage backends, Cronicle web UI assets, and macOS packaging (Linux-specific process/packaging code is isolated so it can be ported).

Everything unique to xyOps is excluded: visual workflows, monitoring/alerting, incident tickets, satellites, terminals, vaults, buckets, snapshots, marketplace, SSO, Docker, and saved searches.
