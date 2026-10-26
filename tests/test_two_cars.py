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
    sent: list[tuple] = []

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
        FakeTesla.sent.append((self.vin, decision.action, decision.amps))
        return "ok"


def snap(state="Stopped", amps=0, volts=0, pilot=12, soc=40, limit=70, request=None):
    return {"charging_state": state, "amps": amps, "actual_amps": amps, "volts": volts, "max_amps": pilot,
            "soc": soc, "limit": limit, "request_amps": amps if request is None else request}


def controller(answers: dict, two: bool = True, **over) -> charger.Controller:
    cfg = copy.deepcopy(CONFIG)
    cfg["tesla"].update(vin=VIN1, name="Black Model Y", paint="black")
    if two:
        cfg["tesla"].update(vin2=VIN2, name2="White Model Y", paint2="white")
    cfg["tesla_api"]["backend"] = "ble"
    charger.Tesla = FakeTesla
    FakeTesla.answers, FakeTesla.awake, FakeTesla.woke, FakeTesla.asked, FakeTesla.sent = dict(answers), {}, [], [], []
    charger.CONTROLLER_STATE_PATH.unlink(missing_ok=True)
    c = charger.Controller(cfg)
    c.settings = settings()
    c.last_plant = plant(0, 900, soc=90)
    c.reader.read = lambda: (c.last_plant, "")  # the grid rule re-reads the inverter between car queries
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


def test_house_circuit_car_never_takes_the_plug_even_when_ours_is_unplugged() -> None:
    """2026-10-23 21:26: the black car was unplugged from the shed while the white car charged at
    32 A / 234 V on the house circuit. The white car was made the plug car and adopted; a stop at the
    house plug was then answered with starts every 10 s. Its own volts and plug say it is not here."""
    c = controller({VIN1: snap("Disconnected", pilot=0, soc=65), VIN2: snap("Charging", amps=32, volts=234, pilot=32, soc=68)},
                   car_note="disconnected, 65% of 70%", car_soc=65, fast=True)
    c.last_plant = plant(0, 0, soc=90)
    c.refresh_car(NOON)
    st = c.state
    assert st.car_vin == VIN1 and not st.charging, (st.car_vin, st.charging)
    assert not FakeTesla.sent, FakeTesla.sent
    assert st.others[VIN2]["car_note"].startswith("charging") and st.others[VIN2]["full_amps_done"]


def test_plug_swap_ends_a_fast_charge() -> None:
    c = controller({VIN1: snap("Disconnected", pilot=0, soc=65), VIN2: snap("Charging", amps=12, volts=120, soc=45)},
                   car_note="disconnected, 65% of 70%", car_soc=65, fast=True)
    charger.FAST_PATH.write_text("fast\n")
    c.last_plant = plant(12, 0, soc=90)
    c.refresh_car(NOON)
    assert c.state.car_vin == VIN2 and not c.state.fast and not charger.FAST_PATH.exists()
    assert c.state.charging and c.state.amps == 12  # adopted on the shed plug; the solar policy takes it from here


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


def test_house_plug_charges_at_full_amps() -> None:
    """The white car charged from the sun at 7 A on the shed; on the 32 A house plug it still asks for 7 A."""
    c = controller({VIN1: snap("Disconnected", pilot=0), VIN2: snap("Charging", amps=7, volts=240, pilot=32, soc=45)},
                   car_vin=VIN2, car_note="stopped, 40% of 70%", car_ready=True)
    c.tesla = FakeTesla(c.config, VIN2)
    c.refresh_car(NOON)
    assert c.state.other_circuit and not c.state.charging, c.state
    assert FakeTesla.sent == [(VIN2, "set", 32)], FakeTesla.sent
    # Once per plug-in: amps lowered in the app afterwards are the owner's business.
    FakeTesla.sent = []
    FakeTesla.answers[VIN2] = snap("Charging", amps=16, volts=240, pilot=32)
    c.state.last_car_refresh = 0
    c.refresh_car(NOON + 300)
    assert not FakeTesla.sent, FakeTesla.sent
    # Unplugged and plugged in again: full amps again.
    FakeTesla.answers[VIN2] = snap("Disconnected", pilot=0)
    c.state.last_car_refresh = 0
    c.refresh_car(NOON + 600)
    assert not c.state.full_amps_done
    FakeTesla.answers[VIN2] = snap("Stopped", pilot=32, request=12)
    c.state.last_car_refresh = 0
    c.refresh_car(NOON + 900)
    assert FakeTesla.sent == [(VIN2, "set", 32)], FakeTesla.sent


def test_full_amps_already_is_not_touched() -> None:
    c = controller({VIN1: snap("Charging", amps=32, volts=240, pilot=32)}, two=False, car_note="stopped, 40% of 70%", car_ready=True)
    c.refresh_car(NOON)
    assert c.state.other_circuit and not FakeTesla.sent and c.state.full_amps_done


def test_parked_car_on_the_house_plug_is_checked_without_waking() -> None:
    """Black car on the shed plug, white car charging on the house circuit at the shed's old 7 A."""
    c = controller({VIN1: snap("Stopped", soc=50), VIN2: snap("Charging", amps=7, volts=240, pilot=32)},
                   car_note="stopped, 50% of 70%", car_ready=True, car_soc=50)
    c.state.others[VIN2] = {"car_note": "disconnected, 40% of 70%"}
    c.refresh_car(NOON)
    assert c.state.car_vin == VIN1, "the house car must not take the shed plug"
    assert FakeTesla.sent == [(VIN2, "set", 32)] and VIN2 not in FakeTesla.woke, (FakeTesla.sent, FakeTesla.woke)
    assert c.state.others[VIN2]["full_amps_done"] and c.state.others[VIN2]["car_note"].startswith("charging")
    # Done for this plug-in: not asked again.
    FakeTesla.asked = []
    c.state.last_car_refresh = NOON + 3000
    c.refresh_car(NOON + 3600)
    assert VIN2 not in FakeTesla.asked, FakeTesla.asked
    # Asleep: not woken, tried again in 30 min.
    c.state.others[VIN2].update(full_amps_done=False, last_parked_check=0)
    FakeTesla.answers[VIN2] = ASLEEP
    c.refresh_car(NOON + 4000)
    assert VIN2 not in FakeTesla.woke and not c.state.others[VIN2]["full_amps_done"]
    # The shed plug itself is still held to the sun: no full-amps command for the car on it.
    assert all(v != VIN1 for v, *_ in FakeTesla.sent), FakeTesla.sent


def test_shed_panel_load_tells_a_house_120v_outlet_from_the_shed() -> None:
    """Same 120 V and 12 A pilot as the shed outlet: only the shed panel's load can tell them apart."""
    # The white car charges on a house 120 V outlet; the shed panel carries only the shed.
    c = controller({VIN1: ASLEEP, VIN2: snap("Charging", amps=12, volts=120, pilot=12, request=7)})
    c.last_plant = plant(4, 0, soc=90)  # something car-sized on the shed, but it is not the white car's 1440 W
    c.state.others[VIN2] = {"car_note": "disconnected"}
    c.refresh_car(NOON)
    assert c.state.car_vin == VIN1 and not c.state.charging, c.state
    assert FakeTesla.sent == [(VIN2, "set", 12)], FakeTesla.sent  # full amps on the house outlet
    # Same car, and the shed panel does carry its draw: it is on the shed outlet, so it takes the plug.
    c = controller({VIN1: ASLEEP, VIN2: snap("Charging", amps=12, volts=120, pilot=12)})
    c.last_plant = plant(12, 0, soc=90)
    c.refresh_car(NOON)
    assert c.state.car_vin == VIN2 and c.state.charging and not c.state.other_circuit, c.state


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"{name}: ok")
