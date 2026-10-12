#!/bin/bash
# Install or update from the boot partition. Runs as root at every boot from
# solar-firstboot.service (started the first time by cloud-init, from the
# runcmd that prepare_card.sh appends to user-data).
#
# prepare_card.sh writes a .stamp next to the code. If the stamp matches what
# is installed, this exits at once. Otherwise it waits for the user account
# and the internet, copies the folder into the user's home (keeping config,
# passwords, settings and history), runs install.sh, and records the stamp.
# So updating the Pi later is: prepare_card.sh on the card, put it back, boot.
#
# Progress goes to /var/log/solar-install.log and a copy lands on the boot
# partition as solar-install.log, readable from any computer.

set -u
SRC=/boot/firmware/solar_tesla_charger
LOG=/var/log/solar-install.log
STAMP_DIR=/var/lib/solar
USER_NAME=${SOLAR_USER:-$(sed -n 's/^SOLAR_USER=//p' "$SRC/firstboot.conf" 2>/dev/null | head -1)}
# certs/ca.* is the Pi's own certificate authority: phones trust it once, so it must survive updates.
KEEP="config.json auth.json hotspot.txt settings.json controller_state.json history.db history.db.bak history.db-wal history.db-shm energy_log.jsonl energy_log.jsonl.imported weekly_report.txt certs/ca.key certs/ca.crt certs/ca.der"

[ -d "$SRC" ] || exit 0
new_stamp=$(cat "$SRC/.stamp" 2>/dev/null || echo "none")
if [ -f "$STAMP_DIR/stamp" ] && [ "$(cat "$STAMP_DIR/stamp")" = "$new_stamp" ]; then
  exit 0  # card unchanged since the last install
fi

exec >>"$LOG" 2>&1
echo "=== shed solar install/update from the card, $(date), stamp $new_stamp"
if [ -z "$USER_NAME" ]; then
  echo "no user name in $SRC/firstboot.conf"
  exit 1
fi

for _ in $(seq 1 60); do
  id "$USER_NAME" >/dev/null 2>&1 && break
  echo "waiting for user $USER_NAME to be created"
  sleep 10
done
HOME_DIR=$(getent passwd "$USER_NAME" | cut -d: -f6)
if [ -z "$HOME_DIR" ]; then
  echo "user $USER_NAME does not exist; giving up this attempt"
  exit 1
fi

for _ in $(seq 1 120); do
  curl -fsS -m 8 -o /dev/null https://deb.debian.org/ && break
  echo "waiting for the internet ($(date +%H:%M:%S))"
  sleep 30
done

DEST=$HOME_DIR/solar_tesla_charger
echo "copying $SRC to $DEST"
mkdir -p "$DEST"
KEEP_DIR=$(mktemp -d)
for f in $KEEP; do
  [ -f "$DEST/$f" ] && mkdir -p "$KEEP_DIR/$(dirname "$f")" && cp -p "$DEST/$f" "$KEEP_DIR/$f"
done
cp -r "$SRC"/. "$DEST"/
rm -f "$DEST/firstboot.sh" "$DEST/firstboot.conf" "$DEST/.stamp"
for f in $KEEP; do
  [ -f "$KEEP_DIR/$f" ] && mkdir -p "$DEST/$(dirname "$f")" && mv "$KEEP_DIR/$f" "$DEST/$f"
done
rm -rf "$KEEP_DIR"
# config.json: keep every value the dashboard set, add new keys, and fill in
# blanks with the card's defaults (for example the Pi Zero's address).
if [ -f "$SRC/config.json" ] && [ -f "$DEST/config.json" ]; then
  python3 - "$DEST/config.json" "$SRC/config.json" <<'EOF'
import json, sys
mine, card = sys.argv[1], sys.argv[2]
def merge(old, new):
    for key, value in new.items():
        if key not in old:
            old[key] = value
        elif isinstance(old[key], dict) and isinstance(value, dict):
            merge(old[key], value)
        elif old[key] in ("", None) and value not in ("", None):
            old[key] = value
    return old
merged = merge(json.load(open(mine)), json.load(open(card)))
json.dump(merged, open(mine, "w"), indent=2)
print("config.json merged")
EOF
fi
chown -R "$USER_NAME:$USER_NAME" "$DEST"
chmod 600 "$DEST"/config.json "$DEST"/auth.json "$DEST"/hotspot.txt "$DEST"/zero/ble_ssh_key "$DEST"/certs/*.key 2>/dev/null
chmod +x "$DEST"/*.sh

if SOLAR_USER=$USER_NAME bash "$DEST/install.sh"; then
  mkdir -p "$STAMP_DIR"
  echo "$new_stamp" > "$STAMP_DIR/stamp"
  # Stay enabled, so a changed card updates the Pi on the next boot.
  cat > /etc/systemd/system/solar-firstboot.service <<'EOF'
[Unit]
Description=Shed solar: install or update from the boot partition
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/bin/bash /boot/firmware/solar_tesla_charger/firstboot.sh
Restart=on-failure
RestartSec=120

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable solar-firstboot.service 2>/dev/null
  echo "=== install finished, $(date)"
  cp "$LOG" /boot/firmware/solar-install.log 2>/dev/null || true
  exit 0
fi
echo "=== install FAILED, $(date); systemd retries in 2 minutes"
cp "$LOG" /boot/firmware/solar-install.log 2>/dev/null || true
exit 1
