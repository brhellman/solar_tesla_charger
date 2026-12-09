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
from datetime import datetime, timedelta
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


def expected_watts(now: float | None = None) -> float | None:
    """What the array should be making right now by the latest forecast, or None without one.

    The charger uses it to decide whether a bonus trial start is worth it when a full
    battery hides the real PV potential."""
    watts = cached().get("watts") or []
    if not watts:
        return None
    now = time.time() if now is None else now
    before = [(t, w) for t, w in watts if t <= now]
    after = [(t, w) for t, w in watts if t > now]
    if not before or not after:
        return 0.0 if (before and now - before[-1][0] <= 7200) or (after and after[0][0] - now <= 7200) else None
    (t0, w0), (t1, w1) = before[-1], after[0]
    if t1 - t0 > 7200:
        return None
    return float(w0 + (w1 - w0) * (now - t0) / (t1 - t0))


def surplus_wh(base_watts: float, now: float | None = None) -> float | None:
    """Wh the array should still make today above base_watts (what the shed itself draws), by the latest
    forecast; None without one. The charger asks before the battery lends to the car: is there sun left
    to pay it back?"""
    now = time.time() if now is None else now
    if expected_watts(now) is None:
        return None
    end = (datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp()
    total, step, t = 0.0, 600.0, now
    while t < end:
        span = min(step, end - t)
        total += max(0.0, (expected_watts(t + span / 2) or 0.0) - base_watts) * span / 3600
        t += span
    return total


def sun_elevation(lat: float, lon: float, now: float | None = None) -> float:
    """The sun's height above the horizon in degrees (NOAA approximation, good to about a degree).
    Lets the charger know the sun is up when a full battery has throttled the panels."""
    import math
    from datetime import timezone

    stamp = datetime.fromtimestamp(time.time() if now is None else now, tz=timezone.utc)
    minutes = stamp.hour * 60 + stamp.minute + stamp.second / 60
    gamma = 2 * math.pi / 365 * (stamp.timetuple().tm_yday - 1 + (stamp.hour - 12) / 24)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(gamma) - 0.032077 * math.sin(gamma)
                       - 0.014615 * math.cos(2 * gamma) - 0.040849 * math.sin(2 * gamma))
    decl = (0.006918 - 0.399912 * math.cos(gamma) + 0.070257 * math.sin(gamma) - 0.006758 * math.cos(2 * gamma)
            + 0.000907 * math.sin(2 * gamma) - 0.002697 * math.cos(3 * gamma) + 0.00148 * math.sin(3 * gamma))
    hour_angle = math.radians((minutes + eqtime + 4 * lon) / 4 - 180)
    lat_r = math.radians(lat)
    cos_zenith = math.sin(lat_r) * math.sin(decl) + math.cos(lat_r) * math.cos(decl) * math.cos(hour_angle)
    return 90 - math.degrees(math.acos(max(-1.0, min(1.0, cos_zenith))))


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
