#!/usr/bin/env bash
# Automated GPS + Chrony Time Synchronization Setup for KrakenSDR Raspberry Pi Stations
# Supports:
#   --mode usb   : USB GPS receiver (e.g. u-blox VK-162 / BU-353N) -> ~10-50 ms offline accuracy
#   --mode pps   : UART GPS + 1PPS on GPIO 18 (e.g. u-blox NEO-M8N/M9N) -> <10 us Stratum-1 accuracy
#   --server-ip  : Optional Central Fusion Server IP as Tier-2 LAN/VPN NTP fallback
#   --verify     : Show current chrony & gpsd sync status without modifying config
#
# Example:
#   sudo bash deploy/setup_gps_timesync.sh --mode usb --device /dev/ttyACM0 --server-ip 100.64.0.1
#   sudo bash deploy/setup_gps_timesync.sh --mode pps --device /dev/ttyAMA0 --pps-gpio 18 --server-ip 100.64.0.1

set -euo pipefail

MODE="usb"
DEVICE=""
PPS_GPIO="18"
SERVER_IP=""
VERIFY_ONLY="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode)
      MODE="$2"
      shift 2
      ;;
    --device)
      DEVICE="$2"
      shift 2
      ;;
    --pps-gpio)
      PPS_GPIO="$2"
      shift 2
      ;;
    --server-ip)
      SERVER_IP="$2"
      shift 2
      ;;
    --verify)
      VERIFY_ONLY="true"
      shift
      ;;
    -h|--help)
      sed -n '2,12p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

verify_status() {
  echo "=== Chrony Tracking ==="
  chronyc tracking || true
  echo ""
  echo "=== Chrony Sources ==="
  chronyc sources -v || true
  echo ""
  echo "=== GPSD Quick Check (3 lines) ==="
  timeout 4 gpspipe -w -n 3 2>/dev/null || echo "gpsd not streaming yet (check GPS antenna / sky view)"
}

if [[ "$VERIFY_ONLY" == "true" ]]; then
  verify_status
  exit 0
fi

if [[ "$EUID" -ne 0 ]]; then
  echo "Please run with sudo: sudo bash $0 $*" >&2
  exit 1
fi

if [[ -z "$DEVICE" ]]; then
  if [[ "$MODE" == "pps" ]]; then
    DEVICE="/dev/ttyAMA0"
  elif [[ -e "/dev/ttyACM0" ]]; then
    DEVICE="/dev/ttyACM0"
  else
    DEVICE="/dev/ttyUSB0"
  fi
fi

echo "[1/5] Installing gpsd, gpsd-clients, chrony, and pps-tools..."
apt-get update -qq
apt-get install -y -qq gpsd gpsd-clients chrony pps-tools

# Disable systemd-timesyncd so it does not conflict with chrony
systemctl disable --now systemd-timesyncd 2>/dev/null || true

echo "[2/5] Configuring gpsd for mode=${MODE}, device=${DEVICE}..."
GPSD_DEVICES="$DEVICE"
if [[ "$MODE" == "pps" ]]; then
  GPSD_DEVICES="${DEVICE} /dev/pps0"
fi

cat >/etc/default/gpsd <<EOF
# Managed by kraken-df-atak/deploy/setup_gps_timesync.sh
START_DAEMON="true"
USBAUTO="true"
DEVICES="${GPSD_DEVICES}"
GPSD_OPTIONS="-n -G"
EOF

if [[ "$MODE" == "pps" ]]; then
  echo "[3/5] Enabling pps-gpio overlay on GPIO ${PPS_GPIO}..."
  BOOT_CFG="/boot/firmware/config.txt"
  [[ -f "$BOOT_CFG" ]] || BOOT_CFG="/boot/config.txt"
  if [[ -f "$BOOT_CFG" ]] && ! grep -q "dtoverlay=pps-gpio" "$BOOT_CFG"; then
    cat >>"$BOOT_CFG" <<EOF

# KrakenSDR DF GPS 1PPS Stratum-1 Time Sync
dtoverlay=pps-gpio,gpiopin=${PPS_GPIO}
enable_uart=1
EOF
    echo "  -> Added dtoverlay=pps-gpio,gpiopin=${PPS_GPIO} to ${BOOT_CFG} (reboot required for /dev/pps0)"
  fi
  if ! grep -q "^pps-gpio" /etc/modules 2>/dev/null; then
    echo "pps-gpio" >> /etc/modules
  fi
else
  echo "[3/5] USB GPS mode — skipping GPIO PPS overlay."
fi

echo "[4/5] Writing /etc/chrony/conf.d/kraken-gps.conf..."
mkdir -p /etc/chrony/conf.d
{
  echo "# Managed by kraken-df-atak/deploy/setup_gps_timesync.sh"
  echo "# Allow immediate clock step on Raspberry Pi boot (no RTC battery)"
  echo "makestep 1.0 -1"
  echo ""
  if [[ "$MODE" == "pps" ]]; then
    echo "# Tier 1: Local GPS NMEA (SHM 0) + Hardware 1PPS (/dev/pps0) -> Stratum-1 (<10 us)"
    echo "refclock SHM 0 refid GPS precision 1e-1 offset 0.100 delay 0.2 noselect"
    echo "refclock PPS /dev/pps0 refid PPS lock GPS precision 1e-7 prefer"
  else
    echo "# Tier 1: Local USB GPS NMEA via gpsd SHM 0 (~10-50 ms offline)"
    echo "refclock SHM 0 refid GPS precision 1e-1 offset 0.080 delay 0.2 prefer"
  fi
  echo ""
  if [[ -n "$SERVER_IP" ]]; then
    echo "# Tier 2: Central Fusion Server Local NTP fallback over LAN/VPN"
    echo "server ${SERVER_IP} iburst minpoll 4 maxpoll 6"
    echo ""
  fi
  echo "# Tier 3: Thailand public NTP pool (when internet is available)"
  echo "pool th.pool.ntp.org iburst maxsources 3"
} >/etc/chrony/conf.d/kraken-gps.conf

echo "[5/5] Restarting gpsd and chrony..."
systemctl enable --now gpsd
systemctl restart gpsd
systemctl enable --now chrony
systemctl restart chrony

sleep 2
verify_status
echo ""
echo "Done! Tip: Set 'gps_source: gpsd' in station.yaml so the Edge Agent reads GPS position & heading from gpsd too."
if [[ "$MODE" == "pps" ]]; then
  echo "NOTE: Reboot this Raspberry Pi once so /dev/pps0 activates."
fi
