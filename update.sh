#!/usr/bin/env bash
# Push this folder's code to the Pi over SSH and restart the services, keeping the
# Pi's own config.json, settings, password, history, certificates and hotspot password.
# A charging car keeps charging: the charger is told the restart is planned.
#
#   ./update.sh                  # to the Pi in .deploy_target, else shed-pi.local as you
#   ./update.sh pi@192.168.1.50  # another address or user
#
# .deploy_target (one line, e.g. pi@192.168.1.50) is ignored by git, so your
# own address never ends up in the repo.
set -euo pipefail
cd "$(dirname "$0")"
TARGET=${1:-$(cat .deploy_target 2>/dev/null || echo "$USER@shed-pi.local")}
command -v rsync >/dev/null || { echo "rsync is needed on this computer"; exit 1; }
if git rev-parse --git-dir >/dev/null 2>&1; then
  # "build 143 (302ea18) 2026-10-13 06:40": the commit count is the build number, shown in the dashboard footer.
  printf 'build %s (%s) %s\n' "$(git rev-list --count HEAD)" "$(git log -1 --format=%h)" "$(git log -1 --format=%ci | cut -c1-16)" > VERSION
else
  date '+files from %Y-%m-%d %H:%M' > VERSION
fi
# Only the code, plus VERSION: never this computer's config.json, auth.json, keys, history or certs.
# In a git clone that is the tracked files. In a plain copy (a ZIP download) it is every file
# except the ones .gitignore lists, which the pattern below repeats.
FILES=$(mktemp)
KEEP_OUT='^(config\.json.*|auth\.json|settings\.json|hotspot\.txt|firstboot\.conf|\.deploy_target|\.stamp|history\.db.*|energy_log\..*|weekly_report\.txt|controller_state\.json|forecast\.json|topoff_model\.json|status\.json|live_watts\.json|sungold_state\.json|charger\.log|RESTARTING|CHECK_CAR|CHECK_ZERO|DISABLED|FAST_CHARGE|certs/.*|addons/.*|run/.*|\.venv/.*|\.git/.*|.*__pycache__/.*|.*\.pyc|zero/(private\.pem|public\.pem|ble_ssh_key.*|known_hosts|tesla-control))$'
{ git ls-files 2>/dev/null || find . -type f -printf '%P\n'; echo VERSION; } | grep -vE "$KEEP_OUT" | sort -u > "$FILES"
echo "==> copying $(wc -l < "$FILES") files to $TARGET:~/solar_tesla_charger/"
rsync -a --files-from="$FILES" . "$TARGET:solar_tesla_charger/"
rm -f "$FILES"
echo "==> restarting the services (the car keeps charging)"
# The sudoers allowlist permits exactly "systemctl restart <one service>", so one call each.
ssh "$TARGET" 'cd ~/solar_tesla_charger && touch RESTARTING && for s in sungold-monitor solar-tesla; do sudo -n systemctl restart $s || echo "could not restart $s: run install.sh on the Pi once to add the sudoers rule"; done; sleep 3; systemctl is-active sungold-monitor solar-tesla; cat VERSION'
echo "==> done. If install.sh itself changed (new packages, sudoers, services), run it once on the Pi: ssh $TARGET 'cd solar_tesla_charger && ./install.sh'"
