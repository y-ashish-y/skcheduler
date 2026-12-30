<img src="assets/brand/app-icon.svg" width="80" height="80" alt="skcheduler logo">

# skcheduler

A Linux-first desktop task scheduler written in [Blood](https://blood-lang.org), ported in behaviour from [Cronicle v1](https://github.com/jhuckaby/Cronicle). It contains no xyOps features.

skcheduler runs scheduled and on-demand jobs on your computer. It keeps Cronicle's scheduling model, plugin protocol, Shell and HTTP plugins, job history and local automation API.

Status: **v0.1.0**, Linux. Feature-by-feature status and known limitations are in [docs/parity.md](docs/parity.md).

## What is included

- **Schedule:** Cronicle timing dimensions (years, months, days, weekdays, hours, minutes), crontab import, IANA timezones, one-minute ticks, catch-up mode, event cursor, run-now with custom clock, category/event concurrency, queues with limits, retries, timeout, abort, chains, webhooks, SMTP notifications, CPU/RAM/log limits, notes.
- **Plugins:** Cronicle JSON stdin/stdout protocol, progress, performance metrics, `JOB_*`/`CRONICLE` environment, built-in Shell and HTTP Request plugins, custom executables with parameters.
- **Operations:** dashboard, job history and event stats, live logs, activity log, categories, plugins, API keys, settings, scheduler on/off.
- **Automation:** all documented Cronicle `/api/app/*/v1` calls on loopback, plus local admin endpoints used by the UI and `tests/e2e.py`, and a local MCP endpoint for agents.
- **Desktop UI:** native Blood `ui` app (no webview) with a layered dark design system, vector icons, the **Cron Prompt** brand mark painted natively in the sidebar, grouped sidebar, keyboard shortcuts (`R` refresh, `N` new schedule), and Dashboard, Schedule, Event editor (including a **Choose File** picker that loads shell scripts from local files), Jobs, Event Stats, Categories, Plugins, Activity, API Keys, Settings and an **MCP** setup screen below Settings with ready-to-paste Claude Code, Codex CLI, OpenCode and generic client configs.

Not included: multi-server clusters, server groups/failover/discovery, user login/roles, external storage engines, and every xyOps feature. See [docs/parity.md](docs/parity.md) for partial items.

## Architecture

| Piece | Role |
|---|---|
| `skcheduler` | native desktop UI (`desktop/`), built with Blood `ui` |
| `skchedulerd` | headless scheduler engine, job supervisor and loopback REST API (`daemon/`) |
| `core/` | pure-Blood domain model, Cronicle timing evaluator, timezone/cursor helpers |

`skchedulerd` keeps configuration in SQLite and job logs on disk under `$XDG_DATA_HOME/skcheduler` (default `~/.local/share/skcheduler`). The REST API listens only on `127.0.0.1`. Loopback API keys are generated into `<data-dir>/ui.key` (mode 0600).

Brand assets live in `assets/brand/`: `app-icon.svg` (64px squircle, installed by the Linux bundle as `skcheduler.svg`), `sidebar-mark.svg` (32px source grid for the native sidebar mark in `desktop/style.blood`) and `tray-icon.svg` (24px `currentColor` glyph for a future tray host).

See [docs/architecture.md](docs/architecture.md) for data formats, the API contract and job lifecycle.

## Build on Linux

Requirements: Blood 0.0.28 (pinned by `workspace.blood`), Clang 19+ (`clang-21` works), Vulkan runtime, Wayland/XCB/xkbcommon/FreeType/HarfBuzz/Fontconfig development packages, `bubblewrap`, and `curl` at runtime (HTTP plugin, webhooks, SMTP). `wgpu-native` v29 is installed by the setup script.

```sh
./scripts/setup-linux-ui.sh
./scripts/build-linux.sh
```

`scripts/blood-ui.sh` runs Blood with wgpu-native overlaid at `/usr/local` inside a private `bwrap` namespace when it is not installed system-wide. It needs no root.

Manual builds:

```sh
./scripts/blood-ui.sh pkg lock
./scripts/blood-ui.sh build skcheduler.daemon.main -o build/skchedulerd
./scripts/blood-ui.sh build skcheduler.desktop.main -o build/skcheduler
./scripts/blood-ui.sh build skcheduler.mcpcheck.main -o build/mcp-check
```

## Run

Bundle launcher (starts/reuses `skchedulerd` on a free loopback port, cleans up a daemon it started):

```sh
./dist/skcheduler-linux-x86_64/bin/skcheduler
```

Per-user install (`~/.local/opt/skcheduler`, `~/.local/bin/skcheduler`, desktop entry, icon):

```sh
tar -xzf dist/skcheduler-linux-x86_64.tar.gz -C /tmp
/tmp/skcheduler-linux-x86_64/install.sh
skcheduler
```

Or run the two pieces yourself:

```sh
./build/skchedulerd serve --data-dir /tmp/sk-data --port 3012
LD_LIBRARY_PATH="$HOME/.local/wgpu-native/lib" ./build/skcheduler \
  --api http://127.0.0.1:3012 --data-dir /tmp/sk-data
```

If `--api-key` is omitted the desktop reads `<data-dir>/ui.key`. When the daemon is unreachable the UI shows a connection banner with Retry.

## MCP for agents

`skchedulerd` exposes a local MCP endpoint at `POST http://127.0.0.1:<port>/mcp`, implemented with Blood 0.0.28's own `pkg/mcp` + `pkg/mcp/http` packages (MCP **2026-07-28**, stateless Streamable HTTP, JSON responses, no sessions/SSE; `GET`/`DELETE` return 405). The port is whichever the daemon chose — the launcher tries 3012–3023, default 3012. On start (first tick after binding) the daemon atomically writes `<data-dir>/runtime.json` with `version`, `pid`, `port`, `api_url`, `mcp_url` and `protocol_version` (no API key) so agents can discover it.

Requests use `Content-Type: application/json` and `Accept: application/json, text/event-stream`. Auth uses the same API keys: `Authorization: Bearer <key>` (preferred, e.g. from `<data-dir>/ui.key`) or `X-API-Key`; key privileges are enforced by the existing action handlers. Missing/invalid key returns 401. Loopback only; a present `Origin` must be loopback (`localhost`, `127.0.0.1`, `[::1]`) else 403; no CORS; 300 requests/minute per daemon (429 beyond that). Older handshake-era MCP versions (2025-06-18 / 2025-11-25) are not supported over HTTP.

```json
{
  "mcpServers": {
    "skcheduler": {
      "type": "http",
      "url": "http://127.0.0.1:3013/mcp",
      "headers": { "Authorization": "Bearer <api-key-from-ui.key>" }
    }
  }
}
```

Tools (10): `list_schedules`, `get_schedule`, `create_schedule`, `update_schedule`, `delete_schedule`, `run_schedule`, `list_jobs`, `get_job`, `get_job_log`, `abort_job`. Schedules are tasks/events; jobs are runs. Shell scripts go inline in `params.script` or in a local file via `script_path` (absolute or `~/...`, UTF-8 text up to 1 MiB), mirroring the desktop editor's **Choose File** button; on `update_schedule`, `script_path` replaces `params.script` while preserving other params. Timing accepts Cronicle timing dimensions or `{"crontab":"..."}`. `get_job_log` pages with `offset`/`limit` (default 64 KiB, max 2 MB, UTF-8-boundary safe). Typical flow: `list_schedules` → `get_schedule` → `create_schedule`/`update_schedule`/`delete_schedule`; `run_schedule` → `get_job` until terminal → `get_job_log`; `list_jobs` for recent runs. Only schedule/job/log tools are exposed (no settings, API keys, plugins or categories).

The desktop app's **MCP** screen (sidebar, below Settings) shows this endpoint, the protocol version, the API key (with hide/show) and copy-ready config snippets for Claude Code (`.mcp.json`), Codex CLI (`config.toml`), OpenCode (`opencode.json`) and any other Streamable HTTP MCP client.

This is a skcheduler local automation feature, not xyOps. Verify a running endpoint with the pure-Blood MCP client check (built on Blood's `pkg/mcp/http.Client`, also included in the bundle as `bin/mcp-check`):

```sh
./scripts/blood-ui.sh build skcheduler.mcpcheck.main -o build/mcp-check
./build/mcp-check --url "http://127.0.0.1:3013/mcp" --key "$(cat "$HOME/.local/share/skcheduler/ui.key")"
```

## Test

```sh
./scripts/blood-ui.sh build skcheduler.mcpcheck.main -o build/mcp-check
./scripts/blood-ui.sh test core daemon desktop tools/mcpcheck
python3 tests/e2e.py                  # full suite, includes one real minute tick (~40s)
python3 tests/e2e.py --skip-schedule  # faster, skips the real minute tick
```

`tests/e2e.py` is a stdlib-only black-box suite. It starts the compiled `skchedulerd` against a temporary data dir and exercises auth, event CRUD/validation, shell and JSON plugins, retries/chains, timeout process-tree kill, abort, concurrency/queue/flush, webhook headers, scheduler state, API key privileges, real-minute scheduling, restart persistence and the local MCP endpoint. Scenario 16 runs `build/mcp-check` (Blood `pkg/mcp/http.Client`) against the live daemon, so build it first via `scripts/build-linux.sh` or the manual command above. It reports 16/16 passing.

Other CLI helpers:

```sh
build/skchedulerd key create --data-dir DIR --title "My key"
build/skchedulerd export --data-dir DIR --file backup.json
build/skchedulerd import --data-dir DIR backup.json   # daemon stopped; restart afterwards
```

## License

MIT. skcheduler is an independent port; Cronicle v1 is Copyright (c) 2015–2025 Joseph Huckaby and is MIT licensed. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
