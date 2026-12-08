#!/bin/bash
# Move this Pi from Wi-Fi to Ethernet, keeping its static address.
#
#   sudo ./wired_only.sh            # Ethernet only (Wi-Fi client off, hotspot fallback kept)
#   sudo ./wired_only.sh --undo     # back to Wi-Fi
#
# Needs the static Wi-Fi profile named wifi-static from RASPBERRY_PI.md, "A fixed IP address":
# the address, gateway and DNS are copied from it.
# The switch runs in the background, so an SSH session over Wi-Fi may drop: reconnect
# to the same address over the cable after ~30 s. If the gateway does not answer over
# the cable within 45 s, the Pi goes back to Wi-Fi by itself.
# net_watchdog.sh still covers a dead cable later: it turns the Wi-Fi radio on and,
# after 8 min without a network, starts the fallback hotspot.
set -euo pipefail

WIFI=wifi-static
ETH=eth-static
LOG=/var/log/wired_only.log

[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }

# The Wi-Fi profile the imager made at first boot is named netplan-wlan0-<your SSID>.
# It is the DHCP fallback behind wifi-static, so it follows wifi-static on and off.
imager_wifi() {  # $1 = yes or no
  nmcli -t -f NAME con show | grep '^netplan-wlan0-' | while IFS= read -r name; do
    nmcli con mod "$name" connection.autoconnect "$1" 2>/dev/null || true
  done || true
}

if [ "${1:-}" = "--undo" ]; then
  nmcli con mod "$WIFI" connection.autoconnect yes
  imager_wifi yes
  nmcli con mod "$ETH" connection.autoconnect no 2>/dev/null || true
  nohup sh -c "nmcli con down $ETH; nmcli radio wifi on; nmcli con up $WIFI" >>"$LOG" 2>&1 &
  echo "going back to Wi-Fi in the background (log: $LOG)"
  exit 0
fi

[ "$(cat /sys/class/net/eth0/carrier 2>/dev/null || echo 0)" = 1 ] || {
  echo "no Ethernet link on eth0: plug the cable in (and check the switch port) first"; exit 1; }

addr=$(nmcli -g ipv4.addresses con show "$WIFI")
gw=$(nmcli -g ipv4.gateway con show "$WIFI")
dns=$(nmcli -g ipv4.dns con show "$WIFI" | tr '|' ',')
search=$(nmcli -g ipv4.dns-search con show "$WIFI" | tr '|' ',')
[ -n "$addr" ] && [ -n "$gw" ] || { echo "could not read the address from $WIFI"; exit 1; }

if nmcli -t -f NAME con show | grep -qx "$ETH"; then
  nmcli con mod "$ETH" ipv4.method manual ipv4.addresses "$addr" ipv4.gateway "$gw" ipv4.dns "$dns" ipv4.dns-search "$search"
else
  nmcli con add type ethernet ifname eth0 con-name "$ETH" autoconnect yes connection.autoconnect-priority 10 \
    ipv4.method manual ipv4.addresses "$addr" ipv4.gateway "$gw" ipv4.dns "$dns" ipv4.dns-search "$search" \
    ipv6.method disabled >/dev/null
fi
nmcli con mod netplan-eth0 connection.autoconnect no 2>/dev/null || true

echo "switching to Ethernet at $addr in the background (log: $LOG); reconnect in ~30 s"
nohup bash -c "
  $(declare -f imager_wifi)
  echo \"\$(date) switching to $ETH\"
  nmcli con down $WIFI || true
  nmcli con up $ETH
  for i in \$(seq 45); do
    if ping -c1 -W1 -I eth0 $gw >/dev/null 2>&1; then
      nmcli con mod $WIFI connection.autoconnect no
      imager_wifi no
      echo \"\$(date) wired: gateway answers over eth0; Wi-Fi client autoconnect off\"
      exit 0
    fi
    sleep 1
  done
  echo \"\$(date) gateway silent over eth0: going back to Wi-Fi\"
  nmcli con down $ETH || true
  nmcli con up $WIFI
" >>"$LOG" 2>&1 &
