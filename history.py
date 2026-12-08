"""Long-term history: one SQLite file, history.db, next to config.json.

Two tables, both kept forever (about 20 MB a year):

samples  one row per 5 minutes, written by sungold_monitor.py from every
         inverter reading. Watt-hours are integrated from the real readings,
         not from averages, so a day's PV total is right even with clouds.
         Both PV inputs are kept apart. Each row also says what the charger
         was doing in that slot (charging, no data, hard stop, paused, car
         unplugged, sun too low, battery policy blocking) and the policy in
         force, so a slow week can be explained months later.
events   things that happened: every car command and its result, hard stops
         and recoveries, settings and config changes (old -> new), service
         starts and stops, reader port changes, and a configuration snapshot
         at every charger start and once a day. Charging sessions are built
         from the start/stop commands.

Days and months are summed from the rows when asked. The dashboard's Stats
tab, the CSV downloads, charger.py --report and `python3 history.py` all read
from here. The car charges fine without this file; it is for you.

Writers: the reader thread holds one connection for samples; events are
written through short connections by whichever process has something to say
(WAL mode lets them overlap). A copy, history.db.bak, is refreshed once a day
so a corrupt card loses at most a day.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from common import ENERGY_PATH, HERE, config_payload, load_settings

DB_PATH = HERE / "history.db"
BACKUP_PATH = HERE / "history.db.bak"
SLOT = 300  # seconds per row

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
  t INTEGER PRIMARY KEY,          -- epoch seconds, start of the 5-minute slot
  day TEXT NOT NULL,              -- local date YYYY-MM-DD
  secs REAL NOT NULL,             -- seconds of readings behind this row
  pv1_wh REAL, pv2_wh REAL, pv_wh REAL, pv_w_max REAL,
  pv1_v_max REAL, pv2_v_max REAL,
  load_wh REAL, grid_wh REAL, grid_secs REAL,
  batt_in_wh REAL, batt_out_wh REAL,
  batt_v REAL, batt_v_min REAL, batt_v_max REAL, soc REAL, soc_min REAL,
  car_wh REAL, car_from_batt_wh REAL, car_amps_max INTEGER, car_secs REAL,
  mode TEXT
);
CREATE INDEX IF NOT EXISTS samples_day ON samples(day);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY,
  t REAL NOT NULL,                -- epoch seconds
  day TEXT NOT NULL,
  source TEXT NOT NULL,           -- charger | reader | dashboard
  kind TEXT NOT NULL,             -- command | situation | settings | config | service | port | snapshot | car
  detail TEXT NOT NULL,           -- one human line
  data TEXT                       -- JSON with the numbers behind it
);
CREATE INDEX IF NOT EXISTS events_day ON events(day);
CREATE INDEX IF NOT EXISTS events_t ON events(t);
CREATE TABLE IF NOT EXISTS forecast (
  day TEXT PRIMARY KEY,
  kwh_ahead REAL,                 -- the first forecast seen for this day (usually made the day before)
  kwh REAL,                       -- the latest forecast for this day
  watts TEXT,                     -- JSON [[epoch, watts], ...] of the latest forecast
  fetched REAL
);
CREATE TABLE IF NOT EXISTS topoff (
  t INTEGER PRIMARY KEY,          -- when the battery top-off estimate was made (topoff.py, every 15 minutes)
  soc REAL, need_wh REAL,
  eta REAL,                       -- when it said the battery would be full (NULL: not within 3 days)
  via TEXT,                       -- solar | grid | grid_auto
  gain REAL,                      -- the learned rate correction it used
  charge_h REAL,                  -- hours of charging it expected before full
  full_at REAL                    -- when the battery really got full, filled in afterwards
);
"""

# Columns added after the first release; ALTER TABLE on open so old files keep working.
ADDED_COLUMNS = (
    ("battery_mode", "TEXT"),     # policy in force for most of the slot
    ("car_soc", "REAL"),          # last car SOC the charger knew in the slot
    ("car_limit", "INTEGER"),
    ("load_w_max", "REAL"),
    ("grid_v", "REAL"),           # average grid voltage (0 = grid down)
    ("temp_c", "REAL"),           # hottest inverter module, max in the slot
    ("ambient_c", "REAL"),        # reserved; the SRNE ambient register reads a constant, so this stays NULL
    ("nodata_secs", "REAL"),      # charger had no fresh inverter data, or was not running
    ("hard_secs", "REAL"),        # hard stop condition (grid in use, battery floor)
    ("paused_secs", "REAL"),      # paused from the dashboard or DISABLED file
    ("car_off_secs", "REAL"),     # car unplugged or at its limit
    ("low_secs", "REAL"),         # not charging: not enough sun to start
    ("batt_blocked_secs", "REAL"),  # battery policy refused to assist (SOC low or sun down)
    ("car_meter_wh", "REAL"),     # measured by the car-circuit meter (NULL without one); car_wh uses it when present
    ("car_meter_secs", "REAL"),   # seconds of the slot the meter was read
)

WH_KEYS = ("pv1_wh", "pv2_wh", "pv_wh", "load_wh", "grid_wh", "batt_in_wh", "batt_out_wh", "car_wh", "car_from_batt_wh")
SECS_KEYS = ("grid_secs", "car_secs", "nodata_secs", "hard_secs", "paused_secs", "car_off_secs", "low_secs", "batt_blocked_secs")
HOURS_LABELS = {
    "nodata_hours": "no inverter data", "hard_hours": "hard stop (grid or battery floor)", "paused_hours": "paused",
    "car_off_hours": "car unplugged or full", "low_hours": "daylight without enough sun", "batt_blocked_hours": "battery policy blocking",
}
# Why a session ended, by the decision tag of the stop command, in plain words.
ENDED_LABELS = {
    "stop": "not enough sun (surplus below the keep level)", "hard": "hard stop", "pause": "paused",
    "exit": "charger service stopped", "no_data": "no inverter data", "cleared": "car finished or was unplugged",
    "away": "car left the shed", "another start": "another start", "limit": "car reached its charge limit",
}


_schema_ready: set[str] = set()  # database files whose tables and columns this process has checked


def _connect(readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
    else:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        if str(DB_PATH) not in _schema_ready:  # once per process, not on every event
            conn.executescript(SCHEMA)
            have = {r[1] for r in conn.execute("PRAGMA table_info(samples)")}
            for name, kind in ADDED_COLUMNS:
                if name not in have:
                    conn.execute(f"ALTER TABLE samples ADD COLUMN {name} {kind}")
            conn.commit()
            _schema_ready.add(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------- events


def event(source: str, kind: str, detail: str, data: dict[str, Any] | None = None) -> None:
    """Record one thing that happened. Never raises: history must not stop the charger."""
    now = time.time()
    try:
        with _connect() as conn:
            conn.execute(
                "INSERT INTO events (t, day, source, kind, detail, data) VALUES (?,?,?,?,?,?)",
                (now, date.fromtimestamp(now).isoformat(), source, kind, detail[:500],
                 json.dumps(data, sort_keys=True, default=str) if data else None))
    except sqlite3.Error as exc:
        print(f"history event not written: {exc}", flush=True)


def config_values(config: dict[str, Any]) -> dict[str, Any]:
    """The system settings as they may be written to the history: tokens reduced to set/not set by
    config_payload, and the ntfy topic too, because whoever knows that URL can read the notifications.
    The VIN and the shed's coordinates stay readable; say so before anyone shares history.db."""
    values = {f["key"]: f["value"] for f in config_payload(config)}
    values["notify.ntfy_url"] = bool(values.get("notify.ntfy_url"))
    return values


def config_snapshot(config: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    """Everything that shapes a decision, secrets reduced to set/not set."""
    return {"settings": dict(settings), "config": config_values(config)}


def diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, list[Any]]:
    return {k: [before.get(k), after.get(k)] for k in sorted(set(before) | set(after)) if before.get(k) != after.get(k)}


def describe_diff(changes: dict[str, list[Any]]) -> str:
    return ", ".join(f"{k}: {a} -> {b}" for k, (a, b) in changes.items()) or "no change"


# ---------------------------------------------------------------- recorder


class Recorder:
    """Accumulates readings in RAM and writes one row when the 5-minute slot ends."""

    def __init__(self) -> None:
        self.conn = _connect()
        self.slot = 0
        self.last = 0.0
        self.acc: dict[str, Any] = {}
        self.backed_up = ""
        self.config: dict[str, Any] = {}
        self._import_legacy()

    def _import_legacy(self) -> None:
        """Pull the old energy_log.jsonl in once, so nothing recorded so far is lost."""
        if not ENERGY_PATH.exists() or self.conn.execute("SELECT 1 FROM samples LIMIT 1").fetchone():
            return
        rows = []
        for line in ENERGY_PATH.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                when = datetime.fromisoformat(rec["t"])
            except (ValueError, KeyError):
                continue
            t = int(when.timestamp() // SLOT) * SLOT
            soc = rec.get("soc")
            rows.append((t, when.date().isoformat(), SLOT, rec.get("pv_wh", 0), rec.get("pv_wh", 0),
                         rec.get("grid_wh", 0), soc, soc, rec.get("car_wh", 0), rec.get("battery_to_car_wh", 0), rec.get("amps", 0)))
        if rows:
            self.conn.executemany(
                "INSERT OR IGNORE INTO samples (t, day, secs, pv1_wh, pv_wh, grid_wh, soc, soc_min, car_wh, car_from_batt_wh, car_amps_max)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
            self.conn.commit()
            ENERGY_PATH.rename(ENERGY_PATH.with_suffix(".jsonl.imported"))

    def add(self, state: dict[str, Any], car: dict[str, Any], config: dict[str, Any], now: float | None = None) -> None:
        """One inverter reading. car is charger status.json (charging, amps, tag ...) or {}."""
        now = now or time.time()
        self.config = config
        slot = int(now // SLOT) * SLOT
        if slot != self.slot:
            self.flush()
            self.slot, self.acc = slot, {}
        dt = min(now - self.last, 60.0) if self.last else 0.0
        self.last = now
        if dt <= 0:
            return
        h = dt / 3600
        pv1, pv2 = float(state.get("pv1_watts") or 0), float(state.get("pv2_watts") or 0)
        pv = float(state.get("pv_watts") or 0)
        volts = float(state.get("battery_volts") or 0)
        soc = state.get("battery_soc")
        fresh = now - float(car.get("time_epoch") or 0) < 90  # charger alive and deciding
        charging = bool(car.get("charging")) and fresh
        amps = int(car.get("amps") or 0) if charging else 0
        car_w = amps * float(config["tesla"]["charge_voltage"]) * float(config["tesla"].get("phases", 1))
        meter_w = state.get("car_meter_watts")
        if meter_w is not None and now - float(state.get("car_meter_time") or 0) < 60:
            # A meter on the car circuit: whatever the car outlet draws is the car, measured, not estimated.
            car_w = max(0.0, float(meter_w))
        else:
            meter_w = None
        pv_for_car = max(0.0, min(car_w, pv - float(config["inverter"]["idle_watts"])))
        tag = str(car.get("tag") or "") if fresh else "no_data"
        a = self.acc
        a["secs"] = a.get("secs", 0.0) + dt
        for key, watts in (
            ("pv1_wh", pv1), ("pv2_wh", pv2), ("pv_wh", pv),
            ("load_wh", float(state.get("load_watts") or 0)),
            ("grid_wh", float(state.get("grid_import_watts") or 0)),
            ("batt_in_wh", float(state.get("battery_charge_amps") or 0) * volts),
            ("batt_out_wh", float(state.get("battery_discharge_amps") or 0) * volts),
            ("car_wh", car_w), ("car_from_batt_wh", car_w - pv_for_car),
        ):
            a[key] = a.get(key, 0.0) + watts * h
        if meter_w is not None:
            a["car_meter_wh"] = a.get("car_meter_wh", 0.0) + car_w * h
            a["car_meter_secs"] = a.get("car_meter_secs", 0.0) + dt
        a["pv_w_max"] = max(a.get("pv_w_max", 0.0), pv)
        a["load_w_max"] = max(a.get("load_w_max", 0.0), float(state.get("load_watts") or 0))
        a["pv1_v_max"] = max(a.get("pv1_v_max", 0.0), float(state.get("pv1_voltage") or 0))
        a["pv2_v_max"] = max(a.get("pv2_v_max", 0.0), float(state.get("pv2_voltage") or 0))
        for key, on in (
            ("grid_secs", bool(state.get("grid_active"))),
            ("car_secs", charging),
            ("nodata_secs", tag == "no_data"),
            ("hard_secs", tag == "hard"),
            ("paused_secs", tag == "paused"),
            ("car_off_secs", tag == "car"),
            ("low_secs", tag == "low" and pv > 0),  # daylight only: the night would drown the signal
            ("batt_blocked_secs", fresh and car.get("policy_ok") is False),
        ):
            a[key] = a.get(key, 0.0) + (dt if on else 0.0)
        a["car_amps_max"] = max(a.get("car_amps_max", 0), amps)
        a["v_sum"] = a.get("v_sum", 0.0) + volts * dt
        a["grid_v_sum"] = a.get("grid_v_sum", 0.0) + float(state.get("grid_voltage") or 0) * dt
        a["batt_v_min"] = min(a.get("batt_v_min", 999.0), volts) if volts else a.get("batt_v_min", 999.0)
        a["batt_v_max"] = max(a.get("batt_v_max", 0.0), volts)
        if soc is not None:
            a["soc_sum"] = a.get("soc_sum", 0.0) + float(soc) * dt
            a["soc_secs"] = a.get("soc_secs", 0.0) + dt
            a["soc_min"] = min(a.get("soc_min", 101.0), float(soc))
        if state.get("inverter_temp_c") is not None:
            a["temp_c"] = max(a.get("temp_c", -99.0), float(state["inverter_temp_c"]))
        if state.get("ambient_c") is not None:
            a["ambient_sum"] = a.get("ambient_sum", 0.0) + float(state["ambient_c"]) * dt
            a["ambient_secs"] = a.get("ambient_secs", 0.0) + dt
        if fresh:
            if car.get("car_soc") is not None:
                a["car_soc"], a["car_limit"] = car.get("car_soc"), car.get("car_limit")
            a.setdefault("policies", Counter())["bonus" if car.get("bonus") else str(car.get("battery_mode") or "?")] += dt
        a.setdefault("modes", Counter())[state.get("inverter_mode") or "?"] += dt

    def flush(self) -> None:
        a = self.acc
        if not a or a.get("secs", 0) <= 0:
            return
        secs = a["secs"]
        row = {k: round(a.get(k, 0.0), 3) for k in WH_KEYS}
        row.update({k: round(a.get(k, 0.0), 1) for k in SECS_KEYS})
        row.update(
            t=self.slot, day=date.fromtimestamp(self.slot).isoformat(), secs=round(secs, 1),
            pv_w_max=round(a["pv_w_max"], 1), load_w_max=round(a["load_w_max"], 1),
            pv1_v_max=round(a["pv1_v_max"], 1), pv2_v_max=round(a["pv2_v_max"], 1),
            car_amps_max=a["car_amps_max"],
            batt_v=round(a["v_sum"] / secs, 2), batt_v_min=round(a["batt_v_min"], 2) if a["batt_v_min"] < 999 else None,
            batt_v_max=round(a["batt_v_max"], 2), grid_v=round(a["grid_v_sum"] / secs, 1),
            soc=round(a["soc_sum"] / a["soc_secs"], 1) if a.get("soc_secs") else None,
            soc_min=a.get("soc_min") if a.get("soc_secs") else None,
            temp_c=round(a["temp_c"], 1) if "temp_c" in a else None,
            ambient_c=round(a["ambient_sum"] / a["ambient_secs"], 1) if a.get("ambient_secs") else None,
            car_soc=a.get("car_soc"), car_limit=a.get("car_limit"),
            car_meter_wh=round(a["car_meter_wh"], 3) if "car_meter_wh" in a else None,
            car_meter_secs=round(a["car_meter_secs"], 1) if "car_meter_secs" in a else None,
            battery_mode=a["policies"].most_common(1)[0][0] if a.get("policies") else None,
            mode=a["modes"].most_common(1)[0][0],
        )
        cols = ", ".join(row)
        self.conn.execute(f"INSERT OR REPLACE INTO samples ({cols}) VALUES ({', '.join(':' + k for k in row)})", row)
        self.conn.commit()
        self.acc = {}
        today = row["day"]
        if today != self.backed_up:
            self.backed_up = today
            self.backup()
            if self.config:  # once a day, so any row can be matched to the configuration of its time
                event("reader", "snapshot", "daily configuration snapshot", config_snapshot(self.config, load_settings(self.config)))

    def backup(self) -> None:
        try:
            tmp = BACKUP_PATH.with_suffix(".tmp")
            tmp.unlink(missing_ok=True)
            self.conn.execute("VACUUM INTO ?", (str(tmp),))
            tmp.replace(BACKUP_PATH)
        except sqlite3.Error as exc:
            print(f"history backup failed: {exc}", flush=True)

    def close(self) -> None:
        self.flush()
        self.conn.close()


# ---------------------------------------------------------------- queries

DAY_SQL = """
SELECT day,
  SUM(pv1_wh) pv1_wh, SUM(pv2_wh) pv2_wh, SUM(pv_wh) pv_wh, MAX(pv_w_max) pv_w_max,
  SUM(load_wh) load_wh, MAX(load_w_max) load_w_max, SUM(grid_wh) grid_wh, SUM(grid_secs) grid_secs,
  SUM(batt_in_wh) batt_in_wh, SUM(batt_out_wh) batt_out_wh,
  MIN(batt_v_min) batt_v_min, MAX(batt_v_max) batt_v_max, MIN(soc_min) soc_min, MAX(soc) soc_max,
  SUM(car_wh) car_wh, SUM(car_from_batt_wh) car_from_batt_wh, MAX(car_amps_max) car_amps_max, SUM(car_secs) car_secs,
  SUM(car_meter_wh) car_meter_wh, SUM(car_meter_secs) car_meter_secs,
  SUM(nodata_secs) nodata_secs, SUM(hard_secs) hard_secs, SUM(paused_secs) paused_secs,
  SUM(car_off_secs) car_off_secs, SUM(low_secs) low_secs, SUM(batt_blocked_secs) batt_blocked_secs,
  MAX(temp_c) temp_max, MIN(ambient_c) ambient_min, MAX(ambient_c) ambient_max,
  MIN(grid_v) grid_v_min,
  SUM(CASE WHEN secs > 0 AND pv_wh * 3600 / secs >= :sun THEN secs ELSE 0 END) sun_secs,
  SUM(secs) secs
FROM samples WHERE day >= :since GROUP BY day ORDER BY day
"""


def _since(days: int) -> str:
    return (date.today() - timedelta(days=days - 1)).isoformat() if days > 0 else "0000-00-00"


def days(count: int, sun_min_watts: float = 200) -> list[dict[str, Any]]:
    """One dict per day with data, oldest first. count=0 means all."""
    if not DB_PATH.exists():
        return []
    with _connect(readonly=True) as conn:
        rows = [dict(r) for r in conn.execute(DAY_SQL, {"since": _since(count), "sun": sun_min_watts})]
        try:
            fc = {r["day"]: r["kwh_ahead"] for r in conn.execute("SELECT day, kwh_ahead FROM forecast WHERE day >= ?", (_since(count),))}
        except sqlite3.OperationalError:
            fc = {}
    for r in rows:
        ahead = fc.get(r["day"])  # the day-ahead forecast is the fair comparison with what the sun did
        r["forecast_kwh"] = round(ahead, 2) if ahead is not None else None
        for key in ("sun_secs", "secs", "car_meter_secs", *SECS_KEYS):
            name = "hours_recorded" if key == "secs" else key[:-5] + "_hours"
            r[name] = round((r.pop(key) or 0) / 3600, 2)
        for k, v in list(r.items()):
            if k.endswith("_wh"):
                r[k[:-3] + "_kwh"] = round((v or 0) / 1000, 3)
                del r[k]
    return rows


def _fold(rows: list[dict[str, Any]], into: dict[str, Any]) -> None:
    """Sum kWh and hours, keep max of *_max and min of *_min."""
    for r in rows:
        for k, v in r.items():
            if k.endswith("_kwh") or k.endswith("_hours") or k == "hours_recorded":
                into[k] = round(into.get(k, 0.0) + (v or 0), 3)
            elif k.endswith("_max") and v is not None:
                into[k] = max(into.get(k) if into.get(k) is not None else v, v)
            elif k.endswith("_min") and v is not None:
                into[k] = min(into.get(k) if into.get(k) is not None else v, v)


def months(day_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for r in day_rows:
        m = out.setdefault(r["day"][:7], {"month": r["day"][:7], "days": 0})
        m["days"] += 1
        _fold([r], m)
    return list(out.values())


def totals(day_rows: list[dict[str, Any]]) -> dict[str, Any]:
    t: dict[str, Any] = {"days": len(day_rows), "best_day": None, "best_day_kwh": 0.0}
    _fold(day_rows, t)
    t.setdefault("pv_w_max", 0.0)
    for r in day_rows:
        if (r["pv_kwh"] or 0) > t["best_day_kwh"]:
            t["best_day"], t["best_day_kwh"] = r["day"], r["pv_kwh"]
    return t


def today_curve() -> list[dict[str, Any]]:
    return day_curve(date.today().isoformat())


def store_forecast(day: str, kwh: float, watts: list[list[float]]) -> None:
    try:
        with _connect() as conn:
            conn.execute(
                "INSERT INTO forecast (day, kwh_ahead, kwh, watts, fetched) VALUES (?,?,?,?,?)"
                " ON CONFLICT(day) DO UPDATE SET kwh=excluded.kwh, watts=excluded.watts, fetched=excluded.fetched",
                (day, kwh, kwh, json.dumps(watts), time.time()))
    except sqlite3.Error as exc:
        print(f"forecast not stored: {exc}", flush=True)


def forecast_for(day: str) -> dict[str, Any]:
    """Stored forecast for one day: {"kwh_ahead", "kwh", "watts": [[epoch, w], ...]} or {}."""
    if not DB_PATH.exists():
        return {}
    with _connect(readonly=True) as conn:
        try:
            r = conn.execute("SELECT kwh_ahead, kwh, watts FROM forecast WHERE day = ?", (day,)).fetchone()
        except sqlite3.OperationalError:
            return {}
    return {"kwh_ahead": r["kwh_ahead"], "kwh": r["kwh"], "watts": json.loads(r["watts"] or "[]")} if r else {}


def day_curve(day: str) -> list[dict[str, Any]]:
    """5-minute points for one day (YYYY-MM-DD): average watts, SOC, volts, for the Stats chart."""
    if not DB_PATH.exists():
        return []
    with _connect(readonly=True) as conn:
        rows = conn.execute(
            "SELECT t, secs, pv1_wh, pv2_wh, pv_wh, load_wh, car_wh, soc, batt_v FROM samples WHERE day = ? ORDER BY t", (day,)).fetchall()
    out = []
    for r in rows:
        f = 3600 / r["secs"] if r["secs"] else 0
        out.append({"t": r["t"], "pv1_w": round((r["pv1_wh"] or 0) * f), "pv2_w": round((r["pv2_wh"] or 0) * f),
                    "pv_w": round((r["pv_wh"] or 0) * f), "load_w": round((r["load_wh"] or 0) * f),
                    "car_w": round((r["car_wh"] or 0) * f), "soc": r["soc"], "batt_v": r["batt_v"]})
    return out


def day_bounds() -> tuple[str, str]:
    """First and last day with data, for the day-zoom arrows."""
    if not DB_PATH.exists():
        return "", ""
    with _connect(readonly=True) as conn:
        r = conn.execute("SELECT MIN(day), MAX(day) FROM samples").fetchone()
    return (r[0] or "", r[1] or "")


def today_summary() -> dict[str, Any]:
    """Today and yesterday in a few numbers, for the Live tab."""
    rows = {r["day"]: r for r in days(2)}
    recent = sessions(2) if rows else []
    out: dict[str, Any] = {}
    for label, offset in (("today", 0), ("yesterday", 1)):
        day = (date.today() - timedelta(days=offset)).isoformat()
        r = rows.get(day)
        if not r:
            out[label] = None
            continue
        sess = [s for s in recent if s["time"].startswith(day)]
        out[label] = {
            "day": day, "pv_kwh": r["pv_kwh"], "car_kwh": r["car_kwh"], "car_from_batt_kwh": r["car_from_batt_kwh"],
            "sessions": len(sess), "car_hours": r["car_hours"], "soc_min": r["soc_min"], "grid_kwh": r["grid_kwh"],
            "grid_hours": r["grid_hours"], "pv_w_max": r["pv_w_max"], "sun_hours": r["sun_hours"],
            "low_hours": r["low_hours"], "nodata_hours": r["nodata_hours"], "hard_hours": r["hard_hours"],
        }
    return out


def fresh_copy(target: Path) -> None:
    """A consistent copy of the whole database (for the backup download)."""
    target.unlink(missing_ok=True)
    with _connect(readonly=True) as conn:
        conn.execute("VACUUM INTO ?", (str(target),))


def last_sample() -> dict[str, Any] | None:
    """The newest 5-minute row, for the dashboard before the inverter answers after a reboot."""
    if not DB_PATH.exists():
        return None
    with _connect(readonly=True) as conn:
        r = conn.execute("SELECT t, secs, soc, batt_v, car_soc, car_limit FROM samples ORDER BY t DESC LIMIT 1").fetchone()
    return dict(r) if r else None


def events(count: int, limit: int = 200, kinds: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """Newest first, for the last count days (0 = all)."""
    if not DB_PATH.exists():
        return []
    sql = "SELECT id, t, source, kind, detail, data FROM events WHERE day >= ?"
    args: list[Any] = [_since(count)]
    if kinds:
        sql += f" AND kind IN ({','.join('?' * len(kinds))})"
        args += list(kinds)
    sql += " ORDER BY t DESC LIMIT ?"
    args.append(limit)
    with _connect(readonly=True) as conn:
        rows = [dict(r) for r in conn.execute(sql, args)]
    for r in rows:
        r["time"] = datetime.fromtimestamp(r["t"]).isoformat(timespec="seconds")
        r["data"] = json.loads(r["data"]) if r["data"] else {}
    return rows


def sessions(count: int) -> list[dict[str, Any]]:
    """Charging sessions from the command events, newest first, with the energy from the samples."""
    if not DB_PATH.exists():
        return []
    with _connect(readonly=True) as conn:
        cmds = conn.execute(
            "SELECT t, detail, data FROM events WHERE day >= ? AND kind IN ('command', 'car') ORDER BY t",
            (_since(count),)).fetchall()
        out: list[dict[str, Any]] = []
        open_: dict[str, Any] | None = None
        for row in cmds:
            d = json.loads(row["data"]) if row["data"] else {}
            if d.get("ok") is False:
                continue  # the command never reached the car
            action = d.get("action")
            if action in ("start", "adopt"):
                if open_:
                    open_["end"], open_["ended"] = row["t"], "another start"
                    out.append(open_)
                open_ = {"start": row["t"], "end": None, "amps_max": int(d.get("amps") or 0), "amps_start": int(d.get("amps") or 0),
                         "car_soc_start": d.get("car_soc"), "car_soc_end": None, "battery_mode": d.get("battery_mode"),
                         "soc_start": d.get("soc"), "soc_end": None, "ended": "", "adopted": action == "adopt", "car": d.get("car", "")}
            elif open_ and action == "set":
                open_["amps_max"] = max(open_["amps_max"], int(d.get("amps") or 0))
            elif open_ and action in ("stop", "cleared"):
                open_["end"] = row["t"]
                tag = d.get("tag") or ("cleared" if action == "cleared" else "")
                reason = d.get("reason") or row["detail"]
                if tag == "hard":
                    open_["ended"] = reason.replace("HARD STOP: ", "")
                else:
                    open_["ended"] = ENDED_LABELS.get(tag) or reason
                open_["ended_detail"] = reason
                open_["car_soc_end"], open_["soc_end"] = d.get("car_soc"), d.get("soc")
                out.append(open_)
                open_ = None
        if open_:
            out.append(open_)
        done = []
        for s in out:
            end = s["end"] or time.time()
            agg = conn.execute(
                "SELECT SUM(car_wh) car_wh, SUM(car_from_batt_wh) batt_wh, SUM(pv_wh) pv_wh FROM samples WHERE t >= ? AND t < ?",
                (int(s["start"] // SLOT) * SLOT, end)).fetchone()
            stamp = lambda t: datetime.fromtimestamp(t).isoformat(timespec="minutes")  # noqa: E731
            done.append({
                "time": stamp(s["start"]), "end_time": stamp(s["end"]) if s["end"] else "",
                "hours": round((end - s["start"]) / 3600, 2), "amps_start": s["amps_start"], "amps_max": s["amps_max"],
                "car_kwh": round((agg["car_wh"] or 0) / 1000, 2), "car_from_batt_kwh": round((agg["batt_wh"] or 0) / 1000, 2),
                "pv_kwh": round((agg["pv_wh"] or 0) / 1000, 2), "battery_mode": s["battery_mode"],
                "soc_start": s["soc_start"], "soc_end": s["soc_end"], "car_soc_start": s["car_soc_start"], "car_soc_end": s["car_soc_end"],
                "ended": s["ended"], "ended_detail": s.get("ended_detail", ""), "adopted": s["adopted"], "start": s["start"], "end": s["end"],
                "car": s["car"],
            })
    return list(reversed(done))


def to_csv(step: str, count: int, sun_min_watts: float = 200) -> str:
    """'day' rows, raw '5min' rows, 'events' or 'sessions' for the last count days (0 = all), as CSV text."""
    buf = io.StringIO()
    if step in ("5min", "events"):
        if not DB_PATH.exists():
            return ""
        with _connect(readonly=True) as conn:
            if step == "5min":
                cur = conn.execute("SELECT * FROM samples WHERE day >= ? ORDER BY t", (_since(count),))
            else:
                cur = conn.execute("SELECT t, source, kind, detail, data FROM events WHERE day >= ? ORDER BY t", (_since(count),))
            names = [d[0] for d in cur.description]
            writer = csv.writer(buf)
            writer.writerow(["time", *names[1:]])
            for r in cur:
                writer.writerow([datetime.fromtimestamp(r["t"]).isoformat(timespec="minutes" if step == "5min" else "seconds"), *list(r)[1:]])
        return buf.getvalue()
    rows = sessions(count) if step == "sessions" else days(count, sun_min_watts)
    if rows:
        writer = csv.DictWriter(buf, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return buf.getvalue()


def report(count: int = 7, sun_min_watts: float = 200) -> str:
    rows = days(count, sun_min_watts)
    if not rows:
        return "No history yet. The reader writes a row every 5 minutes.\n"
    t = totals(rows)
    sess = sessions(count)
    lines = [
        f"Solar / battery / car report, {count} days to {date.today()} ({t['days']} days with data)",
        f"PV produced:          {t.get('pv_kwh', 0):.2f} kWh   (PV1 {t.get('pv1_kwh', 0):.2f}, PV2 {t.get('pv2_kwh', 0):.2f})",
        f"Peak PV:              {t['pv_w_max']:.0f} W   best day {t['best_day']} {t['best_day_kwh']:.2f} kWh",
        f"Sun hours:            {t.get('sun_hours', 0):.1f} h   (PV above {sun_min_watts:.0f} W)",
        f"Delivered to car:     {t.get('car_kwh', 0):.2f} kWh over {t.get('car_hours', 0):.1f} h in {len(sess)} sessions",
        f"  from battery (est): {t.get('car_from_batt_kwh', 0):.2f} kWh",
        f"Battery in / out:     {t.get('batt_in_kwh', 0):.2f} / {t.get('batt_out_kwh', 0):.2f} kWh   lowest SOC {t.get('soc_min')}%",
        f"Grid import:          {t.get('grid_kwh', 0):.3f} kWh over {t.get('grid_hours', 0):.1f} h   (target 0)",
        f"Inverter max temp:    {round(t['temp_max'] * 9 / 5 + 32) if t.get('temp_max') is not None else '?'} F",
        "Hours not charging because:",
    ]
    lines += [f"  {label:36} {t.get(key, 0):6.1f} h" for key, label in HOURS_LABELS.items()]
    if sess:
        lines.append("Sessions (newest first):")
        for s in sess[:20]:
            lines.append(f"  {s['time']}  {s['hours']:5.2f} h  max {s['amps_max']:2} A  {s['car_kwh']:.2f} kWh"
                         f"  batt {s['car_from_batt_kwh']:.2f}  ended: {s['ended'] or 'still charging'}")
    lines += [
        "",
        "Grid use for the shed itself is normal. If the car charged from the grid, check the inverter's",
        "back-to-grid voltage, which must sit below batteries.hard_stop_volts.",
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> None:
    """python3 history.py [--days N] [--events] [--csv day|5min|events|sessions]"""
    count = int(argv[argv.index("--days") + 1]) if "--days" in argv else 7
    if "--csv" in argv:
        sys.stdout.write(to_csv(argv[argv.index("--csv") + 1], count))
        return
    sys.stdout.write(report(count))
    if "--events" in argv:
        for e in reversed(events(count, 500)):
            print(f"{e['time']}  {e['source']:9} {e['kind']:10} {e['detail']}")


if __name__ == "__main__":
    main(sys.argv[1:])
