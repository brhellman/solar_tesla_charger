# Local car control over Bluetooth (a Pi near the car)

This replaces the cloud backend. The shed Pi 4 keeps reading the inverter. When it needs to change the car, it opens SSH to a car Pi parked within Bluetooth range of the car (about 10 m), and the car Pi runs Tesla's official `tesla-control`. Nothing leaves your network, and it keeps working during an internet outage.

The car Pi is plug and play: its card is prepared on your computer, it sets itself up on first boot with no internet, and it already trusts the shed Pi. The only hands-on step is the one Tesla requires: tapping your key card on the console once, which you trigger from the dashboard.

## 1. Prepare the car Pi's card (on your computer)

0. Any Pi with built-in wireless works: **Pi 3B, 3B+, 3A+, 4, Zero W or Zero 2 W**. A spare Pi 3B is ideal and costs nothing. The original Zero (v1.3, 2015, no "W") has no Wi-Fi or Bluetooth and cannot do this job. The same card works in all of them. "Car Pi" below means whichever Pi sits at the car.
1. Write a plain **Raspberry Pi OS Lite 32-bit** image to the card (works on every Pi listed above). Imager or `dd`, no customisation needed. `prepare_zero_card.sh` does the customising.
2. Put `tesla-control` in `zero/`, cross-compiled for the car Pi. With Go on your computer:

   ```bash
   git clone --depth 1 https://github.com/teslamotors/vehicle-command
   cd vehicle-command && CGO_ENABLED=0 GOOS=linux GOARCH=arm GOARM=6 go build -trimpath -ldflags='-s -w' -o ../zero/tesla-control ./cmd/tesla-control
   ```

3. Make the keys once, in `zero/` (kept out of the Pi 4's card except the SSH key):

   ```bash
   ssh-keygen -t ed25519 -N '' -f zero/ble_ssh_key          # shed Pi -> car Pi
   openssl ecparam -genkey -name prime256v1 -noout -out zero/private.pem   # car key
   openssl ec -in zero/private.pem -pubout -out zero/public.pem
   ```

4. With the card's boot partition mounted:

   ```bash
   bash zero/prepare_zero_card.sh /run/media/$USER/bootfs "YourWiFi" "its password"
   ```

   It prints the hostname (`car-zero.local`), the time zone and the fallback hotspot password. The car Pi gets your computer's time zone (its nightly update reboot is at 03:00 local time); put `TZ_NAME=Area/City` in front of the command for another one.

5. Give the shed Pi its half of the SSH key, so it can reach the car Pi: `scp zero/ble_ssh_key zero/ble_ssh_key.pub YOUR_USER@shed-pi.local:solar_tesla_charger/zero/` (`update.sh` never copies keys). If the shed Pi's card is still to be made, `bash prepare_card.sh /path/to/bootfs` puts the key on it for you.

## 2. What the car Pi does on first boot

- installs `tesla-control` with the capability it needs for Bluetooth, and your car key in `~/tesla/`
- stops `bluetoothd`, because tesla-control needs the adapter to itself
- unblocks the Bluetooth radio (Pi OS ships it rfkill-blocked) and keeps it unblocked across reboots
- journal on disk, capped at 100 MB, Wi-Fi power saving off, hardware and network watchdogs, fallback hotspot `car-zero` (same scheme as the shed Pi; see `RASPBERRY_PI.md`)
- SSH with keys only: the shed Pi's and your computer's

Progress is in `car-zero-install.log` on the boot partition.

## 3. Pair with the car (once, from the dashboard)

On the shed Pi's dashboard, **Settings → Car connection**, set the SSH host to `YOUR_USER@car-zero.local` and the key path to `/home/YOUR_USER/tesla/private.pem` (the user and host that `prepare_zero_card.sh` printed), enter the VIN, and save. Then, standing at the car with your key card:

0. **Test connection to the car Pi**: SSH only, no car involved. It reports the car Pi's name and address, whether tesla-control and the car key are in place, that the Bluetooth adapter is there, and its power supply health (the firmware's under-voltage flag) and temperature. A Pi 3B needs a 5 V 2.5 A supply on a short, thick micro-USB cable; a phone charger or a long thin cable gives under-voltage dips that drop the Wi-Fi and Bluetooth. The Pi tab shows the same check as a "Pi at the car" row. Once the backend is Bluetooth there is no separate link test any more: every command and heartbeat to the car Pi is the test, and the Live tab's Car cell turns red with "Car Pi offline" when ssh to it fails. While it is marked offline the charger tries a plain ssh (the car is not touched) every 2 minutes, so the warning clears by itself once the car Pi is back; the banner's Retry link tries at once. The charger asks the car for its charge state (`tesla-control state charge`) every 5 minutes while it charges, so the dashboard shows the car's own charge level and the charger notices a car that is charging without it, or one that did not act on a stop. The report also says whether the dead-man stop (below) is installed and armed.

**Dead-man stop.** The shed Pi enforces the no-grid rule only while it can reach the car Pi. If the shed's Wi-Fi drops, or the shed Pi dies, in the middle of a charging session, nothing would stop the car until the inverter's own back-to-grid threshold did. So the car Pi keeps a dead-man timer: while a session runs, every tesla-control command the shed sends rewrites `~/.solar/armed` there (VIN, key file, tesla-control path), and a plain ssh heartbeat does the same at least every 5 minutes; a session that ends removes the file. `solar-deadman.timer` runs `zero/deadman.sh` every minute and, when the file is older than 15 minutes, sends `charging-stop` to that VIN (up to 5 tries), writes the outcome to `~/.solar/fired`, and the shed reports it as an event and a notification when the link is back. Install it from Settings > Pair a car > Install dead-man stop (it uses the car Pi's passwordless sudo; a card from prepare_zero_card.sh has it, and firstboot.sh installs the timer on new cards by itself). By hand: copy `zero/deadman.sh` to `/usr/local/lib/car-zero/deadman.sh` on the car Pi and create a oneshot service running it as the ssh user with a 1-minute timer.
1. **Find the car**: the car Pi looks for the car over Bluetooth. If this fails, move the car Pi closer or wake the car.
2. **Pair with car**: tap the key card on the center console when the screen asks.
3. **Test paired key**: a harmless ping. If it answers, pairing worked.
4. Set "How the Pi commands the car" to **Bluetooth via tesla-control** and save. The charger switches within 10 seconds. Switching back to Tessie works the same way.

A second car on the same outlet: enter its VIN under Car connection and save, pick it in the **Car** box of the "Pair a car" panel (Settings, above the system settings), and do steps 1-3 again standing at that car. Both cars use the same car Pi key.

With Bluetooth, the "only at shed" GPS check isn't used, because the car can't be reached over Bluetooth unless it's parked there.

## By hand, if ever needed

```bash
ssh YOUR_USER@car-zero.local
tesla-control -ble -vin YOUR_VIN body-controller-state                       # reachable?
tesla-control -ble -vin YOUR_VIN add-key-request ~/tesla/public.pem owner cloud_key   # pair
tesla-control -ble -vin YOUR_VIN -key-file ~/tesla/private.pem ping          # key works?
```
