#!/bin/bash
# Dead-man stop for the car Pi. Runs every minute from solar-deadman.timer, as the user the shed Pi
# logs in as (installed by the dashboard: Settings > Pair a car > Install dead-man stop, or by firstboot.sh).
#
# While the shed Pi runs a charging session it keeps ~/.solar/armed fresh: every tesla-control command it
# sends, and a heartbeat at least every 5 minutes, rewrites the file (VIN, key file, tesla-control path).
# A session that ends removes it. If the file is older than LIMIT the shed has gone silent mid-session
# (Wi-Fi down, Pi dead, power cut at the shed) and nobody is watching the grid rule any more, so the car
# is stopped from here. The outcome goes to ~/.solar/fired, which the shed reads and reports when it is back.
#
# The inverter's own settings (solar-only charger source, back-to-grid voltage) remain the real guarantee;
# this closes the window between a lost link and those thresholds.

LIMIT=${LIMIT:-900}          # seconds without a heartbeat before the stop
ARMED=$HOME/.solar/armed
FIRED=$HOME/.solar/fired
TRIES=$HOME/.solar/tries
TAG=solar-deadman

[ -f "$ARMED" ] || { rm -f "$TRIES"; exit 0; }
age=$(( $(date +%s) - $(stat -c %Y "$ARMED") ))
[ "$age" -ge "$LIMIT" ] || exit 0

vin=$(sed -n 's/^vin=//p' "$ARMED" | head -1)
key=$(sed -n 's/^key=//p' "$ARMED" | head -1)
cmd=$(sed -n 's/^cmd=//p' "$ARMED" | head -1)
cmd=${cmd:-tesla-control}
tries=$(( $(cat "$TRIES" 2>/dev/null || echo 0) + 1 ))
echo "$tries" > "$TRIES"
logger -t $TAG "no word from the shed for $((age / 60)) min during a charging session: stopping $vin (try $tries)"
out=$("$cmd" -ble -vin "$vin" -key-file "$key" -command-timeout 15s charging-stop 2>&1)
rc=$?
stamp=$(date '+%Y-%m-%dT%H:%M')
if [ $rc -eq 0 ] || echo "$out" | grep -qiE 'not_charging|already|disconnected'; then
  logger -t $TAG "stopped $vin (${out:-ok})"
  echo "$stamp stopped the car after $((age / 60)) min of silence from the shed (${out:-ok})" | tr -d '\n' > "$FIRED"
  rm -f "$ARMED" "$TRIES"
elif [ "$tries" -ge 5 ]; then
  logger -t $TAG "giving up on $vin after $tries tries: $out"
  echo "$stamp could NOT stop the car after $((age / 60)) min of silence from the shed ($tries tries: $out)" | tr -d '\n' | cut -c1-300 > "$FIRED"
  rm -f "$ARMED" "$TRIES"
else
  logger -t $TAG "stop failed (try $tries): $out"
fi
exit 0
