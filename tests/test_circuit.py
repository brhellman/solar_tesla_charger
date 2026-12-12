"""Checks for a car plugged into another circuit and for the dashboard fast charge.

Run from the app folder:  python3 tests/test_circuit.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bonus import NOON, TMP, charger, plant, settings, state  # noqa: E402

charger.FAST_PATH = TMP / "FAST_CHARGE"
charger.CONTROLLER_STATE_PATH = TMP / "controller_state.json"
charger.PAUSE_PATH = TMP / "DISABLED"


def controller(**over) -> charger.Controller:
    c = charger.Controller(charger.load_config())
    c.config = c.config | {"tesla": {**c.config["tesla"], "charge_voltage": 120, "circuit_max_amps": 12, "phases": 1}}
    c.settings = settings()
    c.state = state(**{"car_soc": 16, "car_limit": 70, "car_ready": True, "car_note": "stopped, 16% of 70%", **over})
    c.tesla.backend = "ble"
    c.tesla.wake = lambda: None
    c.tesla.heartbeat = lambda: None
    c.reader.read = lambda: (c.last_plant, "")  # the grid rule re-reads the inverter between car queries
    c.sent = []
    c.tesla.apply = lambda d: c.sent.append((d.action, d.amps)) or "ok"
    return c


def snap(state="Charging", amps=32, volts=236, pilot=32):
    return {"charging_state": state, "amps": amps, "actual_amps": amps if state == "Charging" else 0,
            "volts": volts, "max_amps": pilot, "soc": 16, "limit": 70}


def test_house_circuit_is_left_alone() -> None:
    """A car charging at 32 A on 240 V is not adopted, throttled or counted as shed load."""
    c = controller()
    c.last_plant = plant(0, 0, soc=48, pv=0)
    c.tesla.snapshot = lambda: snap()
    c.refresh_car(NOON)
    st = c.state
    assert st.other_circuit and "236 V" in st.other_circuit, st.other_circuit
    assert not st.charging and st.car_max_amps == 32
    c.reader.read = lambda: (plant(0, 0, soc=48, pv=0), "")
    c.refresh_car = lambda now: None
    c.run_once()
    assert not c.sent, c.sent
    status = charger.load_json(charger.STATUS_PATH)
    assert status["tag"] == "other" and status["car_watts"] == 0, status
    # Unplugged: forgotten, so a car plugged in at the shed next is solar-charged again.
    c2 = controller()
    c2.state.other_circuit = "236 V"
    c2.tesla.snapshot = lambda: snap("Disconnected", 0, 0, 0)
    c2.refresh_car(NOON)
    assert not c2.state.other_circuit


def test_inverter_load_tells_too() -> None:
    """Same volts and plug as the shed, but the inverter does not carry the car's draw."""
    c = controller()
    c.last_plant = plant(0, 0, soc=48, pv=0)  # load is the shed's own ~100 W
    c.tesla.snapshot = lambda: snap(amps=10, volts=121, pilot=12)
    c.refresh_car(NOON)
    assert "shed panel" in c.state.other_circuit, c.state.other_circuit
    # At the shed the inverter carries it: not another circuit, and the car is adopted.
    c = controller()
    c.last_plant = plant(10, 0, soc=48, pv=0)
    c.tesla.snapshot = lambda: snap(amps=10, volts=121, pilot=12)
    c.refresh_car(NOON)
    assert not c.state.other_circuit and c.state.charging and c.state.amps == 10


def test_fast_charge_runs_at_the_plug_limit_and_ends_when_full() -> None:
    c = controller(car_max_amps=12, car_volts=118)
    c.reader.read = lambda: (plant(0, 0, soc=48, pv=0), "")
    charger.FAST_PATH.write_text("fast\n")
    os.utime(charger.FAST_PATH, (NOON - 10, NOON - 10))
    c.state.car_soc_time = NOON
    assert c.fast_charge(NOON)
    assert c.sent == [("start", 12)] and c.state.charging and c.state.fast, c.sent
    assert c.fast_charge(NOON + 10) and c.sent == [("start", 12)]  # holding, no repeat
    # The car says it is full: fast charge ends, the file goes.
    c.state.car_note, c.state.car_soc_time = "complete, 70% of 70%", NOON + 20
    assert not c.fast_charge(NOON + 20)
    assert not charger.FAST_PATH.exists() and not c.state.fast and not c.state.charging


def test_fast_charge_turned_off_stops_once() -> None:
    c = controller(car_max_amps=12, fast=True, charging=True, amps=12)
    charger.FAST_PATH.unlink(missing_ok=True)
    assert not c.fast_charge(NOON)
    assert c.sent == [("stop", 0)] and not c.state.fast and not c.state.charging, c.sent


def test_fast_charge_leaves_a_car_on_another_circuit_alone() -> None:
    """The plug car turned out to be on the 240 V house circuit: fast charge ends, nothing is sent,
    and a car that stops there is not restarted from here (2026-10-23: starts every 10 s all evening)."""
    c = controller(car_max_amps=32, other_circuit="234 V, the shed circuit is 120 V", car_volts=234, fast=True,
                   car_note="stopped, 69% of 90%", car_soc_time=NOON)
    c.reader.read = lambda: (plant(0, 0, soc=48, pv=0), "")
    charger.FAST_PATH.write_text("fast\n")
    os.utime(charger.FAST_PATH, (NOON - 10, NOON - 10))
    assert not c.fast_charge(NOON)
    assert not c.sent and not c.state.fast and not c.state.charging and not charger.FAST_PATH.exists()


def test_fast_charge_does_not_adopt_a_car_on_another_circuit() -> None:
    c = controller(car_max_amps=32, fast=True)
    c.last_plant = plant(0, 0, soc=48, pv=0)
    c._apply_snapshot(snap("Charging", amps=32, volts=234, pilot=32) | {"request_amps": 32}, NOON)
    assert c.state.other_circuit and not c.state.charging and not c.sent, (c.state.other_circuit, c.sent)


def test_old_unplugged_note_does_not_end_a_new_fast_charge() -> None:
    c = controller(car_max_amps=0, car_note="disconnected, 16% of 70%", car_soc_time=NOON - 600)
    c.reader.read = lambda: (plant(0, 0, soc=48, pv=0), "")
    charger.FAST_PATH.write_text("fast\n")
    os.utime(charger.FAST_PATH, (NOON - 10, NOON - 10))
    assert c.fast_charge(NOON) and charger.FAST_PATH.exists() and not c.sent
    charger.FAST_PATH.unlink()


def test_request_max_is_not_the_plug() -> None:
    """2026-11-27: a stopped car reported no pilot, its chargeCurrentRequestMax (32 A, from the last
    charger it used) was taken as the plug's limit, and the car was called 'on another circuit'."""
    c = controller()
    c.last_plant = plant(0, 0, soc=48, pv=0)
    c.tesla._run = lambda *a: (0, '{"chargeState": {"chargingState": {"Stopped": {}}, "chargerPilotCurrent": 0,'
                                   ' "chargeCurrentRequestMax": 32, "chargeCurrentRequest": 32, "batteryLevel": 16,'
                                   ' "chargeLimitSoc": 70}}', "")
    c._apply_snapshot(c.tesla.snapshot(), NOON)
    assert not c.state.other_circuit and c.state.car_max_amps == 0, (c.state.other_circuit, c.state.car_max_amps)


def test_back_in_range_forgets_the_old_plug() -> None:
    c = controller(other_circuit="its plug allows 32 A, the shed circuit 12 A", car_max_amps=32,
                   car_note="away: no Bluetooth contact")
    c.last_plant = plant(0, 0, soc=48, pv=0)
    c._apply_snapshot(snap("Stopped", amps=0, volts=0, pilot=12), NOON)
    assert not c.state.other_circuit and c.state.car_max_amps == 12, (c.state.other_circuit, c.state.car_max_amps)


def test_stale_other_circuit_does_not_end_a_new_fast_charge() -> None:
    """2026-11-27 12:18: the car came home, was plugged in at the shed and fast charge was pressed;
    a flag from a reading hours earlier ended it at once. Wait for a reading after the button."""
    c = controller(car_max_amps=32, other_circuit="its plug allows 32 A, the shed circuit 12 A",
                   car_note="stopped, 16% of 70%", car_soc_time=NOON - 600)
    c.reader.read = lambda: (plant(0, 0, soc=48, pv=0), "")
    charger.FAST_PATH.write_text("fast\n")
    os.utime(charger.FAST_PATH, (NOON - 10, NOON - 10))
    assert c.fast_charge(NOON) and charger.FAST_PATH.exists() and c.state.fast and not c.sent, c.sent
    # The car answers: on the shed plug after all, so the fast charge starts at the shed's amps.
    c.last_plant = plant(0, 0, soc=48, pv=0)
    c._apply_snapshot(snap("Stopped", amps=0, volts=2, pilot=12), NOON + 5)
    assert not c.state.other_circuit and c.fast_charge(NOON + 6) and c.sent == [("start", 12)], c.sent
    charger.FAST_PATH.unlink()


def test_shed_pilot_undoes_a_plug_flag_but_not_a_panel_one() -> None:
    c = controller(other_circuit="its plug allows 32 A, the shed circuit 12 A")
    c.last_plant = plant(0, 0, soc=48, pv=0)
    c._apply_snapshot(snap("Stopped", amps=0, volts=2, pilot=12), NOON)
    assert not c.state.other_circuit
    # The shed panel did not carry its draw: a stopped car's pilot does not undo that.
    c = controller(other_circuit="the shed panel does not show its 1200 W")
    c.last_plant = plant(0, 0, soc=48, pv=0)
    c._apply_snapshot(snap("Stopped", amps=0, volts=2, pilot=12), NOON)
    assert c.state.other_circuit


def test_a_switched_car_forgets_an_old_plug() -> None:
    """2026-12-12: Mama became the car on the shed plug with a 32 A flag saved from a house plug on 11-09.
    Stopped, she reported no pilot, so the flag stayed and she was left alone. A switch starts afresh."""
    c = controller()
    old = c.state.car_vin
    c.state.others = {"OTHERVIN": {"other_circuit": "its plug allows 32 A, the shed circuit 12 A", "car_max_amps": 32,
                                   "car_note": "stopped, 72% of 80%"}}
    c.cars = [{**c.cars[0], "vin": old}, {**c.cars[0], "vin": "OTHERVIN", "name": "B"}]
    c.last_plant = plant(0, 0, soc=48, pv=0)
    c.switch_car("OTHERVIN", NOON, "it says stopped")
    c.tesla.backend, c.tesla.wake, c.tesla.heartbeat = "ble", (lambda: None), (lambda: None)
    c.tesla.apply = lambda d: c.sent.append((d.action, d.amps)) or "ok"
    c._apply_snapshot(snap("Stopped", amps=0, volts=2, pilot=0), NOON)
    assert not c.state.other_circuit and c.state.car_max_amps == 0, c.state.other_circuit
    # A fast charge on the shed outlet never asks for more than max_amps, whatever pilot was reported.
    c.state.car_max_amps = 32
    c.settings = settings(max_amps=12)
    charger.FAST_PATH.write_text("fast\n")
    assert c.fast_charge(NOON + 2) and c.sent == [("start", 12)], c.sent
    charger.FAST_PATH.unlink()


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("all circuit tests passed")
