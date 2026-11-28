"""Checks for the bonus tier and the Pi-held car limit in charger.py.

Run from the app folder:  python3 tests/test_bonus.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from collections import deque
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
TMP = Path(tempfile.mkdtemp(prefix="solar-bonus-"))
os.environ["SOLAR_RUN_DIR"] = str(TMP / "run")

import forecast  # noqa: E402
import history  # noqa: E402
import charger  # noqa: E402
from common import validate_settings  # noqa: E402

history.DB_PATH = TMP / "history.db"
history.BACKUP_PATH = TMP / "history.db.bak"
history.ENERGY_PATH = TMP / "energy_log.jsonl"
forecast.CACHE_PATH = TMP / "forecast.json"
charger.topoff.MODEL_PATH = TMP / "topoff_model.json"  # none: the configured inverter idle, never a learned one from this machine
forecast.expected_watts = lambda now=None: 1500.0  # a bright day unless a test says otherwise

CONFIG = json.loads((HERE / "config.example.json").read_text())
CONFIG["tesla_api"]["backend"] = "dry_run"
WPA = CONFIG["tesla"]["charge_voltage"] * CONFIG["tesla"]["phases"]
IDLE, OTHER = CONFIG["inverter"]["idle_watts"], CONFIG["inverter"]["shed_other_load_watts"]
NOON = datetime(2026, 6, 1, 12, 0).timestamp()


def settings(**over) -> dict:
    base = {"battery_mode": "reserve", "bonus_enabled": True}
    base.update(over)
    return validate_settings(base, CONFIG)


def plant(car_amps: int = 0, battery_watts: float | None = 0.0, soc: float = 100, pv: float | None = None) -> charger.Plant:
    """A full battery throttles the panels: PV equals what is drawn plus what the battery takes."""
    load = OTHER + car_amps * WPA
    if pv is None:
        pv = IDLE + load + (battery_watts or 0)
    return charger.Plant(pv_watts=pv, battery_soc=soc, battery_volts=53.5, load_watts=load, grid_import_watts=0,
                         grid_active=False, inverter_mode="B", source="test", age_seconds=1, battery_watts=battery_watts)


def state(**over) -> charger.ControllerState:
    st = charger.ControllerState(car_soc=70, car_limit=70, car_soc_time=NOON, car_ready=False, car_note="complete, 70% of 70%")
    for k, v in over.items():
        setattr(st, k, v)
    return st


def decide(st: charger.ControllerState, pl: charger.Plant, cfg: dict, now: float = NOON) -> charger.Decision:
    return charger.decide(pl, st, CONFIG, cfg, deque(), now)


def test_pi_holds_the_normal_limit() -> None:
    cfg = settings()
    # A car left at 80% by yesterday's bonus must not be topped up from the battery this morning.
    st = state(charging=True, amps=7, car_ready=True, car_note="charging, 72% of 80%", car_soc=72, car_limit=80)
    d = decide(st, plant(7, 500, soc=90), cfg)
    assert d.action == "stop" and d.tag == "limit", d
    st = state(car_soc=72, car_ready=True, car_note="stopped, 72% of 80%")
    d = decide(st, plant(0, 500, soc=90), cfg)
    assert d.action == "hold" and d.tag == "car", d
    # Below the limit the normal path runs.
    st = state(car_soc=60, car_ready=True, car_note="stopped, 60% of 70%")
    d = decide(st, plant(0, 900, soc=90), cfg, now=NOON)
    assert d.tag in {"start", "low"}, d


def test_bonus_starts_at_minimum_and_probes_up() -> None:
    cfg = settings()
    # Battery full and floating: the panels only make what the shed draws, so no visible surplus.
    st = state(bonus=True, car_ready=True, car_note="stopped, bonus, 70% of 80%", car_limit=80)
    d = decide(st, plant(0, 20), cfg)
    assert d.action == "start" and d.amps == cfg["min_amps"], d
    # Charging at 5 A, the battery is not being drained, the cooldowns have passed: one more amp.
    st = state(bonus=True, charging=True, amps=5, car_ready=True, car_note="charging, bonus, 71% of 80%", car_limit=80,
               last_amp_change=NOON - 100, last_amp_down=NOON - 1000)
    d = decide(st, plant(5, 20), cfg)
    assert d.action == "set" and d.amps == 6 and "probe" in d.reason, d
    # Right after a step down, no probe.
    st.last_amp_down = NOON - 60
    d = decide(st, plant(5, 20), cfg)
    assert d.action == "hold", d
    # Without a battery power reading there is nothing to probe with.
    st.last_amp_down = NOON - 1000
    d = decide(st, plant(5, None), cfg)
    assert d.action == "hold", d
    # At the amp ceiling, no probe.
    st.amps = cfg["max_amps"]
    d = decide(st, plant(cfg["max_amps"], 20), cfg)
    assert d.action == "hold", d


def test_bonus_steps_down_when_the_battery_drains() -> None:
    cfg = settings()
    st = state(bonus=True, charging=True, amps=6, car_ready=True, car_note="charging, bonus, 71% of 80%", car_limit=80,
               last_amp_change=NOON - 100, last_amp_down=NOON - 1000)
    # The probe to 6 A went too far: the battery gives 150 W. The amps follow the sun, not the assist.
    d = decide(st, plant(6, -150), cfg)
    assert d.action == "set" and d.amps == 5, d
    # A cloud: the battery gives 250 W, inside the 300 W bonus assist, so the session survives at the minimum.
    st.amps = 5
    d = decide(st, plant(5, -250), cfg)
    assert d.action == "hold" and d.amps == 5 and d.policy_ok, d
    # Below the bonus floor the battery may not assist at all.
    d = decide(st, plant(5, -250, soc=94), cfg)
    assert d.policy_ok is False and "bonus floor" in d.reason, d


def controller() -> charger.Controller:
    c = charger.Controller(CONFIG)
    c.state = state()
    c.reader.read = lambda: (c.last_plant, "")  # the grid rule re-reads the inverter between car queries: keep the test's plant
    c.tesla.heartbeat = lambda: None  # no ssh to a car Pi from the tests
    return c


def test_bonus_arms_ends_and_resets() -> None:
    c = controller()
    cfg = settings()
    st = c.state
    st.bonus_day = datetime.fromtimestamp(NOON).date().isoformat()
    # Not full yet: nothing.
    assert c.update_bonus(NOON, plant(0, 400, soc=97), cfg) is None
    # Full, sun up, car plugged in at its normal limit: raise the car's limit.
    d = c.update_bonus(NOON, plant(0, 20, soc=100), cfg)
    assert d is not None and d.action == "limit" and d.limit == 80 and d.amps == cfg["min_amps"], d
    c.command(d, NOON)
    assert st.bonus and st.car_limit_sent == 80 and st.car_limit == 80 and st.car_ready and st.car_note.startswith("stopped, bonus"), vars(st)
    assert decide(st, plant(0, 20), cfg, NOON).action == "start"
    # The bonus holds while the battery stays above its floor.
    st.charging, st.amps = True, 6
    assert c.update_bonus(NOON + 600, plant(6, -100, soc=97), cfg) is None and st.bonus
    # Below the floor it ends, and the car's limit goes back to normal on the same loop.
    d = c.update_bonus(NOON + 1200, plant(6, -300, soc=94), cfg)
    assert not st.bonus and "bonus floor" in st.bonus_end_reason and st.car_limit_wanted == 70, vars(st)
    assert d is not None and d.action == "limit" and d.limit == 70 and d.tag == "limit_reset", d
    c.command(d, NOON + 1200)
    assert st.car_limit_sent == 70
    # Now the normal tier stops the car, which is past 70%.
    st.car_soc = 74
    d = decide(st, plant(6, -300, soc=94), cfg, NOON + 1210)
    assert d.action == "stop" and d.tag == "limit" and "bonus ended" in d.reason, d
    # No new attempt inside the retry window, even with the battery full again.
    assert c.update_bonus(NOON + 1300, plant(0, 20, soc=100), cfg) is None
    # After the window, a car at 74% may still take bonus solar up to 80%.
    st.charging, st.amps, st.car_note = False, 0, "stopped, 74% of 70%"
    d = c.update_bonus(NOON + 1200 + charger.BONUS_RETRY_SECONDS + 1, plant(0, 20, soc=100), cfg)
    assert d is not None and d.limit == 80, d


def test_failed_bonus_start_ends_the_bonus() -> None:
    c = controller()
    cfg = settings()
    st = c.state
    st.bonus_day = datetime.fromtimestamp(NOON).date().isoformat()
    d = c.update_bonus(NOON, plant(0, 20, soc=100), cfg)
    c.command(d, NOON)
    assert st.bonus
    # The car has gone: the trial start fails. The bonus gives up for the retry window and
    # the car is asked what it is doing on the next loop; a later arm is not blocked by the error.
    c.tesla.apply = lambda decision: (_ for _ in ()).throw(RuntimeError("context deadline exceeded"))
    start = decide(st, plant(0, 20), cfg, NOON + 20)
    assert start.action == "start"
    c.command(start, NOON + 20)
    assert not st.bonus and "did not answer" in st.bonus_end_reason and st.last_car_refresh == 0.0, vars(st)
    assert st.bonus_retry_after == NOON + 20 + charger.BONUS_RETRY_SECONDS
    d = c.update_bonus(NOON + 60, plant(0, 20, soc=100), cfg)  # inside the window: no new bonus, only the reset to 70
    assert d is not None and d.tag == "limit_reset" and d.limit == 70, d
    c.tesla.apply = lambda decision: "ok"
    st.last_command_try = 0
    later = NOON + 20 + charger.BONUS_RETRY_SECONDS + 1
    assert c.update_bonus(later, plant(0, 20, soc=100), cfg) is not None  # the old error does not block it


def test_bonus_blockers_and_new_day() -> None:
    c = controller()
    cfg = settings()
    st = c.state
    st.bonus_day = datetime.fromtimestamp(NOON).date().isoformat()
    forecast.expected_watts = lambda now=None: 100.0  # evening: not worth a trial start
    assert c.update_bonus(NOON, plant(0, 20, soc=100), cfg) is None
    forecast.expected_watts = lambda now=None: None  # no forecast and no coordinates: PV alone must show the sun
    assert c.update_bonus(NOON, plant(0, 20, soc=100), cfg) is None  # 180 W of throttled PV does not
    forecast.expected_watts = lambda now=None: 1500.0
    st.car_soc = 80
    assert c.update_bonus(NOON, plant(0, 20, soc=100), cfg) is None  # already at the bonus limit
    st.car_soc, st.car_note = 70, "disconnected, 70% of 70%"
    assert c.update_bonus(NOON, plant(0, 20, soc=100), cfg) is None  # unplugged
    st.car_note = "complete, 70% of 70%"
    forecast.expected_watts = lambda now=None: 0.0
    assert c.update_bonus(NOON, plant(0, 20, soc=100, pv=50), cfg) is None  # sun down
    forecast.expected_watts = lambda now=None: 1500.0
    assert c.update_bonus(NOON, plant(0, 20, soc=100), settings(bonus_enabled=False)) is None
    # Switched off while armed: ends. A new day also ends it and resets the limit.
    d = c.update_bonus(NOON, plant(0, 20, soc=100), cfg)
    assert d is not None and d.action == "limit"
    c.command(d, NOON)
    assert st.bonus
    c.update_bonus(NOON + 20, plant(0, 20, soc=100), settings(bonus_enabled=False))
    assert not st.bonus and "switched off" in st.bonus_end_reason
    c.state = st = state(bonus=True, bonus_day="2026-05-31", car_limit_sent=80, car_limit=80)
    d = c.update_bonus(NOON, plant(0, 20, soc=99), cfg)  # 99%: not full, so the day's first job is the reset
    assert not st.bonus and st.bonus_end_reason == "new day" and st.car_limit_wanted == 70
    assert d is not None and d.limit == 70 and d.tag == "limit_reset", d
    c.command(d, NOON)
    assert st.car_limit_sent == 70 and st.bonus_retry_after <= NOON
    # Full again later the same day: the bonus simply arms again.
    d = c.update_bonus(NOON + 60, plant(0, 20, soc=100), cfg)
    assert d is not None and d.limit == 80 and d.tag == "bonus", d
    # A reset that keeps failing is tried a few times a day, then left to the Pi's own limit check,
    # until the car answers a state query again.
    c.state = st = state(bonus_day=st.bonus_day, car_limit_sent=80, car_limit_wanted=70, limit_tries=6)
    assert c.update_bonus(NOON, plant(0, 20, soc=99), cfg) is None
    c.tesla.snapshot = lambda: {"charging_state": "Disconnected", "amps": 0, "soc": 74, "limit": 80}
    c.tesla.backend = "tessie"  # any backend that answers; ble would need the Pi at the car
    c.refresh_car(NOON + 7200)
    assert st.limit_tries == 0 and st.car_soc == 74
    st.car_note = "stopped, 74% of 80%"
    d = c.update_bonus(NOON + 7200, plant(0, 20, soc=99), cfg)
    assert d is not None and d.tag == "limit_reset" and d.limit == 70, d


def test_sun_elevation() -> None:
    from datetime import timezone

    real = charger.forecast.sun_elevation
    noon_utc = datetime(2026, 6, 21, 17, 0, tzinfo=timezone.utc).timestamp()  # 13:00 local time at 40 degrees north: high sun
    midnight_utc = datetime(2026, 6, 21, 5, 0, tzinfo=timezone.utc).timestamp()
    assert real(40.0, -75.0, noon_utc) > 60, real(40.0, -75.0, noon_utc)
    assert real(40.0, -75.0, midnight_utc) < -10, real(40.0, -75.0, midnight_utc)


def test_car_away_and_back() -> None:
    c = controller()
    cfg = settings()
    st = c.state
    st.bonus_day = datetime.fromtimestamp(NOON).date().isoformat()
    c.tesla.backend = "ble"
    c.check_zero = lambda: setattr(st, "car_note", st.car_note or "zero ok")  # link fine: the note is the car's
    c.update_bonus(NOON, plant(0, 20, soc=100), cfg)
    st.bonus, st.car_limit_sent, st.car_limit = True, 80, 80
    # The car drove off: the state query finds no car advertising.
    c.tesla.snapshot = lambda: (_ for _ in ()).throw(RuntimeError("tesla-control state: Error: context deadline exceeded"))
    c.refresh_car(NOON + 1)
    assert st.car_note.startswith("away since") and "last 70% of 80%" in st.car_note and not st.car_ready, st.car_note
    assert not st.bonus and st.bonus_end_reason == "car away" and st.car_limit_wanted == 70
    assert c.update_bonus(NOON + 2, plant(0, 20, soc=100), cfg) is None  # no reset attempts at an absent car
    # A car that is here but asleep is not "away".
    st.car_note, st.car_ready = "complete, 70% of 70%", False
    c.tesla.snapshot = lambda: (_ for _ in ()).throw(RuntimeError("tesla-control state: Couldn't verify success: context deadline exceeded"))
    st.last_car_refresh = 0
    c.refresh_car(NOON + 10)
    assert st.car_note.startswith("complete"), st.car_note
    # Back home and plugged in: the note updates and the owed reset goes out.
    st.car_note, st.car_limit_sent, st.car_limit_wanted, st.limit_tries = "away since 12:00, last 70% of 80%", 80, 70, 6
    c.tesla.snapshot = lambda: {"charging_state": "Stopped", "amps": 0, "soc": 65, "limit": 80}
    st.last_car_refresh = 0
    c.refresh_car(NOON + 7200)
    assert st.car_note.startswith("stopped") and st.car_ready and st.limit_tries == 0, st.car_note
    d = c.update_bonus(NOON + 7200, plant(0, 20, soc=99), cfg)
    assert d is not None and d.tag == "limit_reset", d


def test_wake_when_policy_would_charge() -> None:
    c = controller()
    c.settings = cfg = settings(battery_assist_watts=1000)  # reserve: the battery may run the car at night
    st = c.state
    st.car_note, st.car_soc, st.car_limit, st.car_ready = "disconnected, 67% of 80%", 67, 80, False
    c.tesla.backend = "ble"
    c.check_zero = lambda: None
    woke = []
    c.tesla.wake = lambda: woke.append(1)
    c.tesla.snapshot = lambda: {"charging_state": "Stopped", "amps": 0, "soc": 67, "limit": 80}
    night = charger.Plant(pv_watts=0, battery_soc=91, battery_volts=53, load_watts=8, grid_import_watts=0, grid_active=False,
                          inverter_mode="B", source="t", age_seconds=1, battery_watts=-10)
    c.last_plant = night
    assert c._would_start(NOON)
    c.refresh_car(NOON)
    assert woke == [1] and st.car_ready and st.car_note.startswith("stopped"), st.car_note
    # Not again within the hour, and not at all when sun_only would not charge at night.
    st.last_car_refresh = 0
    c.refresh_car(NOON + 600)
    assert woke == [1]
    c.settings = settings(battery_mode="sun_only")
    st.last_car_refresh, st.last_wake = 0, 0
    c.refresh_car(NOON + 7200)
    assert woke == [1]
    # The dashboard button always wakes.
    charger.CHECK_CAR_PATH.write_text("")
    c.refresh_car(NOON + 7300)
    assert woke == [1, 1]


def test_unplugged_car_is_not_retried() -> None:
    """A start the car refuses because its cable is out marks it unplugged instead of retrying every 30 s,
    and in reserve mode the car is asked again every 5 min, not 30."""
    c = controller()
    c.settings = settings(battery_assist_watts=1000)
    st = c.state
    st.car_note, st.car_ready, st.car_soc, st.car_limit = "stopped, 44% of 70%", True, 44, 70
    c.tesla.backend = "ble"
    c.tesla.apply = lambda d: (_ for _ in ()).throw(
        RuntimeError("tesla-control charging-start: Failed to execute command: car could not execute command: disconnected"))
    r = c.command(charger.Decision("start", 10, 0.0, "test", "start"), NOON)
    assert r.startswith("COMMAND FAILED") and not st.car_ready and st.car_note == "disconnected, 44% of 70%", st.car_note
    assert not st.last_error  # no "waiting to retry" loop
    assert charger.decide(plant(0, 0, soc=60, pv=300), st, CONFIG, c.settings, deque(), NOON + 30).tag == "car"
    # Plugged back in: the next car check (5 min with the battery able to help, little sun) finds it.
    c.check_zero = lambda: None
    c.tesla.wake = lambda: None
    c.last_plant = plant(0, 0, soc=60, pv=300)
    asked = []
    c.tesla.snapshot = lambda: asked.append(1) or {"charging_state": "Stopped", "amps": 0, "soc": 44, "limit": 70}
    c.refresh_car(NOON + 200)
    assert not asked
    c.refresh_car(NOON + 301)
    assert asked and st.car_ready and st.car_note.startswith("stopped"), st.car_note


def test_start_wakes_a_sleeping_car() -> None:
    """A start that finds the car asleep wakes it and tries again, at most once per 5 min."""
    import subprocess
    from types import SimpleNamespace
    cfg = json.loads(json.dumps(CONFIG))
    cfg["tesla_api"]["backend"] = "ble"
    cfg["tesla_api"]["ble"] = {"key_file": "k"}
    cfg["tesla"]["vin"] = "5YJTEST"
    tesla = charger.Tesla(cfg)
    car = {"awake": False, "calls": []}

    def run(argv, **_kw):
        cmd = argv[argv.index("-command-timeout") + 2]
        car["calls"].append(cmd)
        if cmd == "wake":
            car["awake"] = True
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if car["awake"]:
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="Couldn't verify success: context deadline exceeded")

    real_run, real_sleep = subprocess.run, charger.time.sleep
    subprocess.run, charger.time.sleep = run, lambda _s: None
    try:
        start = charger.Decision("start", 10, 0.0, "test", "start")
        assert "start 10A ok" in tesla.apply(start)
        assert car["calls"] == ["charging-set-amps", "wake", "state", "charging-set-amps", "charging-start"], car["calls"]
        # Asleep again within 5 min: no second wake, the failure goes up to the retry timer.
        car["awake"], car["calls"] = False, []
        try:
            tesla.apply(start)
            raise AssertionError("start should fail")
        except RuntimeError as exc:
            assert "verify success" in str(exc)
        assert car["calls"] == ["charging-set-amps"], car["calls"]
        # A car that is not here at all is not woken.
        tesla._last_start_wake = 0.0
        car["calls"] = []
        subprocess.run = lambda argv, **_kw: (car["calls"].append("x"),
                                               SimpleNamespace(returncode=1, stdout="", stderr="context deadline exceeded"))[1]
        try:
            tesla.apply(start)
            raise AssertionError("start should fail")
        except RuntimeError:
            pass
        assert car["calls"] == ["x"], car["calls"]
    finally:
        subprocess.run, charger.time.sleep = real_run, real_sleep


def test_settings_rules() -> None:
    try:
        settings(bonus_car_limit=60, car_limit_normal=70)
    except ValueError as exc:
        assert "bonus car limit" in str(exc)
    else:
        raise AssertionError("bonus limit below normal limit was accepted")
    try:
        settings(bonus_battery_floor_soc=99, bonus_shed_soc=98)
    except ValueError as exc:
        assert "floor" in str(exc)
    else:
        raise AssertionError("floor above the start SOC was accepted")
    assert settings()["bonus_enabled"] is True and settings(bonus_enabled=False)["bonus_enabled"] is False


def test_new_normal_limit_goes_out_now() -> None:
    c = controller()
    st = c.state
    st.bonus_day = datetime.fromtimestamp(NOON).date().isoformat()
    st.car_soc, st.car_note, st.car_limit_wanted, st.car_limit_sent = 71, "complete, 71% of 70%", 70, 70
    assert c.update_bonus(NOON, plant(0, 20, soc=60), settings()) is None  # 70 is still the setting: nothing owed
    d = c.update_bonus(NOON, plant(0, 20, soc=60), settings(car_limit_normal=80))
    assert d is not None and d.action == "limit" and d.limit == 80, d
    assert st.car_limit_wanted == 80


def test_no_car_below_the_battery_floor() -> None:
    """Below the floor (reserve or sun_only) spare solar refills the shed battery; the car gets none."""
    for mode in ("reserve", "sun_only"):
        cfg = settings(battery_mode=mode, battery_min_soc=40)
        sunny = plant(0, 0, soc=29, pv=IDLE + OTHER + 3000)
        d = decide(state(car_soc=50, car_ready=True), sunny, cfg)
        assert d.action == "hold" and d.tag == "floor", (mode, d)
        d = decide(state(car_soc=50, car_ready=True, charging=True, amps=5, last_start_stop=NOON - 10), sunny, cfg)
        assert d.action == "stop" and d.tag == "floor", (mode, d)  # at once, no cooldown or cloud grace
        d = decide(state(car_soc=50, car_ready=True), plant(0, 0, soc=40, pv=IDLE + OTHER + 3000), cfg)
        assert d.action == "start", (mode, d)
    # Start at 40%, but a running session may ride the battery down to the stop SOC.
    cfg = settings(battery_mode="reserve", battery_min_soc=40, battery_stop_soc=20)
    charging = dict(car_soc=50, car_ready=True, charging=True, amps=5, last_start_stop=NOON - 10)
    assert decide(state(car_soc=50, car_ready=True), plant(0, 0, soc=30, pv=IDLE + OTHER + 3000), cfg).tag == "floor"
    d = decide(state(**charging), plant(5, 0, soc=25, pv=IDLE + OTHER + 5 * WPA), cfg)
    assert d.action != "stop" and d.tag != "floor", d
    d = decide(state(**charging), plant(5, 0, soc=19, pv=IDLE + OTHER + 5 * WPA), cfg)
    assert d.action == "stop" and d.tag == "floor" and "below 20%" in d.reason, d
    assert settings(battery_min_soc=30, battery_stop_soc=35)["battery_stop_soc"] == 30  # never above the start floor
    # Drain mode only has the hard floor.
    d = decide(state(car_soc=50, car_ready=True), plant(0, 0, soc=29, pv=IDLE + OTHER + 3000), settings(battery_mode="drain"))
    assert d.action == "start", d


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("all bonus tests passed")
