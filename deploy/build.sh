#!/usr/bin/env bash
set -euo pipefail

# Backend build + package script
# Output: deploy/build/backend.tar.gz
#
# Usage:
#   ./deploy/build.sh             Full build + package
#   ./deploy/build.sh --pack-only Skip build, repackage only

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SRC_DIR="$PROJECT_ROOT/RelayProtection"
VENV="$PROJECT_ROOT/.venv"
export PATH="$VENV/bin:$PATH"
ENTRY="$SRC_DIR/SysEngine.py"
BUILD_DIR="${RELAY_BUILD_DIR:-"$SCRIPT_DIR/build"}"
DIST="$BUILD_DIR/SysEngine.dist"
BACKEND_ARCHIVE="$BUILD_DIR/backend.tar.gz"
SOURCE_STAMP="$BUILD_DIR/SysEngine.sources.sha256"

# Updater.py is shipped as source and stamped per product during packaging.
# Everything compiled into SysEngine must still match when reusing a build.
compile_source_stamp() {
    (
        cd "$SRC_DIR"
        find api calc comms logic utils -type f \( -name '*.py' -o -name 'mirror-modules.json' \) -print0 |
            sort -z | xargs -0 sha256sum
        sha256sum SysEngine.py config/calibration.json config/calibration_ac_frequency.json
    ) | sha256sum | cut -d' ' -f1
}

check_frequency_template() {
    "$VENV/bin/python" - "$1" <<'PY_TEMPLATE'
import json
import sys
with open(sys.argv[1], encoding="utf-8") as stream:
    data = json.load(stream)
if data.get("schemaVersion") != 1 or data.get("channels") != {}:
    raise SystemExit("ERROR: 打包频率表必须为空模板，不能发布某台设备的实测系数。")
PY_TEMPLATE
}

PACK_ONLY=false
if [ "${1:-}" = "--pack-only" ]; then
    PACK_ONLY=true
    echo "==== Pack-Only Mode ===="
fi

if [ "$PACK_ONLY" = false ]; then

"$VENV/bin/python" -c "import numpy" || { echo "Install NumPy in the build virtual environment before compiling." >&2; exit 1; }
check_frequency_template "$SRC_DIR/config/calibration_ac_frequency.json"

echo "==== Nuitka Standalone Build ===="
echo "Source: $ENTRY"
echo "Output: $DIST/"
echo ""

mkdir -p "$BUILD_DIR"
start_stamp="$(compile_source_stamp)"

"$VENV/bin/python" -m nuitka \
    --standalone \
    --output-dir="$BUILD_DIR" \
    --include-package=api \
    --include-package=numpy \
    --nofollow-import-to=numpy.testing \
    --nofollow-import-to=numpy.tests \
    --nofollow-import-to='numpy.*.tests' \
    --nofollow-import-to=numpy.conftest \
    --include-package=calc \
    --include-package=comms \
    --include-package=logic \
    --include-package=utils \
    --include-package=pyvisa \
    --include-package=pyvisa_py \
    --include-package=usb \
    --include-package=uvloop \
    --include-package=serial_asyncio \
    --include-package=gpiozero \
    --include-module=lgpio \
    --include-package=orjson \
    --include-package=websockets \
    --jobs="${RELAY_NUITKA_JOBS:-1}" \
    --include-data-file="$SRC_DIR/comms/mobile_control/mirror-modules.json=comms/mobile_control/mirror-modules.json" \
    --include-data-file="$SRC_DIR/config/calibration.json=config/calibration.json" \
    --include-data-file="$SRC_DIR/config/calibration_ac_frequency.json=config/calibration_ac_frequency.json" \
    --lto=no \
    --assume-yes-for-downloads \
    "$ENTRY"

if [ "$start_stamp" != "$(compile_source_stamp)" ]; then
    echo "ERROR: Backend source changed while compiling; rebuild before releasing." >&2
    exit 1
fi
printf '%s\n' "$start_stamp" > "$SOURCE_STAMP"

fi

echo ""
echo "==== Packaging ===="

[ -d "$DIST" ] || { echo "ERROR: $DIST not found, run ./deploy/build.sh first"; exit 1; }
if [ ! -f "$SOURCE_STAMP" ] || [ "$(compile_source_stamp)" != "$( < "$SOURCE_STAMP")" ]; then
    echo "ERROR: The compiled artifact cannot be matched to current source; run ./deploy/build.sh first." >&2
    exit 1
fi

if [ -f "$DIST/config/calibration_ac_frequency.json" ]; then
    check_frequency_template "$DIST/config/calibration_ac_frequency.json"
fi

cp "$SRC_DIR/Updater.py" "$DIST/Updater.py"
# The privileged helper uses the device's system Python and standard library.
# Copy Python sources explicitly: Nuitka data-directory inclusion skips .py files.
mkdir -p "$DIST/services/mobile_network"
for name in network_manager.py wired_network.py test_device_config.py setup-relay-hotspot.sh install_service.py; do
    cp "$SRC_DIR/services/mobile_network/$name" "$DIST/services/mobile_network/$name"
done
chmod 755 "$DIST/services/mobile_network/setup-relay-hotspot.sh"

# Exercise the shipped dispatcher and real child protocol, never open an instrument.
RELAY_INSTALL_DIR="$DIST" "$DIST/SysEngine.bin" --self-check

rm -f "$BACKEND_ARCHIVE"
tar -czf "$BACKEND_ARCHIVE" -C "$DIST" .

echo ""
echo "==== Build Complete! ===="
echo "Archive: $BACKEND_ARCHIVE ($(du -sh "$BACKEND_ARCHIVE" | cut -f1))"
echo ""
echo "Next: ./deploy/publish/backend.sh"
echo ""
