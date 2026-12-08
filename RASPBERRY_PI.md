# Raspberry Pi 4 setup

The Pi 4 lives in the shed, close enough to the Sungold for a USB-A to USB-B printer cable. It stays on your home network.

## 1. Card and first boot

1. In Raspberry Pi Imager, choose **Raspberry Pi OS Lite (64-bit)**.
2. In the settings gear, set the hostname `shed-pi`, a user and password, your Wi-Fi, SSH on, and your timezone.
3. Boot it and plug the USB-B cable from the Sungold into the Pi.

## 2. Inverter settings (on the Sungold's own panel)

The SPH 10K is an SRNE inverter; these are its menu item numbers.

- Item 01, AC output mode: **SBU**
- Item 04, battery-to-mains voltage threshold: **47 V or lower** (default 43.6 V), below the 48.0 V hard stop
- Item 06, battery charge mode: the default **SNU** is fine (the Pi stops the car whenever the grid is in use); **OSO** if the grid should never touch the battery either
- Item 30, RS485 address: **1** (what Settings → Inverter expects; change both if you change one)
- Leave the Wi-Fi dongle out of its socket while the Pi is on the USB-B port. They share one serial line inside the inverter, and two masters on it means no replies to either.

## 3a. Install before the first boot (fully headless)

With the freshly imaged SD card still in your computer, run once:

```bash
bash prepare_card.sh /run/media/$USER/bootfs
```

It copies this folder onto the card's boot partition and tells the Pi to install itself on its first boot: wait for Wi-Fi and the internet, install, start the services, and print everything to `solar-install.log` on the boot partition. It also prints the dashboard password and the fallback hotspot password, so write those down. The card's boot partition keeps its copy of the app folder, `config.json`, the password hash, the hotspot password and the car Pi SSH key included, and any computer can read that partition: keep the card as you would keep those. Then put the card in the Pi at the shed and power it up. About five minutes later the dashboard is at `https://shed-pi.local:8443`. Nothing ever needs a screen or keyboard.

## 3b. Install over SSH

If the Pi is already running, log in, get the code into your home folder and run the guided setup:

```bash
ssh YOUR_USER@shed-pi.local
sudo apt install -y git
git clone https://github.com/brhellman/solar_tesla_charger.git
cd solar_tesla_charger
bash setup.sh
```

The folder has to be `~/solar_tesla_charger`: `update.sh` and the card tools count on that name. `setup.sh` asks for the inverter type, the shed's location, the panels, the battery bank and the car's circuit (Enter keeps the value shown; `--dry-run` only shows what it would save), writes them to `config.json`, and runs `install.sh`. `bash install.sh` by itself asks nothing and starts from the defaults; everything can be changed on the dashboard afterwards.

`install.sh` installs everything, starts both services, and ends by printing the dashboard addresses and a password:

```
   https://shed-pi.local:8443
   https://192.168.1.40:8443

 Password: k7mq-x3wd-9rtp
```

You won't need SSH again for normal use. To update the code later, keep a clone on your computer too, `git pull` there, and run `./update.sh` from it (or `./update.sh you@192.168.1.50`): it copies only the code, never your `config.json`, password, settings, history or certificates, and restarts the services without stopping a charging car. Do not `scp -r` a whole folder from your computer over the Pi's: that would copy your computer's `config.json` (dry-run backend, no car token) over the Pi's. Only when `install.sh` itself changed, run it once more on the Pi.

## What the screen shows when something is wrong

| You see | It means | What to do |
|---|---|---|
| Red banner "No inverter data since …" and the battery pill greyed with "as of …" | The Pi stopped hearing the inverter. The charger stops the car after 30 s of this. | Reseat the USB cable at the inverter and the Pi. Settings › Inverter connection: Port "auto". Pi tab › Restart inverter reader. |
| Red banner "The charger is not running" | The charger service died or the Pi just booted. | Pi tab › Restart charger. If it keeps dying, Logs tab › journal. |
| Red banner "The Pi at the car is unreachable" | The shed Pi cannot SSH to the Pi next to the car. The car cannot be started or stopped. | Power-cycle the car Pi; check it is on the same Wi-Fi (Settings › Pair a car › Test connection to the car Pi). |
| Headline "Holding off: inverter is using the grid" | The inverter switched to grid pass-through (battery low, overload, or the inverter's own setting). The car is kept off. | Check the inverter's output-source setting (SBU) and battery; nothing to do on the Pi. |
| Gold banner "Solar charging is paused until …" | You pressed Pause. | Resume on the Live tab, or wait for the expiry. |
| Wi-Fi "shed-pi" appears on your phone | The Pi lost your Wi-Fi for 8 minutes and started its own hotspot. | Join it (password on the Pi tab, or in `hotspot.txt`), open http://10.42.0.1:8080, Pi tab › join your Wi-Fi. |
| Car cell "unplugged" / "full" | What the car last told the Pi. | Plug in / raise the limit in the Tesla app; press "check" to ask the car again. |

## Backup and a new card

Pi tab › "Download backup" saves one zip with `config.json` (car token, VIN), `auth.json` (password), `settings.json`, `hotspot.txt`, the certificate authority in `certs/` and a fresh copy of `history.db`. Keep it on your computer. On a new card, unzip it into the app folder before the first boot (the files go next to `config.json`) and the Pi comes back with the same password, settings, history and certificate, so phones keep trusting it.

The first run also prepares the Pi for life in a shed, so you don't have to:

- journal on disk but capped (200 MB shed, 100 MB car, 6 months) so a crash or power cut can be traced after the reboot; no swap file
- Wi-Fi power saving off, which is what usually makes a remote Pi vanish from the network
- the Pi 4's hardware watchdog, so a locked-up kernel reboots itself within 15 s (needs one reboot after the first install; the installer says so)
- automatic security updates every day (`auto_updates.sh`, unattended-upgrades). When an update needs a reboot, the Pi reboots at 03:30 (the car Pi at 03:00), when there is no sun to charge from. Run `sudo ./auto_updates.sh` to set it up again.
- a systemd watchdog on both services, so a hung loop is restarted (the inverter reader after 90 s, the charger after 5 minutes)
- a network watchdog: no network for 4 minutes bounces Wi-Fi; 8 minutes starts the Pi's own **fallback hotspot** `shed-pi` (password printed by the installer and shown on the Pi tab). Join it from a phone, open `https://10.42.0.1:8443`, and give the Pi a working Wi-Fi network on the Pi tab. Every 10 minutes the hotspot drops to retry the real network.
- a **Pi tab** on the dashboard: addresses, Wi-Fi signal, temperature, service health, Wi-Fi scan and join, restart services, reboot, shut down. The Logs tab shows the system journal, so inverter cable problems are visible without SSH.

Both services stay well under 1% CPU. There's no need for a fan; a passive heatsink case is enough even in summer.

## Moving the Pi to the shed

1. Dashboard → Pi → **Shut down Pi** (or `sudo poweroff`). Wait until the green light stops blinking, then unplug it.
2. Plug the Sungold's USB-B cable into it, then power. It needs nothing else.
3. Within two minutes it is back at `https://shed-pi.local:8443`. Settings, password and history are kept. If the dashboard shows "no inverter data", pick the port on Settings → Inverter connection.
4. If it never shows up: wait 10 minutes, then look for the Wi-Fi network `shed-pi` on your phone. Join it and open `https://10.42.0.1:8443` to fix the Wi-Fi. SSH works there too: `ssh YOUR_USER@10.42.0.1`.

## 4. Everything else is on the dashboard

Log in, then:

1. **Live** should show PV, battery volts, and **Inverter: battery** in green. If it doesn't, go to **Settings → Inverter connection**, pick the detected port (the Sungold's USB-B port shows up as `/dev/ttyUSB0`), and Save.
2. Leave the car backend on **dry run** for a day. The Live tab's controller line and the Logs tab show what it would have done.
3. **Settings → Car connection**: choose Tessie, enter the VIN and token, and Save. The charger switches within 10 seconds.
4. **Settings → Dashboard password**: change the generated password if you like.
5. On your phone, open `https://shed-pi.local:8443/setup` once (click through the certificate warning the first time) and follow the three steps to trust the Pi's certificate. After that there is no warning, Safari fills the password from your password manager, and Add to Home Screen gives a proper app.

## If something goes wrong

- Inverter errors show in `journalctl -u sungold-monitor -f`:
  - `NAK`: this firmware speaks a different protocol. Send the log line before changing anything.
  - `bad CRC`: try once with the CRC check off in Settings. If the numbers look wrong, turn it back on.
  - `no reply`: wrong port, or the cable is on the Wi-Fi dongle port.
- Lost the password: `ssh YOUR_USER@shed-pi.local bash solar_tesla_charger/install.sh --reset-password`
- Hard off: `sudo systemctl stop solar-tesla`. It stops the car first if the Pi started the session.
- First boot never came up: put the card back in your computer and read `solar-install.log` on the boot partition.
- To update the code later, either way works: `./update.sh` from your computer (above), or put the card in your computer, run `prepare_card.sh` again, and boot. The Pi sees that the card changed and re-installs, keeping config, passwords, settings and history.

## A fixed IP address

mDNS (`shed-pi.local`) depends on multicast reaching every device. Some Wi-Fi setups with several access points deliver it only between clients of the same access point, so a phone may fail to find `shed-pi.local` while a laptop succeeds. A fixed address sidesteps that: bookmark `https://<ip>:8443` (the certificate covers the Pi's addresses) or add a host override in the router's DNS for `shed-pi.<your DHCP domain>`, which the certificate covers too.

To pin the address without touching the cloud-init network files, add a second Wi-Fi profile with a higher priority and leave the DHCP one as a fallback. On the Pi (`sudo nmcli` is allowed by the installed sudoers rule):

```
PSK=$(sudo nmcli -s -g 802-11-wireless-security.psk connection show netplan-wlan0-<SSID>)
sudo nmcli connection add type wifi con-name wifi-static ifname wlan0 ssid <SSID> \
  wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$PSK" \
  ipv4.method manual ipv4.addresses 192.168.1.60/24 ipv4.gateway 192.168.1.1 ipv4.dns 192.168.1.1 \
  connection.autoconnect yes connection.autoconnect-priority 10
sudo nmcli connection up wifi-static
```

Pick an address outside the router's DHCP pool, or reserve it there. The dashboard re-issues its certificate for the new address on its next start (`sudo systemctl restart sungold-monitor`). `shed-pi.local` keeps working because avahi announces whatever address the Pi has. The same recipe applies to the car Pi.
