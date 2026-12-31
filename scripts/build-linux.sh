#!/bin/sh
# Build both binaries and assemble a relocatable Linux bundle in dist/.
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$here"
./scripts/blood-ui.sh build skcheduler.daemon.main -o build/skchedulerd
./scripts/blood-ui.sh build skcheduler.desktop.main -o build/skcheduler
./scripts/blood-ui.sh build skcheduler.mcpcheck.main -o build/mcp-check

name=skcheduler-linux-x86_64
out="dist/$name"
rm -rf "$out"
mkdir -p "$out/bin" "$out/lib"
cp build/skchedulerd "$out/bin/skchedulerd.bin"
cp build/skcheduler "$out/bin/scheduler.bin"
cp build/mcp-check "$out/bin/mcp-check"
cp "$HOME/.local/wgpu-native/lib/libwgpu_native.so" "$out/lib/libwgpu_native.so"

cat > "$out/bin/skcheduler" <<'LAUNCHER'
#!/bin/sh
# Desktop launcher: reuses a running local skchedulerd or starts one on a free loopback port,
# then stops the daemon it started when the window exits. A daemon that was already running
# is reused and left running.
self=$(readlink -f -- "$0" 2>/dev/null || printf '%s' "$0")
here=$(CDPATH= cd -- "$(dirname -- "$self")/.." && pwd)
export LD_LIBRARY_PATH="$here/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
DATA_DIR="${SKEDULER_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/skcheduler}"
mkdir -p "$DATA_DIR" || exit 1
API=""
STARTED=0
DPID=""
for p in 3012 3013 3014 3015 3016 3017 3018 3019 3020 3021 3022 3023; do
  if curl -fsS --max-time 1 "http://127.0.0.1:$p/api/app/status/v1" 2>/dev/null | grep -q '"version":"'; then
    if [ -f "$DATA_DIR/runtime.json" ] && ! grep -q "\"port\":$p[,}]" "$DATA_DIR/runtime.json" 2>/dev/null; then
      continue
    fi
    API="http://127.0.0.1:$p"
    break
  fi
done
if [ -z "$API" ]; then
  for p in 3012 3013 3014 3015 3016 3017 3018 3019 3020 3021 3022 3023; do
    "$here/bin/skchedulerd" serve --data-dir "$DATA_DIR" --port "$p" >"$DATA_DIR/daemon.log" 2>&1 &
    DPID=$!
    tries=0
    while [ "$tries" -lt 50 ]; do
      if ! kill -0 "$DPID" 2>/dev/null; then break; fi
      if curl -fsS --max-time 1 "http://127.0.0.1:$p/api/app/status/v1" 2>/dev/null | grep -q '"version":"'; then
        API="http://127.0.0.1:$p"
        STARTED=1
        break
      fi
      sleep 0.1
      tries=$((tries + 1))
    done
    [ -n "$API" ] && break
    kill "$DPID" 2>/dev/null
    DPID=""
  done
fi
if [ -z "$API" ]; then
  echo "skcheduler: could not find or start a local skchedulerd (see $DATA_DIR/daemon.log)" >&2
  exit 1
fi
cleanup() {
  if [ "$STARTED" = 1 ] && [ -n "$DPID" ]; then
    kill "$DPID" 2>/dev/null
    wait "$DPID" 2>/dev/null
  fi
}
trap cleanup EXIT INT TERM
"$here/bin/scheduler.bin" --api "$API" --data-dir "$DATA_DIR" "$@"
RC=$?
exit "$RC"
LAUNCHER

cat > "$out/bin/skchedulerd" <<'WRAPPER'
#!/bin/sh
self=$(readlink -f -- "$0" 2>/dev/null || printf '%s' "$0")
here=$(CDPATH= cd -- "$(dirname -- "$self")/.." && pwd)
exec "$here/bin/skchedulerd.bin" "$@"
WRAPPER
chmod +x "$out/bin/skcheduler" "$out/bin/skchedulerd"
cp packaging/skcheduler.desktop "$out/skcheduler.desktop"
cp assets/brand/app-icon.svg "$out/skcheduler.svg"
cp packaging/install-linux.sh "$out/install.sh"
chmod +x "$out/install.sh"
( cd dist && tar -czf "$name.tar.gz" "$name" )
echo "built $out and dist/$name.tar.gz"
