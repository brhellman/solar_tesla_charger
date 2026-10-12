"""Long-term history: one SQLite file, history.db, next to config.json.

sungold_monitor.py feeds every inverter reading in and one row per 5 minutes
is written (gentle on the SD card). Watt-hours are integrated from the real
readings, not from averages, so a day's PV total is right even with clouds.
Both PV inputs are kept apart. Days and months are summed from the rows when
asked. The dashboard's Stats tab, the CSV downloads and charger.py --report
all read from here. The car charges fine without this file; it is for you.

Writers: one connection in the reader thread. Readers: a fresh short-lived
connection per request (WAL mode lets them overlap). A copy, history.db.bak,
is refreshed once a day so a corrupt card loses at most a day.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from common import ENERGY_PATH, HERE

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
"""

WH_KEYS = ("pv1_wh", "pv2_wh", "pv_wh", "load_wh", "grid_wh", "batt_in_wh", "batt_out_wh", "car_wh", "car_from_batt_wh")


def _connect(readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
    else:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(SCHEMA)
    conn.row_factory = sqlite3.Row
    return conn


class Recorder:
    """Accumulates readings in RAM and writes one row when the 5-minute slot ends."""

    def __init__(self) -> None:
        self.conn = _connect()
        self.slot = 0
        self.last = 0.0
        self.acc: dict[str, Any] = {}
        self.backed_up = ""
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
        """One inverter reading. car is charger status.json (charging, amps) or {}."""
        now = now or time.time()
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
        charging = bool(car.get("charging")) and now - float(car.get("time_epoch") or 0) < 90
        amps = int(car.get("amps") or 0) if charging else 0
        car_w = amps * float(config["tesla"]["charge_voltage"]) * float(config["tesla"].get("phases", 1))
        pv_for_car = max(0.0, min(car_w, pv - float(config["inverter"]["idle_watts"])))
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
        a["pv_w_max"] = max(a.get("pv_w_max", 0.0), pv)
        a["pv1_v_max"] = max(a.get("pv1_v_max", 0.0), float(state.get("pv1_voltage") or 0))
        a["pv2_v_max"] = max(a.get("pv2_v_max", 0.0), float(state.get("pv2_voltage") or 0))
        a["grid_secs"] = a.get("grid_secs", 0.0) + (dt if state.get("grid_active") else 0.0)
        a["car_secs"] = a.get("car_secs", 0.0) + (dt if charging else 0.0)
        a["car_amps_max"] = max(a.get("car_amps_max", 0), amps)
        a["v_sum"] = a.get("v_sum", 0.0) + volts * dt
        a["batt_v_min"] = min(a.get("batt_v_min", 999.0), volts) if volts else a.get("batt_v_min", 999.0)
        a["batt_v_max"] = max(a.get("batt_v_max", 0.0), volts)
        if soc is not None:
            a["soc_sum"] = a.get("soc_sum", 0.0) + float(soc) * dt
            a["soc_secs"] = a.get("soc_secs", 0.0) + dt
            a["soc_min"] = min(a.get("soc_min", 101.0), float(soc))
        a.setdefault("modes", Counter())[state.get("inverter_mode") or "?"] += dt

    def flush(self) -> None:
        a = self.acc
        if not a or a.get("secs", 0) <= 0:
            return
        secs = a["secs"]
        row = {k: round(a.get(k, 0.0), 3) for k in WH_KEYS}
        row.update(
            t=self.slot, day=date.fromtimestamp(self.slot).isoformat(), secs=round(secs, 1),
            pv_w_max=round(a["pv_w_max"], 1), pv1_v_max=round(a["pv1_v_max"], 1), pv2_v_max=round(a["pv2_v_max"], 1),
            grid_secs=round(a["grid_secs"], 1), car_secs=round(a["car_secs"], 1), car_amps_max=a["car_amps_max"],
            batt_v=round(a["v_sum"] / secs, 2), batt_v_min=round(a["batt_v_min"], 2) if a["batt_v_min"] < 999 else None,
            batt_v_max=round(a["batt_v_max"], 2),
            soc=round(a["soc_sum"] / a["soc_secs"], 1) if a.get("soc_secs") else None,
            soc_min=a.get("soc_min") if a.get("soc_secs") else None,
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
  SUM(load_wh) load_wh, SUM(grid_wh) grid_wh, SUM(grid_secs) grid_secs,
  SUM(batt_in_wh) batt_in_wh, SUM(batt_out_wh) batt_out_wh,
  MIN(batt_v_min) batt_v_min, MAX(batt_v_max) batt_v_max, MIN(soc_min) soc_min, MAX(soc) soc_max,
  SUM(car_wh) car_wh, SUM(car_from_batt_wh) car_from_batt_wh, MAX(car_amps_max) car_amps_max, SUM(car_secs) car_secs,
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
    for r in rows:
        r["sun_hours"] = round((r.pop("sun_secs") or 0) / 3600, 2)
        r["grid_hours"] = round((r.pop("grid_secs") or 0) / 3600, 2)
        r["car_hours"] = round((r.pop("car_secs") or 0) / 3600, 2)
        r["hours_recorded"] = round((r.pop("secs") or 0) / 3600, 1)
        for k, v in list(r.items()):
            if k.endswith("_wh"):
                r[k[:-3] + "_kwh"] = round((v or 0) / 1000, 3)
                del r[k]
    return rows


def months(day_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for r in day_rows:
        m = out.setdefault(r["day"][:7], {"month": r["day"][:7], "days": 0, "pv_w_max": 0, "soc_min": None})
        m["days"] += 1
        m["pv_w_max"] = max(m["pv_w_max"], r["pv_w_max"] or 0)
        if r["soc_min"] is not None:
            m["soc_min"] = r["soc_min"] if m["soc_min"] is None else min(m["soc_min"], r["soc_min"])
        for k, v in r.items():
            if k.endswith("_kwh") or k.endswith("_hours"):
                m[k] = round(m.get(k, 0) + (v or 0), 3)
    return list(out.values())


def totals(day_rows: list[dict[str, Any]]) -> dict[str, Any]:
    t: dict[str, Any] = {"days": len(day_rows), "pv_w_max": 0.0, "best_day": None, "best_day_kwh": 0.0}
    for r in day_rows:
        for k, v in r.items():
            if k.endswith("_kwh") or k.endswith("_hours"):
                t[k] = round(t.get(k, 0.0) + (v or 0), 3)
        t["pv_w_max"] = max(t["pv_w_max"], r["pv_w_max"] or 0)
        if (r["pv_kwh"] or 0) > t["best_day_kwh"]:
            t["best_day"], t["best_day_kwh"] = r["day"], r["pv_kwh"]
    return t


def today_curve() -> list[dict[str, Any]]:
    """5-minute points for today: average watts and SOC, for the Stats chart."""
    if not DB_PATH.exists():
        return []
    with _connect(readonly=True) as conn:
        rows = conn.execute(
            "SELECT t, secs, pv1_wh, pv2_wh, pv_wh, load_wh, car_wh, soc, batt_v FROM samples WHERE day = ? ORDER BY t",
            (date.today().isoformat(),)).fetchall()
    out = []
    for r in rows:
        f = 3600 / r["secs"] if r["secs"] else 0
        out.append({"t": r["t"], "pv1_w": round((r["pv1_wh"] or 0) * f), "pv2_w": round((r["pv2_wh"] or 0) * f),
                    "pv_w": round((r["pv_wh"] or 0) * f), "load_w": round((r["load_wh"] or 0) * f),
                    "car_w": round((r["car_wh"] or 0) * f), "soc": r["soc"], "batt_v": r["batt_v"]})
    return out


def to_csv(step: str, count: int, sun_min_watts: float = 200) -> str:
    """'day' rows or raw '5min' rows for the last count days (0 = all), as CSV text."""
    buf = io.StringIO()
    if step == "5min":
        if not DB_PATH.exists():
            return ""
        with _connect(readonly=True) as conn:
            cur = conn.execute("SELECT * FROM samples WHERE day >= ? ORDER BY t", (_since(count),))
            names = [d[0] for d in cur.description]
            writer = csv.writer(buf)
            writer.writerow(["time", *names[1:]])
            for r in cur:
                writer.writerow([datetime.fromtimestamp(r["t"]).isoformat(timespec="minutes"), *list(r)[1:]])
        return buf.getvalue()
    rows = days(count, sun_min_watts)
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
    lines = [
        f"Solar / battery / car report, {count} days to {date.today()} ({t['days']} days with data)",
        f"PV produced:          {t.get('pv_kwh', 0):.2f} kWh   (PV1 {t.get('pv1_kwh', 0):.2f}, PV2 {t.get('pv2_kwh', 0):.2f})",
        f"Peak PV:              {t['pv_w_max']:.0f} W   best day {t['best_day']} {t['best_day_kwh']:.2f} kWh",
        f"Sun hours:            {t.get('sun_hours', 0):.1f} h   (PV above {sun_min_watts:.0f} W)",
        f"Delivered to car:     {t.get('car_kwh', 0):.2f} kWh over {t.get('car_hours', 0):.1f} h",
        f"  from battery (est): {t.get('car_from_batt_kwh', 0):.2f} kWh",
        f"Battery in / out:     {t.get('batt_in_kwh', 0):.2f} / {t.get('batt_out_kwh', 0):.2f} kWh",
        f"Grid import:          {t.get('grid_kwh', 0):.3f} kWh over {t.get('grid_hours', 0):.1f} h   (target 0)",
        "",
        "If grid import is not zero, check the Sungold charger source (solar only)",
        "and the back-to-grid voltage, which must sit below batteries.hard_stop_volts.",
    ]
    return "\n".join(lines) + "\n"
