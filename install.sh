#!/bin/bash
# One-command install for the shed solar Tesla charger on a Raspberry Pi.
#
#   bash install.sh                    install or update, keep the password
#   bash install.sh --reset-password   same, and make a new dashboard password
#
# Normally run as your own user over SSH. On a card prepared with
# firstboot.sh it runs by itself on the first boot, as root with SOLAR_USER
# set, and does the same thing for that user.
#
# Safe to run again after copying in new code. Everything else (car backend,
# VIN, token, battery policy, inverter port, Wi-Fi) is set on the web page.

set -euo pipefail
cd "$(dirname "$0")"
APP_DIR=$(pwd)
PORT=8080
HTTPS_PORT=8443

if [ "$(id -u)" -eq 0 ]; then
  USER_NAME=${SOLAR_USER:-}
  if [ -z "$USER_NAME" ] || ! id "$USER_NAME" >/dev/null 2>&1; then
    echo "Run this as your normal user (it uses sudo where needed), or as root with SOLAR_USER=<user>."
    exit 1
  fi
  sudo() { "$@"; }
  as_user() { runuser -u "$USER_NAME" -- "$@"; }
  chown -R "$USER_NAME:$USER_NAME" "$APP_DIR"
else
  USER_NAME=$(whoami)
  as_user() { "$@"; }
fi
chmod +x ./*.sh
step() { printf '\n==> %s\n' "$*"; }

step "System packages"
PKGS="python3-venv python3-pip curl avahi-daemon openssl"
if dpkg -s $PKGS >/dev/null 2>&1; then
  echo "already installed"   # no internet needed to re-run the installer after an update
else
  sudo apt-get update -qq
  sudo apt-get install -y -qq $PKGS >/dev/null
fi
sudo systemctl enable -q --now ssh 2>/dev/null || true   # headless: never lose SSH

step "Permissions: inverter USB port, system journal, network"
sudo usermod -aG dialout,systemd-journal,netdev "$USER_NAME"
echo 'KERNEL=="hidraw*", SUBSYSTEM=="hidraw", MODE="0660", GROUP="dialout"' |
  sudo tee /etc/udev/rules.d/90-sungold-hidraw.rules >/dev/null
sudo udevadm control --reload-rules && sudo udevadm trigger || true

step "Keep the system journal on disk, capped (survives reboots, so crashes can be traced)"
sudo mkdir -p /etc/systemd/journald.conf.d /var/log/journal
printf '[Journal]\nStorage=persistent\nSystemMaxUse=200M\nSystemKeepFree=1G\nMaxFileSec=1week\nMaxRetentionSec=6month\nSyncIntervalSec=1m\n' |
  sudo tee /etc/systemd/journald.conf.d/solar.conf >/dev/null
sudo systemctl restart systemd-journald && sudo journalctl --flush || true

step "No swap file on the SD card (these services never need one)"
if systemctl list-unit-files dphys-swapfile.service >/dev/null 2>&1; then
  sudo systemctl disable --now dphys-swapfile >/dev/null 2>&1 || true
  sudo dphys-swapfile uninstall >/dev/null 2>&1 || true
fi

step "Wi-Fi power saving off (the usual cause of a shed Pi dropping off the network)"
sudo mkdir -p /etc/NetworkManager/conf.d
printf '[connection]\nwifi.powersave = 2\n' |
  sudo tee /etc/NetworkManager/conf.d/solar-wifi-powersave.conf >/dev/null
for dev in /sys/class/net/wl*; do
  [ -e "$dev" ] && command -v iw >/dev/null && sudo iw dev "$(basename "$dev")" set power_save off 2>/dev/null || true
done

step "Bonjour: advertise $(hostname).local over IPv4 only (iPhones pick the IPv6 answer first and then stall)"
if [ -f /etc/avahi/avahi-daemon.conf ]; then
  sudo sed -i -E 's/^#?\s*use-ipv6=.*/use-ipv6=no/; s/^#?\s*publish-aaaa-on-ipv4=.*/publish-aaaa-on-ipv4=no/; s/^#?\s*publish-a-on-ipv6=.*/publish-a-on-ipv6=no/' /etc/avahi/avahi-daemon.conf
  grep -q '^publish-aaaa-on-ipv4=' /etc/avahi/avahi-daemon.conf || sudo sed -i 's/^\[publish\]/[publish]\npublish-aaaa-on-ipv4=no/' /etc/avahi/avahi-daemon.conf
  sudo systemctl restart avahi-daemon 2>/dev/null || true
fi

step "Automatic security updates (reboots at 03:30 only when an update needs it)"
sudo ./auto_updates.sh 03:30 || echo "skipped (no internet?); run again later: sudo ./auto_updates.sh"

step "Hardware watchdog (the Pi reboots itself if the kernel ever locks up)"
NEED_REBOOT=""
for boot_cfg in /boot/firmware/config.txt /boot/config.txt; do
  [ -f "$boot_cfg" ] || continue
  if ! grep -q '^dtparam=watchdog=on' "$boot_cfg"; then
    printf '\n# Shed solar: hardware watchdog\ndtparam=watchdog=on\n' | sudo tee -a "$boot_cfg" >/dev/null
    NEED_REBOOT=1
  fi
  break
done
sudo mkdir -p /etc/systemd/system.conf.d
printf '[Manager]\nRuntimeWatchdogSec=15\nShutdownWatchdogSec=2min\n' |
  sudo tee /etc/systemd/system.conf.d/solar-watchdog.conf >/dev/null
sudo systemctl daemon-reexec || true

step "Python environment"
[ -d .venv ] || as_user python3 -m venv .venv
as_user .venv/bin/pip install -q --upgrade pip
as_user .venv/bin/pip install -q -r requirements.txt
[ -f config.json ] || as_user cp config.example.json config.json   # first install from a git checkout
chmod 600 config.json

PASSWORD=""
if [ ! -f auth.json ] || [ "${1:-}" = "--reset-password" ]; then
  step "Dashboard password"
  PASSWORD=$(as_user .venv/bin/python sungold_monitor.py --new-password)
fi
chmod 600 auth.json

step "Let the dashboard restart services, reboot, and manage Wi-Fi (sudo without a password for these only)"
SYSTEMCTL=$(command -v systemctl)
RULES="$USER_NAME ALL=(root) NOPASSWD: $SYSTEMCTL restart solar-tesla, $SYSTEMCTL restart sungold-monitor, $SYSTEMCTL reboot, $SYSTEMCTL poweroff"
# nmcli is allowed with any arguments (scan, join, forget, hotspot): that is all of NetworkManager,
# stored Wi-Fi passwords included, for this user and for whoever is logged in to the dashboard.
if command -v nmcli >/dev/null; then
  RULES="$RULES, $(command -v nmcli) *"
fi
# Check the file before it goes live: sudo ignores names with a dot, and a bad
# sudoers file would lock every sudo command on a headless Pi.
printf '%s\n' "$RULES" | sudo tee /etc/sudoers.d/solar.new >/dev/null
sudo chmod 440 /etc/sudoers.d/solar.new
if sudo visudo -cf /etc/sudoers.d/solar.new >/dev/null; then
  sudo mv /etc/sudoers.d/solar.new /etc/sudoers.d/solar
else
  sudo rm -f /etc/sudoers.d/solar.new
  echo "   (sudo allowlist did not validate; the dashboard cannot restart services or join Wi-Fi)"
fi

HOTSPOT_PW=""
if command -v nmcli >/dev/null; then
  HOTSPOT_SSID=$(hostname)   # named after the Pi
  step "Fallback hotspot '$HOTSPOT_SSID' (only comes up when the Pi cannot reach your Wi-Fi)"
  if [ ! -f hotspot.txt ]; then
    as_user .venv/bin/python -c 'from common import new_password; print(new_password())' > hotspot.txt
  fi
  chmod 600 hotspot.txt
  # The redirect above ran in this shell: on a first-boot install that is root, and a root-owned
  # hotspot.txt would hide the password from the Pi tab and break the backup download.
  [ "$(id -u)" -eq 0 ] && chown "$USER_NAME:" hotspot.txt
  HOTSPOT_PW=$(cat hotspot.txt)
  if sudo nmcli -t -f NAME con show 2>/dev/null | grep -qx shed-hotspot; then
    sudo nmcli con modify shed-hotspot 802-11-wireless.ssid "$HOTSPOT_SSID" wifi-sec.psk "$HOTSPOT_PW" >/dev/null
  else
    sudo nmcli con add type wifi ifname wlan0 con-name shed-hotspot autoconnect no ssid "$HOTSPOT_SSID" \
      mode ap 802-11-wireless.band bg ipv4.method shared ipv6.method disabled \
      wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$HOTSPOT_PW" >/dev/null ||
      echo "   (could not create the hotspot connection; NetworkManager may not be running yet)"
  fi

  step "Network watchdog (bounces Wi-Fi, then starts the hotspot, if the network is lost)"
  sudo tee /etc/systemd/system/solar-net-watchdog.service >/dev/null <<EOF
[Unit]
Description=Shed solar: network watchdog
After=network.target

[Service]
Type=oneshot
ExecStart=/bin/bash ${APP_DIR}/net_watchdog.sh
EOF
  sudo tee /etc/systemd/system/solar-net-watchdog.timer >/dev/null <<EOF
[Unit]
Description=Shed solar: network watchdog every 2 minutes

[Timer]
OnBootSec=3min
OnUnitActiveSec=2min
AccuracySec=20s

[Install]
WantedBy=timers.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable -q --now solar-net-watchdog.timer
fi

step "Services"
write_service() {  # name, description, script, extra lines
  sudo tee "/etc/systemd/system/$1.service" >/dev/null <<EOF
[Unit]
Description=$2
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${USER_NAME}
SupplementaryGroups=dialout systemd-journal
WorkingDirectory=${APP_DIR}
ExecStart=${APP_DIR}/.venv/bin/python -u $3
Environment=SOLAR_RUN_DIR=/run/solar
RuntimeDirectory=solar
RuntimeDirectoryPreserve=yes
Restart=always
RestartSec=10
WatchdogSec=${5:-300}
$4

[Install]
WantedBy=multi-user.target
EOF
}
# The reader notifies every poll; a wedged USB serial port once froze it, so a short watchdog.
write_service sungold-monitor "Sungold inverter reader and dashboard" sungold_monitor.py "" 90
write_service solar-tesla "Solar-only Tesla charger" charger.py "TimeoutStopSec=120"
sudo systemctl daemon-reload
sudo systemctl enable -q sungold-monitor solar-tesla
sudo systemctl restart sungold-monitor solar-tesla

step "Waiting for the dashboard"
for _ in $(seq 1 20); do
  curl -s -o /dev/null "http://127.0.0.1:${PORT}/login" && break
  sleep 1
done

echo
echo "================================================================"
echo " Installed. Open the dashboard from a phone or computer on your Wi-Fi:"
echo
echo "   https://$(hostname).local:${HTTPS_PORT}"
for ip in $(hostname -I); do
  case "$ip" in *:*) ;; *) echo "   https://${ip}:${HTTPS_PORT}" ;; esac
done
echo
echo " The Pi signs its own certificate. The browser warns once; to remove the"
echo " warning and let Safari fill the password, open /setup on the dashboard."
echo " (http://$(hostname).local:${PORT} forwards to the secure address.)"
echo
if [ -n "$PASSWORD" ]; then
  echo " Password: ${PASSWORD}"
  echo " (Change it in Settings. Lost it? Run: bash install.sh --reset-password)"
else
  echo " Password: unchanged. Lost it? Run: bash install.sh --reset-password"
fi
if [ -n "$HOTSPOT_PW" ]; then
  echo
  echo " If the Pi ever cannot reach your Wi-Fi for 8 minutes, it starts its own"
  echo " hotspot. Join it from a phone and open https://10.42.0.1:${HTTPS_PORT}"
  echo "   Wi-Fi name: ${HOTSPOT_SSID}    password: ${HOTSPOT_PW}"
fi
echo
echo " The car backend starts as dry-run. Set it up in Settings > Car connection."
echo " Logs: the dashboard's Logs tab, or journalctl -u solar-tesla -u sungold-monitor -f"
if [ -n "$NEED_REBOOT" ]; then
  echo
  echo " Reboot once (Pi tab > Reboot, or sudo reboot) to turn on the hardware watchdog."
fi
echo "================================================================"
