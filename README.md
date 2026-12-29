# skcheduler

A Linux-first desktop task scheduler written in [Blood](https://blood-lang.org), ported in behaviour from [Cronicle v1](https://github.com/jhuckaby/Cronicle).

skcheduler runs scheduled and on-demand jobs on your computer. It keeps Cronicle's scheduling model, plugin protocol, Shell and HTTP plugins, job history and local automation API. It does not include xyOps features.

> Status: under active construction. See [docs/parity.md](docs/parity.md) for the exact feature checklist.

## Architecture

| Piece | Role |
|---|---|
| `skcheduler` | native desktop UI (`desktop/`), built with Blood `ui` |
| `skchedulerd` | headless scheduler engine, job runner and loopback REST API (`daemon/`) |
| `core/` | pure-Blood domain model, Cronicle timing evaluator and DTOs |

The desktop app starts `skchedulerd` on `127.0.0.1` and talks to it through the same REST API used by `curl`, existing Cronicle API clients, and `tests/e2e.py`.

Data is local: SQLite plus job logs under `$XDG_DATA_HOME/skcheduler` (default `~/.local/share/skcheduler`). Nothing listens off loopback in this version.

## Build on Linux

Requirements: Clang 19+ (Ubuntu `clang-21` works), Vulkan runtime, Wayland/XCB/xkbcommon/FreeType/HarfBuzz/Fontconfig development packages, and `wgpu-native` v29.

```sh
./scripts/setup-linux-ui.sh   # builds the local Blood UI wrapper (uses bwrap when /usr/local is not writable)
./scripts/blood-ui.sh pkg lock
./scripts/blood-ui.sh build skcheduler.daemon.main -o build/skchedulerd
./scripts/blood-ui.sh build skcheduler.desktop.main -o build/skcheduler
```

Run the scheduler engine and the desktop UI:

```sh
./build/skchedulerd --data-dir /tmp/sk-data --port 3012
LD_LIBRARY_PATH="$HOME/.local/wgpu-native/lib" ./build/skcheduler --api http://127.0.0.1:3012
```

Run the end-to-end test:

```sh
python3 tests/e2e.py
```

## Scope

In scope: single-machine Cronicle v1 behaviour — events and timing, timezones, categories, plugins and parameters, Shell/HTTP built-ins, progress/perf, live logs, history and stats, retries, timeout, abort, concurrency, queues, catch-up, Time Machine, chains, webhooks, email, resource limits, activity log, API keys, and the documented `/api/app/*/v1` surface.

Out of scope: multi-server clusters, server groups, failover, discovery, multiplexing/stagger, user accounts/login/roles, Couchbase/S3 storage, and every xyOps feature.

## License

MIT. skcheduler is an independent port; Cronicle v1 is Copyright (c) 2015–2025 Joseph Huckaby and is MIT licensed. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
