"""Checks for the dashboard fast charge with a shed-battery floor, and the loop's early wake for buttons.

Run from the app folder:  python3 tests/test_fast.py
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bonus import NOON, charger, history, plant  # noqa: E402
from test_circuit import controller  # noqa: E402

import common  # noqa: E402

common.FAST_PATH = charger.FAST_PATH
common.PAUSE_PATH = charger.PAUSE_PATH
common.CHECK_CAR_PATH = charger.CHECK_CAR_PATH = charger.FAST_PATH.parent / "CHECK_CAR"


def fast_file(floor: int) -> None:
    charger.FAST_PATH.write_text(f"Fast charge from the dashboard.\nfloor_soc={floor}\n")
    os.utime(charger.FAST_PATH, (NOON - 10, NOON - 10))


def night(soc: float, grid: bool = False) -> charger.Plant:
    p = plant(0, 0, soc=soc, pv=0)
    p.grid_active, p.inverter_mode = grid, ("L" if grid else "B")
    return p


def test_floor_file() -> None:
    fast_file(50)
    assert common.fast_floor_soc() == 50
    charger.FAST_PATH.write_text("fast\n")  # a file from before the floor option
    assert common.fast_floor_soc() == 0
    charger.FAST_PATH.unlink()
    assert common.fast_floor_soc() == 0
    print("test_floor_file: ok")


def test_fast_charge_to_a_shed_battery_floor() -> None:
    """Full amps from the shed, then one urgent stop when the shed battery reaches the floor."""
    c = controller(car_max_amps=12, car_volts=118, car_soc_time=NOON)
    c.reader.read = lambda: (night(70), "")
    fast_file(50)
    assert c.fast_charge(NOON)
    assert c.sent == [("start", 12)] and c.state.charging and c.state.fast and c.state.fast_floor == 50, (c.sent, c.state)
    status = charger.load_json(charger.STATUS_PATH)
    assert status["fast_floor"] == 50 and "until the shed battery is down to 50%" in status["reason"], status
    c.reader.read = lambda: (night(51), "")
    assert c.fast_charge(NOON + 60) and c.sent == [("start", 12)]  # still above the floor: holding
    c.reader.read = lambda: (night(50), "")
    assert c.fast_charge(NOON + 120)  # at the floor: the fast charge decides this loop, with a stop
    assert c.sent == [("start", 12), ("stop", 0)] and not c.state.fast and not c.state.charging, (c.sent, c.state)
    assert not charger.FAST_PATH.exists()
    status = charger.load_json(charger.STATUS_PATH)
    assert status["tag"] == "fast" and "down to 50%" in status["reason"] and status["fast_floor"] == 0, status
    assert any("fast charge ended: shed battery down to 50%" in e["detail"] for e in history.events(1, 20))
    # Next loop: no fast file, nothing to end twice, the solar rules are back.
    assert not c.fast_charge(NOON + 130) and c.sent == [("start", 12), ("stop", 0)]
    print("test_fast_charge_to_a_shed_battery_floor: ok")


def test_floor_mode_keeps_the_no_grid_rule() -> None:
    c = controller(car_max_amps=12, car_volts=118, car_soc_time=NOON, fast=True, fast_floor=40, charging=True, amps=12)
    fast_file(40)
    c.reader.read = lambda: (night(60, grid=True), "")
    assert c.fast_charge(NOON)
    assert c.sent == [("stop", 0)] and not c.state.fast and not charger.FAST_PATH.exists(), c.sent
    assert "HARD STOP" in charger.load_json(charger.STATUS_PATH)["reason"]
    # No inverter data at all: the same, the car is not left running blind.
    c2 = controller(car_max_amps=12, car_volts=118, car_soc_time=NOON, fast=True, fast_floor=40, charging=True, amps=12)
    fast_file(40)
    c2.reader.read = lambda: (None, "file: 45 s old")
    assert c2.fast_charge(NOON) and c2.sent == [("stop", 0)] and not c2.state.fast
    print("test_floor_mode_keeps_the_no_grid_rule: ok")


def test_classic_fast_charge_ignores_the_grid() -> None:
    """floor 0 is the old behaviour: grid allowed, until full or unplugged."""
    c = controller(car_max_amps=12, car_volts=118, car_soc_time=NOON)
    fast_file(0)
    c.reader.read = lambda: (night(30, grid=True), "")
    assert c.fast_charge(NOON) and c.sent == [("start", 12)] and c.state.fast and c.state.fast_floor == 0
    assert c.fast_charge(NOON + 60) and c.sent == [("start", 12)]
    charger.FAST_PATH.unlink()
    print("test_classic_fast_charge_ignores_the_grid: ok")


def test_fast_charge_keeps_asking_a_car_whose_plug_is_unknown() -> None:
    """Until the car says what its plug allows a fast charge cannot start: ask (and wake) every 30 s, not every 2 min."""
    c = controller(car_max_amps=0, fast=True, last_car_refresh=NOON - 40)
    fast_file(0)
    asked = []
    c.tesla.wake = lambda: asked.append("wake")
    c.tesla.snapshot = lambda: asked.append("snap") or None
    c.refresh_car(NOON)
    assert asked == ["wake", "snap"], asked
    c.state.last_car_refresh = NOON - 40
    c.state.car_max_amps = 12  # known now: back to the normal 2-minute rhythm while charging
    asked.clear()
    c.refresh_car(NOON + 1)
    assert asked == [], asked
    charger.FAST_PATH.unlink()
    print("test_fast_charge_keeps_asking_a_car_whose_plug_is_unknown: ok")


def test_loop_wakes_early_for_a_button() -> None:
    charger.FAST_PATH.unlink(missing_ok=True)
    t0 = time.monotonic()
    assert not charger.wait_for_loop(0.6, step=0.1)  # nothing happens: the full wait
    assert 0.5 <= time.monotonic() - t0 < 1.5
    threading.Timer(0.3, lambda: charger.FAST_PATH.write_text("fast\n")).start()
    t0 = time.monotonic()
    assert charger.wait_for_loop(5.0, step=0.1)  # the button ends the wait
    assert time.monotonic() - t0 < 1.5
    charger.FAST_PATH.unlink()
    print("test_loop_wakes_early_for_a_button: ok")


if __name__ == "__main__":
    test_floor_file()
    test_fast_charge_to_a_shed_battery_floor()
    test_floor_mode_keeps_the_no_grid_rule()
    test_classic_fast_charge_ignores_the_grid()
    test_fast_charge_keeps_asking_a_car_whose_plug_is_unknown()
    test_loop_wakes_early_for_a_button()
    print("all fast charge tests passed")
