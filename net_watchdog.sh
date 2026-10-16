#!/bin/bash
# Network watchdog for a headless Pi. Runs as root from solar-net-watchdog.timer
# every 2 minutes.
#
#   no gateway for  4 min: bounce Wi-Fi
#   no gateway for  8 min: start the fallback hotspot (named after the Pi), so you can
#                          reach the Pi from a phone at https://10.42.0.1:8443
#   hotspot up, every 10 min: drop it and try the real network again
#   offline for 6 hours: reboot, in case the Wi-Fi driver is wedged
#
# "Connected" means NetworkManager says so AND there is a default route, so a
# router that blocks ping does not count as an outage, and the hotspot (which
# has no default route) does not count as connected.

STATE=/run/solar-net-fails
HOTSPOT=shed-hotspot              # NetworkManager connection name
SSID=${HOTSPOT_SSID:-$(hostname)}  # its Wi-Fi name, for the log line
TAG=solar-net

fails=$(cat "$STATE" 2>/dev/null || echo 0)
gw=$(ip -4 route show default 2>/dev/null | awk '{print $3; exit}')
have_nm=0
command -v nmcli >/dev/null && have_nm=1
hotspot_up=0
if [ $have_nm = 1 ] && nmcli -t -f NAME con show --active 2>/dev/null | grep -qx "$HOTSPOT"; then
  hotspot_up=1
fi

ok=0
if [ -n "$gw" ] && ping -c1 -W3 "$gw" >/dev/null 2>&1; then
  ok=1
elif [ -n "$gw" ] && [ $hotspot_up = 0 ] && [ $have_nm = 1 ] && nmcli -t -f STATE general 2>/dev/null | grep -q '^connected'; then
  ok=1
fi

if [ $ok = 1 ]; then
  [ "$fails" -ge 2 ] && logger -t $TAG "network is back after $((fails * 2)) min"
  echo 0 > "$STATE"
  exit 0
fi

fails=$((fails + 1))
echo "$fails" > "$STATE"
[ $have_nm = 1 ] || exit 0

if [ $hotspot_up = 1 ]; then
  if iw dev wlan0 station dump 2>/dev/null | grep -q '^Station'; then
    logger -t $TAG "hotspot is up and someone is connected to it; not dropping it"
  elif [ $((fails % 5)) -eq 0 ]; then
    logger -t $TAG "hotspot is up; dropping it to retry the real Wi-Fi"
    nmcli con down "$HOTSPOT" >/dev/null 2>&1
  fi
elif [ "$fails" -eq 2 ]; then
  logger -t $TAG "no gateway for 4 min, bouncing Wi-Fi"
  nmcli radio wifi off
  sleep 3
  nmcli radio wifi on
elif [ "$fails" -ge 4 ] && nmcli -t -f NAME con show 2>/dev/null | grep -qx "$HOTSPOT"; then
  logger -t $TAG "no network for $((fails * 2)) min, starting hotspot $SSID (10.42.0.1)"
  nmcli con up "$HOTSPOT" >/dev/null 2>&1 || logger -t $TAG "hotspot failed to start"
fi

if [ "$fails" -ge 180 ]; then
  logger -t $TAG "offline for 6 hours, rebooting"
  echo 0 > "$STATE"
  systemctl reboot
fi
