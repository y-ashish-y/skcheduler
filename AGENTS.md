# skcheduler contributor notes

This is a Blood workspace. Read the Blood skill at `~/.blood/toolchains/v0.0.26/share/skill/SKILL.md` before editing `.blood` files. The installed 0.0.26 skill is authoritative over the website's dev docs when they disagree (for example `ui.app.run` callbacks return `()` in 0.0.26).

Build/test commands go through `scripts/blood-ui.sh` because this machine's `wgpu-native` is not installed under `/usr/local`. Export `PATH="$HOME/.blood/bin:$HOME/.local/bin:$PATH"` first.

- `scripts/blood-ui.sh test` - run Blood tests
- `scripts/blood-ui.sh check` / `lint`
- `scripts/blood-ui.sh build <entry> -o build/<name>`
- `python3 tests/e2e.py` - black-box tests against the compiled daemon

Architecture and API contract live in `docs/architecture.md`. Parity status lives in `docs/parity.md`; update it whenever a feature lands or is deliberately deferred.
