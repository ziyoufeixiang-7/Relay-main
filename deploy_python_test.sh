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
SERVICE_NAME="${SERVICE_NAME:-relay-protection.service}"
REMOTE_APP="${REMOTE_BASE}/RelayProtection"
REMOTE_STAGE="${REMOTE_BASE}/RelayProtection.next"
REMOTE_VENV="${REMOTE_BASE}/.venv"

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

[[ -d "${LOCAL_APP}" ]] || die "找不到本地程序目录: ${LOCAL_APP}"
[[ -f "${LOCAL_APP}/SysEngine.py" ]] || die "找不到主程序: ${LOCAL_APP}/SysEngine.py"
command -v ssh >/dev/null 2>&1 || die "本机未安装 ssh"
command -v tar >/dev/null 2>&1 || die "本机未安装 tar"
command -v base64 >/dev/null 2>&1 || die "本机未安装 base64"

[[ "${REMOTE_USER}" =~ ^[a-zA-Z_][a-zA-Z0-9_-]*$ ]] || die "REMOTE_USER 格式不安全"
[[ "${REMOTE_HOST}" =~ ^[a-zA-Z0-9._:-]+$ ]] || die "REMOTE_HOST 格式不安全"
[[ "${REMOTE_BASE}" =~ ^/[a-zA-Z0-9._/-]+$ ]] || die "REMOTE_BASE 必须是安全的绝对路径"
[[ "${REMOTE_BASE}" != "/" && "${REMOTE_BASE}" != "/home" && "${REMOTE_BASE}" != "/home/${REMOTE_USER}" ]] \
    || die "REMOTE_BASE 范围过大"
[[ "${SERVICE_NAME}" =~ ^[a-zA-Z0-9_.@-]+\.service$ ]] || die "SERVICE_NAME 格式不安全"

PASSWORD_B64="$(printf '%s' "${REMOTE_PASSWORD}" | base64 | tr -d '\n')"
SERVICE_PAUSED=0
DEPLOY_COMPLETE=0

restore_after_failure() {
    local exit_code=$?
    trap - EXIT
    if (( SERVICE_PAUSED == 1 && DEPLOY_COMPLETE == 0 )); then
        echo "[WARN] 部署未完成，正在恢复 ${SERVICE_NAME} ..." >&2
        ssh_remote "bash -s -- '${REMOTE_BASE}' '${SERVICE_NAME}' '${PASSWORD_B64}'" <<'REMOTE_RESTORE' || true
set -u
remote_base=$1
service_name=$2
sudo_password=$(printf '%s' "$3" | base64 -d)
state_file="${remote_base}/.service-state"
if [[ ! -f "$state_file" || "$(<"$state_file")" == "active" ]]; then
    if sudo -n true 2>/dev/null; then
        sudo systemctl start "$service_name"
    else
        printf '%s\n' "$sudo_password" | sudo -S -p '' systemctl start "$service_name"
    fi
fi
REMOTE_RESTORE
    fi
    exit "${exit_code}"
}
trap restore_after_failure EXIT

echo "[INFO] 连接 ${REMOTE_USER}@${REMOTE_HOST} ..."
SERVICE_PAUSED=1
ssh_remote "bash -s -- '${REMOTE_BASE}' '${SERVICE_NAME}' '${PASSWORD_B64}'" <<'REMOTE_PREPARE'
set -Eeuo pipefail

remote_base=$1
service_name=$2
sudo_password=$(printf '%s' "$3" | base64 -d)
remote_venv="${remote_base}/.venv"

sudo_run() {
    if sudo -n true 2>/dev/null; then
        sudo "$@"
    else
        printf '%s\n' "$sudo_password" | sudo -S -p '' "$@"
    fi
}

echo "[INFO] 远端系统: $(uname -m), $(python3 --version 2>&1)"
mkdir -p "$remote_base"

if [[ ! -f "${remote_base}/.service-state" ]]; then
    if systemctl is-active --quiet "$service_name"; then
        printf '%s\n' active > "${remote_base}/.service-state"
    else
        printf '%s\n' inactive > "${remote_base}/.service-state"
    fi
fi

echo "[INFO] 临时停止 ${service_name} ..."
sudo_run systemctl stop "$service_name"

if [[ ! -x "${remote_venv}/bin/python" ]]; then
    echo "[INFO] 创建远端虚拟环境: ${remote_venv}"
    if ! python3 -m venv "$remote_venv"; then
        echo "[INFO] 安装 python3-venv 后重试 ..."
        rm -rf "$remote_venv"
        sudo_run apt-get update
        sudo_run apt-get install -y python3-venv
        python3 -m venv "$remote_venv"
    fi
else
    echo "[INFO] 复用远端虚拟环境: ${remote_venv}"
fi

cat > "${remote_base}/requirements.runtime.txt" <<'REQUIREMENTS'
gpiozero==2.0.1
orjson==3.11.9
pyserial==3.5
pyserial-asyncio==0.6
PyVISA==1.16.2
PyVISA-py==0.8.1
rpi-lgpio==0.6
uvloop==0.22.1
websockets==16.0
REQUIREMENTS

echo "[INFO] 安装/校验 Python 运行依赖 ..."
if ! command -v swig >/dev/null 2>&1 \
    || ! dpkg-query -W -f='${Status}' liblgpio-dev 2>/dev/null | grep -q 'ok installed'; then
    echo "[INFO] 安装 rpi-lgpio 所需的系统构建工具 ..."
    sudo_run apt-get update
    sudo_run env DEBIAN_FRONTEND=noninteractive apt-get install -y \
        swig build-essential python3-dev liblgpio-dev
fi
"${remote_venv}/bin/python" -m pip install --disable-pip-version-check \
    -r "${remote_base}/requirements.runtime.txt"
REMOTE_PREPARE

echo "[INFO] 上传 Python 程序到临时目录 ..."
ssh_remote "rm -rf '${REMOTE_STAGE}' && mkdir -p '${REMOTE_STAGE}'"
tar \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='.mypy_cache' \
    --exclude='.ruff_cache' \
    -C "${LOCAL_APP}" -czf - . \
    | ssh_remote "tar -xzf - -C '${REMOTE_STAGE}'"

ssh_remote "bash -s -- '${REMOTE_APP}' '${REMOTE_STAGE}' '${REMOTE_VENV}'" <<'REMOTE_FINALIZE'
set -Eeuo pipefail

remote_app=$1
remote_stage=$2
remote_venv=$3
remote_previous="${remote_app}.previous"

rm -rf "$remote_previous"
if [[ -d "$remote_app" ]]; then
    mv "$remote_app" "$remote_previous"
fi
mv "$remote_stage" "$remote_app"
rm -rf "$remote_previous"

cd "$remote_app"
"${remote_venv}/bin/python" -c \
    'import gpiozero, orjson, pyvisa, serial_asyncio, uvloop, websockets; print("[OK] Python 运行依赖导入成功")'
"${remote_venv}/bin/python" -m py_compile SysEngine.py
echo "[OK] 主程序语法检查通过: ${remote_app}/SysEngine.py"
REMOTE_FINALIZE

DEPLOY_COMPLETE=1
trap - EXIT

echo
echo "[OK] 部署完成，正式服务当前保持暂停。"
echo "[INFO] 运行 ${SCRIPT_DIR}/run_python_test.sh 可启动 Python 主程序并查看实时输出。"
echo "[INFO] 按 Ctrl+C 结束测试后，运行脚本会自动恢复 ${SERVICE_NAME}。"
