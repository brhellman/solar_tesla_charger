"""Checks for two cars sharing the one shed outlet (the plug is moved between them).

Run from the app folder:  python3 tests/test_two_cars.py
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bonus import CONFIG, NOON, charger, plant, settings  # noqa: E402
import test_circuit  # noqa: E402,F401  (points the state files at the temp folder)

VIN1, VIN2 = "7SAYGDEE1PA000001", "7SAYGDEE1PA000002"
ASLEEP = RuntimeError("tesla-control state: Couldn't verify success")
GONE = RuntimeError("tesla-control state: context deadline exceeded")


class FakeTesla:
    """Answers by VIN. A car that is asleep answers once it has been woken."""

    answers: dict[str, object] = {}
    awake: dict[str, dict] = {}
    woke: list[str] = []
    asked: list[str] = []

    def __init__(self, config: dict, vin: str = "") -> None:
        self.vin, self.backend, self.live, self.cloud = vin or config["tesla"]["vin"], "ble", True, False

    def snapshot(self) -> dict:
        FakeTesla.asked.append(self.vin)
        answer = FakeTesla.answers[self.vin]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def wake(self) -> None:
        FakeTesla.woke.append(self.vin)
        if self.vin in FakeTesla.awake:
            FakeTesla.answers[self.vin] = FakeTesla.awake[self.vin]

    def apply(self, decision) -> str:
        return "ok"


def snap(state="Stopped", amps=0, volts=0, pilot=12, soc=40, limit=70):
    return {"charging_state": state, "amps": amps, "actual_amps": amps, "volts": volts, "max_amps": pilot,
            "soc": soc, "limit": limit}


def controller(answers: dict, two: bool = True, **over) -> charger.Controller:
    cfg = copy.deepcopy(CONFIG)
    cfg["tesla"].update(vin=VIN1, name="Black Model Y", paint="black")
    if two:
        cfg["tesla"].update(vin2=VIN2, name2="White Model Y", paint2="white")
    cfg["tesla_api"]["backend"] = "ble"
    charger.Tesla = FakeTesla
    FakeTesla.answers, FakeTesla.awake, FakeTesla.woke, FakeTesla.asked = dict(answers), {}, [], []
    charger.CONTROLLER_STATE_PATH.unlink(missing_ok=True)
    c = charger.Controller(cfg)
    c.settings = settings()
    c.check_zero = lambda: None
    c.last_plant = plant(0, 900, soc=90)
    for k, v in {"car_soc": 70, "car_limit": 70, "car_ready": False, "car_note": "complete, 70% of 70%", **over}.items():
        setattr(c.state, k, v)
    return c


def test_moved_plug_finds_the_other_car() -> None:
    c = controller({VIN1: snap("Disconnected", pilot=0, soc=70), VIN2: snap("Stopped", soc=40, limit=80)})
    c.refresh_car(NOON)
    st = c.state
    assert st.car_vin == VIN2 and c.tesla.vin == VIN2, st.car_vin
    assert st.car_soc == 40 and st.car_ready and st.car_note.startswith("stopped"), st.car_note
    assert st.others[VIN1]["car_note"].startswith("disconnected"), st.others
    cars = c._cars_status()
    assert [x["name"] for x in cars] == ["White Model Y", "Black Model Y"] and cars[0]["active"], cars
    # Plug moved back: the black car is found again, with what was known of it.
    FakeTesla.answers = {VIN1: snap("Stopped", soc=70, limit=70), VIN2: snap("Disconnected", pilot=0, soc=41)}
    c.state.last_car_refresh = 0
    c.refresh_car(NOON + 600)
    assert c.state.car_vin == VIN1 and c.state.others[VIN2]["car_soc"] == 41, c.state


def test_sleeping_other_car_is_woken_at_most_hourly() -> None:
    c = controller({VIN1: snap("Disconnected", pilot=0), VIN2: ASLEEP}, car_soc=50, car_note="disconnected, 50% of 70%")
    c.state.others[VIN2] = {"car_soc": 30, "car_limit": 70}
    c.probe_other_cars(NOON, wake=False)
    assert FakeTesla.woke == [VIN2] and c.state.car_vin == VIN1  # woken, but still asleep in this fake
    c.probe_other_cars(NOON + 600, wake=False)
    assert FakeTesla.woke == [VIN2], FakeTesla.woke  # not again within the hour
    c.probe_other_cars(NOON + 700, wake=True)  # Check car always wakes
    assert FakeTesla.woke == [VIN2, VIN2]
    # A full car is not woken by the hourly rule.
    c = controller({VIN1: snap("Disconnected", pilot=0), VIN2: ASLEEP}, car_note="disconnected, 50% of 70%")
    c.state.others[VIN2] = {"car_soc": 70, "car_limit": 70}
    c.probe_other_cars(NOON, wake=False)
    assert not FakeTesla.woke


def test_other_car_charging_on_the_shed_by_itself_is_adopted() -> None:
    """The plug moved while the black car slept at its limit; the white car started on its own."""
    c = controller({VIN1: ASLEEP, VIN2: snap("Charging", amps=12, volts=120, soc=45)})
    c.last_plant = plant(12, 0, soc=90)
    c.refresh_car(NOON)
    st = c.state
    assert st.car_vin == VIN2 and st.charging and st.amps == 12, st
    assert not st.other_circuit


def test_other_car_on_a_house_circuit_does_not_take_the_shed_plug() -> None:
    c = controller({VIN1: ASLEEP, VIN2: snap("Charging", amps=32, volts=240, pilot=32, soc=45)})
    c.last_plant = plant(12, 0, soc=90)  # something big on the shed, but not the white car
    c.refresh_car(NOON)
    assert c.state.car_vin == VIN1 and not c.state.charging
    assert c.state.others[VIN2]["car_note"].startswith("charging")


def test_away_other_car_is_noted_not_woken() -> None:
    c = controller({VIN1: snap("Disconnected", pilot=0), VIN2: GONE}, car_note="disconnected, 50% of 70%", car_soc=50)
    c.probe_other_cars(NOON, wake=True)
    assert not FakeTesla.woke and c.state.others[VIN2]["car_note"].startswith("away"), c.state.others


def test_one_car_never_probes_and_upgrade_keeps_the_car() -> None:
    c = controller({VIN1: snap("Disconnected", pilot=0)}, two=False)
    assert c.state.car_vin == VIN1
    c.refresh_car(NOON)
    assert FakeTesla.asked == [VIN1], FakeTesla.asked
    # A state file from before two cars: no car_vin, so what it holds is car 1's.
    charger.write_json_atomic(charger.CONTROLLER_STATE_PATH, {"car_soc": 66, "car_note": "stopped, 66% of 70%"})
    cfg = copy.deepcopy(c.config)
    cfg["tesla"].update(vin2=VIN2)
    c2 = charger.Controller(cfg)
    assert c2.state.car_vin == VIN1 and c2.state.car_soc == 66, c2.state


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"{name}: ok")
