# Solar-only Tesla charging

Charge a Tesla from your own solar panels and battery bank, never from the grid. A Raspberry Pi reads your hybrid inverter and raises, lowers, starts and stops the car's charge current to match the sun, within a battery policy you pick on its dashboard. Everything runs on your own network: no cloud account is needed when the car is driven over Bluetooth.

It suits a small off-grid or hybrid system with the car on a modest circuit (a 120 V or 240 V outlet fed by the inverter's AC output), where a car charging on its own would drain the battery or pull from the grid.

## What you need

| Part | Supported | Notes |
|---|---|---|
| Inverter | **SRNE** hybrid inverters over Modbus RTU on the USB/RS485 port, sold under many brands: **tested** on a Sungold SPH10K48P. Check that your model is an SRNE inside before buying anything | Settings → Inverter, protocol `srne` |
| | **Voltronic / Axpert** style inverters (PI30 protocol: QPIGS over USB HID or RS232; MPP Solar and many others): should work, untested here | protocol `pi30` |
| | **Anything Solar Assistant reads** (dozens of brands), over its local MQTT: feeds the charger only, untested here | `source.mode` = `solar_assistant`, by hand in `config.json` (see **Files**) |
| | Anything else that can write a small JSON file with PV, load, battery and grid numbers: feeds the charger only | see `live_watts.example.json` |
| Battery | A 48 V class bank (LiFePO4 16S, 51.2 V nominal, is what the defaults assume) | Size and limits in Settings |
| Car | Any Tesla that `tesla-control` supports, on a charger fed by the inverter's AC output (mobile connector or wall connector) | |
| Car link | **Bluetooth (recommended, fully local):** a second Pi with built-in Bluetooth near the car (any Pi 3/4/Zero W/Zero 2 W), or the shed Pi itself if the car parks within about 10 m | `BLUETOOTH.md` |
| | **Tessie** (cloud, easiest to start with) | Settings → Car connection |
| Pi | A Raspberry Pi 4 (a 3B works) running Raspberry Pi OS, next to the inverter | `RASPBERRY_PI.md` |
| Car circuit meter (optional) | A **PZEM-016** (RS485, 100 A split-core CT) on the car's circuit, on a USB RS485 adapter (an FTDI one such as the DSD TECH SH-U11 was used) in the Pi. With it the Pi measures what the car outlet draws instead of inferring it from the inverter's load | Settings → Car circuit meter; see **A meter on the car circuit** below |

## Quick start

1. Set up the inverter so the car can never be switched onto the grid: see **The grid rule** below. This is the real safety guarantee; the Pi is the backup.
2. On the Pi, get the code and run the guided setup:

   ```bash
   git clone https://github.com/brhellman/solar_tesla_charger.git
   cd solar_tesla_charger
   bash setup.sh
   ```

   `setup.sh` asks for the inverter type, the shed's location, the panels, the battery bank and the car's circuit, saves them to `config.json`, and then runs `install.sh`, which prints the dashboard address and password. (`bash setup.sh --dry-run` only shows what it would save. `bash install.sh` alone installs with the defaults and asks nothing; `prepare_card.sh` makes a card that installs itself.) See `RASPBERRY_PI.md`.
3. On the dashboard, go through **Settings**: check what the setup saved (inverter protocol, site location, panels per PV input, battery bank, car circuit voltage and amp limit), then set the car connection. The charger starts in `dry_run` (it logs what it would do and never touches the car) until you pick a real backend.
4. For Bluetooth, set up the car Pi (`BLUETOOTH.md`) and pair its key from the dashboard.

## Reference build

The setup this was built and tested on:

| Part | What was used |
|---|---|
| Panels | Four 590 W panels (2.4 kW), all in series on the inverter's PV2 input; PV1 is empty |
| Inverter | Sungold SPH10K48P (an SRNE ASF48100U200-H), with its AC input on the grid |
| Batteries | Two Eco-Worthy Cubix 100 (48 V 100 Ah LiFePO4 each, 10.2 kWh together) |
| Car circuit | A Tesla on the mobile connector, fed from the inverter's output: a 120 V outlet at 5-12 A, and a 240 V NEMA 14-30 outlet at up to 24 A |
| Shed Pi | Raspberry Pi 4, USB-A to USB-B cable to the inverter |
| Car Pi | Raspberry Pi 3B near the car, running `tesla-control` over Bluetooth |
| Car circuit meter | Peacefair PZEM-016 with its 100 A split-core CT, on a DSD TECH SH-U11 USB RS485 adapter (FTDI) |

Menu numbers and quirks below are from that inverter; check your own inverter's manual for the matching settings.

## The grid rule: hardware first, software second

In the reference build the inverter's AC input is wired to the grid, and the inverter is allowed to use it for the shed: when the battery gets low it switches the loads to the grid and may charge the battery from it. The rule is only that the *car* never charges from the grid. The Pi enforces that by watching the inverter's grid current: the moment grid power flows, for the loads or into the battery, the car is stopped. It starts again when the sun is back and the battery is above the minimum you set.

Inverter settings that matter (the SPH 10K is an SRNE ASF48100U200-H under the paint; menu numbers are from its manual):

1. **Item 01, AC output mode: SBU** (solar, battery, utility), so the loads run from PV and battery whenever they can.
2. **Item 04, battery-to-mains voltage threshold: below the hard stop volts** in Settings → Safety limits (48.0 V by default; the inverter's default 43.6 V is fine, anything up to 47 V is). The Pi then always stops the car before the inverter would switch to the grid.
3. **Item 06, battery charge mode** can stay on the default SNU (PV first, mains tops up when the inverter is in bypass). If you ever want the grid kept out of the battery too, set it to OSO.

The Pi stops the car at once, without waiting out any cooldown, when any of these happen:

- the inverter reports line mode (output passing through from the grid), or the grid is charging the battery (mains charge current above zero)
- the inverter is in any mode other than battery mode (fault, standby)
- the battery drops below the hard floor (10% or 48.0 V)
- inverter data is more than 30 s old (cable unplugged, reader crashed)
- the charger service is stopped

The car must be plugged into a circuit fed by the inverter's AC output. A utility receptacle charges from the grid no matter what the Pi does.

## Long-term data

Everything needed to judge later whether this setup works, and under what conditions, is kept in `history.db` (SQLite, in the app folder, about 20 MB a year, never pruned, copied to `history.db.bak` once a day, kept across code updates). The two main tables (the daily forecasts and the top-off estimates have one each as well):

- `samples`: one row every 5 minutes from the inverter reader, integrated from every reading so cloudy days total correctly. Per row: watt-hours per PV input, load, grid, battery in and out, car and car-from-battery; peak PV and load; min/avg/max battery voltage, average and minimum SOC; grid voltage; inverter module temperatures (SRNE registers 0x0220 to 0x0222, hottest kept; the documented ambient register 0x0223 reads a constant on this firmware so it is not used); the car's SOC and limit; the battery policy in force; and how many seconds the charger spent charging, without inverter data, in a hard stop, paused, with the car unplugged, waiting for sun, or blocked by the battery policy. It records whenever the reader has inverter data, whether or not the charger is running.
- `events`: every car command and its result (or failure), hard stops and recoveries, car state surprises (stopped by itself, started by itself, amps mismatch), settings and config changes with old and new values, pause/resume, service starts and stops, inverter cable changes, and a configuration snapshot at every charger start and once a day (settings plus config; tokens and the notification topic only as set or not set, but the VIN and the shed's coordinates are readable, so look before you share `history.db` or an events CSV). Charging sessions, with their energy, policy, car SOC before and after and the reason they ended, are built from these.

The Stats tab, the CSV downloads, `charger.py --report` and `python3 history.py --days 30 --events` (on the Pi) all read from it. For anything else, `sqlite3 history.db` works on a copy: `history.db.bak` is a clean file you can `scp` home.

## Inverter and battery checks (Pi tab)

The Pi tab shows the inverter's menu settings, read every 10 minutes and never written. That includes the charge stages: the charge voltage cap, boost, float, boost time, equalize and temperature compensation.

Each read is checked against the battery bank in Settings, which defaults to the Eco-Worthy Cubix 100: LiFePO4 16S, 58.4 V maximum charge, 50 A recommended and 100 A maximum per battery. The checks flag:

- lead-acid temperature compensation left on;
- a float or cap that holds LiFePO4 at the top;
- charge currents above the bank's rating;
- a battery-to-grid voltage at or above the charger's hard stop;
- a "back to battery" SOC that makes the grid refill the whole bank each time.

The charger's PV surplus also subtracts the inverter's own draw as learned from history (a + b × PV by day, idle at night), once two days or more of fresh history back it. Until then it uses the configured idle watts.

## Battery top-off estimate

The Today card on the Live tab opens with how much energy the shed battery still needs to be full and when it should get there, for example *"1.83 kWh to top off the battery (83 % of 10.8 kWh). Charging at 802 W now. With the forecast sun it should be full around 12:50 PM (1 h 45 min; about 1.8 h of charging at 1.0 kW on average)."* It also says when the battery will dip overnight first, when the grid charger is doing the work, when the inverter would switch to the grid if the sun doesn't come through, and how long the grid charger would take instead.

`topoff.py` makes the estimate, and it learns every number from `history.db` instead of taking them from Settings:

- **Capacity**: watt-hours per SOC point, from charging stretches. This is the bank as the inverter's SOC sees it, aging included.
- **Losses**: the inverter's own draw, fitted as a + b × PV by day and taken as a flat median at night.
- **Load**: the shed's load by hour of day (trimmed mean of the last week, car left out), blended with what it draws right now.
- **Sun**: real readings first, the forecast as the fallback.
  - **Nowcast.** A clear-sky model of the array (sun position, tilt and azimuth, scaled to the panels' best real output) gives how clear it is right now, from the last quarter hour of PV.
  - **Baseline.** The forecast times a per-hour correction learned from how it compared with the panels. Without a forecast it uses the median recent day. Either way, today's remainder is scaled by how today has gone so far.
  - **Handover.** The nowcast hands over to the baseline over a time learned by replaying two weeks of history: each handover time is tried and the one that predicted the real panels best is kept.
  - **What the card shows.** When the panels and the forecast disagree, the card says so, and gives the fill time if this sun holds and if it fades to the forecast.
  - Slots where a full battery throttled the panels are left out.
- **Grid charger**: its rate, and the SOC it switches over at, from the times it ran.
- **Taper**: the minutes from 98 % to full, from real fills.

The estimate also checks itself. Every 15 minutes the reader writes it to the `topoff` table. When the battery fills, each estimate is scored against the real time, and two things come back:

- **How close estimates have been**, by how far ahead they looked (under 3 h, 3 to 12 h, over 12 h). The card shows the figure for the current estimate's range.
- **A correction to the solar charging rate.** It is learned from near estimates (under 3 h) of solar-only fills, with one vote per fill. Far estimates are left out because solar fills only happen on good days, so scoring them would always make the model look too slow. Grid-fallback estimates are never scored, because the bottom of this inverter's SOC scale re-syncs from the voltage and jumps.

The learned numbers are in `topoff_model.json`, relearned hourly.

## What runs where

| Piece | Where | Network |
|---|---|---|
| `sungold_monitor.py`: reads the inverter (SRNE Modbus RTU at 9600 baud on the USB-B port, or Voltronic PI30 for other inverters) and the optional car-circuit meter (`meter.py`), serves the dashboard on :8080 | Pi 4 in the shed, USB-B printer cable to the Sungold, USB RS485 adapter to the meter | LAN only |
| `charger.py`: the control loop | Same Pi 4 | LAN only, plus the Tesla backend |
| Tesla backend `tessie` | Tessie's cloud | Outbound HTTPS |
| Tesla backend `ble` | `tesla-control` on a car Pi near the car, reached over SSH on your Wi-Fi | LAN + Bluetooth, no internet |

Being on the same Wi-Fi as the car doesn't make a cloud backend local, because Tesla has no LAN API. Bluetooth is the only local path. See `BLUETOOTH.md` for switching to it later. After the car Pi is set up, it's a change in Settings → Car connection.

## Add-ons: more tabs from other services

The dashboard can show another local service as one more tab, without any of that service's code living here. The add-on registers itself with one file, `addons/<name>.json` in this folder (ignored by git, kept across `update.sh`):

```json
{"label": "Mini split", "short_label": "Split", "url": "http://127.0.0.1:8081", "style": {"--surface": "#0f2440"}}
```

- `url` must be plain http on `127.0.0.1` or `localhost`: the add-on listens only on the Pi itself, with no login of its own. The dashboard passes `/addon/<name>/...` through to it, behind the dashboard's login and HTTPS. GET and JSON POST only; the browser's cookies and headers are not passed on.
- The add-on serves `/` (a page whose content is in `<main data-app="<name>">`), `/app.css` and `/app.js`. The dashboard copies that `<main>` into a shadow root in the new tab and loads the two files, so styles and ids never clash.
- The script finds its shadow root as `document.currentScript.hostRoot` and calls its own API relative to the path it was loaded from. A `show` event on the root's host says the tab was opened.
- `style` holds CSS custom properties set on the tab, for the add-on's own colour variables. The dashboard sets `--bottom-gap` there (the height of the phone tab bar).
- The tab appears when the service answers and is retried every minute while it does not. Delete the file to remove it.

## Battery policy (Settings tab)

| Mode | Battery is used for the car |
|---|---|
| `sun_only` (default) | Only while PV is above "sun is up" watts. It bridges clouds; the amps follow the PV surplus. A session starts only on real PV surplus. |
| `reserve` | Any time, including at night. Starts only at or above "battery SOC needed to start", then may run the battery down to "once charging, the car may run the battery down to" (set it lower for a gap, e.g. start at 40 %, stop at 20 %). |
| `drain` | Any time, down to the hard safety floor. |

Every policy number can be changed on the dashboard: minimum SOC, battery assist watts, start and keep thresholds, amps, cooldowns and smoothing. So can the car connection (backend, VIN, token, Bluetooth host), the inverter port, the site and hardware numbers, and the safety limits. Each value is range-checked before it is saved, and tokens are never shown back on the page. To charge the car at night, pick `reserve` or `drain` and set battery assist above about 800 W: 600 W for the car at 5 A plus the shed's own draw.

### Excess sun only (Live tab)

The **Excess sun only** button on the Live tab (also a checkbox under Settings › Car charging) lays a stricter policy over whichever mode is chosen, for the days the shed battery should not be spent on the car. Switching it off brings the chosen mode back untouched. While it is on:

- The amps follow the PV surplus as in `sun_only`: "Most the battery may add" and the bonus tier's assist do not count. Nothing starts at night, in `reserve` and `drain` too.
- A start needs a surplus that covers the car's smallest draw (minimum amps × volts: 600 W at 5 A on 120 V, 1200 W on 240 V), or a full battery that may lend (next point). Without lending a session ends once the surplus has covered less than 90% of that draw for "Low sun must last this long before stopping".
- Lending ("a full shed battery may lend the car this much of its charge", 5% by default, 0 = never): sun below the car's smallest draw cannot go to the car, and a full battery cannot take it either, so the inverter throttles the panels and it is lost. With a band, a full battery starts the car at the minimum amps and makes up what the sun lacks, down to 100 minus the band (95%). Then the car stops at once, the sun refills the battery, and the next round starts from full, so each round is paid back by the sun. With 600 W to spare on a 240 V circuit that is about 40 minutes on and 50 off. The battery lends only while the forecast leaves at least 1.5 times the band in sun above the shed's own draw for the rest of the day (without a forecast: while the sun is up), so the last round of the day is not left to the grid.
- The battery's start and stop levels still apply, in `drain` too: the car gets nothing until the shed battery is at "Battery SOC needed to start". Set that to 100 for battery first, then the car. A reading of 99% counts as full here, for the start level and for the bonus tier's: from 99% the panels are already throttled, and under a steady shed load the reading can sit there for hours.
- A full battery hides the surplus (the inverter throttles the panels), so the car is tried at the minimum amps, as under "Day to day" below. The try comes once the battery has been full with the sun up for "try the car once the shed battery has been full this long" (10 minutes by default), whatever the forecast says: a battery that stays full is the evidence that there is sun to spare, and a winter forecast can be far off (419 W forecast while the throttled panels could give 1.5 kW). Set it to 0 to try at once, and then, with lending off, only while the forecast covers the car's smallest draw. If the sun is really there the amps climb from the minimum; if not, the session ends after the low-sun grace. After a session that ended for lack of sun the next try waits 15 minutes, and twice as long after each further one that ended as quickly (two hours at most).
- Pause and Fast charge work as before; a fast charge does what its picker says, switch or no switch. The Live tab and the sessions table name the policy "excess sun only".

The SOC shown is the inverter's estimate from voltage. On LiFePO4 that's rough in the middle of the range, which is why each SOC limit also has a voltage limit.

The Pi also holds the car to a charge limit of its own ("Car charge limit, normal", 70% by default), from the SOC the car reports, whatever limit is set in the car. That is what makes the bonus tier below safe.

## Bonus charging when the shed battery is full (Settings tab)

Off by default. Turned on, it adds a second tier on top of whichever battery policy is chosen, so no sun is wasted once the shed battery has nothing left to take:

- The shed battery comes first. The bonus arms only when the battery reaches "starts when the shed battery reaches" (100%), the sun is up, and the car is plugged in below the bonus limit. With no forecast and a full battery the panels are throttled, so "sun is up" comes from the forecast when there is one, otherwise from the sun's height over the shed (needs the coordinates in Settings).
- Arming means one Bluetooth (or cloud) command: the car's charge limit goes to "Bonus: car charge limit" (80%), with the amps set to the minimum first so a car that starts by itself starts gently.
- A full battery hides the spare solar, because the inverter throttles the panels to the load. So the car starts at the minimum amps and the Pi probes upward one amp at a time while the battery is not being drained (less than 30 W out). A probe that went too far shows up as battery discharge; the amps step back down and the next probe waits 5 minutes. Clouds are handled the same way, with "Bonus: most the battery may add" (300 W) keeping the session alive through a short one.
- The bonus ends when the battery drops below "Bonus: ends when the shed battery drops below" (95%), the sun goes, the car reaches the bonus limit, the car is unplugged, or the setting is turned off. The car's limit goes back to normal right away, and the next attempt waits 30 minutes. The normal tier takes over immediately, which for a car already past its normal limit means a stop.
- Every new day starts with the normal limit and no bonus, so the battery keeps its reserve for the next day. If the car cannot be reached for the reset, the Pi tries a few times through the day and holds the limit itself in the meantime.
- A bonus session shows as policy "bonus" in the sessions table and the 5-minute rows, and the Live tab says "Bonus charging at 6 A, shed full, spare solar to 80 %". Bonus starts and ends are events.

The 80% is meant for a car normally kept at 70%: a few extra percent from sun that would otherwise be thrown away. Set the bonus limit to the normal limit to keep the ordering (battery first, then the car) without the extra charge.

## How a decision is made (every 10 s)

- PV surplus = PV − inverter idle − other shed load. The car's own draw is taken back out of the inverter's load reading.
- Battery assist = the Settings value when the policy allows it, otherwise 0.
- Starting and raising amps use the *worst* surplus of the last 60 s (smoothing), so a bright minute between clouds doesn't start the car. Lowering amps uses the best reading of the same window, so one bad reading does not cut them.
- Start and stop are at least 5 minutes apart and amp changes 45 s apart, so a passing cloud doesn't cycle the car's contactor. Safety stops ignore both limits.
- A cloud is ridden out before a stop: when the sun drops below the keep threshold the car holds its amps for the smoothing window, then goes to the minimum amps, and is stopped only when the sun has stayed low for "Low sun must last this long before stopping" (5 minutes by default).
- Every 5 minutes while the car should be charging, or while the shed load is big enough to be the car, the Pi asks the car what it is actually doing (Tessie, or `state charge` over Bluetooth). With a meter on the car outlet the Pi mostly does not need to ask: an outlet that reads nothing for a minute during a session means the car stopped on its own, and that triggers one question right away. A car charging without us is taken over so the policy applies; a car that ignored a stop is counted correctly and stopped again. While the car is idle it is asked every 30 minutes (every 5 while there is sun to use, hourly once it is full), to leave a sleeping car alone. When no car answers Bluetooth at all the Live tab says "Car away, no Bluetooth contact since 15:35, last 70% of 80%", nothing is commanded, a bonus in progress ends, and the car is asked again on the same schedule until it is back. A sleeping car does not answer and plugging it in does not wake it, so when the policy would charge the car right now (sun up, or reserve/drain at night) and the car was last seen unplugged or stopped, the Pi wakes it once an hour to ask. The **check** button in the Live tab's Car cell ("Check car" below) always wakes it. The Live tab shows the car's own charge level next to its watts, with "as of HH:MM" when the answer is more than an hour old.
- With the bonus tier armed the amps follow the sun as in `sun_only`, plus the upward probe described above, and the car's limit is the bonus limit. The Pi's own limit check runs before anything else: a car at or past its limit is stopped, or left alone.
- Every loop reads the inverter and applies the grid rule *before* it talks to the car: a Bluetooth wake or a second car can take minutes, and a stop never waits behind that. The Live tab says "waking the car…" or "asking the car…" meanwhile.
- If a car command fails, it's retried every 30 s, and the failure shows in red on the dashboard. A safety stop or a button (pause, fast charge) never waits for that retry. A command that hangs is given up after 25 s (cloud) or 40 s (Bluetooth), so a slow backend can't keep the grid check from running for long.

## Day to day

- Install: `bash install.sh` on the Pi (see `RASPBERRY_PI.md`). It prints the address and password.
- Dashboard: `https://shed-pi.local:8443`, behind a password (change it in Settings). The login is meant to keep casual visitors on your Wi-Fi out. Don't expose it to the internet. A session lasts a year per device, or until you press Log out; that includes the iPhone Home Screen app (the cookie is SameSite=Lax, since iOS holds a Strict cookie back when the app opens). `http://shed-pi.local:8080` forwards to the secure address.
- The certificate: the Pi signs its own, with a certificate authority it makes on first start (`certs/`, kept across updates). Until a device trusts that CA the browser warns once and you click through, and Safari and password managers (Bitwarden, iCloud Keychain) refuse to fill the password. `/setup` on the dashboard has the certificate download and the three taps that fix both. Then Share → Add to Home Screen installs it as a full-screen app with the sun icon. The Live tab shows PV, battery, grid, inverter mode, the car, and why the controller is doing what it does. It has a Pause button.
- Another outlet (a house circuit): the Pi notices by itself and leaves the car alone. The car reports its charger volts and the most amps its plug allows; a voltage other than the shed circuit's, a plug that allows more than the shed circuit, or a charging car whose draw the inverter's load does not show all mean "not on the shed circuit" (the shed is a subpanel fed only by the inverter, so a car charging on the shed outlet always shows in that load; this is what tells a house 120 V outlet from the shed outlet, and it is applied to the second car too). A big shed load (a heater, a compressor) can make that load look car-sized, so the Pi also checks every amp change it makes of 300 W or more: once the car reports the new amps, the shed load must have moved by at least half as much. Two failed checks in a row and the car is taken to be on another circuit until it is unplugged (full amps, left alone); a change of between a fifth and half of the expected watts gives no verdict. With a meter on the car circuit (next section) none of this guessing is needed: the meter says what the car outlet draws, and a car whose draw it does not show is on another circuit. The Live tab says "Car is on another circuit", the car's draw is not counted as shed load, and it is forgotten when the car reports it is unplugged. Off the shed outlet a car charges at full amps; only the shed outlet is held to the sun. A Tesla keeps the charge amps it was last given for the place it is parked, and the shed outlet and a house plug are the same place, so after a solar session at a few amps it would charge that slowly on the house circuit too. So once per plug-in, a car on another circuit asking for less than its plug allows is set to the plug's maximum; amps you change in the app after that are left alone. With two cars, the one off the shed plug is checked for this every 30 minutes (without waking it).
- A full shed battery makes the inverter throttle the panels down to the shed's own draw, so at noon the PV reading can look like night. "Sun is up" therefore also goes by the solar forecast and the sun's height, and whenever the battery is full in daylight the Pi starts the car at the minimum amps and probes upward one amp at a time while the battery is not being drained, bonus tier or not.
- The grid rule runs between the steps of every slow car query (a wake takes up to a minute, a second car longer), so a hard stop waits for at most one Bluetooth command, never for a whole wake-and-ask round.
- Dead-man stop (Bluetooth via a car Pi): the shed cannot enforce the grid rule once it has lost contact with the car Pi, so the car Pi enforces one thing itself: if the shed falls silent for 15 minutes during a charging session (Wi-Fi down, Pi dead, power cut at the shed), it stops the car. Every command carries the arm/disarm along, plus a heartbeat at least every 5 minutes while a session runs. Install it once from Settings > Pair a car; see BLUETOOTH.md.
- Notifications: an ntfy topic URL under Settings > Notifications gets a push for a hard stop, a car that left, a meter that disagrees with the inverter, an inverter that stops answering (and when it answers again), a serious inverter fault code, a charger that stopped in the middle of a session, and a dead-man stop.
- Two cars, one outlet: enter the second car's VIN, a name and a color under Settings > Car connection, and pair the car Pi's key with it too (Bluetooth panel, pick the second car). Whichever car is on the plug is charged under the same settings; move the plug and the Pi finds the other car by itself. It asks the other car when the car it knew says it is unplugged or has left, is on another circuit, or when the inverter carries a car-sized load that no session of the Pi's explains (the other car started charging on its own). A sleeping car is woken for that only by Check car, or at most hourly while the policy would charge it. After moving the plug from a car that is full and asleep to one that does not start by itself, press Check car. The Live tab draws the car on the plug in its own color and the other one parked beside it, and the sessions table gets a Car column.
- Fast charge: the Fast charge button on the Live tab charges at the most the car's plug allows (32 A on a 50 A circuit, 12 A on the shed outlet). The picker next to it says how far it may go: "until full, grid if needed" is the classic fast charge, which ends by itself when the car is full or unplugged; "from the shed until its battery is at N %" dumps the shed battery into the car at full amps, with the no-grid rule and the hard floor still in force, and ends with one stop when the shed battery is down to N % (then the solar rules are back; the headline shows the floor and the battery's current level). Stop fast charge ends either kind (one stop). It also ends a pause; pausing ends it. The charger loop wakes within a second when a button is pressed, and the button reads "Starting…" or "Pausing…" until the charger has acted; a fast charge on a sleeping car still needs the wake (10-30 s) before the car can say what its plug allows.
- Excess sun only: the button on the Live tab switches between the battery policy chosen in Settings and "only the sun's surplus goes to the car" (see "Excess sun only" above). It is saved at once and the charger follows within a second.
- Pause before plugging the car into any other outlet if you want the Pi to keep its hands off entirely: pick "for 1 hour", "for 3 hours", "until tomorrow 7:00" or "until I resume" next to the Pause button on the Live tab (or `./disable.sh`, or a file named `DISABLED`). The Pi sends one stop, then leaves the car alone (a charge you start by hand while paused is not taken over), and shows a banner on every tab until it resumes by itself or you press Resume.
- The Live tab says in one sentence what the charger is doing and since when ("Charging at 7 A", "Waiting for sun: 310 W surplus, needs 650 W", "Holding off: inverter is using the grid", "Car full"), with the raw decision under "details". A red banner on every tab says when the inverter is quiet, the charger is not running or the Pi at the car is unreachable. A "Today" card gives the day's sun, car, battery and grid numbers with yesterday for comparison.
- Solar forecast: once an hour the reader asks forecast.solar (free, no account) for the expected watts and kWh for today and tomorrow, for the panels, tilt and direction in Settings › Solar array. It shows on the Today card, as a dotted line on the day chart, and as a "Forecast" column in the Days table, so over time you can see how the forecast compared with what the sun did. It sends the shed's coordinates and array size to forecast.solar; turn it off in Settings › Site and hardware if you'd rather not.
- Day zoom: on the Stats tab, tap any bar in the per-day chart to see that day's curve (sun, load, car, battery %, forecast), with ‹ › arrows to step through days and "today" to come back.
- Updates: `./update.sh` from your computer. Pi tab › "Download backup" for the files a new card needs. What is installed shows in the footer of every tab as "build 143 (302ea18) 2026-10-13 06:40": the build number is the commit count, then the commit and its date, written by `update.sh`.
- History: the Stats tab. Pick 7 days, 30 days, 3 months, a year or everything and it shows totals (PV per input, car, car-from-battery, grid, sun hours, peak, best day), a per-day or per-month bar chart, today's watts through the day, the hours the car was not charging and why, the charging sessions (length, max amps, kWh, from battery, policy, car SOC, why it ended), a table with each day's PV1, PV2, peak, sun hours, car, grid, lowest SOC, lowest voltage, max temperature and hours without data, and the latest events. Buttons download CSV for a spreadsheet: one row per day, the raw 5-minute rows, all sessions, all events. A text version of the last 7 days: `.venv/bin/python charger.py --report`.
- Both PV inputs: the SRNE registers report PV1 and PV2 separately, so the Live tab shows both without any setting. (With the PI30 protocol the reader asks for the second MPPT with `QPIGS2`, Settings → Solar array; blank it if that inverter has one input.) Panel count, watts, tilt and direction per input live in the same section so the "% of rated" figure and the long-term numbers mean something.
- Inverter protocol: Settings → Inverter. `srne` is for SRNE inverters such as the Sungold SPH (USB-B port, 9600 baud, Modbus address from the inverter's menu item 30, normally 1). `pi30` is for Voltronic-style inverters. The USB-B port is shared with the inverter's Wi-Fi dongle socket and RS485 port: use one of them, not two, or the two masters talk over each other and nothing answers.
- Logs: the Logs tab (charger decisions and the system journal), or `journalctl -u solar-tesla -u sungold-monitor -f`.
- The Pi itself: the Pi tab shows addresses, Wi-Fi signal, temperature and service health, and can join a Wi-Fi network, restart the services, reboot or shut down. If the Pi loses its Wi-Fi for 8 minutes it starts a fallback hotspot `shed-pi` (see `RASPBERRY_PI.md`).

## A meter on the car circuit (optional)

The inverter reports the whole shed's load, so without a meter the Pi infers the car's share from the amps it asked for and from how the load moves. A watt meter on the car's own circuit replaces the inference with a measurement. Supported: the Peacefair **PZEM-016** (Modbus RTU over RS485, with a 100 A split-core CT) on any USB RS485 adapter (FTDI chips work out of the box on Raspberry Pi OS).

Wiring, with the shed subpanel off:

1. Screw block (label on the back, top to bottom): **1, 2** the CT leads, **3 L** the car circuit's hot (the wire the CT clamps), **4 N** its neutral. L/N power the measuring side and must be on the car circuit, after its breaker. It draws under a watt.
2. The CT clamp closes around that circuit's **hot conductor only** (one wire, not the cable); the arrow on the clamp does not matter for watts.
3. RS485 port (**GND, A, B, 5V**): A and B to the adapter's **A+** and **B-** (T/R+ and T/R- on the DSD TECH SH-U11; a twisted pair, swap them if the meter does not answer). The port is isolated from the mains and its transceiver takes 5 V from outside: 5V and GND to the Pi's header (pin 2 and pin 6) or to the adapter's 5V/GND if it has them. The adapter goes into a USB port on the Pi.
4. Subpanel on. In Settings → Car circuit meter pick **PZEM-016**, leave the port on auto (auto finds an FTDI adapter; any other kind has to be picked by its port; the inverter's own converter keeps its port) and the address on 1. The Load card on the Live tab shows "Car outlet 0 W · 120 V" within seconds, and the car's real watts once it charges. Check that the meter's watts match the car's amps × volts; a meter that reads 0 W while the car charges from the shed has an open or misplaced clamp, and the Pi says so in an event ("check the CT clamp").

A 240 V car circuit across both hots (such as a NEMA 14-30) has no neutral current to measure in one place: put the CT on one hot, wire L and N to that hot and neutral, and set "Car load" to 2 in Settings → Car circuit meter. The meter then sees half the car's power and the Pi doubles its volts, watts and kWh.

What changes with the meter: the car's draw used in the surplus is measured; "is the car on the shed outlet" is answered by the meter (the amp-step check is not used); a car-sized draw on the outlet, not the inverter's load, is what makes the Pi ask the car; and the history's `car_wh` is measured (the `car_meter_wh` and `car_meter_secs` columns show how much of each row was). Everything falls back to the old inference whenever the meter reading is more than 30 s old, so an unplugged adapter degrades, never stops, the charger. The inverter data is still what the grid rule runs on; the meter never replaces it.

From a shell on the Pi, with the reader stopped (`sudo systemctl stop sungold-monitor`, it holds the port): `.venv/bin/python meter.py` prints one reading, `--watch` keeps reading, `--set-address N` gives the meter another Modbus address, `--reset-energy` zeroes its own kWh counter.

## Files

| File | What | Where |
|---|---|---|
| `config.example.json` | Template for `config.json`, the only copy in git. `install.sh` copies it when `config.json` is missing | repo |
| `config.json` | Hardware, safety limits, Tesla backend and token (mode 600), editable in Settings. Ignored by git, so a checkout never carries your token or VIN. Every save keeps the previous copy as `config.json.bak`, which is used if a power cut leaves `config.json` unreadable | app folder |
| `settings.json` | Dashboard settings | app folder, written on Save |
| `auth.json` | Salted hash of the dashboard password (mode 600) | app folder |
| `hotspot.txt` | Password of the fallback hotspot (mode 600) | app folder |
| `certs/` | The Pi's own certificate authority (`ca.*`, kept across updates, trusted once per phone) and the dashboard certificate it signs (re-issued when the Pi's name or addresses change) | app folder |
| `zero/` | Car Pi card tools and keys: `ble_ssh_key` (shed Pi → car Pi SSH), `private.pem`/`public.pem` (the car key: made on your computer, used on the car Pi, never on the shed Pi), the `tesla-control` binary, `deadman.sh` | your computer; the shed Pi gets `ble_ssh_key`, `deadman.sh` and its own `known_hosts` |
| `history.db` | Long-term history: one row per 5 minutes, an events table and the daily solar forecasts (SQLite); `history.db.bak` is a daily copy | app folder, kept across updates |
| `forecast.json` | The latest forecast.solar answer, so the dashboard has it right after a reboot | app folder |
| `controller_state.json` | Whether we started the car, so a restart doesn't lose track | app folder, written on change |
| `live_watts.json`, `sungold_state.json`, `status.json`, `car_meter.json`, `charger.log`, `zero_ip` | Live data | `/run/solar` (RAM, spares the SD card) |

Anything local can feed the charger instead of the USB reader by writing `live_watts.json` (see `live_watts.example.json`; rewrite the file every few seconds, its modification time is its age, or add a `time_epoch`). Solar Assistant MQTT also works: set `source.mode` to `solar_assistant` by hand in `config.json` (it is not on the Settings tab). Both paths feed the charger's decisions only: the Live tab, the history and the top-off estimate come from the USB reader, and neither path was tested on the reference build.

## Helper scripts

| Script | What it does |
|---|---|
| `setup.sh` | Guided setup on the Pi: asks for the inverter, location, panels, battery bank and car circuit, saves `config.json`, runs `install.sh` |
| `install.sh` | Installs or updates everything on the Pi; asks nothing |
| `update.sh` | From your computer: copies the code to the Pi and restarts the services, keeping the Pi's settings and history |
| `prepare_card.sh`, `firstboot.sh` | A freshly imaged SD card that installs itself on first boot |
| `zero/prepare_zero_card.sh` | The same for the car Pi (`BLUETOOTH.md`) |
| `clone_card.sh` | Copies a running Pi onto a new SD card in a USB reader |
| `slim_pi.sh` | Strips a desktop Raspberry Pi OS install down to what the charger needs |
| `wired_only.sh` | Moves the Pi from Wi-Fi to Ethernet at the same fixed address (`--undo` goes back) |
| `auto_updates.sh`, `net_watchdog.sh` | Set up by `install.sh`: nightly security updates, and the Wi-Fi watchdog with its fallback hotspot |
| `enable.sh`, `disable.sh` | Resume and pause solar charging from a shell |

## What this will not do

- Fill a Tesla quickly. The 2.4 kW reference array makes about 8–11 kWh on a clear summer day and a fraction of that in December. At 120 V the car also spends a fixed few hundred watts running its own electronics, more in the cold.
- Protect you if the car is plugged into a utility outlet.

## Tests

No hardware needed; each file runs against a throwaway database and a pretend car:

```bash
for t in tests/test_*.py; do python3 "$t" || break; done    # or: python3 -m pytest tests/
```

| File | What it checks |
|---|---|
| `test_history.py` | the history recorder, the day and session queries, the config snapshot's secret scrubbing, the SRNE temperature and settings parsing, the forecast and day zoom |
| `test_bonus.py` | the bonus tier, the Pi-held car limit, the sun's height |
| `test_circuit.py`, `test_amp_steps.py` | a car on another circuit is left alone; the amp-step check |
| `test_two_cars.py` | two cars on one outlet |
| `test_meter.py` | the car-circuit meter: its Modbus frames and what the charger does with its reading |
| `test_fast.py`, `test_dashboard_fast.py` | fast charge, and its button end to end through the dashboard |
| `test_excess.py` | excess sun only: the surplus rule, the lending band and its payback check, spaced-out trial starts, the full-battery wait, the Live tab's button |
| `test_passive.py` | the full-battery trial start, the grid rule during a slow car query, the car Pi link, the dead-man heartbeat, riding out a cloud |
| `test_topoff.py` | the battery top-off estimate (learning, self-correction) and the inverter battery checks |
| `test_addons.py` | add-on tabs: the pass-through behind the login |
| `test_find_port.py` | port auto: the inverter's adapter against the meter's |
| `test_review.py` | fixes from a code review: the grid rule first, config fallback, pause handling |

## License

Copyright (C) 2026 The solar_tesla_charger authors.

This program is free software; you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation; either version 2 of the License, or (at your option) any later version.

This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. It switches a car charger on mains wiring: check your own installation, and use it at your own risk. See [`LICENSE`](LICENSE) for the full text.

`tesla-control` is Tesla's own program (Apache-2.0, from [teslamotors/vehicle-command](https://github.com/teslamotors/vehicle-command)); you build it yourself and it is not part of this repository.
