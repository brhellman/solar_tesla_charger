#!/bin/bash
# Prepare a freshly imaged Raspberry Pi OS card so the Pi installs itself on
# its first boot. No screen, keyboard or SSH session needed, ever.
#
#   bash prepare_card.sh /run/media/$USER/bootfs
#
# The card must come from Raspberry Pi Imager with a user, Wi-Fi and SSH set
# (this reads the user name from the card's user-data). Run it from your
# computer with the card plugged in. Safe to run again: it keeps the passwords
# it made the first time.

set -euo pipefail
cd "$(dirname "$0")"
BOOT=${1:-}
if [ ! -d "$BOOT" ] || [ ! -f "$BOOT/user-data" ] || [ ! -f "$BOOT/config.txt" ]; then
  echo "usage: bash prepare_card.sh /path/to/bootfs"
  echo "       (the card's boot partition, with user-data written by Raspberry Pi Imager)"
  exit 1
fi
USER_NAME=$(awk '/^user:/{f=1} f && /^ *name:/{print $2; exit}' "$BOOT/user-data" | tr -d '"'"'")
if [ -z "$USER_NAME" ]; then
  echo "No user name in $BOOT/user-data. Set a user in Raspberry Pi Imager's settings."
  exit 1
fi
HOST=$(awk '/^hostname:/{print $2; exit}' "$BOOT/user-data" | tr -d '"'"'")
WIFI=$(grep -A4 'access-points' "$BOOT/network-config" 2>/dev/null | grep -oE '^ *"[^"]+":' | head -1 | tr -d ' ":')

DEST=$BOOT/solar_tesla_charger
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/app" "$STAGE/run"
cp -r ./*.py ./*.sh ./*.txt ./*.md LICENSE config.example.json live_watts.example.json icons static "$STAGE/app/"
mkdir -p "$STAGE/app/zero"
cp zero/deadman.sh "$STAGE/app/zero/"   # the dashboard installs it on the car Pi (Settings > Pair a car)
# What is installed, for the dashboard footer (same line update.sh writes).
if git rev-parse --git-dir >/dev/null 2>&1; then
  printf 'build %s (%s) %s\n' "$(git rev-list --count HEAD)" "$(git log -1 --format=%h)" "$(git log -1 --format=%ci | cut -c1-16)" > "$STAGE/app/VERSION"
else
  date '+files from %Y-%m-%d %H:%M' > "$STAGE/app/VERSION"
fi
# Your config.json (VIN, token) if you have one, otherwise the template.
cp "$([ -f config.json ] && echo config.json || echo config.example.json)" "$STAGE/app/config.json"
rm -f "$STAGE/app/hotspot.txt" "$STAGE/app/weekly_report.txt"
if [ -f zero/ble_ssh_key ]; then  # lets the charger reach the car Pi over SSH
  cp zero/ble_ssh_key zero/ble_ssh_key.pub "$STAGE/app/zero/"
fi

# Passwords are made now, so you know them before the Pi ever boots.
PASSWORD="unchanged from the last run"
if [ -f "$DEST/auth.json" ]; then
  cp "$DEST/auth.json" "$STAGE/app/"
else
  PASSWORD=$(cd "$STAGE/app" && SOLAR_RUN_DIR="$STAGE/run" python3 sungold_monitor.py --new-password)
fi
if [ -f "$DEST/hotspot.txt" ]; then
  cp "$DEST/hotspot.txt" "$STAGE/app/"
else
  (cd "$STAGE/app" && SOLAR_RUN_DIR="$STAGE/run" python3 -c 'from common import new_password; print(new_password())' > hotspot.txt)
fi
HOTSPOT_PW=$(cat "$STAGE/app/hotspot.txt")
printf 'SOLAR_USER=%s\n' "$USER_NAME" > "$STAGE/app/firstboot.conf"
rm -rf "$STAGE/app/__pycache__"
# The Pi re-installs only when this changes (firstboot.sh compares it).
(cd "$STAGE/app" && find . -type f ! -name .stamp -exec sha256sum {} + | sort | sha256sum | cut -c1-16) > "$STAGE/app/.stamp"

rm -rf "$DEST"
mkdir -p "$DEST"
cp -r "$STAGE/app"/. "$DEST"/

# Tell cloud-init to start the first-boot installer. Appends to user-data once.
if ! grep -q solar-firstboot "$BOOT/user-data"; then
  python3 - "$BOOT/user-data" <<'EOF'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
unit = """[Unit]
Description=Shed solar: install on first boot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/bin/bash /boot/firmware/solar_tesla_charger/firstboot.sh
Restart=on-failure
RestartSec=120

[Install]
WantedBy=multi-user.target
"""
cmds = [["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", "solar-firstboot.service"]]
try:
    import yaml

    def _str(dumper, value):  # multi-line strings as readable | blocks
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|" if "\n" in value else None)

    yaml.add_representer(str, _str, Dumper=yaml.SafeDumper)
    data = yaml.safe_load(text) or {}
    data.setdefault("write_files", []).append({"path": "/etc/systemd/system/solar-firstboot.service", "permissions": "0644", "content": unit})
    data.setdefault("runcmd", []).extend(cmds)
    out = "#cloud-config\n" + yaml.safe_dump(data, sort_keys=False, default_flow_style=False, allow_unicode=True, width=1000)
except ImportError:
    # No PyYAML: append as text. Works when runcmd is the last key, which is how Raspberry Pi Imager writes it.
    lines = text.rstrip("\n").split("\n")
    top_keys = [l.split(":")[0] for l in lines if l and not l.startswith((" ", "#", "-"))]
    if not top_keys or top_keys[-1] != "runcmd":
        sys.exit("user-data is not in the expected layout; install PyYAML (python3-yaml) and run again")
    out = text.rstrip("\n") + "\n"
    for c in cmds:
        out += "  - [" + ", ".join(c) + "]\n"
    out += "write_files:\n  - path: /etc/systemd/system/solar-firstboot.service\n    permissions: '0644'\n    content: |\n"
    out += "".join("      " + l + "\n" for l in unit.rstrip("\n").split("\n"))
open(path, "w", encoding="utf-8", newline="\n").write(out)
EOF
fi
sync

echo
echo "================================================================"
echo " Card is ready. Put it in the Pi and power it up at the shed."
echo
echo "   user:        ${USER_NAME}"
echo "   hostname:    ${HOST:-?}"
echo "   Wi-Fi:       ${WIFI:-(none in network-config!)}"
echo "   dashboard:   https://${HOST:-raspberrypi}.local:8443   (about 5 minutes after power-up)"
echo "   password:    ${PASSWORD}"
echo
echo " If it cannot reach that Wi-Fi for 8 minutes it starts its own hotspot:"
echo "   Wi-Fi name:  ${HOST:-the hostname of the Pi}"
echo "   password:    ${HOTSPOT_PW}"
echo "   dashboard:   https://10.42.0.1:8443    ssh ${USER_NAME}@10.42.0.1"
echo
echo " Install progress is written to solar-install.log on this boot partition."
echo " Updating later: run this again on the card, put it back, boot. The Pi"
echo " notices the change and re-installs, keeping its settings and history."
echo "================================================================"
