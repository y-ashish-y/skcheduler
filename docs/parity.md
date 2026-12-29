# Cronicle v1 parity checklist

Reference: Cronicle v1 `v0.9.150` (`e47e3dbbce82a87b4682e4dd7a81a6409dc3e30c`). Scope selected for skcheduler: single-machine desktop parity. Nothing on this list comes from xyOps.

Status: `done`, `partial`, `deferred` (out of v1 scope), or `todo`.

## Scheduling and events

| Feature | Status | Notes / test |
|---|---|---|
| Event CRUD through API and UI | todo | |
| Enable/disable events | todo | |
| Cronicle timing dimensions (years/months/days/weekdays/hours/minutes, AND semantics) | todo | |
| IANA timezones, DST gap/fold behaviour | todo | |
| One-minute scheduler ticks and cursor | todo | |
| Run-now (enabled, disabled, and on-demand events) | todo | |
| Run-now with custom job clock (`now`) | todo | |
| Crontab import | todo | |
| Run-all / catch-up mode | todo | |
| Event Time Machine (cursor edit) | todo | |
| Event concurrency (`max_children`) | todo | |
| Category concurrency | todo | |
| Queue / queue limit / flush queue | todo | |
| Timeout | todo | |
| Retries and retry delay | todo | |
| Abort job | todo | |
| CPU / memory / log-size limits with sustain | todo | |
| Detached jobs | todo | |
| Success / failure chain reactions | todo | |
| Per-event and universal webhooks | todo | |
| SMTP success/fail notifications | todo | |
| Event notes | todo | |

## Plugins and jobs

| Feature | Status | Notes / test |
|---|---|---|
| JSON plugin stdin/stdout protocol | todo | |
| Progress updates | todo | |
| Performance metrics | todo | |
| Completion code/description | todo | |
| Non-JSON output captured to log | todo | |
| Plugin parameters, defaults, hidden params, env variables | todo | |
| `JOB_*` / `CRONICLE` environment | todo | |
| Working directory and run-as user | todo | |
| Built-in Shell plugin | todo | |
| Built-in HTTP Request plugin | todo | |
| Plugin chaining overrides / `update_job` from job | todo | |
| Live job log, elapsed, CPU/memory fields | todo | |
| Completed jobs history and event history | todo | |
| Event stats (last 50, averages, success rate) | todo | |
| Activity log | todo | |
| Retention (`list_row_max`, `job_data_expire_days`) | todo | |

## Administration and API

| Feature | Status | Notes / test |
|---|---|---|
| Categories CRUD, defaults, colour | todo | |
| Plugins CRUD and parameter schema editor | todo | |
| API keys, active/disabled, privileges | todo | |
| Scheduler on/off state | todo | |
| Settings (SMTP, webhook, base URL, limits, env) | todo | |
| Documented `/api/app/*/v1` calls | todo | |
| Localhost-only binding, API key auth | todo | |
| Backup export/import | todo | |
| Desktop UI screens listed in docs/architecture.md | todo | |
| Linux packaging (binaries, desktop entry, launcher, install script) | todo | |
| Python E2E test | todo | |

## Deliberately out of scope

Multi-server workers, server groups and targeting, auto-discovery, primary/backup failover, multiplex/stagger and server-selection algorithms, user accounts/login/roles/sessions, Couchbase/S3/MySQL storage backends, Cronicle web UI assets, and macOS packaging (seams kept, not shipped). Everything unique to xyOps is excluded: visual workflows, monitoring/alerting, tickets, satellites, terminals, vault, buckets, snapshots, marketplace, SSO, Docker, MCP, saved searches.
