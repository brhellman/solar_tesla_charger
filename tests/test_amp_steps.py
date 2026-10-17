"""Checks for the amp-step check: does the shed load follow the car's amps?

Run from the app folder:  python3 tests/test_amp_steps.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bonus import NOON, OTHER, WPA, charger, plant  # noqa: E402
from test_circuit import controller  # noqa: E402

HEATER = 1500


def snap(amps: int, state: str = "Charging", request: int | None = None) -> dict:
    return {"charging_state": state, "amps": amps, "actual_amps": amps, "volts": 120, "max_amps": 12, "soc": 40,
            "limit": 70, "request_amps": amps if request is None else request}


def step(c: charger.Controller, t: float, action: str, amps: int, load_before: float, load_after: float) -> None:
    """Send a command at t with load_before in the shed, then load_after once the car has the new amps."""
    for dt in (-25, -15, -5):
        c._log_load(_load(load_before), t + dt)
    c.command(charger.Decision(action, amps, 0, "test", action), t)
    for dt in (15, 25, 35):
        c._log_load(_load(load_after), t + dt)
    c.last_plant = _load(load_after)


def _load(watts: float) -> charger.Plant:
    p = plant(0, 0, soc=90)
    p.load_watts = watts
    return p


def test_car_on_the_shed_passes() -> None:
    c = controller(charging=False, amps=0)
    step(c, NOON, "start", 7, OTHER, OTHER + 7 * WPA)
    assert c.step and c.state.last_car_refresh == NOON - 80  # the car is asked again in about 40 s
    c._apply_snapshot(snap(7), NOON + 40)
    assert c.step is None and c.state.step_fails == 0 and not c.state.other_circuit, c.state


def test_house_outlet_with_a_heater_in_the_shed_is_found() -> None:
    """120 V, 12 A plug like the shed outlet, and a 1500 W heater makes the load look car-sized."""
    c = controller(charging=False, amps=0)
    shed = OTHER + HEATER
    step(c, NOON, "start", 7, shed, shed)
    c._apply_snapshot(snap(7), NOON + 40)
    assert c.state.step_fails == 1 and not c.state.other_circuit and c.state.charging, c.state
    step(c, NOON + 300, "set", 11, shed, shed)
    c._apply_snapshot(snap(11), NOON + 340)
    st = c.state
    assert st.step_fails == 2 and st.steps_other and st.other_circuit, st
    assert not st.charging, "not our session: forgotten without a stop"
    # Full amps on that outlet, and it stays "another circuit" though the heater still fools the load test.
    assert ("set", 12) in c.sent, c.sent
    c._apply_snapshot(snap(12), NOON + 400)
    assert c.state.other_circuit
    # Unplugged: forgotten.
    c._apply_snapshot(snap(0, "Disconnected"), NOON + 900)
    assert not c.state.other_circuit and not c.state.steps_other and c.state.step_fails == 0


def test_no_verdict_until_the_car_draws_the_new_amps() -> None:
    c = controller(charging=False, amps=0)
    step(c, NOON, "start", 7, OTHER, OTHER)
    c._apply_snapshot(snap(0, "Starting"), NOON + 40)  # not drawing yet
    assert c.step and c.state.step_fails == 0
    c._apply_snapshot(snap(3), NOON + 60)  # still ramping
    assert c.step and c.state.step_fails == 0


def test_heater_switching_off_mid_check_gives_no_verdict() -> None:
    c = controller(charging=False, amps=0)
    step(c, NOON, "start", 7, OTHER + HEATER, OTHER + HEATER - 500 + 7 * WPA)  # car +840 W while the heater drops 500 W
    c._apply_snapshot(snap(7), NOON + 40)
    assert c.step is None and c.state.step_fails == 0 and not c.state.other_circuit, c.state


def test_small_steps_are_not_checked() -> None:
    c = controller(charging=True, amps=7)
    step(c, NOON, "set", 8, OTHER + 7 * WPA, OTHER + 7 * WPA)  # 120 W: lost in the shed's other loads
    assert c.step is None


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"{name}: ok")
