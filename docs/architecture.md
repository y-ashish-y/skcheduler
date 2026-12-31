# Architecture and contracts

This file is the contract between `core`, `daemon`, `desktop` and `tests/e2e.py`. Keep it accurate when code moves.

## Binaries and entry points

- `skcheduler.daemon.main` -> `build/skchedulerd`
  - `skchedulerd serve --data-dir DIR --port PORT [--admin-key KEY]`
  - `skchedulerd key create --data-dir DIR --title TITLE` prints one admin API key
  - `skchedulerd export --data-dir DIR FILE`
  - `skchedulerd import --data-dir DIR FILE`
  - `skchedulerd version`
  - Running with no subcommand behaves as `serve`, with flags `--data-dir` (default `$XDG_DATA_HOME/skcheduler`) and `--port` (default `3012`).
- `skcheduler.desktop.main` -> `build/skcheduler`
  - `skcheduler [--api URL] [--api-key KEY] [--data-dir DIR]`
  - If `--api-key` is omitted it reads `DIR/ui.key`. The desktop binary does not start or manage a daemon; if the API is not reachable it shows a connection error and Retry.
- Linux bundle (`scripts/build-linux.sh`): `bin/skcheduler` is a shell launcher that probes `127.0.0.1` ports 3012–3023 for a running local `skchedulerd`, otherwise starts the sibling `bin/skchedulerd` (`serve --data-dir DIR --port PORT`) on the first free port and waits for it, then runs `bin/scheduler.bin --api URL --data-dir DIR "$@"`. It stops a daemon it started when the window exits and leaves an already-running daemon running. `bin/skchedulerd` wraps `bin/skchedulerd.bin`.
- `core/` has no process, network or UI code. Both binaries depend on it.

All defaults are loopback-only. `skchedulerd` writes `ui.key` (a generated admin API key) into the data dir at startup and on `key create`; newly created files use mode 0600.

## Local storage

Data dir default: `$XDG_DATA_HOME/skcheduler` or `~/.local/share/skcheduler`, created with `std.sys.Fs.make_dir_all` (umask-dependent, no forced mode).

- `skcheduler.db` — SQLite database via `sql.sqlite`, table `records(ns TEXT NOT NULL, id TEXT NOT NULL, json TEXT NOT NULL, PRIMARY KEY(ns, id))` and `meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)`. Record namespaces: `event`, `category`, `plugin`, `api_key`, `activity`, `history` (completed jobs), `cursor` (per-event scheduler cursor, id = event id), `settings` (ids `settings`, `scheduler_enabled`, `base_app_url_explicit`). Queue, pending and active jobs are memory-only and not written to the database.
- `logs/jobs/<job_id>.log` — job logs, created at job launch.
- `ui.key` — desktop/API admin key, mode 0600 when created.
- `runtime.json` — written atomically by the daemon on its first tick after binding (retried on failure): `{version, pid, port, api_url, mcp_url, protocol_version}` (never the API key), so clients can find the launcher-selected port.

Job state: active, pending and queued jobs live only in daemon memory and are not persisted or reconciled across restarts. Child processes are spawned with their own process group (`own_group = true`), so they may outlive a daemon crash.

## Core types (JSON field names follow Cronicle v1)

All events and job payloads use Cronicle's snake_case names. Timestamps are epoch seconds (numbers, milliseconds as fractional), booleans are JSON booleans, numeric flags may also arrive as `0`/`1`.

### Event

```json
{
  "id": "8 hex chars", "title": "Daily report", "enabled": true,
  "category": "general", "plugin": "shell", "target": "local",
  "timing": {"minutes": [0]}, "timezone": "UTC",
  "params": {"script": "echo hi"},
  "algo": "random", "multiplex": false, "stagger": 0,
  "catch_up": false, "detached": false, "queue": false, "queue_max": 0,
  "chain": "", "chain_error": "", "chain_disabled": false,
  "max_children": 1, "timeout": 0, "retries": 0, "retry_delay": 0,
  "cpu_limit": 0, "cpu_sustain": 0, "memory_limit": 0, "memory_sustain": 0,
  "log_max_size": 0, "notify_success": "", "notify_fail": "", "web_hook": "",
  "notes": "", "created": 0, "modified": 0, "username": "admin",
  "api_key_id": "", "api_title": ""
}
```

- `timing` omitted/null means on-demand only. `{}` means every minute. Every present dimension is an inclusive list; omitted dimension = all. Dimensions: `years`, `months` 1-12, `days` 1-31, `weekdays` 0-6 (Sunday=0), `hours` 0-23, `minutes` 0-59. All dimensions are ANDed (Cronicle semantics, not POSIX cron's day/weekday OR).
- `timing` accepts an extra `"crontab"` string on create/update input as convenience; convert via Cronicle-ish crontab import (5 fields, plus optional leading seconds rejected clearly).
- Default values: `enabled=true`, `category="general"`, `plugin="shell"`, `target="local"`, `timezone=UTC` fallback to local, `algo="random"`, `max_children=1`, numeric limits 0, strings empty, flags false.
- `target` is accepted for API compatibility but only `"local"`, the local hostname, or Cronicle's default group ids (`"all"`, `"primary"`, `"main"`) resolve locally; anything else fails with `code: "target"`.

### Category

`{"id","title","enabled":true,"description","max_concurrent":0,"color":"","notify_success":"","notify_fail":"","web_hook":"","cpu_limit":0,"cpu_sustain":0,"memory_limit":0,"memory_sustain":0}`. Seed `general` (title `General`, enabled). `max_concurrent: 0` means unlimited. Category default resource limits apply to events when the event's value is 0; category notification defaults apply when event fields are empty.

### Plugin

`{"id","title","enabled":true,"executable","params":[{"id","label","type","value","menu","size"}],"cwd":"","uid":"","notes":"","created","modified","username":"admin"}`. Parameter `type` is one of `text`, `textarea`, `checkbox`, `menu`, `hidden`. Seeds: `shell` (`Shell Plugin`, executable `builtin:shell`, default param `script`) and `http` (`HTTP Request Plugin`, executable `builtin:http`, params `method`, `url`, `headers`, `data`, `timeout`, `follow_redirects`). If a plugin's `executable` is a real path/argv, the daemon spawns it directly (no shell); `builtin:*` names are handled in `daemon/runner.blood`.

### Job

A job is launched from an event. Fields: all copied event fields, plus:

```json
{
  "id": "j + 10 base36-ish chars", "event": "<event id>", "event_title": "...",
  "category_title": "...", "plugin_title": "...", "hostname": "local hostname",
  "command": "exact command line", "params": {...}, "now": 1700000000,
  "source": "Scheduler" | "Manual (admin)" | "API (<key title>)",
  "pid": 1234, "log_file": "/abs/logs/jobs/j....log", "log_file_size": 0,
  "time_start": 1700000000.123, "time_end": 0, "elapsed": 0,
  "complete": false, "status": "queued"|"active"|"complete"|"failed"|"aborted"|"launch_failure",
  "code": 0, "description": "", "progress": 0,
  "perf": "", "attempts": 0, "retries_left": 0,
  "cpu": {"min":0,"max":0,"total":0,"count":0,"current":0},
  "mem": {"min":0,"max":0,"total":0,"count":0,"current":0}
}
```

Completed jobs are stored in `history` and returned by `get_job_status` (active jobs, queue entries and history all resolve). `code: 0` is success, `code: "aborted"`/999 style is represented as integer 999 plus `description`; `aborted: true` when aborted by API/timeout/resource limit. `perf` is Cronicle's query-string form `scale=1&total=1.2&...`.

### Timing and cursors

- Scheduler tick fires matching events once per matching wall-clock minute, in each event's IANA timezone. DST gaps skip nonexistent local times; DST folds fire once for the matching local time. Store the event's internal cursor (`cursor` record with id = event id, epoch seconds of the last processed minute) in that timezone's timeline.
- `catch_up`: on each scheduler pass, every matching minute between the previous cursor (exclusive) and the current minute (inclusive) is queued as a pending job, up to 200 minutes per event per pass; if the cap is reached the cursor advances only to the last queued minute so the rest is collected on the next pass. Without `catch_up`, only the current matching minute fires; a missed minute is skipped and an activity warning is logged. Manual aborts/timeouts/plugin failures do not re-run as catch-up.
- Time Machine = update the event's `cursor` record through `update_event` extra field `cursor` (epoch seconds, interpreted in event timezone); `get_event` returns `cursor_ts` and `cursor_time` (RFC3339 in event tz) for UI.

### Plugin protocol

The daemon spawns the executable directly with `std.sys.spawn_io` and pipes one compact JSON line to stdin:

`{"id","hostname","command","event","now","log_file","params"}`

plus event fields (`catch_up`, `timeout`, `chain`, `chain_error`, etc.). Environment = current env + uppercase params (`key` -> `KEY`, non-alphanumeric -> `_`) + `CRONICLE=0.1.2`, `JOB_ID`, `JOB_EVENT`, `JOB_EVENT_TITLE`, `JOB_PLUGIN`, `JOB_PLUGIN_TITLE`, `JOB_CATEGORY`, `JOB_CATEGORY_TITLE`, `JOB_HOSTNAME`, `JOB_COMMAND`, `JOB_NOW`, `JOB_LOG`, `JOB_TIME_START`, `JOB_SOURCE`, `JOB_TIMEOUT`, `JOB_RETRIES`, `JOB_RETRY_DELAY`, `JOB_CATCH_UP`, `JOB_DETACHED`, `JOB_MULTIPLEX`, `JOB_CHAIN`, `JOB_CHAIN_ERROR`, `JOB_WEB_HOOK`, `JOB_NOTES`, `JOB_NOTIFY_SUCCESS`, `JOB_NOTIFY_FAIL`, `JOB_CPU_LIMIT`, `JOB_CPU_SUSTAIN`, `JOB_MEMORY_LIMIT`, `JOB_MEMORY_SUSTAIN`, `JOB_TIMEZONE`, and `JOB_STAGGER`.

Stdout: newline-delimited JSON objects update the job: `{"progress":0.5}`; `{"perf":{...} | "a=1&..."}`; `{"chain":"<event id>"}`, `{"chain_error":"..."}`; `{"complete":1,"code":0,"description":"Success!"}` marks completion. Non-JSON stdout/stderr lines are appended to the log. After `complete`, the daemon stops accepting updates; the process is allowed a short grace period, then killed if still alive. If the process exits without a `complete` line, exit code 0 means success; non-zero means failure with the exit code and stderr tail. Shell plugin: param `script` (string), run with `/bin/sh -c` in cwd, exit code determines completion; forwards stdout/stderr to log. HTTP plugin: method/url/headers/data/timeout/follow_redirects (HTTP errors = non-zero). A lightweight native HTTP helper handles it; if unavailable, fail clearly.

### Job control

- Before launch, concurrency checks: active jobs for event `< max_children` and for category `< max_concurrent`; category/plugin/event enabled; global `max_jobs` setting. If blocked: with `queue` and queue length `< queue_max` (0 = unlimited) append to queue and return job id; else error/activity log; with `catch_up`, keep cursor and queue the minute if queue allowed, else retry on later ticks.
- `run_event` returns `{code:0, ids:[job_id], queue:<n>}`; even queued jobs get an id and appear in queue/upcoming.
- Retries: on non-zero plugin result and `retries_left > 0`, decrement and relaunch after `retry_delay` seconds (job id stays the same; attempts increments; elapsed includes retries; total timeout spans retries). Aborts and timeouts are not retried.
- Timeout (`timeout > 0`) and resource limits (CPU %, memory bytes, log bytes with sustain seconds) abort the process tree (`kill -TERM`, short grace, `kill -KILL`), mark aborted and do not retry.
- Abort API: running jobs get terminated; queued jobs are removed; returns error `no_such_job` for completed/unknown.
- On completion with success, chain to event `chain`; on failure, chain to `chain_error` (if enabled and target exists; skip quietly if disabled). Plugin may override `chain`/`chain_error` before complete.
- At job start and completion, POST JSON to `job.web_hook` (or settings `universal_web_hook`); action `job_start`/`job_complete`/`job_launch_failure`; fields per Cronicle (id, event, event_title, category, category_title, plugin, plugin_title, hostname, time_start/time_end, elapsed, code, description, perf, params, source, text, job_details_url, edit_event_url, base_app_url, log_file_size). Custom headers suffix ` [header: Name: Value]` is parsed (at least one header). Failures are logged to activity and do not fail the job.
- Email: when SMTP settings configured, send success/fail notifications to event/category/notify lists. Tests use a local SMTP capture server; if SMTP is unconfigured, skip silently (activity debug only).

## REST API

Base: `http://127.0.0.1:<port>`. Paths `/api/app/<name>/v1` (and `/api/app/<name>`). GET and POST both accepted everywhere; params may come from query string and/or JSON body (JSON body wins). Auth: `X-API-Key` header, `api_key` query or JSON body. `status` requires no key. Errors are HTTP 200 with `{"code":"<short_code>","description":"..."}`; success has `"code":0`. Unknown route: HTTP 404 JSON `{"code":"no_route",...}`. Do not send permissive CORS headers.

Response conventions:
- `get_schedule` -> `{code:0, rows:[Event...], list:{page_size, first_page, last_page, length, type:"list"}}`
- `get_event` -> `{code:0, event, jobs:[active job...], queue:<n?>}`
- `create_event` -> `{code:0, id}`; accepts all event fields; validates title nonempty, enabled, category exists, plugin exists, timing values, timezone valid; `id` optional custom 8-char hex. Fails `code:"validation"` (or field-specific descriptive code) with HTTP 200.
- `update_event` -> `{code:0}`; merges provided fields; `id` required; supports `cursor` extension.
- `delete_event` -> `{code:0}`; fails `code:"active_jobs"` if active jobs exist.
- `get_history` / `get_event_history` -> `{code:0, rows:[Job...] newest first, list:{length}}`; offset/limit query/body, defaults 0/50.
- `run_event` -> id or title; per-run overrides `params` (merged over saved event params, hidden params not overrideable, `script` param NEVER overridable), `now`, `timeout`, `retries`, `retry_delay`, `cpu_limit`, `cpu_sustain`, `memory_limit`, `memory_sustain`, `log_max_size`, `notify_success`, `notify_fail`, `web_hook`, `notes`, `target`; `source` = `API (<key title>)`; returns `{code:0, ids:[...]}` (+ `queue` count if event has queue). Fails `code:"no_such_event"` etc.
- `get_job_status` -> `{code:0, job}`; looks in active, queue, history.
- `get_active_jobs` -> `{code:0, jobs:{id: job, ...}}` (active only).
- `update_job` -> `{code:0}`; allowed keys: title, timeout, retries, retry_delay, chain, chain_error, notify_success, notify_fail, web_hook, cpu_limit, cpu_sustain, memory_limit, memory_sustain, log_max_size. Unknown key fails `code:"validation"`.
- `update_jobs` -> selectors top-level (event/category/plugin/id, empty = all active), `updates` object validated like update_job; returns `{code:0, count}`.
- `abort_job` -> `{code:0}`; `id` required.
- `get_master_state` -> `{code:0, state:{enabled:1|0}}`; `update_master_state` requires `enabled` 0/1 -> `{code:0}`; persisted in the `settings` records namespace (`scheduler_enabled`).
- `status` -> `{code:0, version:"0.1.2", hostname, ip:"127.0.0.1", pid, time, uptime, tick_age, cpu, mem}`.

Additional local API used by the desktop UI (same auth and error shape):
- Categories: `get_categories` -> `{code:0, rows:[Category...]}`; `create_category` (requires title; returns `{code:0, id}`), `update_category` (id + fields), `delete_category` (fails `category_in_use` if events or defaults reference it; `general` cannot be deleted).
- Plugins: `get_plugins` -> `{code:0, rows:[Plugin...]}`; `create_plugin`, `update_plugin`, `delete_plugin` (fails `plugin_in_use` if events reference it; seeds cannot be deleted).
- Activity: `get_activity` -> `{code:0, rows:[{id,time,type,description,username,ip,details}...] newest first, list:{length}}`; offset/limit. Writes happen on every mutation and job completion.
- Queue: `get_queues` -> `{code:0, queues:{event_id:[job ids...]}, rows:[queued jobs...]}`; `flush_queue` (id event id or omitted all) -> `{code:0}`.
- Logs: `get_job_log` -> `{code:0, id, log, size, offset}`; params `id`, optional `offset`, `limit` (default whole file capped 2 MiB); supports active+history.
- Stats: `get_event_stats` -> `{code:0, event, stats:{total, success, fail, success_rate, avg_elapsed, avg_cpu, avg_mem, avg_log_size, last_result, last_run}, history:[last 50 job summaries]}`.
- Dashboard: `get_dashboard` -> `{code:0, stats:{events,categories,plugins,jobs_completed_today,jobs_failed_today,success_rate,active_jobs,queued_jobs}, active:[job...], upcoming:[{id,title,category,plugin,time,scheduled_time,countdown}...], queues:{...}}`.
- API keys: `get_api_keys` -> `{code:0, rows:[ApiKey...]}`; `create_api_key` (title, optional key 32 hex, enabled, privileges, description; returns `{code:0, id, key}`), `update_api_key`, `delete_api_key` (cannot delete last enabled admin key; cannot delete the key used for the call).
- Settings: `get_settings` -> `{code:0, settings:{...}}`; `update_settings` merges provided keys; allowed: `smtp_hostname`, `smtp_port`, `smtp_user`, `smtp_pass`, `smtp_tls`, `email_from`, `base_app_url`, `universal_web_hook`, `max_jobs`, `list_row_max`, `job_data_expire_days`, `default_timeout`, `default_env`. Settings persist in the `settings` records store and survive restarts; SMTP credentials stay server-side (never returned in `get_settings` except as `smtp_pass_set: true`). `base_app_url` defaults to `http://127.0.0.1:<actual-listen-port>` at startup unless the user saved/imported an explicit URL; saving an empty `base_app_url` clears back to auto. The scheduler master state (`settings` / `scheduler_enabled`) also persists across restarts.
- Convenience jobs: `get_job_log`. UI can compose everything else from these public/private endpoints.

API key object: `{key, title, description, enabled, privileges:{admin:bool, create_events, edit_events, delete_events, run_events, abort_events, state_update, job_read_only}, created, username:"admin"}`. Admin key has admin true; checks accept admin for all privileges. Cronicle seed admin key printed to `ui.key`.

## Local MCP endpoint

The same loopback daemon that serves the REST API also serves a local MCP server for agents (not an xyOps feature). It uses Blood 0.0.28's `pkg/mcp` core and `pkg/mcp/http` Streamable HTTP server in `ModernOnly` mode; `daemon/mcp.blood` only adds the skcheduler tool catalog, argument validation, API-key auth, rate limit and dispatch bridge. The client check (`tools/mcpcheck`, built as `build/mcp-check` and bundled as `bin/mcp-check`) uses Blood's `pkg/mcp/http.Client`; no Python MCP SDK is required.

- Endpoint: `POST http://127.0.0.1:<port>/mcp`. `GET`/`DELETE` return `405`.
- Protocol: **MCP 2026-07-28** — stateless Streamable HTTP, per-request `_meta`, `server/discover`, no sessions/SSE, JSON responses; `pkg/mcp/http` validates `Origin`/`Host`, duplicate and mirrored headers, `Content-Type: application/json`, `Accept: application/json, text/event-stream`, and advertises only `2026-07-28`. Handshake-era versions (`2025-06-18` / `2025-11-25`) are not supported over HTTP.
- Auth: same skcheduler API keys — `Authorization: Bearer <key>` (preferred) or `X-API-Key`. `ui.key` is the admin key. Existing action handlers enforce API key privileges. Missing/invalid key -> `401`.
- Security: loopback only; `Origin`, if present, must be a loopback origin (`localhost`/`127.0.0.1`/`[::1]`) else `403`. No CORS. Rate limit 300 requests/minute per daemon -> `429`. Only schedule/job/log tools are exposed; settings, API keys, plugins and categories are not.
- Discovery: `runtime.json` (above) carries `mcp_url` and `protocol_version`. Launcher picks 3012–3023 (default `3012`).
- Tools (10): schedules (tasks/events) — `list_schedules`, `get_schedule`, `create_schedule`, `update_schedule`, `delete_schedule`, `run_schedule`; jobs (runs) — `list_jobs`, `get_job`, `get_job_log`, `abort_job`. Shell scripts go in `params.script`, or `create_schedule`/`update_schedule` accept `script_path` (absolute or `~/...` UTF-8 file, max 1 MiB, shell plugin only, not combined with `params.script`) which the daemon reads into `params.script`; on update without `params`, existing non-script params are preserved. Path/conflict errors use `validation`; file read/size/UTF-8 errors use `script_file`. Timing accepts Cronicle timing dimensions or `{"crontab":"..."}`. `get_job_log` supports `offset`/`limit` paging (default 64 KiB page, max 2 MB).
- Errors: validation/business failures (including advertised `inputSchema` violations and bad `params`/timing) are MCP tool results with `isError: true`; protocol failures are JSON-RPC errors produced by `pkg/mcp/http`. HTTP status mapping follows its SEP-2575 rules: `401` auth, `403` origin/host, `405` with `Allow: POST` for `GET`/`DELETE`, `415` non-JSON `Content-Type`, `406` unacceptable `Accept`, `400` for malformed requests and header/version/`_meta` errors (`-32020`, `-32022`, `-32600`, `-32700`), `404` for unknown methods (`-32601`), `429` rate limit, `202` accepted notifications, and `200` for results and in-band tool or JSON-RPC errors. Notifications are validated for version/`_meta` consistency but 2026-07-28 requires no routing header on them.
- Log paging returns UTF-8-safe chunks: byte offsets snap to character boundaries, a requested offset inside a multi-byte character is returned as its effective snapped offset, and at least one whole character is returned when `limit > 0`. Non-UTF-8 logs are decoded lossily.

## Desktop UI (minimum contract)

Single native window, dark theme, sidebar: Dashboard, Schedule, Jobs, Categories, Plugins, Activity, API Keys, Settings. Header shows scheduler on/off toggle and connection status.

- Dashboard: stat cards, Active Jobs table with Abort, Queued jobs with Flush, Upcoming 24h.
- Schedule: event rows (enabled toggle, title, timing summary, category, plugin, status, Run, Edit, History, Delete) + New Event.
- Event editor (drawer or full page): title, enabled, category, plugin, timing builder (hour/minute at least, plus days/weekdays/months/year lists and crontab import field), timezone, plugin params (line-by-line script editor for shell with a **Choose File** modal picker that browses folders, accepts a typed absolute/`~/...` path, and loads UTF-8 files up to 1 MiB with CRLF normalized to LF), concurrency/timeout/retries/queue/catch-up/detached/limits/chain fields, notes, Save / Run Now / Cancel. Validation errors shown.
- Jobs: tabs Active / Completed / Queue; completed opens detail with log (from get_job_log), code/description, elapsed, CPU/memory, perf; live refresh while active; Abort.
- Categories: list + create/edit/delete.
- Plugins: list + create/edit/delete with params schema, executable, cwd/uid/notes.
- Activity: list with refresh.
- API Keys: list + create (shows key once or in list) / toggle / delete.
- Settings: scheduler, SMTP, webhook, base URL, max jobs, retention.
- MCP (sidebar, below Settings): endpoint URL (`<api-base>/mcp`), protocol 2026-07-28, auth header, API key with hide/show toggle, discovery file path, and setup configs for Claude Code (`.mcp.json`), Codex CLI (`config.toml`), OpenCode (`opencode.json`, `mcp.servers` remote entry with `oauth: false`) and any other Streamable HTTP MCP client.
- Brand: the sidebar header paints the **Cron Prompt** mark natively from `assets/brand/sidebar-mark.svg`'s 32-unit grid (`brand_mark`/`brand_paint` in `desktop/style.blood`: 270° gradient arc from 3 to 12 o'clock, trigger dot at 1:30, rounded terminal chevron). `assets/brand/app-icon.svg` is the 64px full-color icon and is copied into the Linux bundle as `skcheduler.svg` for the desktop entry/icon theme; `assets/brand/tray-icon.svg` is the 24px monochrome `currentColor` glyph (the Blood `ui` host has no tray surface yet).
- Use no xyOps features or branding. Keep errors visible (toast/banner).

UI must still build/run if daemon is down: show connection error and a Retry button; do not trap.

## Test contract

`tests/e2e.py` (stdlib only): starts `build/skchedulerd` with a temp data dir and free port plus known `--admin-key`, exercises public API over HTTP, runs shell scripts from temp dir, asserts the features listed in its own docstring; scenario 15 probes the MCP transport/protocol with stdlib HTTP (including `script_path` create/update and file errors), and scenario 16 runs `build/mcp-check --url ... --key ...` (Blood `pkg/mcp/http.Client`) against the live endpoint. It must leave no processes behind. Build `build/mcp-check` with `./scripts/blood-ui.sh build skcheduler.mcpcheck.main -o build/mcp-check` or `./scripts/build-linux.sh` before running the suite. Desktop tests cover the Choose File picker flow (open via button, path navigation, folder browsing, file load, error handling) headlessly with a temp dir.

## Implementation notes (v0.1.2)

- `skchedulerd` is single-threaded around `http.serve_with(..., tick_ms: 100)`: the HTTP API and the tick both run on the server reactor. Shared JSON state lives in one `Shared<Mutex<SharedState>>`. Linear `IoChild` handles live in a tick-owned `Vec.new_linear<Active>()` in `main.blood` and never inside the mutex state. Helpers are split across `daemon/state.blood`, `daemon/storage.blood`, `daemon/engine.blood`, `daemon/runner.blood`, `daemon/supervisor.blood` and `daemon/api.blood`.
- Pending jobs are admitted on each tick in FIFO order: start if capacity allows, queue when the event has `queue`/`catch_up` (or was already queued) and `queue_max` permits, otherwise record a failed `999` launch. Retries go back to pending with `next_attempt_at`.
- Resource limits scan `/proc` every 500 ms and sum CPU ticks (`utime`+`stime`+`cutime`+`cstime`) and RSS bytes (`statm`) across the job's entire process group (`pgrp == job.pid`, including children/grandchildren spawned by shell scripts). CPU is percent of one core; memory is resident bytes. Sustain windows are honoured, and abort/timeout kills the whole process group.
- Webhooks and SMTP use `curl` as a subprocess (bounded with `--max-time`), so the daemon needs no TLS stack of its own. The HTTP Request plugin is a generated POSIX shell helper using `curl`, invoked as the executable for `builtin:http`.
- Script file loading is shared in `core/scriptfile.blood`: `script_file_resolve` expands `~/` and rejects relative paths; `script_file_read` checks existence, non-directory, 1 MiB limit, non-empty, NUL bytes and UTF-8, then normalizes CRLF to LF. Both the desktop picker and the MCP `script_path` bridge call it.
- The daemon writes `<data-dir>/runtime.json` on start (`version`, `pid`, `port`, `api_url`, `mcp_url`, `protocol_version`; no API key). The MCP endpoint is served by Blood's `pkg/mcp/http` (`Server.Config.era = .ModernOnly`), with the skcheduler tool catalog, schema validation, auth and rate limit in `daemon/mcp.blood`. The workspace pins Blood 0.0.28. The desktop reads `<data-dir>/ui.key` and the API base URL; the bundle launcher (`bin/skcheduler` in `dist/`) auto-starts/reuses `skchedulerd` on a free loopback port 3012–3023 and stops a daemon it started when the window exits. A daemon started separately is reused and left running.
- All domain validation, timezone checks and SQLite writes happen inside the daemon process. SQLite uses WAL, `trusted: true` for the local data file, and the record store schema above. History is trimmed using `list_row_max`; records older than `job_data_expire_days` are removed at startup.
- On Linux, `desktop/window_backend.c` clears `WAYLAND_DISPLAY` at startup when `DISPLAY` is also set, making the Blood `ui` host use X11/XWayland so compositors that do not implement `xdg-decoration` (such as GNOME) provide native minimize, maximize and close window controls.
