"""Checks for the 2026-10-25 review fixes: the grid rule runs before any car query, urgent stops skip
the retry gate, no adoption while paused, a fast charge gives up on a silent car, and a broken
config.json falls back to the previous copy.

Run from the app folder:  python3 tests/test_review.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bonus import NOON, TMP, charger, plant  # noqa: E402
from test_circuit import controller  # noqa: E402
from test_fast import fast_file, night  # noqa: E402

import common  # noqa: E402


def test_hard_stop_goes_out_before_the_car_is_asked() -> None:
    """Grid in use while charging: the stop is sent first; the slow car query (minutes over Bluetooth) waits."""
    c = controller(charging=True, amps=7, car_soc_time=NOON)
    c.state.car_ready = True
    c.reader.read = lambda: (night(60, grid=True), "")
    asked = []
    c.refresh_car = lambda now: asked.append("refresh")
    c.run_once()
    assert c.sent == [("stop", 0)] and asked == [] and not c.state.charging, (c.sent, asked)
    status = charger.load_json(charger.STATUS_PATH)
    assert status["tag"] == "hard" and "HARD STOP" in status["reason"], status
    # Stale data while charging: the same, after the start-up grace.
    c2 = controller(charging=True, amps=7)
    c2.started = NOON - 100
    c2.reader.read = lambda: (None, "file: 45 s old")
    c2.refresh_car = lambda now: asked.append("refresh")
    c2.run_once()
    assert c2.sent == [("stop", 0)] and asked == [] and charger.load_json(charger.STATUS_PATH)["tag"] == "no_data"
    # Nothing wrong: the car is asked as before.
    c3 = controller(charging=True, amps=7)
    c3.reader.read = lambda: (plant(7, 0, soc=90), "")
    c3.refresh_car = lambda now: asked.append("refresh")
    c3.run_once()
    assert asked == ["refresh"] and c3.sent == [], (asked, c3.sent)
    # A fast charge with a floor ends with that stop; the classic one (grid allowed) is left to run.
    c4 = controller(charging=True, amps=12, fast=True, fast_floor=40, car_max_amps=12, car_soc_time=NOON)
    fast_file(40)
    c4.reader.read = lambda: (night(60, grid=True), "")
    c4.refresh_car = lambda now: None
    c4.run_once()
    assert c4.sent == [("stop", 0)] and not c4.state.fast and not charger.FAST_PATH.exists(), c4.sent
    c5 = controller(charging=True, amps=12, fast=True, fast_floor=0, car_max_amps=12, car_soc_time=NOON)
    fast_file(0)
    c5.reader.read = lambda: (night(60, grid=True), "")
    c5.refresh_car = lambda now: None
    c5.run_once()
    assert c5.sent == [] and c5.state.fast and c5.state.charging, c5.sent
    charger.FAST_PATH.unlink(missing_ok=True)
    print("test_hard_stop_goes_out_before_the_car_is_asked: ok")


def test_urgent_stop_skips_the_retry_gate() -> None:
    c = controller(charging=True, amps=7, last_error="tesla-control charging-set-amps: Couldn't verify success",
                   last_command_try=NOON - 5)
    assert c.command(charger.Decision("set", 8, 0, "test", "hold"), NOON).startswith("waiting to retry"), "ordinary commands still wait"
    assert c.sent == []
    result = c.command(charger.Decision("stop", 0, 0, "HARD STOP: grid", "hard", urgent=True), NOON)
    assert c.sent == [("stop", 0)] and not c.state.charging, (result, c.sent)
    print("test_urgent_stop_skips_the_retry_gate: ok")


def test_no_adoption_while_paused() -> None:
    """A charge started by hand under a pause stays the user's: not adopted, so release() does not end it every 2 min."""
    c = controller(charging=False, amps=0, released=True)
    charger.PAUSE_PATH.write_text("Paused from the dashboard until resumed.\nuntil=0\n")
    try:
        c.last_plant = plant(7, 0, soc=90)
        c._apply_snapshot({"charging_state": "Charging", "amps": 12, "actual_amps": 12, "volts": 120, "max_amps": 12,
                           "soc": 50, "limit": 70, "request_amps": 12}, NOON)
        assert not c.state.charging and c.state.car_soc == 50, c.state
    finally:
        charger.PAUSE_PATH.unlink(missing_ok=True)
    c.state.released = False
    c._apply_snapshot({"charging_state": "Charging", "amps": 12, "actual_amps": 12, "volts": 120, "max_amps": 12,
                       "soc": 50, "limit": 70, "request_amps": 12}, NOON)
    assert c.state.charging and c.state.amps == 12, "not paused: adopted as before"
    print("test_no_adoption_while_paused: ok")


def test_fast_charge_gives_up_on_a_silent_car() -> None:
    c = controller(car_max_amps=0, fast=True, car_soc_time=NOON)
    c.reader.read = lambda: (night(80), "")
    fast_file(0)  # file dated NOON - 10
    assert c.fast_charge(NOON) and c.state.fast  # waiting for the car to answer
    os.utime(charger.FAST_PATH, (NOON - 700, NOON - 700))
    assert not c.fast_charge(NOON) and not c.state.fast and not charger.FAST_PATH.exists()
    print("test_fast_charge_gives_up_on_a_silent_car: ok")


def test_broken_config_falls_back_to_the_previous_copy() -> None:
    saved = (common.CONFIG_PATH, common.CONFIG_BACKUP_PATH)
    common.CONFIG_PATH, common.CONFIG_BACKUP_PATH = TMP / "config.json", TMP / "config.json.bak"
    try:
        good = json.loads((Path(__file__).resolve().parent.parent / "config.example.json").read_text())
        good["site"]["name"] = "from the backup"
        common.CONFIG_BACKUP_PATH.write_text(json.dumps(good))
        common.CONFIG_PATH.write_bytes(b"\x00" * 300)  # what a power cut mid-write leaves on ext4
        assert common.load_config()["site"]["name"] == "from the backup"
        common.CONFIG_PATH.write_text('{"site": {"name": "live"}}')
        assert common.load_config()["site"]["name"] == "live"
        assert common.load_json(TMP / "nothing.json", 5) == 5
        (TMP / "garbage.json").write_bytes(b"\xff\xfe\x00")
        assert common.load_json(TMP / "garbage.json", {}) == {}
    finally:
        common.CONFIG_PATH, common.CONFIG_BACKUP_PATH = saved
    print("test_broken_config_falls_back_to_the_previous_copy: ok")


if __name__ == "__main__":
    test_hard_stop_goes_out_before_the_car_is_asked()
    test_urgent_stop_skips_the_retry_gate()
    test_no_adoption_while_paused()
    test_fast_charge_gives_up_on_a_silent_car()
    test_broken_config_falls_back_to_the_previous_copy()
    print("all review tests passed")
