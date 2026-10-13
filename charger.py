#!/usr/bin/env python3
"""Solar-only Tesla charge controller for a small shed array.

Sized for the reference build:
  4 x 590 W south-facing panels (2360 W DC)
  Sungold 10 kW 48 V inverter, grid connected on its AC input
  2 x Eco-Worthy 48 V 100 Ah LiFePO4 batteries
  a Tesla on a 120 V mobile connector fed by the inverter's AC output

The car is the controllable load. This loop raises or lowers charging amps
so the car draw stays inside what the sun (and, by policy, the battery) can
cover, and it stops the car whenever the inverter is using the grid, the
battery reaches its floor, or the inverter data goes stale.

Every input is local: sungold_monitor.py on this Pi writes live_watts.json
to tmpfs, or Solar Assistant publishes MQTT on the LAN. The only internet
call is a cloud Tesla backend (Tessie or Tesla). The ble backend replaces
that with Bluetooth from this Pi or from a Pi Zero next to the car.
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
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import history
from common import (
    CHECK_CAR_PATH,
    CONTROLLER_STATE_PATH,
    HERE,
    LOG_PATH,
    PAUSE_PATH,
    RESTART_MARK_PATH,
    pause_until,
    REPORT_PATH,
    RUN_DIR,
    STATUS_PATH,
    array_watts,
    load_config,
    load_json,
    load_settings,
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


@dataclass
class Decision:
    action: str  # start | set | stop | hold
    amps: int
    surplus_watts: float
    reason: str
    tag: str  # short, stable label used to decide when to log a hold
    urgent: bool = False  # safety stop that ignores the start/stop cooldown
    policy_ok: bool = True  # battery policy allowed the battery to assist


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
    car_ready: bool = True
    car_note: str = ""
    away: str = ""
    last_location_check: float = 0.0
    last_car_refresh: float = 0.0
    car_soc: float | None = None
    car_limit: int | None = None
    car_soc_time: float = 0.0  # when car_soc was last read from the car

    # car_ready/car_note too: a restart must not forget that the car said "complete"
    # and start sending commands to a full, sleeping car.
    PERSIST = ("charging", "amps", "last_start_stop", "last_amp_change", "released",
               "car_soc", "car_limit", "car_soc_time", "car_ready", "car_note")

    @classmethod
    def load(cls) -> ControllerState:
        saved = load_json(CONTROLLER_STATE_PATH, {}) or {}
        return cls(**{k: saved[k] for k in cls.PERSIST if k in saved})

    def save(self) -> None:
        write_json_atomic(CONTROLLER_STATE_PATH, {k: getattr(self, k) for k in self.PERSIST})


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


class Tesla:
    def __init__(self, config: dict[str, Any]) -> None:
        self.api = config["tesla_api"]
        self.backend = self.api["backend"]
        self.vin = config["tesla"]["vin"]
        self._vehicle_id: int | None = None

    @property
    def live(self) -> bool:
        return self.backend != "dry_run"

    @property
    def cloud(self) -> bool:
        return self.backend in {"tessie", "tesla_owner"}

    def apply(self, decision: Decision) -> str:
        if self.backend == "dry_run":
            return f"dry-run {decision.action} {decision.amps}A"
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
        if decision.action in {"start", "set"}:
            self._tessie_get("command/set_charging_amps", amps=decision.amps, wait_for_completion="true")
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
        if decision.action in {"start", "set"}:
            requests.post(
                f"{base}/set_charging_amps", headers=headers, json={"charging_amps": decision.amps}, timeout=CLOUD_TIMEOUT
            ).raise_for_status()
        command = {"start": "charge_start", "stop": "charge_stop"}.get(decision.action)
        if command:
            requests.post(f"{base}/{command}", headers=headers, json={}, timeout=CLOUD_TIMEOUT).raise_for_status()
        return f"owner-api {decision.action} {decision.amps}A ok"

    # Bluetooth: Tesla's own tesla-control, on this Pi or over SSH on a Pi Zero
    # parked near the car. No internet, and it works when the internet is down.

    def _ble_argv(self, *args: str) -> list[str]:
        ble = self.api.get("ble", {})
        if not ble.get("key_file") or self.vin.startswith("YOUR"):
            raise RuntimeError("Set tesla_api.ble.key_file and tesla.vin in config.json")
        argv = [ble.get("command", "tesla-control"), "-ble", "-vin", self.vin, "-key-file", ble["key_file"], *args]
        if ble.get("ssh_host"):
            argv = ["ssh", *ssh_options(), ssh_target(ble["ssh_host"]), shlex.join(argv)]
        return argv

    def _ble(self, decision: Decision) -> str:
        ble = self.api.get("ble", {})
        steps = {
            "start": [["charging-set-amps", str(decision.amps)], ["charging-start"]],
            "set": [["charging-set-amps", str(decision.amps)]],
            "stop": [["charging-stop"]],
        }[decision.action]
        for step in steps:
            proc = subprocess.run(self._ble_argv(*step), capture_output=True, text=True, timeout=BLE_TIMEOUT)
            if proc.returncode != 0:
                out = (proc.stderr or proc.stdout).strip()
                # Starting a car that is already charging is not a failure.
                if any(word in out for word in ("already", "is_charging", "not_charging")):
                    continue
                raise RuntimeError(f"tesla-control {step[0]}: {out[-200:]}")
        where = ble.get("ssh_host") or "this Pi"
        return f"ble via {where} {decision.action} {decision.amps}A ok"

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
        proc = subprocess.run(self._ble_argv("state", "charge"), capture_output=True, text=True, timeout=BLE_TIMEOUT)
        if proc.returncode != 0:
            raise RuntimeError(f"tesla-control state: {(proc.stderr or proc.stdout).strip()[-200:]}")
        charge = json.loads(proc.stdout).get("chargeState") or {}
        states = charge.get("chargingState") or {}
        # The protobuf JSON spells the state as {"Charging": {}}.
        charging_state = next(iter(states), None) if isinstance(states, dict) else str(states)
        return {
            "charging_state": charging_state,
            "amps": charge.get("chargerActualCurrent") or charge.get("chargeCurrentRequest") or 0,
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


def budget(
    plant: Plant, state: ControllerState, config: dict[str, Any], settings: dict[str, Any]
) -> tuple[float, float, bool, str]:
    """PV surplus for the car, how much the battery may add by policy, whether policy allowed it, and why."""
    inverter = config["inverter"]
    watts_per_amp = config["tesla"]["charge_voltage"] * config["tesla"]["phases"]
    if plant.load_watts is None:
        other = inverter["shed_other_load_watts"]
    else:
        # The inverter's AC load includes the car, so take the car back out.
        car = state.amps * watts_per_amp if state.charging else 0
        other = max(0.0, plant.load_watts - car)
    pv_surplus = plant.pv_watts - inverter["idle_watts"] - other
    reason = f"pv {plant.pv_watts:.0f} - idle {inverter['idle_watts']:.0f} - other {other:.0f}"

    mode = settings["battery_mode"]
    soc, volts = plant.battery_soc, plant.battery_volts
    if soc is None and volts is None:
        return pv_surplus, 0.0, False, reason + ", no battery reading, PV only"
    if mode == "drain":
        ok, why = True, "above hard floor"
    elif soc is not None:
        ok = soc >= settings["battery_min_soc"]
        why = f"SOC {soc:.0f}% {'>=' if ok else '<'} {settings['battery_min_soc']}%"
    else:
        ok = volts >= settings["battery_min_volts"]
        why = f"{volts:.1f} V {'>=' if ok else '<'} {settings['battery_min_volts']} V"
    if ok and mode == "sun_only" and plant.pv_watts < settings["sun_min_watts"]:
        ok, why = False, f"sun is down (pv < {settings['sun_min_watts']} W)"
    assist = float(settings["battery_assist_watts"]) if ok else 0.0
    return pv_surplus, assist, ok, reason + f", battery {mode}: {why}, assist {assist:.0f} W"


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

    hard = hard_stop_reason(plant, config)
    if hard:
        history.clear()
        if state.charging:
            return Decision("stop", 0, 0, f"HARD STOP: {hard}", "hard", urgent=True)
        return Decision("hold", 0, 0, f"holding off: {hard}", "hard")

    if not state.car_ready and not state.charging:
        return Decision("hold", 0, 0, f"car {state.car_note}", "car")

    tesla = config["tesla"]
    watts_per_amp = tesla["charge_voltage"] * tesla["phases"]
    min_amps, max_amps = int(settings["min_amps"]), int(settings["max_amps"])

    pv_surplus, assist, ok, reason = budget(plant, state, config, settings)
    available = pv_surplus + assist
    # In sun_only the amps follow the sun; the battery only keeps a session alive.
    basis = pv_surplus if settings["battery_mode"] == "sun_only" else available

    # Upward moves use the worst reading of the last smooth_seconds, so one
    # bright minute between clouds does not start the car or raise amps.
    history.append((now, basis))
    while history and now - history[0][0] > settings["smooth_seconds"]:
        history.popleft()
    steady = min(b for _, b in history)

    def amps_for(watts: float) -> int:
        return max(0, min(max_amps, math.floor(watts / watts_per_amp))) if watts > 0 else 0

    cooled = now - state.last_start_stop >= settings["start_stop_cooldown_seconds"]
    amp_cooled = now - state.last_amp_change >= settings["amp_step_cooldown_seconds"]
    decision = _decide_amps(state, settings, basis, steady, available, amps_for, cooled, amp_cooled, min_amps, reason)
    decision.policy_ok = ok
    return decision


def _decide_amps(
    state: ControllerState, settings: dict[str, Any], basis: float, steady: float, available: float,
    amps_for: Callable[[float], int], cooled: bool, amp_cooled: bool, min_amps: int, reason: str,
) -> Decision:
    if not state.charging:
        target = amps_for(steady)
        if steady >= settings["start_watts"] and target >= min_amps:
            if cooled:
                return Decision("start", target, basis, reason + f" | start at {target} A", "start")
            return Decision("hold", 0, basis, reason + " | ready, start/stop cooldown", "cooldown")
        return Decision("hold", 0, basis, reason + " | not enough sun to start", "low")

    if available < settings["keep_watts"]:
        if cooled:
            return Decision("stop", 0, available, reason + " | below keep threshold", "stop")
        return Decision("hold", state.amps, available, reason + " | would stop, cooldown", "cooldown")

    target = max(min_amps, amps_for(basis))
    if target > state.amps:
        target = max(state.amps, min(target, amps_for(steady)))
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
        self.tesla = Tesla(config)
        self.tesla_key = self._tesla_key(config)
        self.state = ControllerState.load()
        self.history: deque[tuple[float, float]] = deque()
        self.last_plant: Plant | None = None
        self.last_tag = ""
        self.last_log = 0.0
        self.tag_since = time.time()  # when the current situation began, for "since HH:MM" on the dashboard
        self.started = time.time()
        self.settings: dict[str, Any] = load_settings(config)

    @staticmethod
    def _tesla_key(config: dict[str, Any]) -> str:
        return json.dumps([config["tesla"], config["tesla_api"]], sort_keys=True)

    def check_zero(self) -> None:
        """ble backend: is the Pi Zero answering SSH? Shown on the Live tab as the car note."""
        state = self.state
        ble = self.config["tesla_api"].get("ble", {})
        if not ble.get("ssh_host"):
            return
        try:
            proc = subprocess.run(["ssh", *ssh_options(), ssh_target(ble["ssh_host"]), "true"], capture_output=True, text=True, timeout=20)
            note = "zero ok" if proc.returncode == 0 else f"zero offline: {(proc.stderr.strip().splitlines() or ['ssh failed'])[-1][:120]}"
        except (OSError, subprocess.SubprocessError) as exc:
            note = f"zero offline: {exc}"[:150]
        if state.car_note and note != state.car_note and (note == "zero ok") != (state.car_note.startswith("zero ok")):
            log(f"pi zero link: {note}")
            self.event("car", f"pi zero link: {note}", action="zero")
        state.car_note = note

    def _start_worthy(self) -> bool:
        plant, inverter = self.last_plant, self.config["inverter"]
        if plant is None:
            return False
        other = inverter["shed_other_load_watts"] if plant.load_watts is None else plant.load_watts
        return plant.pv_watts - inverter["idle_watts"] - other >= float(self.settings.get("start_watts", 650))

    def _car_sized_load(self) -> bool:
        """Is the inverter carrying more than the shed alone would draw? Then the car may be charging."""
        plant = self.last_plant
        if plant is None or plant.load_watts is None:
            return False
        tesla = self.config["tesla"]
        return plant.load_watts - self.config["inverter"]["shed_other_load_watts"] >= 4 * tesla["charge_voltage"] * tesla["phases"]

    def refresh_car(self, now: float) -> None:
        """Ask the car what it is doing: every 2 min while it should be charging or the
        load looks like it is, otherwise every 30 min (a Bluetooth query can wake a sleeping car)."""
        state = self.state
        interval = 120
        if self.tesla.backend == "ble" and not state.charging and not self._car_sized_load():
            if state.car_note.startswith("complete"):
                return  # at its limit: no Bluetooth chatter. If it starts again on its own, the load shows it.
            # Unplugged or stopped: every 30 min, but every 5 min while there is sun to use,
            # so a car plugged in at noon is not ignored for half an hour.
            interval = 300 if self._start_worthy() else 1800
        if CHECK_CAR_PATH.exists():  # "Check car" button on the dashboard
            CHECK_CAR_PATH.unlink(missing_ok=True)
            interval = 0
        if now - state.last_car_refresh < interval:
            return
        state.last_car_refresh = now
        if self.tesla.backend == "ble":
            self.check_zero()
            if not state.car_note.startswith("zero ok"):
                return
        try:
            snap = self.tesla.snapshot()
        except Exception as exc:
            log(f"car state skipped: {exc}")
            return
        if snap is None:
            return
        charging_state = snap["charging_state"] or "?"
        state.car_ready = charging_state not in {"Disconnected", "Complete"}
        if snap.get("soc") is not None:
            state.car_soc, state.car_limit, state.car_soc_time = snap["soc"], snap.get("limit"), now
            state.save()
        state.car_note = charging_state.lower()
        if state.car_soc is not None:
            state.car_note += f", {state.car_soc:.0f}% of {state.car_limit}%" if state.car_limit else f", {state.car_soc:.0f}%"
        state.save()
        if state.charging and charging_state in {"Disconnected", "Complete", "Stopped"}:
            log(f"car says {charging_state}; clearing our charging state")
            self.event("car", f"car says {charging_state}; our session ended without a stop command",
                       action="cleared", reason=f"car {charging_state.lower()}", amps=state.amps)
            state.charging, state.amps = False, 0
            state.save()
        elif not state.charging and charging_state == "Charging":
            # Started from the app or a schedule. Adopt it so policy applies.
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
        if state.last_error and now - state.last_command_try < retry:
            return f"waiting to retry after: {state.last_error}"
        if decision.action != "stop" and self.away(now):
            return f"not commanding: {state.away}"
        state.last_command_try = now
        try:
            result = self.tesla.apply(decision)
        except Exception as exc:
            state.last_error = str(exc)[:300]
            self.event("command", f"{decision.action} {decision.amps} A FAILED: {state.last_error}",
                       action=decision.action, amps=decision.amps, reason=decision.reason, ok=False, error=state.last_error)
            return f"COMMAND FAILED: {state.last_error}"
        state.last_error = ""
        self.event("command", f"{decision.action} {decision.amps} A: {decision.reason}",
                   action=decision.action, amps=decision.amps, reason=decision.reason, tag=decision.tag, ok=True, result=result[:200])
        if decision.action == "start":
            state.charging, state.amps = True, decision.amps
            state.last_start_stop = state.last_amp_change = now
        elif decision.action == "stop":
            state.charging, state.amps = False, 0
            state.last_start_stop = now
        elif decision.action == "set":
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

    def run_once(self) -> None:
        self.config = config = load_config()
        self.settings = settings = load_settings(config)
        self.reader.max_age = float(config["safety"]["max_data_age_seconds"])
        if self._tesla_key(config) != self.tesla_key:
            self.tesla, self.tesla_key = Tesla(config), self._tesla_key(config)
            self.state.last_error = ""
            log(f"car connection settings changed; backend is now {self.tesla.backend}")
            self.event("service", f"car connection settings changed; backend is now {self.tesla.backend}")
        now = time.time()
        state = self.state

        self.refresh_car(now)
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
        plant, error = self.reader.read()
        self.last_plant = plant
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

    NOTABLE = {"hard", "no_data", "paused", "car"}  # situations worth a history event when they begin or end

    def event(self, kind: str, detail: str, **data: Any) -> None:
        """A history event with the plant and car numbers of the moment attached."""
        plant, state = self.last_plant, self.state
        data.update(
            pv=round(plant.pv_watts) if plant else None, soc=plant.battery_soc if plant else None,
            load=round(plant.load_watts) if plant and plant.load_watts is not None else None,
            car_soc=state.car_soc, car_limit=state.car_limit, battery_mode=self.settings.get("battery_mode"),
        )
        history.event("charger", kind, detail, data)

    def _report(
        self, plant: Plant | None, decision: Decision, settings: dict[str, Any], result: str, paused: str, now: float
    ) -> None:
        state = self.state
        # Log every command, every change of situation, and a heartbeat.
        if decision.action not in {"hold", "paused"} or decision.tag != self.last_tag or now - self.last_log >= 300 or result:
            pv = f"pv={plant.pv_watts:5.0f}W soc={plant.battery_soc}" if plant else "pv=?"
            log(f"{decision.action:6} {decision.amps:2}A  {pv}  {decision.reason}  {result}".rstrip())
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
                "battery_mode": settings["battery_mode"],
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
                "car_watts": round(state.amps * self.config["tesla"]["charge_voltage"] * self.config["tesla"]["phases"]) if state.charging else 0,
                "reason": decision.reason,
                "tesla_result": result,
                "last_error": state.last_error,
                "car": state.car_note,
                "car_soc": state.car_soc,
                "car_limit": state.car_limit,
                "car_soc_time": state.car_soc_time,
            },
        )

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
            log(self.command(Decision("stop", 0, 0, "service stopping", "exit", urgent=True), time.time()))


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
            # run_once reloads config.json, so the interval follows the file too.
            time.sleep(float(controller.config["safety"].get("loop_seconds", 10)))
    finally:
        if not once:
            controller.shutdown()


if __name__ == "__main__":
    main()
