#!/bin/sh
# Run Blood from the repo with wgpu-native visible at /usr/local/include|lib.
#
# Blood 0.0.26 confines external C package includes and only trusts a fixed set of
# system roots (/usr/include, /usr/local/include, ...). If wgpu-native is installed
# system-wide this just runs blood. Otherwise it runs blood inside a private bwrap
# namespace that overlays the unpacked wgpu-native onto /usr/local/include and
# /usr/local/lib for the build only.
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PATH="$HOME/.blood/bin:$HOME/.local/bin:$PATH"
wgpu="${WGPU_NATIVE_PREFIX:-$HOME/.local/wgpu-native}"
wrapper="$HOME/.local/bin/wgpu-clang"
[ -x "$wrapper" ] || { echo "run scripts/setup-linux-ui.sh first" >&2; exit 1; }
export BLOOD_CC="$wrapper"

if [ -f /usr/local/include/webgpu/webgpu.h ] && [ -f /usr/local/lib/libwgpu_native.so ]; then
  exec blood "$@"
fi
if [ ! -f "$wgpu/include/webgpu/webgpu.h" ]; then
  echo "wgpu-native missing at $wgpu; run scripts/setup-linux-ui.sh" >&2
  exit 1
fi
if ! command -v bwrap >/dev/null 2>&1; then
  echo "bwrap (bubblewrap) is required when wgpu-native is not installed under /usr/local" >&2
  exit 1
fi
exec bwrap --bind / / --dev /dev --proc /proc \
  --ro-bind "$wgpu/include" /usr/local/include \
  --ro-bind "$wgpu/lib" /usr/local/lib \
  --chdir "$PWD" \
  /usr/bin/env BLOOD_CC="$wrapper" PATH="$PATH" blood "$@"
