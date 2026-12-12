"""Paths and user settings shared by charger.py and sungold_monitor.py.

Files that change every few seconds live in RUN_DIR, which is tmpfs
(/run/solar) on the Pi so the SD card is not worn out. Files that must
survive a reboot (settings, energy log, controller state) stay beside
the script and are written only when something actually changes.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent


def _run_dir() -> Path:
    wanted = os.environ.get("SOLAR_RUN_DIR")
    if wanted:
        path = Path(wanted)
    elif os.access("/run/solar", os.W_OK):
        path = Path("/run/solar")
    else:
        path = HERE / "run"
    path.mkdir(parents=True, exist_ok=True)
    return path


RUN_DIR = _run_dir()

# Volatile, tmpfs
LIVE_PATH = RUN_DIR / "live_watts.json"
STATUS_PATH = RUN_DIR / "status.json"
LOG_PATH = RUN_DIR / "charger.log"
INVERTER_STATE_PATH = RUN_DIR / "sungold_state.json"
METER_PATH = RUN_DIR / "car_meter.json"  # the latest reading of the car-circuit meter (meter.py)

# Persistent, written rarely
CONFIG_PATH = HERE / "config.json"  # holds the car token and VIN once set; kept out of git
CONFIG_EXAMPLE_PATH = HERE / "config.example.json"
SETTINGS_PATH = HERE / "settings.json"
PAUSE_PATH = HERE / "DISABLED"
RESTART_MARK_PATH = HERE / "RESTARTING"  # dashboard/update.sh: "the charger comes right back, leave the car charging"
CHECK_CAR_PATH = HERE / "CHECK_CAR"  # dashboard: "ask the car what it is doing on the next loop"
CHECK_ZERO_PATH = HERE / "CHECK_ZERO"  # dashboard: "test the car Pi link now" (plain ssh, the car is not touched)
FAST_PATH = HERE / "FAST_CHARGE"  # dashboard: "charge as fast as the plug allows, grid or not", until full or unplugged
VERSION_PATH = HERE / "VERSION"  # written by update.sh and prepare_card.sh, from git when there is a clone


def pause_until() -> float:
    """Expiry (epoch) written into the DISABLED file by the dashboard; 0 = until resumed by hand."""
    try:
        for line in PAUSE_PATH.read_text(encoding="utf-8").splitlines():
            if line.startswith("until="):
                return float(line[6:])
    except (OSError, ValueError):
        pass
    return 0.0


def fast_floor_soc() -> int:
    """Shed battery SOC (%) at which a dashboard fast charge ends, from the FAST_CHARGE file;
    0 = the classic fast charge: until the car is full, from the grid if needed."""
    try:
        for line in FAST_PATH.read_text(encoding="utf-8").splitlines():
            if line.startswith("floor_soc="):
                return max(0, min(100, int(float(line[10:]))))
    except (OSError, ValueError):
        pass
    return 0


def markers_signature() -> tuple[Any, ...]:
    """What the dashboard's buttons leave behind (pause, fast charge, check car, retry the car Pi, and saved
    settings such as the excess-sun-only switch): the charger loop wakes early when this changes, so a button
    acts within a second instead of a whole loop."""
    out = []
    for path in (PAUSE_PATH, FAST_PATH, CHECK_CAR_PATH, CHECK_ZERO_PATH, SETTINGS_PATH):
        try:
            out.append(path.stat().st_mtime_ns)
        except OSError:
            out.append(None)
    return tuple(out)


ENERGY_PATH = HERE / "energy_log.jsonl"
CONTROLLER_STATE_PATH = HERE / "controller_state.json"
REPORT_PATH = HERE / "weekly_report.txt"
AUTH_PATH = HERE / "auth.json"

# SSH from this Pi to the car Pi near the car (ble backend). You make the key pair
# on your computer (BLUETOOTH.md, step 3); zero/prepare_zero_card.sh puts the public
# half on the car Pi's card, so the car Pi trusts it from its first boot.
BLE_SSH_KEY = HERE / "zero" / "ble_ssh_key"


def ssh_options() -> list[str]:
    """ssh flags for unattended use: no prompts, our key, our known_hosts file."""
    BLE_SSH_KEY.parent.mkdir(exist_ok=True)
    opts = [
        "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"UserKnownHostsFile={BLE_SSH_KEY.parent / 'known_hosts'}",
    ]  # fmt: skip
    if BLE_SSH_KEY.exists():
        opts += ["-i", str(BLE_SSH_KEY), "-o", "IdentitiesOnly=yes"]
    return opts


ZERO_IP_PATH = RUN_DIR / "zero_ip"


def ssh_target(host: str) -> str:
    """user@name with the name swapped for its last known IP when mDNS fails.

    car-zero.local comes and goes with Wi-Fi mDNS; the Pi itself is usually
    still there. The address is remembered in RUN_DIR whenever it resolves.
    """
    user, _, name = host.rpartition("@")
    if not name:
        return host
    try:
        ip = socket.getaddrinfo(name, 22, socket.AF_INET)[0][4][0]
    except (socket.gaierror, OSError, IndexError):
        try:
            ip = ZERO_IP_PATH.read_text(encoding="utf-8").strip()
        except OSError:
            return host
        return f"{user}@{ip}" if user else ip
    try:
        if ZERO_IP_PATH.read_text(encoding="utf-8").strip() != ip:
            raise OSError
    except OSError:
        try:
            ZERO_IP_PATH.write_text(ip + "\n", encoding="utf-8")
        except OSError:
            pass
    return host


BATTERY_MODES = {
    "sun_only": "Battery only bridges clouds while the sun is up",
    "reserve": "Battery may run the car any time: starts at the minimum SOC, keeps going down to the stop SOC",
    "drain": "Battery may run the car any time, down to the hard safety floor",
}

# Settings the web page may change: key -> (default, min, max, label).
# Safety limits (grid stop, hard battery floor, circuit amps) are not here on
# purpose. They live only in config.json.
NUMERIC_SETTINGS: dict[str, tuple[float, float, float, str]] = {
    "battery_min_soc": (40, 10, 100, "Battery SOC needed to start the car (%)"),
    "battery_stop_soc": (40, 10, 100, "Once charging, the car may run the battery down to (%)"),
    "car_limit_normal": (70, 50, 100, "Car charge limit, normal (%)"),
    "battery_min_volts": (51.0, 48.0, 56.0, "Battery minimum volts when SOC is unknown (V)"),
    "battery_assist_watts": (400, 0, 8000, "Most the battery may add for the car (W)"),
    "sun_min_watts": (200, 0, 2000, "PV that counts as 'sun is up' (W)"),
    "start_watts": (650, 100, 5000, "Surplus needed to start (W)"),
    "keep_watts": (480, 0, 5000, "Surplus needed to keep charging (W)"),
    "min_amps": (5, 1, 48, "Minimum charge amps"),
    "max_amps": (12, 1, 48, "Maximum charge amps (capped by circuit)"),
    "start_stop_cooldown_seconds": (300, 60, 3600, "Minimum time between start and stop (s)"),
    "amp_step_cooldown_seconds": (45, 10, 600, "Minimum time between amp changes (s)"),
    "smooth_seconds": (60, 0, 600, "Sun must hold this long before starting or raising amps (s)"),
    "low_sun_grace_seconds": (300, 0, 1800, "Low sun must last this long before stopping (s)"),
    "inverter_poll_seconds": (5, 2, 60, "Read the inverter every (s)"),
    # Excess sun only: a full battery throttles the panels, so sun below the car's smallest draw is thrown away.
    # With a band the battery lends the car the difference from full down to 100 - band, and the sun pays it back.
    "excess_lend_percent": (5, 0, 50, "Excess sun only: a full shed battery may lend the car this much of its charge (%, 0 = none)"),
    # A full battery hides the sun (the panels are throttled): once it has stayed full this long, try the car at
    # its minimum amps whatever the forecast says. 0: try at once, but only when the forecast can carry the car.
    "excess_full_minutes": (10, 0, 60, "Excess sun only: try the car once the shed battery has been full this long (min, 0 = when the forecast allows)"),
    # Bonus tier: when the shed battery is full, spare solar may take the car past its normal limit.
    "bonus_car_limit": (80, 50, 100, "Bonus: car charge limit (%)"),
    "bonus_shed_soc": (100, 50, 100, "Bonus: starts when the shed battery reaches (%)"),
    "bonus_battery_floor_soc": (95, 10, 100, "Bonus: ends when the shed battery drops below (%)"),
    "bonus_assist_watts": (300, 0, 3000, "Bonus: most the battery may add to steady the car (W)"),
}
BONUS_KEYS = tuple(k for k in NUMERIC_SETTINGS if k.startswith("bonus_"))

# Only real serial or HID devices may be chosen from the web page.
PORT_PATTERN = re.compile(r"^(auto|/dev/(hidraw|ttyUSB|ttyACM)\d{1,2}|/dev/serial/by-id/[\w.:+-]+)$")

DEFAULT_SETTINGS: dict[str, Any] = {
    "battery_mode": "sun_only",
    "inverter_port": "auto",
    "inverter_check_crc": True,
    "bonus_enabled": False,
    # The Live tab's switch: only the sun's surplus goes to the car, whatever the battery mode says (charger.policy_settings).
    "excess_only": False,
    **{key: spec[0] for key, spec in NUMERIC_SETTINGS.items()},
}


def load_json(path: Path, default: Any = None) -> Any:
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):  # missing, unreadable, half-written or garbage after a power cut
        return default


def write_json_atomic(path: Path, data: Any, indent: int | None = 2) -> None:
    """Write via a temp file and rename so readers never see half a file."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=indent)
            handle.flush()
            if path.parent == HERE:  # settings, config, state on the SD card: on disk before the rename
                os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


CONFIG_BACKUP_PATH = HERE / "config.json.bak"  # the previous config.json, kept by every dashboard save
_config_warned = ""


def load_config() -> dict[str, Any]:
    """config.json, else the copy from before the last save, else the committed config.example.json.
    A config.json left unreadable by a power cut must not take both services down."""
    global _config_warned
    for path in (CONFIG_PATH, CONFIG_BACKUP_PATH, CONFIG_EXAMPLE_PATH):
        try:
            with path.open(encoding="utf-8") as handle:
                config = json.load(handle)
        except FileNotFoundError:
            continue
        except ValueError as exc:
            if _config_warned != path.name:
                _config_warned = path.name
                print(f"{path.name} is not valid JSON ({exc}); using the next best copy", flush=True)
            continue
        if not isinstance(config, dict):
            continue
        return config
    raise FileNotFoundError(f"neither {CONFIG_PATH} nor {CONFIG_EXAMPLE_PATH} exists")


def sd_notify(message: str = "WATCHDOG=1") -> None:
    """Ping systemd's watchdog. Does nothing when not started by systemd."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(message.encode())
    except OSError:
        pass


def validate_settings(data: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """Merge data over the defaults, clamp numbers, and raise on nonsense."""
    clean = dict(DEFAULT_SETTINGS)
    mode = data.get("battery_mode", clean["battery_mode"])
    if mode not in BATTERY_MODES:
        raise ValueError(f"battery_mode must be one of {sorted(BATTERY_MODES)}")
    clean["battery_mode"] = mode
    port = str(data.get("inverter_port", clean["inverter_port"])).strip()
    if not PORT_PATTERN.match(port):
        raise ValueError("inverter_port must be auto, /dev/hidrawN, /dev/ttyUSBN, /dev/ttyACMN or /dev/serial/by-id/...")
    clean["inverter_port"] = port
    clean["inverter_check_crc"] = bool(data.get("inverter_check_crc", True))
    clean["bonus_enabled"] = bool(data.get("bonus_enabled", False))
    clean["excess_only"] = bool(data.get("excess_only", False))
    for key, (default, low, high, _label) in NUMERIC_SETTINGS.items():
        value = data.get(key, default)
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a number") from None
        if not low <= value <= high:
            raise ValueError(f"{key} must be between {low:g} and {high:g}")
        clean[key] = int(value) if float(default).is_integer() else value
    # Keep-going floor at or below the start floor (a raised start floor pulls it up with it).
    clean["battery_stop_soc"] = min(clean["battery_stop_soc"], clean["battery_min_soc"])
    circuit = int(config["tesla"]["circuit_max_amps"])
    clean["max_amps"] = min(clean["max_amps"], circuit)
    if clean["min_amps"] > clean["max_amps"]:
        raise ValueError("min_amps is above max_amps")
    if clean["keep_watts"] > clean["start_watts"]:
        raise ValueError("keep_watts should not be above start_watts")
    if clean["bonus_car_limit"] < clean["car_limit_normal"]:
        raise ValueError("the bonus car limit must not be below the normal car limit")
    if clean["bonus_battery_floor_soc"] > clean["bonus_shed_soc"]:
        raise ValueError("the bonus battery floor must not be above the SOC that starts the bonus")
    return clean


SETTINGS_PROBLEM = ""  # why settings.json is not in force right now ('' = it is); shown in Settings and logged once


def load_settings(config: dict[str, Any]) -> dict[str, Any]:
    """settings.json over the defaults. A file that no longer validates (say, the circuit amps in config
    were lowered below min_amps) falls back to the defaults, and says so instead of doing it quietly."""
    global SETTINGS_PROBLEM
    saved = load_json(SETTINGS_PATH, {}) or {}
    try:
        clean = validate_settings(saved, config)
        SETTINGS_PROBLEM = ""
        return clean
    except ValueError as exc:
        SETTINGS_PROBLEM = f"settings.json is not usable ({exc}); running on the defaults until Settings are saved again"
        return validate_settings({}, config)


# ---------------------------------------------------------------- notifications (ntfy)
# One POST to an ntfy topic URL (https://ntfy.sh/<topic> or your own server). Off until the URL is set.

_notified: dict[str, float] = {}


def notify(config: dict[str, Any], title: str, message: str, key: str = "", min_gap: float = 600) -> bool:
    """Send a push notification in the background; never blocks or raises. The same key is sent at most
    once per min_gap seconds, so a flapping condition does not flood the phone. Returns whether it was queued."""
    url = str((config.get("notify") or {}).get("ntfy_url") or "").strip()
    if not url:
        return False
    key = key or title
    now = time.time()
    if now - _notified.get(key, 0.0) < min_gap:
        return False
    _notified[key] = now
    headers = {"Title": title.encode("ascii", "replace").decode(), "User-Agent": "solar_tesla_charger"}

    def send() -> None:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=message.encode("utf-8"), headers=headers, method="POST"), timeout=10):
                pass
        except Exception as exc:  # no internet, bad URL: the dashboard and journal still have the event
            print(f"notification not sent ({exc})", flush=True)

    threading.Thread(target=send, daemon=True, name="notify").start()
    return True


def tail_lines(path: Path, count: int) -> list[str]:
    """Last count lines of a file without reading the whole thing."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            end = handle.tell()
            block = 8192
            data = b""
            while end > 0 and data.count(b"\n") <= count:
                start = max(0, end - block)
                handle.seek(start)
                data = handle.read(end - start) + data
                end = start
    except FileNotFoundError:
        return []
    return data.decode("utf-8", errors="ignore").splitlines()[-count:]


def list_ports() -> list[str]:
    """Devices the inverter could be on, stable by-id names first."""
    found = sorted(str(p) for p in Path("/dev/serial/by-id").glob("*")) if Path("/dev/serial/by-id").exists() else []
    for pattern in ("hidraw*", "ttyUSB*", "ttyACM*"):
        found += sorted(str(p) for p in Path("/dev").glob(pattern))
    return [p for p in found if PORT_PATTERN.match(p)]


# ---------------------------------------------------------------- system config
# config.json fields the web page may edit: (group, path, kind, label, options).
# Every value is checked against its range or pattern before it is written.

BACKENDS = {
    "dry_run": "Dry run: log decisions, never touch the car",
    "tessie": "Tessie (cloud)",
    "ble": "Bluetooth via tesla-control (local, this Pi or a car Pi)",
    "tesla_owner": "Tesla owner API (legacy, may be refused)",
}

PROTOCOLS = {
    "srne": "SRNE Modbus: Sungold SPH / 10K USB-B port (9600 baud)",
    "pi30": "Voltronic PI30: QPIGS over USB HID or RS232 at 2400 baud",
}

# The car-circuit meter (meter.py). Choices are repeated here so the web page needs no import of pyserial.
METER_TYPES = {
    "none": "No meter on the car circuit (the inverter's load is the only guide)",
    "pzem016": "PZEM-016 with a CT clamp on the car circuit, over an RS485 USB adapter",
}

VIN_PATTERN = r"[A-HJ-NPR-Z0-9]{17}"
NAME_PATTERN = r"[\w .'()-]{0,30}"
PAINTS = {"black": "Black", "white": "White", "gray": "Gray", "blue": "Blue", "red": "Red"}


def cars(config: dict[str, Any]) -> list[dict[str, str]]:
    """The cars that may be on the plug: car 1 always, car 2 once its VIN is set. They share
    one outlet, so at most one of them is on the inverter circuit at a time."""
    tesla = config["tesla"]
    vin = str(tesla.get("vin") or "")
    out = [{"vin": vin, "name": str(tesla.get("name") or "Car 1"), "paint": str(tesla.get("paint") or "black")}]
    vin2 = str(tesla.get("vin2") or "")
    if re.fullmatch(VIN_PATTERN, vin2) and vin2 != vin:
        out.append({"vin": vin2, "name": str(tesla.get("name2") or "Car 2"), "paint": str(tesla.get("paint2") or "white")})
    return out


CONFIG_FIELDS: list[tuple[str, tuple[str, ...], str, str, dict[str, Any]]] = [
    ("Inverter", ("inverter", "protocol"), "choice", "How the inverter talks", {"choices": PROTOCOLS}),
    ("Inverter", ("inverter", "modbus_address"), "int", "Modbus address (inverter menu item 30)", {"min": 1, "max": 247}),
    ("Inverter", ("inverter", "modbus_baud"), "int", "Modbus baud rate (9600 unless told otherwise)", {"min": 1200, "max": 115200}),
    ("Car circuit meter", ("meter", "type"), "choice", "Watt meter on the car circuit", {"choices": METER_TYPES, "default": "none"}),
    ("Car circuit meter", ("meter", "port"), "port", "RS485 adapter port", {"default": "auto"}),
    ("Car circuit meter", ("meter", "modbus_address"), "int", "Meter Modbus address (1 out of the box)", {"min": 1, "max": 247, "default": 1}),
    ("Car circuit meter", ("meter", "legs"), "int", "Car load: 1 = 120 V (hot to neutral), 2 = 240 V across both hots (meter on one hot, its watts doubled)",
     {"min": 1, "max": 2, "default": 1}),
    ("Car connection", ("tesla_api", "backend"), "choice", "How the Pi commands the car", {"choices": BACKENDS}),
    ("Car connection", ("tesla", "vin"), "text", "Tesla VIN", {"pattern": r"[A-HJ-NPR-Z0-9]{17}|YOUR_VIN", "upper": True}),
    ("Car connection", ("tesla", "name"), "text", "Car name, e.g. Black Model Y", {"pattern": NAME_PATTERN, "default": ""}),
    ("Car connection", ("tesla", "paint"), "choice", "Car color on the dashboard", {"choices": PAINTS, "default": "black"}),
    ("Car connection", ("tesla", "vin2"), "text", "Second car: VIN (blank = one car). Both share the one outlet: move the plug",
     {"pattern": f"({VIN_PATTERN})?", "upper": True, "default": ""}),
    ("Car connection", ("tesla", "name2"), "text", "Second car: name", {"pattern": NAME_PATTERN, "default": ""}),
    ("Car connection", ("tesla", "paint2"), "choice", "Second car: color on the dashboard", {"choices": PAINTS, "default": "white"}),
    ("Car connection", ("tesla_api", "tessie_token"), "secret", "Tessie access token", {}),
    ("Car connection", ("tesla_api", "tesla_access_token"), "secret", "Tesla owner access token", {}),
    ("Car connection", ("tesla_api", "ble", "ssh_host"), "text", "Car Pi SSH host, e.g. pi@car-zero.local (blank = this Pi)",
     {"pattern": r"([A-Za-z0-9_][\w.-]*@)?([A-Za-z0-9][\w.-]*)?"}),
    ("Car connection", ("tesla_api", "ble", "key_file"), "text", "Bluetooth private key path on that machine",
     {"pattern": r"([A-Za-z0-9_~/][\w./~-]*)?"}),
    ("Car connection", ("tesla_api", "ble", "command"), "text", "tesla-control program", {"pattern": r"(/[\w./-]+/)?tesla-control"}),
    ("Car connection", ("control", "only_at_shed"), "bool", "Cloud backends: only command the car at the shed", {}),
    ("Car connection", ("control", "shed_radius_meters"), "number", "Shed radius (m)", {"min": 20, "max": 2000}),
    ("Site and hardware", ("site", "latitude"), "number", "Shed latitude", {"min": -90, "max": 90}),
    ("Site and hardware", ("site", "longitude"), "number", "Shed longitude", {"min": -180, "max": 180}),
    ("Site and hardware", ("site", "forecast"), "bool", "Solar forecast from forecast.solar (sends the shed's coordinates and array there once an hour)", {}),
    ("Site and hardware", ("tesla", "charge_voltage"), "number", "Car circuit voltage (V)", {"min": 100, "max": 250}),
    ("Site and hardware", ("tesla", "circuit_max_amps"), "int", "Circuit amp limit, from the wiring (A)", {"min": 5, "max": 48}),
    ("Site and hardware", ("batteries", "count"), "int", "Number of batteries", {"min": 1, "max": 32}),
    ("Site and hardware", ("batteries", "amp_hours_each"), "number", "Amp-hours per battery (Ah)", {"min": 5, "max": 1000}),
    ("Site and hardware", ("batteries", "nominal_volts"), "number", "Battery bank nominal volts (51.2 for 16S LiFePO4)", {"min": 44, "max": 60}),
    ("Site and hardware", ("batteries", "max_charge_volts"), "number", "Battery maximum charge volts (Cubix 100: 58.4)", {"min": 40, "max": 64, "default": 58.4}),
    ("Site and hardware", ("batteries", "charge_amps_each"), "number", "Recommended charge current per battery (A; Cubix 100: 50)", {"min": 1, "max": 500, "default": 50}),
    ("Site and hardware", ("batteries", "max_charge_amps_each"), "number", "Maximum charge current per battery (A; Cubix 100: 100)", {"min": 1, "max": 500, "default": 100}),
    ("Site and hardware", ("inverter", "idle_watts"), "number", "Inverter idle draw (W; used until the losses are learned from history)", {"min": 0, "max": 500}),
    ("Site and hardware", ("inverter", "shed_other_load_watts"), "number", "Other shed load if not measured (W)", {"min": 0, "max": 3000}),
    ("Solar array", ("array", "pv1", "panel_count"), "int", "PV1: number of panels", {"min": 0, "max": 40}),
    ("Solar array", ("array", "pv1", "panel_watts"), "number", "PV1: watts per panel", {"min": 10, "max": 1000}),
    ("Solar array", ("array", "pv1", "tilt"), "number", "PV1: tilt from flat (degrees)", {"min": 0, "max": 90}),
    ("Solar array", ("array", "pv1", "azimuth"), "number", "PV1: direction (degrees, 180 = south)", {"min": 0, "max": 360}),
    ("Solar array", ("array", "pv2", "panel_count"), "int", "PV2: number of panels (0 = input not used)", {"min": 0, "max": 40}),
    ("Solar array", ("array", "pv2", "panel_watts"), "number", "PV2: watts per panel", {"min": 10, "max": 1000}),
    ("Solar array", ("array", "pv2", "tilt"), "number", "PV2: tilt from flat (degrees)", {"min": 0, "max": 90}),
    ("Solar array", ("array", "pv2", "azimuth"), "number", "PV2: direction (degrees, 180 = south)", {"min": 0, "max": 360}),
    ("Solar array", ("inverter", "pv2_query"), "text", "PI30 only: inverter command for PV2 (QPIGS2; blank if it has one input)",
     {"pattern": r"[A-Z0-9]{0,10}", "upper": True}),
    ("Notifications", ("notify", "ntfy_url"), "text", "ntfy topic URL, e.g. https://ntfy.sh/your-secret-topic (blank = off)",
     {"pattern": r"(https?://[A-Za-z0-9.-]+(:\d+)?/[\w.~-]+)?", "default": ""}),
    ("Safety limits", ("batteries", "hard_stop_volts"), "number",
     "Hard stop battery volts (keep above the inverter's back-to-grid volts)", {"min": 44, "max": 54}),
    ("Safety limits", ("batteries", "hard_floor_soc"), "int", "Hard floor SOC (%)", {"min": 5, "max": 60}),
    ("Safety limits", ("safety", "grid_import_hard_stop_watts"), "number", "Stop on grid import above (W)", {"min": 0, "max": 300}),
    ("Safety limits", ("safety", "max_data_age_seconds"), "int", "Stop if inverter data is older than (s)", {"min": 15, "max": 300}),
]


def array_watts(config: dict[str, Any]) -> dict[str, float]:
    """Rated DC watts per PV input and in total, from config['array']."""
    array = config.get("array", {})
    out: dict[str, float] = {}
    for name in ("pv1", "pv2"):
        spec = array.get(name)
        if isinstance(spec, dict):
            out[name] = float(spec.get("panel_count", 0)) * float(spec.get("panel_watts", 0))
    if not out:  # config from before the per-input layout
        out = {"pv1": float(array.get("panel_count", 0)) * float(array.get("panel_watts", 0)), "pv2": 0.0}
    out.setdefault("pv2", 0.0)
    out["total"] = out["pv1"] + out["pv2"]
    return out


def _get(config: dict[str, Any], path: tuple[str, ...]) -> Any:
    for key in path:
        config = config.get(key, {}) if isinstance(config, dict) else {}
    return None if config == {} else config


def config_payload(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Field list for the web page. Secrets only say whether they are set."""
    out = []
    for group, path, kind, label, opts in CONFIG_FIELDS:
        value = _get(config, path)
        if kind == "secret":
            value = bool(value)
        elif value is None:
            value = opts.get("default")
        out.append({"group": group, "key": ".".join(path), "kind": kind, "label": label, "value": value, **opts})
    return out


def apply_config_update(config: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """Return a new config with data ({"a.b": value}) applied, or raise ValueError."""
    new = copy.deepcopy(config)
    for group, path, kind, label, opts in CONFIG_FIELDS:
        key = ".".join(path)
        if key not in data:
            continue
        value = data[key]
        if kind == "secret":
            value = str(value or "").strip()
            if not value:
                continue  # blank means keep the current token
            if len(value) > 4000 or any(c.isspace() for c in value):
                raise ValueError(f"{label}: does not look like a token")
        elif kind == "choice":
            if value not in opts["choices"]:
                raise ValueError(f"{label}: unknown choice")
        elif kind == "bool":
            value = bool(value)
        elif kind == "port":
            value = str(value or "auto").strip()
            if not PORT_PATTERN.match(value):
                raise ValueError(f"{label}: must be auto, /dev/ttyUSBN, /dev/ttyACMN or /dev/serial/by-id/...")
        elif kind == "text":
            value = str(value or "").strip()
            if opts.get("upper"):
                value = value.upper()
            if not re.fullmatch(opts["pattern"], value):
                raise ValueError(f"{label}: not allowed: {value!r}")
        else:
            try:
                value = float(value)
            except (TypeError, ValueError):
                raise ValueError(f"{label}: must be a number") from None
            if not opts["min"] <= value <= opts["max"]:
                raise ValueError(f"{label}: must be between {opts['min']} and {opts['max']}")
            if kind == "int":
                value = int(value)
        target = new
        for part in path[:-1]:
            target = target.setdefault(part, {})
        target[path[-1]] = value
    tesla = new.get("tesla", {})
    if tesla.get("vin2") and tesla.get("vin2") == tesla.get("vin"):
        raise ValueError("the second car's VIN is the same as the first car's")
    return new


# ---------------------------------------------------------------- dashboard password
# Salted PBKDF2 hash in auth.json. Sessions are signed cookies, so they survive
# a restart, and changing the password logs everyone out.

SESSION_DAYS = 365  # a device stays logged in for a year; Log out ends it early

_auth_cache: tuple[int, Any] = (-1, None)


def _load_auth() -> dict[str, Any] | None:
    """auth.json, re-read only when its mtime changes (every request checks a session)."""
    global _auth_cache
    try:
        mtime = AUTH_PATH.stat().st_mtime_ns
    except FileNotFoundError:
        return None
    if mtime != _auth_cache[0]:
        _auth_cache = (mtime, load_json(AUTH_PATH))
    return _auth_cache[1]


def _hash(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000).hex()


def set_password(password: str) -> None:
    if len(password) < 6:
        raise ValueError("password must be at least 6 characters")
    salt = secrets.token_bytes(16)
    write_json_atomic(AUTH_PATH, {"salt": salt.hex(), "hash": _hash(password, salt), "secret": secrets.token_hex(32)})


def new_password() -> str:
    """Random password that is easy to read and type, e.g. 'k7mq-x3wd-9rtp': 12 characters out of 31
    that are hard to mix up (no 0, 1, i, l or o), about 59 bits. The same function makes the fallback
    hotspot's Wi-Fi key, which can be guessed offline from a captured handshake, so short will not do."""
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    return "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3))


def check_password(password: str) -> bool:
    auth = _load_auth()
    if not auth:
        return False
    return hmac.compare_digest(_hash(password, bytes.fromhex(auth["salt"])), auth["hash"])


def _sign(auth: dict[str, Any], expires: str) -> str:
    key = bytes.fromhex(auth["secret"]) + auth["hash"].encode()
    return hmac.new(key, expires.encode(), hashlib.sha256).hexdigest()


def make_session() -> str:
    auth = _load_auth()
    expires = str(int(time.time()) + SESSION_DAYS * 86400)
    return f"{expires}.{_sign(auth, expires)}"


def check_session(token: str) -> bool:
    auth = _load_auth()
    if not auth or "." not in token:
        return False
    expires, signature = token.split(".", 1)
    if not expires.isdigit() or int(expires) < time.time():
        return False
    return hmac.compare_digest(_sign(auth, expires), signature)
