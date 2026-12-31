<img src="assets/brand/app-icon.svg" width="80" height="80" alt="skcheduler logo">

# skcheduler

A Linux desktop task scheduler written in [Blood](https://blood-lang.org) that runs timed and on-demand shell scripts and HTTP requests, with a native GPU UI and a local REST/MCP API.

[![Latest release](https://img.shields.io/github/v/release/y-ashish-y/skcheduler)](https://github.com/y-ashish-y/skcheduler/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

![skcheduler dashboard](assets/screenshot-dashboard.png)

[Quickstart](#quickstart--installation) · [How It Works](#how-it-works) · [MCP](#local-api-and-mcp) · [Limitations](#current-limitations--tradeoffs)

## Why This Exists

[Cronicle v1](https://github.com/jhuckaby/Cronicle) reaches End of Life on December 31, 2026. If you liked its scheduling model and plugin protocol for running local jobs, the options left are either bare `cron`/systemd timers (where run history, live logs, manual triggers, aborts, retries, and concurrency limits become ad-hoc wrappers) or heavier multi-node orchestrators built for server fleets.

skcheduler is an independent, single-machine port of Cronicle v1: a single local daemon with SQLite state, on-disk logs, and a native desktop UI. It keeps Cronicle v1's timing semantics, plugin protocol, and `/api/app/*/v1` surface—without Node.js, a web UI, multi-server machinery, or xyOps features.

## Features

- **Cronicle-compatible scheduling:** Cronicle timing dimensions (AND semantics), 5-field crontab import, IANA timezones with DST gap/fold handling, per-event cursors with optional missed-minute catch-up, and on-demand/custom-clock runs.
- **Run control & queueing:** Per-event, per-category, and global concurrency limits, FIFO queueing, retries with delay, timeouts, aborts, and success/failure job chains.
- **Resource limits:** CPU percentage, resident memory (RSS), and log-size limits with sustain windows, sampled from `/proc` every 500 ms.
- **Plugins & protocol:** Built-in Shell (inline or local file with shebang support) and HTTP Request plugins, plus custom executables using Cronicle's stdin/stdout JSON and `NN%` progress protocol.
- **Hooks & alerts:** Per-event, category, and universal webhooks (start, complete, launch failure) with custom headers, plus SMTP notifications via `curl`.
- **Observability:** Live log streaming, active/queued/completed job views, 50-run event stats, activity log, and configurable history retention.
- **Native desktop UI:** Pure Blood GPU UI (no webview) covering schedules, jobs, stats, categories, plugins, API keys, settings, and MCP setup.
- **Local API & MCP:** Loopback Cronicle v1 REST API with scoped API keys, config export/import CLI, and a stateless Streamable HTTP MCP server (`POST /mcp`) exposing 10 schedule, job, and log tools with copy-ready configs for Claude Code, Codex CLI, and OpenCode.

## Quickstart / Installation

The prebuilt bundle targets Linux x86_64. Runtime requirements: a Vulkan-capable graphics stack for the UI (`wgpu-native` is bundled), Wayland or X11, `/bin/sh`, and `curl` on `PATH` (launcher health check, HTTP plugin, webhooks, SMTP). `/usr/sbin/runuser` is needed only when a plugin sets `uid`.

### Prebuilt bundle

Download the tarball from the [latest release](https://github.com/y-ashish-y/skcheduler/releases/latest) or:

```sh
curl -LO https://github.com/y-ashish-y/skcheduler/releases/latest/download/skcheduler-linux-x86_64.tar.gz
tar -xzf skcheduler-linux-x86_64.tar.gz -C /tmp
/tmp/skcheduler-linux-x86_64/install.sh
skcheduler
```

`install.sh` copies the bundle to `~/.local/opt/skcheduler`, symlinks `~/.local/bin/skcheduler` and `~/.local/bin/skchedulerd`, and installs the desktop entry and `skcheduler.svg` under `$XDG_DATA_HOME` (default `~/.local/share`). Override the layout with `SKEDULER_PREFIX` or `SKEDULER_BIN_DIR`; `~/.local/bin` must be on `PATH`.

Run from the extracted tarball without installing:

```sh
/tmp/skcheduler-linux-x86_64/bin/skcheduler
```

The launcher reuses a running `skchedulerd` on ports 3012-3023 (matching `runtime.json` when present), or starts one on the first free port, and stops only a daemon it started when the window exits. Data goes to `$SKEDULER_DATA_DIR`, else `$XDG_DATA_HOME/skcheduler`, else `~/.local/share/skcheduler`.

### Keeping skchedulerd running in the background

Closing the window stops a daemon started by the launcher. To keep `skchedulerd` running independently, run it as a `systemd --user` service in `~/.config/systemd/user/skchedulerd.service`:

```ini
[Unit]
Description=skcheduler local job daemon

[Service]
ExecStart=%h/.local/bin/skchedulerd serve --port 3012
Restart=on-failure

[Install]
WantedBy=default.target
```

Then run `systemctl --user daemon-reload && systemctl --user enable --now skchedulerd`. The desktop app reuses the daemon on port 3012 and leaves it running when the window closes.

### Build from source

Install the Blood 0.0.28 toolchain (pinned by `workspace.blood`), then:

```sh
git clone https://github.com/y-ashish-y/skcheduler.git
cd skcheduler
./scripts/setup-linux-ui.sh
./scripts/build-linux.sh
./dist/skcheduler-linux-x86_64/bin/skcheduler
```

Build dependencies: Clang 19+ (`clang-21` is preferred when present), Vulkan runtime, Wayland/XCB/xkbcommon/FreeType/HarfBuzz/Fontconfig development packages, `bubblewrap`, `unzip`, and `curl`.

`setup-linux-ui.sh` downloads wgpu-native v29.0.1.1 into `~/.local/wgpu-native` and writes `~/.local/bin/wgpu-clang`. `blood-ui.sh` overlays wgpu-native into `/usr/local` inside a private `bwrap` namespace when it is not installed system-wide; no root is required.

### Run the components directly

```sh
./build/skchedulerd serve --data-dir /tmp/sk-data --port 3012
LD_LIBRARY_PATH="$HOME/.local/wgpu-native/lib" ./build/skcheduler \
  --api http://127.0.0.1:3012 --data-dir /tmp/sk-data
```

If `--api-key` is omitted, the desktop reads `<data-dir>/ui.key`; the daemon writes that file (mode 0600) on first start. The port defaults to 3012 for standalone runs.

## How It Works

### Components

| Component | Role |
|---|---|
| `skcheduler` (`desktop/`) | Native Blood `ui` desktop app; talks to the daemon over loopback HTTP and paints the interface with GPU primitives (no webview). When both `DISPLAY` (X11/XWayland) and `WAYLAND_DISPLAY` are set, it uses X11 so the window manager supplies native minimize, maximize and close controls. |
| `skchedulerd` (`daemon/`) | Single-process daemon: scheduler tick, job supervisor, SQLite store, loopback REST API and MCP endpoint. |
| `core/` | Pure-Blood domain model, Cronicle timing/crontab parser, IANA timezone handling and script-file helpers. |
| `mcp-check` (`tools/mcpcheck/`) | Pure-Blood MCP client check built on Blood's `pkg/mcp/http.Client`; also bundled as `bin/mcp-check`. |

Everything is written in Blood 0.0.28 (`workspace.blood` pins the toolchain). There is no Node, Go or Python runtime dependency; Python 3 is used only by `tests/e2e.py`. The current Linux x86_64 bundle is 9.0 MiB compressed; extracted binaries are 3.0 MiB (`skcheduler`), 7.6 MiB (`skchedulerd`), and 1.8 MiB (`mcp-check`).

### Scheduling

`skchedulerd` runs the HTTP server and scheduler in one reactor with a 100 ms tick. When the wall-clock minute advances, it evaluates each enabled schedule in its IANA timezone. The `years`/`months`/`days`/`weekdays`/`hours`/`minutes` lists are ANDed (Cronicle semantics), an omitted dimension matches all, omitted `timing` is on-demand only, and `{}` matches every minute. Crontab input is accepted as `{"crontab": "..."}` and normalized to dimension arrays on save so the API and desktop editor stay consistent.

Each event keeps a persisted cursor. With `catch_up`, missed matching minutes are queued in batches of up to 200 per event per scheduler pass; without it, missed minutes are skipped and an activity warning is logged. DST gaps skip nonexistent local times and DST folds fire once.

Before launch, admission checks `max_children`, category `max_concurrent`, `max_jobs` and enabled state. When blocked, an event with `queue` (within `queue_max`) or `catch_up` is appended to the in-memory FIFO queue; otherwise the pending job is recorded as a failed `999` launch. Queued jobs drain in FIFO order as capacity frees.

### Jobs and processes

Jobs are spawned with piped stdin/stdout/stderr and their own process group. The built-in Shell plugin writes the script to `<data-dir>/jobs/<job_id>.script` (prepending `#!/bin/sh` when it has no shebang), chmods it 755 and executes it directly, so any shebang interpreter works. Custom plugins split `executable` into argv with quote handling and execute without a shell; a non-empty `uid` wraps the command in `/usr/sbin/runuser -u`.

The child environment is the daemon environment plus optional `default_env` (`KEY=VALUE` lines from Settings), uppercase sanitized parameter names, `CRONICLE=0.1.3` and `JOB_*` fields. The job ID and one compact JSON line (`id`, `hostname`, `command`, `event`, `now`, `log_file`, `params` and event fields) go to stdin.

Stdout and stderr are appended to `<data-dir>/logs/jobs/<job_id>.log`. Complete stdout lines starting with `{` are parsed as protocol updates (`progress`, `perf`, `chain`, `chain_error`, `complete`), and shell output like `50%` updates progress. After `complete` is received, further protocol updates are ignored and a lingering process is terminated after a 2 s grace period. Exiting without a `complete` message uses the process exit code (with the stderr tail appended on non-zero exit).

On abort, timeout (re-checked every 100 ms tick) or resource limit, the daemon terminates the process group with TERM then KILL. CPU and RSS are summed across the job's entire process group (`pgrp == job.pid`, including shell children and grandchildren) from `/proc` every 500 ms; `cpu_sustain` and `memory_sustain` windows are applied, and log size is checked via `stat` against `log_max_size` (including non-UTF-8 logs). Retries relaunch with the same job ID and increment `attempts`; aborts and timeouts are not retried.

### Storage and state

The data directory is `$SKEDULER_DATA_DIR` for the launcher, `--data-dir` for the binaries, or `$XDG_DATA_HOME/skcheduler` (default `~/.local/share/skcheduler`).

- `skcheduler.db`: SQLite schema with `records(ns, id, json)` and `meta(key, value)`. Schedules, categories, plugins, API keys, completed job history, activity, cursors and settings persist here; WAL mode is used.
- `logs/jobs/<job_id>.log`: raw combined stdout/stderr plus job headers.
- `jobs/<job_id>.script`: materialized shell plugin scripts.
- `helpers/http_plugin.sh`: generated POSIX shell helper that invokes `curl` for the HTTP plugin.
- `ui.key`: generated admin API key, mode 0600.
- `runtime.json`: written atomically on the daemon's first tick with `version`, `pid`, `port`, `api_url`, `mcp_url` and `protocol_version` (never the API key).
- `daemon.log`: daemon output when started by the bundle launcher.

Active, pending and queued jobs live in memory only. If the daemon dies, child processes in their own process groups can keep running, but their job records are not persisted or reconciled on the next start.

`skchedulerd export --data-dir DIR --file backup.json` and `import --data-dir DIR --file backup.json` back up and restore configuration (schedules, categories, plugins, API keys, settings) without history or logs; `import` runs inside a SQLite transaction so a failure cannot leave the database half-cleared. Stop the daemon before import and restart afterwards. `skchedulerd key create` generates a fresh CSPRNG admin key without overwriting an existing `ui.key`. History retention is controlled by `list_row_max` and `job_data_expire_days`.

### Local API and MCP

REST routes live under `http://127.0.0.1:<port>/api/app/<action>` (with or without `/v1`), accept GET or POST, and read params from query and/or JSON body (body wins). `status` needs no key; other calls use `X-API-Key`, `api_key` query or `api_key` body.

Success returns `{"code":0,...}`; standard failures return HTTP 200 with a non-zero `code`. Unknown routes return HTTP 404. The server binds loopback only and sends no CORS headers.

MCP is served by the same daemon at `POST /mcp` using Blood 0.0.28's `pkg/mcp` and `pkg/mcp/http` packages. It speaks MCP 2026-07-28 (stateless Streamable HTTP, JSON responses, no sessions/SSE); `GET`/`DELETE` return 405 and handshake-era 2025-06-18 / 2025-11-25 versions are not supported over HTTP.

Auth is `Authorization: Bearer <key>` (preferred) or `X-API-Key`. Invalid keys return 401, non-loopback `Origin` headers return 403, and the limit is 300 requests/minute per daemon. Tools: `list_schedules`, `get_schedule`, `create_schedule`, `update_schedule`, `delete_schedule`, `run_schedule`, `list_jobs`, `get_job`, `get_job_log`, `abort_job`. `script_path` on create/update reads a local UTF-8 file (absolute or `~/...`, max 1 MiB) into `params.script` for the shell plugin.

```json
{
  "mcpServers": {
    "skcheduler": {
      "type": "http",
      "url": "http://127.0.0.1:3012/mcp",
      "headers": { "Authorization": "Bearer <api-key-from-ui.key>" }
    }
  }
}
```

The desktop MCP screen shows the active endpoint, protocol version, auth header, `ui.key` with hide/show, discovery file path and copy-ready configs for Claude Code (`.mcp.json`), Codex CLI (`config.toml`), OpenCode (`opencode.json`) and generic Streamable HTTP clients. Verify an endpoint with the bundled pure-Blood client (`build/mcp-check` in a source checkout):

```sh
./build/mcp-check --url "http://127.0.0.1:3012/mcp" --key "$(cat "$HOME/.local/share/skcheduler/ui.key")"
```

### Daemon CLI

```sh
skchedulerd [serve] [--data-dir DIR] [--port PORT] [--admin-key KEY]
skchedulerd key create [--data-dir DIR] [--title TITLE]
skchedulerd export --data-dir DIR --file backup.json
skchedulerd import --data-dir DIR --file backup.json
skchedulerd version
skcheduler [--api URL] [--api-key KEY] [--data-dir DIR]
```

## Current Limitations & Tradeoffs

- **Single machine only:** no workers, clusters, server groups, failover, targeting or distributed locking. `target` accepts only local aliases (`local`, the local hostname, `all`, `main`, `primary`); anything else is rejected. `algo`, `multiplex` and `stagger` are stored for Cronicle API compatibility but have no multi-server behavior.
- **Linux x86_64 only:** the prebuilt bundle targets Linux x86_64; there is no macOS or Windows packaging. The UI needs Wayland or X11 plus a Vulkan runtime, and source builds are pinned to Blood 0.0.28 and Clang 19+.
- **No crash recovery for in-flight jobs:** schedules, history, cursors, API keys and settings persist in SQLite, but active, pending and queued jobs live in memory. A daemon crash loses their job records; children may keep running and are not reconciled on restart.
- **Cronicle parity gaps:** the HTTP plugin lacks SSL-cert bypass and `chain_data` placeholder propagation; hidden and undeclared plugin parameters are not filtered; in-band plugin `update_job` messages are not handled (API `update_job`/`update_jobs` work); Time Machine cursor editing is API-only. There are no login accounts or roles; the API is loopback-only with API keys. See [docs/parity.md](docs/parity.md).

## Contributing & License

Run the checks from the repo root after `./scripts/setup-linux-ui.sh`:

```sh
./scripts/blood-ui.sh check
./scripts/blood-ui.sh lint
./scripts/blood-ui.sh build skcheduler.mcpcheck.main -o build/mcp-check
./scripts/blood-ui.sh test core daemon desktop tools/mcpcheck
python3 tests/e2e.py                  # 16 scenarios, about 40s; includes a real minute tick
python3 tests/e2e.py --skip-schedule  # skips the real minute tick
```

`tests/e2e.py` uses only the Python 3 standard library. It starts `build/skchedulerd` against a temporary data dir and free loopback port, then covers auth, event CRUD (including `crontab` normalization and `get_event` by title + cursor fields), shell/JSON plugins, retries and chains, timeouts/abort, process-group memory and binary log-size limits, concurrent active jobs, `update_job`/`update_jobs`, queues, webhooks (including malformed `[header:]` suffixes), scheduler state, API keys, a real-minute schedule, restart persistence, the MCP endpoint including `script_path`, and the Blood `pkg/mcp/http` client (`build/mcp-check`). Build `build/mcp-check` first via `./scripts/build-linux.sh` or the command above.

Keep `docs/architecture.md` (API and job contract) and `docs/parity.md` (Cronicle v1 checklist, partial items and exclusions) in sync with behavior changes.

License: MIT, copyright (c) 2026 Ashish Yadav. skcheduler is an independent port of Cronicle v1 (MIT, copyright (c) 2015–2025 Joseph Huckaby) and includes no xyOps code; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
