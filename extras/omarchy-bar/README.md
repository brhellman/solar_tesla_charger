# Omarchy bar widget

`shed-solar` shows the shed battery (SOC, charge/discharge) and PV watts in the
Omarchy bar, and pops up a desktop notification when something is really wrong
(car charging from the grid, inverter fault, charger stopped, Pi not answering).

The bar tooltip also carries the battery top-off estimate from the dashboard's
Today card: energy still needed, when it should be full and at what rate, and
how close past estimates came (`/api/topoff`, fetched once a minute and kept in
`~/.config/shed-solar/topoff.json` between runs).

It stays quiet through network switches: each request retries once, "Pi down"
needs 60 s without an answer, other warnings must keep showing for 30 s, and a
warning that clears and comes back within 30 minutes does not pop up again.
Those times are in seconds, so the refresh `interval` below can be anything;
the Pi has new readings about every 5 s.

## Install

    mkdir -p ~/.config/omarchy/bar/scripts ~/.config/shed-solar
    cp shed-solar ~/.config/omarchy/bar/scripts/
    cat > ~/.config/shed-solar/config <<'CFG'
    PI=192.168.1.50
    PI_USER=pi
    NET_PREFIX=192.168.1.
    CFG

The laptop needs SSH key login to the Pi (used once to mint a dashboard
session; the app is expected in `~/solar_tesla_charger` there) plus `curl`,
`jq` and `notify-send`.

Recommended: let the widget verify the Pi, so its login cookie cannot go to another
machine with the same address on someone else's network:

    scp pi@192.168.1.50:solar_tesla_charger/certs/ca.crt ~/.config/shed-solar/ca.crt

Without that file the Pi's self-signed certificate is accepted unchecked.
 Add it to the bar in `~/.config/omarchy/shell.json`:

    {
      "id": "shed-solar",
      "type": "command",
      "exec": "~/.config/omarchy/bar/scripts/shed-solar",
      "interval": 5,
      "tooltip": "Shed solar",
      "onClick": "xdg-open https://192.168.1.50:8443"
    }
