#!/bin/sh
# Per-user install of the skcheduler bundle: no root required.
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
prefix="${SKEDULER_PREFIX:-$HOME/.local/opt/skcheduler}"
bindir="${SKEDULER_BIN_DIR:-$HOME/.local/bin}"
appdir="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
icondir="${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/scalable/apps"
mkdir -p "$prefix" "$bindir" "$appdir" "$icondir"
rm -rf "$prefix.new"
mkdir -p "$prefix.new"
cp -R "$here/bin" "$here/lib" "$prefix.new/"
rm -rf "$prefix"
mv "$prefix.new" "$prefix"
ln -sf "$prefix/bin/skcheduler" "$bindir/skcheduler"
ln -sf "$prefix/bin/skchedulerd" "$bindir/skchedulerd"
cp "$here/skcheduler.svg" "$icondir/skcheduler.svg"
sed "s|^Exec=.*|Exec=$bindir/skcheduler|" "$here/skcheduler.desktop" > "$appdir/skcheduler.desktop"
echo "installed skcheduler to $prefix"
echo "binaries linked into $bindir; desktop entry in $appdir"
