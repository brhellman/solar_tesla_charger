#!/usr/bin/env python3
"""Local Sungold inverter reader and dashboard for a Raspberry Pi.

Two inverter protocols:
- srne (default): the Sungold SPH 8K/10K is made by SRNE. Its USB-B port is
  a CH340 serial converter speaking Modbus RTU at 9600 baud, address 1.
  Both PV inputs, battery, grid, load and the machine state come from
  holding registers (SRNE hybrid inverter Modbus protocol V1.7).
- pi30: Voltronic-style inverters (QPIGS/QMOD) over USB HID (/dev/hidraw0)
  or RS232 at 2400 baud.

Writes live_watts.json to tmpfs for charger.py, and serves a LAN dashboard
where the battery policy can be changed. No Solar Assistant, no cloud.

Grid use is read from the inverter itself: the machine state says whether
the output is on battery (B) or passing the grid through (L), and the mains
charge current says whether the grid is charging the battery.
"""

from __future__ import annotations

import atexit
import getpass
import html
import json
import os
import select
import re
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import http.client
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import common
import forecast
import topoff
import history
import meter
import pi
import tls
import io
import zipfile
from urllib.parse import parse_qs, urlparse

from common import (
    AUTH_PATH,
    CONFIG_BACKUP_PATH,
    METER_PATH,
    BATTERY_MODES,
    CHECK_CAR_PATH,
    CHECK_ZERO_PATH,
    FAST_PATH,
    CONFIG_PATH,
    SESSION_DAYS,
    INVERTER_STATE_PATH,
    LIVE_PATH,
    LOG_PATH,
    NUMERIC_SETTINGS,
    PAUSE_PATH,
    SETTINGS_PATH,
    STATUS_PATH,
    apply_config_update,
    array_watts,
    check_password,
    check_session,
    config_payload,
    list_ports,
    load_config,
    load_json,
    load_settings,
    make_session,
    new_password,
    notify,
    sd_notify,
    set_password,
    tail_lines,
    validate_settings,
    write_json_atomic,
)

HTTP_BIND = os.environ.get("SUNGOLD_HTTP_BIND", "0.0.0.0")
HTTP_PORT = int(os.environ.get("SUNGOLD_HTTP_PORT", "8080"))
HTTPS_PORT = int(os.environ.get("SUNGOLD_HTTPS_PORT", "8443"))  # 0 turns HTTPS off
HTTPS_ON = False  # set by serve() once the certificate is in place
MQTT_ENABLED = os.environ.get("SUNGOLD_MQTT", "0") == "1"
MQTT_HOST = os.environ.get("SUNGOLD_MQTT_HOST", "127.0.0.1")
MQTT_PORT = int(os.environ.get("SUNGOLD_MQTT_PORT", "1883"))
TOPIC = os.environ.get("SUNGOLD_TOPIC", "solar_assistant/inverter_1")

MODES = {"P": "power on", "S": "standby", "L": "line (grid)", "B": "battery", "F": "fault", "H": "power saving"}

# SRNE machine state (register 0x0210) -> name and the PI30-style letter the
# charger understands: B = load on the battery/PV, L = load on the grid.
SRNE_STATES = {
    0: ("power-up delay", "P"),
    1: ("standby", "S"),
    2: ("initialising", "P"),
    3: ("soft start", "P"),
    4: ("line (grid)", "L"),
    5: ("battery", "B"),
    6: ("switching to grid", "L"),
    7: ("switching to battery", "B"),
    8: ("battery activate", "S"),
    9: ("shut down by user", "S"),
    10: ("fault", "F"),
}
SRNE_CHARGE_STATES = {0: "not charging", 1: "quick charge", 2: "constant voltage", 3: "boost", 4: "float", 6: "Li activate"}

# SRNE fault/alarm codes (manual section 7.1; 59 seen in the field), shown on the
# inverter's screen and reported in registers 0x0204-0x0207.
SRNE_FAULTS = {
    1: "battery under-voltage alarm (setting 14)", 2: "battery discharge over-current (software)",
    3: "battery disconnected", 4: "battery under-voltage: discharge stopped", 5: "battery over-current (hardware)",
    6: "battery charge over-voltage", 7: "bus over-voltage (hardware)", 8: "bus over-voltage (software)",
    9: "PV over-voltage", 10: "PV boost over-current (software)", 11: "PV boost over-current (hardware)",
    12: "internal communication error", 13: "bypass overload", 14: "inverter overload", 15: "AC over-current (hardware)",
    16: "internal PWM shutdown request", 17: "inverter output short circuit", 18: "bus soft start failed",
    19: "PV charger over-temperature", 20: "inverter over-temperature", 21: "fan failure", 22: "EEPROM error",
    23: "model number error", 24: "bus voltage imbalance", 25: "bus short circuit", 26: "inverter output fed back to the bypass",
    28: "grid phase error", 29: "bus low voltage", 30: "battery charge below alarm level (setting 58)",
    31: "battery charge below 5%", 32: "battery low: discharge stopped (setting 59)", 34: "CAN communication fault",
    35: "parallel address error", 36: "balance current over-current", 37: "parallel current sharing error",
    38: "parallel battery voltage mismatch", 39: "parallel AC source mismatch", 40: "parallel sync error",
    41: "inverter DC voltage error", 42: "firmware version mismatch", 43: "parallel line contact error",
    44: "serial number error", 45: "split-phase mode setting error", 56: "low insulation resistance",
    57: "leakage current overload", 58: "battery BMS communication lost", 59: "battery BMS: charging disabled (full)",
    60: "battery BMS under-temperature", 61: "battery BMS over-temperature", 62: "battery BMS over-current",
    63: "battery BMS under-voltage", 64: "battery BMS over-voltage",
}
# Low-battery and full-battery notices: normal while the shed runs the battery
# down (the grid takes over). Every other code is something really wrong.
SRNE_INFO_FAULTS = frozenset({1, 4, 30, 31, 32, 59})


# Inverter menu settings shown read-only on the Pi tab: (menu item, name, register, kind).
# kind: "V" = 0.1 V of a 12 V battery (times system volts / 12, from 0xE003), "A" = 0.1 A, "%" = percent, "s" = seconds, or a dict of choices.
SRNE_SETTINGS: list[tuple[str, str, str, Any]] = [
    ("01", "Output priority", "E204", {0: "SOL (solar first)", 1: "UTI (grid first)", 2: "SBU (solar, battery, grid)"}),
    ("06", "Charge priority", "E20F", {0: "CSO (solar first)", 1: "CUB (grid first)", 2: "SNU (solar + grid)", 3: "OSO (solar only)"}),
    ("07", "Max charge current", "E20A", "A"),
    ("08", "Battery type", "E004", {0: "USE (user-defined)", 1: "SLD", 2: "FLD", 3: "GEL", 6: "L14", 7: "L15", 8: "L16", 13: "N13", 14: "N14"}),
    ("28", "Grid charge current limit", "E205", "A"),
    ("04", "Battery to grid below", "E01B", "V"),
    ("05", "Grid back to battery above", "E022", "V"),
    # Charging. With battery type USE these are the lead-acid style stages; with a lithium type the
    # inverter reads 0xE008 as the overcharge stop and 0xE009 as where charging resumes.
    ("", "Charge voltage limit (hard cap)", "E006", "V"),
    ("", "Boost (bulk) voltage", "E008", "V"),
    ("", "Float voltage", "E009", "V"),
    ("", "Boost return voltage", "E00A", "V"),
    ("", "Boost time", "E012", "min"),
    ("", "Equalize voltage", "E007", "V"),
    ("", "Temperature compensation", "E014", "mV/\u00b0C per 2 V"),
    ("14", "Low voltage alarm", "E00C", "V"),
    ("12", "Over-discharge shutdown (delayed)", "E00D", "V"),
    ("13", "Over-discharge delay", "E010", "s"),
    ("15", "Discharge limit (instant shutdown)", "E00E", "V"),
    ("35", "Output back on above", "E00B", "V"),
    ("25", "Buzzer alarm", "E210", {0: "off", 1: "on"}),
    ("23", "Overload auto restart", "E20D", {0: "off", 1: "on"}),
    ("24", "Over-temperature auto restart", "E20E", {0: "off", 1: "on"}),
    ("58", "Low battery alarm (SOC)", "E01E", "%"),
    ("59", "Stop discharge at (SOC)", "E00F", "%"),
    ("60", "Stop charge at (SOC)", "E01D", "%"),
    ("61", "Switch to grid at (SOC)", "E01F", "%"),
    ("62", "Back to battery at (SOC)", "E020", "%"),
    ("", "Output phase mode", "E21E", {0: "parallel", 1: "three-phase", 2: "split phase (120/240)"}),
]


def describe_settings(regs: dict[str, int]) -> list[dict[str, Any]]:
    out = []
    scale = (regs.get("E003") or 12) / 12  # 48 V system: x4
    for menu, name, reg, kind in sorted(SRNE_SETTINGS, key=lambda r: r[0] or "99"):
        raw = regs.get(reg)
        if raw is None:
            continue
        if isinstance(kind, dict):
            value = kind.get(raw, f"unknown ({raw})")
        elif kind == "V":
            value = f"{raw / 10 * scale:.1f} V"
        elif kind == "A":
            value = f"{raw / 10:.0f} A"
        elif kind == "%":
            value = f"{raw & 0xFF} %"  # 0xE00F may pack two percentages; the low byte is the menu value
        else:
            value = f"{raw} {kind}"
        out.append({"menu": menu, "name": name, "value": value, "reg": reg, "raw": raw})
    return out


LITHIUM_TYPES = {6, 7, 8, 13, 14}  # L14, L15, L16, N13, N14 on the battery type menu


def battery_checks(regs: dict[str, int], config: dict[str, Any]) -> list[dict[str, str]]:
    """The inverter's charge settings against the battery bank in config.json (the Cubix 100 defaults:
    LiFePO4 16S, 58.4 V absolute max, 50 A recommended and 100 A max per battery). Each entry is
    {"level": "warn" | "info", "text": ...}; nothing here is ever written to the inverter."""
    bat = config.get("batteries", {})
    count = int(bat.get("count") or 1)
    vmax = float(bat.get("max_charge_volts") or 58.4)
    amps_rec = float(bat.get("charge_amps_each") or 50) * count
    amps_max = float(bat.get("max_charge_amps_each") or 100) * count
    scale = (regs.get("E003") or 12) / 12
    volts = lambda reg: regs[reg] / 10 * scale if reg in regs else None  # noqa: E731
    out: list[dict[str, str]] = []

    def add(level: str, text: str) -> None:
        out.append({"level": level, "text": text})

    lithium = regs.get("E004") in LITHIUM_TYPES
    cap, boost, flt = volts("E006"), volts("E008"), volts("E009")
    if not lithium and regs.get("E014"):
        add("warn", f"Temperature compensation is {regs['E014']} mV/\u00b0C per 2 V cell (0xE014). That is for lead-acid: in a cold shed it "
                    f"raises the charge targets by about {regs['E014'] * 24 * 20 / 1000:.1f} V at 5 \u00b0C"
                    + (f", leaving only the {cap:.1f} V cap between the battery and it" if cap is not None else "") + ". LiFePO4 wants 0.")
    if cap is not None and cap > vmax:
        add("warn", f"The charge voltage cap is {cap:.1f} V, above the battery's {vmax:.1f} V maximum.")
    if boost is not None and cap is not None and boost > cap + 0.05:
        gentle = 56.8 <= cap <= 57.6
        add("info", f"Boost is set to {boost:.1f} V but the {cap:.1f} V cap stops it first, so charging ends near {cap:.1f} V "
                    f"({cap / 16:.2f} V per cell)" + (", inside the 3.55 to 3.60 V per cell that fills LiFePO4 gently. Setting boost to the "
                    "same value would make that explicit." if gentle else ". 56.8 to 57.6 V (3.55 to 3.60 V per cell) fills LiFePO4 with less strain."))
    if not lithium and flt is not None and flt > 55.2:
        held = min(flt, cap) if cap is not None else flt
        add("warn", f"Float is {flt:.1f} V" + (f" (capped at {held:.1f} V)" if held < flt else "") + f": {held / 16:.2f} V per cell. If the "
                    "inverter holds that all afternoon it wears LiFePO4; 54.0 to 54.4 V (3.375 to 3.40 V per cell) keeps it topped up gently.")
    charge = regs.get("E20A")
    if charge is not None and charge / 10 > amps_rec:
        add("warn" if charge / 10 > amps_max else "info",
            f"Max charge current is {charge / 10:.0f} A; {count} batteries are rated {amps_rec:.0f} A recommended, {amps_max:.0f} A max. "
            f"Your panels and the {regs.get('E205', 0) / 10:.0f} A grid charger cannot reach it today, but it is the only cap if more panels go up.")
    grid_charge = regs.get("E205")
    if grid_charge is not None and grid_charge / 10 > amps_rec:
        add("warn", f"Grid charge current is {grid_charge / 10:.0f} A, above the {amps_rec:.0f} A recommended for {count} batteries.")
    to_grid = volts("E01B")
    if to_grid is not None and to_grid >= float(bat.get("hard_stop_volts") or 48):
        add("warn", f"Battery-to-grid voltage {to_grid:.1f} V is not below the charger's hard stop ({bat.get('hard_stop_volts')} V): "
                    "the inverter could switch the car onto the grid before the Pi stops it.")
    back = regs.get("E020")
    if back is not None and back >= 95 and regs.get("E20F") in (1, 2):
        add("info", f"Once the battery drops to {regs.get('E01F', '?')} % the inverter takes the grid and stays there until the battery "
                    f"is back to {back} % (menu 62), charging it from the grid in the meantime. That is about "
                    f"{(back - (regs.get('E01F') or 10)) / 100 * count * float(bat.get('amp_hours_each') or 100) * float(bat.get('nominal_volts') or 51.2) / 1000:.0f} kWh "
                    "bought each time, some of which the next day's sun could have supplied. A lower setting lets the sun finish the job.")
    return out


def parse_srne_faults(regs: tuple[int, ...]) -> list[dict[str, Any]]:
    """0x0204-0x0207 (up to 4 active codes, 0 = empty slot) -> [{code, text, serious}]."""
    out: list[dict[str, Any]] = []
    for code in regs:
        if code and code not in (f["code"] for f in out):
            out.append({"code": code, "text": SRNE_FAULTS.get(code, f"unknown code {code}"), "serious": code not in SRNE_INFO_FAULTS})
    return out


# ---------------------------------------------------------------- SRNE Modbus RTU


crc16_modbus = meter.crc16_modbus  # the PZEM-016 car-circuit meter speaks the same Modbus RTU


class ModbusError(RuntimeError):
    pass


class SrneInverter:
    """Sungold SPH / SRNE ASF over the USB-B port: Modbus RTU, 9600 8N1, function 3.

    The firmware wants a short quiet gap between requests and does not answer
    at all (no exception) for some register spans, so every block is read on
    its own with a retry.

    The inverter's built-in CH340 stalls its USB read endpoint every few
    seconds ("urb stopped: -32" in the kernel log). The kernel then reads
    nothing more from that open file, so the port is reopened before every
    poll and between retries; opening is cheap and always clears it.
    """

    def __init__(self, port: str, address: int = 1, baud: int = 9600) -> None:
        self.port = port
        self.address = address
        self.baud = baud
        self.ser: Any = None
        self.pv2_supported = True
        self.l2_supported = True
        self.l2_note = ""
        self.temps_retry_at = 0.0  # 0x0220.. temperatures; backed off 10 min when the firmware refuses them
        self.faults_retry_at = 0.0  # 0x0204.. fault codes; same back-off (some firmware keeps this range for a debug tool)
        self.faults_supported = True
        self.settings: dict[str, Any] = {}  # menu settings blocks (0xE000.., 0xE200..), read every 10 min, read-only
        self.settings_at = 0.0

    def open(self) -> None:
        import serial

        self.ser = serial.Serial(self.port, self.baud, timeout=0.1, write_timeout=1, exclusive=True)

    def close(self) -> None:
        if self.ser is not None:
            self.ser.close()
            self.ser = None

    def reopen(self) -> None:
        self.close()
        self.open()

    def read(self, start: int, count: int, retries: int = 2) -> tuple[int, ...]:
        if self.ser is None:
            self.open()
        request = struct.pack(">BBHH", self.address, 3, start, count)
        request += crc16_modbus(request)
        want = 5 + 2 * count
        last = "no reply"
        for attempt in range(retries + 1):
            if attempt:
                self.reopen()  # a stalled USB read pipe only recovers on reopen
            time.sleep(0.05)  # inter-frame silence the SRNE firmware needs
            self.ser.reset_input_buffer()
            self.ser.write(request)
            self.ser.flush()
            buf = b""
            deadline = time.monotonic() + 0.8
            while time.monotonic() < deadline and len(buf) < want:
                buf += self.ser.read(want - len(buf))
                if len(buf) >= 5 and buf[1] & 0x80:
                    break
            if len(buf) >= 5 and buf[1] & 0x80 and buf[:5][-2:] == crc16_modbus(buf[:3]):
                raise ModbusError(f"exception {buf[2]} reading 0x{start:04X}x{count}")
            if len(buf) == want and buf[-2:] == crc16_modbus(buf[:-2]) and buf[0] == self.address:
                return struct.unpack(f">{count}H", buf[3:-2])
            last = f"{len(buf)} bytes {buf[:12].hex(' ')}" if buf else "no reply"
        raise ModbusError(f"0x{start:04X}x{count}: {last}")

    def poll(self) -> dict[str, Any]:
        self.reopen()
        # Block A: battery, PV1, charge state, PV2 (0x0100-0x0111).
        try:
            a = self.read(0x0100, 18 if self.pv2_supported else 15)
        except ModbusError as exc:
            if self.pv2_supported and "exception 2" in str(exc):
                self.pv2_supported = False  # single-MPPT firmware
                a = self.read(0x0100, 15)
            else:
                raise
        machine = self.read(0x0210, 1)[0]
        b = self.read(0x0212, 14)  # bus, grid, inverter output, load (L1), mains charge current
        l2: tuple[int, ...] = ()
        if self.l2_supported:
            try:
                l2 = self.read(0x022A, 13)
                self.l2_note = ""
            except ModbusError as exc:
                self.l2_note = f"L2 leg not reported ({exc})"[:120]
                if "exception" in str(exc):
                    self.l2_supported = False
        temps: tuple[int, ...] = ()
        if time.monotonic() >= self.temps_retry_at:
            try:
                temps = self.read(0x0220, 3)
            except ModbusError:
                self.temps_retry_at = time.monotonic() + 600
        state = parse_srne(a, machine, b, l2, self.pv2_supported, temps)
        state["faults"] = None  # None = not read this poll; [] = read, none active
        if self.faults_supported and time.monotonic() >= self.faults_retry_at:
            try:
                state["faults"] = parse_srne_faults(self.read(0x0204, 4, retries=0))
            except ModbusError as exc:
                if "exception" in str(exc):
                    self.faults_supported = False  # the firmware refuses the range: stop asking
                self.faults_retry_at = time.monotonic() + 600
        if time.monotonic() >= self.settings_at:
            self.settings_at = time.monotonic() + 600
            self.read_settings()
        state["inverter_settings"] = self.settings or None
        return state

    def read_settings(self) -> None:
        """The menu settings, raw, 16 registers at a time; a chunk the firmware
        does not answer is left out. Never written: the panel stays the only way to change them."""
        regs: dict[str, int] = {}
        for base in (0xE000, 0xE200):
            for start in range(base, base + 0x40, 0x10):
                try:
                    for i, value in enumerate(self.read(start, 0x10, retries=0)):
                        regs[f"{start + i:04X}"] = value
                except ModbusError:
                    continue
        if regs:
            self.settings = {"read_at": time.time(), "regs": regs, "named": describe_settings(regs)}
            try:
                self.settings["checks"] = battery_checks(regs, load_config())
            except Exception as exc:  # a check must never stop the reader
                self.settings["checks"] = [{"level": "info", "text": f"battery checks failed: {exc}"}]


def _signed(value: int) -> int:
    return value - 0x10000 if value & 0x8000 else value


def parse_srne(a: tuple[int, ...], machine: int, b: tuple[int, ...], l2: tuple[int, ...], pv2: bool = True,
               temps: tuple[int, ...] = ()) -> dict[str, Any]:
    """Register blocks -> the same state dict parse_qpigs makes.

    a: 0x0100.. SOC, batt V*10, batt A*10 (signed, + = charging), temps, load DC,
       PV1 V*10, A*10, W, -, charge state, min/max, charge W, PV2 V*10, A*10, W
    b: 0x0212.. bus V*10, grid V*10, A*10, Hz*100, out V*10, A*10, Hz*100,
       load A*10, -, load W, load VA, -, mains charge A*10, load %
    l2: 0x022A.. grid V L2, -, out V L2, -, out A L2, -, load A L2, -, load W L2, -, load VA L2, -, load % L2
    temps: 0x0220.. DC-DC, DC-AC, transformer module temperatures, 0.1 C signed (empty when not
           answered). 0x0223 is documented as ambient but this firmware reports a constant 120.0 there.
    """
    soc = a[0] & 0xFF
    batt_v = a[1] * 0.1
    batt_a = _signed(a[2]) * 0.1
    pv1_v, pv1_a, pv1_w = a[7] * 0.1, a[8] * 0.1, float(a[9])
    charge_state = a[11]
    charge_w = float(a[14])  # total battery charge power, PV and mains
    if pv2 and len(a) >= 18:
        pv2_v, pv2_a, pv2_w = a[15] * 0.1, a[16] * 0.1, float(a[17])
    else:
        pv2_v = pv2_a = pv2_w = None
    name, letter = SRNE_STATES.get(machine, (f"state {machine}", "S"))
    grid_v, grid_a = b[1] * 0.1, b[2] * 0.1
    out_v = b[4] * 0.1
    load_w = float(b[9]) + (float(l2[8]) if len(l2) >= 13 else 0.0)
    mains_charge_a = b[12] * 0.1
    # The Sungold firmware sits in "state 3" while inverting normally, so the
    # state number is not trusted for the grid rule. Measured grid current and
    # mains charge current are: the grid is in use when it carries power.
    ac_charging = mains_charge_a > 0.5 and grid_v > 50
    grid_w = grid_v * grid_a
    grid_to_batt = mains_charge_a * batt_v if ac_charging else 0.0
    line_mode = grid_w - grid_to_batt > 50  # grid power beyond battery charging = load on the grid
    if machine == 10:
        letter = "F"
    elif line_mode:
        letter = "L"
    elif out_v > 80:
        letter = "B"  # output live and the grid carrying nothing: load on PV/battery
    else:
        letter = "S"
    if letter in ("B", "L", "F"):
        name = {"B": "battery", "L": "line (grid)", "F": "fault"}[letter]
    grid_import = max(grid_w, grid_to_batt + (load_w if line_mode else 0.0))
    # Battery current sign differs between firmwares (this one reports charging
    # as negative), so charging is taken from the charge power register.
    if charge_w > 0:
        charge_amps, discharge_amps = charge_w / batt_v if batt_v > 1 else 0.0, 0.0
    else:
        charge_amps, discharge_amps = 0.0, abs(batt_a)
    pv_w = pv1_w + (pv2_w or 0.0)
    degrees = [round(_signed(t) * 0.1, 1) for t in temps[:3]]
    degrees = [d if -40 <= d <= 150 else None for d in degrees]
    modules = [d for d in degrees if d is not None]
    return {
        "pv_watts": max(0.0, pv_w),
        "pv1_watts": max(0.0, pv1_w),
        "pv1_voltage": pv1_v,
        "pv1_current": pv1_a,
        "pv2_watts": None if pv2_w is None else max(0.0, pv2_w),
        "pv2_voltage": pv2_v,
        "pv2_current": pv2_a,
        "pv2_status": "ok" if pv2_w is not None else "single-MPPT firmware",
        "battery_soc": soc if 0 < soc <= 100 else None,
        "battery_volts": batt_v,
        "load_watts": load_w,
        "grid_import_watts": grid_import,
        "grid_active": line_mode or ac_charging,
        "inverter_mode": letter,
        "inverter_mode_name": name,
        "ac_charging": ac_charging,
        "grid_voltage": grid_v,
        "battery_charge_amps": charge_amps,
        "battery_discharge_amps": discharge_amps,
        "status_bits": f"state {machine} charge {SRNE_CHARGE_STATES.get(charge_state, charge_state)} load {b[13]}% out {out_v:.0f}V grid {grid_w:.0f}W",
        "output_voltage": out_v,
        "grid_watts": grid_w,
        "charge_watts": charge_w,
        "load_l1_watts": float(b[9]),
        "load_l2_watts": float(l2[8]) if len(l2) >= 13 else None,
        "inverter_temp_c": max(modules) if modules else None,  # hottest module
        "temps_c": degrees,
        "time": datetime.now().isoformat(timespec="seconds"),
        "time_epoch": time.time(),
    }


# ---------------------------------------------------------------- Voltronic PI30


def crc16_xmodem(data: bytes) -> int:
    """CRC-16/XMODEM, which is what Voltronic PI30 firmware uses."""
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


def crc_bytes(data: bytes) -> bytes:
    crc = crc16_xmodem(data)
    out = bytearray([(crc >> 8) & 0xFF, crc & 0xFF])
    # PI30 bumps CRC bytes that would collide with '(', CR or LF.
    for i, value in enumerate(out):
        if value in (0x28, 0x0D, 0x0A):
            out[i] = value + 1
    return bytes(out)


def build_command(cmd: str) -> bytes:
    raw = cmd.encode("ascii")
    return raw + crc_bytes(raw) + b"\r"


def check_reply(cmd: str, reply: bytes, check_crc: bool = True) -> str:
    """Return the text between '(' and the CRC, or raise."""
    reply = reply.replace(b"\x00", b"")
    if b"\r" not in reply or b"(" not in reply:
        raise RuntimeError(f"no reply to {cmd}: {reply[:40]!r}")
    frame = reply[reply.index(b"(") : reply.index(b"\r")]
    if frame.startswith(b"(NAK"):
        raise RuntimeError(f"inverter refused {cmd} (NAK)")
    body, crc = frame[:-2], frame[-2:]
    if check_crc and crc_bytes(body) != crc:
        raise RuntimeError(f"bad CRC on {cmd} reply; turn off the CRC check in Settings if this firmware never sends one")
    return body[1:].decode("ascii", errors="replace")


def parse_qpigs(payload: str, mode: str | None) -> dict[str, Any]:
    """PI30 QPIGS fields:
    0 grid V, 1 grid Hz, 2 out V, 3 out Hz, 4 out VA, 5 out W, 6 load %, 7 bus V,
    8 batt V, 9 batt charge A, 10 batt %, 11 temp, 12 PV A, 13 PV V, 14 SCC V,
    15 batt discharge A, 16 status bits b7..b0, 17-18 misc, 19 PV charging W
    """
    parts = payload.split()
    if len(parts) < 17:
        raise ValueError(f"short QPIGS ({len(parts)} fields): {payload[:80]}")

    def f(i: int) -> float:
        try:
            return float(parts[i])
        except (IndexError, ValueError):
            return 0.0

    grid_v, out_w, batt_v, charge_a, soc = f(0), f(5), f(8), f(9), f(10)
    pv_a, pv_v = f(12), f(13)
    pv_w = f(19) if len(parts) > 19 else 0.0
    if pv_w <= 0 and pv_v > 20 and pv_a > 0:
        pv_w = pv_v * pv_a
    flags = parts[16]
    ac_charging = len(flags) == 8 and flags[7] == "1"  # b0: utility is charging the battery

    line_mode = mode == "L"
    if line_mode:
        grid_import = out_w  # output is the grid passed through
    elif ac_charging:
        grid_import = max(1.0, charge_a * batt_v)
    else:
        grid_import = 0.0

    return {
        "pv_watts": max(0.0, pv_w),  # all inputs; QPIGS2 adds PV2 to this in the loop
        "pv1_watts": max(0.0, pv_w),
        "pv1_voltage": pv_v,
        "pv1_current": pv_a,
        "pv2_watts": None,  # filled in from QPIGS2 when the inverter answers it
        "pv2_voltage": None,
        "pv2_current": None,
        "pv2_status": "",
        "battery_soc": soc if 0 < soc <= 100 else None,
        "battery_volts": batt_v,
        "load_watts": out_w,
        "grid_import_watts": grid_import,
        "grid_active": line_mode or ac_charging,
        "inverter_mode": mode,
        "inverter_mode_name": MODES.get(mode or "", "unknown"),
        "ac_charging": ac_charging,
        "grid_voltage": grid_v,
        "battery_charge_amps": charge_a,
        "battery_discharge_amps": f(15),
        "status_bits": flags,
        "time": datetime.now().isoformat(timespec="seconds"),
        "time_epoch": time.time(),
    }


def find_port(protocol: str = "srne", avoid: str | None = None) -> str | None:
    """SRNE: the USB-B port is a serial converter. PI30: USB-B HID first, then serial.

    avoid is the car-circuit meter's port when one is named in config. An FTDI adapter (the meter's
    RS485 link) is taken last, so the inverter's own converter wins when both are plugged in."""
    order = ("/dev/ttyUSB", "/dev/ttyACM") if protocol == "srne" else ("/dev/hidraw", "/dev/ttyUSB", "/dev/ttyACM")
    skip = os.path.realpath(avoid) if avoid else None
    ports = list_ports()
    # Kernel names (ttyUSB0/1) swap between boots, so judge each device by its stable by-id name.
    ftdi = {os.path.realpath(p) for p in ports if p.startswith("/dev/serial/by-id/") and "FTDI" in p.upper()}
    by_id = {os.path.realpath(p): p for p in ports if p.startswith("/dev/serial/by-id/")}
    devices = []
    for p in ports:
        real = os.path.realpath(p)
        if real != skip and real not in devices:
            devices.append(real)
    devices.sort(key=lambda real: real in ftdi)
    for prefix in order:
        for real in devices:
            if real.startswith(prefix):
                return by_id.get(real, real)
    return None


def parse_qpigs2(payload: str) -> dict[str, float]:
    """PI30 QPIGS2 on dual-MPPT firmware: PV2 current A, PV2 voltage V, PV2 charging W (then extras)."""
    parts = payload.split()
    if len(parts) < 2:
        raise ValueError(f"short QPIGS2: {payload[:40]}")
    try:
        pv_a, pv_v = float(parts[0]), float(parts[1])
        pv_w = float(parts[2]) if len(parts) > 2 else 0.0
    except ValueError:
        raise ValueError(f"odd QPIGS2 reply: {payload[:40]}") from None
    if pv_w <= 0 and pv_v > 20 and pv_a > 0:
        pv_w = pv_v * pv_a
    return {"pv2_watts": max(0.0, pv_w), "pv2_voltage": pv_v, "pv2_current": pv_a}


class Inverter:
    """USB-B (HID, 8-byte reports) or RS232 serial at 2400 baud."""

    def __init__(self, port: str, check_crc: bool = True) -> None:
        self.port = port
        self.check_crc = check_crc
        self.hid = port.startswith("/dev/hidraw")
        self.fd: int | None = None
        self.ser: Any = None

    def open(self) -> None:
        if self.hid:
            self.fd = os.open(self.port, os.O_RDWR | os.O_NONBLOCK)
        else:
            import serial

            self.ser = serial.Serial(self.port, 2400, timeout=0.2, exclusive=True)

    def query(self, cmd: str) -> str:
        if self.fd is None and self.ser is None:
            self.open()
        frame = build_command(cmd)
        buf = b""
        deadline = time.monotonic() + 3
        if self.hid:
            assert self.fd is not None
            try:
                while os.read(self.fd, 64):  # drop anything stale
                    pass
            except BlockingIOError:
                pass
            for i in range(0, len(frame), 8):
                os.write(self.fd, frame[i : i + 8].ljust(8, b"\x00"))
            # select() wakes the moment a report arrives, instead of polling.
            while b"\r" not in buf:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([self.fd], [], [], remaining)[0]:
                    break
                try:
                    chunk = os.read(self.fd, 64)
                except BlockingIOError:
                    continue
                if not chunk:  # EOF: the cable was pulled
                    raise RuntimeError(f"{self.port} closed (cable unplugged?)")
                buf += chunk
        else:
            self.ser.reset_input_buffer()
            self.ser.write(frame)
            while time.monotonic() < deadline and b"\r" not in buf:
                buf += self.ser.read(128)
        return check_reply(cmd, buf, self.check_crc)

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        if self.ser is not None:
            self.ser.close()
            self.ser = None


class Mqtt:
    """Optional, for Home Assistant. One long-lived connection, not one per reading."""

    def __init__(self) -> None:
        import paho.mqtt.client as mqtt

        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
        self.client.loop_start()

    def publish(self, state: dict[str, Any]) -> None:
        for key, field in (
            ("pv_power", "pv_watts"),
            ("battery_state_of_charge", "battery_soc"),
            ("battery_voltage", "battery_volts"),
            ("load_power", "load_watts"),
            ("grid_power", "grid_import_watts"),
        ):
            if state.get(field) is not None:
                self.client.publish(f"{TOPIC}/{key}/state", str(round(float(state[field]), 1)))


LIVE_KEYS = (
    "pv_watts", "battery_soc", "battery_volts", "load_watts",
    "grid_import_watts", "grid_active", "inverter_mode", "time_epoch",
    "charge_watts", "battery_charge_amps", "battery_discharge_amps",  # the bonus probe watches the battery's net power
    "car_meter_watts", "car_meter_time", "car_meter_volts", "car_meter_amps",  # the car-circuit meter, when there is one
)  # fmt: skip


def write_files(state: dict[str, Any]) -> None:
    write_json_atomic(LIVE_PATH, {k: state.get(k) for k in LIVE_KEYS})
    write_json_atomic(INVERTER_STATE_PATH, state, indent=None)


# ---------------------------------------------------------------- dashboard

STATIC_DIR = Path(__file__).resolve().parent / "static"  # the dashboard pages: index.html, login.html, setup.html
_pages: dict[str, tuple[int, str]] = {}


def page(name: str) -> str:
    """One of the dashboard pages from static/, re-read when the file changes (so an edit shows on reload)."""
    path = STATIC_DIR / name
    mtime = path.stat().st_mtime_ns
    cached = _pages.get(name)
    if cached is None or cached[0] != mtime:
        cached = (mtime, path.read_text(encoding="utf-8"))
        _pages[name] = cached
    return cached[1]

# Home Screen web app: manifest and icons. Served without login so Safari can
# fetch them when the app is added, and so the tab icon shows on the login page.
ICON_DIR = Path(__file__).resolve().parent / "icons"
MANIFEST = json.dumps({
    "name": "Shed solar", "short_name": "Shed solar", "start_url": "/", "scope": "/", "display": "standalone",
    "background_color": "#0c2340", "theme_color": "#0c2340",
    "icons": [{"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
              {"src": "/apple-touch-icon.png", "sizes": "180x180", "type": "image/png"},
              {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
}).encode()
STATIC = {  # url -> (file in icons/, content type)
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/favicon-32.png": ("favicon-32.png", "image/png"),
    "/favicon-64.png": ("favicon-64.png", "image/png"),
    "/favicon.ico": ("favicon-64.png", "image/png"),  # browsers ask for this on their own when bookmarking
}

# Add-ons: other services on this Pi, each shown as one more tab. Nothing of an add-on lives in
# this project: it drops addons/<name>.json here (see README, "Add-ons") and keeps its own page.
# The dashboard passes /addon/<name>/... through to it, behind the dashboard's login and HTTPS.
ADDONS_DIR = Path(__file__).resolve().parent / "addons"


def addons() -> dict[str, dict[str, Any]]:
    """The add-ons registered in addons/, by name. Read on every use, so one can be added or removed live."""
    found: dict[str, dict[str, Any]] = {}
    for path in sorted(ADDONS_DIR.glob("*.json")):
        data = load_json(path)
        url = urlparse(str(data.get("url", ""))) if isinstance(data, dict) else None
        # Only a plain http service on this Pi itself: the proxy must never be a way to reach anything else.
        if not url or url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost"} or not re.fullmatch(r"[a-z0-9-]{1,30}", path.stem):
            continue
        style = data.get("style") if isinstance(data.get("style"), dict) else {}
        found[path.stem] = {
            "url": f"http://{url.netloc}",
            "label": str(data.get("label") or path.stem)[:30],
            "short_label": str(data.get("short_label") or "")[:12],
            "style": {k: str(v)[:80] for k, v in style.items() if re.fullmatch(r"--[\w-]{1,40}", k)},
        }
    return found


COOKIE = "solar_session"
LOGIN_LOCK = threading.Lock()  # one guess at a time, one second per wrong guess


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b"{}"


def topoff_now() -> dict[str, Any]:
    """The battery top-off estimate for the Live tab, or {} if it cannot be made."""
    try:
        return topoff.estimate(load_json(INVERTER_STATE_PATH, {}) or {}, load_json(STATUS_PATH, {}) or {}, load_config())
    except Exception as exc:  # a summary line must never break the Today card
        print(f"top-off estimate failed: {exc}", flush=True)
        return {}


def settings_payload() -> dict[str, Any]:
    config = load_config()
    settings = load_settings(config)
    return {
        "settings": settings,
        "problem": common.SETTINGS_PROBLEM,  # '' or why settings.json is not in force
        "ports": list_ports(),
        "modes": BATTERY_MODES,
        "fields": {k: {"label": v[3], "min": v[1], "max": v[2]} for k, v in NUMERIC_SETTINGS.items()},
        "system": config_payload(config),
    }


def _query_str(path: str, key: str, default: str) -> str:
    query = parse_qs(urlparse(path).query)
    return (query.get(key) or [default])[0][:40]


def _query_int(path: str, key: str, default: int, low: int, high: int) -> int:
    for part in path.partition("?")[2].split("&"):
        k, _, v = part.partition("=")
        if k == key:
            try:
                return max(low, min(high, int(v)))
            except ValueError:
                return default
    return default


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Browsers probe and drop connections, and a client that does not
        # trust the certificate fails its TLS handshake. No traceback for those.
        if not isinstance(sys.exc_info()[1], OSError):
            super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    timeout = 30  # a stalled client cannot hold a thread (or a TLS handshake) open forever

    def setup(self) -> None:
        super().setup()  # applies the timeout to the connection
        if isinstance(self.connection, ssl.SSLSocket):
            self.connection.do_handshake()  # here, in this thread, not in the accept loop

    @property
    def secure(self) -> bool:
        return isinstance(self.connection, ssl.SSLSocket)

    def _host(self) -> str:
        """The name the browser used for us, without the port, safe for HTML and URLs."""
        host = self.headers.get("Host", "") or f"{socket.gethostname()}.local"
        return html.escape(host.partition(":")[0])

    def _to_https(self, path: str, code: int) -> bool:
        """Plain http goes to the secure address, except what a device needs before it trusts the certificate."""
        if not HTTPS_ON or self.secure or path in {"/setup", "/ca.crt"}:
            return False
        self._send(b"", "text/plain", code, {"Location": f"https://{self._host()}:{HTTPS_PORT}{self.path}"})
        return True

    def _authed(self) -> bool:
        morsel = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
        return bool(morsel) and check_session(morsel.value)

    def _cookie(self, value: str, max_age: int) -> dict[str, str]:
        # Lax, not Strict: an iPhone Home Screen app opens its page as if from nowhere, so Strict kept the
        # cookie back and asked for the password at every launch. Lax still keeps other sites' POSTs out.
        secure = "; Secure" if self.secure else ""
        return {"Set-Cookie": f"{COOKIE}={value}; Max-Age={max_age}; Path=/; HttpOnly; SameSite=Lax{secure}"}

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if self._to_https(path, 302):
            return
        if path == "/login":
            msg = "Wrong password." if "wrong=1" in self.path else ""
            hint = '<a href="/setup">Remove the certificate warning and let Safari fill the password.</a>' if HTTPS_ON else ""
            self._send(page("login.html").replace("<!--MSG-->", msg).replace("<!--HTTPS-->", hint).encode(), "text/html; charset=utf-8")
        elif path == "/setup":
            setup = page("setup.html").replace("<!--HOST-->", self._host()).replace("<!--PORT-->", str(HTTPS_PORT))
            self._send(setup.encode(), "text/html; charset=utf-8")
        elif path == "/ca.crt":
            try:
                self._send(tls.CA_DER.read_bytes(), "application/x-x509-ca-cert",
                           headers={"Content-Disposition": 'attachment; filename="shed-solar-ca.crt"'})
            except OSError:
                self._json({"error": "no certificate yet; HTTPS is off on this Pi"}, 404)
        elif path == "/manifest.webmanifest":
            self._send(MANIFEST, "application/manifest+json", headers={"Cache-Control": "max-age=86400"})
        elif path in STATIC:
            name, content_type = STATIC[path]
            try:
                self._send((ICON_DIR / name).read_bytes(), content_type, headers={"Cache-Control": "max-age=86400"})
            except OSError:
                self._json({"error": "not found"}, 404)
        elif not self._authed():
            if path.startswith(("/api/", "/addon/")):
                self._json({"error": "login needed"}, 401)
            else:
                self._send(b"", "text/plain", 302, {"Location": "/login"})
        elif path == "/api/state":
            if INVERTER_STATE_PATH.exists():
                state = load_json(INVERTER_STATE_PATH, {}) or {}
                latest = load_json(METER_PATH, {}) or {}  # the meter keeps reading while the inverter is quiet
                if latest.get("car_meter_time", 0) >= (state.get("car_meter_time") or 0) and "car_meter_status" in latest:
                    state.update(latest)
                self._json(state)
            else:  # fresh boot, inverter not answered yet: last known battery numbers from the history
                last = history.last_sample() or {}
                self._json({"battery_soc": last.get("soc"), "battery_volts": last.get("batt_v"),
                            "time_epoch": (last["t"] + last["secs"]) if last else 0, "time": "", "from_history": True})
        elif path == "/api/status":
            status = load_json(STATUS_PATH, {}) or {}
            if "car_watts" not in status:  # charger from before this field: derive it
                tesla = load_config().get("tesla", {})
                amps = status.get("amps") or 0
                status["car_watts"] = round(amps * float(tesla.get("charge_voltage", 120)) * float(tesla.get("phases", 1))) if status.get("charging") else 0
            self._json(status)
        elif path == "/api/log":
            self._json({"lines": tail_lines(LOG_PATH, 120)})
        elif path == "/api/today":
            self._json({**history.today_summary(), "forecast": forecast.summary(), "topoff": topoff_now()})
        elif path == "/api/topoff":  # the battery top-off estimate alone, for the desktop bar widget
            self._json(topoff_now())
        elif path == "/api/day":
            day = _query_str(self.path, "day", date.today().isoformat())
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                self._json({"error": "day must be YYYY-MM-DD"}, 400)
            else:
                first, last = history.day_bounds()
                fc = forecast.summary() if day == date.today().isoformat() else {}
                stored = history.forecast_for(day)
                self._json({"day": day, "points": history.day_curve(day), "first": first, "last": last,
                            "forecast_watts": fc.get("today_watts") or stored.get("watts") or [],
                            "forecast_kwh": fc.get("today_kwh") if fc else stored.get("kwh_ahead")})
        elif path == "/api/backup":
            # Everything a new card needs to be this Pi again: config (car token, VIN), password,
            # settings, hotspot password, the certificate authority the phones trust, and the history.
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for p in (CONFIG_PATH, AUTH_PATH, SETTINGS_PATH, pi.HOTSPOT_PATH, tls.CA_KEY, tls.CA_CRT, tls.CA_DER):
                    if p.exists():
                        z.write(p, p.relative_to(p.parent.parent) if p.parent != CONFIG_PATH.parent else p.name)
                snap = CONFIG_PATH.parent / "history.backup.tmp"
                try:
                    history.fresh_copy(snap)
                    z.write(snap, "history.db")
                finally:
                    snap.unlink(missing_ok=True)
            name = f"shed-solar-backup-{datetime.now().date()}.zip"
            self._send(buf.getvalue(), "application/zip", headers={"Content-Disposition": f'attachment; filename="{name}"'})
        elif path == "/api/history":  # Stats: days, totals, sessions, events, today's curve + forecast
            config = load_config()
            sun = float(load_settings(config)["sun_min_watts"])
            count = _query_int(self.path, "days", 30, 0, 36500)
            day_rows = history.days(count, sun)
            self._json({
                "days": day_rows, "months": history.months(day_rows if count == 0 else history.days(0, sun)) if count == 0 or count > 92 else [],
                "totals": history.totals(day_rows), "today": history.today_curve(), "forecast": forecast.summary(),
                "sessions": history.sessions(count)[:60], "events": history.events(count, 80),
                "hours_labels": history.HOURS_LABELS,
                "array": array_watts(config), "sun_min_watts": sun,
            })
        elif path == "/api/history.csv":
            step = next((s for s in ("5min", "events", "sessions") if f"step={s}" in self.path), "day")
            count = _query_int(self.path, "days", 0, 0, 36500)
            sun = float(load_settings(load_config())["sun_min_watts"])
            name = f"shed-solar-{step}-{datetime.now().date()}.csv"
            self._send(history.to_csv(step, count, sun).encode(), "text/csv; charset=utf-8",
                       headers={"Content-Disposition": f'attachment; filename="{name}"'})
        elif path == "/api/settings":
            self._json(settings_payload())
        elif path == "/api/pi":
            self._json({**pi.status(), "https_port": HTTPS_PORT if HTTPS_ON else 0})
        elif path == "/api/wifi":
            self._json({"networks": pi.wifi_list(), "known": pi.known_networks()})
        elif path == "/api/journal":
            self._json({"lines": pi.journal()})
        elif path == "/api/zero":
            try:
                self._json({"ok": True, "result": pi.zero_link(load_config())})
            except ValueError as exc:
                self._json({"ok": False, "result": str(exc)})
        elif path == "/api/addons":
            self._json([{"name": name, **{k: v for k, v in a.items() if k != "url"}} for name, a in addons().items()])
        elif path.startswith("/addon/"):
            self._addon()
        elif path in {"/", "/index.html"}:
            self._send(page("index.html").replace("<!--VERSION-->", html.escape(pi.version())).encode(), "text/html; charset=utf-8")
        else:
            self._json({"error": "not found"}, 404)

    def _login(self, password: str, form: bool) -> None:
        """Check the password and set the session cookie. The form posts land
        here from the login page and get a redirect; JSON callers get JSON."""
        with LOGIN_LOCK:
            ok = check_password(password)
            if not ok:
                time.sleep(1)
        if form:
            if ok:
                self._send(b"", "text/plain", 303, {"Location": "/", **self._cookie(make_session(), SESSION_DAYS * 86400)})
            else:
                self._send(b"", "text/plain", 303, {"Location": "/login?wrong=1"})
        elif ok:
            self._json({"ok": True}, headers=self._cookie(make_session(), SESSION_DAYS * 86400))
        else:
            self._json({"error": "wrong password"}, 403)

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if self._to_https(path, 307):  # 307 keeps the form post, so a login over http still logs in
            return
        content_type = self.headers.get("Content-Type", "")
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 <= length <= (64_000 if path.startswith("/addon/") else 10_000):
                self._json({"error": "too large"}, 413)
                return
            # The login page is an ordinary form, so password managers can
            # fill and save it. Logging in is the one thing a cross-site form
            # post may do here, and it gains the other site nothing.
            if path == "/login" and content_type.startswith("application/x-www-form-urlencoded"):
                fields = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", errors="replace"))
                self._login((fields.get("password") or [""])[0], form=True)
                return
            # Everything else requires JSON, which forces a CORS preflight, so
            # another web page in your browser cannot quietly change settings.
            if not content_type.startswith("application/json"):
                self._json({"error": "JSON only"}, 415)
                return
            if path.startswith("/addon/"):
                if self._authed():
                    self._addon(self.rfile.read(length))
                else:
                    self._json({"error": "login needed"}, 401)
                return
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("expected a JSON object")
            if path == "/login":
                self._login(str(body.get("password", "")), form=False)
            elif path == "/logout":
                self._json({"ok": True}, headers=self._cookie("", 0))
            elif not self._authed():
                self._json({"error": "login needed"}, 401)
            elif path == "/api/config":
                before = load_config()
                after = apply_config_update(before, body)
                if CONFIG_PATH.exists():
                    shutil.copy2(CONFIG_PATH, CONFIG_BACKUP_PATH)  # the copy load_config falls back to
                    os.chmod(CONFIG_BACKUP_PATH, 0o600)
                write_json_atomic(CONFIG_PATH, after)
                changes = history.diff(history.config_values(before), history.config_values(after))
                if changes:
                    history.event("dashboard", "config", "config changed: " + history.describe_diff(changes), changes)
                self._json({"system": config_payload(load_config())})
            elif path == "/api/password":
                with LOGIN_LOCK:
                    ok = check_password(str(body.get("current", "")))
                    if not ok:
                        time.sleep(1)
                if not ok:
                    self._json({"error": "current password is wrong"}, 403)
                else:
                    set_password(str(body.get("new", "")))
                    self._json({"ok": True}, headers=self._cookie(make_session(), SESSION_DAYS * 86400))
            elif path == "/api/settings":
                config = load_config()
                before = load_settings(config)
                # A page loaded before a setting existed saves without it: keep what is saved (the excess
                # sun only switch and its lending band), not the default.
                body = {**{k: before[k] for k in ("excess_only", "excess_lend_percent") if k not in body}, **body}
                clean = validate_settings(body, config)
                changes = history.diff(before, clean)
                write_json_atomic(SETTINGS_PATH, clean)
                if changes:
                    history.event("dashboard", "settings", "settings changed: " + history.describe_diff(changes), changes)
                self._json(clean)
            elif path == "/api/excess":
                # The Live tab's switch: one setting flipped, every other one left as saved.
                config = load_config()
                before = load_settings(config)
                if common.SETTINGS_PROBLEM:  # running on the defaults: writing those back would lose the saved file
                    raise ValueError(common.SETTINGS_PROBLEM)
                on = bool(body.get("on"))
                if on != before["excess_only"]:
                    write_json_atomic(SETTINGS_PATH, {**before, "excess_only": on})
                    history.event("dashboard", "settings", f"excess sun only switched {'on' if on else 'off'} on the Live tab",
                                  {"excess_only": [not on, on]})
                self._json({"excess_only": on})
            elif path == "/api/pause":
                was = PAUSE_PATH.exists()
                if body.get("paused"):
                    hours = body.get("hours")
                    if hours == "tomorrow":
                        tomorrow = datetime.now().replace(hour=7, minute=0, second=0, microsecond=0) + timedelta(days=1)
                        until = tomorrow.timestamp()
                    else:
                        h = float(hours or 0)
                        if not 0 <= h <= 168 or h != h:
                            raise ValueError("pause length must be 0 to 168 hours")
                        until = time.time() + 3600 * h if h > 0 else 0.0
                    label = f"until {datetime.fromtimestamp(until).strftime('%a %H:%M')}" if until else "until resumed"
                    PAUSE_PATH.write_text(f"Paused from the dashboard {label}.\nuntil={until:.0f}\n", encoding="utf-8")
                    FAST_PATH.unlink(missing_ok=True)
                    history.event("dashboard", "service", f"paused from the dashboard {label}")
                else:
                    PAUSE_PATH.unlink(missing_ok=True)
                    if was:
                        history.event("dashboard", "service", "resumed from the dashboard")
                self._json({"paused": PAUSE_PATH.exists()})
            elif path == "/api/fast":
                was = FAST_PATH.exists()
                if body.get("on"):
                    floor = int(float(body.get("floor") or 0))  # 0: until full, grid allowed; else: shed battery SOC to stop at
                    if floor:
                        hard_floor = int(load_config()["batteries"]["hard_floor_soc"])
                        if not hard_floor <= floor <= 100:
                            raise ValueError(f"the shed battery floor must be between {hard_floor}% (the hard floor) and 100%")
                    label = f"until the shed battery is down to {floor}%" if floor else "from the grid if needed, until full or unplugged"
                    FAST_PATH.write_text(f"Fast charge from the dashboard: as fast as the plug allows, {label}.\nfloor_soc={floor}\n",
                                         encoding="utf-8")
                    if PAUSE_PATH.exists():
                        PAUSE_PATH.unlink(missing_ok=True)
                    CHECK_CAR_PATH.touch()  # wake the car and read what its plug allows
                    if not was:
                        history.event("dashboard", "service", f"fast charge from the dashboard, {label}", {"floor": floor})
                else:
                    FAST_PATH.unlink(missing_ok=True)
                    if was:
                        history.event("dashboard", "service", "fast charge stopped from the dashboard")
                self._json({"fast": FAST_PATH.exists()})
            elif path == "/api/notify/test":
                config = load_config()
                if not notify(config, "Shed solar", "Test notification from the dashboard. The charger will send hard stops, "
                              "a car that left, a meter that disagrees and a quiet inverter here.", key="test", min_gap=0):
                    raise ValueError("no ntfy URL saved yet: enter it under Notifications, save, then test")
                self._json({"result": "sent; it should appear on the phone within a few seconds"})
            elif path == "/api/car/check":
                CHECK_CAR_PATH.touch()
                self._json({"result": "asked the charger to check the car; the Car cell updates within about 30 s"})
            elif path == "/api/car/link":
                CHECK_ZERO_PATH.touch()  # the charger sends a plain ssh to the car Pi within a second; the car is not woken
                self._json({"result": "testing the link to the car Pi; the warning clears within about 15 s if it answers"})
            elif path == "/api/pi/action":
                self._json({"result": pi.run_action(str(body.get("action", "")))})
            elif path == "/api/wifi":
                self._json({"result": pi.wifi_join(body.get("ssid"), body.get("password"))})
            elif path == "/api/wifi/forget":
                self._json({"result": pi.wifi_forget(body.get("ssid"))})
            elif path == "/api/ble":
                self._json({"result": pi.ble_action(load_config(), str(body.get("what", "")), str(body.get("car", "1")))})
            else:
                self._json({"error": "not found"}, 404)
        except (ValueError, TypeError) as exc:
            self._json({"error": str(exc)}, 400)
        except subprocess.SubprocessError as exc:
            self._json({"error": f"command took too long: {exc}"}, 504)

    def _addon(self, body: bytes | None = None) -> None:
        """Pass an /addon/<name>/... request to that add-on's service on this Pi; a body makes it a POST.
        The caller has checked the login. Nothing of the browser's request but the path and body goes on."""
        name, _, rest = self.path[len("/addon/"):].partition("/")
        addon = addons().get(name)
        if not addon:
            self._json({"error": "no such add-on"}, 404)
            return
        request = urllib.request.Request(f"{addon['url']}/{rest}", data=body,
                                         headers={"Content-Type": "application/json"} if body is not None else {})
        try:
            with urllib.request.urlopen(request, timeout=20) as reply:
                self._send(reply.read(), reply.headers.get("Content-Type", "application/json"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:  # never hand the browser a 401: this page would take it for its own login
                self._json({"error": f"{addon['label']} asks for its own password; turn that off, it sits behind this login"}, 502)
            else:
                self._send(exc.read(), exc.headers.get("Content-Type", "application/json"), exc.code)
        except (OSError, http.client.HTTPException):
            self._json({"error": f"{addon['label']} is not answering on this Pi"}, 502)

    def _json(self, data: Any, code: int = 200, headers: dict[str, str] | None = None) -> None:
        self._send(json.dumps(data).encode(), code=code, headers=headers)

    def _send(
        self, body: bytes, content_type: str = "application/json", code: int = 200, headers: dict[str, str] | None = None
    ) -> None:
        self.send_response(code)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")  # no other site may frame the dashboard
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        return


def serve() -> None:
    global HTTPS_ON
    server = QuietServer((HTTP_BIND, HTTP_PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"dashboard http://{socket.gethostname()}.local:{HTTP_PORT}", flush=True)
    if HTTPS_PORT <= 0:
        return
    try:
        note = tls.ensure_certs()
        context = tls.context()
    except subprocess.CalledProcessError as exc:
        print(f"no HTTPS: openssl failed: {(exc.stderr or '').strip()[-300:]}", flush=True)
        return
    except Exception as exc:  # openssl missing, unwritable folder, ...
        print(f"no HTTPS ({exc}); password managers will not fill on the plain http page", flush=True)
        return
    if note:
        print(note, flush=True)
    secure = QuietServer((HTTP_BIND, HTTPS_PORT), Handler)
    # The handshake runs in each request's own thread (Handler.setup), so one
    # slow or hostile client cannot stall the accept loop for everyone.
    secure.socket = context.wrap_socket(secure.socket, server_side=True, do_handshake_on_connect=False)
    threading.Thread(target=secure.serve_forever, daemon=True).start()
    HTTPS_ON = True
    print(f"dashboard https://{socket.gethostname()}.local:{HTTPS_PORT} (http forwards here; trust certs/ca.crt once per device: /setup)", flush=True)


def password_cli() -> bool:
    """--new-password prints a fresh random one; --set-password asks for one."""
    if "--new-password" in sys.argv:
        password = new_password()
        set_password(password)
        print(password)
        return True
    if "--set-password" in sys.argv:
        set_password(getpass.getpass("New dashboard password: "))
        print("Password set.")
        return True
    return False


class FaultWatch:
    """Logs inverter fault codes as events when they appear or clear, and sends
    a notification for a serious one. A code has to hold for 3 reads (about
    15 s) first, so one flickering at its threshold does not flood the log."""

    STEADY = 3

    def __init__(self) -> None:
        self.known: dict[int, dict[str, Any]] = {}  # recorded as active
        self.pending: tuple[int, ...] = ()
        self.seen = 0
        self.since: dict[int, float] = {}

    def update(self, state: dict[str, Any], config: dict[str, Any]) -> None:
        faults = state.get("faults")
        if faults is None:  # not read this poll: keep showing the last recorded set
            state["faults"] = [dict(f, since=self.since.get(c)) for c, f in self.known.items()] or None
            return
        codes = tuple(sorted(f["code"] for f in faults))
        self.seen = self.seen + 1 if codes == self.pending else 1
        self.pending = codes
        if self.seen == self.STEADY and set(codes) != set(self.known):
            now = time.time()
            current = {f["code"]: f for f in faults}
            for code, f in current.items():
                if code in self.known:
                    continue
                self.since[code] = now
                level = "fault" if f["serious"] else "notice"
                history.event("reader", "fault", f"inverter {level} {code}: {f['text']}", {"code": code, "serious": f["serious"]})
                print(f"inverter {level} {code}: {f['text']}", flush=True)
                if f["serious"]:
                    notify(config, f"Inverter fault {code}", f"The inverter reports fault {code}: {f['text']}.", key=f"fault{code}", min_gap=3600)
            for code, f in self.known.items():
                if code not in current:
                    self.since.pop(code, None)
                    history.event("reader", "fault", f"inverter code {code} cleared: {f['text']}", {"code": code, "cleared": True})
                    print(f"inverter code {code} cleared", flush=True)
            self.known = current
        state["faults"] = [dict(f, since=self.since.get(f["code"])) for f in faults]


def main() -> None:
    if password_cli():
        return
    if not AUTH_PATH.exists():
        password = new_password()
        set_password(password)
        print(f"No dashboard password yet. Created one: {password}", flush=True)
    serve()
    mqtt = Mqtt() if MQTT_ENABLED else None
    inv: Inverter | SrneInverter | None = None
    recorder = history.Recorder()
    faults = FaultWatch()
    atexit.register(recorder.close)  # keep the partial 5-minute slot on SIGTERM
    forecast.start_background(load_config)  # hourly, in its own thread
    car_meter = meter.MeterThread(load_config)  # the PZEM-016 on the car circuit, if config names one
    car_meter.start()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    last_print = 0.0
    waiting_said = False
    wanted: tuple[Any, ...] = ()
    pv2_retry_at = 0.0
    pv2_note = ""
    errors = 0
    while True:
        started = time.monotonic()
        sd_notify()  # systemd restarts us if this stops arriving
        config = load_config()
        settings = load_settings(config)
        poll = float(settings["inverter_poll_seconds"])
        inverter_cfg = config.get("inverter", {})
        protocol = str(inverter_cfg.get("protocol") or "srne")
        try:
            choice = (settings["inverter_port"], settings["inverter_check_crc"], protocol,
                      int(inverter_cfg.get("modbus_address") or 1), int(inverter_cfg.get("modbus_baud") or 9600))
            if inv is not None and choice != wanted:
                print(f"inverter connection changed to {choice[0]} ({protocol}); reopening", flush=True)
                history.event("reader", "port", f"inverter connection changed to {choice[0]} ({protocol}); reopening")
                inv.close()
                inv = None
            if inv is None:
                wanted = choice
                meter_cfg = config.get("meter", {}) or {}
                meter_port = str(meter_cfg.get("port") or "auto") if meter_cfg.get("type", "none") != "none" else "auto"
                port = find_port(protocol, None if meter_port == "auto" else meter_port) if choice[0] == "auto" else choice[0]
                if not port or not Path(port).exists():
                    if not waiting_said:
                        print("No /dev/ttyUSB* or /dev/hidraw* yet. Waiting for the Sungold USB cable.", flush=True)
                        waiting_said = True
                    time.sleep(5)
                    continue
                if protocol == "srne":
                    inv = SrneInverter(port, choice[3], choice[4])
                else:
                    inv = Inverter(port, choice[1])
                inv.open()
                car_meter.inverter_port = port
                opened = f"opened {port} ({protocol}{'' if protocol != 'srne' else f', address {choice[3]}, {choice[4]} baud'})"
                print(opened, flush=True)
                history.event("reader", "port", opened, {"port": port, "after_errors": errors})
            if isinstance(inv, SrneInverter):
                state = inv.poll()
                mode = state["inverter_mode"]
                if inv.l2_note and not pv2_note:
                    print(inv.l2_note, flush=True)
                    pv2_note = inv.l2_note  # say it once
            else:
                try:
                    mode = inv.query("QMOD")[:1] or None
                except RuntimeError as exc:
                    mode = None  # unsupported; the QPIGS AC-charging bit still guards the grid
                    print(f"QMOD failed: {exc}", flush=True)
                state = parse_qpigs(inv.query("QPIGS"), mode)
                pv2_cmd = str(inverter_cfg.get("pv2_query") or "").strip()
                if not pv2_cmd:
                    state["pv2_status"] = "off"
                elif time.monotonic() < pv2_retry_at:
                    state["pv2_status"] = pv2_note
                else:
                    try:
                        state.update(parse_qpigs2(inv.query(pv2_cmd)))
                        state["pv_watts"] += state["pv2_watts"]
                        state["pv2_status"] = "ok"
                        if pv2_note:
                            print(f"{pv2_cmd} answers again", flush=True)
                            pv2_note = ""
                    except (RuntimeError, ValueError) as exc:
                        # Single-MPPT firmware answers NAK. Ask again in 10 minutes, not every poll.
                        pv2_note = f"{pv2_cmd} not answered ({exc})"[:120]
                        pv2_retry_at = time.monotonic() + 600
                        state["pv2_status"] = pv2_note
                        print(f"{pv2_note}; PV2 counted as 0 until it answers", flush=True)
            state["port"] = inv.port
            state["port_setting"] = choice[0]
            state["protocol"] = protocol
            state.update(car_meter.snapshot())
            faults.update(state, config)
            write_files(state)
            try:  # the history and MQTT must not count as inverter trouble (the port would be reopened)
                status = load_json(STATUS_PATH, {}) or {}
                recorder.add(state, status, config)
                topoff.tick(state, status, config)  # relearns hourly, writes an estimate down every 15 minutes
                if mqtt:
                    mqtt.publish(state)
            except Exception as exc:
                if time.monotonic() - last_print >= 60:
                    print(f"history/mqtt error: {exc}", flush=True)
            if errors:
                print(f"inverter answers again after {errors} failed polls", flush=True)
                if errors >= 3:
                    history.event("reader", "port", f"inverter answers again after {errors} failed polls", {"errors": errors})
                if errors >= 60:  # it was quiet for 5 minutes or more: the phone heard about that, so close the loop
                    notify(config, "Inverter answers again", f"The inverter answers again after {errors} failed polls.", key="inverter_back", min_gap=0)
                errors = 0
            if time.monotonic() - last_print >= 60:  # once a minute is plenty for the journal
                last_print = time.monotonic()
                pv2 = f"+{state['pv2_watts']:.0f}" if state.get("pv2_watts") is not None else ""
                metered = f" car_outlet={state['car_meter_watts']:.0f}W" if state.get("car_meter_watts") is not None else ""
                print(
                    f"mode={mode} pv={state['pv1_watts']:.0f}{pv2}W batt={state['battery_volts']:.1f}V "
                    f"load={state['load_watts']:.0f}W grid_in={state['grid_import_watts']:.0f}W{metered}",
                    flush=True,
                )
        except Exception as exc:
            errors += 1
            if errors <= 3 or errors % 20 == 0:  # don't flood the journal while the cable is bad
                print(f"read error ({errors}): {exc}", flush=True)
            if errors == 3:
                history.event("reader", "port", f"inverter not answering: {exc}"[:300], {"errors": errors})
            if errors == 60:  # about 5 minutes of silence (the charger stopped the car long ago): worth a phone
                notify(config, "Inverter not answering", f"No answer from the inverter for {errors} polls: {exc}"[:300], key="inverter_quiet", min_gap=3600)
            if inv:
                inv.close()
                inv = None
                car_meter.inverter_port = None
        time.sleep(max(0.5, poll - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
