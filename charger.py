#!/usr/bin/env python3
"""Solar-only Tesla charge controller for a small solar + battery system.

Built on a hybrid inverter (grid connected on its AC input or off grid) with a
48 V battery bank, and a Tesla on a circuit fed by the inverter's AC output.
The array, battery and car circuit are set in config.json / the dashboard.

The car is the controllable load. This loop raises or lowers charging amps
so the car draw stays inside what the sun (and, by policy, the battery) can
cover, and it stops the car whenever the inverter is using the grid, the
battery reaches its floor, or the inverter data goes stale.

Every input is local: sungold_monitor.py on this Pi writes live_watts.json
to tmpfs, or Solar Assistant publishes MQTT on the LAN. The only internet
call is a cloud Tesla backend (Tessie or Tesla). The ble backend replaces
that with Bluetooth from this Pi or from a car Pi next to the car.
"""

from __future__ import annotations

import json
import math
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import forecast
import history
import topoff
from common import (
    CHECK_CAR_PATH,
    CHECK_ZERO_PATH,
    CONTROLLER_STATE_PATH,
    FAST_PATH,
    HERE,
    LOG_PATH,
    PAUSE_PATH,
    RESTART_MARK_PATH,
    pause_until,
    fast_floor_soc,
    markers_signature,
    REPORT_PATH,
    RUN_DIR,
    STATUS_PATH,
    array_watts,
    cars,
    load_config,
    load_json,
    load_settings,
    notify,
    sd_notify,
    ssh_options,
    ssh_target,
    write_json_atomic,
)

LOG_MAX_BYTES = 512 * 1024
# A car command blocks the loop, and the grid check with it. Keep that short:
# a failed command is retried after command_retry_seconds anyway.
CLOUD_TIMEOUT = 25
BLE_TIMEOUT = 40
BLE_COMMAND_TIMEOUT = 15  # seconds tesla-control waits for the car's answer to one command
BLE_WAKE_SECONDS = 60  # how long a limit change waits for a sleeping car to come up
BLE_START_WAKE_SECONDS = 300  # at most one wake per this long for a start that finds the car asleep
# Bonus tier: a probe (one more amp) is allowed while the shed battery is being drained by
# less than this, and not within this long of the last step down.
BONUS_PROBE_DRAIN_WATTS = 30
BONUS_PROBE_BACKOFF_SECONDS = 300
BONUS_RETRY_SECONDS = 1800  # after a bonus session ends, before the next attempt
BONUS_LIMIT_RETRY_SECONDS = 600  # between attempts to change the car's limit after a failure
# Amp-step check (no meter on the car circuit): when the Pi changes the car's amps, the shed's load
# must move by about the same watts if the car is on the shed outlet. Smaller steps drown in other loads.
STEP_MIN_WATTS = 300
STEP_PASS, STEP_FAIL = 0.5, 0.2  # share of the expected change seen: at least PASS = on the shed, at most FAIL = not
STEP_FAILS_TO_DECIDE = 2  # failed checks in a row before the car is taken to be on another circuit
METER_FRESH_SECONDS = 30  # a car-circuit meter reading older than this is ignored, like inverter data
SUN_UP_DEGREES = 10  # sun height that counts as daylight when neither PV nor the forecast can say
# "Excess sun only" (the Live tab's switch, see policy_settings): a session lasts while the surplus covers this
# share of the car's smallest draw. Not all of it: with a full battery the panels are throttled to the load, so
# the surplus reads as just what the car draws, give or take the meters.
EXCESS_KEEP_SHARE = 0.9
# The lending band (excess_lend_percent): a full battery lends only when the forecast leaves this many times
# the band in sun above the shed's own draw for the rest of the day, so the sun pays it back, not the grid.
EXCESS_LEND_REPAY = 1.5
# Excess sun only: after a session ended for lack of sun, a start on a sun that cannot be seen (full battery)
# waits this long, and twice as long after each further session that ended as quickly, up to the cap.
EXCESS_TRIAL_RETRY_SECONDS = 900
EXCESS_TRIAL_RETRY_MAX_SECONDS = 7200
FULL_BATTERY_SOC = 99  # from here up the inverter throttles the panels: spare solar is invisible until the car draws it
CHARGING_REFRESH_SECONDS = 300  # ask a charging car what it is doing this often (a car-circuit meter notices a stop sooner)
METER_RECHECK = (3.0, 3)  # a meter that misses a charging car: read it again this often (s) and this many times first
METER_LOW_WATTS = 100  # the car outlet below this while we think the car charges: ask the car, it may have stopped
HEARTBEAT_SECONDS = 300  # while a session of ours runs, the car Pi hears from us at least this often (zero/deadman.sh)
ZERO_RETRY_SECONDS = 120  # while the car Pi link is marked down, a plain ssh tests it this often, so the warning clears


def log(message: str) -> None:
    """stdout goes to journald; the tmpfs copy feeds the dashboard Logs tab."""
    line = f"{datetime.now().isoformat(timespec='seconds')}  {message}"
    print(line, flush=True)
    try:
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > LOG_MAX_BYTES:
            keep = LOG_PATH.read_bytes()[-LOG_MAX_BYTES // 2 :]
            LOG_PATH.write_bytes(keep[keep.find(b"\n") + 1 :])
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


@dataclass
class Plant:
    pv_watts: float
    battery_soc: float | None
    battery_volts: float | None
    load_watts: float | None
    grid_import_watts: float | None
    grid_active: bool
    inverter_mode: str | None
    source: str
    age_seconds: float
    note: str = ""
    battery_watts: float | None = None  # + charging the shed battery, - discharging it; None if the source cannot say
    car_meter_watts: float | None = None  # a watt meter on the car circuit (meter.py); None without one
    car_meter_age: float | None = None


def metered(plant: Plant | None) -> float | None:
    """The car circuit's measured draw, or None when there is no meter or its reading is stale.
    With a meter the Pi knows what the car outlet draws instead of inferring it from the inverter's load."""
    if plant is None or plant.car_meter_watts is None or plant.car_meter_age is None or plant.car_meter_age > METER_FRESH_SECONDS:
        return None
    return max(0.0, plant.car_meter_watts)


@dataclass
class Decision:
    action: str  # start | set | stop | hold | limit
    amps: int
    surplus_watts: float
    reason: str
    tag: str  # short, stable label used to decide when to log a hold
    urgent: bool = False  # safety stop that ignores the start/stop cooldown
    policy_ok: bool = True  # battery policy allowed the battery to assist
    limit: int | None = None  # limit: the charge limit (%) to send to the car


# What the Pi knows about one car. The car on the plug keeps these in ControllerState itself;
# the other cars' copies wait in ControllerState.others until one of them is plugged in.
PER_CAR = ("car_ready", "car_note", "car_soc", "car_limit", "car_soc_time", "car_limit_wanted", "car_limit_sent",
           "limit_tries", "last_limit_try", "other_circuit", "car_max_amps", "car_volts", "last_wake", "full_amps_done", "steps_other", "step_fails")


@dataclass
class ControllerState:
    charging: bool = False
    amps: int = 0
    last_start_stop: float = 0.0
    last_amp_change: float = 0.0
    released: bool = False
    # Not persisted
    last_command_try: float = 0.0
    last_error: str = ""
    last_error_link: bool = False  # last_error was the ssh link to the car Pi, not the car: gone once the link is back
    car_ready: bool = True
    car_note: str = ""
    away: str = ""
    last_location_check: float = 0.0
    last_car_refresh: float = 0.0
    car_soc: float | None = None
    car_limit: int | None = None
    car_soc_time: float = 0.0  # when car_soc was last read from the car
    # Bonus tier (see update_bonus): spare solar past the car's normal limit while the shed battery is full.
    bonus: bool = False
    bonus_day: str = ""  # local date the bonus was last armed or reset; a new day puts the car limit back
    bonus_retry_after: float = 0.0  # no new bonus attempt before this
    bonus_end_reason: str = ""
    car_limit_wanted: int | None = None  # the charge limit we want the car to have
    car_limit_sent: int | None = None  # the last limit the car accepted from us
    last_limit_try: float = 0.0
    limit_tries: int = 0  # failed limit changes today
    last_amp_down: float = 0.0  # when amps last went down (a bonus probe waits a while after that)
    last_wake: float = 0.0  # when we last woke the car just to ask it what it is doing
    last_heartbeat: float = 0.0  # when the car Pi last heard from us outside a car command (dead-man stop)
    meter_low_since: float = 0.0  # the car outlet has read (nearly) nothing since then while we think the car charges
    low_since: float = 0.0  # the surplus has been below keep_watts since then while charging (a cloud)
    last_low_stop: float = 0.0  # when a session was last stopped for lack of sun (excess sun only: a trial start waits a while)
    low_stops: int = 0  # short sessions in a row that ended that way: each doubles the wait
    full_since: float = 0.0  # the shed battery has been full (panels throttled) with the sun up since then
    away_idle_since: float = 0.0  # the car is away and nothing car-sized has drawn since then while we think it charges
    # The car is plugged in somewhere other than the inverter-fed circuit (a house circuit): the
    # solar policy leaves it alone. Set from what the car reports, cleared when it is unplugged.
    other_circuit: str = ""
    car_max_amps: int = 0  # the most the plug the car is on allows (its pilot current)
    car_volts: float = 0.0
    fast: bool = False  # a dashboard fast charge is running (FAST_PATH)
    fast_floor: int = 0  # fast charge ends when the shed battery is down to this SOC; 0 = until full, grid allowed
    # Off the shed outlet a car charges at its plug's full amps: the Pi sets them once per plug-in
    # (a Tesla keeps the shed's solar amps for the house plug too, as it is the same place). Cleared on unplug.
    full_amps_done: bool = False
    # The amp-step check found the shed load does not follow this car's amps (see STEP_*): it is on
    # another circuit even if the load, by chance, looks like it. Kept until the car is unplugged.
    steps_other: str = ""
    step_fails: int = 0
    # Two cars, one outlet: car_vin is the car on the plug (or last seen there), others the rest by VIN.
    car_vin: str = ""
    others: dict[str, dict[str, Any]] = field(default_factory=dict)

    # car_ready/car_note too: a restart must not forget that the car said "complete"
    # and start sending commands to a full, sleeping car.
    PERSIST = ("charging", "amps", "last_start_stop", "last_amp_change", "released",
               "car_soc", "car_limit", "car_soc_time", "car_ready", "car_note",
               "bonus", "bonus_day", "bonus_retry_after", "bonus_end_reason", "car_limit_wanted", "car_limit_sent",
               "other_circuit", "car_max_amps", "car_volts", "fast", "fast_floor", "car_vin", "others", "full_amps_done",
               "steps_other", "step_fails")

    @classmethod
    def load(cls) -> ControllerState:
        saved = load_json(CONTROLLER_STATE_PATH, {}) or {}
        return cls(**{k: saved[k] for k in cls.PERSIST if k in saved})

    def save(self) -> None:
        write_json_atomic(CONTROLLER_STATE_PATH, {k: getattr(self, k) for k in self.PERSIST})

    def swap_car(self, vin: str) -> None:
        """Make vin the car on the plug: file away what we know of the current one, bring back the new one's."""
        if self.car_vin:
            self.others[self.car_vin] = {k: getattr(self, k) for k in PER_CAR}
        saved, blank = self.others.pop(vin, {}), ControllerState()
        for k in PER_CAR:
            setattr(self, k, saved.get(k, getattr(blank, k)))
        self.car_vin = vin


def watts_per_amp(state: ControllerState, config: dict[str, Any]) -> float:
    """Watts one amp of car charging takes: the volts the car last reported on the shed outlet (they sag
    under load, 120 V nominal reads 110-115 V while charging), else the configured circuit voltage."""
    tesla = config["tesla"]
    shed = float(tesla["charge_voltage"])
    volts = float(state.car_volts or 0)
    if state.other_circuit or not (volts > 50 and abs(volts - shed) <= 0.25 * shed):
        volts = shed
    return volts * float(tesla["phases"])


# ---------------------------------------------------------------- sources


def _maybe_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    return float(value)


class WattsFile:
    """live_watts.json from sungold_monitor.py, Home Assistant, or any local logger."""

    def __init__(self, name: str) -> None:
        path = Path(name)
        self.paths = [path] if path.is_absolute() else [RUN_DIR / name, HERE / name]

    def read(self, max_age: float) -> Plant | None:
        for path in self.paths:
            try:
                mtime = path.stat().st_mtime
            except FileNotFoundError:
                continue
            data = load_json(path)
            if not isinstance(data, dict):
                raise RuntimeError(f"{path.name} is not valid JSON")
            age = time.time() - float(data.get("time_epoch") or mtime)
            if age > max_age:
                raise RuntimeError(f"{path} is {age:.0f}s old")
            volts = _maybe_float(data.get("battery_volts")) or 0.0
            charge = _maybe_float(data.get("charge_watts"))
            if charge is None and data.get("battery_charge_amps") is not None:
                charge = float(data["battery_charge_amps"]) * volts
            battery_watts = None
            if charge is not None:
                battery_watts = charge - float(data.get("battery_discharge_amps") or 0) * volts
            meter_watts, meter_age = _maybe_float(data.get("car_meter_watts")), None
            if meter_watts is not None:
                meter_age = time.time() - float(data.get("car_meter_time") or 0)
            return Plant(
                pv_watts=max(0.0, float(data["pv_watts"])),
                battery_soc=_maybe_float(data.get("battery_soc")),
                battery_volts=_maybe_float(data.get("battery_volts")),
                load_watts=_maybe_float(data.get("load_watts")),
                grid_import_watts=_maybe_float(data.get("grid_import_watts")),
                grid_active=bool(data.get("grid_active", False)),
                inverter_mode=data.get("inverter_mode"),
                source="file",
                age_seconds=age,
                note=f"{path}",
                battery_watts=battery_watts,
                car_meter_watts=meter_watts,
                car_meter_age=meter_age,
            )
        return None


class SolarAssistant:
    """Long-lived MQTT subscriber. Each value carries the time it arrived."""

    TOPICS = {
        "pv_power": "pv",
        "battery_state_of_charge": "soc",
        "battery_voltage": "volts",
        "load_power": "load",
        "grid_power": "grid",
    }

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.prefix = config["topic_prefix"].rstrip("/")
        self.values: dict[str, tuple[float, float]] = {}
        self.lock = threading.Lock()
        self.client: Any = None

    def _ensure_client(self) -> None:
        if self.client is not None:
            return
        import paho.mqtt.client as mqtt

        def on_connect(client: Any, *_args: Any) -> None:
            client.subscribe(f"{self.prefix}/+/state")

        def on_message(_client: Any, _userdata: Any, message: Any) -> None:
            parts = message.topic.split("/")
            key = self.TOPICS.get(parts[-2]) if len(parts) >= 2 else None
            if key is None:
                return
            try:
                value = float(message.payload.decode().strip())
            except ValueError:
                return
            with self.lock:
                self.values[key] = (value, time.time())

        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        if self.config.get("username"):
            client.username_pw_set(self.config["username"], self.config.get("password") or None)
        client.on_connect = on_connect
        client.on_message = on_message
        client.connect_async(self.config["host"], int(self.config.get("port", 1883)), keepalive=30)
        client.loop_start()
        self.client = client

    def read(self, max_age: float) -> Plant | None:
        self._ensure_client()
        now = time.time()
        with self.lock:
            fresh = {k: v for k, (v, t) in self.values.items() if now - t <= max_age}
            oldest = max((now - t for k, (v, t) in self.values.items() if k in fresh), default=0.0)
        # Without grid_power the grid check would silently vanish, so refuse.
        if "pv" not in fresh or "grid" not in fresh:
            return None
        grid = fresh["grid"]
        return Plant(
            pv_watts=max(0.0, fresh["pv"]),
            battery_soc=fresh.get("soc"),
            battery_volts=fresh.get("volts"),
            load_watts=fresh.get("load"),
            # Solar Assistant grid_power is positive when importing on most builds.
            grid_import_watts=max(0.0, grid),
            grid_active=False,
            inverter_mode=None,
            source="solar_assistant",
            age_seconds=oldest,
            note=f"MQTT {self.config['host']}",
        )


class PlantReader:
    def __init__(self, config: dict[str, Any]) -> None:
        source = config["source"]
        mode = source.get("mode", "file")
        self.order = {
            "file": ("file",),
            "solar_assistant": ("solar_assistant",),
            "auto": ("solar_assistant", "file"),
            "local": ("solar_assistant", "file"),
        }.get(mode, ("file",))
        self.max_age = float(config["safety"]["max_data_age_seconds"])
        self.file = WattsFile(source.get("watts_file", "live_watts.json"))
        self.assistant = SolarAssistant(source["solar_assistant"]) if "solar_assistant" in self.order else None

    def read(self) -> tuple[Plant | None, str]:
        errors: list[str] = []
        for name in self.order:
            try:
                plant = self.file.read(self.max_age) if name == "file" else self.assistant.read(self.max_age)
            except Exception as exc:  # a bad source must not kill the loop
                errors.append(f"{name}: {exc}")
                continue
            if plant is not None:
                return plant, ""
            errors.append(f"{name}: no data")
        return None, "; ".join(errors)


# ---------------------------------------------------------------- the car


class CarPiOffline(RuntimeError):
    """ssh to the car Pi failed (exit 255): the link is down; the car itself was never asked."""


class StopSent(Exception):
    """Raised inside a slow car query when the grid rule sent a stop meanwhile: the query is abandoned."""


class Tesla:
    def __init__(self, config: dict[str, Any], vin: str = "") -> None:
        self.api = config["tesla_api"]
        self.backend = self.api["backend"]
        self.vin = vin or config["tesla"]["vin"]
        self._vehicle_id: int | None = None
        self._last_start_wake = 0.0
        self.checkpoint: Callable[[], None] | None = None  # run between the steps of a wake (the grid rule)
        self.armed: bool | None = None  # ble over a car Pi: keep its dead-man stop armed (True), disarmed (False), untouched
        self.last_run = 0.0  # when the car Pi last ran something for us
        self.deadman_fired = ""  # the car Pi's note that its dead-man timer stopped the car, until the controller reads it

    @property
    def live(self) -> bool:
        return self.backend != "dry_run"

    @property
    def cloud(self) -> bool:
        return self.backend in {"tessie", "tesla_owner"}

    def apply(self, decision: Decision) -> str:
        if self.backend == "dry_run":
            return f"dry-run limit {decision.limit}%" if decision.action == "limit" else f"dry-run {decision.action} {decision.amps}A"
        if self.backend == "tessie":
            return self._tessie(decision)
        if self.backend == "tesla_owner":
            return self._owner(decision)
        if self.backend == "ble":
            return self._ble(decision)
        raise RuntimeError(f"Unknown Tesla backend {self.backend}")

    # Tessie: easiest cloud backend, and its cached state does not wake the car.

    def _tessie_get(self, path: str, **params: Any) -> Any:
        import requests

        token = self.api["tessie_token"]
        if not token or self.vin.startswith("YOUR"):
            raise RuntimeError("Set tessie_token and vin in config.json")
        response = requests.get(
            f"https://api.tessie.com/{self.vin}/{path}",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
            timeout=CLOUD_TIMEOUT,
        )
        response.raise_for_status()
        return response.json()

    def _tessie(self, decision: Decision) -> str:
        if decision.action in {"start", "set"} or (decision.action == "limit" and decision.amps):
            self._tessie_get("command/set_charging_amps", amps=decision.amps, wait_for_completion="true")
        if decision.action == "limit":
            self._tessie_get("command/set_charge_limit", percent=decision.limit, wait_for_completion="true")
            return f"tessie limit {decision.limit}% ok"
        if decision.action == "start":
            self._tessie_get("command/start_charging", wait_for_completion="true")
        elif decision.action == "stop":
            self._tessie_get("command/stop_charging", wait_for_completion="true")
        return f"tessie {decision.action} {decision.amps}A ok"

    # Tesla owner API. Tesla has moved most cars to the Fleet API with signed
    # commands, so this may be refused. Prefer tessie or ble.

    def _owner_headers(self) -> dict[str, str]:
        token = self.api["tesla_access_token"]
        if not token or self.vin.startswith("YOUR"):
            raise RuntimeError("Set tesla_access_token and vin, or use the tessie backend")
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def _owner_vehicle_id(self, headers: dict[str, str]) -> int:
        import requests

        if self._vehicle_id is None:
            response = requests.get("https://owner-api.teslamotors.com/api/1/products", headers=headers, timeout=30)
            response.raise_for_status()
            for product in response.json().get("response", []):
                if product.get("vin") == self.vin:
                    self._vehicle_id = int(product["id"])
                    break
            else:
                raise RuntimeError(f"VIN {self.vin} not on this Tesla account")
        return self._vehicle_id

    def _owner(self, decision: Decision) -> str:
        import requests

        headers = self._owner_headers()
        base = f"https://owner-api.teslamotors.com/api/1/vehicles/{self._owner_vehicle_id(headers)}/command"
        if decision.action in {"start", "set"} or (decision.action == "limit" and decision.amps):
            requests.post(
                f"{base}/set_charging_amps", headers=headers, json={"charging_amps": decision.amps}, timeout=CLOUD_TIMEOUT
            ).raise_for_status()
        if decision.action == "limit":
            requests.post(f"{base}/set_charge_limit", headers=headers, json={"percent": decision.limit}, timeout=CLOUD_TIMEOUT).raise_for_status()
            return f"owner-api limit {decision.limit}% ok"
        command = {"start": "charge_start", "stop": "charge_stop"}.get(decision.action)
        if command:
            requests.post(f"{base}/{command}", headers=headers, json={}, timeout=CLOUD_TIMEOUT).raise_for_status()
        return f"owner-api {decision.action} {decision.amps}A ok"

    # Bluetooth: Tesla's own tesla-control, on this Pi or over SSH on a car Pi
    # parked near the car. No internet, and it works when the internet is down.

    def _ble_argv(self, *args: str) -> list[str]:
        ble = self.api.get("ble", {})
        if not ble.get("key_file") or self.vin.startswith("YOUR"):
            raise RuntimeError("Set tesla_api.ble.key_file and tesla.vin in config.json")
        # tesla-control gives the car 5 s to answer by default; a car that just woke needs longer.
        argv = [ble.get("command", "tesla-control"), "-ble", "-vin", self.vin, "-key-file", ble["key_file"],
                "-command-timeout", f"{BLE_COMMAND_TIMEOUT}s", *args]
        if ble.get("ssh_host"):
            remote = shlex.join(argv) if args else "true"  # no args: just the dead-man heartbeat below
            if self.armed is not None:
                remote = self._deadman_prefix(ble) + remote
            argv = ["ssh", *ssh_options(), ssh_target(ble["ssh_host"]), remote]
        return argv

    def _deadman_prefix(self, ble: dict[str, Any]) -> str:
        """Shell that runs on the car Pi right before tesla-control: arm or disarm its dead-man stop
        (zero/deadman.sh) and hand back a note if it fired. Armed = ~/.solar/armed holds the VIN and key the
        stop needs; the timer there stops the car when that file goes stale, i.e. when this Pi fell silent
        mid-session. Riding along with every command costs no extra round trip."""
        if self.armed:
            arm = ("mkdir -p ~/.solar && printf 'vin=%s\\nkey=%s\\ncmd=%s\\n' "
                   + shlex.join([self.vin, str(ble["key_file"]), str(ble.get("command", "tesla-control"))])
                   + " > ~/.solar/armed.tmp && mv -f ~/.solar/armed.tmp ~/.solar/armed; ")
        else:
            arm = "rm -f ~/.solar/armed; "
        return arm + 'if [ -f ~/.solar/fired ]; then echo "DEADMAN: $(cat ~/.solar/fired)" >&2; rm -f ~/.solar/fired; fi; '

    def _run(self, *args: str, timeout: float = BLE_TIMEOUT) -> tuple[int, str, str]:
        """tesla-control (over ssh when a car Pi is set): exit code, stdout, stderr. A failed ssh is told
        apart from a failed car command, and a dead-man note from the car Pi is taken off stderr."""
        proc = subprocess.run(self._ble_argv(*args), capture_output=True, text=True, timeout=timeout)
        self.last_run = time.time()
        kept = []
        for line in (proc.stderr or "").splitlines():
            if line.startswith("DEADMAN: "):
                self.deadman_fired = line[9:].strip()
            else:
                kept.append(line)
        stderr = "\n".join(kept)
        if proc.returncode == 255 and self.api.get("ble", {}).get("ssh_host"):
            raise CarPiOffline((stderr.strip().splitlines() or ["ssh failed"])[-1][:120])
        return proc.returncode, proc.stdout, stderr

    def heartbeat(self) -> None:
        """Tell the car Pi we are alive, and whether a session of ours runs, without touching the car."""
        if self.backend == "ble" and self.api.get("ble", {}).get("ssh_host"):
            self._run(timeout=20)

    def wake(self) -> None:
        """Wake the car so a state query answers. Bluetooth only; the cloud backends read cached state."""
        if self.backend == "ble":
            self._ble_wake()

    def _ble_wake(self) -> None:
        """Wake the car and wait until it answers a state query (it takes 10-30 s after the wake)."""
        code, out, err = self._run("wake")
        if code != 0:
            raise RuntimeError(f"tesla-control wake: {(err or out).strip()[-200:]}")
        deadline = time.time() + BLE_WAKE_SECONDS
        while True:
            if self.checkpoint is not None:
                self.checkpoint()  # the grid rule runs between polls: a hard stop never waits out a wake
            code, out, err = self._run("state", "charge")
            if code == 0:
                return
            if time.time() >= deadline:
                raise RuntimeError(f"car did not wake within {BLE_WAKE_SECONDS} s: {(err or out).strip()[-150:]}")
            time.sleep(5)

    def _ble(self, decision: Decision) -> str:
        ble = self.api.get("ble", {})
        steps = {
            "start": [["charging-set-amps", str(decision.amps)], ["charging-start"]],
            "set": [["charging-set-amps", str(decision.amps)]],
            "stop": [["charging-stop"]],
            # A limit change usually finds the car asleep at "complete": it is woken first, below. Amps
            # go in before the limit: a car whose limit rises above its charge starts by itself.
            "limit": [*([["charging-set-amps", str(decision.amps)]] if decision.amps else []),
                      ["charging-set-limit", str(decision.limit)]],
        }[decision.action]
        if decision.action == "limit":
            self._ble_wake()
        try:
            self._ble_steps(steps)
        except RuntimeError as exc:
            # The car sleeps a while after a stop, and a sleeping car answers no start ("Couldn't
            # verify success"), so a start on a cloudy afternoon failed until someone opened the app.
            # Wake it and try once more; at most one wake per BLE_START_WAKE_SECONDS.
            if (decision.action != "start" or "verify success" not in str(exc)
                    or time.time() - self._last_start_wake < BLE_START_WAKE_SECONDS):
                raise
            self._last_start_wake = time.time()
            log(f"car asleep at start ({str(exc)[:80]}); waking it")
            self._ble_wake()
            self._ble_steps(steps)
        where = ble.get("ssh_host") or "this Pi"
        if decision.action == "limit":
            return f"ble via {where} limit {decision.limit}% ok"
        return f"ble via {where} {decision.action} {decision.amps}A ok"

    def _ble_steps(self, steps: list[list[str]]) -> None:
        for step in steps:
            code, out, err = self._run(*step)
            if code != 0:
                out = (err or out).strip()
                # Starting a car that is already charging is not a failure.
                if any(word in out for word in ("already", "is_charging", "not_charging")):
                    continue
                raise RuntimeError(f"tesla-control {step[0]}: {out[-200:]}")

    # What the car says about itself, without waking it.

    def snapshot(self) -> dict[str, Any] | None:
        if self.backend == "ble":
            return self._ble_snapshot()
        if self.backend != "tessie":
            return None
        data = self._tessie_get("state", use_cache="true")
        charge = data.get("charge_state") or {}
        drive = data.get("drive_state") or {}
        return {
            "charging_state": charge.get("charging_state"),
            "amps": charge.get("charge_current_request") or charge.get("charger_actual_current") or 0,
            "request_amps": charge.get("charge_current_request") or 0,
            "actual_amps": charge.get("charger_actual_current") or 0,
            "volts": charge.get("charger_voltage") or 0,
            # The pilot only: what the plug the car is on allows. charge_current_request_max is the car's own
            # ceiling, left over from the last charger it used, and says nothing about this plug (2026-11-27).
            "max_amps": charge.get("charger_pilot_current") or 0,
            "soc": charge.get("battery_level"),
            "limit": charge.get("charge_limit_soc"),
            "latitude": drive.get("latitude"),
            "longitude": drive.get("longitude"),
        }

    def _ble_snapshot(self) -> dict[str, Any]:
        """tesla-control 'state charge' over Bluetooth: what the car says it is doing.

        A stop that the car did not act on, or a start from the app, would
        otherwise leave the controller counting the car as shed load.
        """
        code, out, err = self._run("state", "charge")
        if code != 0:
            raise RuntimeError(f"tesla-control state: {(err or out).strip()[-200:]}")
        charge = json.loads(out).get("chargeState") or {}
        states = charge.get("chargingState") or {}
        # The protobuf JSON spells the state as {"Charging": {}}.
        charging_state = next(iter(states), None) if isinstance(states, dict) else str(states)
        return {
            "charging_state": charging_state,
            "amps": charge.get("chargerActualCurrent") or charge.get("chargeCurrentRequest") or 0,
            "request_amps": charge.get("chargeCurrentRequest") or 0,
            "actual_amps": charge.get("chargerActualCurrent") or 0,
            "volts": charge.get("chargerVoltage") or 0,
            # The pilot only (see the Tessie snapshot): chargeCurrentRequestMax is not the plug's limit.
            "max_amps": charge.get("chargerPilotCurrent") or 0,
            "soc": charge.get("batteryLevel"),
            "limit": charge.get("chargeLimitSoc"),
            "latitude": None,
            "longitude": None,
        }

    def location(self) -> tuple[float, float] | None:
        """Owner backend only, right before a command, because it wakes the car."""
        if self.backend != "tesla_owner":
            return None
        import requests

        headers = self._owner_headers()
        response = requests.get(
            f"https://owner-api.teslamotors.com/api/1/vehicles/{self._owner_vehicle_id(headers)}/vehicle_data",
            headers=headers,
            timeout=30,
        )
        response.raise_for_status()
        drive = response.json()["response"]["drive_state"]
        return float(drive["latitude"]), float(drive["longitude"])


# ---------------------------------------------------------------- policy


def hard_stop_reason(plant: Plant, config: dict[str, Any]) -> str:
    """Conditions that stop the car at once, cooldown or not."""
    batteries = config["batteries"]
    limit = config["safety"]["grid_import_hard_stop_watts"]
    if plant.grid_active:
        return f"inverter is using the grid (mode {plant.inverter_mode or '?'})"
    if plant.inverter_mode and plant.inverter_mode != "B":
        return f"inverter is not in battery mode (mode {plant.inverter_mode})"
    if plant.grid_import_watts is not None and plant.grid_import_watts > limit:
        return f"grid import {plant.grid_import_watts:.0f} W"
    if plant.battery_soc is not None and plant.battery_soc < batteries["hard_floor_soc"]:
        return f"SOC {plant.battery_soc:.0f}% below hard floor {batteries['hard_floor_soc']}%"
    if plant.battery_volts is not None and plant.battery_volts < batteries["hard_stop_volts"]:
        return f"battery {plant.battery_volts:.1f} V below hard stop {batteries['hard_stop_volts']} V"
    return ""


def sun_up(plant: Plant, config: dict[str, Any], settings: dict[str, Any], now: float) -> bool:
    """Is there daylight to use? PV alone cannot say once a full battery throttles the panels,
    so the forecast, or the sun's height over the shed, answers when PV reads low."""
    if plant.pv_watts >= settings["sun_min_watts"]:
        return True
    expected = forecast.expected_watts(now)
    if expected is not None:
        return expected >= settings["sun_min_watts"]
    site = config.get("site", {})
    lat, lon = float(site.get("latitude") or 0), float(site.get("longitude") or 0)
    if abs(lat) > 0.01 or abs(lon) > 0.01:
        return forecast.sun_elevation(lat, lon, now) > SUN_UP_DEGREES
    return False


def policy_settings(settings: dict[str, Any], state: ControllerState, config: dict[str, Any]) -> dict[str, Any]:
    """The settings the policy runs on. "Excess sun only" lays a stricter policy over whichever battery mode
    is chosen, and switching it off brings that mode back untouched. While it is on the car's amps follow the
    PV surplus as in sun_only, the battery adds nothing by policy (bonus tier included), a start needs a surplus
    that covers the car's smallest draw, and a session ends once the surplus has covered less than
    EXCESS_KEEP_SHARE of that draw for the low-sun grace. What the battery still gives is that small gap, the
    minutes a cloud takes, and the rounding; its floors hold as before, except that a start level (and the
    bonus tier's) of 100 is met at FULL_BATTERY_SOC: from there the panels are already throttled, and under
    a steady shed load the reading can sit at 99 for hours. Safe to apply twice."""
    if not settings.get("excess_only"):
        return settings
    least = int(settings["min_amps"]) * watts_per_amp(state, config)
    return {**settings, "battery_mode": "sun_only", "battery_assist_watts": 0, "bonus_assist_watts": 0,
            "battery_min_soc": min(settings["battery_min_soc"], FULL_BATTERY_SOC),
            "bonus_shed_soc": min(settings["bonus_shed_soc"], FULL_BATTERY_SOC),
            "start_watts": max(float(settings["start_watts"]), least),
            "keep_watts": max(float(settings["keep_watts"]), EXCESS_KEEP_SHARE * least)}


def excess_lend(plant: Plant, state: ControllerState, config: dict[str, Any], settings: dict[str, Any],
                ok: bool, pv_surplus: float) -> tuple[float, str]:
    """Excess sun only with a lending band: the watts the battery adds, and words for the reason.
    Sun below the car's smallest draw cannot go to the car, and a full battery cannot take it either, so it
    is thrown away. Inside the band (from full down to 100 - excess_lend_percent) the battery makes up what
    the surplus lacks to the car's smallest draw; the amps still follow the sun. At the band's end the car
    stops, the sun refills the battery and the next round starts from full (see decide)."""
    band, soc = float(settings.get("excess_lend_percent") or 0), plant.battery_soc
    if not ok or band <= 0 or soc is None:
        return 0.0, ""
    if soc <= 100 - band:
        return 0.0, f", lending ended at {100 - band:g}%"
    least = int(settings["min_amps"]) * watts_per_amp(state, config)
    return max(0.0, least - pv_surplus), f", lending to {100 - band:g}%"


def lend_blocker(plant: Plant, config: dict[str, Any], settings: dict[str, Any], pv_surplus: float, now: float) -> str:
    """Excess sun only with a lending band: why a full battery should not lend right now ('' = it may).
    The forecast must leave EXCESS_LEND_REPAY times the band in sun above the shed's own draw for the rest
    of the day, so the sun pays the battery back and not the grid. No forecast: no objection."""
    lend = bank_wh(config) * float(settings.get("excess_lend_percent") or 0) / 100
    spare = forecast.surplus_wh(plant.pv_watts - pv_surplus, now)
    if spare is None or spare >= lend * EXCESS_LEND_REPAY:
        return ""
    return f"the forecast leaves {spare:.0f} Wh of spare sun today, too little to pay back the {lend:.0f} Wh the battery would lend"


def bank_wh(config: dict[str, Any]) -> float:
    batteries = config["batteries"]
    return float(batteries["count"]) * float(batteries["amp_hours_each"]) * float(batteries["nominal_volts"])


def mode_name(settings: dict[str, Any]) -> str:
    """The policy in force by name, for the dashboard and the history."""
    return "excess_only" if settings.get("excess_only") else str(settings.get("battery_mode"))


def budget(
    plant: Plant, state: ControllerState, config: dict[str, Any], settings: dict[str, Any], now: float | None = None
) -> tuple[float, float, bool, str]:
    """PV surplus for the car, how much the battery may add by policy, whether policy allowed it, and why."""
    inverter = config["inverter"]
    if plant.load_watts is None:
        other = inverter["shed_other_load_watts"]
    else:
        # The inverter's AC load includes the car, so take the car back out: what the car-circuit
        # meter measures when there is one, else the amps we asked for.
        measured = metered(plant)
        car = (measured if measured is not None else state.amps * watts_per_amp(state, config)) if state.charging else 0
        other = max(0.0, plant.load_watts - car)
    idle, how = topoff.inverter_idle(config, plant.pv_watts)  # learned from history once there is enough of it
    pv_surplus = plant.pv_watts - idle - other
    reason = f"pv {plant.pv_watts:.0f} - idle {idle:.0f}{' (learned)' if how == 'learned' else ''} - other {other:.0f}"

    mode = settings["battery_mode"]
    soc, volts = plant.battery_soc, plant.battery_volts
    if soc is None and volts is None:
        return pv_surplus, 0.0, False, reason + ", no battery reading, PV only"
    if state.bonus:
        # Shed battery full, car past its normal limit: surplus only, the battery just steadies the car.
        floor = settings["bonus_battery_floor_soc"]
        ok = soc is None or soc >= floor
        why = f"SOC {soc:.0f}% {'>=' if ok else '<'} bonus floor {floor}%" if soc is not None else "SOC unknown"
        if ok and not sun_up(plant, config, settings, time.time() if now is None else now):
            ok, why = False, "sun is down"
        assist = float(settings["bonus_assist_watts"]) if ok else 0.0
        if settings.get("excess_only"):
            assist, note = excess_lend(plant, state, config, settings, ok, pv_surplus)
            why += note
        return pv_surplus, assist, ok, reason + f", bonus: {why}, assist {assist:.0f} W"
    if mode == "drain":
        ok, why = True, "above hard floor"
    elif soc is not None:
        floor = floor_soc(state, settings)
        ok = soc >= floor
        why = f"SOC {soc:.0f}% {'>=' if ok else '<'} {floor}%" + (" (charging)" if state.charging else "")
    else:
        ok = volts >= settings["battery_min_volts"]
        why = f"{volts:.1f} V {'>=' if ok else '<'} {settings['battery_min_volts']} V"
    if ok and mode == "sun_only" and not sun_up(plant, config, settings, time.time() if now is None else now):
        ok, why = False, "sun is down"  # by PV, the forecast or the sun's height: a full battery throttles PV to nothing
    assist = float(settings["battery_assist_watts"]) if ok else 0.0
    if settings.get("excess_only"):
        assist, note = excess_lend(plant, state, config, settings, ok, pv_surplus)
        why += note
    policy = "excess sun only" if settings.get("excess_only") else f"battery {mode}"
    return pv_surplus, assist, ok, reason + f", {policy}: {why}, assist {assist:.0f} W"


def floor_soc(state: ControllerState, settings: dict[str, Any]) -> int:
    """The shed battery SOC the car must not take it below: battery_min_soc to start,
    battery_stop_soc (lower) once a session is running, so it can ride the battery down."""
    start = int(settings["battery_min_soc"])
    return min(start, int(settings.get("battery_stop_soc", start))) if state.charging else start


def below_floor(plant: Plant, state: ControllerState, settings: dict[str, Any]) -> str:
    """The battery floor the shed is under, as words ("40%"), or "" when above it. Drain mode only
    has the hard floor, and the bonus tier its own; neither is checked here."""
    if state.bonus or settings["battery_mode"] == "drain":
        return ""
    if plant.battery_soc is not None:
        floor = floor_soc(state, settings)
        return f"{floor}%" if plant.battery_soc < floor else ""
    if plant.battery_volts is not None:
        return f"{settings['battery_min_volts']} V" if plant.battery_volts < settings["battery_min_volts"] else ""
    return ""


def decide(
    plant: Plant | None,
    state: ControllerState,
    config: dict[str, Any],
    settings: dict[str, Any],
    history: deque[tuple[float, float]],
    now: float,
) -> Decision:
    if plant is None:
        if state.charging:
            return Decision("stop", 0, 0, "no fresh inverter data, stopping blind", "no_data", urgent=True)
        return Decision("hold", 0, 0, "no fresh inverter data", "no_data")
    # How long the battery has been full with the sun up (excess_full_minutes), kept up before any early return.
    if plant.battery_soc is not None and plant.battery_soc >= FULL_BATTERY_SOC and sun_up(plant, config, settings, now):
        state.full_since = state.full_since or now
    else:
        state.full_since = 0.0

    hard = hard_stop_reason(plant, config)
    if hard:
        history.clear()
        if state.charging:
            return Decision("stop", 0, 0, f"HARD STOP: {hard}", "hard", urgent=True)
        return Decision("hold", 0, 0, f"holding off: {hard}", "hard")

    if not state.car_ready and not state.charging:
        return Decision("hold", 0, 0, f"car {state.car_note}", "car")

    # The Pi keeps the car's limit itself, so a limit left high by the bonus tier cannot
    # let the shed battery top the car up the next morning.
    limit = car_limit(state, settings)
    if state.car_soc is not None and state.car_soc >= limit:
        why = f"car {state.car_soc:.0f}% is at the {limit}% limit"
        if state.bonus_end_reason and not state.bonus:
            why += f"; bonus ended: {state.bonus_end_reason}"
        if state.charging:
            return Decision("stop", 0, 0, why, "limit")
        return Decision("hold", 0, 0, why, "car")

    settings = policy_settings(settings, state, config)  # excess sun only: stricter numbers from here on
    per_amp = watts_per_amp(state, config)
    min_amps, max_amps = int(settings["min_amps"]), int(settings["max_amps"])

    pv_surplus, assist, ok, reason = budget(plant, state, config, settings, now)
    floor = below_floor(plant, state, settings)
    if floor:
        # The floor is a hard line: the shed battery is kept for other uses, so below it the sun
        # refills the battery first and the car gets nothing, not even spare solar.
        history.clear()
        if state.charging:
            return Decision("stop", 0, 0, reason + f" | shed battery below {floor}, the sun refills it first", "floor")
        return Decision("hold", 0, 0, reason + f" | shed battery below {floor}, the sun refills it first", "floor")
    available = pv_surplus + assist
    # In sun_only and in the bonus tier the amps follow the sun; the battery only keeps a session alive.
    basis = pv_surplus if settings["battery_mode"] == "sun_only" or state.bonus else available

    # Upward moves use the worst reading of the last smooth_seconds, so one
    # bright minute between clouds does not start the car or raise amps; downward
    # moves use the best, so one bad PV reading does not cut them.
    history.append((now, basis))
    while history and now - history[0][0] > settings["smooth_seconds"]:
        history.popleft()
    steady = min(b for _, b in history)
    peak = max(b for _, b in history)

    def amps_for(watts: float) -> int:
        return max(0, min(max_amps, math.floor(watts / per_amp))) if watts > 0 else 0

    cooled = now - state.last_start_stop >= settings["start_stop_cooldown_seconds"]
    amp_cooled = now - state.last_amp_change >= settings["amp_step_cooldown_seconds"]
    # A full shed battery makes the inverter throttle the panels, so spare solar is invisible until
    # the car draws it. Then (any time the battery is full and the sun is up, and in the bonus tier)
    # the car starts at the minimum and probes upward one amp at a time while the battery is not
    # being drained; the normal step-down logic answers a probe that went too far, and the next
    # probe waits a while after that.
    full = plant.battery_soc is not None and plant.battery_soc >= FULL_BATTERY_SOC and sun_up(plant, config, settings, now)
    trial = "bonus" if state.bonus and ok else "full battery hides the sun" if full and ok else ""
    if trial and not state.charging and settings.get("excess_only"):
        # A trial start runs the car on the battery until the sun shows. Excess sun only does not try one
        # soon after a session that ended for lack of sun (a start, five minutes on the battery and a stop,
        # all afternoon). Without a lending band it also needs a forecast that can carry the car's smallest
        # draw. With one the battery is meant to help, so the question is whether the sun will pay it back:
        # the forecast must leave enough above the shed's own draw for the rest of the day.
        # excess_full_minutes (2026-12-12): a battery that has stayed full that long is the evidence itself, so
        # the try waits for that and not for the forecast (it said 419 W while the throttled panels had 1.5 kW).
        band = float(settings.get("excess_lend_percent") or 0)
        need = float(settings.get("excess_full_minutes") or 0) * 60
        held = now - state.full_since if state.full_since else 0.0
        expected = forecast.expected_watts(now)
        retry = min(EXCESS_TRIAL_RETRY_MAX_SECONDS, EXCESS_TRIAL_RETRY_SECONDS * 2 ** max(0, state.low_stops - 1))
        wait = state.last_low_stop + retry - now if state.last_low_stop else 0.0
        unpaid = lend_blocker(plant, config, settings, pv_surplus, now) if band > 0 else ""
        if unpaid:
            trial, reason = "", reason + f" | no trial start: {unpaid}"
        elif need and held < need:
            trial, reason = "", reason + f" | no trial start yet: battery full {held / 60:.0f} of {need / 60:.0f} min"
        elif not need and band <= 0 and expected is not None and expected < settings["start_watts"]:
            trial, reason = "", reason + f" | no trial start: forecast {expected:.0f} W is below the car's minimum {settings['start_watts']:.0f} W"
        elif wait > 0:
            trial, reason = "", reason + f" | no trial start: too little sun at the last try, next one in {math.ceil(wait / 60)} min"
    probe = (bool(trial) and plant.battery_watts is not None and plant.battery_watts >= -BONUS_PROBE_DRAIN_WATTS
             and now - state.last_amp_down >= BONUS_PROBE_BACKOFF_SECONDS)
    # A cloud is ridden out on the battery before a stop: the inverter's PV sweeps blink to near zero
    # for a moment every half hour, and clouds can pass in a few minutes. Only while the policy
    # lets the battery help: below its floor the battery is kept for the shed and the stop is at once.
    # Excess sun only counts the time the sun itself has been short: when the battery has lent its share the
    # stop comes at once, not after another grace on the battery.
    lean = basis if settings.get("excess_only") else available
    if state.charging and ok and lean < settings["keep_watts"]:
        state.low_since = state.low_since or now
    else:
        state.low_since = 0.0
    low_for = now - state.low_since if state.low_since else 0.0
    decision = _decide_amps(state, settings, basis, steady, available, amps_for, cooled, amp_cooled, min_amps, reason,
                            trial=trial, probe=probe, low_for=low_for, peak=peak, grace=ok)
    decision.policy_ok = ok
    if decision.action == "stop" and decision.tag == "stop":
        if state.last_low_stop <= state.last_start_stop:  # counted once per session, however often the stop is retried
            quick = now - state.last_start_stop < EXCESS_TRIAL_RETRY_SECONDS
            state.low_stops = state.low_stops + 1 if quick else 1
        state.last_low_stop = now
    return decision


def car_limit(state: ControllerState, settings: dict[str, Any]) -> int:
    """The charge limit (%) the Pi holds the car to right now."""
    return int(settings["bonus_car_limit"] if state.bonus else settings["car_limit_normal"])


def _decide_amps(
    state: ControllerState, settings: dict[str, Any], basis: float, steady: float, available: float,
    amps_for: Callable[[float], int], cooled: bool, amp_cooled: bool, min_amps: int, reason: str,
    trial: str = "", probe: bool = False, low_for: float = 0.0, peak: float | None = None, grace: bool = True,
) -> Decision:
    if not state.charging:
        target = amps_for(steady)
        if trial and target < min_amps:
            # Spare solar cannot be seen while the full battery throttles the panels: try the minimum.
            if cooled:
                return Decision("start", min_amps, basis, reason + f" | {trial}: try {min_amps} A", "start")
            return Decision("hold", 0, basis, reason + f" | {trial}: ready, start/stop cooldown", "cooldown")
        if steady >= settings["start_watts"] and target >= min_amps:
            if cooled:
                return Decision("start", target, basis, reason + f" | start at {target} A", "start")
            return Decision("hold", 0, basis, reason + " | ready, start/stop cooldown", "cooldown")
        return Decision("hold", 0, basis, reason + " | not enough sun to start", "low")

    if available < settings["keep_watts"]:
        wait = float(settings.get("low_sun_grace_seconds", 300)) if grace else 0.0
        if low_for < wait:
            left = f"stop in {math.ceil((wait - low_for) / 60)} min if it lasts"
            if low_for >= settings["smooth_seconds"] and state.amps > min_amps and amp_cooled:
                return Decision("set", min_amps, available, reason + f" | low sun, down to {min_amps} A, {left}", "dip")
            return Decision("hold", state.amps, available, reason + f" | low sun, holding {state.amps} A, {left}", "dip")
        if cooled:
            return Decision("stop", 0, available, reason + " | below keep threshold", "stop")
        return Decision("hold", state.amps, available, reason + " | would stop, cooldown", "cooldown")

    target = max(min_amps, amps_for(basis))
    if target > state.amps:
        target = max(state.amps, min(target, amps_for(steady)))
    elif target < state.amps and peak is not None:
        target = min(state.amps, max(target, amps_for(peak)))
    if probe and target <= state.amps < int(settings["max_amps"]) and amp_cooled:
        return Decision("set", state.amps + 1, basis, reason + f" | bonus probe {state.amps + 1} A", "set")
    if target != state.amps and amp_cooled:
        return Decision("set", target, basis, reason + f" | set {target} A", "set")
    return Decision("hold", state.amps, basis, reason + f" | holding {state.amps} A", f"hold{state.amps}")


# ---------------------------------------------------------------- report


def write_weekly_report() -> None:
    """Seven days from history.db (written by sungold_monitor.py) into weekly_report.txt."""
    settings = load_settings(load_config())
    REPORT_PATH.write_text(history.report(7, float(settings["sun_min_watts"])), encoding="utf-8")


# ---------------------------------------------------------------- the loop


class Controller:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.reader = PlantReader(config)
        self.cars = cars(config)
        self.state = ControllerState.load()
        self._pick_car()
        self.tesla = self._new_tesla(self.state.car_vin)
        self.tesla_key = self._tesla_key(config)
        self._armed_sent: bool | None = None  # what the car Pi was last told about its dead-man stop
        self._loop_read: tuple[Plant | None, str] = (None, "")  # this loop's inverter reading, from _safety_first
        self.history: deque[tuple[float, float]] = deque()
        self.last_plant: Plant | None = None
        self.last_tag = ""
        self.last_log = 0.0
        self.tag_since = time.time()  # when the current situation began, for "since HH:MM" on the dashboard
        self.started = time.time()
        self.load_log: deque[tuple[float, float]] = deque()  # (time, inverter load W), the last few minutes
        self.meter_warned = 0.0  # last "check the clamp" event, so a disagreeing meter is said once an hour
        self.step: dict[str, Any] | None = None  # an amp-step check waiting for the car's next answer
        self.settings: dict[str, Any] = load_settings(config)
        self.excess: bool | None = None  # the excess-sun-only switch as last seen, to notice it being flipped

    @staticmethod
    def _tesla_key(config: dict[str, Any]) -> str:
        return json.dumps([config["tesla"], config["tesla_api"]], sort_keys=True)

    def _new_tesla(self, vin: str) -> Tesla:
        tesla = Tesla(self.config, vin)
        tesla.checkpoint = self._checkpoint
        return tesla

    def _pick_car(self) -> None:
        """Keep the car on the plug one of the configured cars (first start, or a VIN changed in Settings)."""
        state, vins = self.state, [c["vin"] for c in self.cars]
        if state.car_vin not in vins:
            if not state.car_vin or state.charging:
                state.car_vin = vins[0]  # what the state holds is this car's (an install from before two cars)
            else:
                state.swap_car(vins[0])
            state.save()
        others = {v: f for v, f in state.others.items() if v in vins and v != state.car_vin}
        if others != state.others:
            state.others = others
            state.save()

    def car_name(self, vin: str | None = None) -> str:
        vin = self.state.car_vin if vin is None else vin
        return next((c["name"] for c in self.cars if c["vin"] == vin), "car")

    def switch_car(self, vin: str, now: float, why: str) -> None:
        """Another car is on the plug now (one outlet, the plug was moved)."""
        state, old = self.state, self.car_name()
        if state.bonus:
            self._end_bonus(now, "another car is on the plug")
        if state.fast:
            self._end_fast("another car is on the plug")
        state.swap_car(vin)
        # What this car last knew about a plug is from an earlier plug-in (2026-12-12: Mama came back with a
        # 32 A house-plug flag from 11-09, and a stopped car reports no pilot to undo it). The probe has just
        # found it fits the shed; the readings from here on say afresh where it is.
        state.other_circuit, state.car_max_amps, state.car_volts, state.full_amps_done = "", 0, 0.0, False
        self.tesla = self._new_tesla(vin)
        state.last_error = ""
        self.history.clear()
        self.step = None
        state.save()
        log(f"{self.car_name()} is on the plug now ({why}); {old} is not")
        self.event("car", f"{self.car_name()} is on the plug now ({why})", action="switch", was=old)

    def probe_other_cars(self, now: float, wake: bool) -> None:
        """Two cars, one outlet. When the car we know says it is unplugged or gone, or is on another
        circuit, or the inverter carries a car's load that no session of ours explains, ask the other
        car, and make it the car on the plug if its cable is in. A sleeping car is woken only for
        Check car, or hourly while the policy would charge it (the same rule as for the car on the plug)."""
        state = self.state
        if len(self.cars) < 2 or state.charging or not self.tesla.live:
            return
        unclaimed_load = self._car_sized_load()
        if not (state.car_note.startswith(("disconnected", "away")) or state.other_circuit or unclaimed_load):
            return
        if (not unclaimed_load and state.car_limit_wanted is not None and state.car_limit_wanted != state.car_limit_sent
                and state.limit_tries < 6 and not state.car_note.startswith("away")):
            return  # this car is owed its normal limit back; that goes out first, then the others are asked
        for car in self.cars:
            vin = car["vin"]
            if vin == state.car_vin:
                continue
            saved = state.others.setdefault(vin, {})
            tesla = self._new_tesla(vin)
            try:
                self._checkpoint()  # the grid rule between cars: a stop never waits for the second car
                try:
                    snap = tesla.snapshot()
                except RuntimeError as exc:
                    # Here but asleep ("Couldn't verify success"): wake it if that is allowed right now.
                    if "verify success" not in str(exc) or not (
                            wake or (tesla.backend == "ble" and now - float(saved.get("last_wake") or 0) >= 3600
                                     and self._would_start(now, saved))):
                        raise
                    saved["last_wake"] = now
                    tesla.wake()
                    snap = tesla.snapshot()
            except StopSent:
                raise
            except CarPiOffline as exc:
                self._zero_link(exc)
                return
            except Exception as exc:
                if self._no_contact(str(exc)):
                    if not str(saved.get("car_note") or "").startswith("away"):
                        saved["car_note"], saved["car_ready"] = f"away since {datetime.fromtimestamp(now).strftime('%H:%M')}", False
                        log(f"{car['name']} away: no Bluetooth contact")
                        state.save()
                else:
                    log(f"{car['name']} state skipped: {exc}")
                continue
            if snap is None:
                continue
            charging_state = snap["charging_state"] or "?"
            if str(saved.get("car_note") or "").startswith("away"):
                log(f"{car['name']} is back in Bluetooth range")
            if snap.get("soc") is not None:
                saved.update(car_soc=snap["soc"], car_limit=snap.get("limit"), car_soc_time=now)
            saved["car_ready"] = charging_state not in {"Disconnected", "Complete"}
            saved["car_note"] = self._note(charging_state, saved.get("car_soc"), saved.get("car_limit"))
            state.save()
            if charging_state == "Disconnected":
                saved["full_amps_done"] = False
                continue
            if self._plug_mismatch(snap) or (self._circuit_mismatch(snap, other_car=True)
                                             and not state.car_note.startswith(("disconnected", "away"))):
                # Plugged into a house circuit: its own volts or plug say so for certain, or the shed
                # panel's load says so while the car we know may still be on the shed plug.
                saved["full_amps_done"] = self._full_amps(tesla, snap, bool(saved.get("full_amps_done")), car["name"])
                state.save()
                continue
            self.switch_car(vin, now, f"it says {charging_state.lower()}")
            self._apply_snapshot(snap, now)
            return

    def check_parked_cars(self, now: float, force: bool) -> None:
        """The car off the shed plug may be on a house circuit at fewer amps than the plug allows. Ask it
        every 30 min (and on Check car), without waking it: a car that is charging is awake."""
        state = self.state
        if len(self.cars) < 2 or not self.tesla.live or state.car_note.startswith("zero offline"):
            return
        for car in self.cars:
            saved = state.others.get(car["vin"])
            if car["vin"] == state.car_vin or saved is None or saved.get("full_amps_done"):
                continue
            if not force and now - float(saved.get("last_parked_check") or 0) < 1800:
                continue
            saved["last_parked_check"] = now
            state.save()
            tesla = self._new_tesla(car["vin"])
            try:
                snap = tesla.snapshot()
            except StopSent:
                raise
            except CarPiOffline as exc:
                self._zero_link(exc)
                return
            except Exception as exc:
                if not self._no_contact(str(exc)) and "verify success" not in str(exc):
                    log(f"{car['name']} state skipped: {exc}")
                continue
            if snap is None:
                continue
            charging_state = snap["charging_state"] or "?"
            if snap.get("soc") is not None:
                saved.update(car_soc=snap["soc"], car_limit=snap.get("limit"), car_soc_time=now)
            saved["car_note"] = self._note(charging_state, saved.get("car_soc"), saved.get("car_limit"))
            if charging_state == "Disconnected":
                saved["full_amps_done"] = False
            elif self._circuit_mismatch(snap, other_car=True):
                saved["full_amps_done"] = self._full_amps(tesla, snap, False, car["name"])
            state.save()

    def _full_amps(self, tesla: Tesla, snap: dict[str, Any], done: bool, name: str) -> bool:
        """Off the shed outlet the car charges at the most its plug allows; only the shed outlet is
        held to the sun. A Tesla keeps the amps it was last given for the place it is parked, and the
        shed outlet and a house plug are the same place, so after a solar session at 7 A it would charge
        at 7 A on a 32 A house circuit too. Once per plug-in, a car asking for less than its plug allows
        is set to the plug's maximum; amps changed in the app after that are left alone. Returns done."""
        pilot, request = int(snap.get("max_amps") or 0), int(snap.get("request_amps") or 0)
        if done or not pilot or not request:
            return done
        if request >= pilot:
            return True
        try:
            result = tesla.apply(Decision("set", pilot, 0, f"plug allows {pilot} A", "house"))
        except Exception as exc:
            log(f"{name}: could not set full amps ({pilot} A) on the other circuit: {exc}")
            return False
        log(f"{name} is on another circuit asking for {request} A; set {pilot} A, the plug's maximum ({result})")
        self.event("command", f"{name}: set {pilot} A, the plug's maximum (it asked for {request} A)",
                   action="house_amps", amps=pilot, car_amps=request, car=name, ok=True)
        return True

    @staticmethod
    def _note(charging_state: str, soc: float | None, limit: int | None) -> str:
        note = charging_state.lower()
        if soc is not None:
            note += f", {soc:.0f}% of {limit}%" if limit else f", {soc:.0f}%"
        return note

    def _zero_link(self, down: CarPiOffline | None) -> None:
        """ble over a car Pi: the ssh link just failed (down) or just worked (None). There is no separate
        link test any more; every command and heartbeat to the car Pi is the test. Shown on the Live tab
        as the car note while it is down; the car itself is asked again once the link is back."""
        state = self.state
        was_offline = state.car_note.startswith("zero offline")
        if down is not None:
            note = f"zero offline: {down}"[:150]
            if not was_offline:
                log(f"car Pi link: {note}")
                self.event("car", f"car Pi link: {note}", action="zero")
            state.car_note = note
        elif was_offline:
            log("car Pi link is back")
            self.event("car", "car Pi link is back", action="zero")
            state.car_note = ""  # the car itself says the rest
        if down is None and state.last_error_link:
            # The last command failed on the link, and the link works again. An idle charger may send
            # nothing more for hours, so the "last car command failed" warning would outlive the outage.
            state.last_error, state.last_error_link = "", False

    def _checkpoint(self) -> None:
        """Between the steps of a slow car query: feed the watchdog and run the grid rule, so a hard stop
        waits for at most one Bluetooth command instead of a whole wake-and-ask round (minutes)."""
        sd_notify()
        if self._safety_first(time.time()):
            raise StopSent()

    def _heartbeat(self, now: float) -> None:
        """Keep the car Pi's dead-man stop armed while a session of ours runs and disarmed otherwise
        (zero/deadman.sh stops the car when the shed falls silent mid-session: Wi-Fi down, Pi dead). Every
        car command carries the state along; this adds a plain ssh only when armed flips, or when nothing
        has gone to the car Pi for HEARTBEAT_SECONDS while armed."""
        state, tesla = self.state, self.tesla
        ble = self.config["tesla_api"].get("ble", {})
        if tesla.backend != "ble" or not ble.get("ssh_host") or not tesla.live:
            tesla.armed = None
            return
        armed = state.charging and not state.other_circuit and not (state.fast and not state.fast_floor)
        tesla.armed = armed
        last = max(float(state.last_heartbeat or 0.0), float(getattr(tesla, "last_run", 0.0)))
        # A link marked down is tested again on its own (nothing else may go to the car Pi for hours while
        # idle, so the warning would outlive the outage), and at once on the dashboard's Retry.
        asked = CHECK_ZERO_PATH.exists()
        if asked:
            CHECK_ZERO_PATH.unlink(missing_ok=True)
        # While it is down, only that spacing applies, also to an arm/disarm that has not gone through yet
        # (every command carries the armed state anyway), so a dead link is not tried on every loop.
        if asked:
            pass
        elif state.car_note.startswith("zero offline"):
            if now - last < ZERO_RETRY_SECONDS:
                return
        elif armed == self._armed_sent and (not armed or now - last < HEARTBEAT_SECONDS):
            return
        state.last_heartbeat = now  # also after a failure: no retry storm while the link is down
        try:
            tesla.heartbeat()
            self._armed_sent = armed
            self._zero_link(None)
        except CarPiOffline as exc:
            self._zero_link(exc)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            log(f"car Pi heartbeat skipped: {exc}")
        self._deadman_check(now)

    def _deadman_check(self, now: float) -> None:
        """The car Pi reports that its dead-man timer stopped the car while this Pi was out of touch."""
        fired = str(getattr(self.tesla, "deadman_fired", "") or "")
        if not fired:
            return
        self.tesla.deadman_fired = ""
        state = self.state
        log(f"dead-man stop on the car Pi: {fired}")
        self.event("car", f"the car Pi stopped the car on its own, no word from the shed: {fired}", action="deadman")
        notify(self.config, "Dead-man stop", f"The car Pi stopped the car itself because the shed Pi fell silent: {fired}",
               key="deadman", min_gap=0)
        if state.charging:
            state.charging, state.amps, state.last_start_stop = False, 0, now
            state.save()

    def _start_worthy(self) -> bool:
        plant, inverter = self.last_plant, self.config["inverter"]
        if plant is None:
            return False
        other = inverter["shed_other_load_watts"] if plant.load_watts is None else plant.load_watts
        return plant.pv_watts - topoff.inverter_idle(self.config, plant.pv_watts)[0] - other >= float(self.settings.get("start_watts", 650))

    def _car_sized_load(self) -> bool:
        """Is the car outlet drawing (meter), or is the inverter carrying more than the shed alone
        would draw (no meter)? Then the car may be charging."""
        plant = self.last_plant
        tesla = self.config["tesla"]
        car_sized = 4 * tesla["charge_voltage"] * tesla["phases"]
        measured = metered(plant)
        if measured is not None:
            return measured >= car_sized
        if plant is None or plant.load_watts is None:
            return False
        return plant.load_watts - self.config["inverter"]["shed_other_load_watts"] >= car_sized

    # Bonus tier. The shed battery comes first: once it is full and the sun is still up, spare
    # solar may take the car past its normal limit (to bonus_car_limit), with the battery only
    # steadying the car and never below the bonus floor. Every new day puts the car's limit back.

    def update_bonus(self, now: float, plant: Plant | None, settings: dict[str, Any]) -> Decision | None:
        """Arm or end the bonus tier. Returns a limit command to send to the car, if one is due."""
        state = self.state
        today = datetime.fromtimestamp(now).date().isoformat()
        normal, bonus_limit = int(settings["car_limit_normal"]), int(settings["bonus_car_limit"])
        if state.bonus_day != today:
            if state.bonus:
                self._end_bonus(now, "new day", retry=0)
            elif state.car_limit_sent not in (None, normal):
                state.car_limit_wanted = normal  # a reset that never got through yesterday
            state.bonus_day, state.limit_tries = today, 0
            state.save()
        enabled = bool(settings.get("bonus_enabled"))
        if state.bonus:
            why = ""
            if not enabled:
                why = "bonus switched off in Settings"
            elif plant is not None:
                soc, floor = plant.battery_soc, settings["bonus_battery_floor_soc"]
                if soc is not None and soc < floor:
                    why = f"shed battery {soc:.0f}% is below the bonus floor {floor:g}%"
                elif not sun_up(plant, self.config, settings, now):
                    why = "sun is down"
            if not why and state.car_soc is not None and state.car_soc >= bonus_limit:
                why = f"car reached {bonus_limit}%"
            if not why and state.car_note.startswith("disconnected"):
                why = "car unplugged"
            if why:
                self._end_bonus(now, why)
        elif enabled and now >= state.bonus_retry_after and plant is not None:
            why_not = self._bonus_blocker(plant, settings, now)
            if not why_not:
                state.bonus_retry_after = now + BONUS_LIMIT_RETRY_SECONDS  # a failed command is not retried sooner
                state.save()
                amps = state.amps if state.charging else int(settings["min_amps"])
                return Decision("limit", amps, 0, f"shed battery {plant.battery_soc:.0f}% is full and the sun is up: "
                                f"bonus, car {state.car_soc:.0f}% may go to {bonus_limit}%", "bonus", limit=bonus_limit)
        if not state.bonus and state.car_limit_wanted is not None and state.car_limit_wanted != normal:
            # The normal limit was changed in Settings: the car gets the new one now, not tomorrow.
            log(f"normal car limit is now {normal}% (was {state.car_limit_wanted}%)")
            state.car_limit_wanted, state.limit_tries, state.last_limit_try = normal, 0, 0.0
            state.save()
        # A limit change still owed to the car (back to normal after a bonus) goes out when the car
        # looks reachable, with a long pause after a failure and a daily cap: the Pi holds the limit itself.
        wanted = state.car_limit_wanted
        if (wanted is not None and wanted != state.car_limit_sent and state.limit_tries < 6
                and now - state.last_limit_try >= BONUS_LIMIT_RETRY_SECONDS
                and not state.car_note.startswith(("zero offline", "away"))):
            return Decision("limit", 0, 0, f"car limit back to {wanted}%", "limit_reset", limit=wanted)
        return None

    def _bonus_blocker(self, plant: Plant, settings: dict[str, Any], now: float) -> str:
        """Why the bonus may not start right now ('' = it may)."""
        state = self.state
        soc = plant.battery_soc
        if soc is None or soc < settings["bonus_shed_soc"]:
            return "shed battery not full"
        if plant.grid_active:
            return "grid in use"
        if not sun_up(plant, self.config, settings, now):
            return "sun is down"
        if state.car_soc is None or not state.car_note.startswith(("complete", "stopped", "charging")):
            return "car not known to be plugged in"
        if state.car_soc >= settings["bonus_car_limit"]:
            return "car already at the bonus limit"
        if settings.get("excess_only") and float(settings.get("excess_lend_percent") or 0) > 0:
            # Excess sun only with a lending band: weak sun is what the band is for. The question is the payback.
            return lend_blocker(plant, self.config, settings, budget(plant, state, self.config, settings, now)[0], now)
        expected = forecast.expected_watts(now)
        if expected is not None and expected < settings["start_watts"]:
            return f"forecast {expected:.0f} W is below the start level"  # a trial start would only drain the battery
        return ""

    def _arm_bonus(self, now: float, limit: int) -> None:
        state = self.state
        state.bonus, state.bonus_end_reason = True, ""
        state.bonus_day = datetime.fromtimestamp(now).date().isoformat()
        state.car_limit_wanted = state.car_limit_sent = limit
        if not state.charging:
            # The car said "complete" at its old limit; with a higher one it will start on its own
            # or accept our start. Ask it what it is doing on the next loop.
            state.car_ready, state.last_car_refresh = True, 0.0
            state.car_note = f"stopped, bonus, {state.car_soc:.0f}% of {limit}%" if state.car_soc is not None else "stopped, bonus"
        state.save()
        self.history.clear()
        log(f"bonus started: car may charge to {limit}% from spare solar")
        self.event("bonus", f"bonus started: car may charge to {limit}% from spare solar", action="bonus_start")

    def _end_bonus(self, now: float, why: str, retry: float = BONUS_RETRY_SECONDS) -> None:
        state = self.state
        state.bonus, state.bonus_end_reason = False, why
        state.bonus_retry_after = now + retry
        state.car_limit_wanted, state.limit_tries, state.last_limit_try = int(self.settings["car_limit_normal"]), 0, 0.0
        state.save()
        self.history.clear()
        log(f"bonus ended: {why}; car limit goes back to {state.car_limit_wanted}%")
        self.event("bonus", f"bonus ended: {why}; car limit goes back to {state.car_limit_wanted}%", action="bonus_end")

    def _no_contact(self, error: str) -> bool:
        """Does this Bluetooth error mean the car is not here at all? tesla-control answers
        "context deadline exceeded" when no car advertises within its connect timeout, and
        "Couldn't verify success" when the car is here but asleep or still waking."""
        return self.tesla.backend == "ble" and "deadline exceeded" in error and "verify success" not in error

    def car_away(self, now: float, error: str) -> None:
        """No Bluetooth contact: the car has left (or is far out of range). Show that, and stop
        counting on it, until it answers again."""
        state = self.state
        if state.car_note.startswith("away"):
            return
        last = f", last {state.car_soc:.0f}%" + (f" of {state.car_limit}%" if state.car_limit else "") if state.car_soc is not None else ""
        state.car_note = f"away since {datetime.fromtimestamp(now).strftime('%H:%M')}{last}"
        state.car_ready = False
        log(f"car away: no Bluetooth contact ({error[:100]})")
        self.event("car", "car away: no Bluetooth contact", action="away", error=error[:200])
        notify(self.config, "Car away", f"{self.car_name()} is out of Bluetooth range of the car Pi"
               + (" while it was charging from the shed" if state.charging else "") + ".", key="away", min_gap=3600)
        if state.bonus:
            self._end_bonus(now, "car away")
        state.save()

    def _away_session_check(self, now: float) -> None:
        """The car drove off in the middle of a session: it is away and the shed carries no car-sized
        load. After a minute of that the session is over (a car that is only out of Bluetooth range
        but still on the outlet keeps the load up, so it keeps counting as charging)."""
        state = self.state
        if not (state.charging and state.car_note.startswith("away")) or self.last_plant is None or self._car_sized_load():
            state.away_idle_since = 0.0
            return
        state.away_idle_since = state.away_idle_since or now
        if now - state.away_idle_since < 60:
            return
        log("car left while charging: no car-sized load on the shed; session ended")
        self.event("car", "car left while charging (away, no car load on the shed)", action="cleared", reason="car away")
        state.charging, state.amps, state.away_idle_since = False, 0, 0.0
        state.last_start_stop = now
        state.save()

    def car_unplugged(self, now: float) -> None:
        state = self.state
        state.car_ready, state.last_error, state.last_car_refresh = False, "", now
        state.car_note = "disconnected" + (f", {state.car_soc:.0f}% of {state.car_limit}%" if state.car_soc is not None and state.car_limit
                                           else f", {state.car_soc:.0f}%" if state.car_soc is not None else "")
        log("car says its cable is disconnected; waiting for it to be plugged in")
        self.event("car", "car says its cable is disconnected", action="cleared", reason="car disconnected")
        if state.bonus:
            self._end_bonus(now, "car unplugged")
        state.save()

    def _wake_due(self, now: float) -> bool:
        """Wake the car for a state query: hourly, only when the policy would start charging it and
        it is here but not known to be plugged in and charging (or is at its limit)."""
        state = self.state
        if self.tesla.backend != "ble" or now - state.last_wake < 3600 or state.charging:
            return False
        if state.car_note and not state.car_note.startswith(("disconnected", "stopped", "zero ok")):
            return False
        return self._would_start(now)

    def _would_start(self, now: float, car: dict[str, Any] | None = None) -> bool:
        """Would the policy start the car right now if the car were plugged in and ready?
        car: another car's saved fields (state.others) to ask about instead of the car on the plug."""
        state, plant = self.state, self.last_plant
        if plant is None or state.charging:
            return False
        probe = ControllerState(**{k: getattr(state, k) for k in state.PERSIST})
        for k, v in (car or {}).items():
            if k in PER_CAR:
                setattr(probe, k, v)
        if probe.car_soc is not None and probe.car_soc >= car_limit(probe, self.settings):
            return False
        probe.car_ready, probe.charging, probe.amps = True, False, 0
        probe.last_low_stop, probe.low_stops, probe.full_since = state.last_low_stop, state.low_stops, state.full_since
        return decide(plant, probe, self.config, self.settings, deque(), now).tag in {"start", "cooldown"}

    def refresh_car(self, now: float) -> bool:
        """Ask the car what it is doing: every 5 min while it should be charging or the load looks like it
        is, otherwise every 30 min (a Bluetooth query does not wake a sleeping car). With a meter on the car
        outlet a session that stops drawing is asked about within a minute instead. Returns True when a
        safety stop went out in the middle of it, which ends this loop."""
        state = self.state
        interval = CHARGING_REFRESH_SECONDS
        if self.tesla.backend == "ble" and not state.charging and not state.fast and not self._car_sized_load():
            if state.car_note.startswith("complete"):
                # At its limit: an hourly check only, so a car that has left is noticed. The query
                # does not wake a sleeping car; it just fails, which still proves the car is here.
                interval = 3600
            else:
                # Unplugged, stopped or away: every 30 min, but every 5 min while the policy would
                # charge it (sun to use, or the battery in reserve/drain), so a car plugged in at
                # noon is not ignored for half an hour.
                interval = 300 if (self._start_worthy() or self._would_start(now)
                                   or any(self._would_start(now, car) for car in state.others.values())) else 1800
        self._away_session_check(now)
        if state.other_circuit and "car outlet meter" in state.other_circuit and self._car_sized_load():
            # The meter called it another circuit, and now the shed's car outlet carries a car's draw:
            # that verdict was wrong (a reading taken while the car ramped up). Ask the car now.
            log("the car outlet meter now shows a car's draw: the car is on the shed circuit after all")
            self.event("car", "car outlet meter shows the car's draw; back on the shed circuit", action="circuit", circuit="")
            state.other_circuit, interval = "", 0
            state.save()
        measured = metered(self.last_plant)
        if state.charging and not state.fast and measured is not None and measured < METER_LOW_WATTS:
            # The outlet reads nothing although we think the car charges: it stopped on its own (full, app,
            # schedule) or it was unplugged. Ask it now, once a minute of that has passed.
            state.meter_low_since = state.meter_low_since or now
            if now - state.meter_low_since >= 60 and now - state.last_car_refresh >= 90:
                interval = 0
        else:
            state.meter_low_since = 0.0
        wake = False
        if state.fast and not state.car_max_amps and not state.car_note.startswith("away"):
            # A fast charge cannot start until the car says what its plug allows: keep asking, awake.
            interval, wake = min(interval, 30), True
        if CHECK_CAR_PATH.exists():  # "Check car" button on the dashboard: always a real answer, so wake the car
            CHECK_CAR_PATH.unlink(missing_ok=True)
            interval, wake = 0, True
        try:
            self.check_parked_cars(now, force=wake)
            if now - state.last_car_refresh < interval:
                return False
            state.last_car_refresh = now
            try:
                if wake or self._wake_due(now):
                    # A sleeping car does not answer and plugging it in does not wake it, so a car last
                    # seen unplugged would be ignored all night. When the policy would charge it right
                    # now, wake it once an hour and ask.
                    state.last_wake = now
                    self._busy("waking the car (up to a minute)")
                    self.tesla.wake()
                if self.tesla.backend == "ble":
                    self._busy("asking the car what it is doing")
                snap = self.tesla.snapshot()
                sd_notify()
                self._zero_link(None)
            except StopSent:
                raise
            except CarPiOffline as exc:
                self._zero_link(exc)
                return False
            except Exception as exc:
                snap = None
                self._zero_link(None)  # the car Pi answered, even if the car did not
                if self._no_contact(str(exc)):
                    self.car_away(now, str(exc))
                elif not state.car_note.startswith("away"):
                    log(f"car state skipped: {exc}")
            if snap is not None:
                self._apply_snapshot(snap, now)
            self._checkpoint()
            self.probe_other_cars(now, wake)
        except StopSent:
            return True
        finally:
            self._deadman_check(now)
        return False

    def _apply_snapshot(self, snap: dict[str, Any], now: float) -> None:
        """What the car on the plug just said about itself."""
        state = self.state
        if state.car_note.startswith("away"):
            log("car is back in Bluetooth range")
            self.event("car", "car is back in Bluetooth range", action="back")
            # It has been somewhere else: what was known about the plug it was on no longer holds.
            # This reading (just below) says afresh whether it is on the shed circuit.
            state.other_circuit, state.car_max_amps, state.car_volts, state.full_amps_done = "", 0, 0.0, False
        charging_state = snap["charging_state"] or "?"
        state.car_ready = charging_state not in {"Disconnected", "Complete"}
        if state.car_limit_wanted is not None and state.car_limit_wanted != state.car_limit_sent:
            state.limit_tries, state.last_limit_try = 0, 0.0  # the car answers again: send it the limit it is owed
        if snap.get("soc") is not None:
            state.car_soc, state.car_limit, state.car_soc_time = snap["soc"], snap.get("limit"), now
            state.save()
        state.car_note = self._note(charging_state, state.car_soc, state.car_limit)
        self._end_step(snap, now)
        self._check_circuit(charging_state, snap, now)
        if state.other_circuit:
            state.full_amps_done = self._full_amps(self.tesla, snap, state.full_amps_done, self.car_name())
        state.save()
        if state.other_circuit:
            # Nothing of ours goes to a car on another circuit, fast charge included: the shed
            # cannot see or feed it, so there is no charging to manage.
            if state.charging:
                # Not our session: the car draws from another circuit. Forget it without a stop.
                log(f"car is on another circuit ({state.other_circuit}); leaving it alone")
                state.charging, state.amps = False, 0
                state.save()
        elif state.charging and charging_state in {"Disconnected", "Complete", "Stopped"}:
            log(f"car says {charging_state}; clearing our charging state")
            self.event("car", f"car says {charging_state}; our session ended without a stop command",
                       action="cleared", reason=f"car {charging_state.lower()}", amps=state.amps)
            state.charging, state.amps = False, 0
            state.save()
        elif not state.charging and charging_state == "Charging" and not state.released and not PAUSE_PATH.exists():
            # Started from the app or a schedule. Adopt it so policy applies. (Not while paused: a
            # charge started by hand under a pause is exactly what the pause is for.)
            state.charging, state.amps = True, int(snap["amps"] or 0)
            log(f"car is charging at {state.amps} A without us; taking over")
            self.event("car", f"car charging at {state.amps} A on its own; taking over", action="adopt", amps=state.amps)
            state.save()
        elif state.charging and charging_state == "Charging" and snap.get("amps") not in (None, state.amps):
            self.event("car", f"car reports {snap['amps']} A, we set {state.amps} A", action="mismatch", amps=state.amps,
                       car_amps=snap["amps"])
        if snap.get("latitude") is not None:
            state.away = self._distance_note(float(snap["latitude"]), float(snap["longitude"]))
            state.last_location_check = now

    def _check_circuit(self, charging_state: str, snap: dict[str, Any], now: float) -> None:
        """Is the car on the inverter-fed circuit? A car plugged into a house circuit is not ours to
        throttle. The car's own numbers say it first (volts and the plug's pilot amps differ from
        the shed circuit); the inverter says it too: a charging car that the inverter's load does
        not show is drawing from somewhere else."""
        state, tesla = self.state, self.config["tesla"]
        if charging_state == "Disconnected":
            if state.other_circuit:
                self.event("car", "car unplugged from the other circuit", action="circuit", circuit="")
            state.other_circuit, state.car_max_amps, state.car_volts, state.full_amps_done = "", 0, 0.0, False
            state.steps_other, state.step_fails, self.step = "", 0, None
            return
        volts, max_amps = float(snap.get("volts") or 0), int(snap.get("max_amps") or 0)
        actual = float(snap.get("actual_amps") or 0)
        if max_amps:
            state.car_max_amps = max_amps
        if volts:
            state.car_volts = volts
        why = self._circuit_mismatch(snap)
        if why and why.split(",")[0] != state.other_circuit.split(",")[0]:
            if not state.other_circuit:
                log(f"car is on another circuit: {why}")
                self.event("car", f"car is on another circuit: {why}", action="circuit", circuit=why)
            state.other_circuit = why
        elif not why and state.other_circuit and (volts > 50 or (max_amps and "plug allows" in state.other_circuit)):
            # Charging at shed volts, from a plug the shed allows: it is back on the inverter circuit. A flag
            # that came from the plug's amps is also undone by a fresh pilot the shed allows, charging or not.
            log("car is back on the shed circuit")
            self.event("car", "car is back on the shed circuit", action="circuit", circuit="")
            state.other_circuit = ""

    def _plug_mismatch(self, snap: dict[str, Any]) -> str:
        """What the car's own numbers say for certain: charging volts far from the shed's, or a plug
        that allows more amps than the shed circuit, mean it is not on the shed outlet."""
        tesla = self.config["tesla"]
        volts, max_amps = float(snap.get("volts") or 0), int(snap.get("max_amps") or 0)
        shed_volts, circuit = float(tesla["charge_voltage"]), int(tesla["circuit_max_amps"])
        if volts > 50 and abs(volts - shed_volts) > 0.25 * shed_volts:
            return f"{volts:.0f} V, the shed circuit is {shed_volts:.0f} V"
        if max_amps > circuit:
            return f"its plug allows {max_amps} A, the shed circuit {circuit} A"
        return ""

    def _circuit_mismatch(self, snap: dict[str, Any], other_car: bool = False) -> str:
        """What says the car is not on the shed circuit ('' = everything fits the shed). The car's own
        numbers first (its volts and the most amps its plug allows), then the shed panel: the shed is
        a subpanel fed only by the inverter, so a car charging on the shed outlet shows in the inverter's
        load, and one whose draw the load does not show is on some other circuit. other_car: this is
        not the car on the plug, so a session of ours on the shed outlet is taken out of the load first."""
        tesla = self.config["tesla"]
        volts, shed_volts = float(snap.get("volts") or 0), float(tesla["charge_voltage"])
        why = self._plug_mismatch(snap)
        if why:
            return why
        plant, state = self.last_plant, self.state
        car_watts = float(snap.get("actual_amps") or 0) * (volts or shed_volts) * float(tesla["phases"])
        measured = metered(plant)
        if measured is not None and snap.get("charging_state") == "Charging" and car_watts >= 500:
            # A meter on the car circuit settles it: the car's draw is on the car outlet, or it is not.
            outlet = measured
            if other_car and state.charging and not state.other_circuit:
                outlet -= state.amps * shed_volts * float(tesla["phases"])  # our own session is on that outlet
            if outlet < 0.5 * car_watts and not other_car:
                # A car that just started ramps up for a few seconds and the meter is read every 5 s: a reading
                # from before the ramp must not call it another circuit. Give the meter a few fresh readings.
                pause, tries = METER_RECHECK
                for _ in range(tries):
                    time.sleep(pause)
                    fresh, _err = self.reader.read()
                    again = metered(fresh)
                    if again is not None and again >= 0.5 * car_watts:
                        outlet = again
                        break
            if outlet >= 0.5 * car_watts:
                if not other_car and state.steps_other:
                    state.steps_other, state.step_fails = "", 0  # the meter sees the car: the amp-step guess was wrong
                return ""
            why = f"it draws {car_watts:.0f} W but the car outlet meter shows {max(0.0, outlet):.0f} W"
            if other_car or plant.load_watts is None or plant.load_watts - self.config["inverter"]["shed_other_load_watts"] < 0.8 * car_watts:
                return why
            # The inverter carries the car's watts while the meter sees none: that is a CT clamp that is open
            # or on the wrong wire, not a car on a house circuit. Say so, and let the shed load decide below
            # as if there were no meter, so the grid rule stays on the car.
            if time.time() - self.meter_warned >= 3600:
                self.meter_warned = time.time()
                detail = (f"car outlet meter shows {max(0.0, outlet):.0f} W while the car draws {car_watts:.0f} W "
                          f"and the shed load carries {plant.load_watts:.0f} W: check the CT clamp and the meter wiring")
                log(f"{detail}; going by the shed load until then")
                self.event("car", detail, action="meter_check", meter=round(outlet), car_watts=round(car_watts))
                notify(self.config, "Check the CT clamp", detail, key="meter_check", min_gap=3600)
        if not other_car and self.state.steps_other:
            return self.state.steps_other
        if (snap.get("charging_state") == "Charging" and car_watts >= 500 and plant is not None
                and plant.load_watts is not None and plant.age_seconds < 30):
            shed = plant.load_watts
            if other_car and state.charging and not state.other_circuit:
                shed -= state.amps * shed_volts * float(tesla["phases"])
            if shed < 0.5 * car_watts:
                return f"it draws {car_watts:.0f} W but the shed panel carries {max(0.0, shed):.0f} W"
        return ""

    # Amp-step check. A car on the shed outlet draws through the inverter, so when the Pi changes its
    # amps the inverter's load moves by about the same watts. A car on a house outlet with the same
    # volts and plug amps can look like the shed car while another big load runs in the shed; it
    # gives itself away when its amps change and the shed load does not.

    def _log_load(self, plant: Plant | None, now: float) -> None:
        if plant is not None and plant.load_watts is not None:
            self.load_log.append((now, plant.load_watts))
        while self.load_log and now - self.load_log[0][0] > 600:
            self.load_log.popleft()

    def _load_avg(self, start: float, end: float) -> float | None:
        loads = [w for t, w in self.load_log if start <= t <= end]
        return sum(loads) / len(loads) if loads else None

    def _begin_step(self, old_amps: int, amps: int, now: float) -> None:
        """A start or amp change just went to the car: note the shed load before it."""
        state = self.state
        expected = (amps - old_amps) * watts_per_amp(state, self.config)
        before = self._load_avg(now - 30, now)
        if abs(expected) < STEP_MIN_WATTS or before is None or state.other_circuit or state.fast or metered(self.last_plant) is not None:
            self.step = None  # (a meter on the car circuit answers the question directly)
            return
        self.step = {"time": now, "before": before, "expected": expected, "amps": amps}
        state.last_car_refresh = now - 80  # ask the car in about 40 s (every 120 s while charging)

    def _end_step(self, snap: dict[str, Any], now: float) -> None:
        """The car answered: once it says it draws the new amps, did the shed load move with it?"""
        step, state = self.step, self.state
        if step is None or not state.charging:
            return
        if now - step["time"] > 300:
            self.step = None  # too long ago to tell anything
            return
        actual = float(snap.get("actual_amps") or 0)
        if now - step["time"] < 30 or snap.get("charging_state") != "Charging" or abs(actual - step["amps"]) > 1:
            return  # the car is not drawing the new amps yet: wait for its next answer
        after = self._load_avg(now - 20, now + 1)
        if after is None:
            return
        self.step = None
        seen, expected = after - step["before"], step["expected"]
        share = seen / expected
        if share >= STEP_PASS:
            state.step_fails = 0
            return
        if share > STEP_FAIL:
            return  # something else in the shed switched at the same time: no verdict
        state.step_fails += 1
        log(f"amp check: the car went to {step['amps']} A but the shed load moved {seen:+.0f} W, not {expected:+.0f} W "
            f"({state.step_fails} of {STEP_FAILS_TO_DECIDE})")
        self.event("car", f"amp check failed: shed load moved {seen:+.0f} W for {expected:+.0f} W", action="step_check",
                   seen=round(seen), expected=round(expected), fails=state.step_fails)
        if state.step_fails >= STEP_FAILS_TO_DECIDE:
            state.steps_other = f"the shed load did not follow its amp changes ({seen:+.0f} W for {expected:+.0f} W)"
        state.save()

    def _distance_note(self, lat: float, lon: float) -> str:
        site = self.config["site"]
        distance = haversine_m(lat, lon, site["latitude"], site["longitude"])
        radius = float(self.config["control"].get("shed_radius_meters", 150))
        return f"car is {distance:.0f} m from the shed" if distance > radius else ""

    def away(self, now: float) -> str:
        if not self.config["control"].get("only_at_shed", True) or not self.tesla.cloud:
            return ""  # dry_run cannot see the car; ble only reaches a car that is here
        if self.tesla.backend == "tesla_owner" and now - self.state.last_location_check >= 300:
            self.state.last_location_check = now
            try:
                spot = self.tesla.location()
                self.state.away = self._distance_note(*spot) if spot else ""
            except Exception as exc:
                log(f"location check skipped: {exc}")
        return self.state.away

    def command(self, decision: Decision, now: float) -> str:
        state = self.state
        retry = self.config["safety"]["command_retry_seconds"]
        if state.last_error and not decision.urgent and now - state.last_command_try < retry:
            return f"waiting to retry after: {state.last_error}"  # a safety stop or a button never waits
        if decision.action != "stop" and self.away(now):
            return f"not commanding: {state.away}"
        state.last_command_try = now
        label = f"limit {decision.limit}%" if decision.action == "limit" else f"{decision.action} {decision.amps} A"
        try:
            result = self.tesla.apply(decision)
        except StopSent:
            return "not sent: a safety stop went out first"  # the wake inside this command ran the grid rule
        except Exception as exc:
            state.last_error, state.last_error_link = str(exc)[:300], isinstance(exc, CarPiOffline)
            if state.last_error_link:
                self._zero_link(exc)  # the link is down; the car was never asked
            if decision.action == "limit":
                state.last_limit_try, state.limit_tries = now, state.limit_tries + 1
                state.save()
            self.event("command", f"{label} FAILED: {state.last_error}",
                       action=decision.action, amps=decision.amps, reason=decision.reason, ok=False, error=state.last_error)
            if self._no_contact(state.last_error):
                self.car_away(now, state.last_error)
            elif "execute command: disconnected" in state.last_error and not state.charging:
                # The car answered: its cable is out. Stop asking every 30 s; the car checks
                # (every 5 min while the policy would charge it) notice when it is plugged back in.
                self.car_unplugged(now)
            elif state.bonus and decision.action == "start":
                # A bonus trial start needs no visible sun, so a car that does not answer would be
                # tried every 30 s all afternoon. Give up for a while and ask the car what it is doing.
                self._end_bonus(now, f"car did not answer the start ({state.last_error[:80]})")
                state.last_car_refresh = 0.0
            return f"COMMAND FAILED: {state.last_error}"
        state.last_error, state.last_error_link = "", False
        self._zero_link(None)
        self.event("command", f"{label}: {decision.reason}",
                   action=decision.action, amps=decision.amps, reason=decision.reason, tag=decision.tag, ok=True, result=result[:200])
        if decision.action == "limit":
            state.car_limit_sent = state.car_limit = decision.limit
            state.last_limit_try, state.limit_tries = now, 0
            if decision.amps and state.charging:
                state.amps = decision.amps
            if decision.tag == "bonus":
                self._arm_bonus(now, int(decision.limit or 0))
            state.last_car_refresh = 0.0  # the car is awake now: ask it what it is doing
            state.save()
            return result
        if decision.action in {"start", "set"}:
            self._begin_step(state.amps if state.charging else 0, decision.amps, now)
        if decision.action == "start":
            state.charging, state.amps = True, decision.amps
            state.last_start_stop = state.last_amp_change = now
        elif decision.action == "stop":
            state.charging, state.amps = False, 0
            state.last_start_stop = now
            if state.bonus:
                state.last_car_refresh = 0.0  # a stop in the bonus tier usually means the car left or quit: ask it
        elif decision.action == "set":
            if decision.amps < state.amps:
                state.last_amp_down = now
            state.amps, state.last_amp_change = decision.amps, now
        state.save()
        return result

    def release(self, reason: str) -> str:
        """Paused or the car left. Send one stop if we started the session."""
        state = self.state
        if state.released or not state.charging:
            result = "no command sent"
        elif state.away:
            result = "car is away, no command sent"  # never stop a session somewhere else
        else:
            result = self.command(Decision("stop", 0, 0, reason, "pause", urgent=True), time.time())
            if state.charging:
                return result  # stop failed; try again next loop
        state.charging, state.amps, state.released = False, 0, True
        state.save()
        return result

    def _safety_first(self, now: float) -> bool:
        """The grid rule before anything slow. Asking the car over Bluetooth can take minutes (a wake,
        retries, a second car), so the inverter's numbers are read and the hard stop sent first; a
        stop never waits behind a car query. True when a stop went out this loop."""
        config, settings, state = self.config, self.settings, self.state
        plant, error = self.reader.read()
        self.last_plant = plant
        self._loop_read = (plant, error)
        self._log_load(plant, now)
        if not state.charging or state.other_circuit or state.away or (state.fast and not state.fast_floor):
            return False  # nothing of ours to stop (the classic fast charge may use the grid by design)
        if plant is None:
            if now - self.started < float(config["safety"]["max_data_age_seconds"]) + 10:
                return False  # just started: the reader gets a moment, as in run_once
            decision = Decision("stop", 0, 0, f"no fresh inverter data, stopping blind ({error})", "no_data", urgent=True)
        else:
            hard = hard_stop_reason(plant, config)
            if not hard:
                return False
            decision = Decision("stop", 0, 0, f"HARD STOP: {hard}", "hard", urgent=True)
        if state.fast:
            FAST_PATH.unlink(missing_ok=True)
            state.fast = False
            state.save()
            log(f"fast charge ended: {decision.reason}")
            self.event("service", f"fast charge ended: {decision.reason}", floor=state.fast_floor)
        result = self.command(decision, now)
        self._report(plant, decision, settings, result, "", now)
        return True

    def _busy(self, text: str) -> None:
        """Say in status.json what the loop is doing before a slow car query, so the dashboard does not
        read 'charger not running' meanwhile; _report clears it. Also feeds the systemd watchdog."""
        status = load_json(STATUS_PATH, {}) or {}
        status.update(time_epoch=time.time(), busy=text)
        try:
            write_json_atomic(STATUS_PATH, status)
        except OSError:
            pass
        sd_notify()

    def run_once(self) -> None:
        self.config = config = load_config()
        self.settings = settings = load_settings(config)
        self.reader.max_age = float(config["safety"]["max_data_age_seconds"])
        self.cars = cars(config)
        self._pick_car()
        if self._tesla_key(config) != self.tesla_key or self.tesla.vin != self.state.car_vin:
            changed = self._tesla_key(config) != self.tesla_key
            self.tesla, self.tesla_key = self._new_tesla(self.state.car_vin), self._tesla_key(config)
            self.state.last_error = ""
            if changed:
                log(f"car connection settings changed; backend is now {self.tesla.backend}")
                self.event("service", f"car connection settings changed; backend is now {self.tesla.backend}")
        now = time.time()
        state = self.state
        # Excess sun only: the policy below runs on stricter numbers. self.settings stays as saved.
        settings = policy_settings(settings, state, config)
        excess = bool(settings.get("excess_only"))
        if self.excess is not None and excess != self.excess:
            log(f"excess sun only switched {'on: only the surplus goes to the car' if excess else 'off: battery policy ' + settings['battery_mode']}")
            self.history.clear()  # the smoothing window holds surplus figures of the other policy
        self.excess = excess

        if self._safety_first(now):
            return
        self._heartbeat(now)
        if self.refresh_car(now):
            return  # a safety stop went out while the car was being asked
        if self.fast_charge(now):
            return
        paused = ""
        if PAUSE_PATH.exists():
            until = pause_until()
            if until and now >= until:
                PAUSE_PATH.unlink(missing_ok=True)
                log("pause expired; solar charging resumes")
                self.event("service", "pause expired, resuming")
            else:
                paused = f"paused until {datetime.fromtimestamp(until).strftime('%H:%M')}" if until else "paused until resumed"
        if paused:
            pass
        elif state.away:
            paused = self.away(now)  # tessie refreshes above; owner rechecks every 5 min
        if paused:
            result = self.release(paused)
            self._report(None, Decision("paused", 0, 0, paused, "paused"), settings, result, paused, now)
            return

        if state.released:
            state.released = False
            state.save()
        plant, error = self._loop_read  # read at the top of this loop by _safety_first
        if time.time() - now > 2:  # the car query took a while: decide on fresh numbers
            plant, error = self.reader.read()
            self.last_plant = plant
        if state.other_circuit:
            # Plugged into a house circuit: no solar to manage, so no amps, starts or stops from us.
            why = f"car is on another circuit ({state.other_circuit}); leaving it alone"
            self._report(plant, Decision("hold", 0, 0, why, "other"), settings, "", "", now)
            return
        limit_change = self.update_bonus(now, plant, settings)
        if limit_change is not None:
            result = self.command(limit_change, now)
            self._report(plant, limit_change, settings, result, "", now)
            return
        if plant is None and state.charging and now - self.started < float(config["safety"]["max_data_age_seconds"]) + 10:
            # Just started (reboot, update): give the reader a moment before a blind stop.
            decision = Decision("hold", state.amps, 0, "starting up, waiting for the first inverter reading", "starting")
        else:
            decision = decide(plant, state, config, settings, self.history, now)
        if decision.action == "hold":
            result = ""
        else:
            result = self.command(decision, now)
        if plant is None:
            decision.reason += f" ({error})"
        self._report(plant, decision, settings, result, "", now)

    def _end_fast(self, why: str) -> None:
        state = self.state
        FAST_PATH.unlink(missing_ok=True)
        state.fast = False
        state.charging, state.amps = False, 0
        state.save()
        log(f"fast charge ended: {why}")
        self.event("service", f"fast charge ended: {why}")

    def fast_charge(self, now: float) -> bool:
        """Dashboard fast charge: as many amps as the plug allows, grid or not, until the car is
        full or unplugged or it is turned off. True when it decided this loop."""
        state, settings = self.state, self.settings
        if not FAST_PATH.exists():
            if state.fast:
                state.fast = False
                state.save()
                log("fast charge turned off")
                self.event("service", "fast charge turned off", charging=state.charging)
                if state.charging and not state.other_circuit:
                    # Back to solar rules: one stop, the policy starts the car again if the sun allows.
                    self.command(Decision("stop", 0, 0, "fast charge turned off", "fast", urgent=True), now)
            return False
        try:
            started = FAST_PATH.stat().st_mtime
        except OSError:
            return False
        floor = fast_floor_soc()
        if not state.fast or floor != state.fast_floor:
            state.fast, state.released, state.fast_floor = True, False, floor
            state.save()
            log("fast charge on: as fast as the plug allows, " + (f"until the shed battery is down to {floor}%" if floor
                                                                   else "from the grid if needed, until full or unplugged"))
        plant, _ = self.reader.read()
        self.last_plant = plant
        if floor:
            # Fast from the shed only: the no-grid rule and the hard floor hold, and the charge ends at the SOC
            # chosen on the dashboard. One urgent stop, then the solar rules are back.
            if plant is None:
                why = "no inverter data"
            else:
                hard = hard_stop_reason(plant, self.config)
                soc = plant.battery_soc
                why = (f"HARD STOP: {hard}" if hard
                       else f"shed battery down to {soc:.0f}%, the floor chosen was {floor}%" if soc is not None and soc <= floor else "")
            if why:
                FAST_PATH.unlink(missing_ok=True)
                state.fast = False
                state.save()
                log(f"fast charge ended: {why}")
                self.event("service", f"fast charge ended: {why}", floor=floor, charging=state.charging)
                decision = Decision("stop", 0, 0, f"fast charge ended: {why}", "fast", urgent=True)
                result = self.command(decision, now) if state.charging and not state.other_circuit else ""
                self._report(plant, decision, settings, result, "", now)
                return True
        # Only an answer from the car after the button counts: an old "disconnected" must not end it.
        fresh = state.car_soc_time > started
        note = state.car_note
        if fresh and note.startswith(("disconnected", "complete")):
            FAST_PATH.unlink(missing_ok=True)
            state.fast = False
            state.charging, state.amps = False, 0
            state.save()
            why = "car unplugged" if note.startswith("disconnected") else "car is full"
            log(f"fast charge ended: {why}")
            self.event("service", f"fast charge ended: {why}")
            return False
        if state.other_circuit and fresh:
            # Fast charge is for the shed outlet. A car on a house circuit already charges as fast as
            # its plug allows and is left alone: no starts, stops or amps from here. Only a reading taken
            # after the button counts: the car may just have been plugged in at the shed (2026-11-27).
            self._end_fast(f"car is on another circuit ({state.other_circuit}); leaving it alone")
            return False
        result = ""
        if state.away:
            decision = Decision("hold", 0, 0, f"fast charge: {state.away}", "fast")
        elif not state.car_max_amps or state.other_circuit:
            if now - started > 600:
                self._end_fast("the car did not say what its plug allows within 10 minutes (asleep or out of Bluetooth range)")
                return False
            decision = Decision("hold", state.amps, 0, "fast charge: waiting for the car to answer", "fast")
        elif not state.charging or state.amps != min(state.car_max_amps, int(settings["max_amps"])):
            # Never more than the shed's max amps, whatever pilot the car last reported.
            amps = min(state.car_max_amps, int(settings["max_amps"]))
            where = f"plug allows {amps} A" + (f" at {state.car_volts:.0f} V" if state.car_volts else "")
            where += f", until the shed battery is down to {floor}%" if floor else ", from the grid if needed, until full"
            decision = Decision("start", amps, 0, f"fast charge: {where}", "fast", urgent=True)
            result = self.command(decision, now)
        else:
            decision = Decision("hold", state.amps, 0, f"fast charge at {state.amps} A", "fast")
        self._report(plant, decision, settings, result, "", now)
        return True

    NOTABLE = {"hard", "no_data", "paused", "car", "limit", "fast", "other"}  # situations worth a history event when they begin or end

    def event(self, kind: str, detail: str, **data: Any) -> None:
        """A history event with the plant and car numbers of the moment attached."""
        plant, state = self.last_plant, self.state
        data.update(
            pv=round(plant.pv_watts) if plant else None, soc=plant.battery_soc if plant else None,
            load=round(plant.load_watts) if plant and plant.load_watts is not None else None,
            car_meter=None if metered(plant) is None else round(metered(plant)),
            car_soc=state.car_soc, car_limit=state.car_limit,
            battery_mode="bonus" if state.bonus else mode_name(self.settings),
        )
        if len(self.cars) > 1:
            data.setdefault("car", self.car_name())
        history.event("charger", kind, detail, data)

    def _report(
        self, plant: Plant | None, decision: Decision, settings: dict[str, Any], result: str, paused: str, now: float
    ) -> None:
        state = self.state
        settings = policy_settings(settings, state, self.config)  # the start and keep watts shown are the ones in force
        # Log every command, every change of situation, and a heartbeat.
        if decision.action not in {"hold", "paused"} or decision.tag != self.last_tag or now - self.last_log >= 300 or result:
            pv = f"pv={plant.pv_watts:5.0f}W soc={plant.battery_soc}" if plant else "pv=?"
            log(f"{decision.action:6} {decision.amps:2}A  {pv}  {decision.reason}  {result}".rstrip())
            if decision.action == "stop" and decision.tag in {"hard", "no_data"}:
                notify(self.config, "Shed solar: car stopped", f"{decision.reason}. {result}".strip()[:400], key="safety_stop")
            if decision.tag != self.last_tag and (decision.tag in self.NOTABLE or self.last_tag in self.NOTABLE):
                self.event("situation", decision.reason, tag=decision.tag, was=self.last_tag, action=decision.action, amps=decision.amps)
            if decision.tag != self.last_tag:
                self.tag_since = now
            self.last_tag, self.last_log = decision.tag, now
        write_json_atomic(
            STATUS_PATH,
            {
                "time": datetime.now().isoformat(timespec="seconds"),
                "time_epoch": now,
                "paused": bool(paused),
                "pause_reason": paused,
                "pause_until": pause_until() if paused else 0,
                "since": self.tag_since,
                "start_watts": settings["start_watts"],
                "keep_watts": settings["keep_watts"],
                "battery_mode": mode_name(settings),
                "excess_only": bool(settings.get("excess_only")),
                "excess_lend_percent": settings.get("excess_lend_percent", 0) if settings.get("excess_only") else 0,
                "backend": self.tesla.backend,
                "source": plant.source if plant else "",
                "data_age_seconds": round(plant.age_seconds, 1) if plant else None,
                "inverter_mode": plant.inverter_mode if plant else None,
                "pv_watts": round(plant.pv_watts, 1) if plant else None,
                "battery_soc": plant.battery_soc if plant else None,
                "surplus_watts": round(decision.surplus_watts, 1),
                "action": decision.action,
                "tag": decision.tag,
                "policy_ok": decision.policy_ok,
                "amps": state.amps,
                "charging": state.charging,
                # Draw on the inverter-fed circuit only: a car on a house circuit is not shed load.
                # Measured by the car-circuit meter when there is one, else amps x volts.
                "car_watts": (round(metered(plant)) if metered(plant) is not None
                              else round(state.amps * watts_per_amp(state, self.config)))
                if state.charging and not state.other_circuit else 0,
                "car_meter_watts": None if metered(plant) is None else round(metered(plant)),
                "fast": state.fast,
                "fast_floor": state.fast_floor if state.fast else 0,
                "other_circuit": state.other_circuit,
                "car_max_amps": state.car_max_amps,
                "car_volts": state.car_volts,
                "reason": decision.reason,
                "tesla_result": result,
                "last_error": state.last_error,
                "car": state.car_note,
                "car_soc": state.car_soc,
                "car_limit": state.car_limit,
                "car_soc_time": state.car_soc_time,
                "bonus": state.bonus,
                "bonus_enabled": bool(settings.get("bonus_enabled")),
                "bonus_end_reason": state.bonus_end_reason,
                "bonus_retry_after": state.bonus_retry_after,
                "car_limit_held": car_limit(state, settings),
                "car_limit_wanted": state.car_limit_wanted,
                "car_limit_sent": state.car_limit_sent,
                "car_name": self.car_name(),
                "cars": self._cars_status(),
                "battery_watts": None if plant is None or plant.battery_watts is None else round(plant.battery_watts),
            },
        )

    def _cars_status(self) -> list[dict[str, Any]]:
        """Every car, the one on the plug first: the Live tab draws it at the outlet, the rest parked."""
        state, out = self.state, []
        for car in sorted(self.cars, key=lambda c: c["vin"] != state.car_vin):
            known = {k: getattr(state, k) for k in PER_CAR} if car["vin"] == state.car_vin else state.others.get(car["vin"], {})
            out.append({"name": car["name"], "paint": car["paint"], "active": car["vin"] == state.car_vin,
                        "car": known.get("car_note") or "", "car_soc": known.get("car_soc"),
                        "car_limit": known.get("car_limit"), "car_soc_time": known.get("car_soc_time")})
        return out

    def shutdown(self) -> None:
        """Service stopping: no controller means no solar session."""
        self.event("service", "charger stopping", charging=self.state.charging)
        try:
            planned = time.time() - RESTART_MARK_PATH.stat().st_mtime < 120
        except OSError:
            planned = False
        RESTART_MARK_PATH.unlink(missing_ok=True)  # a stale marker must not excuse a later, unplanned stop
        if planned:
            if self.state.charging:
                log("restart requested from the dashboard or an update: the car keeps charging, the new charger takes over")
            return
        if self.state.charging and self.tesla.live and not self.state.away:
            log("service stopping; stopping the car")
            result = self.command(Decision("stop", 0, 0, "service stopping", "exit", urgent=True), time.time())
            log(result)
            notify(self.config, "Shed solar: charger stopped", f"The charger service stopped mid-session; stop sent to the car: {result}"[:400],
                   key="charger_stop")


def wait_for_loop(seconds: float, step: float = 0.5) -> bool:
    """Sleep until the next loop, or sooner when a dashboard button leaves a marker file. True = woken early."""
    before = markers_signature()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        time.sleep(min(step, max(0.0, deadline - time.monotonic())))
        if markers_signature() != before:
            return True
    return False


def set_paused(paused: bool) -> None:
    if paused:
        PAUSE_PATH.write_text(
            "Paused. The charger will not command the car. "
            "Remove this file, or run python3 charger.py --enable, to resume.\n",
            encoding="utf-8",
        )
        print("Paused. Within 10 seconds the Pi stops commanding the car.")
        print("Wait until status says paused, then start the faster charge.")
        return
    PAUSE_PATH.unlink(missing_ok=True)
    print("Enabled. Solar charging resumes on the next loop if the car is at the shed.")


def main() -> None:
    if "--disable" in sys.argv:
        set_paused(True)
        return
    if "--enable" in sys.argv:
        set_paused(False)
        return
    if "--report" in sys.argv:
        write_weekly_report()
        print(REPORT_PATH.read_text(encoding="utf-8"))
        return

    config = load_config()
    controller = Controller(config)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    batteries = config["batteries"]
    bank_kwh = batteries["count"] * batteries["amp_hours_each"] * batteries["nominal_volts"] / 1000
    log(
        f"Solar Tesla charger online. Array {array_watts(config)['total']:.0f} W DC, "
        f"bank {bank_kwh:.1f} kWh, backend {controller.tesla.backend}, charging {controller.state.charging}."
    )
    once = "--once" in sys.argv
    history.event("charger", "snapshot", f"charger online, backend {controller.tesla.backend}, charging {controller.state.charging}",
                  history.config_snapshot(config, controller.settings))
    try:
        while True:
            try:
                controller.run_once()
            except Exception as exc:
                log(f"loop error: {exc!r}")
            sd_notify()  # systemd restarts us if this stops arriving
            if once:
                return
            # run_once reloads config.json, so the interval follows the file too. A dashboard button
            # (pause, fast charge, check car, retry the car Pi) ends the wait early, so it acts within a second.
            wait_for_loop(float(controller.config["safety"].get("loop_seconds", 10)))
    finally:
        if not once:
            controller.shutdown()


if __name__ == "__main__":
    main()
