#!/usr/bin/env python3
"""A watt meter on the car circuit: Peacefair PZEM-016 over RS485 (Modbus RTU).

The PZEM-016 measures from the circuit itself (screws 3 L and 4 N, 80-260 V AC)
and reads the current through a split-core CT (screws 1 and 2) clamped around
that circuit's hot conductor. Its isolated RS485 port (GND, A, B, 5V) goes to a
USB adapter on the Pi (the FTDI SH-U11 was used here: T/R+ to A, T/R- to B) and
takes 5 V from outside (the Pi's header, pins 2 and 6). Modbus RTU at 9600
8N1, slave address 1 out of the box; 0xF8 is the general address every PZEM
answers to, used by the setup commands below.

Readings come from input registers 0x0000-0x0009 (function 4):
  0 voltage 0.1 V | 1-2 current 0.001 A | 3-4 power 0.1 W | 5-6 energy 1 Wh
  7 frequency 0.1 Hz | 8 power factor 0.01 | 9 alarm (0xFFFF = over the threshold)
The 32-bit values are sent low word first.

sungold_monitor.py runs MeterThread next to the inverter reader; charger.py
reads the meter's watts out of live_watts.json. Setup from a shell on the Pi
(stop the reader first, it holds the port):

  .venv/bin/python meter.py                  # one reading from the meter on the first RS485 adapter
  .venv/bin/python meter.py --watch          # a reading a second
  .venv/bin/python meter.py --set-address 2  # give the meter another Modbus address
  .venv/bin/python meter.py --reset-energy   # zero the meter's own kWh counter
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from common import METER_PATH, METER_TYPES, list_ports, write_json_atomic  # noqa: F401  (METER_TYPES: the web page's choices)

GENERAL_ADDRESS = 0xF8  # any PZEM answers to it; fine when it is the only meter on the bus
READ_REGISTERS = 10
FRESH_SECONDS = 30  # a reading older than this is not used for decisions


def crc16_modbus(data: bytes) -> bytes:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return struct.pack("<H", crc)


class MeterError(RuntimeError):
    pass


def parse_reading(regs: tuple[int, ...]) -> dict[str, float | bool]:
    """The ten input registers -> volts, amps, watts, the meter's own Wh counter, Hz, power factor."""
    if len(regs) < READ_REGISTERS:
        raise MeterError(f"short reading: {len(regs)} registers")
    return {
        "volts": regs[0] / 10,
        "amps": (regs[1] | regs[2] << 16) / 1000,
        "watts": (regs[3] | regs[4] << 16) / 10,
        "wh_total": float(regs[5] | regs[6] << 16),
        "hz": regs[7] / 10,
        "power_factor": regs[8] / 100,
        "alarm": regs[9] == 0xFFFF,
    }


class Pzem016:
    """One PZEM-016 on a serial port. Every call is one request and one reply."""

    def __init__(self, port: str, address: int = 1, baud: int = 9600) -> None:
        self.port = port
        self.address = address
        self.baud = baud
        self.ser: Any = None

    def open(self) -> None:
        import serial

        # exclusive: a second opener (the inverter reader on the wrong port) fails at once instead of
        # both talking over the same wire.
        self.ser = serial.Serial(self.port, self.baud, timeout=0.1, write_timeout=1, exclusive=True)

    def close(self) -> None:
        if self.ser is not None:
            self.ser.close()
            self.ser = None

    def _exchange(self, request: bytes, want: int, retries: int = 2) -> bytes:
        if self.ser is None:
            self.open()
        request += crc16_modbus(request)
        last = "no reply"
        for attempt in range(retries + 1):
            if attempt:
                time.sleep(0.2)
            self.ser.reset_input_buffer()
            self.ser.write(request)
            self.ser.flush()
            buf = b""
            deadline = time.monotonic() + 0.6
            while time.monotonic() < deadline and len(buf) < want:
                buf += self.ser.read(want - len(buf))
                if len(buf) >= 5 and buf[1] & 0x80:
                    break
            if len(buf) >= 5 and buf[1] & 0x80 and buf[3:5] == crc16_modbus(buf[:3]):
                raise MeterError(f"meter refused function 0x{request[1]:02X} (exception {buf[2]})")
            if len(buf) == want and buf[-2:] == crc16_modbus(buf[:-2]) and buf[1] == request[1]:
                return buf
            last = f"{len(buf)} bytes {buf[:12].hex(' ')}" if buf else "no reply"
        raise MeterError(f"PZEM at address {self.address} on {self.port}: {last}")

    def read(self) -> dict[str, float | bool]:
        request = struct.pack(">BBHH", self.address, 4, 0, READ_REGISTERS)
        reply = self._exchange(request, 5 + 2 * READ_REGISTERS)
        return parse_reading(struct.unpack(f">{READ_REGISTERS}H", reply[3:-2]))

    def set_address(self, new_address: int) -> None:
        if not 1 <= new_address <= 247:
            raise ValueError("a Modbus address is 1 to 247")
        request = struct.pack(">BBHH", self.address, 6, 0x0002, new_address)
        self._exchange(request, 8)
        self.address = new_address

    def reset_energy(self) -> None:
        request = struct.pack(">BB", self.address, 0x42)
        self._exchange(request, 4)


def _real(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return path


def find_meter_port(avoid: str | None = None) -> str | None:
    """Port auto: an FTDI adapter by its stable by-id name, never the inverter's port.

    Only FTDI, on purpose: the inverter's own USB-B converter is a CH340, and the reader does not
    always know its port yet (at boot, or while it reopens after a read error), so a CH340 or
    CP210x RS485 adapter cannot be told from the inverter and must be named in Settings."""
    skip = _real(avoid) if avoid else None
    ports = [p for p in list_ports() if p.startswith("/dev/serial/by-id/") and "FTDI" in p.upper() and _real(p) != skip]
    return sorted(ports)[0] if ports else None


class MeterThread(threading.Thread):
    """Polls the meter and keeps the latest reading, also in METER_PATH for the dashboard.

    The inverter reader passes in the port it holds so an 'auto' meter never takes it,
    and reads snapshot() after each inverter poll to put the meter into live_watts.json.
    """

    def __init__(self, load_config: Callable[[], dict[str, Any]], poll_seconds: float = 5.0) -> None:
        super().__init__(name="car-meter", daemon=True)
        self.load_config = load_config
        self.poll_seconds = poll_seconds
        self.inverter_port: str | None = None  # the port the inverter reader has open
        self.lock = threading.Lock()
        self.latest: dict[str, Any] = {}
        self.status = "off"
        self.port: str | None = None
        self.errors = 0
        self._said = ""

    def _say(self, text: str) -> None:
        if text != self._said:
            print(f"car meter: {text}", flush=True)
            self._said = text

    def _snapshot_locked(self) -> dict[str, Any]:
        out = {"car_meter_status": self.status, "car_meter_port": self.port}
        if self.latest:
            out.update({f"car_meter_{k}": v for k, v in self.latest.items()})
        return out

    def snapshot(self) -> dict[str, Any]:
        """Keys for the inverter state / live_watts.json. Readings are left out while the meter is off or silent."""
        with self.lock:
            return self._snapshot_locked()

    def _publish(self, reading: dict[str, Any] | None) -> None:
        with self.lock:
            self.latest = reading or {}
            snap = self._snapshot_locked()
        try:
            write_json_atomic(METER_PATH, snap, indent=None)
        except OSError:
            pass

    def run(self) -> None:
        dev: Pzem016 | None = None
        wanted: tuple[Any, ...] = ()
        while True:
            started = time.monotonic()
            try:
                cfg = self.load_config().get("meter", {}) or {}
                kind = str(cfg.get("type") or "none")
                choice = (kind, str(cfg.get("port") or "auto"), int(cfg.get("modbus_address") or 1))
                if dev is not None and choice != wanted:
                    dev.close()
                    dev = None
                    self._publish(None)
                wanted = choice
                if kind == "none":
                    self.status, self.port = "off", None
                    if self.latest:
                        self._publish(None)
                    time.sleep(2)
                    continue
                if dev is None:
                    port = find_meter_port(self.inverter_port) if choice[1] == "auto" else choice[1]
                    if not port or not Path(port).exists():
                        self.status, self.port = "waiting for the RS485 adapter", None
                        self._say("no FTDI RS485 adapter found yet (port auto takes only an FTDI by-id port; "
                                  "name any other adapter in Settings)")
                        self._publish(None)
                        time.sleep(5)
                        continue
                    dev = Pzem016(port, choice[2])
                    dev.open()
                    self.port = port
                    self._say(f"opened {port}, PZEM-016 at address {choice[2]}")
                reading = dev.read()
                reading["time"] = time.time()
                if self.errors >= 3:
                    self._say(f"answers again after {self.errors} failed reads")
                self.errors = 0
                if reading["volts"] < 50:
                    # Powered meter, dead circuit: the shed subpanel is off, or L/N are not on the car circuit.
                    self.status = f"no voltage on the car circuit ({reading['volts']:.0f} V)"
                else:
                    self.status = "ok"
                legs = int(cfg.get("legs") or 1)
                if legs == 2:
                    # A 240 V car across both hots: the meter sees one hot to neutral (120 V) and the CT
                    # one hot, whose current is the car's whole current. The car's power is twice that leg's.
                    for key in ("volts", "watts", "wh_total"):
                        if key in reading:
                            reading[key] = reading[key] * 2
                self._publish(reading)
            except Exception as exc:
                self.errors += 1
                self.status = f"not answering ({exc})"[:160]
                if self.errors in (1, 3) or self.errors % 60 == 0:
                    self._say(f"read error ({self.errors}): {exc}")
                if self.errors >= 3:
                    self._publish(None)  # stale readings must not steer the charger
                if dev is not None:
                    dev.close()
                    dev = None
                time.sleep(2)
            time.sleep(max(0.5, self.poll_seconds - (time.monotonic() - started)))


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Read or set up the PZEM-016 on the car circuit.")
    ap.add_argument("--port", help="serial port of the RS485 adapter (default: the first FTDI / USB serial that is not the inverter's)")
    ap.add_argument("--address", type=int, default=GENERAL_ADDRESS,
                    help="Modbus address to talk to (default 0xF8, the general address any single PZEM answers to)")
    ap.add_argument("--set-address", type=int, metavar="N", help="give the meter Modbus address N (1-247)")
    ap.add_argument("--reset-energy", action="store_true", help="zero the meter's own kWh counter")
    ap.add_argument("--watch", action="store_true", help="keep reading, once a second")
    ap.add_argument("--json", action="store_true", help="print the reading as JSON")
    args = ap.parse_args(argv)
    port = args.port or find_meter_port()
    if not port:
        print("no serial port found: is the RS485 adapter plugged in?", file=sys.stderr)
        return 1
    dev = Pzem016(port, args.address)
    try:
        if args.set_address is not None:
            dev.set_address(args.set_address)
            print(f"meter on {port} now answers at address {args.set_address}")
        if args.reset_energy:
            dev.reset_energy()
            print("energy counter reset")
        while True:
            r = dev.read()
            if args.json:
                print(json.dumps(r))
            else:
                print(f"{port}: {r['volts']:.1f} V  {r['amps']:.3f} A  {r['watts']:.1f} W  pf {r['power_factor']:.2f}  "
                      f"{r['hz']:.1f} Hz  total {r['wh_total'] / 1000:.3f} kWh{'  ALARM' if r['alarm'] else ''}")
            if not args.watch:
                return 0
            time.sleep(1)
    except MeterError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print("Checks: A/B swapped on the adapter? 5V and GND on the meter's RS485 port? L and N on the meter live? "
              "Is sungold-monitor stopped (it holds the port)?", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        dev.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
