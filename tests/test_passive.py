"""Checks for the passive-first behaviour: a full battery that hides the sun, the grid rule between the
steps of a slow car query, the car Pi link told apart from the car, the dead-man heartbeat, and a meter
that spares the car a poll.

Run from the app folder:  python3 tests/test_passive.py
"""

from __future__ import annotations

import subprocess
import sys
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bonus import CONFIG, NOON, charger, plant, settings, state  # noqa: E402
from test_circuit import controller, snap  # noqa: E402


def test_full_battery_starts_a_trial_without_the_bonus() -> None:
    """Battery full, panels throttled to the shed's own draw, bonus off: the forecast says the sun is up,
    so the car is tried at the minimum amps instead of waiting for a surplus that cannot show."""
    real = charger.forecast.expected_watts
    charger.forecast.expected_watts = lambda now=None: 900.0
    try:
        cfg = settings(battery_mode="sun_only", bonus_enabled=False)
        st = state(car_soc=60, car_ready=True, car_note="stopped, 60% of 70%")
        d = charger.decide(plant(0, 0, soc=100), st, CONFIG, cfg, deque(), NOON)
        assert d.action == "start" and d.amps == cfg["min_amps"] and "full battery hides the sun" in d.reason, d
        # sun_only now goes by the forecast too: the battery may steady the car although PV reads low.
        _, assist, ok, why = charger.budget(plant(0, 0, soc=100), st, CONFIG, cfg, NOON)
        assert ok and assist == cfg["battery_assist_watts"], why
        # Not full: the old rule, no trial start on an invisible surplus.
        d = charger.decide(plant(0, 0, soc=90), st, CONFIG, cfg, deque(), NOON)
        assert d.action == "hold" and d.tag == "low", d
        # Full but the sun is really down (no forecast, no PV): nothing.
        charger.forecast.expected_watts = lambda now=None: 0.0
        d = charger.decide(plant(0, 0, soc=100), st, CONFIG, cfg, deque(), NOON)
        assert d.action == "hold" and d.tag == "low", d
    finally:
        charger.forecast.expected_watts = real
    print("test_full_battery_starts_a_trial_without_the_bonus: ok")


def test_hard_stop_goes_out_in_the_middle_of_a_wake() -> None:
    """The grid comes in while the car is being woken: the stop is sent from the checkpoint between the
    wake's polls, the query is abandoned and the loop ends there."""
    c = controller(charging=True, amps=8, car_note="charging, 40% of 70%")
    c.last_plant = plant(8, 0, soc=60)
    asked = []
    c.tesla.wake = lambda: c.tesla.checkpoint()  # what _ble_wake does between its polls
    c.tesla.snapshot = lambda: asked.append(1) or snap(amps=8, volts=118, pilot=12)
    charger.CHECK_CAR_PATH.write_text("")  # Check car: always a wake
    grid = plant(8, 0, soc=60)
    grid.grid_active, grid.inverter_mode = True, "L"
    c.reader.read = lambda: (grid, "")
    stopped = c.refresh_car(NOON)
    assert stopped and c.sent == [("stop", 0)] and not asked and not c.state.charging, (c.sent, asked)
    # A limit command that wakes the car meets the same rule and is simply not sent.
    c2 = controller(charging=True, amps=8, car_note="charging, 40% of 70%")
    c2.reader.read = lambda: (grid, "")
    c2.tesla.apply = lambda d: c2.sent.append((d.action, d.amps)) or (c2.tesla.checkpoint() if d.action == "limit" else "ok")
    result = c2.command(charger.Decision("limit", 5, 0, "test", "bonus", limit=80), NOON)
    assert "safety stop" in result and c2.sent[-1] == ("stop", 0) and not c2.state.charging, (result, c2.sent)
    print("test_hard_stop_goes_out_in_the_middle_of_a_wake: ok")


def test_car_pi_offline_is_told_from_a_silent_car() -> None:
    """ssh exit 255 means the car Pi is unreachable: no 'car away', the note says the link is down, and
    the next answer from the car Pi clears it. There is no separate link test any more."""
    cfg = {**CONFIG, "tesla": {**CONFIG["tesla"], "vin": "5YJ3E1EA7KF000000"},
           "tesla_api": {**CONFIG["tesla_api"], "backend": "ble", "ble": {"ssh_host": "pi@car", "key_file": "/k.pem"}}}
    t = charger.Tesla(cfg)
    real = subprocess.run

    def fake_run(argv, **kw):
        assert argv[0] == "ssh" and "DEADMAN" not in argv[-1] or t.armed is not None
        return subprocess.CompletedProcess(argv, 255, "", "ssh: connect to host car port 22: No route to host\n")

    subprocess.run = fake_run
    try:
        try:
            t.snapshot()
            raise AssertionError("expected CarPiOffline")
        except charger.CarPiOffline as exc:
            assert "No route to host" in str(exc)
        # A dead-man note on stderr is taken off the error text and kept for the controller.
        subprocess.run = lambda argv, **kw: subprocess.CompletedProcess(
            argv, 1, "", "DEADMAN: 2026-10-26T12:10 stopped the car after 15 min of silence from the shed\nError: Couldn't verify success\n")
        t.armed = True
        try:
            t.snapshot()
        except RuntimeError as exc:
            assert "DEADMAN" not in str(exc) and "verify success" in str(exc), exc
        assert t.deadman_fired.startswith("2026-10-26T12:10 stopped the car"), t.deadman_fired
    finally:
        subprocess.run = real
    # In the controller: offline note, then back.
    c = controller()
    c.tesla.snapshot = lambda: (_ for _ in ()).throw(charger.CarPiOffline("No route to host"))
    c.refresh_car(NOON)
    assert c.state.car_note.startswith("zero offline") and not c.state.car_note.startswith("away"), c.state.car_note
    c.tesla.snapshot = lambda: snap("Stopped", 0, 118, 12)
    c.state.last_car_refresh = 0
    c.refresh_car(NOON + 60)
    assert c.state.car_note.startswith("stopped"), c.state.car_note
    print("test_car_pi_offline_is_told_from_a_silent_car: ok")


def test_heartbeat_arms_only_while_a_session_runs() -> None:
    c = controller(charging=False, amps=0)
    c.config = {**c.config, "tesla_api": {**c.config["tesla_api"], "backend": "ble", "ble": {"ssh_host": "pi@car", "key_file": "/k.pem"}}}
    beats = []
    c.tesla.heartbeat = lambda: beats.append(c.tesla.armed)
    c._heartbeat(NOON)
    assert beats == [False]  # first word to the car Pi: disarmed
    c._heartbeat(NOON + 10)
    assert beats == [False]  # nothing to say while idle
    c.state.charging, c.state.amps = True, 7
    c._heartbeat(NOON + 20)
    assert beats == [False, True]  # armed as the session starts
    c.tesla.last_run = NOON + 20
    c._heartbeat(NOON + 200)
    assert beats == [False, True]  # a command went to the car Pi 3 min ago: that counted
    c._heartbeat(NOON + 20 + charger.HEARTBEAT_SECONDS)
    assert beats == [False, True, True]  # quiet for 5 min: a plain heartbeat
    c.state.other_circuit = "236 V"
    c._heartbeat(NOON + 400)
    assert beats == [False, True, True, False]  # not a session of ours any more
    # The car Pi fired while we were away: the session is over and it is on record.
    c.state.charging, c.state.other_circuit = True, ""
    c.tesla.deadman_fired = "2026-10-26T12:10 stopped the car after 15 min of silence from the shed"
    c._heartbeat(NOON + 500)
    assert not c.state.charging and not c.tesla.deadman_fired
    print("test_heartbeat_arms_only_while_a_session_runs: ok")


def test_car_pi_link_is_retested_while_marked_down() -> None:
    """Idle, nothing else goes to the car Pi, so a link marked down is tested on its own every
    ZERO_RETRY_SECONDS, and at once when the dashboard's Retry leaves its marker."""
    marker = charger.CHECK_ZERO_PATH
    charger.CHECK_ZERO_PATH = Path(charger.CHECK_CAR_PATH).parent / "CHECK_ZERO"
    try:
        c = controller(charging=False, amps=0)
        c.config = {**c.config, "tesla_api": {**c.config["tesla_api"], "backend": "ble", "ble": {"ssh_host": "pi@car", "key_file": "/k.pem"}}}
        up = [False]
        beats = []

        def beat():
            beats.append(1)
            if not up[0]:
                raise charger.CarPiOffline("Connection timed out")
        c.tesla.heartbeat = beat
        c._heartbeat(NOON)
        assert c.state.car_note.startswith("zero offline") and len(beats) == 1, c.state.car_note
        c._heartbeat(NOON + 60)
        assert len(beats) == 1  # no retry storm
        up[0] = True
        c._heartbeat(NOON + charger.ZERO_RETRY_SECONDS)
        assert len(beats) == 2 and c.state.car_note == "", c.state.car_note  # back on its own: warning gone
        c._heartbeat(NOON + 2 * charger.ZERO_RETRY_SECONDS)
        assert len(beats) == 2  # link up and idle: quiet again
        # Retry from the dashboard: tested right away, and the marker is used up.
        c.state.car_note, up[0] = "zero offline: Connection timed out", False
        c.state.last_heartbeat = NOON + 1000
        charger.CHECK_ZERO_PATH.write_text("")
        c._heartbeat(NOON + 1001)
        assert len(beats) == 3 and not charger.CHECK_ZERO_PATH.exists()
        up[0] = True
        charger.CHECK_ZERO_PATH.write_text("")
        c._heartbeat(NOON + 1002)
        assert len(beats) == 4 and c.state.car_note == ""
    finally:
        charger.CHECK_ZERO_PATH.unlink(missing_ok=True)
        charger.CHECK_ZERO_PATH = marker
    print("test_car_pi_link_is_retested_while_marked_down: ok")


def test_a_command_lost_on_the_link_is_forgotten_when_the_link_is_back() -> None:
    """A start that fails on the ssh link marks the link down, and its error goes away when the link
    works again, although the idle charger sends no further command (2026-12-03: the link came back at
    06:03 and "Last car command failed: ... No route to host" stood on the dashboard until noon)."""
    c = controller(charging=False, amps=0)
    c.config = {**c.config, "tesla_api": {**c.config["tesla_api"], "backend": "ble", "ble": {"ssh_host": "pi@car", "key_file": "/k.pem"}}}
    up = [False]

    def apply(decision):
        if not up[0]:
            raise charger.CarPiOffline("ssh: connect to host 192.168.1.51 port 22: No route to host")
        return "ok"

    def beat():
        if not up[0]:
            raise charger.CarPiOffline("ssh: connect to host 192.168.1.51 port 22: No route to host")
    c.tesla.apply, c.tesla.heartbeat = apply, beat
    start = charger.Decision("start", 12, 0, "sun", "solar")
    assert "COMMAND FAILED" in c.command(start, NOON)
    assert c.state.last_error and c.state.car_note.startswith("zero offline"), (c.state.last_error, c.state.car_note)
    up[0] = True
    c._heartbeat(NOON + charger.ZERO_RETRY_SECONDS + 1)  # the link test, no command
    assert c.state.last_error == "" and c.state.car_note == "", (c.state.last_error, c.state.car_note)
    # An error the car itself gave is kept: the link working says nothing about it.
    c.tesla.apply = lambda decision: (_ for _ in ()).throw(RuntimeError("tesla-control charging-start: Couldn't verify success"))
    assert "COMMAND FAILED" in c.command(start, NOON + 300)
    c._zero_link(None)
    assert "verify success" in c.state.last_error and not c.state.car_note.startswith("zero offline"), c.state.last_error
    # And a command that goes through clears the link warning as well as the error.
    c.state.car_note = "zero offline: Connection timed out"
    c.tesla.apply = lambda decision: "ok"
    c.command(charger.Decision("start", 12, 0, "sun", "solar", urgent=True), NOON + 600)
    assert c.state.last_error == "" and c.state.car_note == "", (c.state.last_error, c.state.car_note)
    print("test_a_command_lost_on_the_link_is_forgotten_when_the_link_is_back: ok")


def test_meter_notices_a_stop_without_polling() -> None:
    """A fresh meter reading of nothing during a session triggers one question to the car; otherwise a
    charging car is asked every 5 minutes, not every 2."""
    c = controller(charging=True, amps=7, car_note="charging, 40% of 70%")
    p = plant(7, 0, soc=80)
    p.car_meter_watts, p.car_meter_age = 0.0, 2.0
    c.last_plant = p
    c.state.last_car_refresh = NOON
    asked = []
    c.tesla.snapshot = lambda: asked.append(1) or snap("Complete", 0, 118, 12)
    c.refresh_car(NOON + 30)
    assert not asked  # 30 s of nothing: the car may still be ramping
    c.refresh_car(NOON + 100)
    assert asked == [1] and not c.state.charging, (asked, c.state)
    c2 = controller(charging=True, amps=7, car_note="charging, 40% of 70%")
    c2.last_plant = plant(7, 0, soc=80)
    c2.state.last_car_refresh = NOON
    c2.tesla.snapshot = lambda: asked.append(2) or snap(amps=7, volts=118, pilot=12)
    c2.refresh_car(NOON + 200)
    assert asked == [1]
    c2.refresh_car(NOON + charger.CHARGING_REFRESH_SECONDS)
    assert asked == [1, 2]
    print("test_meter_notices_a_stop_without_polling: ok")


def test_watts_per_amp_follows_the_cars_volts() -> None:
    st = state(car_volts=0.0)
    assert charger.watts_per_amp(st, CONFIG) == CONFIG["tesla"]["charge_voltage"] * CONFIG["tesla"]["phases"]
    st.car_volts = 112.0
    assert charger.watts_per_amp(st, CONFIG) == 112.0 * CONFIG["tesla"]["phases"]
    st.car_volts = 236.0  # not the shed's circuit: the configured volts stand
    assert charger.watts_per_amp(st, CONFIG) == CONFIG["tesla"]["charge_voltage"] * CONFIG["tesla"]["phases"]
    print("test_watts_per_amp_follows_the_cars_volts: ok")


def test_car_that_drove_off_mid_session_stops_showing_charging() -> None:
    """The car leaves while charging: Bluetooth says it is away and the shed load drops to the shed's own
    draw. After a minute the session is over. A car that is only out of Bluetooth range keeps its load
    on the shed and keeps counting as charging."""
    c = controller(charging=True, amps=12, car_note="away since 13:06, last 66% of 70%")
    c.state.last_car_refresh = NOON  # no car query due in this test
    c.last_plant = plant(0, 0, soc=70)
    c.refresh_car(NOON)
    assert c.state.charging, "a single low reading is not enough"
    c.refresh_car(NOON + 61)
    assert not c.state.charging and c.state.amps == 0 and not c.sent, (c.state.charging, c.sent)
    c2 = controller(charging=True, amps=12, car_note="away since 13:06, last 66% of 70%")
    c2.state.last_car_refresh = NOON
    c2.last_plant = plant(12, 0, soc=70)
    c2.refresh_car(NOON)
    c2.refresh_car(NOON + 120)
    assert c2.state.charging and c2.state.amps == 12
    print("test_car_that_drove_off_mid_session_stops_showing_charging: ok")


def test_a_cloud_is_ridden_out_before_a_stop() -> None:
    """PV drops to nothing while charging at 12 A: hold for the first minute (the inverter's PV sweep),
    then minimum amps, and stop only once low_sun_grace_seconds have passed. The grid rule stays instant."""
    cfg = settings(battery_mode="sun_only", low_sun_grace_seconds=300, smooth_seconds=60, amp_step_cooldown_seconds=45,
                   start_stop_cooldown_seconds=300)
    st = state(charging=True, amps=12, car_soc=50, car_ready=True, car_note="charging, 50% of 70%",
               last_start_stop=NOON - 3600, last_amp_change=NOON - 3600)
    dark = plant(12, 0, soc=60, pv=5)
    d = charger.decide(dark, st, CONFIG, cfg, deque(), NOON)
    assert d.action == "hold" and d.amps == 12 and d.tag == "dip", d
    d = charger.decide(dark, st, CONFIG, cfg, deque(), NOON + 70)
    assert d.action == "set" and d.amps == cfg["min_amps"] and d.tag == "dip", d
    d = charger.decide(dark, st, CONFIG, cfg, deque(), NOON + 301)
    assert d.action == "stop", d
    # The sun comes back inside the grace: the clock resets.
    st2 = state(charging=True, amps=12, car_soc=50, car_ready=True, car_note="charging, 50% of 70%",
                last_start_stop=NOON - 3600, last_amp_change=NOON - 3600)
    charger.decide(dark, st2, CONFIG, cfg, deque(), NOON)
    charger.decide(plant(12, 0, soc=60, pv=2000), st2, CONFIG, cfg, deque(), NOON + 30)
    d = charger.decide(dark, st2, CONFIG, cfg, deque(), NOON + 301)
    assert d.action == "hold" and d.tag == "dip", d
    # Below the battery's floor (reserve, 32% < 40%) the battery is the shed's: no grace, stop at once.
    low = settings(battery_mode="reserve", battery_min_soc=40, start_stop_cooldown_seconds=300)
    st3 = state(charging=True, amps=12, car_soc=50, car_ready=True, last_start_stop=NOON - 3600, last_amp_change=NOON - 3600)
    d = charger.decide(plant(12, 0, soc=32, pv=5), st3, CONFIG, low, deque(), NOON)
    assert d.action == "stop", d
    # Above the floor one bad PV reading does not cut the amps; a minute of it does.
    st4 = state(charging=True, amps=12, car_soc=50, car_ready=True, last_start_stop=NOON - 3600, last_amp_change=NOON - 3600)
    hist: deque = deque()
    sunny, blip = plant(12, 0, soc=60, pv=2000), plant(12, 0, soc=60, pv=5)
    low = settings(battery_mode="reserve", battery_min_soc=40, battery_assist_watts=1000, smooth_seconds=60)
    charger.decide(sunny, st4, CONFIG, low, hist, NOON)
    d = charger.decide(blip, st4, CONFIG, low, hist, NOON + 10)
    assert d.action == "hold" and d.amps == 12, d
    d = charger.decide(blip, st4, CONFIG, low, hist, NOON + 75)
    assert d.action == "set" and d.amps < 12, d
    # Grid in: stop at once, no grace.
    grid = plant(12, 0, soc=60, pv=5)
    grid.grid_active, grid.inverter_mode = True, "L"
    d = charger.decide(grid, state(charging=True, amps=12, car_ready=True), CONFIG, cfg, deque(), NOON)
    assert d.action == "stop" and d.urgent, d
    print("test_a_cloud_is_ridden_out_before_a_stop: ok")


if __name__ == "__main__":
    test_full_battery_starts_a_trial_without_the_bonus()
    test_hard_stop_goes_out_in_the_middle_of_a_wake()
    test_car_pi_offline_is_told_from_a_silent_car()
    test_heartbeat_arms_only_while_a_session_runs()
    test_car_pi_link_is_retested_while_marked_down()
    test_a_command_lost_on_the_link_is_forgotten_when_the_link_is_back()
    test_meter_notices_a_stop_without_polling()
    test_watts_per_amp_follows_the_cars_volts()
    test_car_that_drove_off_mid_session_stops_showing_charging()
    test_a_cloud_is_ridden_out_before_a_stop()
    print("all passive tests passed")
