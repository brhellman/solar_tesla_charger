"""Checks for "excess sun only": the Live tab's switch that sends just the sun's surplus to the car,
over whichever battery mode is chosen, and the dashboard's /api/excess behind the button.

Run from the app folder:  python3 tests/test_excess.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bonus import CONFIG, IDLE, NOON, OTHER, WPA, charger, plant, settings, state  # noqa: E402
from test_circuit import controller  # noqa: E402

LEAST = 5 * WPA  # the car's smallest draw: min_amps on the test circuit
BUSY = {"car_soc": 50, "car_ready": True, "car_note": "charging, 50% of 70%", "last_start_stop": NOON - 3600, "last_amp_change": NOON - 3600}


def sun(surplus: float, car_amps: int = 0, soc: float = 80) -> charger.Plant:
    """Panels that make `surplus` watts more than the shed itself uses; the battery is not full, so it shows."""
    return plant(car_amps, None, soc=soc, pv=IDLE + OTHER + surplus)


def user(**over) -> dict:
    """The battery policy the switch sits on top of: reserve, with a battery that may give the car everything.
    No lending band unless a test asks for one."""
    return settings(**{"battery_mode": "reserve", "battery_min_soc": 40, "battery_stop_soc": 20, "battery_assist_watts": 6000,
                       "bonus_assist_watts": 3000, "excess_only": True, "excess_lend_percent": 0,
                       "excess_full_minutes": 0, **over})


def test_the_switch_is_a_setting_of_its_own() -> None:
    assert settings()["excess_only"] is False and settings(excess_only=1)["excess_only"] is True
    off, on = user(excess_only=False), user()
    st = state()
    assert charger.policy_settings(off, st, CONFIG) is off and charger.mode_name(off) == "reserve"
    eff = charger.policy_settings(on, st, CONFIG)
    assert eff["battery_mode"] == "sun_only" and eff["battery_assist_watts"] == 0 and eff["bonus_assist_watts"] == 0, eff
    assert eff["start_watts"] == max(on["start_watts"], LEAST) and eff["keep_watts"] == max(on["keep_watts"], 0.9 * LEAST), eff
    # The saved settings are untouched (switching off brings the old policy back), and twice is the same as once.
    assert on["battery_mode"] == "reserve" and on["battery_assist_watts"] == 6000
    assert charger.policy_settings(eff, st, CONFIG) == eff and charger.mode_name(eff) == "excess_only"
    # The smallest draw follows the circuit: 5 A at 240 V is 1200 W.
    big = CONFIG | {"tesla": {**CONFIG["tesla"], "charge_voltage": 240}}
    eff = charger.policy_settings(on, st, big)
    assert eff["start_watts"] == 1200 and eff["keep_watts"] == 1080, eff
    print("test_the_switch_is_a_setting_of_its_own: ok")


def test_the_battery_does_not_run_the_car() -> None:
    """Reserve with a big assist charges at night from a full battery. With the switch on it does not."""
    real = charger.forecast.expected_watts
    charger.forecast.expected_watts = lambda now=None: 0.0
    try:
        night = plant(0, -160, soc=100, pv=0)
        st = state(car_soc=50, car_ready=True, car_note="stopped, 50% of 70%")
        d = charger.decide(night, st, CONFIG, user(excess_only=False), deque(), NOON)
        assert d.action == "start" and d.amps == 12, d
        d = charger.decide(night, st, CONFIG, user(), deque(), NOON)
        assert d.action == "hold" and d.tag == "low", d
        # Switched on in the middle of such a session: the sun is down, so no grace, one stop.
        st = state(charging=True, amps=12, **BUSY)
        d = charger.decide(plant(12, -1600, soc=90, pv=0), st, CONFIG, user(), deque(), NOON)
        assert d.action == "stop" and d.tag == "stop", d
    finally:
        charger.forecast.expected_watts = real
    print("test_the_battery_does_not_run_the_car: ok")


def test_a_battery_full_for_a_while_tries_the_car() -> None:
    """2026-12-12 11:50: battery at 100 %, the panels throttled to the shed's own 86 W, the forecast 419 W:
    no try, and the car took 1.5 kW minutes later. Full for excess_full_minutes, the car is tried at the
    minimum amps whatever the forecast says; the back-off after a try that found no sun still holds."""
    real = charger.forecast.expected_watts
    try:
        charger.forecast.expected_watts = lambda now=None: 419.0
        cfg = user(battery_min_soc=100, excess_full_minutes=10)
        st = state(car_soc=50, car_ready=True, car_note="stopped, 50% of 70%")
        full = plant(0, 0, soc=100, pv=IDLE + OTHER)
        d = charger.decide(full, st, CONFIG, cfg, deque(), NOON)
        assert d.action == "hold" and "battery full 0 of 10 min" in d.reason, d
        d = charger.decide(full, st, CONFIG, cfg, deque(), NOON + 300)
        assert d.action == "hold" and "battery full 5 of 10 min" in d.reason, d
        # A dip below full starts the count again.
        charger.decide(plant(0, 0, soc=97, pv=IDLE + OTHER), st, CONFIG, cfg, deque(), NOON + 400)
        d = charger.decide(full, st, CONFIG, cfg, deque(), NOON + 600)
        assert d.action == "hold" and "battery full 0 of 10 min" in d.reason, d
        d = charger.decide(full, st, CONFIG, cfg, deque(), NOON + 1200)
        assert d.action == "start" and d.amps == 5 and "full battery hides the sun" in d.reason, d
        # The try found no sun and was stopped: the next waits as before, full or not.
        st.last_low_stop = NOON + 1200
        d = charger.decide(full, st, CONFIG, cfg, deque(), NOON + 1800)
        assert d.action == "hold" and "next one in" in d.reason, d
        # Not at night: a battery full from the grid before sunrise is not sun.
        charger.forecast.expected_watts = lambda now=None: 0.0
        st = state(car_soc=50, car_ready=True, car_note="stopped, 50% of 70%", full_since=NOON - 3600)
        d = charger.decide(plant(0, 0, soc=100, pv=0), st, CONFIG, cfg, deque(), NOON)
        assert d.action != "start" and not st.full_since, d
    finally:
        charger.forecast.expected_watts = real
    print("test_a_battery_full_for_a_while_tries_the_car: ok")


def test_the_amps_follow_the_surplus() -> None:
    st = state(car_soc=50, car_ready=True, car_note="stopped, 50% of 70%")
    # 1000 W to spare: 8 A at 120 V, where reserve with its assist would take all 12.
    d = charger.decide(sun(1000), st, CONFIG, user(), deque(), NOON)
    assert d.action == "start" and d.amps == 8, d
    assert charger.decide(sun(1000), st, CONFIG, user(excess_only=False), deque(), NOON).amps == 12
    # Less than the car's smallest draw: nothing, and the page is told what a start needs.
    d = charger.decide(sun(LEAST - 20), st, CONFIG, user(), deque(), NOON)
    assert d.action == "hold" and d.tag == "low", d
    # The surplus shrinks while charging: the amps come down with it, and never go below the minimum.
    st = state(charging=True, amps=8, **BUSY)
    d = charger.decide(sun(730, 8), st, CONFIG, user(), deque(), NOON)
    assert d.action == "set" and d.amps == 6, d
    # The shed battery's own floors still hold: below the start level the sun refills it first.
    st = state(car_soc=50, car_ready=True, car_note="stopped, 50% of 70%")
    d = charger.decide(sun(1000, soc=35), st, CONFIG, user(), deque(), NOON)
    assert d.action == "hold" and d.tag == "floor", d
    # ... in drain mode too, which has no floor of its own.
    d = charger.decide(sun(1000, soc=35), st, CONFIG, user(battery_mode="drain"), deque(), NOON)
    assert d.action == "hold" and d.tag == "floor", d
    print("test_the_amps_follow_the_surplus: ok")


def test_a_session_ends_when_the_sun_no_longer_covers_the_car() -> None:
    cfg = user(low_sun_grace_seconds=300, smooth_seconds=60, start_stop_cooldown_seconds=300)
    # A little short of the smallest draw is held (the dead band against stop-start), ...
    st = state(charging=True, amps=5, **BUSY)
    d = charger.decide(sun(0.92 * LEAST, 5), st, CONFIG, cfg, deque(), NOON)
    assert d.action == "hold" and d.tag == "hold5", d
    # ... more than that is a cloud: ridden out for the grace, then one stop. Reserve would carry on.
    weak = sun(0.7 * LEAST, 5)
    d = charger.decide(weak, st, CONFIG, cfg, deque(), NOON)
    assert d.action == "hold" and d.tag == "dip" and not st.last_low_stop, d
    d = charger.decide(weak, st, CONFIG, cfg, deque(), NOON + 301)
    assert d.action == "stop" and d.tag == "stop" and st.last_low_stop == NOON + 301, d
    st = state(charging=True, amps=5, **BUSY)
    d = charger.decide(weak, st, CONFIG, user(excess_only=False), deque(), NOON + 301)
    assert d.action != "stop" and d.tag != "dip", d
    # A full battery throttles the panels to the load, so the surplus reads as just the car's draw.
    # That is not low sun: the session goes on, and probes upward.
    st = state(charging=True, amps=5, **BUSY)
    d = charger.decide(plant(5, 0, soc=100), st, CONFIG, cfg, deque(), NOON)
    assert d.action == "set" and d.amps == 6 and "probe" in d.reason, d
    # The bonus tier keeps to the surplus as well: its battery assist is off.
    st = state(charging=True, amps=5, bonus=True, **BUSY)
    _, assist, ok, why = charger.budget(plant(5, 0, soc=100), st, CONFIG, charger.policy_settings(cfg, st, CONFIG), NOON)
    assert ok and assist == 0, why
    print("test_a_session_ends_when_the_sun_no_longer_covers_the_car: ok")


def test_a_trial_start_is_not_repeated_all_afternoon() -> None:
    """Full battery, panels throttled: the surplus cannot be seen, so the car is tried at the minimum amps.
    With the switch on that try is skipped when the forecast cannot carry the car, and after one that
    ended for lack of sun the next waits a while."""
    real = charger.forecast.expected_watts
    try:
        cfg = user(battery_min_soc=100)
        st = state(car_soc=50, car_ready=True, car_note="stopped, 50% of 70%")
        full = plant(0, 0, soc=100)
        d = charger.decide(full, st, CONFIG, cfg, deque(), NOON)  # forecast 1500 W, set in test_bonus
        assert d.action == "start" and d.amps == 5 and "full battery hides the sun" in d.reason, d
        charger.forecast.expected_watts = lambda now=None: LEAST - 100.0
        d = charger.decide(full, st, CONFIG, cfg, deque(), NOON)
        assert d.action == "hold" and d.tag == "low" and "no trial start: forecast" in d.reason, d
        # A start level of 100 is met at 99: the panels are throttled from there. Not at 98, and not with the switch off.
        charger.forecast.expected_watts = lambda now=None: 1500.0
        assert charger.decide(plant(0, 0, soc=99), st, CONFIG, cfg, deque(), NOON).action == "start"
        assert charger.decide(plant(0, 0, soc=98), st, CONFIG, cfg, deque(), NOON).tag == "floor"
        assert charger.decide(plant(0, -200, soc=99, pv=0), st, CONFIG, user(battery_min_soc=100, excess_only=False), deque(), NOON).tag == "floor"
        charger.forecast.expected_watts = lambda now=None: LEAST - 100.0
        # Without the switch the try goes ahead as before.
        d = charger.decide(full, st, CONFIG, settings(battery_mode="sun_only", bonus_enabled=False), deque(), NOON)
        assert d.action == "start", d
        charger.forecast.expected_watts = lambda now=None: 1500.0
        st.last_low_stop = NOON
        d = charger.decide(full, st, CONFIG, cfg, deque(), NOON + 600)
        assert d.action == "hold" and "next one in 5 min" in d.reason, d
        d = charger.decide(full, st, CONFIG, cfg, deque(), NOON + charger.EXCESS_TRIAL_RETRY_SECONDS + 1)
        assert d.action == "start", d
        # Tries that keep ending within minutes are spaced out: 15 min, 30 min, an hour, two at most.
        st2 = state(charging=True, amps=5, last_start_stop=NOON, last_amp_change=NOON, car_soc=50, car_ready=True, car_note="charging, 50% of 70%")
        low = plant(5, -400, soc=100, pv=IDLE + OTHER + 200)
        waits = []
        for start in (NOON, NOON + 3600, NOON + 7200, NOON + 10800, NOON + 14400, NOON + 18000):
            st2.charging, st2.amps, st2.last_start_stop, st2.low_since = True, 5, start, 0.0
            charger.decide(low, st2, CONFIG, cfg, deque(), start + 10)
            d = charger.decide(low, st2, CONFIG, cfg, deque(), start + 311)
            assert d.action == "stop" and d.tag == "stop", d
            charger.decide(low, st2, CONFIG, cfg, deque(), start + 321)  # the stop command retried: not counted twice
            st2.charging, st2.amps, st2.last_start_stop = False, 0, start + 321
            d = charger.decide(full, st2, CONFIG, cfg, deque(), start + 400)
            waits.append(int(d.reason.split("next one in ")[1].split(" min")[0]))
        assert waits == [14, 29, 59, 119, 119, 119], waits
        # A surplus that can be seen needs no trial and no wait.
        d = charger.decide(sun(1000, soc=100), st, CONFIG, cfg, deque(), NOON + 600)
        assert d.action == "start" and d.amps == 8, d
    finally:
        charger.forecast.expected_watts = real
    print("test_a_trial_start_is_not_repeated_all_afternoon: ok")


def test_a_full_battery_lends_and_the_sun_pays_it_back() -> None:
    """With a lending band a full battery makes up what weak sun lacks to the car's smallest draw, down to
    100 - band; then one stop, and the next round waits for a full battery again."""
    real = (charger.forecast.expected_watts, charger.forecast.surplus_wh)
    try:
        assert settings()["excess_lend_percent"] == 5  # the default band
        cfg = user(excess_lend_percent=5)
        idle = state(car_soc=50, car_ready=True, car_note="stopped, 50% of 70%")
        # Full and throttled: the car is tried at the minimum, although the forecast is below its smallest draw.
        charger.forecast.expected_watts = lambda now=None: LEAST - 100.0
        d = charger.decide(plant(0, 0, soc=100), idle, CONFIG, cfg, deque(), NOON)
        assert d.action == "start" and d.amps == 5, d
        # 300 W of sun to spare, the car draws 600: the battery gives the other 300 and the session holds.
        st = state(charging=True, amps=5, **BUSY)
        weak = sun(300, 5, soc=98)
        _, assist, ok, why = charger.budget(weak, st, CONFIG, charger.policy_settings(cfg, st, CONFIG), NOON)
        assert ok and assist == LEAST - 300 and "lending to 95%" in why, (assist, why)
        d = charger.decide(weak, st, CONFIG, cfg, deque(), NOON)
        assert d.action == "hold" and d.tag == "hold5" and st.low_since == NOON, d
        # The shed takes more than the panels make: still held, the band is the limit, not the watts.
        d = charger.decide(plant(5, -900, soc=97, pv=100), st, CONFIG, cfg, deque(), NOON + 600)
        assert d.action == "hold" and d.tag == "hold5", d
        # More sun than the smallest draw: the amps follow it and the battery gives nothing.
        d = charger.decide(sun(1000, 5, soc=98), state(charging=True, amps=5, **BUSY), CONFIG, cfg, deque(), NOON)
        assert d.action == "set" and d.amps == 8 and "assist 0 W" in d.reason, d
        # The band is used up: one stop at once, no further grace on the battery.
        d = charger.decide(sun(300, 5, soc=95), st, CONFIG, cfg, deque(), NOON + 1800)
        assert d.action == "stop" and d.tag == "stop" and "lending ended at 95%" in d.reason and st.last_low_stop == NOON + 1800, d
        # Inside the band but stopped: no start on weak sun. The next round begins from a full battery.
        d = charger.decide(sun(300, soc=97), idle, CONFIG, cfg, deque(), NOON)
        assert d.action == "hold" and d.tag == "low", d
        # Not while the forecast leaves too little spare sun today to pay it back (bank 10.24 kWh: 512 Wh lent, 768 Wh wanted).
        charger.forecast.surplus_wh = lambda base, now=None: 700.0
        d = charger.decide(plant(0, 0, soc=100), idle, CONFIG, cfg, deque(), NOON)
        assert d.action == "hold" and d.tag == "low" and "too little to pay back the 512 Wh" in d.reason, d
        charger.forecast.surplus_wh = lambda base, now=None: 800.0
        assert charger.decide(plant(0, 0, soc=100), idle, CONFIG, cfg, deque(), NOON).action == "start"
        # No forecast at all: the sun's height says it is day, and the battery lends.
        charger.forecast.surplus_wh = lambda base, now=None: None
        charger.forecast.expected_watts = lambda now=None: None
        with_site = CONFIG | {"site": {**CONFIG["site"], "latitude": 40.0, "longitude": -75.0}}
        assert charger.decide(plant(0, 0, soc=100), idle, with_site, cfg, deque(), NOON).action == "start"
        # Never at night.
        charger.forecast.expected_watts = lambda now=None: 0.0
        d = charger.decide(plant(5, -700, soc=98, pv=0), state(charging=True, amps=5, **BUSY), CONFIG, cfg, deque(), NOON)
        assert d.action == "stop", d
        # The forecast's spare sun: 1000 W expected until midnight, 400 W of it the shed's own, 12 hours left.
        charger.forecast.surplus_wh = real[1]
        charger.forecast.expected_watts = lambda now=None: 1000.0
        assert abs(charger.forecast.surplus_wh(400, NOON) - 7200) < 1, charger.forecast.surplus_wh(400, NOON)
        charger.forecast.expected_watts = lambda now=None: None
        assert charger.forecast.surplus_wh(400, NOON) is None
    finally:
        charger.forecast.expected_watts, charger.forecast.surplus_wh = real
    print("test_a_full_battery_lends_and_the_sun_pays_it_back: ok")


def test_the_bonus_tier_lends_too() -> None:
    """Car at its normal limit, shed battery full, forecast below the car's smallest draw: with a lending
    band the bonus still arms (weak sun is what the band is for) unless the sun cannot pay it back; without
    one it waits for a forecast that carries the car."""
    real = (charger.forecast.expected_watts, charger.forecast.surplus_wh)
    try:
        charger.forecast.expected_watts = lambda now=None: LEAST - 50.0
        full = plant(0, 0, soc=100)

        def armed(cfg: dict) -> bool:
            nonlocal full
            c = controller(car_soc=70, car_limit=70, car_ready=False, car_note="complete, 70% of 70%")
            d = c.update_bonus(NOON, full, charger.policy_settings(cfg, c.state, c.config))
            return d is not None and d.action == "limit" and d.limit == cfg["bonus_car_limit"]

        assert armed(user(battery_min_soc=100, excess_lend_percent=5))
        full = plant(0, 0, soc=99)  # "starts when the shed battery reaches 100" is met at 99 as well
        assert armed(user(battery_min_soc=100, excess_lend_percent=5))
        full = plant(0, 0, soc=98)
        assert not armed(user(battery_min_soc=100, excess_lend_percent=5))
        full = plant(0, 0, soc=100)
        assert not armed(user(battery_min_soc=100, excess_lend_percent=0))
        charger.forecast.surplus_wh = lambda base, now=None: 100.0
        assert not armed(user(battery_min_soc=100, excess_lend_percent=5))
        # In the bonus tier the band lends as well, and the bonus floor still ends the bonus.
        charger.forecast.surplus_wh = real[1]
        cfg = user(battery_min_soc=100, excess_lend_percent=5)
        st = state(charging=True, amps=5, bonus=True, **{**BUSY, "car_soc": 72, "car_note": "charging, 72% of 80%"})
        d = charger.decide(sun(300, 5, soc=97), st, CONFIG, cfg, deque(), NOON)
        assert d.action == "hold" and d.tag == "hold5" and "bonus" in d.reason and "lending to 95%" in d.reason, d
    finally:
        charger.forecast.expected_watts, charger.forecast.surplus_wh = real
    print("test_the_bonus_tier_lends_too: ok")


def test_the_loop_reports_it() -> None:
    """A whole loop with the switch on: the page gets the policy's name and the watts in force, and the
    saved settings stay the user's own."""
    c = controller(car_soc=50, car_note="stopped, 50% of 70%")
    saved = user()
    real = charger.load_settings
    charger.load_settings = lambda config: saved
    try:
        c.last_plant = sun(300)
        c.refresh_car = lambda now: None
        c.run_once()
        status = charger.load_json(charger.STATUS_PATH)
        assert status["excess_only"] is True and status["battery_mode"] == "excess_only" and status["tag"] == "low", status
        assert status["start_watts"] == max(saved["start_watts"], LEAST) and status["keep_watts"] == 0.9 * LEAST, status
        assert "excess sun only" in status["reason"] and not c.sent and c.settings["battery_mode"] == "reserve", (status, c.sent)
        saved = user(excess_only=False)  # switched off on the Live tab: reserve is back and the battery starts the car
        c.run_once()
        status = charger.load_json(charger.STATUS_PATH)
        assert status["excess_only"] is False and status["battery_mode"] == "reserve" and c.sent == [("start", 12)], (status, c.sent)
    finally:
        charger.load_settings = real
    print("test_the_loop_reports_it: ok")


def test_the_button() -> None:
    """/api/excess flips the one setting and leaves the rest as saved; an older page's Save does not undo it."""
    import common
    import history
    import sungold_monitor as m
    from test_addons import call

    tmp = Path(tempfile.mkdtemp())
    real = (m.SETTINGS_PATH, common.SETTINGS_PATH, history.DB_PATH, m.Handler._authed)
    m.SETTINGS_PATH = common.SETTINGS_PATH = tmp / "settings.json"
    history.DB_PATH = tmp / "history.db"
    m.Handler._authed = lambda self: self.headers.get("Cookie") == "in"
    dash = m.QuietServer(("127.0.0.1", 0), m.Handler)
    threading.Thread(target=dash.serve_forever, daemon=True).start()
    port = dash.server_address[1]

    def post(path: str, body: dict) -> tuple[int, dict]:
        return call(port, path, json.dumps(body).encode())

    try:
        mine = {"battery_mode": "reserve", "battery_assist_watts": 6000, "battery_min_soc": 100, "battery_stop_soc": 41}
        common.SETTINGS_PATH.write_text(json.dumps(mine))
        before = common.markers_signature()
        assert post("/api/excess", {"on": True}) == (200, {"excess_only": True})
        on_disk = json.loads(common.SETTINGS_PATH.read_text())
        assert on_disk["excess_only"] is True and all(on_disk[k] == v for k, v in mine.items()), on_disk
        assert common.markers_signature() != before  # the charger loop wakes for it
        assert "excess sun only switched on" in history.events(1, 5)[0]["detail"]
        # A Settings page loaded before the switch existed saves without the field: it stays on.
        code, saved = post("/api/settings", {**mine, "battery_stop_soc": 30})
        assert code == 200 and saved["excess_only"] is True and saved["battery_stop_soc"] == 30, (code, saved)
        # The Settings checkbox can switch it too, and the button switches it off again.
        assert post("/api/settings", {**mine, "excess_only": False})[1]["excess_only"] is False
        assert post("/api/excess", {"on": True}) == (200, {"excess_only": True})
        assert post("/api/excess", {"on": False}) == (200, {"excess_only": False})
        assert json.loads(common.SETTINGS_PATH.read_text())["battery_mode"] == "reserve"
        # A settings file that does not validate is not overwritten with the defaults.
        common.SETTINGS_PATH.write_text(json.dumps({**mine, "min_amps": 40}))
        code, body = post("/api/excess", {"on": True})
        assert code == 400 and "not usable" in body["error"] and "excess_only" not in common.SETTINGS_PATH.read_text(), (code, body)
    finally:
        m.SETTINGS_PATH, common.SETTINGS_PATH, history.DB_PATH, m.Handler._authed = real
        common.SETTINGS_PROBLEM = ""
        dash.shutdown()
        dash.server_close()
    print("test_the_button: ok")


if __name__ == "__main__":
    test_the_switch_is_a_setting_of_its_own()
    test_the_battery_does_not_run_the_car()
    test_the_amps_follow_the_surplus()
    test_a_session_ends_when_the_sun_no_longer_covers_the_car()
    test_a_trial_start_is_not_repeated_all_afternoon()
    test_a_battery_full_for_a_while_tries_the_car()
    test_a_full_battery_lends_and_the_sun_pays_it_back()
    test_the_bonus_tier_lends_too()
    test_the_loop_reports_it()
    test_the_button()
    print("all excess sun only tests passed")
