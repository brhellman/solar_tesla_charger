"""Solar forecast from forecast.solar (free, no key): expected watts per hour and
kWh per day for today and tomorrow, for the array in config.json.

The reader asks once an hour in a background thread (the free plan allows 12
calls an hour; one is plenty) and keeps the answer in forecast.json so the
dashboard has it right after a reboot. Each day's forecast also goes into
history.db, both the first one seen for that day (made the day before) and the
latest, so months later you can see how the forecast compared with the sun.

Turn it off in Settings > Site and hardware if you'd rather the shed's
coordinates never leave your network. Nothing else here goes online.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

import history
from common import HERE, load_json, write_json_atomic

CACHE_PATH = HERE / "forecast.json"
REFRESH_SECONDS = 3600
URL = "https://api.forecast.solar/estimate/{lat:.4f}/{lon:.4f}/{tilt:.0f}/{az:.0f}/{kwp:.3f}"


def enabled(config: dict[str, Any]) -> bool:
    site = config.get("site", {})
    return bool(site.get("forecast", True)) and abs(float(site.get("latitude") or 0)) > 0.01 and abs(float(site.get("longitude") or 0)) > 0.01


def planes(config: dict[str, Any]) -> list[tuple[float, float, float]]:
    """(tilt, azimuth for forecast.solar, kWp) per distinct panel orientation. Config azimuth
    is compass degrees (180 = south); forecast.solar wants 0 = south, -90 = east, 90 = west."""
    out: dict[tuple[float, float], float] = {}
    array = config.get("array", {})
    for key in ("pv1", "pv2"):
        pv = array.get(key)
        if not isinstance(pv, dict):
            continue
        kwp = float(pv.get("panel_count") or 0) * float(pv.get("panel_watts") or 0) / 1000
        if kwp <= 0:
            continue
        az = (float(pv.get("azimuth", 180)) - 180 + 180) % 360 - 180
        spot = (float(pv.get("tilt", 30)), az)
        out[spot] = out.get(spot, 0.0) + kwp
    if not out and array.get("panel_count"):  # old flat layout
        out[(35.0, 0.0)] = float(array["panel_count"]) * float(array.get("panel_watts", 0)) / 1000
    return [(tilt, az, kwp) for (tilt, az), kwp in out.items()]


def parse(result: dict[str, Any]) -> dict[str, Any]:
    """forecast.solar 'result' -> {"days": {day: kwh}, "watts": [[epoch, w], ...]} in local time."""
    days = {day: round(wh / 1000, 2) for day, wh in (result.get("watt_hours_day") or {}).items()}
    watts = []
    for stamp, w in (result.get("watts") or {}).items():
        try:
            watts.append([int(datetime.fromisoformat(stamp).timestamp()), float(w)])
        except ValueError:
            continue
    watts.sort()
    return {"days": days, "watts": watts}


def fetch(config: dict[str, Any]) -> dict[str, Any]:
    """All planes summed. Raises on network trouble."""
    site = config["site"]
    total: dict[str, Any] = {"days": {}, "watts": {}, "fetched": time.time(), "planes": []}
    for tilt, az, kwp in planes(config):
        url = URL.format(lat=float(site["latitude"]), lon=float(site["longitude"]), tilt=tilt, az=az, kwp=kwp)
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "solar_tesla_charger"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        one = parse(data.get("result") or {})
        total["planes"].append({"tilt": tilt, "azimuth": az, "kwp": kwp})
        for day, kwh in one["days"].items():
            total["days"][day] = round(total["days"].get(day, 0.0) + kwh, 2)
        for t, w in one["watts"]:
            total["watts"][t] = total["watts"].get(t, 0.0) + w
    total["watts"] = sorted([t, round(w)] for t, w in total["watts"].items())
    return total


def cached() -> dict[str, Any]:
    return load_json(CACHE_PATH, {}) or {}


def refresh(config: dict[str, Any]) -> str:
    """Fetch if enabled and the cache is older than an hour. Returns a note for the journal, or ''."""
    if not enabled(config):
        return ""
    old = cached()
    if time.time() - float(old.get("fetched") or 0) < REFRESH_SECONDS:
        return ""
    try:
        data = fetch(config)
    except Exception as exc:  # no internet, rate limit, bad reply: keep the old forecast
        old["error"] = f"{datetime.now().isoformat(timespec='minutes')} {exc}"[:200]
        if old:
            write_json_atomic(CACHE_PATH, old)
        return f"forecast not updated: {exc}"
    data["error"] = ""
    write_json_atomic(CACHE_PATH, data)
    for day, kwh in data["days"].items():
        day_watts = [[t, w] for t, w in data["watts"] if datetime.fromtimestamp(t).date().isoformat() == day]
        history.store_forecast(day, kwh, day_watts)
    return "forecast updated: " + ", ".join(f"{d} {k:.1f} kWh" for d, k in sorted(data["days"].items()))


def start_background(load_config: Any) -> None:
    """Hourly refresh in a daemon thread; the reader loop never waits on the network."""
    def run() -> None:
        while True:
            try:
                note = refresh(load_config())
                if note:
                    print(note, flush=True)
            except Exception as exc:
                print(f"forecast thread: {exc}", flush=True)
            time.sleep(300)
    threading.Thread(target=run, daemon=True, name="forecast").start()


def summary() -> dict[str, Any]:
    """For the dashboard: today's and tomorrow's kWh and today's hourly watts."""
    data = cached()
    today = datetime.now().date()
    days = data.get("days") or {}
    key_today, key_tomorrow = today.isoformat(), (today.fromordinal(today.toordinal() + 1)).isoformat()
    return {
        "today_kwh": days.get(key_today), "tomorrow_kwh": days.get(key_tomorrow),
        "today_watts": [[t, w] for t, w in (data.get("watts") or []) if datetime.fromtimestamp(t).date() == today],
        "fetched": data.get("fetched"), "error": data.get("error", ""),
        "enabled": CACHE_PATH.exists() or bool(days),
    }
