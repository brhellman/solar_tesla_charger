"""How much energy the shed battery still needs to be full, and when it should get there.

Every number the estimate uses is learned from history.db, not typed in, and the
estimate checks itself against what really happened, so it gets closer over time:

capacity     watt-hours per SOC percent, from charging stretches (energy into the
             battery against the SOC rise). The bank's real size as the inverter's
             SOC sees it, aging included.
losses       what the inverter keeps for itself: a + b x PV by day (fitted), a flat
             idle by night (median). Battery in = PV - load - losses.
load         the shed's own load by hour of day (median of the last week, the car
             left out), blended with what it draws right now for the next hours.
sun          real data first, the forecast as the fallback. A clear-sky model of the
             array (sun position, tilt, azimuth), scaled to the panels' best real
             output, says how clear it is right now from the last quarter hour of PV.
             That nowcast hands over to the baseline (forecast.solar times a learned
             per-hour correction, or without a forecast the median recent day, scaled
             by how today has gone so far) over a handover time learned by replaying
             two weeks of history and keeping the one that predicted the panels best.
             Slots where a full battery throttled the panels are left out of all of it.
             The estimate also says when it would be full if this sun holds, and if
             it fades to the forecast.
grid         the inverter's grid charger rate, and the SOC it switches to the grid at,
             from the times it did; the simulation switches over the same way.
taper        minutes from 98 % to full, from real fills.
gain         the self-check: every 15 minutes the estimate is written down with the
             charging hours it expected. When the battery fills, those are compared
             with the charging hours it really took, and the median ratio corrects
             the charging rate of later estimates.

The reader (sungold_monitor.py) calls tick() every loop; it relearns hourly and
writes an estimate every 15 minutes. The dashboard calls estimate() for the Live tab.
"""

from __future__ import annotations

import json
import math
import sqlite3
import statistics
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import forecast
import history
from common import HERE, load_json, write_json_atomic

MODEL_PATH = HERE / "topoff_model.json"
MODEL_VERSION = 2  # bump when learn() gains or changes a number, so an update relearns at once
LEARN_SECONDS = 3600
RECORD_SECONDS = 900
STEP = 300  # simulation step, seconds
HORIZON = 72 * 3600
FULL_SOC = 99.5
THROTTLE_SOC = 97  # at or above this a full-ish battery may throttle the panels: not a fair PV sample
LEARN_DAYS = 21
GAIN_DAYS = 30

_state = {"learned": 0.0, "recorded": 0.0}


# ---------------------------------------------------------------- helpers


def nominal_wh(config: dict[str, Any]) -> float:
    b = config.get("batteries", {})
    return float(b.get("count") or 1) * float(b.get("amp_hours_each") or 100) * float(b.get("nominal_volts") or 51.2)


def array_watts(config: dict[str, Any]) -> float:
    return sum(kwp for _, _, kwp in forecast.planes(config)) * 1000 or 2000.0


def _trimmed_mean(values: list[float], cut: float = 0.1) -> float:
    """Mean without the top and bottom tenth: energy-true like a mean, but one odd day does not drag it."""
    s = sorted(values)
    n = int(len(s) * cut)
    s = s[n:len(s) - n] or s
    return sum(s) / len(s) if s else 0.0


def _quantile(values: list[float], q: float) -> float:
    s = sorted(values)
    if not s:
        return 0.0
    pos = (len(s) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def interp(watts: list[list[float]], t: float) -> float | None:
    """Forecast watts at t from [[epoch, w], ...], or None where the forecast does not reach."""
    if not watts or t < watts[0][0] - 3600 or t > watts[-1][0] + 3600:
        return None
    if t <= watts[0][0] or t >= watts[-1][0]:
        return 0.0
    lo, hi = 0, len(watts) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if watts[mid][0] <= t:
            lo = mid
        else:
            hi = mid
    (t0, w0), (t1, w1) = watts[lo], watts[hi]
    if t1 - t0 > 3 * 3600:  # a gap (overnight between two days): no sun
        return 0.0
    return float(w0 + (w1 - w0) * (t - t0) / (t1 - t0))


def _rows(conn: sqlite3.Connection, since: float, until: float) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute(
        "SELECT t, secs, pv_wh, load_wh, grid_secs, batt_in_wh, batt_out_wh, soc, soc_min, car_wh"
        " FROM samples WHERE t >= ? AND t + secs <= ? AND secs > 200 ORDER BY t", (int(since), until)):
        f = 3600 / r["secs"]
        out.append({
            "t": r["t"], "secs": r["secs"], "pv": (r["pv_wh"] or 0) * f, "load": (r["load_wh"] or 0) * f,
            "car": (r["car_wh"] or 0) * f, "net": ((r["batt_in_wh"] or 0) - (r["batt_out_wh"] or 0)) * f,
            "grid": (r["grid_secs"] or 0) >= r["secs"] / 2, "soc": r["soc"], "soc_min": r["soc_min"],
            "hour": datetime.fromtimestamp(r["t"] + r["secs"] / 2).hour,
        })
    return out


def _fit_line(xs: list[float], ys: list[float]) -> tuple[float, float] | None:
    n = len(xs)
    if n < 30:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx < n * 100 ** 2:  # PV hardly varied: no slope to see
        return None
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    return my - b * mx, b


# ---------------------------------------------------------------- learning


def fills(rows: list[dict[str, Any]]) -> list[float]:
    """Times the battery got full: first slot at FULL_SOC or more after being under THROTTLE_SOC."""
    out, armed = [], False
    for r in rows:
        if r["soc"] is None:
            continue
        if r["soc"] < THROTTLE_SOC:
            armed = True
        elif armed and r["soc"] >= FULL_SOC:
            out.append(r["t"] + r["secs"] / 2)
            armed = False
    return out


def learn(config: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """Every model number from history.db, each with how many samples it rests on."""
    now = time.time() if now is None else now
    nominal = nominal_wh(config)
    model: dict[str, Any] = {"learned": now, "nominal_wh": round(nominal), "version": MODEL_VERSION}
    if not history.DB_PATH.exists():
        return model
    with history._connect() as conn:  # not readonly: the topoff table may need creating
        rows = _rows(conn, now - LEARN_DAYS * 86400, now)
        fc_days = {r["day"]: json.loads(r["watts"] or "[]") for r in conn.execute(
            "SELECT day, watts FROM forecast WHERE day >= ?", ((datetime.fromtimestamp(now) - timedelta(days=14)).date().isoformat(),))}
        preds = [dict(r) for r in conn.execute("SELECT * FROM topoff WHERE t >= ? ORDER BY t", (int(now - GAIN_DAYS * 86400),))]
        model.update(_capacity(rows, nominal))
        model.update(_losses(rows))
        model.update(_load_profile(rows, now))
        model.update(_pv(rows, fc_days, now))
        model.update(_clear_scale(rows, config))
        model.update(_persistence(rows, config, model, fc_days, now))
        model.update(_grid(rows))
        model.update(_taper(rows))
        full_times = fills(rows)
        model["fills"] = len(full_times)
        model.update(_score(conn, rows, preds, full_times))
    return model


def _capacity(rows: list[dict[str, Any]], nominal: float) -> dict[str, Any]:
    """Wh per SOC point over charging stretches, stopping each before the SOC nears 100 (it sticks there)."""
    energy = points = 0.0
    run: list[dict[str, Any]] = []

    def close() -> None:
        nonlocal energy, points
        if len(run) >= 3 and run[-1]["soc"] - run[0]["soc"] >= 5:
            # SOC is the slot's average, so the energy between the first and last averages is
            # half of the first and last slots plus all of the ones between.
            wh = sum(r["net"] * r["secs"] / 3600 for r in run[1:-1]) + (run[0]["net"] * run[0]["secs"] + run[-1]["net"] * run[-1]["secs"]) / 7200
            energy += wh
            points += run[-1]["soc"] - run[0]["soc"]
        run.clear()

    for r in rows:
        ok = r["net"] > 100 and r["soc"] is not None and r["soc"] <= 98
        if ok and run and r["t"] - run[-1]["t"] > 600:
            close()
        if ok:
            run.append(r)
        else:
            close()
    close()
    default = nominal / 100
    if points < 15:
        return {"wh_per_pct": round(default, 1), "wh_per_pct_points": round(points)}
    k = min(max(energy / points, default * 0.6), default * 1.4)
    return {"wh_per_pct": round(k, 1), "wh_per_pct_points": round(points)}


def _losses(rows: list[dict[str, Any]]) -> dict[str, Any]:
    day = [r for r in rows if not r["grid"] and r["pv"] > 50 and r["soc"] is not None and r["soc"] < THROTTLE_SOC]
    xs, ys = [r["pv"] for r in day], [r["pv"] - r["load"] - r["net"] for r in day]
    fit = _fit_line(xs, ys)
    if fit:  # once more without the outliers (a reading caught mid-change)
        res = [y - (fit[0] + fit[1] * x) for x, y in zip(xs, ys)]
        mad = statistics.median(abs(e) for e in res) or 1.0
        keep = [(x, y) for x, y, e in zip(xs, ys, res) if abs(e) <= 4 * mad]
        fit = _fit_line([k[0] for k in keep], [k[1] for k in keep]) or fit
    night = [-r["net"] - r["load"] for r in rows if not r["grid"] and r["pv"] < 5 and r["net"] < 0]
    out: dict[str, Any] = {"loss_day_samples": len(day), "loss_night_samples": len(night)}
    out["loss_a"], out["loss_b"] = (round(min(max(fit[0], 0.0), 400.0), 1), round(min(max(fit[1], 0.0), 0.4), 3)) if fit else (60.0, 0.08)
    out["loss_night"] = round(min(max(statistics.median(night), 0.0), 300.0), 1) if len(night) >= 30 else 50.0
    return out


def _load_profile(rows: list[dict[str, Any]], now: float) -> dict[str, Any]:
    recent = [r for r in rows if r["t"] >= now - 7 * 86400]
    by_hour: dict[int, list[float]] = {}
    for r in recent:
        by_hour.setdefault(r["hour"], []).append(max(0.0, r["load"] - r["car"]))
    every = [v for vals in by_hour.values() for v in vals]
    overall = _trimmed_mean(every) if every else 60.0
    return {"load_by_hour": [round(_trimmed_mean(by_hour[h]), 1) if len(by_hour.get(h, [])) >= 6 else round(overall, 1) for h in range(24)],
            "load_samples": len(every)}


def _pv(rows: list[dict[str, Any]], fc_days: dict[str, list[list[float]]], now: float) -> dict[str, Any]:
    """The typical PV by hour (no forecast) and how the forecast compares with the panels by hour."""
    fair = [r for r in rows if r["t"] >= now - 14 * 86400 and r["soc"] is not None and r["soc"] < THROTTLE_SOC]
    days: dict[tuple[str, int], list[float]] = {}
    for r in fair:
        days.setdefault((datetime.fromtimestamp(r["t"]).date().isoformat(), r["hour"]), []).append(r["pv"])
    by_hour: dict[int, list[float]] = {}
    for (_, h), vals in days.items():
        if len(vals) >= 6:  # half an hour or more of fair samples in that hour
            by_hour.setdefault(h, []).append(sum(vals) / len(vals))
    out: dict[str, Any] = {
        "pv_typical": [round(_quantile(by_hour.get(h, []), 0.5)) for h in range(24)],
        "pv_sunny": [round(_quantile(by_hour.get(h, []), 0.8)) for h in range(24)],
        "pv_days": len({d for d, _ in days}),
    }
    actual = {h: 0.0 for h in range(24)}
    predicted = {h: 0.0 for h in range(24)}
    for r in fair:
        watts = fc_days.get(datetime.fromtimestamp(r["t"]).date().isoformat())
        f = interp(watts, r["t"] + r["secs"] / 2) if watts else None
        if f is None:
            continue
        actual[r["hour"]] += r["pv"] * r["secs"] / 3600
        predicted[r["hour"]] += f * r["secs"] / 3600
    a_all, f_all = sum(actual.values()), sum(predicted.values())
    overall = min(max(a_all / f_all, 0.2), 1.5) if f_all > 2000 else 1.0
    prior = 2000.0  # Wh of forecast that a single hour needs before its own ratio outweighs the overall one
    out["pv_ratio"] = round(overall, 3)
    out["pv_ratio_by_hour"] = [round(min(max((actual[h] + prior * overall) / (predicted[h] + prior), 0.1), 1.6), 3) for h in range(24)]
    out["pv_ratio_wh"] = round(f_all)
    return out


def _grid(rows: list[dict[str, Any]]) -> dict[str, Any]:
    charging = [r for r in rows if r["grid"] and r["net"] > 500 and r["soc"] is not None and r["soc"] < 95]
    starts, prev = [], None
    for r in rows:
        on = r["grid"] and r["net"] > 500
        if on and not (prev and prev["grid"] and prev["net"] > 500) and r["soc_min"] is not None:
            starts.append(r["soc_min"])
        prev = r
    nets = [r["net"] for r in rows if r["net"] > 0]
    return {
        "grid_rate": round(statistics.median(r["net"] for r in charging)) if len(charging) >= 6 else None,
        "grid_start_soc": round(statistics.median(starts), 1) if starts else None,
        "grid_charges": len(starts),
        "max_charge": round(_quantile(nets, 0.99)) if len(nets) >= 50 else None,
    }


def _taper(rows: list[dict[str, Any]]) -> dict[str, Any]:
    minutes, start = [], None
    for r in rows:
        if r["soc"] is None:
            continue
        if r["soc"] < 98:
            start = None if r["soc"] < 97 or r["net"] <= 50 else start
            continue
        if start is None and r["net"] > 50:
            start = r["t"]
        if start is not None and r["soc"] >= FULL_SOC:
            m = (r["t"] - start) / 60
            if m <= 240:
                minutes.append(m)
            start = None
    return {"taper_minutes": round(min(max(statistics.median(minutes), 5), 120)) if minutes else 20, "taper_fills": len(minutes)}


HORIZON_BUCKETS = (("near", 0, 3), ("mid", 3, 12), ("far", 12, 72))  # hours ahead the estimate looked


def bucket(hours_ahead: float) -> str:
    return next((name for name, lo, hi in HORIZON_BUCKETS if lo <= hours_ahead < hi), "far")


def _score(conn: sqlite3.Connection, rows: list[dict[str, Any]], preds: list[dict[str, Any]], full_times: list[float]) -> dict[str, Any]:
    """Check old estimates against the fills that came after them: how far off they were, by how far
    ahead they looked, and the correction to the solar charging rate that would have made them right."""
    per_fill: dict[float, list[float]] = {}
    errors: dict[str, list[float]] = {name: [] for name, _, _ in HORIZON_BUCKETS}
    grid_slots = [r["t"] for r in rows if r["grid"]]
    for p in preds:
        after = [f for f in full_times if f > p["t"]]
        if not after or after[0] - p["t"] > HORIZON:
            continue
        full_at = after[0]
        if p.get("full_at") != full_at:
            conn.execute("UPDATE topoff SET full_at = ? WHERE t = ?", (full_at, p["t"]))
        if p["eta"] is None or p.get("via") == "grid_auto":
            # When the inverter will give up and take the grid hinges on the bottom of the SOC scale, which
            # this inverter re-syncs from the voltage at rest (it jumps). Shown as an "if", never scored.
            continue
        ahead = (p["eta"] - p["t"]) / 3600
        errors[bucket(ahead)].append((p["eta"] - full_at) / 60)
        # The rate correction learns from near estimates of the sun alone. Further out, the weather
        # decides, and solar fills only happen on good days, so far estimates would always look too
        # slow and teach the wrong lesson. A grid fill (automatic or a fast charge) says nothing about
        # the panels either.
        if (p.get("via") != "solar" or not p.get("charge_h") or ahead >= 3 or full_at - p["t"] >= 3 * 3600
                or any(p["t"] <= g < full_at for g in grid_slots)):
            continue
        actual_h = sum(r["secs"] for r in rows if p["t"] <= r["t"] < full_at and r["net"] > 50) / 3600
        if actual_h < 1 / 3:
            continue  # too close to full to say anything about the rate
        per_fill.setdefault(full_at, []).append((p.get("gain") or 1.0) * p["charge_h"] / actual_h)
    conn.commit()
    out: dict[str, Any] = {"scored_fills": len(per_fill), "scored": sum(len(v) for v in per_fill.values())}
    if per_fill:
        # One vote per fill (a slow fill would otherwise outvote a quick one by having more estimates),
        # and few fills lean toward no correction at all.
        raw = statistics.median(statistics.median(v) for v in per_fill.values())
        n = len(per_fill)
        out["gain"] = round(min(max(1 + (raw - 1) * n / (n + 2), 0.5), 1.5), 3)
    else:
        out["gain"] = 1.0
    out["accuracy"] = {name: {"typical_min": round(statistics.median(abs(e) for e in errs)), "bias_min": round(statistics.median(errs)), "n": len(errs)}
                       for name, errs in errors.items() if len(errs) >= 4}
    return out


def model(config: dict[str, Any], now: float | None = None, max_age: float = 2 * LEARN_SECONDS) -> dict[str, Any]:
    """The saved model, relearned when it is older than max_age (or from a different bank size)."""
    now = time.time() if now is None else now
    saved = load_json(MODEL_PATH, {}) or {}
    if (now - float(saved.get("learned") or 0) < max_age and saved.get("nominal_wh") == round(nominal_wh(config))
            and saved.get("version") == MODEL_VERSION):
        return saved
    fresh = learn(config, now)
    try:
        write_json_atomic(MODEL_PATH, fresh)
    except OSError:
        pass
    return fresh


# ---------------------------------------------------------------- the estimate


# ---------------------------------------------------------------- the sun: clear sky, forecast, now


def sun_position(lat: float, lon: float, t: float) -> tuple[float, float]:
    """(elevation, azimuth) in degrees, azimuth from north clockwise (NOAA approximation)."""
    stamp = datetime.fromtimestamp(t, tz=timezone.utc)
    minutes = stamp.hour * 60 + stamp.minute + stamp.second / 60
    gamma = 2 * math.pi / 365 * (stamp.timetuple().tm_yday - 1 + (stamp.hour - 12) / 24)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(gamma) - 0.032077 * math.sin(gamma)
                       - 0.014615 * math.cos(2 * gamma) - 0.040849 * math.sin(2 * gamma))
    decl = (0.006918 - 0.399912 * math.cos(gamma) + 0.070257 * math.sin(gamma) - 0.006758 * math.cos(2 * gamma)
            + 0.000907 * math.sin(2 * gamma) - 0.002697 * math.cos(3 * gamma) + 0.00148 * math.sin(3 * gamma))
    ha = math.radians((minutes + eqtime + 4 * lon) / 4 - 180)
    phi = math.radians(lat)
    cos_zen = max(-1.0, min(1.0, math.sin(phi) * math.sin(decl) + math.cos(phi) * math.cos(decl) * math.cos(ha)))
    az = (math.degrees(math.atan2(math.sin(ha), math.cos(ha) * math.sin(phi) - math.tan(decl) * math.cos(phi))) + 180) % 360
    return 90 - math.degrees(math.acos(cos_zen)), az


def clear_sky(config: dict[str, Any], t: float) -> float:
    """What the array would make at t under a clear sky, before the learned scale: the sun's
    beam on each panel plane through the air mass, plus a little diffuse light. 0 at night."""
    site = config.get("site", {})
    lat, lon = float(site.get("latitude") or 0), float(site.get("longitude") or 0)
    if abs(lat) < 0.01 and abs(lon) < 0.01:
        return 0.0
    elev, az = sun_position(lat, lon, t)
    if elev <= 1:
        return 0.0
    e = math.radians(elev)
    air_mass = 1 / (math.sin(e) + 0.50572 * (elev + 6.07995) ** -1.6364)
    beam = 1353 * 0.7 ** (air_mass ** 0.678)
    total = 0.0
    for tilt, az_fs, kwp in forecast.planes(config):  # forecast.solar azimuth: 0 = south
        tl = math.radians(tilt)
        cos_inc = math.sin(e) * math.cos(tl) + math.cos(e) * math.sin(tl) * math.cos(math.radians(az - (az_fs + 180)))
        total += kwp * (beam * max(cos_inc, 0.0) + 0.1 * beam * (1 + math.cos(tl)) / 2)
    return total


def _baseline(m: dict[str, Any], watts: list[list[float]], t: float, hour: int) -> float:
    """The sun expected at t before looking at today: forecast x learned correction, else the typical recent day."""
    f = interp(watts, t) if watts else None
    if f is not None:
        return f * (m.get("pv_ratio_by_hour") or [1.0] * 24)[hour]
    return float((m.get("pv_typical") or [0] * 24)[hour])


def _today_adj(actual: float, expected: float, sun_hours: float) -> float:
    """Today against its baseline so far, trusted more with every hour of daylight seen (1.0 = as expected)."""
    if expected < 20 or sun_hours <= 0:
        return 1.0
    weight = sun_hours / (sun_hours + 1.5)
    return min(max(1 + (actual / expected - 1) * weight, 0.1), 5.0)


def _clear_scale(rows: list[dict[str, Any]], config: dict[str, Any]) -> dict[str, Any]:
    """How the panels' best real output compares with the clear-sky model: 95th percentile of
    PV / clear sky over fair slots, which takes in panel derating, dirt and shade."""
    ratios = []
    for r in rows:
        if r["soc"] is None or r["soc"] >= THROTTLE_SOC:
            continue
        cs = clear_sky(config, r["t"] + r["secs"] / 2)
        if cs > 200:
            ratios.append(r["pv"] / cs)
    scale = min(max(_quantile(ratios, 0.95), 0.3), 1.3) if len(ratios) >= 60 else 0.8
    return {"clear_scale": round(scale, 3), "clear_samples": len(ratios)}


TAUS = (0.0, 0.25, 0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 6.0, math.inf)  # hours; 0 = forecast only, inf = "the sun now holds"


def _persistence(rows: list[dict[str, Any]], config: dict[str, Any], m: dict[str, Any],
                 fc_days: dict[str, list[list[float]]], now: float) -> dict[str, Any]:
    """Learn how long the sun right now says more than the forecast does. Replays the last two weeks:
    from every half hour of daylight, predicts the next 6 hours for each handover time and keeps the
    one that came closest to what the panels really made."""
    by_t = {r["t"]: r for r in rows}
    scale = float(m.get("clear_scale") or 0.8)
    fair = lambda r: r is not None and r["soc"] is not None and r["soc"] < THROTTLE_SOC  # noqa: E731
    cs_cache: dict[int, float] = {}

    def cs(t: int) -> float:
        if t not in cs_cache:
            cs_cache[t] = scale * clear_sky(config, t + 150)
        return cs_cache[t]

    def base(r: dict[str, Any]) -> float:
        return _baseline(m, fc_days.get(datetime.fromtimestamp(r["t"]).date().isoformat()) or [], r["t"] + r["secs"] / 2, r["hour"])

    err = {tau: 0.0 for tau in TAUS}
    origins = 0
    day_sums: dict[str, list[float]] = {}  # day -> [actual Wh, baseline Wh, sun hours] so far, for the today adjustment
    for r in rows:
        day = datetime.fromtimestamp(r["t"]).date().isoformat()
        sums = day_sums.setdefault(day, [0.0, 0.0, 0.0])
        if fair(r) and cs(r["t"]) > 0:
            sums[0] += r["pv"] * r["secs"] / 3600
            sums[1] += base(r) * r["secs"] / 3600
            sums[2] += r["secs"] / 3600 if cs(r["t"]) > 150 else 0.0
        if r["t"] < now - 14 * 86400 or r["t"] % 1800 or not fair(r) or cs(r["t"]) < 150:
            continue
        recent = [x for x in (by_t.get(r["t"] - 600), by_t.get(r["t"] - 300), r) if fair(x)]
        kt = min(sum(x["pv"] for x in recent) / sum(max(cs(x["t"]), 1.0) for x in recent), 1.2)
        adj = _today_adj(*sums)
        scored = False
        for j in range(3, 73, 3):
            x = by_t.get(r["t"] + j * 300)
            if not fair(x) or cs(x["t"]) <= 0 or datetime.fromtimestamp(x["t"]).date().isoformat() != day:
                continue
            h = j * 300 / 3600
            b = base(x) * (1 + (adj - 1) * math.exp(-h / 3))
            now_pv = cs(x["t"]) * kt
            for tau in TAUS:
                w = 0.0 if tau == 0 else 1.0 if tau == math.inf else math.exp(-h / tau)
                err[tau] += abs(w * now_pv + (1 - w) * b - x["pv"])
            scored = True
        origins += scored
    out: dict[str, Any] = {"nowcast_origins": origins}
    if origins < 40:
        out["persistence_h"] = 1.5
        return out
    best = min(TAUS, key=lambda tau: err[tau])
    out["persistence_h"] = 99.0 if best == math.inf else best
    # How much better the blend predicted than the forecast alone (1.0 = no better), for the record.
    out["nowcast_gain"] = round(err[0.0] / err[best], 2) if err[best] else 1.0
    return out


def _sun_now(config: dict[str, Any], m: dict[str, Any], watts: list[list[float]], state: dict[str, Any], now: float) -> dict[str, Any]:
    """Today's rows and the live reading: how today has gone against its baseline, and how clear it is right now."""
    rows: list[dict[str, Any]] = []
    if history.DB_PATH.exists():
        midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with history._connect(readonly=True) as conn:
            rows = _rows(conn, midnight, now)
    scale = float(m.get("clear_scale") or 0.8)
    actual = expected = sun_h = 0.0
    for r in rows:
        if r["soc"] is None or r["soc"] >= THROTTLE_SOC:
            continue
        mid = r["t"] + r["secs"] / 2
        if clear_sky(config, mid) <= 0:
            continue
        actual += r["pv"] * r["secs"] / 3600
        expected += _baseline(m, watts, mid, r["hour"]) * r["secs"] / 3600
        sun_h += r["secs"] / 3600 if scale * clear_sky(config, mid) > 150 else 0.0
    out: dict[str, Any] = {"adj": _today_adj(actual, expected, sun_h), "kt": None}
    soc = state.get("battery_soc")
    cs_now = scale * clear_sky(config, now)
    pv_now = state.get("pv_watts")
    if pv_now is not None and cs_now > 100 and soc is not None and float(soc) < THROTTLE_SOC:
        # The last quarter hour and this reading, so one bright or dark minute does not swing it.
        recent = [r["pv"] for r in rows if r["t"] >= now - 900 and r["soc"] is not None and r["soc"] < THROTTLE_SOC] + [float(pv_now)]
        out["kt"] = min(sum(recent) / len(recent) / cs_now, 1.2)
    out.update(pv_now=float(pv_now or 0), clear_now=cs_now, base_now=_baseline(m, watts, now, datetime.fromtimestamp(now).hour) * out["adj"])
    return out


# ---------------------------------------------------------------- the estimate


def _simulate(p: dict[str, Any], mode: str) -> dict[str, Any]:
    """Step the battery forward. mode: "best" (the sun now handing over to the forecast at the learned
    rate), "holds" (this sun lasts the rest of today) or "fades" (the corrected forecast from now on)."""
    m, now, k = p["m"], p["now"], p["k"]
    a, b, idle_night = float(m.get("loss_a", 60)), float(m.get("loss_b", 0.08)), float(m.get("loss_night", 50))
    tau = float(m.get("persistence_h") or 1.5)
    kt, adj = p["sun"]["kt"], p["sun"]["adj"]
    loads = m.get("load_by_hour") or [p["load_now"]] * 24
    start_soc, grid_rate = m.get("grid_start_soc"), p["grid_rate"]
    energy, full = p["soc"] * p["k"], FULL_SOC * k
    via = "grid" if p["grid_now"] else "solar"
    low = (p["soc"], now)
    charge_h = sun_left = 0.0
    eta = grid_at = None
    t = now
    while t < now + HORIZON:
        mid = t + STEP / 2
        hour = datetime.fromtimestamp(mid).hour
        today = mid < p["midnight"]
        if via != "solar":
            # On the grid charger: what it does now for the first half hour, then its learned rate.
            net = p["live"] if (p["grid_now"] and mid - now < 1800) or not grid_rate else grid_rate
        else:
            h = (mid - now) / 3600
            pv = _baseline(m, p["watts"], mid, hour)
            if today and mode != "fades":  # today so far says something about the rest of today, less as the hours pass
                pv *= 1 + (adj - 1) * math.exp(-h / 3)
            if kt is not None and today and mode != "fades":
                w = 1.0 if mode == "holds" else math.exp(-h / tau)
                pv = w * kt * p["scale"] * clear_sky(p["config"], mid) + (1 - w) * pv
            pv = min(pv, p["array_cap"])
            load = loads[hour] + (p["load_now"] - loads[hour]) * math.exp(-h)
            car = p["car_w"] if p["car_w"] and pv - a - b * pv - load >= p["keep"] else 0.0  # the car takes the sun while it lasts
            net = pv - (a + b * pv if pv > 5 else idle_night) - load - car
            if net > 0:
                net *= p["gain"]
                if today:
                    sun_left += net * STEP / 3600
            blend = max(0.0, 1 - (mid - now) / 900)  # the next quarter hour leans on what the battery does now
            net = blend * p["live"] + (1 - blend) * net
        net = min(net, p["max_charge"])
        if energy >= 98 * k:
            net = min(net, p["taper_cap"])
        energy = max(0.0, energy + net * STEP / 3600)
        if net > 50:
            charge_h += STEP / 3600
        t += STEP
        if energy / k < low[0]:
            low = (energy / k, t)
        if via == "solar" and start_soc is not None and grid_rate and energy / k <= start_soc:
            via, grid_at = "grid_auto", t  # the inverter switches to the grid and charges, as it has before
        if energy >= full:
            eta = t
            break
    return {"eta": eta, "via": via, "charge_h": charge_h, "grid_at": grid_at, "sun_left": sun_left, "low": low}


def estimate(state: dict[str, Any], status: dict[str, Any], config: dict[str, Any], now: float | None = None,
             m: dict[str, Any] | None = None, watts: list[list[float]] | None = None) -> dict[str, Any]:
    """The top-off estimate for the dashboard. All times epoch seconds, energy kWh, power W."""
    now = time.time() if now is None else now
    m = model(config, now) if m is None else m
    soc = state.get("battery_soc")
    k = float(m.get("wh_per_pct") or nominal_wh(config) / 100)
    out: dict[str, Any] = {"capacity_kwh": round(k * 100 / 1000, 2), "learned": m.get("learned"), "fills": m.get("fills", 0),
                           "scored_fills": m.get("scored_fills", 0), "gain": m.get("gain", 1.0)}
    if soc is None or now - float(state.get("time_epoch") or 0) > 600:
        return {**out, "ok": False}
    soc = float(soc)
    out.update(ok=True, soc=soc, need_kwh=round(max(0.0, 100 - soc) * k / 1000, 2))
    if soc >= FULL_SOC:
        return {**out, "full": True}
    if watts is None:
        watts = forecast.cached().get("watts") or [] if forecast.enabled(config) else []
    out["forecast"] = bool(watts and watts[-1][0] > now)

    volts = float(state.get("battery_volts") or 0)
    live = float(state["charge_watts"]) if state.get("charge_watts") is not None else float(state.get("battery_charge_amps") or 0) * volts
    live -= float(state.get("battery_discharge_amps") or 0) * volts
    car_w = float(status.get("car_watts") or 0) if status.get("charging") else 0.0
    grid_rate = float(m.get("grid_rate") or 0) or None
    sun = _sun_now(config, m, watts, state, now)
    p = {
        "m": m, "now": now, "k": k, "soc": soc, "watts": watts, "config": config, "live": live, "car_w": car_w,
        "load_now": max(0.0, float(state.get("load_watts") or 0) - car_w),
        "grid_now": bool(state.get("grid_active")) and live > 300, "grid_rate": grid_rate,
        "max_charge": float(m.get("max_charge") or 0) or k * 100 / 2,  # 0.5 C without history
        "taper_cap": 2 * k / (float(m.get("taper_minutes") or 20) / 60),  # the last 2 % take the learned taper time
        "keep": float(status.get("keep_watts") or 480), "gain": float(m.get("gain") or 1.0),
        "array_cap": array_watts(config) * 0.95, "scale": float(m.get("clear_scale") or 0.8), "sun": sun,
        "midnight": (datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp(),
    }
    best = _simulate(p, "best")
    eta, via, charge_h = best["eta"], best["via"], best["charge_h"]
    out.update(rate_w=round(live), eta=round(eta) if eta else None, via=via, charge_h=round(charge_h, 2),
               grid_at=round(best["grid_at"]) if best["grid_at"] else None, sun_left_kwh=round(best["sun_left"] / 1000, 2),
               grid_rate_w=round(grid_rate) if grid_rate else None, car_first=bool(car_w),
               sun_today_ratio=round(sun["adj"], 2), pv_now=round(sun["pv_now"]), pv_expected_now=round(sun["base_now"]),
               persistence_h=float(m.get("persistence_h") or 1.5))
    if sun["kt"] is not None:
        out["clearness"] = round(sun["kt"], 2)
        if via == "solar":
            # The two ends of the weather: this sun lasting all afternoon, and the forecast taking over now.
            holds, fades = _simulate(p, "holds"), _simulate(p, "fades")
            out["eta_holds"] = round(holds["eta"]) if holds["eta"] and holds["via"] == "solar" else None
            out["eta_fades"] = round(fades["eta"]) if fades["eta"] and fades["via"] == "solar" else None
    low = best["low"]
    if low[0] < soc - 1:
        out.update(low_soc=round(low[0]), low_at=round(low[1]))
    if eta:  # how close earlier estimates this far ahead came, once there are some
        acc = (m.get("accuracy") or {}).get(bucket((eta - now) / 3600))
        if acc:
            out["accuracy"] = acc
    if eta and charge_h:
        out["avg_rate_w"] = round((100 - soc) * k / charge_h) if via == "solar" else round(grid_rate or live)
    if grid_rate and via == "solar":
        out["grid_hours"] = round((100 - soc) * k / grid_rate + float(m.get("taper_minutes") or 20) / 60 * 0.5, 2)
    return out


# ---------------------------------------------------------------- for the charger

_losses_cache: dict[str, Any] = {"mtime": None, "m": {}}


def inverter_idle(config: dict[str, Any], pv: float) -> tuple[float, str]:
    """What the inverter keeps for itself at this PV, for the charger's surplus: the learned
    a + b x PV by day and idle by night once the model rests on enough history and is fresh,
    else the configured idle_watts. Returns (watts, how it was found)."""
    fallback = float(config["inverter"]["idle_watts"])
    try:
        mtime = MODEL_PATH.stat().st_mtime
    except OSError:
        return fallback, "configured"
    if mtime != _losses_cache["mtime"]:
        _losses_cache.update(mtime=mtime, m=load_json(MODEL_PATH, {}) or {})
    m = _losses_cache["m"]
    if time.time() - float(m.get("learned") or 0) > 2 * 86400 or int(m.get("loss_day_samples") or 0) < 200 or "loss_a" not in m:
        return fallback, "configured"
    watts = float(m["loss_a"]) + float(m["loss_b"]) * pv if pv > 5 else float(m.get("loss_night") or fallback)
    return watts, "learned"


# ---------------------------------------------------------------- the reader's hook


def record(est: dict[str, Any], now: float) -> None:
    if not est.get("ok") or est.get("full"):
        return
    try:
        with history._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO topoff (t, soc, need_wh, eta, via, gain, charge_h) VALUES (?,?,?,?,?,?,?)",
                         (int(now), est["soc"], round(est["need_kwh"] * 1000), est.get("eta"), est.get("via"), est.get("gain"),
                          est.get("charge_h") if est.get("eta") else None))
    except sqlite3.Error as exc:
        print(f"top-off estimate not stored: {exc}", flush=True)


def tick(state: dict[str, Any], status: dict[str, Any], config: dict[str, Any], now: float | None = None) -> None:
    """Called by the reader every poll: relearn hourly, write an estimate down every 15 minutes."""
    now = time.time() if now is None else now
    if now - _state["recorded"] < RECORD_SECONDS:
        return
    _state["recorded"] = now
    m = model(config, now, max_age=LEARN_SECONDS)
    record(estimate(state, status, config, now, m), now)
