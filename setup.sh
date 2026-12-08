#!/bin/bash
# Guided setup for the shed solar Tesla charger. Run it on the Raspberry Pi, in this folder:
#
#   bash setup.sh             ask the questions below, save config.json, then run install.sh
#   bash setup.sh --dry-run   ask, show what would be saved, change nothing
#   bash setup.sh --no-install   ask and save config.json, but do not run install.sh
#
# It asks only for what every install has to get right: the inverter, where the shed is,
# the panels, the battery bank and the car's circuit. Press Enter to keep the value shown
# in [brackets]. Running it again shows your current values, so it is safe to repeat.
#
# Everything here, and the rest (battery policy, the car connection, notifications, the
# dashboard password), can be changed later on the dashboard's Settings tab. The car link
# starts as "dry run": the charger logs what it would do and never touches the car until
# you pick a real backend there.
#
# Nothing you type leaves the Pi. Answers go to config.json in this folder (mode 600,
# ignored by git).

set -euo pipefail
cd "$(dirname "$0")"

DRY_RUN=""
INSTALL=1
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --no-install) INSTALL="" ;;
    *) echo "usage: bash setup.sh [--dry-run] [--no-install]"; exit 1 ;;
  esac
done
command -v python3 >/dev/null || { echo "python3 is needed (it comes with Raspberry Pi OS)"; exit 1; }
[ "$(id -u)" -ne 0 ] || { echo "Run setup.sh as your normal user, not with sudo (install.sh asks for sudo where it needs it)."; exit 1; }
[ -t 0 ] || { echo "setup.sh asks questions, so run it in a terminal (or use install.sh, which asks nothing)"; exit 1; }

# Answers are collected in a draft and only become config.json at the end, after you confirm.
DRAFT=$(mktemp)
trap 'rm -f "$DRAFT"' EXIT
if [ -f config.json ]; then
  cp config.json "$DRAFT"
else
  cp config.example.json "$DRAFT"
fi

# The one place that reads and writes the draft. It uses the same field list and the same
# range checks as the dashboard's Settings page (CONFIG_FIELDS in common.py), so a value
# accepted here is a value the dashboard accepts.
#   cfg get KEY            print the current value
#   cfg set KEY VALUE      check VALUE and store it, or print why not and fail
cfg() {
  SOLAR_RUN_DIR=$(dirname "$DRAFT") python3 - "$DRAFT" "$@" <<'PY'
import json, sys
import common

draft, action, key = sys.argv[1:4]
config = json.load(open(draft, encoding="utf-8"))
field = next((f for f in common.CONFIG_FIELDS if ".".join(f[1]) == key), None)
if field is None:
    sys.exit(f"setup.sh asked for an unknown setting: {key}")
kind, options = field[2], field[4]
if action == "get":
    value = config
    for part in field[1]:
        value = value.get(part, {}) if isinstance(value, dict) else {}
    if value == {}:
        value = options.get("default", "")
    if kind == "bool":
        value = "y" if value else "n"
    elif isinstance(value, float) and value == int(value) and not key.startswith("site."):
        value = int(value)
    print(value)
else:
    raw = sys.argv[4].strip()
    if kind == "bool":
        if raw.lower() not in {"y", "yes", "n", "no"}:
            sys.exit("please answer y or n")
        raw = raw.lower() in {"y", "yes"}
    try:
        config = common.apply_config_update(config, {key: raw})
    except ValueError as exc:
        sys.exit(str(exc))
    with open(draft, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)
        f.write("\n")
PY
}

# ask KEY "question": show the current value, read an answer, repeat until it is accepted.
ask() {
  local key=$1 question=$2 current answer
  current=$(cfg get "$key")
  while true; do
    read -r -p "$question [$current]: " answer
    answer=${answer:-$current}
    if cfg set "$key" "$answer"; then
      return
    fi
    echo "   Try again."
  done
}

say() { printf '\n%s\n' "$*"; }

echo "Shed solar charger setup. Press Enter to keep a value shown in [brackets]."

say "1. Inverter"
echo "   srne = SRNE-built inverters on the USB/RS485 port (Sungold SPH and many other brands)."
echo "   pi30 = Voltronic / Axpert style inverters (MPP Solar and others)."
ask inverter.protocol "   Protocol, srne or pi30"

say "2. Where the shed is"
echo "   Used for the solar forecast and to know when the sun is up. Decimal degrees, west and"
echo "   south are negative (for example 40.0 and -75.0). Leave both at 0 to skip this for now."
ask site.latitude  "   Latitude"
ask site.longitude "   Longitude"
echo "   The forecast comes from forecast.solar (free, no account). Once an hour it is sent the"
echo "   coordinates above and the size and direction of the panels."
ask site.forecast  "   Use the solar forecast, y or n"

say "3. Solar panels"
echo "   The inverter has two PV inputs. Give the panels on each; 0 panels = input not used."
echo "   Tilt is degrees up from flat; direction is a compass bearing (180 = south)."
for input in pv1 pv2; do
  label=$(echo "$input" | tr a-z A-Z)
  ask "array.$input.panel_count" "   $label: number of panels"
  if [ "$(cfg get "array.$input.panel_count")" != 0 ]; then
    ask "array.$input.panel_watts" "   $label: watts per panel"
    ask "array.$input.tilt"        "   $label: tilt in degrees"
    ask "array.$input.azimuth"     "   $label: direction in degrees"
  fi
done

say "4. Battery bank"
echo "   A 48 V class bank. The defaults suit 16-cell LiFePO4 (51.2 V nominal)."
ask batteries.count          "   Number of batteries"
ask batteries.amp_hours_each "   Amp-hours per battery"

say "5. The car's circuit"
echo "   The outlet or wall connector the car charges from, fed by the inverter's AC output."
echo "   The amp limit is what the wiring allows for continuous use: 12 on a 15 A outlet,"
echo "   16 on a 20 A, 24 on a 30 A. The charger never asks the car for more than this."
ask tesla.charge_voltage   "   Circuit voltage, 120 or 240"
ask tesla.circuit_max_amps "   Amp limit"

say "6. The car"
echo "   The 17-character VIN (Tesla app, or the corner of the windshield). Press Enter to"
echo "   leave it for later: it is only needed once you connect the car on the dashboard."
ask tesla.vin "   VIN"

say "This is what will be saved:"
for key in inverter.protocol site.latitude site.longitude site.forecast \
  array.pv1.panel_count array.pv1.panel_watts array.pv2.panel_count array.pv2.panel_watts \
  batteries.count batteries.amp_hours_each tesla.charge_voltage tesla.circuit_max_amps tesla.vin; do
  printf '   %-26s %s\n' "$key" "$(cfg get "$key")"
done

if [ -n "$DRY_RUN" ]; then
  say "Dry run: nothing was changed."
  exit 0
fi

echo
read -r -p "Save these to config.json? [y]: " answer
case "${answer:-y}" in
  y | Y | yes) ;;
  *) echo "Nothing was changed."; exit 0 ;;
esac
if [ -f config.json ]; then
  cp -p config.json config.json.bak   # the copy the services fall back to
fi
install -m 600 "$DRAFT" config.json
echo "Saved config.json."

if [ -z "$INSTALL" ]; then
  say "Not installing (--no-install). When you are ready: bash install.sh"
  exit 0
fi
if systemctl cat sungold-monitor.service >/dev/null 2>&1; then
  say "The services are already installed. install.sh updates them and restarts with the new values."
else
  say "Next: install.sh sets up the Pi (packages, the two services, the dashboard and its password)."
fi
read -r -p "Run install.sh now? [y]: " answer
case "${answer:-y}" in
  y | Y | yes) exec bash install.sh ;;
  *) echo "When you are ready: bash install.sh" ;;
esac
