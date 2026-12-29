# skcheduler

A Linux-first desktop task scheduler written in [Blood](https://blood-lang.org), ported in behaviour from [Cronicle v1](https://github.com/jhuckaby/Cronicle). It contains no xyOps features.

skcheduler runs scheduled and on-demand jobs on your computer. It keeps Cronicle's scheduling model, plugin protocol, Shell and HTTP plugins, job history and local automation API.

Status: **v0.1.0**, Linux. Feature-by-feature status and known limitations are in [docs/parity.md](docs/parity.md).

## What is included

- **Schedule:** Cronicle timing dimensions (years, months, days, weekdays, hours, minutes), crontab import, IANA timezones, one-minute ticks, catch-up mode, event cursor, run-now with custom clock, category/event concurrency, queues with limits, retries, timeout, abort, chains, webhooks, SMTP notifications, CPU/RAM/log limits, notes.
- **Plugins:** Cronicle JSON stdin/stdout protocol, progress, performance metrics, `JOB_*`/`CRONICLE` environment, built-in Shell and HTTP Request plugins, custom executables with parameters.
- **Operations:** dashboard, job history and event stats, live logs, activity log, categories, plugins, API keys, settings, scheduler on/off.
- **Automation:** all documented Cronicle `/api/app/*/v1` calls on loopback, plus local admin endpoints used by the UI and `tests/e2e.py`.
- **Desktop UI:** native Blood `ui` app (no webview) with a layered dark design system, vector icons, grouped sidebar, keyboard shortcuts (`R` refresh, `N` new schedule), and Dashboard, Schedule, Event editor, Jobs, Event Stats, Categories, Plugins, Activity, API Keys and Settings.

Not included: multi-server clusters, server groups/failover/discovery, user login/roles, external storage engines, and every xyOps feature. See [docs/parity.md](docs/parity.md) for partial items.

## Architecture

| Piece | Role |
|---|---|
| `skcheduler` | native desktop UI (`desktop/`), built with Blood `ui` |
| `skchedulerd` | headless scheduler engine, job supervisor and loopback REST API (`daemon/`) |
| `core/` | pure-Blood domain model, Cronicle timing evaluator, timezone/cursor helpers |

`skchedulerd` keeps configuration in SQLite and job logs on disk under `$XDG_DATA_HOME/skcheduler` (default `~/.local/share/skcheduler`). The REST API listens only on `127.0.0.1`. Loopback API keys are generated into `<data-dir>/ui.key` (mode 0600).

See [docs/architecture.md](docs/architecture.md) for data formats, the API contract and job lifecycle.

## Build on Linux

Requirements: Clang 19+ (`clang-21` works), Vulkan runtime, Wayland/XCB/xkbcommon/FreeType/HarfBuzz/Fontconfig development packages, `bubblewrap`, and `curl` at runtime (HTTP plugin, webhooks, SMTP). `wgpu-native` v29 is installed by the setup script.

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

## Test

```sh
./scripts/blood-ui.sh test core daemon desktop
python3 tests/e2e.py                  # full suite, includes one real minute tick (~40s)
python3 tests/e2e.py --skip-schedule  # faster, skips the real minute tick
```

`tests/e2e.py` is a stdlib-only black-box suite. It starts the compiled `skchedulerd` against a temporary data dir and exercises auth, event CRUD/validation, shell and JSON plugins, retries/chains, timeout process-tree kill, abort, concurrency/queue/flush, webhook headers, scheduler state, API key privileges, real-minute scheduling and restart persistence. It reports 14/14 passing.

Other CLI helpers:

```sh
build/skchedulerd key create --data-dir DIR --title "My key"
build/skchedulerd export --data-dir DIR --file backup.json
build/skchedulerd import --data-dir DIR backup.json   # daemon stopped; restart afterwards
```

## License

MIT. skcheduler is an independent port; Cronicle v1 is Copyright (c) 2015–2025 Joseph Huckaby and is MIT licensed. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
