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
import urllib.parse
from datetime import date, datetime, timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import forecast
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

    def open(self) -> None:
        import serial

        self.ser = serial.Serial(self.port, self.baud, timeout=0.1, write_timeout=1)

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
        return parse_srne(a, machine, b, l2, self.pv2_supported, temps)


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
    ports = [p for p in list_ports() if not skip or os.path.realpath(p) != skip]
    ports.sort(key=lambda p: "FTDI" in p.upper())
    for prefix in order:
        for port in ports:
            if port.startswith(prefix):
                return port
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

            self.ser = serial.Serial(self.port, 2400, timeout=0.2)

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

HTML = """<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Shed solar">
<meta name="theme-color" content="#0c2340">
<title>Shed Solar</title>
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" href="/favicon-32.png" type="image/png" sizes="32x32">
<link rel="icon" href="/favicon-64.png" type="image/png" sizes="64x64">
<link rel="icon" href="/icon.svg" type="image/svg+xml" sizes="any">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>
  :root {
    --ink: #e8eef8; --muted: #93a4c3; --blue-deep: #0c2340;
    --gold: #d4a017; --gold-soft: #f0d78c; --green-bright: #3ecf7a; --red: #ff8d8d;
    --card: rgba(14, 32, 58, 0.78);
    --sat: env(safe-area-inset-top, 0px);     /* iPhone notch, in Home Screen mode */
    --sab: env(safe-area-inset-bottom, 0px);  /* iPhone home indicator */
    --wrap: 980px;
    color-scheme: dark;  /* native selects, number spinners and pickers in dark */
    accent-color: var(--gold);
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
    color: var(--ink);
    background:
      radial-gradient(700px 400px at 0% 0%, rgba(30, 77, 140, 0.5), transparent 60%),
      radial-gradient(500px 300px at 100% 0%, rgba(212, 160, 23, 0.16), transparent 50%),
      var(--blue-deep);
    /* Phones: room for the bottom tab bar. The header scrolls, so the notch only needs top padding. */
    padding-bottom: calc(4.6rem + var(--sab));
  }
  header { padding: calc(1.1rem + var(--sat)) 1rem 0.4rem; display: flex; justify-content: space-between; align-items: flex-start; gap: 1rem; }
  .btn.small { padding: 0.4rem 0.9rem; font-size: 0.82rem; margin-top: 0.15rem; white-space: nowrap; }
  .pill { display: inline-block; margin-top: 0.45rem; padding: 0.22rem 0.75rem; border-radius: 999px; font-size: 0.85rem;
    border: 1px solid rgba(212,160,23,0.45); background: rgba(212,160,23,0.1); color: #fff; }
  .pill b { color: var(--gold-soft); font-weight: 700; }
  .pill.stale { border-color: rgba(255,255,255,0.18); background: transparent; color: var(--muted); }
  .pill.stale b { color: var(--muted); }
  h1 { margin: 0; font-weight: 600; font-size: 1.45rem; }
  h1 span { color: var(--gold-soft); }
  .sub { color: var(--muted); font-size: 0.85rem; margin-top: 0.2rem; }
  /* Phones: tabs at the bottom, in thumb reach, like a native app. */
  nav {
    display: flex; justify-content: center; gap: 0.4rem; z-index: 2;
    position: fixed; left: 0; right: 0; bottom: 0; padding: 0.55rem 1rem calc(0.55rem + var(--sab));
    background: rgba(12,35,64,0.92); border-top: 1px solid rgba(255,255,255,0.08);
    backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px);
  }
  nav button {
    flex: 1; max-width: 232px; border: 1px solid rgba(212,160,23,0.35); background: transparent; cursor: pointer;
    color: var(--gold-soft); border-radius: 999px; padding: 0.6rem 0.4rem; font-size: 0.9rem; font-weight: 600;
    transition: background 0.15s; -webkit-tap-highlight-color: transparent;
  }
  nav button:hover { background: rgba(212,160,23,0.14); }
  nav button.on { background: var(--gold); color: #1a1404; border-color: var(--gold); }
  @media (max-width: 430px) { nav button { font-size: 0.82rem; padding: 0.6rem 0.15rem; } }
  @media (min-width: 700px) {
    /* Laptops: tabs under the title, sticky at the top. */
    body { padding-bottom: 0; }
    nav { position: sticky; top: 0; bottom: auto; padding: 0.6rem 1rem 0.2rem; border-top: 0; background: rgba(12,35,64,0.9); }
  }
  header, main, footer { max-width: var(--wrap); margin-left: auto; margin-right: auto; }
  main { padding: 0.8rem 1rem 2rem; }
  .view { display: none; } .view.on { display: block; }
  .hero { display: grid; grid-template-columns: 1fr; gap: 0.75rem; margin-bottom: 0.75rem; }
  @media (min-width: 700px) { .hero { grid-template-columns: 1.3fr 1fr; } }
  .panel { background: var(--card); border: 1px solid rgba(255,255,255,0.06); border-radius: 16px; padding: 1rem 1.05rem; }
  .panel.gold { border-top: 3px solid var(--gold); }
  .panel.green { border-top: 3px solid var(--green-bright); }
  .panel.blue { border-top: 3px solid #4c8dff; }
  .k { color: var(--muted); font-size: 0.75rem; letter-spacing: 0.06em; text-transform: uppercase; }
  .big { font-size: 2.4rem; font-weight: 600; line-height: 1.1; margin: 0.25rem 0; font-variant-numeric: tabular-nums; }
  .big em { font-style: normal; font-size: 1rem; color: var(--muted); }
  @media (min-width: 700px) { .big { font-size: 3rem; } .value { font-size: 1.6rem; } }
  .row { display: flex; gap: 1rem; color: var(--muted); font-size: 0.88rem; flex-wrap: wrap; }
  .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 0.7rem; }
  @media (min-width: 700px) { .grid { grid-template-columns: repeat(4, 1fr); } }
  .value { font-size: 1.35rem; margin-top: 0.3rem; font-weight: 600; }
  .ok { color: var(--green-bright); } .bad { color: var(--red); }
  .reason { margin-top: 0.75rem; font-size: 0.85rem; color: var(--muted); word-break: break-word; }
  .banner { max-width: var(--wrap); margin: 0.7rem auto 0; padding: 0.6rem 1rem; border-radius: 12px; font-size: 0.9rem; line-height: 1.45;
    background: rgba(255,141,141,0.12); border: 1px solid rgba(255,141,141,0.55); color: #fff; }
  .banner.warn { background: rgba(212,160,23,0.12); border-color: rgba(212,160,23,0.6); }
  .banner a { color: var(--gold-soft); }
  .headline { font-size: 1.1rem; font-weight: 600; margin-top: 0.3rem; }
  .headline small { font-weight: 400; color: var(--muted); font-size: 0.85rem; }
  .btn.tiny { padding: 0.15rem 0.6rem; font-size: 0.75rem; margin-left: 0.5rem; vertical-align: middle; }
  select.inline { width: auto; display: inline-block; padding: 0.45rem 0.6rem; font-size: 0.85rem; margin-right: 0.4rem; }
  details.group { margin-top: 0.6rem; border-top: 1px solid rgba(255,255,255,0.08); padding-top: 0.4rem; }
  details.group summary { cursor: pointer; font-size: 0.8rem; color: var(--gold-soft); letter-spacing: 0.06em; text-transform: uppercase; padding: 0.4rem 0; }
  @media (max-width: 699px) { .banner { margin: 0.6rem 1rem 0; } }
  pre { white-space: pre-wrap; word-break: break-word; font-size: 0.78rem; background: rgba(0,0,0,0.25);
        border-radius: 12px; padding: 0.8rem; max-height: 60vh; overflow: auto; margin: 0; }
  table { width: 100%; border-collapse: collapse; font-size: 0.85rem; }
  th, td { text-align: left; padding: 0.45rem 0.3rem; border-bottom: 1px solid rgba(255,255,255,0.06); }
  th { color: var(--muted); font-weight: 500; }
  form { display: grid; gap: 0.8rem; }
  label { display: grid; gap: 0.3rem; font-size: 0.88rem; }
  input, select { font: inherit; color: var(--ink); background: rgba(0,0,0,0.3);
    border: 1px solid rgba(255,255,255,0.15); border-radius: 10px; padding: 0.55rem 0.6rem; width: 100%; }
  input:focus-visible, select:focus-visible, button:focus-visible {
    outline: 2px solid var(--gold-soft); outline-offset: 2px; border-color: var(--gold); }
  .fields { display: grid; gap: 0.8rem; grid-template-columns: 1fr; }
  @media (min-width: 700px) { .fields { grid-template-columns: 1fr 1fr; } }
  .btn { border: 0; border-radius: 999px; padding: 0.65rem 1.2rem; font: inherit; font-weight: 600;
    background: var(--gold); color: #1a1404; cursor: pointer; transition: filter 0.15s; }
  .btn:hover { filter: brightness(1.1); }
  h3 { margin: 1rem 0 0.5rem; font-size: 0.8rem; color: var(--gold-soft); letter-spacing: 0.06em; text-transform: uppercase; }
  .btn.ghost { background: transparent; color: var(--gold-soft); border: 1px solid rgba(212,160,23,0.5); }
  .hint { color: var(--muted); font-size: 0.8rem; }
  .kv { display: grid; grid-template-columns: 1fr 1fr; gap: 0.7rem 1rem; margin-top: 0.7rem; }
  @media (min-width: 700px) { .kv { grid-template-columns: repeat(3, 1fr); } }
  .kv .v { font-weight: 600; margin-top: 0.15rem; word-break: break-word; }
  .actions { display: flex; flex-wrap: wrap; gap: 0.6rem; margin-top: 0.7rem; }
  .btn.danger { color: var(--red); border-color: rgba(255,141,141,0.5); }
  a.btn { text-decoration: none; display: inline-block; }
  .chips .btn { padding: 0.45rem 0.9rem; font-size: 0.85rem; }
  .chips .btn.on { background: var(--gold); color: #1a1404; border-color: var(--gold); }
  .chart { margin-top: 0.6rem; touch-action: pan-y; }
  .chart svg { width: 100%; height: auto; display: block; }
  .chart [data-tip] { cursor: crosshair; }
  .legend { display: flex; flex-wrap: wrap; gap: 0.3rem 1rem; margin-top: 0.5rem; font-size: 0.8rem; color: var(--muted); }
  .sw { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 0.4rem; vertical-align: -1px; }
  .tip { display: none; position: fixed; z-index: 20; pointer-events: none; background: #0b1424; color: #fff; border: 1px solid rgba(255,255,255,0.15);
    border-radius: 10px; padding: 0.5rem 0.7rem; font-size: 0.82rem; line-height: 1.5; box-shadow: 0 6px 24px rgba(0,0,0,0.5); max-width: 260px; }
  .tip b { color: var(--gold-soft); }
  .tip .on { font-weight: 700; }
  .chart text { fill: var(--muted); font-size: 11px; }
  td.r, th.r { text-align: right; font-variant-numeric: tabular-nums; }
  .nw { white-space: nowrap; }
  @media (max-width: 699px) { .wide { display: none; } }
  code { font-size: 0.85em; color: var(--gold-soft); }
  footer { padding: 0 1rem 1.4rem; color: var(--muted); font-size: 0.78rem; }
  /* Power flow picture: dashes travel along each wire at a speed set by the watts. */
  .flow { padding: 0.6rem 0.4rem 0.2rem; }
  .flow svg { width: 100%; height: auto; display: block; max-height: 320px; margin: 0 auto; }
  .flow .wire { fill: none; stroke-width: 2.5; stroke-linecap: round; stroke: rgba(255,255,255,0.12); }
  .flow .dash { fill: none; stroke-width: 3.5; stroke-linecap: round; stroke-dasharray: 5 11;
    animation: flow 2s linear infinite; opacity: 0; transition: opacity 0.6s; }
  .flow .dash.live { opacity: 1; }
  .flow .dash.back { animation-direction: reverse; }
  @keyframes flow { to { stroke-dashoffset: -16; } }
  .flow .node { fill: rgba(14, 32, 58, 0.95); stroke-width: 2.5; }
  .flow text { fill: var(--ink); font-size: 11px; text-anchor: middle; font-weight: 600; }
  .flow text.w { font-size: 12.5px; font-variant-numeric: tabular-nums; }
  .flow text.lbl { fill: var(--muted); font-weight: 500; font-size: 9.5px; letter-spacing: 0.02em; text-transform: uppercase; }
  .flow text.off { fill: var(--muted); font-weight: 500; }
  .flow .sun { stroke: var(--gold); } .flow .bat { stroke: var(--green-bright); } .flow .grd { stroke: var(--red); }
  .flow .shd { stroke: #4c8dff; } .flow .carn { stroke: #c08cff; } .flow .inv { stroke: rgba(255,255,255,0.35); }
  .flow .dash.sun { stroke: var(--gold); } .flow .dash.bat { stroke: var(--green-bright); } .flow .dash.grd { stroke: var(--red); }
  .flow .dash.shd { stroke: #4c8dff; } .flow .dash.carn { stroke: #c08cff; }
  /* The sun: rays turn slowly while it shines, it smiles with the output, and sleeps at night. */
  /* Car paint: the drawing is shared (svg use), so the colors travel in as custom properties that
     the drawing's inline styles read; stylesheet selectors do not reach into a use copy. */
  .flow .car { --cb: #1b1c20; --cs: #3a3c44; --cr: #4d5059; --cm: #2a2c33; --ch: #3f424a; --cc: #2c2e35; }
  .flow .car[data-paint="white"] { --cb: #e8eaed; --cs: #9ea3ab; --cr: #ffffff; --cm: #b4b8bf; --ch: #a3a8b0; --cc: #cdd1d6; }
  .flow .car[data-paint="gray"] { --cb: #50545b; --cs: #6f747c; --cr: #80858d; --cm: #43464c; --ch: #60646b; --cc: #474a50; }
  .flow .car[data-paint="blue"] { --cb: #1d3b78; --cs: #34548f; --cr: #4a6aa6; --cm: #18305f; --ch: #2c4a85; --cc: #1a3369; }
  .flow .car[data-paint="red"] { --cb: #8a1a1f; --cs: #a8353a; --cr: #c0484d; --cm: #6e1418; --ch: #9b2a2f; --cc: #771619; }
  .flow .parked { opacity: 0.6; }
  .flow .rays { transform-box: view-box; transform-origin: 180px 30px; animation: spin 40s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .flow .sungrp .eyes-shut, .flow .sungrp .smile-small, .flow .sungrp .mouth-sleep, .flow .sungrp .zz { display: none; }
  .flow .sungrp[data-mood="ok"] .smile-big { display: none; }
  .flow .sungrp[data-mood="ok"] .smile-small { display: inline; }
  .flow .sungrp[data-mood="asleep"] .rays, .flow .sungrp[data-mood="asleep"] .eyes-open, .flow .sungrp[data-mood="asleep"] .smile-big { display: none; }
  .flow .sungrp[data-mood="asleep"] .eyes-shut, .flow .sungrp[data-mood="asleep"] .mouth-sleep, .flow .sungrp[data-mood="asleep"] .zz { display: inline; }
  .flow .sungrp[data-mood="asleep"] .body { fill: #7a5d12; stroke: #a8862a; }
  .flow .sungrp .zz { font-size: 10px; text-transform: none; animation: bob 3s ease-in-out infinite; }
  @keyframes bob { 50% { transform: translateY(-2px); } }
  /* Small inline icons next to labels. */
  .ico { width: 1.6em; height: 1.15em; vertical-align: -0.22em; }
  .ico.sun { width: 1.2em; height: 1.2em; vertical-align: -0.18em; }
  h1 .ico.sun { width: 1.15em; height: 1.15em; vertical-align: -0.14em; margin-right: 0.15em; }
  @media (prefers-reduced-motion: reduce) {
    .flow .dash { animation: none; stroke-dasharray: none; stroke-width: 2.5; }
    .flow .rays, .flow .sungrp .zz { animation: none; }
  }
</style>
<!--ICONS-->
<header>
  <div>
    <h1><svg class="ico sun" aria-hidden="true"><use href="#i-sun"/></svg>Shed <span>solar</span></h1>
    <div class="sub">Solar and battery only, never the grid &middot; <span id="stamp">&hellip;</span></div>
    <div class="pill" id="hdr-soc" title="Shed battery bank, inverter estimate. Shown on every tab; keeps the last reading when the inverter is quiet.">Battery &hellip;</div>
  </div>
  <button class="btn ghost small" type="button" onclick="logout()" title="Log out on this device">Log out</button>
</header>
<nav>
  <button id="b-live" class="on" onclick="show('live')">Live</button>
  <button id="b-stats" onclick="show('stats')">Stats</button>
  <button id="b-settings" onclick="show('settings')">Settings</button>
  <button id="b-logs" onclick="show('logs')">Logs</button>
  <button id="b-pi" onclick="show('pi')">Pi</button>
</nav>
<div id="banner" class="banner" hidden></div>
<main>
  <section id="live" class="view on">
    <div class="panel flow" style="margin-bottom:0.75rem" aria-label="Where the power is going right now">
      <svg id="flowsvg" viewBox="0 0 360 242" role="img">
        <!-- wires: solar down, battery left, grid right, shed and car below -->
        <path class="wire" d="M180 61 L180 98"/>
        <path class="wire" d="M156 122 L81 122"/>
        <path class="wire" d="M204 122 L282 122"/>
        <path class="wire" d="M166 142 L104 186"/>
        <path class="wire" d="M194 142 L222 194"/>
        <path id="fl-sun" class="dash sun" d="M180 61 L180 98"/>
        <path id="fl-bat" class="dash bat" d="M156 122 L81 122"/>
        <path id="fl-grd" class="dash grd" d="M282 122 L204 122"/>
        <path id="fl-shd" class="dash shd" d="M166 142 L104 186"/>
        <path id="fl-car" class="dash carn" d="M194 142 L222 194"/>
        <!-- inverter in the middle -->
        <rect class="node inv" x="147" y="100" width="66" height="44" rx="10"/>
        <text x="180" y="118" class="lbl">Inverter</text>
        <text x="180" y="134" id="fn-inv" class="w">&mdash;</text>
        <!-- solar: a sun that smiles with the sunshine and sleeps at night (drawFlow sets data-mood) -->
        <g id="fn-sungrp" class="sungrp" data-mood="asleep">
          <g class="rays" fill="none" stroke="var(--gold)" stroke-width="2.5" stroke-linecap="round">
            <path d="M180 2v6M180 52v6M152 30h6M202 30h6M160.2 10.2l4.2 4.2M195.6 45.6l4.2 4.2M160.2 49.8l4.2-4.2M195.6 14.4l4.2-4.2"/>
          </g>
          <circle class="body" cx="180" cy="30" r="19" fill="var(--gold)" stroke="var(--gold-soft)" stroke-width="2"/>
          <g class="eyes-open" fill="#2b1d05"><circle cx="173" cy="27" r="2"/><circle cx="187" cy="27" r="2"/></g>
          <path class="eyes-shut" d="M170.5 27.5q2.5 2.5 5 0M184.5 27.5q2.5 2.5 5 0" fill="none" stroke="#2b1d05" stroke-width="1.8" stroke-linecap="round"/>
          <path class="smile-big" d="M171 33q9 9 18 0" fill="none" stroke="#2b1d05" stroke-width="2" stroke-linecap="round"/>
          <path class="smile-small" d="M173.5 34.5q6.5 4 13 0" fill="none" stroke="#2b1d05" stroke-width="2" stroke-linecap="round"/>
          <circle class="mouth-sleep" cx="180" cy="35.5" r="1.8" fill="#2b1d05"/>
          <text class="zz lbl" x="201" y="13" style="text-anchor:start">z z</text>
        </g>
        <text x="211" y="27" class="lbl" style="text-anchor:start">Solar</text>
        <text x="211" y="41" id="fn-sun" class="w" style="text-anchor:start">&mdash;</text>
        <!-- battery -->
        <circle class="node bat" cx="50" cy="122" r="31"/>
        <text x="50" y="112" class="lbl">Battery</text>
        <text x="50" y="126" id="fn-bat" class="w">&mdash;</text>
        <text x="50" y="139" id="fn-soc" class="lbl"></text>
        <!-- grid -->
        <circle class="node grd" cx="310" cy="122" r="28"/>
        <text x="310" y="118" class="lbl">Grid</text>
        <text x="310" y="133" id="fn-grd" class="w">&mdash;</text>
        <!-- shed and car -->
        <circle class="node shd" cx="88" cy="208" r="26"/>
        <text x="88" y="205" class="lbl">Shed</text>
        <text x="88" y="219" id="fn-shd" class="w">&mdash;</text>
        <!-- the car: a Tesla Model Y, nose to the right, charge port in the rear quarter where the wire lands.
             Drawn once and shown twice: at the plug, and the other car parked beside it. -->
        <defs>
          <g id="car-shape">
            <ellipse cx="0" cy="22" rx="60" ry="3.5" fill="rgba(0,0,0,0.5)"/>
            <!-- body: short low nose, long raked windshield, one continuous fastback arc to a tall tail -->
            <path style="fill: var(--cb); stroke: var(--cs)" d="M57 10 L59 4 Q60 -1 56 -3 L30 -7.5 Q27 -8 24 -10.5 L8 -20.5 Q1 -24 -8 -24 L-16 -24 Q-36 -23 -50 -11 L-55 -6 Q-58 -3 -58 3 L-57 10 Z"
                  stroke-width="1"/>
            <path style="stroke: var(--cr)" d="M8 -20.5 Q1 -24 -8 -24 L-16 -24 Q-36 -23 -50 -11" fill="none" stroke-width="1.1"/>
            <!-- glass, with the dark pillars every Model Y has -->
            <path d="M26 -9 L9 -19.5 Q2 -22.5 -8 -22.5 L-16 -22.5 Q-34 -21.5 -47 -10.5 Z" fill="#272b34"/>
            <path d="M-10 -9.5 L-11 -22" stroke="#1b1c20" stroke-width="1.8"/>
            <path d="M-33 -9.8 L-36 -21" stroke="#1b1c20" stroke-width="1.6"/>
            <path d="M27 -9.2 L-48 -10.2" stroke="#30333b" stroke-width="0.9"/>
            <!-- mirror, door seams, flush handles, character line -->
            <path style="fill: var(--cm)" d="M26 -9.5 Q29 -10.5 30 -8.5 L27 -8 Z"/>
            <path style="stroke: var(--cm)" d="M-12 -8.5 L-13 9" stroke-width="0.8"/>
            <path style="stroke: var(--cm)" d="M-36 -9 L-37 9" stroke-width="0.8"/>
            <rect style="fill: var(--ch)" x="-3" y="-4.8" width="8" height="1.4" rx="0.7"/>
            <rect style="fill: var(--ch)" x="-28" y="-4.8" width="8" height="1.4" rx="0.7"/>
            <path style="stroke: var(--cc)" d="M50 1 Q0 -1 -50 1" fill="none" stroke-width="0.8"/>
            <!-- lights -->
            <path d="M59 -1.5 L50 -4.5 L49 -1.5 Z" fill="#f4f0dc"/>
            <path d="M-57 -6 L-50 -10 L-49 -7.5 L-56 -3.5 Z" fill="#ff5252"/>
            <!-- wheels in their arches -->
            <circle cx="37" cy="9" r="12.5" fill="#10203a"/>
            <circle cx="-37" cy="9" r="12.5" fill="#10203a"/>
            <circle cx="37" cy="10" r="10" fill="#0a0a0c" stroke="#2a2c33" stroke-width="1.3"/>
            <circle cx="37" cy="10" r="6.2" fill="#30333b"/><circle cx="37" cy="10" r="4.6" fill="#262930"/><circle cx="37" cy="10" r="1.5" fill="#15161a"/>
            <circle cx="-37" cy="10" r="10" fill="#0a0a0c" stroke="#2a2c33" stroke-width="1.3"/>
            <circle cx="-37" cy="10" r="6.2" fill="#30333b"/><circle cx="-37" cy="10" r="4.6" fill="#262930"/><circle cx="-37" cy="10" r="1.5" fill="#15161a"/>
          </g>
        </defs>
        <g id="fn-cargrp" class="car" data-paint="black" transform="translate(275 203)">
          <use href="#car-shape"/>
          <!-- charge port, lit while charging -->
          <circle id="fn-port" cx="-52" cy="-3" r="2.6" fill="#c08cff" opacity="0.25"/>
        </g>
        <text x="275" y="172" id="fn-carname" class="lbl"></text>
        <!-- the other car, parked off the plug (only with two cars) -->
        <g id="fn-car2grp" class="car parked" data-paint="white" transform="translate(160 226) scale(0.5)" style="display:none">
          <use href="#car-shape"/>
        </g>
        <text x="160" y="250" id="fn-car2" class="lbl"></text>
        <text x="275" y="237" id="fn-car" class="w">&mdash;</text>
      </svg>
    </div>
    <div class="hero">
      <div class="panel gold">
        <div class="k"><svg class="ico" aria-hidden="true"><use href="#i-panel"/></svg> Solar now</div>
        <div class="big" id="pv">&mdash;<em> W</em></div>
        <div class="row">
          <span class="nw"><svg class="ico" aria-hidden="true"><use href="#i-panel"/></svg> <span id="pv1">PV1 &mdash;</span></span>
          <span class="nw"><svg class="ico" aria-hidden="true"><use href="#i-panel"/></svg> <span id="pv2">PV2 &mdash;</span></span>
          <span id="pvpct"></span>
        </div>
      </div>
      <div class="panel green">
        <div class="k">Battery</div>
        <div class="big" id="batt">&mdash;<em> V</em></div>
        <div class="row"><span id="soc">SOC &mdash;</span><span id="bflow"></span></div>
      </div>
    </div>
    <div class="grid">
      <div class="panel blue"><div class="k">Load</div><div class="value" id="load">&mdash;</div><div class="hint" id="loadsub"></div></div>
      <div class="panel"><div class="k">Grid</div><div class="value" id="grid">&mdash;</div></div>
      <div class="panel"><div class="k">Inverter</div><div class="value" id="mode">&mdash;</div></div>
      <div class="panel"><div class="k"><span id="car-k">Car</span> <button class="btn ghost tiny" type="button" onclick="checkCar()" title="Ask the car what it is doing now (Bluetooth; wakes a sleeping car)">check</button></div><div class="value" id="car">&mdash;</div><div class="hint" id="car2"></div></div>
    </div>
    <div class="panel" style="margin-top:0.75rem">
      <div class="row" style="justify-content:space-between; align-items:center; flex-wrap:wrap; gap:0.5rem">
        <span><span class="k">Charger</span> <span class="hint" id="ctl"></span></span>
        <span class="nw"><select class="inline" id="pausefor" title="How long to pause"><option value="1">for 1 hour</option><option value="3">for 3 hours</option><option value="tomorrow">until tomorrow 7:00</option><option value="0">until I resume</option></select><button class="btn ghost" id="pausebtn" onclick="togglePause()">Pause</button><select class="inline" id="fastfor" style="margin-left:0.4rem" title="How far a fast charge may go"><option value="0">until full, grid if needed</option></select><button class="btn ghost" id="fastbtn" onclick="toggleFast()" title="Charge as fast as the plug allows: until the car is full (from the grid if needed), or from the shed alone until its battery is down to the level you pick">Fast charge</button></span>
      </div>
      <div class="headline" id="headline">&hellip;</div>
      <details><summary class="hint">Decision details</summary><div class="reason" id="reason"></div></details>
    </div>
    <div class="panel" style="margin-top:0.75rem" id="todaycard">
      <div class="k">Today</div>
      <div class="kv" id="today-kv"><div class="hint">No rows for today yet.</div></div>
      <div class="hint" id="yday-line" style="margin-top:0.5rem"></div>
    </div>
  </section>
  <section id="stats" class="view">
    <div class="row chips" id="ranges" style="margin-bottom:0.75rem">
      <button class="btn ghost" data-days="7">7 days</button>
      <button class="btn ghost" data-days="30">30 days</button>
      <button class="btn ghost" data-days="92">3 months</button>
      <button class="btn ghost" data-days="366">Year</button>
      <button class="btn ghost" data-days="0">All</button>
    </div>
    <div class="panel gold" style="margin-bottom:0.75rem">
      <div class="k" id="tot-title">Totals</div>
      <div class="kv" id="totals"></div>
    </div>
    <div class="panel" style="margin-bottom:0.75rem">
      <div class="k"><svg class="ico" aria-hidden="true"><use href="#i-panel"/></svg> Per day, kWh</div>
      <div class="legend"><span><i class="sw" style="background:#d4a017"></i>PV1 string</span><span><i class="sw" style="background:#f0d78c"></i>PV2 string (stacked on PV1)</span><span><i class="sw" style="background:#3ecf7a"></i>Car</span></div>
      <div id="chart" class="chart"></div>
      <div class="hint" id="chart-note"></div>
    </div>
    <div class="panel" style="margin-bottom:0.75rem">
      <div class="k row" style="justify-content:space-between; align-items:center"><span><svg class="ico sun" aria-hidden="true"><use href="#i-sun"/></svg> <span id="day-title">Today</span>, watts through the day</span>
        <span class="nw"><button class="btn ghost tiny" type="button" onclick="stepDay(-1)" title="previous day">&lsaquo;</button><button class="btn ghost tiny" type="button" onclick="stepDay(1)" title="next day">&rsaquo;</button><button class="btn ghost tiny" type="button" onclick="loadDay('')">today</button></span></div>
      <div class="hint">Tap a bar above to zoom into that day.</div>
      <div class="legend"><span><i class="sw" style="background:#d4a017"></i>PV</span><span><i class="sw" style="background:#4c8dff"></i>Shed load, car included</span><span><i class="sw" style="background:#3ecf7a"></i>Car</span><span><i class="sw" style="background:#fff; opacity:0.6"></i>Battery % (dashed, 0 to 100 over the chart height)</span><span><i class="sw" style="background:#d4a017; opacity:0.45"></i>Forecast (dotted)</span><span class="hint">Hover or touch for the numbers</span></div>
      <div id="today" class="chart"></div>
      <div class="hint" id="today-note"></div>
    </div>
    <div class="panel" style="margin-bottom:0.75rem">
      <div class="k">Hours the car was not charging, and why</div>
      <div class="kv" id="why"></div>
      <div class="hint">Counted from the charger's decision every 10 seconds, so a long "not enough sun" is weather and a long "battery policy" is the SOC floor or sun_only doing its job.</div>
    </div>
    <div class="panel" style="margin-bottom:0.75rem">
      <div class="k" id="sess-title">Charging sessions</div>
      <div style="overflow-x:auto; margin-top:0.5rem"><table id="sessions"><thead><tr>
        <th>Started</th><th id="sess-car" style="display:none">Car</th><th class="r">Hours</th><th class="r">Max A</th><th class="r">kWh</th><th class="r wide">From batt</th><th class="wide">Policy</th><th class="r wide">Car %</th><th>Ended because</th>
      </tr></thead><tbody></tbody></table></div>
    </div>
    <div class="panel" style="margin-bottom:0.75rem">
      <div class="k" id="tbl-title">Days</div>
      <div style="overflow-x:auto; margin-top:0.5rem"><table id="days"><thead><tr>
        <th>Day</th><th class="r wide">PV1</th><th class="r wide">PV2</th><th class="r">PV kWh</th><th class="r wide">Peak W</th><th class="r">Sun h</th><th class="r">Car kWh</th><th class="r wide">From batt</th><th class="r">Grid</th><th class="r">Min SOC</th><th class="r wide">Min V</th><th class="r wide">Forecast</th><th class="r wide">Inv &deg;F</th><th class="r wide">No data h</th>
      </tr></thead><tbody></tbody></table></div>
    </div>
    <div class="panel" style="margin-bottom:0.75rem">
      <div class="k" id="ev-title">Events</div>
      <div style="overflow-x:auto; margin-top:0.5rem"><table id="events"><thead><tr>
        <th>When</th><th class="wide">Who</th><th>What</th>
      </tr></thead><tbody></tbody></table></div>
      <div class="hint">Every car command and its result, hard stops, settings and config changes (old to new), service starts and stops, inverter cable changes, and a configuration snapshot at every start and once a day.</div>
    </div>
    <div class="panel">
      <div class="k">Download for a spreadsheet</div>
      <div class="actions">
        <a class="btn ghost" href="/api/history.csv?step=day&days=0">All days, one row per day</a>
        <a class="btn ghost" href="/api/history.csv?step=5min&days=92">Last 3 months, 5-minute rows</a>
        <a class="btn ghost" href="/api/history.csv?step=5min&days=0">Everything, 5-minute rows</a>
        <a class="btn ghost" href="/api/history.csv?step=sessions&days=0">All charging sessions</a>
        <a class="btn ghost" href="/api/history.csv?step=events&days=0">All events</a>
      </div>
      <p class="hint">Car energy is measured when a meter is on the car circuit (Settings &rsaquo; Car circuit meter; the <code>car_meter_wh</code> column says how much of a row was measured). Without one it is estimated from the amps the charger asked for (amps &times; charge voltage), so it reads a little high while the car tapers off near its limit. Kept in <code>history.db</code> in the app folder, with a daily copy in <code>history.db.bak</code>. Both survive updates and are never pruned. Each 5-minute row has PV per inverter input, load, grid, battery in and out, car, voltages, SOC, temperatures, the car's SOC, the battery policy in force and what the charger was doing. On the Pi, <code>python3 history.py --days 30 --events</code> prints the same.</p>
    </div>
  </section>
  <section id="settings" class="view">
    <div class="panel">
      <form id="form" onsubmit="save(event)">
        <div class="k">Inverter connection</div>
        <div class="fields">
          <label>Port<select id="inverter_port"></select></label>
          <label style="display:flex; gap:0.5rem; align-items:center; align-self:end">
            <input type="checkbox" id="inverter_check_crc" style="width:auto"> PI30 only: check reply CRC (leave on)</label>
        </div>
        <div class="hint" id="porthint"></div>
        <div class="k" style="margin-top:0.4rem">Car charging</div>
        <label>Battery use<select id="battery_mode"></select></label>
        <div class="hint" id="modehint"></div>
        <div class="fields" id="fields"></div>
        <p class="hint">To run the car from the battery at night, choose reserve or drain and set
        battery assist above the car's minimum (5 A at 120 V is 600 W) plus the shed's idle load.
        The Pi holds the car to the normal limit itself, whatever limit is set in the car.</p>
        <div class="k" style="margin-top:0.4rem">Bonus charging when the shed battery is full</div>
        <label style="display:flex; gap:0.5rem; align-items:center">
          <input type="checkbox" id="bonus_enabled" style="width:auto"> Once the shed battery is full and the sun is up, let spare solar take the car past its normal limit</label>
        <div class="fields" id="bonus-fields"></div>
        <p class="hint">The shed battery comes first. When it is full, the Pi raises the car's limit, starts the car at the minimum amps and
        probes upward one amp at a time while the battery is not being drained. The battery may add a little to steady the car through
        a cloud, but the bonus ends when the battery drops below its floor, when the sun goes, or when the car reaches the bonus limit,
        and the car's limit goes back to normal. Every new day starts with the normal limit. A bonus session shows as policy "bonus" in the sessions table.</p>
        <div class="row" style="align-items:center"><button class="btn" type="submit">Save</button><span id="msg"></span></div>
      </form>
    </div>
    <div class="panel" style="margin-top:0.75rem">
      <div class="k" id="pairing">Pair a car (Bluetooth via the car Pi)</div>
      <p class="hint">Uses the VIN, SSH host and key path saved under Car connection below. Pairing enrolls the car Pi's key in the car:
      press it standing at the car, then tap your key card on the center console when the screen asks. Do this once per car.</p>
      <label id="blecar-row" style="display:none">Car <select id="blecar"><option value="1">first car</option><option value="2">second car</option></select></label>
      <div class="actions">
        <button class="btn ghost" type="button" onclick="ble('link', 'Check the SSH link to the car Pi? This does not touch the car.')">Test connection to the car Pi</button>
        <button class="btn ghost" type="button" onclick="ble('reach', 'Ask the car Pi to find the car over Bluetooth?')">Find the car</button>
        <button class="btn ghost" type="button" onclick="ble('pair', 'Send the pairing request now? Have your key card ready at the center console.')">Pair with car</button>
        <button class="btn ghost" type="button" onclick="ble('test', 'Send a harmless ping with the paired key?')">Test paired key</button>
      </div>
      <pre id="blemsg" style="margin-top:0.6rem; max-height:30vh; display:none"></pre>
    </div>
    <div class="panel" style="margin-top:0.75rem">
      <form id="sysform" onsubmit="saveSystem(event)">
        <div id="sysfields"></div>
        <div class="row" style="align-items:center"><button class="btn" type="submit">Save system settings</button><span id="sysmsg"></span></div>
      </form>
    </div>
    <div class="panel" style="margin-top:0.75rem">
      <form onsubmit="changePassword(event)">
        <div class="k">Dashboard password</div>
        <div class="fields">
          <label>Current password<input type="password" id="pw-old" autocomplete="current-password"></label>
          <label>New password (6+ characters)<input type="password" id="pw-new" autocomplete="new-password"></label>
        </div>
        <div class="row" style="align-items:center; margin-top:0.8rem">
          <button class="btn" type="submit">Change password</button>
          <button class="btn ghost" type="button" onclick="logout()">Log out</button><span id="pwmsg"></span>
        </div>
      </form>
    </div>
  </section>
  <section id="logs" class="view">
    <div class="panel"><div class="k">Charger decisions</div><pre id="logbox" style="margin-top:0.5rem">loading&hellip;</pre></div>
    <div class="panel" style="margin-top:0.75rem">
      <div class="k">System journal: inverter reader, charger, network watchdog</div>
      <pre id="journalbox" style="margin-top:0.5rem; max-height:45vh">loading&hellip;</pre>
    </div>
  </section>
  <section id="pi" class="view">
    <div class="panel blue" style="margin-bottom:0.75rem">
      <div class="row" style="justify-content:space-between; align-items:center">
        <span class="k">This Pi</span><button class="btn ghost" type="button" onclick="loadPi()">Refresh</button>
      </div>
      <div class="kv" id="pigrid"></div>
      <div class="reason" id="pinote"></div>
    </div>
    <div class="panel" style="margin-bottom:0.75rem">
      <div class="k">Wi-Fi</div>
      <div class="hint" id="wifinow" style="margin-top:0.4rem"></div>
      <div class="row" style="margin-top:0.7rem; align-items:center">
        <button class="btn ghost" type="button" onclick="scanWifi()">Scan for networks</button><span id="wifimsg"></span>
      </div>
      <form onsubmit="joinWifi(event)" style="margin-top:0.8rem">
        <div class="fields">
          <label>Network<select id="wifi-ssid"><option value="">scan first, or type a name below</option></select></label>
          <label>Or type the network name<input id="wifi-text" spellcheck="false" autocomplete="off"></label>
          <label>Wi-Fi password<input type="password" id="wifi-pw" autocomplete="off"></label>
        </div>
        <div class="row" style="align-items:center"><button class="btn" type="submit">Join</button><span id="joinmsg"></span></div>
      </form>
      <p class="hint" id="hotspot"></p>
    </div>
    <div class="panel">
      <div class="k">Power and services</div>
      <div class="actions">
        <button class="btn ghost" type="button" onclick="piAction('restart_charger', 'Restart the charger service? A charging car keeps charging; the new charger takes over within a minute.')">Restart charger</button>
        <a class="btn ghost" href="/api/backup" title="config, password, settings, hotspot password, the certificate authority and the history, as one zip">Download backup</a>
        <button class="btn ghost" type="button" onclick="piAction('restart_reader', 'Restart the inverter reader and this dashboard?')">Restart inverter reader</button>
        <button class="btn ghost" type="button" onclick="piAction('reboot', 'Reboot the Pi? It stops the car first. The dashboard is back in about a minute.')">Reboot Pi</button>
        <button class="btn ghost danger" type="button" onclick="piAction('poweroff', 'Shut the Pi down? To start it again, unplug its power and plug it back in.')">Shut down Pi</button>
      </div>
      <div class="reason" id="actmsg"></div>
      <p class="hint">To move the Pi: shut it down here, wait until the green light stops blinking, then unplug it. It needs nothing but power and Wi-Fi where it goes next.</p>
    </div>
  </section>
</main>
<footer>Same Wi-Fi as the Pi. Add to Home Screen for a full-screen icon. Nothing here leaves your network.<br>
<span class="version" title="What is installed on the Pi: build number, commit and date from update.sh">Shed Solar <!--VERSION--></span></footer>
<script>
const $ = id => document.getElementById(id);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => '&#' + c.charCodeAt(0) + ';');
const authed = r => { if (r.status === 401) { location.href = '/login'; throw new Error('login needed'); } return r; };
const getJSON = async url => (authed(await fetch(url))).json();
const postJSON = async (url, body) => {
  const r = authed(await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)}));
  const data = await r.json();
  if (!r.ok) throw new Error(data.error || r.statusText);
  return data;
};
let paused = false;
let rated = 0;
getJSON('/api/history?days=1').then(h => { rated = Math.round(h.array.total || 0); }).catch(() => {});
function show(name) {
  for (const id of ['live','stats','settings','logs','pi']) {
    $(id).classList.toggle('on', id === name);
    $('b-' + id).classList.toggle('on', id === name);
  }
  if (name === 'stats') loadStats();
  if (name === 'settings') loadSettings();
  if (name === 'logs') loadLogs();
  if (name === 'pi') loadPi();
}
// The flow picture: each wire's dashes move at a speed set by its watts, and
// stop when nothing flows. Battery dashes run toward the battery when it
// charges and away from it when it discharges.
function drawFlow(s, st) {
  const w = v => Math.round(v || 0) + ' W';
  const pv = s.pv_watts || 0;
  const load = s.load_watts || 0;
  const metered = meterFresh(s);  // a meter on the car circuit measures the car's draw, whatever the charger believes
  const onShed = metered ? s.car_meter_watts >= 100 : (st.charging && !st.other_circuit);  // a car on a house circuit is not drawn from the shed
  const car = metered ? (s.car_meter_watts || 0) : (onShed ? (st.car_watts || 0) : 0);
  const shed = Math.max(0, load - car);
  const grid = s.grid_import_watts || 0;
  const battIn = (s.charge_watts != null) ? s.charge_watts : (s.battery_charge_amps || 0) * (s.battery_volts || 0);
  const battOut = (s.battery_discharge_amps || 0) * (s.battery_volts || 0);
  const batt = battIn > 0 ? battIn : -battOut;
  const wire = (id, watts, back) => {
    const el = $(id);
    const a = Math.abs(watts);
    el.classList.toggle('live', a >= 15);
    el.classList.toggle('back', !!back);
    // 100 W crawls, 1 kW walks, 5 kW runs.
    el.style.animationDuration = (a < 15 ? 2 : Math.max(0.35, Math.min(4, 1400 / a))).toFixed(2) + 's';
  };
  wire('fl-sun', pv, false);
  // The sun's mood: a big grin at 30 % of the rated array or more, a small
  // smile for a little sun, and asleep when nothing comes in.
  const strong = rated ? pv >= 0.3 * rated : pv >= 600;
  $('fn-sungrp').dataset.mood = pv < 15 ? 'asleep' : (strong ? 'happy' : 'ok');
  wire('fl-bat', batt, batt < 0);
  wire('fl-grd', grid, false);
  wire('fl-shd', shed, false);
  wire('fl-car', car, false);
  $('fn-sun').textContent = w(pv);
  $('fn-bat').textContent = (batt > 15 ? '+' : (batt < -15 ? '\\u2212' : '')) + w(Math.abs(batt));
  $('fn-soc').textContent = s.battery_soc != null ? Math.round(s.battery_soc) + ' %' : '';
  $('fn-grd').textContent = grid >= 15 ? w(grid) : 'off';
  $('fn-grd').className = grid >= 15 || s.grid_active ? 'w bad' : 'w off';
  $('fn-shd').textContent = w(shed);
  const soc = st.car_soc != null ? ' \\u00b7 ' + Math.round(st.car_soc) + ' %' : '';
  $('fn-car').textContent = st.other_circuit && !onShed ? 'other circuit' + (st.charging ? ' \u00b7 ' + st.amps + ' A' : '') + soc : onShed ? w(car) + (st.amps ? ' \\u00b7 ' + st.amps + ' A' : '') + soc : ((st.car || '').startsWith('zero offline') ? 'offline' : ((st.car || '').startsWith('away') ? 'away' + soc : 'idle' + soc));
  $('fn-car').className = onShed ? 'w' : 'w off';
  $('fn-port').setAttribute('opacity', onShed ? '1' : '0.25');
  const cars = st.cars || [], here = cars[0] || {}, parked = cars[1];
  $('fn-cargrp').dataset.paint = here.paint || 'black';
  $('fn-carname').textContent = parked ? here.name || '' : '';
  $('fn-car2grp').style.display = parked ? '' : 'none';
  if (parked) $('fn-car2grp').dataset.paint = parked.paint || 'white';
  $('fn-car2').textContent = parked ? parkedWords(parked) : '';
  $('flowsvg').setAttribute('viewBox', '0 0 360 ' + (parked ? 254 : 242));
  $('fn-inv').textContent = s.inverter_mode === 'B' ? 'battery' : (s.inverter_mode === 'L' ? 'GRID' : (s.inverter_mode_name || '\\u2014'));
  $('fn-inv').className = 'w ' + (s.inverter_mode === 'B' ? 'ok' : (s.inverter_mode ? 'bad' : 'off'));
}
// The car that is not on the plug, in a few words under its picture.
function parkedWords(c) {
  const n = c.car || '', soc = c.car_soc != null ? ' · ' + Math.round(c.car_soc) + ' %' : '';
  if (n.startsWith('away')) return 'away' + soc;
  if (n.startsWith('disconnected')) return 'unplugged' + soc;
  if (n.startsWith('complete')) return 'full' + soc;
  if (n.startsWith('charging')) return 'charging elsewhere' + soc;
  if (n.startsWith('stopped')) return 'plugged in elsewhere' + soc;
  return n ? n.split(',')[0] + soc : 'not checked yet';
}
// The battery pill in the header and the page title: the bank's percentage on every
// tab, the last reading with its time when the inverter is quiet, the car only while it charges.
function showSoc(s, st, stale, asOf) {
  const pct = s.battery_soc != null ? Math.round(s.battery_soc) + ' %' : '\\u2014';
  let html = 'Battery <b>' + pct + '</b>' + (stale ? asOf : '');
  let title = pct;
  if (st && st.charging && st.car_soc != null) {
    const car = Math.round(st.car_soc) + ' %' + (st.car_limit ? ' of ' + st.car_limit + ' %' : '');
    html += ' &middot; Car <b>' + car + '</b>';
    title += ' \\u00b7 car ' + Math.round(st.car_soc) + ' %';
  }
  $('hdr-soc').innerHTML = html;
  $('hdr-soc').className = 'pill' + (stale ? ' stale' : '');
  document.title = title + ' \\u00b7 Shed Solar';
}
const hhmm = t => t ? new Date(t * 1000).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'}) : '';
// The car-circuit meter (Settings > Car circuit meter): fresh = a reading in the last minute.
function meterFresh(s) { return s.car_meter_watts != null && s.car_meter_time && Date.now() / 1000 - s.car_meter_time < 60; }
function meterWords(s) {
  const status = s.car_meter_status;
  if (!status || status === 'off') return '';
  if (meterFresh(s)) return 'Car outlet ' + Math.round(s.car_meter_watts) + ' W \u00b7 ' + (s.car_meter_volts || 0).toFixed(0) + ' V ' +
    (s.car_meter_amps || 0).toFixed(1) + ' A' + (status !== 'ok' ? ' \u00b7 ' + status : '') + (s.car_meter_wh_total != null ? ' \u00b7 meter total ' + (s.car_meter_wh_total / 1000).toFixed(1) + ' kWh' : '');
  return 'Car outlet meter: ' + status;
}
// One sentence for the Charger panel, from the decision tag. The raw reason stays under "details".
function headline(st, chargerStale) {
  if (chargerStale) return 'Charger not running';
  const since = st.since ? ' <small>since ' + hhmm(st.since) + '</small>' : '';
  const tag = st.tag || '', r = st.reason || '';
  if (st.paused) return 'Paused' + (st.pause_until ? ' until ' + hhmm(st.pause_until) : ', until you resume');
  if (tag === 'fast') {
    const soc = st.battery_soc != null ? ', shed battery now ' + Math.round(st.battery_soc) + ' %' : '';
    const how = st.fast_floor ? 'from the shed until its battery is at ' + st.fast_floor + ' %' + soc : 'until full or unplugged, grid if needed';
    if (!st.fast && /ended/.test(r)) return 'Fast charge ended <small>' + esc(r.replace(/^fast charge ended: /, '')) + '</small>' + since;
    return (st.charging ? 'Fast charging at ' + st.amps + ' A' : 'Fast charge: ' + esc(r.replace(/^fast charge:? ?/, '').split(', until')[0].split(', from the grid')[0])) +
      ' <small>' + how + (st.car_volts ? ', ' + Math.round(st.car_volts) + ' V' : '') + '</small>' + since;
  }
  if (tag === 'other') return 'Car is on another circuit, leaving it alone <small>' + esc(st.other_circuit || '') + '</small>' + since;
  if (tag === 'starting') return 'Starting up, waiting for the first inverter reading';
  if (tag === 'no_data') return 'No inverter data' + since;
  if (tag === 'hard') return (st.charging ? 'Stopping: ' : 'Holding off: ') + r.replace(/^(HARD STOP|holding off): /, '') + since;
  if (tag === 'car') return ((st.cars || []).length > 1 ? esc(st.car_name || 'Car') : 'Car') + ' ' + carWords(st) + since;
  if (tag === 'low') return 'Waiting for sun: ' + Math.round(st.surplus_watts || 0) + ' W surplus, needs ' + Math.round(st.start_watts || 0) + ' W' + since;
  if (tag === 'cooldown') return (st.charging ? 'Would stop, waiting out the cooldown' : 'Enough sun, waiting out the start/stop cooldown') + since;
  if (tag === 'stop') return 'Stopping: not enough sun (below ' + Math.round(st.keep_watts || 0) + ' W)';
  if (tag === 'limit') return 'Stopping: the car is at its ' + (st.car_limit_held || '') + ' % limit';
  if (tag === 'bonus') return 'Shed battery full: raising the car limit for bonus solar';
  if (tag === 'limit_reset') return 'Setting the car limit back to ' + (st.car_limit_wanted || '') + ' %';
  if (st.charging && st.bonus) return 'Bonus charging at ' + st.amps + ' A <small>shed full, spare solar to ' + (st.car_limit_held || '') + ' %' + (st.policy_ok === false ? ', battery policy is blocking' : '') + '</small>' + since;
  if (st.charging) return 'Charging at ' + st.amps + ' A' + (st.policy_ok === false ? ' <small>sun only, battery policy is blocking</small>' : '') + since;
  return (st.action || '') + since;
}
function carWords(st) {
  const note = st.car || '';
  if (note.startsWith('zero offline')) return 'Pi at the car is offline';
  const old = st.car_soc_time && Date.now() / 1000 - st.car_soc_time > 3600 ? ' as of ' + hhmm(st.car_soc_time) : '';
  const pct = st.car_soc != null ? Math.round(st.car_soc) + ' %' + (st.car_limit ? ' of ' + st.car_limit + ' %' : '') + old : '';
  if (note.startsWith('away')) return 'away, no Bluetooth contact ' + note.slice(5);
  if (note.startsWith('complete')) return 'full' + (pct ? ' (' + pct + ')' : '');
  if (note.startsWith('disconnected')) return 'unplugged' + (pct ? ' (' + pct + ')' : '');
  if (note.startsWith('stopped')) return 'plugged in, not charging' + (pct ? ' (' + pct + ')' : '');
  if (note.startsWith('charging')) return 'charging' + (pct ? ' (' + pct + ')' : '');
  if (note.startsWith('zero ok') || !note) return 'not checked yet';
  return note;
}
function showBanner(s, st, stale, chargerStale) {
  const lines = [];
  if (stale) lines.push('No inverter data since ' + (hhmm(s.time_epoch) || 'boot') + '. Check the USB cable to the inverter and Settings &rsaquo; Inverter port.');
  if (chargerStale) lines.push('The charger is not running' + (st.time_epoch ? ' (last seen ' + hhmm(st.time_epoch) + ')' : '') + '. Pi tab &rsaquo; Restart charger.');
  if (!chargerStale && (st.car || '').startsWith('zero offline')) lines.push('The Pi at the car is unreachable: ' + esc(st.car.replace('zero offline: ', '')) + '. The car cannot be commanded.');
  if (!chargerStale && st.paused) lines.push('Solar charging is paused ' + (st.pause_until ? 'until ' + hhmm(st.pause_until) : 'until you resume it') + '. <a href="#" onclick="togglePause(); return false">Resume now</a>');
  if (!chargerStale && st.last_error) lines.push('Last car command failed: ' + esc(st.last_error));
  const b = $('banner');
  b.hidden = !lines.length;
  b.innerHTML = lines.join('<br>');
  b.className = 'banner' + (stale || chargerStale || (st.car || '').startsWith('zero offline') ? '' : ' warn');
}
async function loadToday() {
  try {
    const t = await getJSON('/api/today'), d = t.today, y = t.yesterday;
    const cell = (k, v) => '<div><div class="k">' + k + '</div><div class="v">' + v + '</div></div>';
    const line = r => kwh(r.pv_kwh) + ' kWh sun, ' + kwh(r.car_kwh) + ' kWh to the car in ' + r.sessions + (r.sessions === 1 ? ' session' : ' sessions') +
      (r.grid_kwh > 0.01 ? ', GRID USED ' + kwh(r.grid_kwh) + ' kWh' : ', no grid') + (r.soc_min != null ? ', battery low ' + r.soc_min + ' %' : '');
    $('today-kv').innerHTML = d ? [
      cell('Sun', kwh(d.pv_kwh) + ' kWh' + (d.pv_w_max ? ', peak ' + Math.round(d.pv_w_max) + ' W' : '')),
      cell('To the car', kwh(d.car_kwh) + ' kWh in ' + d.sessions + (d.sessions === 1 ? ' session' : ' sessions') + (d.car_hours ? ', ' + d.car_hours.toFixed(1) + ' h' : '')),
      cell('From the battery', kwh(d.car_from_batt_kwh) + ' kWh' + (d.soc_min != null ? ', low point ' + d.soc_min + ' %' : '')),
      cell('Grid', d.grid_kwh > 0.01 ? 'USED ' + kwh(d.grid_kwh) + ' kWh' : 'not used'),
      cell('Not charging', (d.low_hours || 0).toFixed(1) + ' h daylight without enough sun' + (d.nodata_hours ? ', ' + d.nodata_hours.toFixed(1) + ' h no data' : '') + (d.hard_hours ? ', ' + d.hard_hours.toFixed(1) + ' h hard stop' : '')),
    ].join('') : '<div class="hint">No rows for today yet.</div>';
    const fc = t.forecast || {};
    if (fc.today_kwh != null) $('today-kv').insertAdjacentHTML('beforeend', cell('Forecast', 'about ' + kwh(fc.today_kwh) + ' kWh today' + (fc.tomorrow_kwh != null ? ', ' + kwh(fc.tomorrow_kwh) + ' kWh tomorrow' : '')));
    $('yday-line').textContent = y ? 'Yesterday: ' + line(y) : '';
  } catch (e) {}
}
async function checkCar() {
  try { const r = await postJSON('/api/car/check', {}); $('car').textContent = 'checking\u2026'; $('reason').textContent = r.result; } catch (e) { alert(e.message); }
}
async function tick() {
  try {
    const [s, st] = await Promise.all([getJSON('/api/state'), getJSON('/api/status')]);
    const chargerStale = !st.time_epoch || Date.now() / 1000 - st.time_epoch > 90;
    const gi = s.grid_import_watts || 0;
    $('pv').innerHTML = (s.pv_watts || 0).toFixed(0) + '<em> W</em>';
    $('batt').innerHTML = (s.battery_volts || 0).toFixed(1) + '<em> V</em>';
    const age = s.time_epoch ? Date.now() / 1000 - s.time_epoch : 0, stale = !s.time_epoch || age > 120;
    const asOf = stale && s.time_epoch ? ' as of ' + new Date(s.time_epoch * 1000).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'}) : '';
    $('soc').textContent = s.battery_soc != null ? 'SOC ' + s.battery_soc.toFixed(0) + ' %' + (stale ? asOf + ' (inverter not answering)' : ' (inverter estimate)') : 'SOC \\u2014';
    showSoc(s, st, stale, asOf);
    const net = (s.battery_charge_amps || 0) - (s.battery_discharge_amps || 0);
    $('bflow').textContent = net ? (net > 0 ? 'charging ' : 'discharging ') + Math.abs(net).toFixed(0) + ' A' : '';
    $('pv1').textContent = 'PV1 ' + (s.pv1_watts || 0).toFixed(0) + ' W \u00b7 ' + (s.pv1_voltage || 0).toFixed(0) + ' V ' + (s.pv1_current || 0).toFixed(1) + ' A';
    $('pv2').textContent = s.pv2_watts != null ? 'PV2 ' + s.pv2_watts.toFixed(0) + ' W \u00b7 ' + (s.pv2_voltage || 0).toFixed(0) + ' V ' + (s.pv2_current || 0).toFixed(1) + ' A'
      : (s.pv2_status === 'off' ? 'PV2 not used' : 'PV2 not reported' + (s.pv2_status ? ' (' + s.pv2_status.split(' (')[0] + ')' : ''));
    $('pv2').title = s.pv2_status || '';
    $('pvpct').textContent = rated ? Math.round(100 * (s.pv_watts || 0) / rated) + ' % of ' + rated + ' W rated' : '';
    $('load').textContent = (s.load_watts || 0).toFixed(0) + ' W';
    $('loadsub').textContent = meterWords(s);
    $('loadsub').className = 'hint' + (s.car_meter_status && s.car_meter_status !== 'ok' && s.car_meter_status !== 'off' ? ' bad' : '');
    $('grid').textContent = s.grid_active ? 'IN USE ' + gi.toFixed(0) + ' W' : 'not used';
    $('grid').className = 'value ' + (s.grid_active || gi > 50 ? 'bad' : 'ok');
    $('mode').textContent = s.inverter_mode_name || '\\u2014';
    $('mode').className = 'value ' + (s.inverter_mode === 'B' ? 'ok' : 'bad');
    drawFlow(stale ? {...s, pv_watts: 0, load_watts: 0, grid_import_watts: 0, battery_charge_amps: 0, battery_discharge_amps: 0} : s, chargerStale ? {...st, charging: false, amps: 0, car_watts: 0} : st);
    const zeroDown = (st.car || '').startsWith('zero offline');
    $('car').textContent = chargerStale ? '\\u2014' : (zeroDown ? 'Car Pi offline' : (st.charging ? st.amps + ' A' + (st.car_soc != null ? ' \\u00b7 ' + Math.round(st.car_soc) + ' %' + (st.car_limit ? ' of ' + st.car_limit : '') : '') : carWords(st)));
    $('car').className = 'value ' + (zeroDown ? 'bad' : (st.charging && !chargerStale ? 'ok' : ''));
    const others = (st.cars || []).slice(1);
    $('car-k').textContent = others.length ? (st.car_name || 'Car') : 'Car';
    $('car2').textContent = chargerStale ? '' : others.map(c => c.name + ': ' + carWords(c)).join('; ');
    paused = !!st.paused;
    if (pausePending !== null && paused === pausePending) pausePending = null;  // the charger has acted on the button
    $('pausebtn').textContent = pausePending !== null ? (pausePending ? 'Pausing\u2026' : 'Resuming\u2026') : (paused ? 'Resume' : 'Pause');
    $('pausefor').style.display = paused ? 'none' : '';
    fast = !!st.fast;
    if (fastPending !== null && fast === fastPending) fastPending = null;
    $('fastbtn').textContent = fastPending !== null ? (fastPending ? 'Starting\u2026' : 'Stopping\u2026') : (fast ? 'Stop fast charge' : 'Fast charge');
    $('fastfor').style.display = fast ? 'none' : '';
    $('ctl').textContent = (st.battery_mode || '').replace('_', ' ') + (st.bonus ? ' + bonus' : (st.bonus_enabled ? ' \\u00b7 bonus armed' : '')) + ' \\u00b7 ' + (st.backend || '');
    $('headline').innerHTML = headline(st, chargerStale) + (st.busy && !chargerStale ? ' <small>\u00b7 ' + esc(st.busy) + '\u2026</small>' : '');
    $('headline').className = 'headline' + (chargerStale || st.tag === 'hard' || st.tag === 'no_data' || zeroDown ? ' bad' : '');
    $('reason').textContent = (st.reason || '') + (st.last_error ? '  |  ' + st.last_error : '');
    showBanner(s, st, stale, chargerStale);
    $('stamp').textContent = stale ? 'inverter quiet since ' + ((s.time || '').slice(11, 16) || 'boot') : (s.time || '').slice(11, 19);
  } catch (e) { $('stamp').textContent = 'offline'; $('hdr-soc').className = 'pill stale'; $('banner').hidden = false; $('banner').className = 'banner'; $('banner').textContent = 'Cannot reach the Pi. Same Wi-Fi? Is it powered?'; }
}
async function togglePause() {
  const hours = $('pausefor').value;
  if (!paused && !confirm('Pause solar charging ' + $('pausefor').selectedOptions[0].text + '? The Pi sends one stop, then leaves the car alone.')) return;
  pausePending = !paused;
  $('pausebtn').textContent = pausePending ? 'Pausing\u2026' : 'Resuming\u2026';
  try { await postJSON('/api/pause', {paused: !paused, hours}); } catch (e) { pausePending = null; alert(e.message); }
  setTimeout(tick, 700);
  setTimeout(tick, 2500);
}
let fast = false, fastPending = null, pausePending = null;
for (const n of [90, 80, 70, 60, 50, 40, 30, 20]) {
  const o = document.createElement('option'); o.value = n; o.textContent = 'from the shed until its battery is at ' + n + ' %';
  $('fastfor').appendChild(o);
}
try { $('fastfor').value = localStorage.getItem('fastfor') || '0'; } catch (e) {}
$('fastfor').onchange = () => { try { localStorage.setItem('fastfor', $('fastfor').value); } catch (e) {} };
async function toggleFast() {
  const floor = Number($('fastfor').value);
  const ask = floor ? 'Charge as fast as the plug allows from the shed, until its battery is down to ' + floor + ' %? The no-grid rule still applies; then solar rules again.'
                    : 'Charge as fast as the plug allows, from the grid if needed? It ends by itself when the car is full or unplugged.';
  if (!fast && !confirm(ask)) return;
  fastPending = !fast;
  $('fastbtn').textContent = fastPending ? 'Starting\u2026' : 'Stopping\u2026';
  try { await postJSON('/api/fast', {on: !fast, floor}); } catch (e) { fastPending = null; alert(e.message); }
  setTimeout(tick, 700);
  setTimeout(tick, 2500);
}
let statDays = 30;
let lastWidth = window.innerWidth, resizeTimer = null;
window.addEventListener('resize', () => {  // iPhone Safari fires resize while scrolling (toolbar); only redraw for a real width change
  if (window.innerWidth === lastWidth) return;
  lastWidth = window.innerWidth; clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => { if ($('stats').classList.contains('on')) loadStats(); }, 250);
});
try { statDays = parseInt(localStorage.getItem('statDays') || '30'); } catch (e) {}
for (const b of document.querySelectorAll('#ranges button')) b.onclick = () => { statDays = parseInt(b.dataset.days); try { localStorage.setItem('statDays', statDays); } catch (e) {} loadStats(); };
const kwh = v => (v || 0).toFixed(v >= 100 ? 0 : v >= 10 ? 1 : 2);
const fahr = c => c == null ? null : Math.round(c * 9 / 5 + 32);
// One tooltip for every chart. Bars carry their text in data-tip; the day curve
// finds the nearest 5-minute point under the pointer.
const tip = document.createElement('div'); tip.className = 'tip'; document.body.appendChild(tip);
function showTip(html, cx, cy) {
  tip.innerHTML = html; tip.style.display = 'block';
  const r = tip.getBoundingClientRect();
  tip.style.left = Math.max(4, Math.min(cx + 14, window.innerWidth - r.width - 6)) + 'px';
  tip.style.top = (cy - r.height - 16 > 4 ? cy - r.height - 16 : cy + 20) + 'px';
}
function hideTip() { tip.style.display = 'none'; }
const sw = color => '<i class="sw" style="background:' + color + '"></i>';
function pointerXY(e) { const p = e.touches ? e.touches[0] : e; return [p.clientX, p.clientY]; }
function barHover(e) {
  const el = e.target.closest('[data-tip]');
  if (!el) { hideTip(); return; }
  const [cx, cy] = pointerXY(e);
  showTip(el.dataset.tip, cx, cy);
  if (e.touches) e.preventDefault();
}
for (const ev of ['mousemove', 'touchstart', 'touchmove']) $('chart').addEventListener(ev, barHover, {passive: false});
$('chart').addEventListener('click', e => { const g = e.target.closest('[data-day]'); if (g) loadDay(g.dataset.day); });
$('chart').addEventListener('mouseleave', hideTip);
document.addEventListener('touchstart', e => { if (!e.target.closest('.chart')) hideTip(); }, {passive: true});
function barChart(rows, key, label) {
  // Stacked PV1/PV2 bar plus a thinner car bar per row. Plain SVG, no library.
  if (!rows.length) return '<p class="hint">Nothing recorded yet.</p>';
  const W = Math.max(320, $('chart').clientWidth || 980), H = W < 600 ? 190 : 230, L = 38, B = 28, T = 10, n = rows.length, bw = (W - L - 8) / n;
  const top = Math.max(1, ...rows.map(r => Math.max(r.pv_kwh || 0, r.car_kwh || 0))) * 1.1;
  const y = v => T + (H - T - B) * (1 - v / top);
  let out = '<svg viewBox="0 0 ' + W + ' ' + H + '">';
  for (let i = 0; i <= 4; i++) {
    const v = top * i / 4, yy = y(v);
    out += '<line x1="' + L + '" x2="' + W + '" y1="' + yy + '" y2="' + yy + '" stroke="rgba(255,255,255,0.08)"/>' +
      '<text x="' + (L - 4) + '" y="' + (yy + 4) + '" text-anchor="end">' + v.toFixed(v < 10 ? 1 : 0) + '</text>';
  }
  const step = Math.ceil(n / (W > 600 ? 14 : 5));
  rows.forEach((r, i) => {
    const x = L + i * bw, w = Math.max(1, bw * 0.62), pv1 = r.pv1_kwh || 0, pv2 = r.pv2_kwh || 0, car = r.car_kwh || 0;
    const tipFor = which => esc('<b>' + esc(r[key]) + '</b><br>' + [
      ['pv1', '#d4a017', 'PV1 string', kwh(pv1) + ' kWh'], ['pv2', '#f0d78c', 'PV2 string', kwh(pv2) + ' kWh'],
      ['pv', '#d4a017', 'PV total', kwh(r.pv_kwh) + ' kWh'], ['car', '#3ecf7a', 'Car', kwh(car) + ' kWh' + (r.car_from_batt_kwh ? ' (' + kwh(r.car_from_batt_kwh) + ' from battery)' : '')],
    ].map(([k, c, name, v]) => '<span' + (k === which ? ' class="on"' : '') + '>' + sw(c) + name + ': ' + v + '</span>').join('<br>'));
    // Invisible full-height hit area behind the bars so thin bars and empty days still answer.
    out += '<g' + (key === 'day' ? ' data-day="' + esc(r.day) + '" style="cursor:pointer"' : '') + '><rect x="' + x + '" y="' + T + '" width="' + bw + '" height="' + (H - T - B) + '" fill="transparent" data-tip="' + tipFor('pv') + '"/>' +
      '<rect x="' + x + '" y="' + y(pv1) + '" width="' + w + '" height="' + (y(0) - y(pv1)) + '" fill="#d4a017" data-tip="' + tipFor('pv1') + '"/>' +
      '<rect x="' + x + '" y="' + y(pv1 + pv2) + '" width="' + w + '" height="' + (y(pv1) - y(pv1 + pv2)) + '" fill="#f0d78c" data-tip="' + tipFor('pv2') + '"/>' +
      '<rect x="' + (x + w * 0.55) + '" y="' + y(car) + '" width="' + (w * 0.45) + '" height="' + (y(0) - y(car)) + '" fill="#3ecf7a" opacity="0.9" data-tip="' + tipFor('car') + '"/></g>';
    if (i % step === 0) out += '<text x="' + (x + w / 2) + '" y="' + (H - 8) + '" text-anchor="middle">' + esc(label(r[key])) + '</text>';
  });
  return out + '</svg>';
}
let dayGeom = null;  // what dayChart drew, so the hover can find the point under the pointer
function dayHover(e) {
  const g = dayGeom, svg = $('today').querySelector('svg');
  if (!g || !svg) return;
  const [cx, cy] = pointerXY(e), box = svg.getBoundingClientRect();
  const px = (cx - box.left) * g.W / box.width;  // viewBox units
  let best = null, dist = 1e9;
  for (const p of g.points) { const d = Math.abs(g.x(p.t) - px); if (d < dist) { dist = d; best = p; } }
  if (!best || dist > g.W / 12) { hideTip(); svg.querySelector('#marker').setAttribute('opacity', 0); return; }
  const when = new Date(best.t * 1000), hhmm = when.getHours() + ':' + String(when.getMinutes()).padStart(2, '0');
  const rows = [['#d4a017', 'PV', best.pv_w + ' W' + (best.pv2_w ? ' (PV1 ' + best.pv1_w + ', PV2 ' + best.pv2_w + ')' : '')],
                ['#4c8dff', 'Shed load, car included', best.load_w + ' W'], ['#3ecf7a', 'Car', best.car_w + ' W']];
  let html = '<b>' + hhmm + '</b> (5-minute average)<br>' + rows.map(([c, n, v]) => sw(c) + n + ': ' + v).join('<br>');
  if (best.soc != null) html += '<br>' + sw('#fff') + 'Battery: ' + best.soc + ' %' + (best.batt_v ? ', ' + best.batt_v + ' V' : '');
  showTip(html, cx, cy);
  const m = svg.querySelector('#marker'), xx = g.x(best.t).toFixed(1);
  m.setAttribute('opacity', 1);
  m.querySelector('line').setAttribute('x1', xx); m.querySelector('line').setAttribute('x2', xx);
  m.querySelectorAll('circle').forEach((c, i) => { c.setAttribute('cx', xx); c.setAttribute('cy', g.y(best[['pv_w', 'load_w', 'car_w'][i]] || 0).toFixed(1)); });
  if (e.touches) e.preventDefault();
}
for (const ev of ['mousemove', 'touchstart', 'touchmove']) $('today').addEventListener(ev, dayHover, {passive: false});
$('today').addEventListener('mouseleave', () => { hideTip(); const m = $('today').querySelector('#marker'); if (m) m.setAttribute('opacity', 0); });
function dayChart(points, fc) {
  fc = fc || [];
  if (!points.length) { dayGeom = null; return '<p class="hint">No readings for this day.</p>'; }
  const W = Math.max(320, $('today').clientWidth || 980), H = W < 600 ? 170 : 200, L = 38, B = 22, T = 10;
  const d0 = new Date(points[0].t * 1000); d0.setHours(0, 0, 0, 0);
  const x = t => L + (W - L - 8) * ((t * 1000 - d0.getTime()) / 864e5);
  const top = Math.max(100, ...points.map(p => Math.max(p.pv_w, p.load_w, p.car_w)), ...fc.map(f => f[1])) * 1.1;
  const y = v => T + (H - T - B) * (1 - v / top);
  dayGeom = {points, W, x, y};
  const fcLine = fc.length > 1 ? '<polyline fill="none" stroke="#d4a017" stroke-opacity="0.55" stroke-width="1.5" stroke-dasharray="2 4" points="' +
    fc.map(f => x(f[0]).toFixed(1) + ',' + y(f[1]).toFixed(1)).join(' ') + '"/>' : '';
  let out = '<svg viewBox="0 0 ' + W + ' ' + H + '">';
  for (let i = 0; i <= 4; i++) { const v = top * i / 4; out += '<line x1="' + L + '" x2="' + W + '" y1="' + y(v) + '" y2="' + y(v) + '" stroke="rgba(255,255,255,0.08)"/><text x="' + (L - 4) + '" y="' + (y(v) + 4) + '" text-anchor="end">' + Math.round(v) + '</text>'; }
  for (let h = 0; h <= 24; h += (W < 600 ? 6 : 3)) { const xx = L + (W - L - 8) * h / 24; out += '<text x="' + xx + '" y="' + (H - 6) + '" text-anchor="middle">' + h + ':00</text>'; }
  const line = (k, color, width) => '<polyline fill="none" stroke="' + color + '" stroke-width="' + width + '" points="' + points.map(p => x(p.t).toFixed(1) + ',' + y(p[k] || 0).toFixed(1)).join(' ') + '"/>';
  const area = '<polygon fill="rgba(212,160,23,0.25)" points="' + x(points[0].t).toFixed(1) + ',' + y(0) + ' ' + points.map(p => x(p.t).toFixed(1) + ',' + y(p.pv_w).toFixed(1)).join(' ') + ' ' + x(points[points.length - 1].t).toFixed(1) + ',' + y(0) + '"/>';
  const socLine = '<polyline fill="none" stroke="rgba(255,255,255,0.55)" stroke-width="1.2" stroke-dasharray="4 3" points="' +
    points.filter(p => p.soc != null).map(p => x(p.t).toFixed(1) + ',' + (T + (H - T - B) * (1 - p.soc / 100)).toFixed(1)).join(' ') + '"/>';
  const marker = socLine + '<g id="marker" opacity="0"><line y1="' + T + '" y2="' + (H - B) + '" stroke="rgba(255,255,255,0.5)" stroke-dasharray="3 3"/>' +
    ['#d4a017', '#4c8dff', '#3ecf7a'].map(c => '<circle r="4" fill="' + c + '" stroke="#0b1424" stroke-width="1.5"/>').join('') + '</g>';
  return out + area + fcLine + line('pv_w', '#d4a017', 2) + line('load_w', '#4c8dff', 1.5) + line('car_w', '#3ecf7a', 2) + marker + '</svg>';
}
async function loadStats() {
  for (const b of document.querySelectorAll('#ranges button')) b.classList.toggle('on', parseInt(b.dataset.days) === statDays);
  const h = await getJSON('/api/history?days=' + statDays);
  const t = h.totals, label = statDays ? 'last ' + statDays + ' days' : 'all time';
  $('tot-title').textContent = 'Totals, ' + label + (t.days ? ' (' + t.days + ' days with data)' : '');
  const cell = (k, v) => '<div><div class="k">' + k + '</div><div class="v">' + v + '</div></div>';
  $('totals').innerHTML = t.days ? [
    cell('PV', kwh(t.pv_kwh) + ' kWh'), cell('PV1 / PV2', kwh(t.pv1_kwh) + ' / ' + kwh(t.pv2_kwh) + ' kWh'),
    cell('To car', kwh(t.car_kwh) + ' kWh' + (t.car_hours ? ' in ' + t.car_hours.toFixed(1) + ' h' : '')),
    cell('Car from battery', kwh(t.car_from_batt_kwh) + ' kWh'), cell('Grid', kwh(t.grid_kwh) + ' kWh' + (t.grid_hours ? ', ' + t.grid_hours.toFixed(1) + ' h' : '')),
    cell('Sun hours', (t.sun_hours || 0).toFixed(1) + ' h above ' + h.sun_min_watts + ' W'),
    cell('Peak PV', Math.round(t.pv_w_max) + ' W of ' + Math.round(h.array.total) + ' rated'),
    cell('Best day', t.best_day ? t.best_day + ', ' + kwh(t.best_day_kwh) + ' kWh' : '—'),
    cell('Per day', kwh(t.pv_kwh / t.days) + ' kWh PV, ' + kwh(t.car_kwh / t.days) + ' kWh car'),
  ].join('') : '<div class="hint">Nothing recorded yet. The reader adds a row every 5 minutes while it has inverter data.</div>';
  const monthly = h.months.length > 0 && h.days.length > 92;
  const rows = monthly ? h.months : h.days;
  $('chart').innerHTML = barChart(rows, monthly ? 'month' : 'day', v => monthly ? v.slice(2) : v.slice(5));
  $('chart-note').textContent = monthly ? 'One bar per month. Hover or touch a bar for its numbers.' : (rows.length ? 'Hover or touch a bar for its numbers.' : '');
  statDayShown = '';
  $('day-title').textContent = 'Today';
  $('today').innerHTML = dayChart(h.today, (h.forecast || {}).today_watts || []);
  $('today-note').textContent = forecastNote(h.forecast, h.days.length ? h.days[h.days.length - 1] : null);
  $('tbl-title').textContent = monthly ? 'Months' : 'Days';
  const n = v => v == null ? '—' : v;
  const hrs = v => (v || 0).toFixed(1);
  $('days').querySelector('tbody').innerHTML = rows.slice().reverse().map(r =>
    '<tr><td class="nw">' + esc(r.day || r.month) + '</td><td class="r wide">' + kwh(r.pv1_kwh) + '</td><td class="r wide">' + kwh(r.pv2_kwh) + '</td><td class="r"><b>' + kwh(r.pv_kwh) +
    '</b></td><td class="r wide">' + Math.round(r.pv_w_max || 0) + '</td><td class="r">' + hrs(r.sun_hours) + '</td><td class="r">' + kwh(r.car_kwh) +
    '</td><td class="r wide">' + kwh(r.car_from_batt_kwh) + '</td><td class="r">' + kwh(r.grid_kwh) + '</td><td class="r">' + n(r.soc_min) + '</td><td class="r wide">' + n(r.batt_v_min) +
    '</td><td class="r wide">' + (r.forecast_kwh != null ? kwh(r.forecast_kwh) : '\\u2014') + '</td><td class="r wide">' + n(fahr(r.temp_max)) + '</td><td class="r wide">' + hrs(r.nodata_hours) + '</td></tr>'
  ).join('') || '<tr><td colspan="14">No days yet.</td></tr>';
  const why = Object.entries(h.hours_labels).map(([k, label]) => cell(label, hrs(t[k]) + ' h'));
  why.push(cell('charging', hrs(t.car_hours) + ' h'), cell('hours recorded', hrs(t.hours_recorded) + ' h'));
  if (t.temp_max != null) why.push(cell('inverter hottest module', fahr(t.temp_max) + ' \u00b0F'));
  $('why').innerHTML = t.days ? why.join('') : '<div class="hint">Nothing yet.</div>';
  const sess = h.sessions || [];
  $('sess-title').textContent = 'Charging sessions, ' + label + (sess.length ? ' (' + sess.length + (sess.length >= 60 ? '+' : '') + ')' : '');
  const named = sess.some(s => s.car);
  $('sess-car').style.display = named ? '' : 'none';
  const carPct = s => s.car_soc_start == null ? '—' : s.car_soc_start + (s.car_soc_end != null ? ' \u2192 ' + s.car_soc_end : '');
  $('sessions').querySelector('tbody').innerHTML = sess.map(s =>
    '<tr><td class="nw">' + esc(s.time.replace('T', ' ')) + (s.adopted ? ' <span class="hint">(started by the car)</span>' : '') + '</td>' + (named ? '<td class="nw">' + esc(s.car || '') + '</td>' : '') + '<td class="r">' + s.hours.toFixed(2) +
    '</td><td class="r">' + s.amps_max + '</td><td class="r"><b>' + kwh(s.car_kwh) + '</b></td><td class="r wide">' + kwh(s.car_from_batt_kwh) +
    '</td><td class="wide">' + esc(s.battery_mode || '') + '</td><td class="r wide">' + carPct(s) + '</td><td title="' + esc(s.ended_detail || '') + '">' + esc(s.ended || 'still charging') + '</td></tr>'
  ).join('') || '<tr><td colspan="9">No sessions in this range.</td></tr>';
  const evs = h.events || [];
  $('ev-title').textContent = 'Events, ' + label + (evs.length >= 80 ? ' (latest 80; download the CSV for all)' : '');
  $('events').querySelector('tbody').innerHTML = evs.map(e =>
    '<tr><td class="nw">' + esc(e.time.replace('T', ' ')) + '</td><td class="wide">' + esc(e.source + ' ' + e.kind) + '</td><td>' + esc(e.detail) + '</td></tr>'
  ).join('') || '<tr><td colspan="3">No events in this range.</td></tr>';
}
let statDayShown = '';  // '' = today
function forecastNote(fc, dayRow) {
  if (!fc || fc.today_kwh == null) return fc && fc.error ? 'Forecast: ' + fc.error : '';
  const sofar = dayRow && dayRow.day === new Date().toISOString().slice(0, 10) ? kwh(dayRow.pv_kwh) + ' kWh so far, ' : '';
  return 'Forecast (forecast.solar): ' + sofar + 'about ' + kwh(fc.today_kwh) + ' kWh today' + (fc.tomorrow_kwh != null ? ', about ' + kwh(fc.tomorrow_kwh) + ' kWh tomorrow' : '') + '.';
}
async function loadDay(day) {
  if (!day) { const h = await getJSON('/api/history?days=1'); statDayShown = ''; $('day-title').textContent = 'Today'; $('today').innerHTML = dayChart(h.today, (h.forecast || {}).today_watts || []); $('today-note').textContent = forecastNote(h.forecast, h.days[h.days.length - 1] || null); return; }
  const d = await getJSON('/api/day?day=' + day);
  statDayShown = day;
  $('day-title').textContent = day === new Date().toISOString().slice(0, 10) ? 'Today' : new Date(day + 'T12:00:00').toLocaleDateString([], {weekday: 'short', month: 'short', day: 'numeric'});
  $('today').innerHTML = dayChart(d.points, d.forecast_watts || []);
  const pv = d.points.reduce((a, p) => a + (p.pv_w || 0) / 12, 0) / 1000, car = d.points.reduce((a, p) => a + (p.car_w || 0) / 12, 0) / 1000;
  $('today-note').textContent = d.points.length ? kwh(pv) + ' kWh sun, ' + kwh(car) + ' kWh to the car' + (d.forecast_kwh != null ? ', forecast was ' + kwh(d.forecast_kwh) + ' kWh' : '') + '.' : '';
  $('today').scrollIntoView({behavior: 'smooth', block: 'nearest'});
}
function stepDay(n) {
  const base = statDayShown || new Date().toISOString().slice(0, 10);
  const d = new Date(base + 'T12:00:00'); d.setDate(d.getDate() + n);
  const day = d.toISOString().slice(0, 10), today = new Date().toISOString().slice(0, 10);
  if (day > today) return;
  loadDay(day === today ? '' : day);
}
let schema = null;
async function loadSettings() {
  schema = await getJSON('/api/settings');
  const sel = $('battery_mode');
  sel.innerHTML = Object.keys(schema.modes).map(m => '<option value="' + m + '">' + m.replace('_', ' ') + '</option>').join('');
  sel.value = schema.settings.battery_mode;
  sel.onchange = () => { $('modehint').textContent = schema.modes[sel.value]; };
  sel.onchange();
  const ports = ['auto', ...schema.ports];
  if (!ports.includes(schema.settings.inverter_port)) ports.push(schema.settings.inverter_port);
  $('inverter_port').innerHTML = ports.map(p => '<option value="' + p + '">' +
    (p === 'auto' ? 'auto (first USB serial or HID device found)' : p) + '</option>').join('');
  $('inverter_port').value = schema.settings.inverter_port;
  $('inverter_check_crc').checked = schema.settings.inverter_check_crc;
  $('porthint').textContent = schema.ports.length ? 'Detected: ' + schema.ports.join(', ') : 'No inverter cable detected right now.';
  const field = ([k, f]) => '<label>' + f.label.replace(/^Bonus: /, '') + '<input type="number" step="any" id="f-' + k + '" min="' + f.min + '" max="' + f.max +
    '" value="' + schema.settings[k] + '"></label>';
  const entries = Object.entries(schema.fields);
  $('fields').innerHTML = entries.filter(([k]) => !k.startsWith('bonus_')).map(field).join('');
  $('bonus-fields').innerHTML = entries.filter(([k]) => k.startsWith('bonus_')).map(field).join('');
  $('bonus_enabled').checked = !!schema.settings.bonus_enabled;
  let html = '', group = '';
  for (const f of schema.system) {
    if (f.group !== group) {
      html += (group ? '</div></details>' : '') + '<details class="group"><summary>' + esc(f.group) + '</summary>';
      if (f.group === 'Safety limits') html += '<p class="hint">These protect the battery and the no-grid rule. Change them only with a reason.</p>';
      if (f.group === 'Car circuit meter') html += '<p class="hint">Optional. A PZEM-016 powered from the car circuit, its clamp around the hot wire of that circuit, on a USB RS485 adapter in the Pi. With it the Pi measures what the car outlet draws instead of guessing from the inverter load, so a heater in the shed can no longer look like the car and a car on a house plug is told apart at once. Leave it on "No meter" until the hardware is in.</p>';
      html += '<div class="fields">';
      group = f.group;
    }
    const id = 'c-' + f.key.replace(/\\./g, '_');
    if (f.kind === 'choice') {
      html += '<label>' + esc(f.label) + '<select id="' + id + '">' + Object.entries(f.choices).map(([k, v]) =>
        '<option value="' + esc(k) + '"' + (k === f.value ? ' selected' : '') + '>' + esc(v) + '</option>').join('') + '</select></label>';
    } else if (f.kind === 'bool') {
      html += '<label style="display:flex; gap:0.5rem; align-items:center; align-self:end"><input type="checkbox" style="width:auto" id="' +
        id + '"' + (f.value ? ' checked' : '') + '> ' + esc(f.label) + '</label>';
    } else if (f.kind === 'secret') {
      html += '<label>' + esc(f.label) + '<input type="password" autocomplete="off" id="' + id + '" placeholder="' +
        (f.value ? 'saved; leave blank to keep' : 'not set') + '"></label>';
    } else if (f.kind === 'port') {
      const ports = ['auto', ...schema.ports];
      if (!ports.includes(f.value)) ports.push(f.value);
      html += '<label>' + esc(f.label) + '<select id="' + id + '">' + ports.map(p => '<option value="' + esc(p) + '"' + (p === f.value ? ' selected' : '') + '>' +
        (p === 'auto' ? 'auto (an FTDI or other USB serial adapter, never the inverter port)' : esc(p)) + '</option>').join('') + '</select></label>';
    } else {
      const num = f.kind !== 'text';
      html += '<label>' + esc(f.label) + '<input id="' + id + '" type="' + (num ? 'number' : 'text') + '"' +
        (num ? ' step="any" min="' + f.min + '" max="' + f.max + '"' : ' spellcheck="false"') + ' value="' + esc(f.value) + '"></label>';
    }
  }
  $('sysfields').innerHTML = html + (group ? '</div></details>' : '');
  const sys = Object.fromEntries(schema.system.map(f => [f.key, f.value]));
  $('blecar-row').style.display = sys['tesla.vin2'] ? '' : 'none';
  $('blecar').options[0].text = sys['tesla.name'] || 'first car';
  $('blecar').options[1].text = sys['tesla.name2'] || 'second car';
}
async function saveSystem(ev) {
  ev.preventDefault();
  const body = {};
  for (const f of schema.system) {
    const el = $('c-' + f.key.replace(/\\./g, '_'));
    if (f.kind === 'bool') body[f.key] = el.checked;
    else if (f.kind === 'secret') { if (el.value) body[f.key] = el.value; }
    else body[f.key] = el.value;
  }
  try {
    await postJSON('/api/config', body);
    $('sysmsg').textContent = 'Saved. The charger picks it up within 10 seconds.'; $('sysmsg').className = 'ok';
    loadSettings();
  } catch (e) { $('sysmsg').textContent = e.message; $('sysmsg').className = 'bad'; }
}
async function changePassword(ev) {
  ev.preventDefault();
  try {
    await postJSON('/api/password', {current: $('pw-old').value, new: $('pw-new').value});
    $('pwmsg').textContent = 'Password changed. Other devices must log in again.'; $('pwmsg').className = 'ok';
    $('pw-old').value = $('pw-new').value = '';
  } catch (e) { $('pwmsg').textContent = e.message; $('pwmsg').className = 'bad'; }
}
async function logout() {
  await fetch('/logout', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
  location.href = '/login';
}
async function save(ev) {
  ev.preventDefault();
  const body = {battery_mode: $('battery_mode').value, inverter_port: $('inverter_port').value,
                inverter_check_crc: $('inverter_check_crc').checked, bonus_enabled: $('bonus_enabled').checked};
  for (const k of Object.keys(schema.fields)) body[k] = Number($('f-' + k).value);
  try {
    await postJSON('/api/settings', body);
    $('msg').textContent = 'Saved. The charger uses it on its next loop.'; $('msg').className = 'ok';
    loadSettings();
  } catch (e) { $('msg').textContent = e.message; $('msg').className = 'bad'; }
}
async function loadLogs() {
  const fill = (box, lines, empty) => { box.textContent = (lines || []).join('\\n') || empty; box.scrollTop = box.scrollHeight; };
  const data = await getJSON('/api/log');
  fill($('logbox'), data.lines, 'No charger log yet.');
  const j = await getJSON('/api/journal');
  fill($('journalbox'), j.lines, 'No journal here (not running under systemd).');
}
async function loadPi() {
  const p = await getJSON('/api/pi');
  const w = p.wifi || {};
  const wifi = w.hotspot ? 'FALLBACK HOTSPOT ' + ((p.hotspot && p.hotspot.ssid) || '') : (w.ssid ? w.ssid + (w.signal != null ? ' \\u00b7 ' + w.signal + ' %' : '') : (w.available ? 'not connected' : 'n/a'));
  const cpu = p.cpu_temp != null ? fahr(p.cpu_temp) + ' \\u00b0F' : 'n/a';
  const rows = [
    ['Hostname', p.hostname + '.local'], ['Software', p.version || 'unknown'], ['Addresses', (p.addresses || []).join(', ') || 'none'],
    ['Secure address', p.https_port ? 'https://' + p.hostname + '.local:' + p.https_port + ' (certificate setup: /setup)' : 'off (openssl missing?); plain http only'],
    ['Wi-Fi', wifi],
    ['Uptime', p.uptime || 'n/a'], ['CPU', cpu + (p.throttle ? ' \\u00b7 ' + p.throttle : '')],
    ['Memory free', p.memory_free_mb != null ? p.memory_free_mb + ' MB' : 'n/a'], ['SD card free', p.disk_free_gb + ' GB'],
    ['Clock', p.time_synced == null ? 'n/a' : (p.time_synced ? 'synced' : 'NOT synced')],
    ['Charger service', p.services.charger], ['Inverter reader service', p.services.reader],
    ['Pi at the car', 'checking\\u2026'],
  ];
  const bad = v => /NOT|failed|inactive|HOTSPOT|NOW:|cannot|offline|MISSING/.test(v);
  const cell = ([k, v], i) => '<div id="pirow' + i + '"><div class="k">' + k + '</div><div class="v' + (bad(v) ? ' bad' : '') + '">' + esc(v) + '</div></div>';
  $('pigrid').innerHTML = rows.map(cell).join('');
  getJSON('/api/status').then(st => {
    if (st.backend !== 'ble') { $('pirow' + (rows.length - 1)).outerHTML = cell(['Pi at the car', 'not used (backend ' + (st.backend || '?') + ')'], rows.length - 1); return; }
    return getJSON('/api/zero').then(z => {
      const text = z.ok ? 'reachable: ' + z.result.split('\\n').slice(1).map(l => l.split(': ')[1]).join(', ') : z.result;
      $('pirow' + (rows.length - 1)).outerHTML = cell(['Pi at the car', text], rows.length - 1);
    });
  }).catch(() => {});
  $('pinote').textContent = p.sudo_ok ? '' : 'The dashboard cannot restart services or change Wi-Fi on this machine (no sudo allowlist). Run install.sh again.';
  $('wifinow').textContent = w.hotspot ? 'The Pi is running its fallback hotspot because it could not reach a known network. Join a network below; the hotspot goes away when that works.'
    : (w.ssid ? 'Connected to ' + w.ssid + '. Joining another network switches the Pi over and remembers both.' : 'Not connected to Wi-Fi.');
  $('hotspot').textContent = p.hotspot ? 'If the Pi cannot reach any known Wi-Fi for 8 minutes it starts its own hotspot. Wi-Fi name ' + p.hotspot.ssid +
    ', password ' + p.hotspot.password + '. Join it from a phone and open ' + p.hotspot.url : '';
}
async function scanWifi() {
  $('wifimsg').textContent = 'scanning\\u2026'; $('wifimsg').className = '';
  try {
    const data = await getJSON('/api/wifi');
    const sel = $('wifi-ssid');
    sel.innerHTML = '<option value="">choose a network</option>' + data.networks.map(n =>
      '<option value="' + esc(n.ssid) + '">' + esc(n.ssid) + ' (' + n.signal + ' %' + (n.secure ? '' : ', open') + (data.known.includes(n.ssid) ? ', known' : '') + ')</option>').join('');
    $('wifimsg').textContent = data.networks.length ? data.networks.length + ' networks found' : 'nothing found';
  } catch (e) { $('wifimsg').textContent = e.message; $('wifimsg').className = 'bad'; }
}
async function joinWifi(ev) {
  ev.preventDefault();
  const ssid = $('wifi-text').value.trim() || $('wifi-ssid').value;
  if (!ssid) { $('joinmsg').textContent = 'pick or type a network'; $('joinmsg').className = 'bad'; return; }
  if (!confirm('Join "' + ssid + '"? If it works, this page may stop responding at the old address.')) return;
  $('joinmsg').textContent = 'joining, up to a minute\\u2026'; $('joinmsg').className = '';
  try {
    const r = await postJSON('/api/wifi', {ssid, password: $('wifi-pw').value});
    $('joinmsg').textContent = r.result; $('joinmsg').className = 'ok'; $('wifi-pw').value = '';
    loadPi();
  } catch (e) { $('joinmsg').textContent = e.message; $('joinmsg').className = 'bad'; }
}
async function ble(what, question) {
  if (!confirm(question)) return;
  const box = $('blemsg'); box.style.display = 'block'; box.className = ''; box.textContent = 'working, up to 90 seconds\\u2026';
  try { const r = await postJSON('/api/ble', {what, car: $('blecar').value}); box.textContent = r.result; box.className = 'ok'; }
  catch (e) { box.textContent = e.message; box.className = 'bad'; }
}
async function piAction(action, question) {
  if (!confirm(question)) return;
  $('actmsg').textContent = 'working\\u2026'; $('actmsg').className = 'reason';
  try {
    const r = await postJSON('/api/pi/action', {action});
    $('actmsg').textContent = r.result; $('actmsg').className = 'reason ok';
    if (action === 'restart_reader') setTimeout(loadPi, 6000);
  } catch (e) { $('actmsg').textContent = e.message; $('actmsg').className = 'reason bad'; }
}
tick(); setInterval(tick, 5000);
loadToday(); setInterval(loadToday, 60000);
setInterval(() => { if ($('logs').classList.contains('on')) loadLogs(); }, 10000);
</script>
"""


LOGIN_HTML = """<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Shed solar">
<meta name="theme-color" content="#0c2340">
<title>Shed Solar</title>
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" href="/favicon-32.png" type="image/png" sizes="32x32">
<link rel="icon" href="/favicon-64.png" type="image/png" sizes="64x64">
<link rel="icon" href="/icon.svg" type="image/svg+xml" sizes="any">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>
  :root { color-scheme: dark; }
  body { margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 16px;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif; color: #e8eef8;
    background: radial-gradient(700px 400px at 0% 0%, rgba(30, 77, 140, 0.5), transparent 60%), #0c2340; }
  input:focus-visible, button:focus-visible { outline: 2px solid #f0d78c; outline-offset: 2px; }
  button { cursor: pointer; }
  form { width: min(100%, 340px); background: rgba(14, 32, 58, 0.78); border-top: 3px solid #d4a017;
    border-radius: 16px; padding: 1.4rem; display: grid; gap: 0.9rem; }
  h1 { margin: 0; font-size: 1.3rem; font-weight: 600; } h1 span { color: #f0d78c; }
  input { font: inherit; color: inherit; background: rgba(0,0,0,0.3); border: 1px solid rgba(255,255,255,0.15);
    border-radius: 10px; padding: 0.65rem; }
  button { border: 0; border-radius: 999px; padding: 0.7rem; font: inherit; font-weight: 600; background: #d4a017; color: #1a1404; }
  .pw { position: relative; display: grid; }
  .pw input { padding-right: 4.2rem; }
  .pw .eye { position: absolute; right: 0.4rem; top: 50%; transform: translateY(-50%); padding: 0.3rem 0.7rem;
    font-size: 0.8rem; font-weight: 500; background: transparent; color: #f0d78c; border: 1px solid rgba(212,160,23,0.5); }
  #msg { color: #ff8d8d; font-size: 0.85rem; min-height: 1em; }
  h1 svg { width: 1.15em; height: 1.15em; vertical-align: -0.14em; margin-right: 0.15em; }
  .hint { color: #93a4c3; font-size: 0.8rem; margin: 0; line-height: 1.45; }
  .hint:empty { display: none; }
  .hint a { color: #f0d78c; }
</style>
<!--ICONS-->
<!-- A plain HTML form, posted the ordinary way: that is what Safari, Bitwarden
     and the other password managers look for when they offer to fill or save. -->
<form method="post" action="/login">
  <h1><svg aria-hidden="true"><use href="#i-sun"/></svg>Shed <span>solar</span></h1>
  <input type="text" name="username" autocomplete="username" value="shed" aria-label="Name" hidden>
  <!-- No autofocus: focusing the field on load makes iOS launch the password
       manager before the page has even drawn, which feels like a hang. -->
  <div class="pw">
    <input type="password" id="password" name="password" placeholder="Password" autocomplete="current-password" required>
    <button type="button" class="eye" onclick="var p=document.getElementById('password'); p.type = p.type === 'password' ? 'text' : 'password'; this.textContent = p.type === 'password' ? 'show' : 'hide'">show</button>
  </div>
  <button type="submit">Log in</button>
  <div id="msg"><!--MSG--></div>
  <p class="hint"><!--HTTPS--></p>
</form>
"""

# Shown without login: how to trust the Pi's certificate so the secure address works.
SETUP_HTML = """<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#0c2340">
<title>Shed Solar setup</title>
<link rel="icon" href="/favicon-32.png" type="image/png" sizes="32x32">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>
  :root { color-scheme: dark; }
  body { margin: 0; padding: 16px; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif; color: #e8eef8;
    background: radial-gradient(700px 400px at 0% 0%, rgba(30, 77, 140, 0.5), transparent 60%), #0c2340; line-height: 1.5; }
  main { max-width: 560px; margin: 0 auto; }
  h1 { font-size: 1.3rem; font-weight: 600; margin: 0.4rem 0 0.6rem; } h1 span { color: #f0d78c; }
  h2 { font-size: 0.8rem; color: #f0d78c; letter-spacing: 0.06em; text-transform: uppercase; margin: 1.4rem 0 0.4rem; }
  p { margin: 0.5rem 0; } ol { padding-left: 1.3rem; margin: 0.3rem 0; } li { margin: 0.45rem 0; }
  a { color: #f0d78c; } code { color: #f0d78c; }
  .btn { display: inline-block; text-decoration: none; border-radius: 999px; padding: 0.65rem 1.2rem; font-weight: 600;
    background: #d4a017; color: #1a1404; margin: 0.3rem 0.5rem 0.3rem 0; }
  .btn.ghost { background: transparent; color: #f0d78c; border: 1px solid rgba(212,160,23,0.5); }
  .muted { color: #93a4c3; font-size: 0.85rem; }
</style>
<main>
  <h1>Shed <span>solar</span>: trust the Pi's certificate</h1>
  <p>The dashboard is served over https with a certificate the Pi made itself. Until a device trusts it,
  the browser shows a warning you can click through, and Safari, Bitwarden and the other password managers
  refuse to fill the password. Trust it once per phone or computer and both go away.</p>
  <p><a class="btn" href="https://<!--HOST-->:<!--PORT-->/">https://<!--HOST-->:<!--PORT--></a>
     <a class="btn ghost" href="/ca.crt">Download the certificate</a></p>
  <h2>iPhone or iPad, once</h2>
  <ol>
    <li>Tap <b>Download the certificate</b> above and <b>Allow</b> the configuration profile.</li>
    <li>Open <b>Settings</b>. Tap <b>Profile Downloaded</b> at the top (or General &rarr; VPN &amp; Device Management), then <b>Install</b>.</li>
    <li>Settings &rarr; <b>General</b> &rarr; <b>About</b> &rarr; scroll to the bottom &rarr; <b>Certificate Trust Settings</b> &rarr; turn on <b>Shed solar CA</b>.</li>
    <li>Open the secure address above, log in, and add it to your Home Screen from there (Share &rarr; Add to Home Screen). Remove the old icon.</li>
  </ol>
  <h2>Mac</h2>
  <p>Download the certificate, open it (it lands in Keychain Access), double-click it there and set Trust &rarr; <b>Always Trust</b>.</p>
  <h2>Android</h2>
  <p>Download it, then Settings &rarr; Security &rarr; Encryption &amp; credentials &rarr; Install a certificate &rarr; <b>CA certificate</b>.</p>
  <h2>Windows and Linux browsers</h2>
  <p>Chrome and Edge: <code>chrome://settings/certificates</code> &rarr; Authorities &rarr; Import. Firefox: Settings &rarr; Privacy &amp; Security &rarr; Certificates &rarr; View &rarr; Authorities &rarr; Import.</p>
  <p class="muted">The certificate covers only this Pi (<!--HOST--> and its addresses, including the fallback hotspot) and is signed by a
  certificate authority that exists only on this Pi. The old http address simply forwards here.</p>
</main>
"""

# Icons used by both pages, as SVG symbols: a happy sun and a solar panel on a post.
ICONS = """<svg width="0" height="0" style="position:absolute" aria-hidden="true">
  <symbol id="i-sun" viewBox="0 0 32 32">
    <g fill="none" stroke="#d4a017" stroke-width="2.2" stroke-linecap="round">
      <path d="M16 1.5v4M16 26.5v4M1.5 16h4M26.5 16h4M5.7 5.7l2.9 2.9M23.4 23.4l2.9 2.9M5.7 26.3l2.9-2.9M23.4 8.6l2.9-2.9"/>
    </g>
    <circle cx="16" cy="16" r="8.2" fill="#d4a017" stroke="#f0d78c" stroke-width="1.2"/>
    <circle cx="13" cy="14.5" r="1.1" fill="#2b1d05"/><circle cx="19" cy="14.5" r="1.1" fill="#2b1d05"/>
    <path d="M12.2 18q3.8 3.6 7.6 0" fill="none" stroke="#2b1d05" stroke-width="1.3" stroke-linecap="round"/>
  </symbol>
  <symbol id="i-panel" viewBox="0 0 36 26">
    <path d="M10 2.5h24l-6 14H4z" fill="#1c3b6e" stroke="#9bb8e8" stroke-width="1.2" stroke-linejoin="round"/>
    <path d="M8 7.2h24M6 11.8h24M18 2.5l-6 14M26 2.5l-6 14" fill="none" stroke="#9bb8e8" stroke-width="0.8"/>
    <path d="M16 16.5v6M11 23h10" fill="none" stroke="#9bb8e8" stroke-width="1.6" stroke-linecap="round"/>
  </symbol>
</svg>"""
HTML = HTML.replace("<!--ICONS-->", ICONS)
LOGIN_HTML = LOGIN_HTML.replace("<!--ICONS-->", ICONS)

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

COOKIE = "solar_session"
LOGIN_LOCK = threading.Lock()  # one guess at a time, one second per wrong guess


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b"{}"


def settings_payload() -> dict[str, Any]:
    config = load_config()
    return {
        "settings": load_settings(config),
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
            self._send(LOGIN_HTML.replace("<!--MSG-->", msg).replace("<!--HTTPS-->", hint).encode(), "text/html; charset=utf-8")
        elif path == "/setup":
            page = SETUP_HTML.replace("<!--HOST-->", self._host()).replace("<!--PORT-->", str(HTTPS_PORT))
            self._send(page.encode(), "text/html; charset=utf-8")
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
            if path.startswith("/api/"):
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
            self._json({**history.today_summary(), "forecast": forecast.summary()})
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
        elif path in {"/", "/index.html"}:
            self._send(HTML.replace("<!--VERSION-->", html.escape(pi.version())).encode(), "text/html; charset=utf-8")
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
            if not 0 <= length <= 10_000:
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
                changes = history.diff({f["key"]: f["value"] for f in config_payload(before)},
                                       {f["key"]: f["value"] for f in config_payload(after)})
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
                clean = validate_settings(body, config)
                changes = history.diff(load_settings(config), clean)
                write_json_atomic(SETTINGS_PATH, clean)
                if changes:
                    history.event("dashboard", "settings", "settings changed: " + history.describe_diff(changes), changes)
                self._json(clean)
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
                        history.event("dashboard", "service", f"fast charge from the dashboard, {label}", floor=floor)
                else:
                    FAST_PATH.unlink(missing_ok=True)
                    if was:
                        history.event("dashboard", "service", "fast charge stopped from the dashboard")
                self._json({"fast": FAST_PATH.exists()})
            elif path == "/api/car/check":
                CHECK_CAR_PATH.touch()
                self._json({"result": "asked the charger to check the car; the Car cell updates within about 30 s"})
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
            write_files(state)
            try:  # the history and MQTT must not count as inverter trouble (the port would be reopened)
                recorder.add(state, load_json(STATUS_PATH, {}) or {}, config)
                if mqtt:
                    mqtt.publish(state)
            except Exception as exc:
                if time.monotonic() - last_print >= 60:
                    print(f"history/mqtt error: {exc}", flush=True)
            if errors:
                print(f"inverter answers again after {errors} failed polls", flush=True)
                if errors >= 3:
                    history.event("reader", "port", f"inverter answers again after {errors} failed polls", {"errors": errors})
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
            if inv:
                inv.close()
                inv = None
                car_meter.inverter_port = None
        time.sleep(max(0.5, poll - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
