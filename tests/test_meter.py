"""Checks for the car-circuit meter (PZEM-016): frames, and what the charger does with its reading.

Run from the app folder:  python3 tests/test_meter.py
"""

from __future__ import annotations

import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bonus import NOON, OTHER, WPA, CONFIG, charger, history, plant  # noqa: E402
from test_circuit import controller  # noqa: E402

import meter  # noqa: E402

HEATER = 1500


class FakeSerial:
    """Answers one PZEM-016 request with a canned reply."""

    def __init__(self, reply: bytes) -> None:
        self.reply, self.pos, self.sent = reply, 0, b""

    def reset_input_buffer(self) -> None:
        pass

    def write(self, data: bytes) -> None:
        self.sent += data

    def flush(self) -> None:
        pass

    def read(self, n: int) -> bytes:
        out = self.reply[self.pos:self.pos + n]
        self.pos += len(out)
        return out

    def close(self) -> None:
        pass


def pzem_reply(address: int, volts: float, amps: float, watts: float, wh: int, hz: float = 60.0, pf: float = 0.99) -> bytes:
    a, w = int(amps * 1000), int(watts * 10)
    regs = [int(volts * 10), a & 0xFFFF, a >> 16, w & 0xFFFF, w >> 16, wh & 0xFFFF, wh >> 16, int(hz * 10), int(pf * 100), 0]
    body = struct.pack(">BBB", address, 4, 20) + struct.pack(">10H", *regs)
    return body + meter.crc16_modbus(body)


def test_frames() -> None:
    dev = meter.Pzem016("/dev/null", 1)
    dev.ser = FakeSerial(pzem_reply(1, 119.6, 7.012, 838.4, 123456))
    r = dev.read()
    # Request: address 1, function 4, register 0, count 10, CRC (the documented frame is 01 04 00 00 00 0A 70 0D).
    assert dev.ser.sent == bytes.fromhex("01 04 00 00 00 0A 70 0D"), dev.ser.sent.hex(" ")
    assert r["volts"] == 119.6 and r["amps"] == 7.012 and r["watts"] == 838.4 and r["wh_total"] == 123456, r
    assert r["hz"] == 60.0 and r["power_factor"] == 0.99 and not r["alarm"]
    # A bad CRC is not a reading.
    bad = bytearray(pzem_reply(1, 120, 1, 120, 1))
    bad[-1] ^= 0xFF
    dev.ser = FakeSerial(bytes(bad))
    try:
        dev.read()
        raise AssertionError("bad CRC accepted")
    except meter.MeterError:
        pass
    # A Modbus exception reply.
    exc = bytes([1, 0x84, 2])
    dev.ser = FakeSerial(exc + meter.crc16_modbus(exc))
    try:
        dev.read()
        raise AssertionError("exception accepted")
    except meter.MeterError as e:
        assert "exception 2" in str(e), e
    # Setup frames.
    dev = meter.Pzem016("/dev/null", 0xF8)
    ack = struct.pack(">BBHH", 0xF8, 6, 2, 3)
    dev.ser = FakeSerial(ack + meter.crc16_modbus(ack))
    dev.set_address(3)
    assert dev.ser.sent[:6] == bytes.fromhex("F8 06 00 02 00 03") and dev.address == 3
    ack = bytes([3, 0x42])
    dev.ser = FakeSerial(ack + meter.crc16_modbus(ack))
    dev.reset_energy()
    assert dev.ser.sent[:2] == bytes.fromhex("03 42")
    print("test_frames: ok")


def test_find_meter_port_prefers_ftdi_and_skips_the_inverter(monkey: bool = True) -> None:
    """Port auto takes an FTDI by-id port only. The reader does not always know the inverter's port
    (boot, reopen after an error), and the inverter's own converter is a CH340, so a plain ttyUSB or a
    CH340 by-id name is never taken on its own: it could be the inverter."""
    ftdi = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A10K-if00-port0"
    ch340 = "/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0"
    saved = meter.list_ports
    try:
        meter.list_ports = lambda: [ch340, ftdi, "/dev/ttyUSB0", "/dev/ttyUSB1"]
        assert meter.find_meter_port() == ftdi
        assert meter.find_meter_port(ftdi) is None  # the FTDI one is the inverter's: wait, never guess the CH340
        meter.list_ports = lambda: [ch340, "/dev/ttyUSB0"]  # the adapter is unplugged, the inverter port is unknown
        assert meter.find_meter_port(None) is None
        assert meter.find_meter_port("/dev/ttyUSB0") is None
    finally:
        meter.list_ports = saved
    print("test_find_meter_port_prefers_ftdi_and_skips_the_inverter: ok")


def _plant(load: float, meter_watts: float | None, age: float = 2.0) -> charger.Plant:
    p = plant(0, 0, soc=90)
    p.load_watts, p.car_meter_watts, p.car_meter_age = load, meter_watts, (None if meter_watts is None else age)
    return p


charger.METER_RECHECK = (0.0, 3)  # no real waiting in the tests


def test_meter_read_before_the_ramp_is_not_another_circuit() -> None:
    """The car just started: its own numbers show the draw, the meter's last reading (taken before the ramp)
    shows nothing. A fresh meter reading decides; a car that is drawing from the outlet is ours."""
    c = controller(charging=False, amps=0)
    c.last_plant = _plant(OTHER, 8.0)
    reads = iter([_plant(OTHER, 8.0), _plant(OTHER + 840, 840.0)])
    c.reader.read = lambda: (next(reads, c.last_plant), "")
    c.tesla.snapshot = lambda: snap(7)
    c.refresh_car(NOON)
    assert not c.state.other_circuit and c.state.charging, c.state
    # Already called another circuit by the meter, then the outlet shows a car's draw: the verdict is dropped.
    c2 = controller(charging=False, amps=0)
    c2.state.other_circuit = "it draws 2151 W but the car outlet meter shows 8 W"
    c2.last_plant = _plant(OTHER + 5700, 5700.0)
    c2.reader.read = lambda: (c2.last_plant, "")
    c2.state.last_car_refresh = NOON - 10  # just asked: only the dropped verdict makes it ask again now
    asked = []
    c2.tesla.snapshot = lambda: asked.append(1) or snap(12)
    c2.refresh_car(NOON)
    assert asked and not c2.state.other_circuit and c2.state.charging, c2.state


def snap(amps: int, state: str = "Charging") -> dict:
    return {"charging_state": state, "amps": amps, "actual_amps": amps if state == "Charging" else 0, "volts": 120,
            "max_amps": 12, "soc": 40, "limit": 70, "request_amps": amps}


def test_meter_tells_the_shed_car_from_a_heater() -> None:
    """Without a meter a 1500 W heater makes a house-plug car look like the shed car; the meter settles it."""
    c = controller(charging=False, amps=0)
    c.last_plant = _plant(OTHER + HEATER, 0.0)  # heater on, car outlet idle
    c.tesla.snapshot = lambda: snap(7)  # car says it charges 7 A at 120 V, 12 A plug
    c.refresh_car(NOON)
    # The shed load carries car-sized watts while the meter sees none: that is an open or misplaced CT clamp,
    # not a house circuit. Said once, as an event, and the shed load decides as if there were no meter: the
    # load fits the car, so it is adopted and stays under the grid rule.
    assert not c.state.other_circuit and c.state.charging and c.state.amps == 7, c.state
    evs = [e for e in history.events(1, 20) if "check the CT clamp" in e["detail"]]
    assert len(evs) == 1, evs
    # Without a car-sized shed load the meter's word stands: the car is on another circuit.
    c1 = controller(charging=False, amps=0)
    c1.last_plant = _plant(OTHER + 200, 0.0)
    c1.tesla.snapshot = lambda: snap(7)
    c1.refresh_car(NOON)
    assert c1.state.other_circuit and "meter shows 0 W" in c1.state.other_circuit and not c1.state.charging, c1.state.other_circuit
    # Now the car outlet draws it: on the shed, adopted and managed.
    c2 = controller(charging=False, amps=0)
    c2.last_plant = _plant(OTHER + HEATER + 7 * WPA, 7 * WPA - 20)
    c2.tesla.snapshot = lambda: snap(7)
    c2.refresh_car(NOON)
    assert not c2.state.other_circuit and c2.state.charging and c2.state.amps == 7, c2.state
    print("test_meter_tells_the_shed_car_from_a_heater: ok")


def test_meter_overrides_the_amp_step_guess() -> None:
    """A wrong steps_other verdict is dropped as soon as the meter sees the car on the outlet."""
    c = controller(charging=True, amps=7, steps_other="the shed load did not follow its amp changes (+10 W for +840 W)", step_fails=2)
    c.last_plant = _plant(OTHER + 7 * WPA, 7 * WPA)
    c.tesla.snapshot = lambda: snap(7)
    c.refresh_car(NOON)
    assert not c.state.steps_other and not c.state.other_circuit and c.state.step_fails == 0, c.state
    # And with a fresh meter no amp-step check is even begun.
    c._log_load(c.last_plant, NOON - 10)
    c._begin_step(7, 12, NOON)
    assert c.step is None
    # Stale meter (reader off for a minute): the old guesses are back, the step check runs again.
    c.last_plant = _plant(OTHER + 7 * WPA, 7 * WPA, age=90)
    c._log_load(c.last_plant, NOON + 50)
    c._begin_step(7, 12, NOON + 60)
    assert c.step is not None
    print("test_meter_overrides_the_amp_step_guess: ok")


def test_meter_feeds_the_budget_and_the_status() -> None:
    cfg = c = controller(charging=True, amps=7)
    settings = c.settings
    # The car really draws 800 W (tapering), not the 840 W asked for: the surplus uses the measured number.
    p = _plant(OTHER + 800, 800)
    p.pv_watts = 2000
    surplus, _assist, _ok, reason = charger.budget(p, c.state, c.config, settings, NOON)
    assert abs(surplus - (2000 - c.config["inverter"]["idle_watts"] - OTHER)) < 1, (surplus, reason)
    # No meter: the old estimate (amps x volts), so "other" comes out 40 W lower.
    p2 = _plant(OTHER + 800, None)
    p2.pv_watts = 2000
    surplus2 = charger.budget(p2, c.state, c.config, settings, NOON)[0]
    assert abs(surplus2 - surplus - 40) < 1, (surplus, surplus2)
    # Car-sized load: from the meter when there is one, even while a heater runs.
    c.last_plant = _plant(OTHER + HEATER, 0.0)
    assert not c._car_sized_load()
    c.last_plant = _plant(OTHER + HEATER, 5 * WPA)
    assert c._car_sized_load()
    # Status carries the measured car watts.
    sunny = _plant(OTHER + 800, 800)
    sunny.pv_watts = 2000
    c.reader.read = lambda: (sunny, "")
    c.refresh_car = lambda now: None
    c.run_once()
    status = charger.load_json(charger.STATUS_PATH)
    assert status["car_watts"] == 800 and status["car_meter_watts"] == 800, status
    print("test_meter_feeds_the_budget_and_the_status: ok")


def test_other_car_probe_takes_our_session_out_of_the_meter() -> None:
    """We charge the black car at 7 A on the shed outlet (meter 840 W). The white car, asked, says it charges
    7 A at 120 V too: that draw is not on the meter (ours is), so it is on a house 120 V outlet."""
    c = controller(charging=True, amps=7)
    c.last_plant = _plant(OTHER + 7 * WPA, 7 * WPA)
    assert c._circuit_mismatch(snap(7), other_car=True).startswith("it draws 840 W but the car outlet meter shows 0 W")
    # Not charging ourselves: the outlet's 840 W is the probed car's.
    c.state.charging, c.state.amps = False, 0
    assert c._circuit_mismatch(snap(7), other_car=True) == ""
    print("test_other_car_probe_takes_our_session_out_of_the_meter: ok")


def test_history_records_measured_car_energy() -> None:
    rec = history.Recorder()
    t0 = 1_800_100_000 - (1_800_100_000 % 300)
    reading = {"pv1_watts": 1000, "pv2_watts": 1000, "pv_watts": 2000, "battery_soc": 80, "battery_volts": 52.4,
               "load_watts": 900, "grid_import_watts": 0, "grid_active": False, "inverter_mode": "B",
               "battery_charge_amps": 5, "battery_discharge_amps": 0}
    status = {"time_epoch": t0, "charging": True, "amps": 7, "tag": "hold7", "policy_ok": True, "battery_mode": "sun_only"}
    for i in range(0, 300, 10):  # measured: 800 W on the car outlet while the charger asked for 7 A (840 W)
        rec.add({**reading, "car_meter_watts": 800, "car_meter_time": t0 + i}, {**status, "time_epoch": t0 + i}, CONFIG, now=t0 + i)
    for i in range(300, 600, 10):  # no meter: the estimate
        rec.add(reading, {**status, "time_epoch": t0 + i}, CONFIG, now=t0 + i)
    rec.close()
    with history._connect(readonly=True) as conn:
        first, second = conn.execute("SELECT * FROM samples WHERE t >= ? ORDER BY t", (t0,)).fetchall()
    assert abs(first["car_wh"] - 800 * 290 / 3600) < 0.1 and abs(first["car_meter_wh"] - first["car_wh"]) < 0.01, dict(first)
    assert first["car_meter_secs"] == 290
    assert abs(second["car_wh"] - 7 * WPA * 300 / 3600) < 0.1 and second["car_meter_wh"] is None, dict(second)
    day = [d for d in history.days(0) if d["day"] == first["day"]][0]
    assert abs(day["car_meter_kwh"] - first["car_meter_wh"] / 1000) < 0.001 and day["car_meter_hours"] > 0, day
    print("test_history_records_measured_car_energy: ok")


if __name__ == "__main__":
    test_frames()
    test_find_meter_port_prefers_ftdi_and_skips_the_inverter()
    test_meter_tells_the_shed_car_from_a_heater()
    test_meter_read_before_the_ramp_is_not_another_circuit()
    print("test_meter_read_before_the_ramp_is_not_another_circuit: ok")
    test_meter_overrides_the_amp_step_guess()
    test_meter_feeds_the_budget_and_the_status()
    test_other_car_probe_takes_our_session_out_of_the_meter()
    test_history_records_measured_car_energy()
    print("all meter tests passed")
