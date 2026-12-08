#!/bin/bash
# Prepare the car Pi's SD card (the Bluetooth end next to the car) so it sets
# itself up on first boot. Run from your computer, after writing a plain
# Raspberry Pi OS Lite image to the card (see BLUETOOTH.md).
#
#   bash zero/prepare_zero_card.sh /run/media/$USER/bootfs "WIFI_NAME" "WIFI_PASSWORD" [user] [hostname]
#
# Needs: zero/tesla-control (cross-compiled for the car Pi), zero/private.pem and
# zero/public.pem (car key), zero/ble_ssh_key.pub (the shed Pi's key). Makes
# the hotspot password on the first run and keeps it after that.

set -euo pipefail
cd "$(dirname "$0")/.."   # project root
BOOT=${1:-}
WIFI_SSID=${2:-}
WIFI_PSK=${3:-}
USER_NAME=${4:-${USER:-pi}}
HOST=${5:-car-zero}
REGDOM=${REGDOM:-US}
# The car Pi's timezone (its nightly update reboot is at 03:00 local): TZ_NAME if you set it,
# else "timezone" under "site" in config.json, else this computer's own zone.
TZ_NAME=${TZ_NAME:-$(python3 -c 'import json, os; f = "config.json" if os.path.exists("config.json") else "config.example.json"; print(json.load(open(f))["site"].get("timezone", ""))')}
[ -n "$TZ_NAME" ] || TZ_NAME=$(timedatectl show -p Timezone --value 2>/dev/null || true)
[ -n "$TZ_NAME" ] || TZ_NAME=UTC

if [ ! -d "$BOOT" ] || [ ! -f "$BOOT/config.txt" ] || [ ! -f "$BOOT/cmdline.txt" ]; then
  echo "usage: bash zero/prepare_zero_card.sh /path/to/bootfs \"WIFI_NAME\" \"WIFI_PASSWORD\" [user] [hostname]"
  exit 1
fi
if [ -z "$WIFI_SSID" ] || [ ${#WIFI_PSK} -lt 8 ]; then
  echo "give the Wi-Fi name and its password (8+ characters)"
  exit 1
fi
for f in zero/tesla-control zero/private.pem zero/public.pem zero/ble_ssh_key.pub net_watchdog.sh auto_updates.sh zero/firstboot.sh zero/deadman.sh; do
  [ -f "$f" ] || { echo "missing $f"; exit 1; }
done

DEST=$BOOT/car-zero
mkdir -p "$DEST"
[ -f "$DEST/hotspot.txt" ] || python3 -c 'import sys; sys.path.insert(0, "."); from common import new_password; print(new_password())' > "$DEST/hotspot.txt"
HOTSPOT_PW=$(cat "$DEST/hotspot.txt")
cp zero/tesla-control zero/private.pem zero/public.pem net_watchdog.sh auto_updates.sh zero/firstboot.sh zero/deadman.sh "$DEST/"
printf 'SOLAR_USER=%s\nHOTSPOT_SSID=%s\n' "$USER_NAME" "$HOST" > "$DEST/firstboot.conf"

# Keys allowed to SSH in: the shed Pi, and this computer.
KEYS="    - \"$(cat zero/ble_ssh_key.pub)\""
for pub in ~/.ssh/id_ed25519.pub ~/.ssh/id_ecdsa.pub ~/.ssh/id_rsa.pub; do
  [ -f "$pub" ] && KEYS="$KEYS
    - \"$(cat "$pub")\""
done

INSTANCE="car-zero-$(date +%s)"
cat > "$BOOT/user-data" <<EOF
#cloud-config
hostname: ${HOST}
manage_etc_hosts: true
timezone: ${TZ_NAME}
user:
  name: ${USER_NAME}
  shell: /bin/bash
  lock_passwd: true
  sudo: ALL=(ALL) NOPASSWD:ALL
  ssh_authorized_keys:
${KEYS}
ssh_pwauth: false
write_files:
  - path: /etc/systemd/system/solar-firstboot.service
    permissions: '0644'
    content: |
      [Unit]
      Description=car-zero: set up on first boot
      After=network.target

      [Service]
      Type=simple
      ExecStart=/bin/bash /boot/firmware/car-zero/firstboot.sh
      Restart=on-failure
      RestartSec=120

      [Install]
      WantedBy=multi-user.target
runcmd:
  - [systemctl, enable, --now, ssh]
  - [systemctl, daemon-reload]
  - [systemctl, enable, --now, solar-firstboot.service]
EOF
printf 'instance-id: %s\n' "$INSTANCE" > "$BOOT/meta-data"
python3 - "$BOOT/network-config" "$WIFI_SSID" "$WIFI_PSK" "$REGDOM" <<'EOF'
import json, sys
path, ssid, psk, regdom = sys.argv[1:5]
# JSON is valid YAML, so quoting of odd characters is handled for us.
cfg = {"network": {"version": 2,
    "ethernets": {"eth0": {"dhcp4": True, "dhcp6": True, "optional": True}},
    "wifis": {"wlan0": {"dhcp4": True, "regulatory-domain": regdom, "optional": True,
                         "access-points": {ssid: {"password": psk}}}}}}
open(path, "w", encoding="utf-8", newline="\n").write(json.dumps(cfg, indent=2) + "\n")
EOF
# Same kernel arguments Raspberry Pi Imager adds, plus the hardware watchdog.
if ! grep -q 'ds=nocloud' "$BOOT/cmdline.txt"; then
  sed -i "1s/\$/ cfg80211.ieee80211_regdom=${REGDOM} ds=nocloud;i=${INSTANCE}/" "$BOOT/cmdline.txt"
fi
grep -q '^dtparam=watchdog=on' "$BOOT/config.txt" || printf '\n# car-zero: hardware watchdog\ndtparam=watchdog=on\n' >> "$BOOT/config.txt"
sync

echo
echo "================================================================"
echo " Car Pi card is ready. Put it in the Pi near the car and power it up."
echo
echo "   user:       ${USER_NAME}        hostname: ${HOST}.local"
echo "   Wi-Fi:      ${WIFI_SSID}        timezone: ${TZ_NAME}"
echo "   ssh:        ssh ${USER_NAME}@${HOST}.local   (your key and the shed Pi's key)"
echo "   fallback hotspot if it cannot reach that Wi-Fi for 8 minutes:"
echo "      Wi-Fi name ${HOST}   password ${HOTSPOT_PW}   then ssh ${USER_NAME}@10.42.0.1"
echo
echo " On the shed Pi's dashboard, Settings > Car connection should show"
echo "   SSH host ${USER_NAME}@${HOST}.local and key path /home/${USER_NAME}/tesla/private.pem."
echo " Then, standing at the car with your key card: Settings > Pair a car."
echo "================================================================"
