"""find_port: the inverter's CH340 wins over the meter's FTDI adapter whatever ttyUSB numbers they get."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import sungold_monitor as m  # noqa: E402

CH340 = "/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0"
FTDI = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A1B2C3D4-if00-port0"


def run(links):
    m.list_ports = lambda: sorted(links) + sorted(set(links.values()))
    real = os.path.realpath
    m.os.path.realpath = lambda p: links.get(p, p)
    try:
        return m.find_port("srne")
    finally:
        m.os.path.realpath = real


assert run({CH340: "/dev/ttyUSB1", FTDI: "/dev/ttyUSB0"}) == CH340  # the 2026-11-18 boot order
assert run({CH340: "/dev/ttyUSB0", FTDI: "/dev/ttyUSB1"}) == CH340
assert run({CH340: "/dev/ttyUSB0"}) == CH340
print("ok")
