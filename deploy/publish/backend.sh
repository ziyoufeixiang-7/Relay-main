#!/usr/bin/env bash
set -euo pipefail

# Publish backend to cloud server.
# Usage: ./deploy/publish/backend.sh

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
UPLOAD="$SCRIPT_DIR/upload.sh"

SERVER_IP="47.98.48.17"
source "$SCRIPT_DIR/../init.conf"
REMOTE_DIR="/var/www/relay-update/${PRODUCT}"
BASE_URL="http://${SERVER_IP}/update/${PRODUCT}"

BACKEND_ARCHIVE="${RELAY_BUILD_DIR:-"$PROJECT_ROOT/deploy/build"}/backend.tar.gz"

[ -f "$BACKEND_ARCHIVE" ] || { echo "ERROR: backend.tar.gz not found, run ./deploy/build.sh first" >&2; exit 1; }

echo "==== Publish Backend (${PRODUCT}) ===="
echo "Archive: $BACKEND_ARCHIVE ($(du -sh "$BACKEND_ARCHIVE" | cut -f1))"

# Get current server version
SERVER_VER=$(curl -fsS --retry 2 --connect-timeout 10 --max-time 15 "${BASE_URL}/version.json" \
    | python3 -c "import json,sys; print(json.load(sys.stdin)['version'])") || {
    echo "ERROR: Cannot confirm current ${PRODUCT} version; nothing uploaded." >&2
    exit 1
}
[[ "$SERVER_VER" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || {
    echo "ERROR: Invalid remote version; nothing uploaded." >&2
    exit 1
}
echo "Current: v${SERVER_VER}"

# Version selection
IFS='.' read -r V_MAJOR V_MINOR V_PATCH <<< "$SERVER_VER"
V_MAJOR=${V_MAJOR:-0}; V_MINOR=${V_MINOR:-0}; V_PATCH=${V_PATCH:-0}

OPT_PATCH="${V_MAJOR}.${V_MINOR}.$((V_PATCH + 1))"
OPT_MINOR="${V_MAJOR}.$((V_MINOR + 1)).0"
OPT_MAJOR="$((V_MAJOR + 1)).0.0"

echo ""
echo "Select version:"
echo "  1) Patch  -> v${OPT_PATCH} (default)"
echo "  2) Minor  -> v${OPT_MINOR}"
echo "  3) Major  -> v${OPT_MAJOR}"
echo "  4) Custom"
read -rp "[1/2/3/4] (default 1): " VER_CHOICE
VER_CHOICE="${VER_CHOICE:-1}"

case "$VER_CHOICE" in
    1) NEW_VERSION="$OPT_PATCH" ;;
    2) NEW_VERSION="$OPT_MINOR" ;;
    3) NEW_VERSION="$OPT_MAJOR" ;;
    4) read -rp "Version (e.g. 1.2.3): " NEW_VERSION ;;
    *) echo "ERROR: Invalid choice" >&2; exit 1 ;;
esac

echo "$NEW_VERSION" | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+$' || { echo "ERROR: Invalid version: $NEW_VERSION" >&2; exit 1; }

read -rp "Changelog (optional): " CHANGELOG

echo ""
echo "==== Publishing v${SERVER_VER} -> v${NEW_VERSION} ===="

# Never expose a partly uploaded archive to devices polling the live URL.
STAGED=".backend-${NEW_VERSION}-$$"
bash "$UPLOAD" "$BACKEND_ARCHIVE" "${REMOTE_DIR}/${STAGED}"

# Update remote version.json directly via piping
SSH_KEY="$(cd "$SCRIPT_DIR/.." && pwd)/ssh.pem"
python3 -c '
import json, sys
json.dump({
    "version": sys.argv[1],
    "build_time": sys.argv[2],
    "changelog": sys.argv[3]
}, sys.stdout, indent=4, ensure_ascii=False)
' "$NEW_VERSION" "$(date -Iseconds)" "$CHANGELOG" | ssh -i "$SSH_KEY" -o StrictHostKeyChecking=no -o ConnectTimeout=10 root@"${SERVER_IP}" \
    "set -eu
     cd '${REMOTE_DIR}'
     cat > '${STAGED}.version'
     chmod 644 '${STAGED}.version'
     exec 9>.backend-publish.lock; flock -x 9
     python3 -c 'import json,sys; sys.exit(json.load(open(\"version.json\"))[\"version\"] != sys.argv[1])' '${SERVER_VER}'
     sha256sum -c '${STAGED}.sha256' --quiet
     sed 's/  .*/  backend.tar.gz/' '${STAGED}.sha256' > '${STAGED}.live-sha'
     chmod 644 '${STAGED}.live-sha'
     mv -f '${STAGED}' backend.tar.gz
     mv -f '${STAGED}.live-sha' backend.tar.gz.sha256
     mv -f '${STAGED}.version' version.json
     rm -f '${STAGED}.sha256'"

# Verify
CHECK_VER=$(curl -sf --connect-timeout 10 "${BASE_URL}/version.json" \
    | python3 -c "import json,sys; print(json.load(sys.stdin)['version'])" 2>/dev/null \
    || echo "FAIL")

if [ "$CHECK_VER" = "$NEW_VERSION" ]; then
    echo ""
    echo "==== Published ${PRODUCT} v${NEW_VERSION} ===="
else
    echo "ERROR: Verification failed! Got: $CHECK_VER, expected: $NEW_VERSION" >&2
    exit 1
fi
