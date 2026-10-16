#!/bin/bash
# Strip a Raspberry Pi OS *desktop* install down to what the charger needs:
# no desktop, browsers, office/media apps, printing, camera or network-share
# tools. Boots to the console afterwards (the dashboard is the screen).
#
#   sudo ./slim_pi.sh            show what would go, ask, then remove it
#   sudo ./slim_pi.sh --yes      no question
#
# Before removing anything it checks that nothing the charger, the car Pi
# link, networking, SSH or the automatic updates rely on is in the list, and
# stops if something is. Safe to run again. Lite images have little to remove.

set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo $0 $*"; exit 1; }
YES=${1:-}

# What this project needs from the system. Marked "manual" so no later
# autoremove can take them with the desktop.
KEEP="network-manager avahi-daemon libnss-mdns openssh-server openssh-client sudo curl openssl rsync
python3 python3-venv python3-pip iw raspi-utils-core wpasupplicant unattended-upgrades apt-listchanges
ca-certificates cron systemd-timesyncd iputils-ping libcap2-bin raspi-config rpi-eeprom raspberrypi-sys-mods
firmware-brcm80211 dbus less nano"

# Desktop, apps and services the charger never uses.
REMOVE_PATTERN='^(rpd-|raspberrypi-ui|piwiz|pi-greeter|firefox|rpi-firefox|chromium|rpi-chromium|vlc|thonny|geany|lightdm|labwc|wayfire|wayvnc|xserver-xorg|xwayland|x11-|xinit|xauth|xcompmgr|cups|pipewire|wireplumber|pulseaudio|realvnc|rpi-connect|gnome-keyring|mkvtoolnix|libreoffice|packagekit|udisks2|accountsservice|bluez|rpicam-apps|libcamera|ntfs-3g|cifs-utils|nfs-common|rpcbind|modemmanager|rp-bookshelf|galculator|lxterminal|lxpanel|lxde|pcmanfm|mousepad|evince|eom|squeekboard|wf-panel|wfplug|gvfs|xdg-desktop-portal|plymouth|agnostics|rc-gui|gui-pkinst|gui-updater|raindrop|code-the-classics|scratch|sonic-pi|smartsim|sense-emu|python3-sense|python3-pgzero|python3-pygame|nodered|claws|hunspell|qpdfview|cheese|dillo|rpi-imager|rpi-userguide|pishutdown|zenity|lp-connection|pipanel|arandr|rpi-update|rpi-gui-nop)'

# shellcheck disable=SC2086
apt-mark manual $KEEP >/dev/null 2>&1 || true
mapfile -t TARGETS < <(dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' | awk '$1=="ii"{print $2}' | grep -E "$REMOVE_PATTERN" || true)
if [ ${#TARGETS[@]} -eq 0 ]; then
  echo "Nothing to remove: this already looks like a minimal install."
else
  PLAN=$(apt-get -s purge --autoremove "${TARGETS[@]}" | awk '/^Purg/{print $2}')
  for pkg in $KEEP; do
    if grep -qx "$pkg" <<<"$PLAN"; then
      echo "STOP: removing these would take $pkg, which the charger needs. Nothing was changed."
      exit 1
    fi
  done
  echo "$(wc -l <<<"$PLAN") packages would be removed, for example:"
  echo "${TARGETS[@]}" | tr ' ' '\n' | grep -E '^(firefox|chromium|vlc|libreoffice|thonny|geany|lightdm|labwc|cups|pipewire|realvnc|rpi-connect|bluez|rpicam-apps-lite)' | head -15 | tr '\n' ' '
  echo
  if [ "$YES" != "--yes" ]; then
    read -r -p "Remove them? [y/N] " answer
    [ "${answer,,}" = y ] || { echo "Nothing changed."; exit 0; }
  fi
  DEBIAN_FRONTEND=noninteractive apt-get purge -y -q --autoremove "${TARGETS[@]}"
  apt-get clean
fi
systemctl set-default multi-user.target >/dev/null
echo "Done: $(dpkg -l | grep -c '^ii') packages installed, boots to the console. A reboot finishes the switch."
