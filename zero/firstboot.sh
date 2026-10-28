#!/bin/bash
# Car Pi (the Bluetooth end): runs once, as root, on the first boot. cloud-init starts
# it from the user-data that prepare_zero_card.sh wrote. Needs no internet.
#
# It installs tesla-control and the car key, hands the Bluetooth adapter to
# tesla-control, sets up the journal, Wi-Fi power saving, watchdogs and the
# fallback hotspot, then turns itself off. Log: /var/log/car-zero-install.log,
# copied to the boot partition as car-zero-install.log.

set -u
SRC=/boot/firmware/car-zero
LOG=/var/log/car-zero-install.log
USER_NAME=$(sed -n 's/^SOLAR_USER=//p' "$SRC/firstboot.conf" | head -1)
HOTSPOT_SSID=$(sed -n 's/^HOTSPOT_SSID=//p' "$SRC/firstboot.conf" | head -1)
HOTSPOT_SSID=${HOTSPOT_SSID:-car-zero}

exec >>"$LOG" 2>&1
echo "=== car-zero first boot, $(date)"
[ -n "$USER_NAME" ] || { echo "no SOLAR_USER in firstboot.conf"; exit 1; }
for _ in $(seq 1 60); do
  id "$USER_NAME" >/dev/null 2>&1 && break
  echo "waiting for user $USER_NAME"
  sleep 10
done
HOME_DIR=$(getent passwd "$USER_NAME" | cut -d: -f6)
[ -n "$HOME_DIR" ] || { echo "user $USER_NAME missing"; exit 1; }

echo "--- tesla-control"
install -m 755 "$SRC/tesla-control" /usr/local/bin/tesla-control
setcap 'cap_net_admin,cap_net_raw+eip' /usr/local/bin/tesla-control   # Bluetooth without root
mkdir -p "$HOME_DIR/tesla"
install -m 600 -o "$USER_NAME" -g "$USER_NAME" "$SRC/private.pem" "$HOME_DIR/tesla/private.pem"
install -m 644 -o "$USER_NAME" -g "$USER_NAME" "$SRC/public.pem" "$HOME_DIR/tesla/public.pem"
chown "$USER_NAME:$USER_NAME" "$HOME_DIR/tesla"
# tesla-control needs the adapter to itself; nothing else on this Pi uses Bluetooth.
systemctl disable --now bluetooth.service 2>/dev/null || true
# Pi OS ships Bluetooth soft-blocked (rfkill) and systemd-rfkill restores that
# at every boot. Leave it blocked through early boot (the radio chip then gets
# its firmware when the system is quiet, not during the boot-time power peak,
# which on a Pi 3B with a weak supply leaves the chip half-initialised), and
# unblock it 30 s after boot. Unblock now too, so pairing can start today.
for f in /var/lib/systemd/rfkill/*bluetooth; do [ -e "$f" ] && echo 1 > "$f"; done
cat > /etc/systemd/system/car-zero-bluetooth.service <<'UNIT'
[Unit]
Description=car-zero: unblock Bluetooth for tesla-control once boot has settled
After=multi-user.target

[Service]
Type=simple
ExecStart=/bin/sh -c 'for r in /sys/class/rfkill/rfkill*; do [ "$(cat $r/type)" = bluetooth ] && echo 1 > $r/soft; done; sleep 30; for r in /sys/class/rfkill/rfkill*; do [ "$(cat $r/type)" = bluetooth ] && echo 0 > $r/soft; done; exit 0'

[Install]
WantedBy=multi-user.target
UNIT
systemctl enable car-zero-bluetooth.service >/dev/null 2>&1 || true
for r in /sys/class/rfkill/rfkill*; do
  [ -e "$r/type" ] && [ "$(cat "$r/type")" = bluetooth ] && echo 0 > "$r/soft"
done
usermod -aG netdev,systemd-journal "$USER_NAME" 2>/dev/null || true

echo "--- journal on disk (capped), no swap, Wi-Fi power saving off"
mkdir -p /etc/systemd/journald.conf.d /var/log/journal
printf '[Journal]\nStorage=persistent\nSystemMaxUse=100M\nSystemKeepFree=1G\nMaxFileSec=1week\nMaxRetentionSec=6month\nSyncIntervalSec=1m\n' > /etc/systemd/journald.conf.d/solar.conf
systemctl restart systemd-journald && journalctl --flush || true
if systemctl list-unit-files dphys-swapfile.service >/dev/null 2>&1; then
  systemctl disable --now dphys-swapfile >/dev/null 2>&1 || true
  dphys-swapfile uninstall >/dev/null 2>&1 || true
fi
mkdir -p /etc/NetworkManager/conf.d
printf '[connection]\nwifi.powersave = 2\n' > /etc/NetworkManager/conf.d/solar-wifi-powersave.conf
command -v iw >/dev/null && iw dev wlan0 set power_save off 2>/dev/null || true

echo "--- watchdogs"
mkdir -p /etc/systemd/system.conf.d
printf '[Manager]\nRuntimeWatchdogSec=15\nShutdownWatchdogSec=2min\n' > /etc/systemd/system.conf.d/solar-watchdog.conf
systemctl daemon-reexec || true
mkdir -p /usr/local/lib/car-zero
install -m 755 "$SRC/net_watchdog.sh" /usr/local/lib/car-zero/net_watchdog.sh
cat > /etc/systemd/system/solar-net-watchdog.service <<EOF
[Unit]
Description=car-zero: network watchdog
After=network.target

[Service]
Type=oneshot
Environment=HOTSPOT_SSID=${HOTSPOT_SSID}
ExecStart=/bin/bash /usr/local/lib/car-zero/net_watchdog.sh
EOF
cat > /etc/systemd/system/solar-net-watchdog.timer <<'EOF'
[Unit]
Description=car-zero: network watchdog every 2 minutes

[Timer]
OnBootSec=3min
OnUnitActiveSec=2min
AccuracySec=20s

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now solar-net-watchdog.timer

echo "--- dead-man stop (stops the car if the shed Pi falls silent mid-session)"
if [ -f "$SRC/deadman.sh" ]; then
  install -m 755 "$SRC/deadman.sh" /usr/local/lib/car-zero/deadman.sh
  cat > /etc/systemd/system/solar-deadman.service <<EOF
[Unit]
Description=car Pi: stop the car when the shed Pi falls silent mid-session

[Service]
Type=oneshot
User=${USER_NAME}
ExecStart=/bin/bash /usr/local/lib/car-zero/deadman.sh
EOF
  cat > /etc/systemd/system/solar-deadman.timer <<'EOF'
[Unit]
Description=car Pi: dead-man check every minute

[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
AccuracySec=10s

[Install]
WantedBy=timers.target
EOF
  systemctl daemon-reload
  systemctl enable --now solar-deadman.timer
fi

echo "--- fallback hotspot $HOTSPOT_SSID"
HOTSPOT_PW=$(cat "$SRC/hotspot.txt" 2>/dev/null || true)
if [ -n "$HOTSPOT_PW" ] && command -v nmcli >/dev/null; then
  for _ in $(seq 1 12); do
    nmcli -t -f RUNNING general 2>/dev/null | grep -q running && break
    sleep 5
  done
  if nmcli -t -f NAME con show 2>/dev/null | grep -qx shed-hotspot; then
    nmcli con modify shed-hotspot wifi-sec.psk "$HOTSPOT_PW" 802-11-wireless.ssid "$HOTSPOT_SSID"
  else
    nmcli con add type wifi ifname wlan0 con-name shed-hotspot autoconnect no ssid "$HOTSPOT_SSID" \
      mode ap 802-11-wireless.band bg ipv4.method shared ipv6.method disabled \
      wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$HOTSPOT_PW" || echo "could not create the hotspot connection"
  fi
fi

echo "--- automatic security updates (reboots at 03:00 only when an update needs it)"
# Needs the internet the first time; offline it is skipped, run it later over SSH.
bash "$SRC/auto_updates.sh" 03:00 || echo "auto updates skipped; later: sudo bash $SRC/auto_updates.sh 03:00"

echo "--- done"
systemctl disable solar-firstboot.service 2>/dev/null
rm -f "$SRC/private.pem"   # the car key now lives only in $HOME_DIR/tesla
echo "=== finished, $(date)"
cp "$LOG" /boot/firmware/car-zero-install.log 2>/dev/null || true
exit 0
