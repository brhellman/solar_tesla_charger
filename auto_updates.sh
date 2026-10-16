#!/bin/bash
# Automatic security updates for either Pi (unattended-upgrades), run as root.
#
#   sudo ./auto_updates.sh [reboot-time]    default reboot time 03:30
#
# Installs security fixes every day. If one needs a reboot (kernel, firmware,
# libc), the Pi reboots at the given time, at night when there is no sun to
# charge from. Safe to run again. Needs the internet only if the package is
# missing.
#
# Debian (64-bit Pi OS): the security archive, stable-updates and the
# Raspberry Pi archive (kernel and firmware). Raspbian (32-bit Pi OS) has no
# separate security archive, so its whole stable archive is taken.

set -euo pipefail
REBOOT_TIME=${1:-03:30}
[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo $0 $*"; exit 1; }

if ! dpkg -s unattended-upgrades >/dev/null 2>&1; then
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq unattended-upgrades >/dev/null
fi

. /etc/os-release
if [ "${ID:-}" = raspbian ]; then
  ORIGINS='        "origin=Raspbian,codename=${distro_codename},label=Raspbian";'
else
  ORIGINS='        "origin=Debian,codename=${distro_codename}-security,label=Debian-Security";
        "origin=Debian,codename=${distro_codename}-updates";'
fi

cat > /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
EOF

# Sorts after the package's own 50unattended-upgrades, so these settings win.
cat > /etc/apt/apt.conf.d/52solar-unattended-upgrades <<EOF
// Written by auto_updates.sh (shed solar charger). Run it again to change.
Unattended-Upgrade::Origins-Pattern {
$ORIGINS
        "origin=Raspberry Pi Foundation,codename=\${distro_codename},label=Raspberry Pi Foundation";
};
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-WithUsers "true";
Unattended-Upgrade::Automatic-Reboot-Time "$REBOOT_TIME";
Unattended-Upgrade::Remove-Unused-Dependencies "true";
// A config file changed by hand keeps its local version; never stop to ask.
Dpkg::Options { "--force-confdef"; "--force-confold"; };
EOF

systemctl enable -q --now apt-daily.timer apt-daily-upgrade.timer
echo "automatic security updates on (${PRETTY_NAME:-?}); reboots when needed at $REBOOT_TIME"
