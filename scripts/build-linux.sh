#!/bin/sh
# Build both binaries and assemble a relocatable Linux bundle in dist/.
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$here"
./scripts/blood-ui.sh build skcheduler.daemon.main -o build/skchedulerd
./scripts/blood-ui.sh build skcheduler.desktop.main -o build/skcheduler

name=skcheduler-linux-x86_64
out="dist/$name"
rm -rf "$out"
mkdir -p "$out/bin" "$out/lib"
cp build/skchedulerd "$out/bin/skchedulerd.bin"
cp build/skcheduler "$out/bin/skcheduler.bin"
cp "$HOME/.local/wgpu-native/lib/libwgpu_native.so" "$out/lib/libwgpu_native.so"
cat > "$out/bin/skcheduler" <<'EOF'
#!/bin/sh
here=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export LD_LIBRARY_PATH="$here/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
exec "$here/bin/skcheduler.bin" "$@"
EOF
cat > "$out/bin/skchedulerd" <<'EOF'
#!/bin/sh
here=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
exec "$here/bin/skchedulerd.bin" "$@"
EOF
chmod +x "$out/bin/skcheduler" "$out/bin/skchedulerd"
cp packaging/skcheduler.desktop "$out/skcheduler.desktop"
cp packaging/skcheduler.svg "$out/skcheduler.svg"
cp packaging/install-linux.sh "$out/install.sh"
chmod +x "$out/install.sh"
( cd dist && tar -czf "$name.tar.gz" "$name" )
echo "built $out and dist/$name.tar.gz"
