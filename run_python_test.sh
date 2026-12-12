#!/usr/bin/env bash

# OpenSSH invokes this script as its password helper when sshpass is unavailable.
if [[ "${RELAY_TEST_ASKPASS:-0}" == "1" ]]; then
    printf '%s\n' "${RELAY_TEST_PASSWORD:-100200}"
    exit 0
fi

set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_PATH="$(readlink -f "${BASH_SOURCE[0]}")"
LOCAL_APP="${SCRIPT_DIR}/RelayProtection"
REMOTE_HOST="${REMOTE_HOST:-192.168.21.143}"
REMOTE_USER="${REMOTE_USER:-pi}"
REMOTE_PASSWORD="${REMOTE_PASSWORD:-100200}"
REMOTE_BASE="${REMOTE_BASE:-/home/pi/relay-python-test}"
REMOTE_CALIBRATION="${REMOTE_CALIBRATION:-/opt/RelayProtection/config/calibration.json}"
SERVICE_NAME="${SERVICE_NAME:-relay-protection.service}"
REMOTE_APP="${REMOTE_BASE}/RelayProtection"
REMOTE_STAGE="${REMOTE_BASE}/RelayProtection.next"

SSH_OPTIONS=(
    -F /dev/null
    -o ConnectTimeout=10
    -o ServerAliveInterval=15
    -o ServerAliveCountMax=3
    -o StrictHostKeyChecking=accept-new
    -o UserKnownHostsFile=/dev/null
)

ssh_remote() {
    RELAY_TEST_ASKPASS=1 \
    RELAY_TEST_PASSWORD="${REMOTE_PASSWORD}" \
    DISPLAY="${DISPLAY:-relay-test:0}" \
    SSH_ASKPASS_REQUIRE=force \
    SSH_ASKPASS="${SCRIPT_PATH}" \
        ssh "${SSH_OPTIONS[@]}" "${REMOTE_USER}@${REMOTE_HOST}" "$@"
}

die() {
    echo "[FAIL] $*" >&2
    exit 1
}

command -v ssh >/dev/null 2>&1 || die "本机未安装 ssh"
command -v base64 >/dev/null 2>&1 || die "本机未安装 base64"
command -v tar >/dev/null 2>&1 || die "本机未安装 tar"
[[ -d "${LOCAL_APP}" ]] || die "找不到本地程序目录: ${LOCAL_APP}"
[[ -f "${LOCAL_APP}/SysEngine.py" ]] || die "找不到主程序: ${LOCAL_APP}/SysEngine.py"
[[ "${REMOTE_USER}" =~ ^[a-zA-Z_][a-zA-Z0-9_-]*$ ]] || die "REMOTE_USER 格式不安全"
[[ "${REMOTE_HOST}" =~ ^[a-zA-Z0-9._:-]+$ ]] || die "REMOTE_HOST 格式不安全"
[[ "${REMOTE_BASE}" =~ ^/[a-zA-Z0-9._/-]+$ ]] || die "REMOTE_BASE 必须是安全的绝对路径"
[[ "${REMOTE_BASE}" != "/" && "${REMOTE_BASE}" != "/home" && "${REMOTE_BASE}" != "/home/${REMOTE_USER}" ]] \
    || die "REMOTE_BASE 范围过大"
[[ "${REMOTE_CALIBRATION}" =~ ^/[a-zA-Z0-9._/-]+$ ]] \
    || die "REMOTE_CALIBRATION 必须是安全的绝对路径"
[[ "${SERVICE_NAME}" =~ ^[a-zA-Z0-9_.@-]+\.service$ ]] || die "SERVICE_NAME 格式不安全"

PASSWORD_B64="$(printf '%s' "${REMOTE_PASSWORD}" | base64 | tr -d '\n')"

echo "[INFO] 全量上传 ${LOCAL_APP} ..."
ssh_remote "rm -rf '${REMOTE_STAGE}' && mkdir -p '${REMOTE_STAGE}'"
tar \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='.mypy_cache' \
    --exclude='.ruff_cache' \
    -C "${LOCAL_APP}" -czf - . \
    | ssh_remote "tar -xzf - -C '${REMOTE_STAGE}'"

ssh_remote "bash -s -- '${REMOTE_APP}' '${REMOTE_STAGE}' '${PASSWORD_B64}'" <<'REMOTE_REPLACE'
set -Eeuo pipefail

remote_app=$1
remote_stage=$2
sudo_password=$(printf '%s' "$3" | base64 -d)
remote_previous="${remote_app}.previous"

sudo_run() {
    if sudo -n true 2>/dev/null; then
        sudo "$@"
    else
        printf '%s\n' "$sudo_password" | sudo -S -p '' "$@"
    fi
}

restore_previous() {
    local exit_code=$?
    trap - EXIT
    if [[ ! -d "$remote_app" && -d "$remote_previous" ]]; then
        mv "$remote_previous" "$remote_app"
    fi
    exit "$exit_code"
}
trap restore_previous EXIT

sudo_run rm -rf "$remote_previous"
if [[ -d "$remote_app" ]]; then
    mv "$remote_app" "$remote_previous"
fi
mv "$remote_stage" "$remote_app"
sudo_run rm -rf "$remote_previous"
trap - EXIT

echo "[OK] 已用本地完整目录覆盖: ${remote_app}"
REMOTE_REPLACE

read -r -d '' REMOTE_RUNNER <<'REMOTE_SCRIPT' || true
set -Eeuo pipefail

remote_base=$1
service_name=$2
sudo_password=$(printf '%s' "$3" | base64 -d)
remote_calibration=$4
remote_app="${remote_base}/RelayProtection"
remote_venv="${remote_base}/.venv"
state_file="${remote_base}/.service-state"

sudo_run() {
    if sudo -n true 2>/dev/null; then
        sudo "$@"
    else
        printf '%s\n' "$sudo_password" | sudo -S -p '' "$@"
    fi
}

[[ -f "${remote_app}/SysEngine.py" ]] || {
    echo "[FAIL] 未找到 ${remote_app}/SysEngine.py，请先运行部署脚本。" >&2
    exit 1
}
[[ -x "${remote_venv}/bin/python" ]] || {
    echo "[FAIL] 未找到 ${remote_venv}/bin/python，请先运行部署脚本。" >&2
    exit 1
}

if [[ ! -f "$state_file" ]]; then
    if systemctl is-active --quiet "$service_name"; then
        printf '%s\n' active > "$state_file"
    else
        printf '%s\n' inactive > "$state_file"
    fi
fi
original_state=$(<"$state_file")

cleanup() {
    local exit_code=$?
    trap - EXIT INT TERM HUP
    echo
    if [[ "$original_state" == "active" ]]; then
        echo "[INFO] 正在恢复 ${service_name} ..."
        if sudo_run systemctl start "$service_name"; then
            echo "[OK] ${service_name} 已恢复运行。"
            rm -f "$state_file"
        else
            echo "[FAIL] ${service_name} 恢复失败，请手动检查。" >&2
        fi
    else
        echo "[INFO] ${service_name} 测试前未运行，因此保持停止状态。"
        rm -f "$state_file"
    fi
    exit "$exit_code"
}

trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

echo "[INFO] 确保 ${service_name} 已停止 ..."
sudo_run systemctl stop "$service_name"

# 本地源码中的 calibration.json 只是开发副本。正式服务停止后，再以设备
# 正式安装目录中已经校准好的参数覆盖测试副本，避免并发写入和默认参数启动。
if ! sudo_run test -f "$remote_calibration"; then
    echo "[FAIL] 未找到正式环境校准文件: ${remote_calibration}" >&2
    exit 1
fi
mkdir -p "${remote_app}/config"
calibration_target="${remote_app}/config/calibration.json"
calibration_stage="${calibration_target}.next"
sudo_run install \
    -m 0644 \
    -o "$(id -u)" \
    -g "$(id -g)" \
    "$remote_calibration" \
    "$calibration_stage"

if ! "${remote_venv}/bin/python" - "$calibration_stage" <<'PY_CALIBRATION'
import json
import math
import sys


def fail(message):
    print(f"[FAIL] 校准文件无效: {message}", file=sys.stderr)
    raise SystemExit(1)


path = sys.argv[1]
try:
    with open(path, "r", encoding="utf-8") as stream:
        data = json.load(stream)
except (OSError, ValueError) as exc:
    fail(str(exc))

if not isinstance(data, dict):
    fail("顶层必须是 JSON 对象")

channels = set()
for key, entry in data.items():
    try:
        channel = int(key)
    except (TypeError, ValueError):
        fail(f"通道键 {key!r} 不是整数")
    if key != str(channel) or not 0 <= channel <= 15:
        fail(f"通道键 {key!r} 必须是 0..15 的规范十进制字符串")
    if not isinstance(entry, list) or len(entry) != 3:
        fail(f"通道 {channel} 必须包含 [bias, factorDc, factorAc]")
    if any(
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        for value in entry
    ):
        fail(f"通道 {channel} 的三个参数必须是有限数值")
    if entry[1] == 0 or entry[2] <= 0:
        fail(f"通道 {channel} 的 DC 系数不能为 0，AC 系数必须为正")
    channels.add(channel)

missing = sorted(set(range(12)) - channels)
if missing:
    fail(f"缺少有效输出通道: {missing}")
PY_CALIBRATION
then
    sudo_run rm -f "$calibration_stage"
    exit 1
fi

mv -f "$calibration_stage" "$calibration_target"
echo "[OK] 已复制正式环境校准参数: ${remote_calibration}"

# The optional frequency table belongs to this device as well. Never use a
# developer's table when the installed device has no frequency calibration.
frequency_source="${remote_calibration%/*}/calibration_ac_frequency.json"
frequency_target="${remote_app}/config/calibration_ac_frequency.json"
if sudo_run test -f "$frequency_source"; then
    sudo_run install -m 0644 -o "$(id -u)" -g "$(id -g)" \
        "$frequency_source" "${frequency_target}.next"
    "${remote_venv}/bin/python" - "${frequency_target}.next" "$remote_app" <<'PY_FREQUENCY'
import json
import sys
sys.path.insert(0, sys.argv[2])
from logic.Calibration import Calibration
with open(sys.argv[1], encoding="utf-8") as stream:
    Calibration.ValidateFrequencyData(json.load(stream))
PY_FREQUENCY
    mv -f "${frequency_target}.next" "$frequency_target"
    echo "[OK] 已复制正式环境频率校准参数: ${frequency_source}"
else
    # A valid empty table explicitly selects the old single AC coefficient.
    "${remote_venv}/bin/python" - "$frequency_target" "$remote_app" <<'PY_EMPTY_FREQUENCY'
import sys
sys.path.insert(0, sys.argv[2])
from logic.Calibration import Calibration
Calibration.AtomicWriteJson(sys.argv[1], Calibration.EmptyFrequencyData())
PY_EMPTY_FREQUENCY
    echo "[INFO] 正式设备没有频率表，使用原 DC/50Hz 校准参数。"
fi

echo "[INFO] 启动 ${remote_app}/SysEngine.py"
echo "[INFO] 实时输出如下；按 Ctrl+C 结束测试并恢复正式服务。"
echo "----------------------------------------------------------------"

cd "$remote_app"
sudo_run env PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    "${remote_venv}/bin/python" -u SysEngine.py
REMOTE_SCRIPT

RUNNER_B64="$(printf '%s' "${REMOTE_RUNNER}" | base64 | tr -d '\n')"
REMOTE_COMMAND="printf '%s' '${RUNNER_B64}' | base64 -d | bash -s -- '${REMOTE_BASE}' '${SERVICE_NAME}' '${PASSWORD_B64}' '${REMOTE_CALIBRATION}'"

RELAY_TEST_ASKPASS=1 \
RELAY_TEST_PASSWORD="${REMOTE_PASSWORD}" \
DISPLAY="${DISPLAY:-relay-test:0}" \
SSH_ASKPASS_REQUIRE=force \
SSH_ASKPASS="${SCRIPT_PATH}" \
    ssh -tt "${SSH_OPTIONS[@]}" "${REMOTE_USER}@${REMOTE_HOST}" "${REMOTE_COMMAND}"
