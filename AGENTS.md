# skcheduler contributor notes

This is a Blood workspace. Read the Blood skill at `~/.blood/toolchains/v0.0.28/share/skill/SKILL.md` before editing `.blood` files. The installed 0.0.28 skill is authoritative over the website's dev docs when they disagree (for example `ui.app.run` callbacks return `()` in 0.0.28).

`scripts/blood-ui.sh` supplies the Blood PATH and overlays wgpu-native into a private `bwrap` namespace for builds when it is not under `/usr/local`. Use it for all Blood commands.

- `scripts/blood-ui.sh test` - run Blood tests
- `scripts/blood-ui.sh check` / `lint`
- `scripts/blood-ui.sh build <entry> -o build/<name>`
- `./scripts/blood-ui.sh build skcheduler.mcpcheck.main -o build/mcp-check` - build the Blood MCP client check
- `python3 tests/e2e.py` - black-box tests against the compiled daemon (includes the Blood MCP client check)

Architecture and API contract live in `docs/architecture.md`. Parity status lives in `docs/parity.md`; update it whenever a feature lands or is deliberately deferred.
