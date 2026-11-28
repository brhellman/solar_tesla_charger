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
sun          forecast.solar, times a per-hour correction learned from how the
             forecast compared with the panels over the last two weeks. Without a
             forecast, the median of the last two weeks by hour. Either way, today's
             remainder is scaled by how today has gone so far. Slots where a full
             battery throttled the panels are left out of all of it.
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
from datetime import datetime, timedelta
from typing import Any

import forecast
import history
from common import HERE, load_json, write_json_atomic

MODEL_PATH = HERE / "topoff_model.json"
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
    model: dict[str, Any] = {"learned": now, "nominal_wh": round(nominal)}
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
    if now - float(saved.get("learned") or 0) < max_age and saved.get("nominal_wh") == round(nominal_wh(config)):
        return saved
    fresh = learn(config, now)
    try:
        write_json_atomic(MODEL_PATH, fresh)
    except OSError:
        pass
    return fresh


# ---------------------------------------------------------------- the estimate


def _today_ratio(m: dict[str, Any], watts: list[list[float]], now: float) -> float:
    """How today's sun is going against what was expected for it so far (1.0 = as expected)."""
    if not history.DB_PATH.exists():
        return 1.0
    midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    with history._connect(readonly=True) as conn:
        rows = _rows(conn, midnight, now)
    a = f = 0.0
    for r in rows:
        if r["soc"] is None or r["soc"] >= THROTTLE_SOC:
            continue
        exp = _expected_pv(m, watts, r["t"] + r["secs"] / 2, r["hour"])
        a += r["pv"] * r["secs"] / 3600
        f += exp * r["secs"] / 3600
    if f < 50:
        return 1.0
    weight = f / (f + 1500)  # an hour of decent sun before today's own ratio counts for much
    return min(max(1 + (a / f - 1) * weight, 0.2), 2.0)


def _expected_pv(m: dict[str, Any], watts: list[list[float]], t: float, hour: int) -> float:
    f = interp(watts, t) if watts else None
    if f is not None:
        return f * (m.get("pv_ratio_by_hour") or [1.0] * 24)[hour]
    return float((m.get("pv_typical") or [0] * 24)[hour])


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
    out["rate_w"] = round(live)
    car_w = float(status.get("car_watts") or 0) if status.get("charging") else 0.0
    load_now = max(0.0, float(state.get("load_watts") or 0) - car_w)
    grid_now = bool(state.get("grid_active")) and live > 300
    grid_rate = float(m.get("grid_rate") or 0) or None
    max_charge = float(m.get("max_charge") or 0) or k * 100 / 2  # 0.5 C without history
    taper_cap = 2 * k / (float(m.get("taper_minutes") or 20) / 60)  # the last 2 % take the learned taper time
    keep = float(status.get("keep_watts") or 480)
    gain = float(m.get("gain") or 1.0)
    array_cap = array_watts(config) * 0.95
    ratio_today = _today_ratio(m, watts, now)
    out["sun_today_ratio"] = round(ratio_today, 2)
    loads = m.get("load_by_hour") or [load_now] * 24
    a, b, idle_night = float(m.get("loss_a", 60)), float(m.get("loss_b", 0.08)), float(m.get("loss_night", 50))
    start_soc = m.get("grid_start_soc")
    midnight_tomorrow = (datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp()

    energy, full = soc * k, FULL_SOC * k
    via = "grid" if grid_now else "solar"
    low = (soc, now)
    charge_h = sun_left = 0.0
    eta = grid_at = None
    t = now
    while t < now + HORIZON:
        mid = t + STEP / 2
        hour = datetime.fromtimestamp(mid).hour
        if via != "solar":
            # On the grid charger: what it does now for the first half hour, then its learned rate.
            net = live if (grid_now and mid - now < 1800) or not grid_rate else grid_rate
        else:
            pv = _expected_pv(m, watts, mid, hour)
            if mid < midnight_tomorrow:  # weather now says something about the rest of today, less as the hours pass
                pv *= 1 + (ratio_today - 1) * math.exp(-(mid - now) / (3 * 3600))
            pv = min(pv, array_cap)
            fade = math.exp(-(mid - now) / 3600)
            load = loads[hour] + (load_now - loads[hour]) * fade
            car = car_w if car_w and pv - a - b * pv - load >= keep else 0.0  # the car takes the sun while it lasts
            net = pv - (a + b * pv if pv > 5 else idle_night) - load - car
            if net > 0:
                net *= gain
                if mid < midnight_tomorrow:
                    sun_left += net * STEP / 3600
            blend = max(0.0, 1 - (mid - now) / 1800)  # the next half hour leans on what the battery does now
            net = blend * live + (1 - blend) * net
        net = min(net, max_charge)
        if energy >= 98 * k:
            net = min(net, taper_cap)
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
    out.update(eta=round(eta) if eta else None, via=via, charge_h=round(charge_h, 2), grid_at=round(grid_at) if grid_at else None,
               sun_left_kwh=round(sun_left / 1000, 2), grid_rate_w=round(grid_rate) if grid_rate else None,
               car_first=bool(car_w))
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
