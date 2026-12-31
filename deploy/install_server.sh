#!/usr/bin/env bash
# ==============================================================================
# 1-Command Installer: KrakenSDR Central Fusion & ATAK Server (Ubuntu / Debian)
# Usage:
#   sudo bash deploy/install_server.sh [--port 8080] [--user <linux_user>] [--no-chrony]
# ==============================================================================
set -euo pipefail

PORT=8080
RUN_USER="${SUDO_USER:-$(whoami)}"
SETUP_CHRONY=1
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
CFG_DIR="/etc/kraken-df"
CFG_FILE="${CFG_DIR}/server.yaml"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port) PORT="$2"; shift 2 ;;
    --user) RUN_USER="$2"; shift 2 ;;
    --no-chrony) SETUP_CHRONY=0; shift ;;
    -h|--help)
      echo "Usage: sudo bash deploy/install_server.sh [--port 8080] [--user <linux_user>] [--no-chrony]"
      exit 0
      ;;
    *) echo "Unknown option: $1"; exit 1 ;;
  esac
done

if [[ "${EUID}" -ne 0 ]]; then
  echo "[ERROR] Please run with sudo: sudo bash deploy/install_server.sh"
  exit 1
fi

echo "=== [1/5] Installing OS packages (Python 3, venv, OpenSSL, Chrony) ==="
apt-get update -qq
PKGS=(python3 python3-venv python3-pip openssl curl)
if [[ "${SETUP_CHRONY}" -eq 1 ]]; then
  PKGS+=(chrony)
fi
apt-get install -y -qq "${PKGS[@]}"

echo "=== [2/5] Setting up Python virtualenv & dependencies in ${APP_DIR}/.venv ==="
sudo -u "${RUN_USER}" python3 -m venv "${APP_DIR}/.venv"
sudo -u "${RUN_USER}" "${APP_DIR}/.venv/bin/pip" install --upgrade pip -q
sudo -u "${RUN_USER}" "${APP_DIR}/.venv/bin/pip" install -r "${APP_DIR}/requirements.txt" -q

echo "=== [3/5] Preparing configuration (${CFG_FILE}) & data directories ==="
mkdir -p "${CFG_DIR}" "${APP_DIR}/data/missions" "${APP_DIR}/data/tiles" "${APP_DIR}/data/maps" "${APP_DIR}/certs/tak"
if [[ ! -f "${CFG_FILE}" ]]; then
  cp "${APP_DIR}/config/server.example.yaml" "${CFG_FILE}"
  sed -i "s/^port: .*/port: ${PORT}/" "${CFG_FILE}"
  echo "  -> Created default config at ${CFG_FILE}"
else
  echo "  -> Existing ${CFG_FILE} preserved"
fi
chown -R "${RUN_USER}:${RUN_USER}" "${APP_DIR}/data" "${APP_DIR}/certs" "${CFG_DIR}"

if [[ "${SETUP_CHRONY}" -eq 1 ]] && [[ -f "${APP_DIR}/deploy/chrony-server.conf" ]]; then
  echo "=== [4/5] Configuring Chrony local NTP fallback server for field Pis ==="
  mkdir -p /etc/chrony/conf.d
  cp "${APP_DIR}/deploy/chrony-server.conf" /etc/chrony/conf.d/kraken-server-ntp.conf
  systemctl enable --now chrony >/dev/null 2>&1 || true
  systemctl restart chrony >/dev/null 2>&1 || true
else
  echo "=== [4/5] Skipping Chrony setup (--no-chrony) ==="
fi

echo "=== [5/5] Installing & starting systemd service (kraken-server.service) ==="
cat >/etc/systemd/system/kraken-server.service <<EOF
[Unit]
Description=KrakenSDR 3-Station Central Fusion & ATAK Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
WorkingDirectory=${APP_DIR}
Environment=KRAKEN_DF_CONFIG=${CFG_FILE}
ExecStart=${APP_DIR}/.venv/bin/uvicorn kraken_df.server.app:app --host 0.0.0.0 --port ${PORT}
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now kraken-server.service

HOST_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || echo '127.0.0.1')"
echo ""
echo "========================================================================"
echo "  KrakenSDR Central Server installed & running!"
echo "  Dashboard URL : http://${HOST_IP}:${PORT}"
echo "  Config file   : ${CFG_FILE}"
echo "  Check logs    : journalctl -u kraken-server -f"
echo "  Pre-flight    : ${APP_DIR}/.venv/bin/python ${APP_DIR}/tools/preflight_check.py --mode server"
echo "========================================================================"
