# Omarchy bar widget

`shed-solar` shows the shed battery (SOC, charge/discharge) and PV watts in the
Omarchy bar, and pops up a desktop notification when something is really wrong
(car charging from the grid, inverter fault, charger stopped, Pi not answering).

It stays quiet through network switches: each request retries once, "Pi down"
needs three failed runs in a row (~60 s at a 30 s interval), other warnings must
show on two runs in a row, and a warning that clears and comes back within
30 minutes does not pop up again.

## Install

    mkdir -p ~/.config/omarchy/bar/scripts ~/.config/shed-solar
    cp shed-solar ~/.config/omarchy/bar/scripts/
    cat > ~/.config/shed-solar/config <<'CFG'
    PI=192.168.1.50
    PI_USER=pi
    NET_PREFIX=192.168.1.
    CFG

The laptop needs SSH key login to the Pi (used once to mint a dashboard
session) plus `curl` and `jq`. Add it to the bar in `~/.config/omarchy/shell.json`:

    {
      "id": "shed-solar",
      "type": "command",
      "exec": "~/.config/omarchy/bar/scripts/shed-solar",
      "interval": 30,
      "tooltip": "Shed solar",
      "onClick": "xdg-open https://192.168.1.50:8443"
    }
