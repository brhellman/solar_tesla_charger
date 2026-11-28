"""Checks for topoff.py: it must learn a known battery back out of its history, estimate sensibly,
and correct itself from how its own estimates turned out.

Run from the app folder:  python3 tests/test_topoff.py
"""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
TMP = Path(tempfile.mkdtemp(prefix="solar-topoff-"))
os.environ["SOLAR_RUN_DIR"] = str(TMP / "run")

import history  # noqa: E402
import topoff  # noqa: E402

history.DB_PATH = TMP / "history.db"
history.BACKUP_PATH = TMP / "history.db.bak"
topoff.MODEL_PATH = TMP / "topoff_model.json"

CONFIG = json.loads((HERE / "config.example.json").read_text())
CONFIG["site"]["forecast"] = False

# The made-up shed the history is generated from; learn() has to find these again.
K = 108.0          # Wh per SOC point (a 10.8 kWh bank)
LOSS_A, LOSS_B = 60.0, 0.10
LOSS_NIGHT = 50.0
LOAD = 80.0
GRID_RATE = 2200.0
GRID_AT = 10.0
PEAK = 1800.0
DAY0 = datetime(2027, 3, 1).timestamp()


def sun(t: float, factor: float) -> float:
    hour = datetime.fromtimestamp(t).hour + datetime.fromtimestamp(t).minute / 60
    return max(0.0, math.sin(math.pi * (hour - 7) / 10)) * PEAK * factor if 7 <= hour <= 17 else 0.0


def make_history(days: int = 14, soc: float = 50.0, sunfn=None, weather=None) -> float:
    """Write `days` of 5-minute rows; returns the time after the last row."""
    history.DB_PATH.unlink(missing_ok=True)
    for extra in ("-wal", "-shm"):
        Path(str(history.DB_PATH) + extra).unlink(missing_ok=True)
    history._schema_ready.clear()
    weather = weather or [1.0, 0.05, 0.05, 0.05, 0.05, 0.9, 0.5]  # a cloudy stretch, so the grid charger runs
    sunfn = sunfn or sun
    rows, grid = [], False
    t = DAY0
    while t < DAY0 + days * 86400:
        mid = t + 150
        pv = sunfn(mid, weather[int((t - DAY0) // 86400) % len(weather)])
        if soc <= GRID_AT:
            grid = True
        if grid:
            net = GRID_RATE
        else:
            net = pv - (LOSS_A + LOSS_B * pv if pv > 5 else LOSS_NIGHT) - LOAD
        if soc >= 100 and net > 0:
            pv, net = (LOAD + LOSS_A) / (1 - LOSS_B), 0.0  # full: the inverter throttles the panels to the load
        before = soc
        soc = min(100.0, max(0.0, soc + net * 300 / 3600 / K))
        if grid and soc >= 100:
            grid = False
        rows.append((int(t), datetime.fromtimestamp(t).date().isoformat(), 300.0, pv * 300 / 3600, pv * 300 / 3600, LOAD * 300 / 3600,
                     GRID_RATE * 300 / 3600 if grid else 0.0, 300.0 if grid else 0.0, max(net, 0) * 300 / 3600, max(-net, 0) * 300 / 3600,
                     round((before + soc) / 2, 1), round(min(before, soc), 1), 0.0, 53.0))
        t += 300
    with history._connect() as conn:
        conn.executemany(
            "INSERT INTO samples (t, day, secs, pv1_wh, pv_wh, load_wh, grid_wh, grid_secs, batt_in_wh, batt_out_wh, soc, soc_min, car_wh, batt_v)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    return t


def state(soc: float, net: float, now: float, load: float = LOAD) -> dict:
    return {"battery_soc": soc, "battery_volts": 53.0, "charge_watts": max(net, 0), "battery_discharge_amps": max(-net, 0) / 53,
            "load_watts": load, "grid_active": False, "time_epoch": now}


def test_interp() -> None:
    w = [[1000, 0], [4600, 1000], [8200, 0]]
    assert topoff.interp(w, 2800) == 500 and topoff.interp(w, 4600) == 1000
    assert topoff.interp(w, 100) == 0.0 and topoff.interp(w, -5000) is None and topoff.interp([], 10) is None


def test_learns_the_battery_back() -> None:
    end = make_history()
    m = topoff.learn(CONFIG, end)
    assert abs(m["wh_per_pct"] - K) / K < 0.05, m["wh_per_pct"]
    assert abs(m["loss_a"] - LOSS_A) < 15 and abs(m["loss_b"] - LOSS_B) < 0.02, (m["loss_a"], m["loss_b"])
    assert abs(m["loss_night"] - LOSS_NIGHT) < 5, m["loss_night"]
    assert all(abs(v - LOAD) < 5 for v in m["load_by_hour"]), m["load_by_hour"]
    assert m["grid_charges"] >= 1 and abs(m["grid_rate"] - GRID_RATE) < 50 and m["grid_start_soc"] <= GRID_AT + 1, m
    assert max(m["pv_sunny"]) > 1000 and m["pv_typical"][2] == 0  # sun by day (on good days), none at 2 AM
    assert m["fills"] >= 2 and m["gain"] == 1.0  # nothing estimated yet, so nothing to correct


def test_estimate_close_to_the_real_fill() -> None:
    """From a mid-morning SOC on a sunny day, the estimate should land near when the made-up shed fills."""
    end = make_history()
    m = topoff.learn(CONFIG, end)
    now = DAY0 + 14 * 86400 + 10 * 3600  # 10 AM on a day like day 0 (weather factor 1.0)
    soc = 70.0
    pv = sun(now, 1.0)
    net = pv - LOSS_A - LOSS_B * pv - LOAD
    # The truth, stepping the same physics forward.
    truth, e, t = None, soc, now
    while t < now + 86400:
        p = sun(t + 150, 1.0)
        e += (p - (LOSS_A + LOSS_B * p if p > 5 else LOSS_NIGHT) - LOAD) * 300 / 3600 / K
        t += 300
        if e >= topoff.FULL_SOC:
            truth = t
            break
    m["pv_typical"] = [round(sun(DAY0 + h * 3600 + 1800, 1.0)) for h in range(24)]  # a sunny-day profile, as the forecast would give
    est = topoff.estimate(state(soc, net, now), {}, CONFIG, now, m, [])
    assert est["ok"] and est["via"] == "solar" and est["eta"], est
    assert abs(est["need_kwh"] - 30 * K / 1000) < 0.05
    assert truth and abs(est["eta"] - truth) <= 30 * 60, (datetime.fromtimestamp(est["eta"]), datetime.fromtimestamp(truth))


def test_full_stale_and_grid() -> None:
    end = make_history()
    m = topoff.learn(CONFIG, end)
    assert topoff.estimate(state(100, 0, end), {}, CONFIG, end, m, [])["full"]
    assert not topoff.estimate(state(60, 0, end - 3600), {}, CONFIG, end, m, [])["ok"]  # an hour-old reading: no estimate
    on_grid = dict(state(40, 2200, end), grid_active=True)
    est = topoff.estimate(on_grid, {}, CONFIG, end, m, [])
    hours = 60 * K / GRID_RATE
    assert est["via"] == "grid" and abs((est["eta"] - end) / 3600 - hours) < 0.4, (est, hours)
    night = DAY0 + 14 * 86400 + 21 * 3600  # 9 PM, low battery, cloudy profile: it should find the grid switch-over
    m2 = dict(m, pv_typical=[0] * 24)
    est = topoff.estimate(state(14, -130, night), {}, CONFIG, night, m2, [])
    assert est["via"] == "grid_auto" and est["grid_at"] and est["eta"] > est["grid_at"], est


def test_corrects_itself() -> None:
    """Estimates that kept saying 'twice as long as it took' must pull the rate correction up,
    and the accuracy line must report how far off they were."""
    end = make_history()
    fills = topoff.fills(topoff._rows(history._connect(readonly=True), 0, end))
    assert len(fills) >= 2
    with history._connect() as conn:
        rows = topoff._rows(conn, 0, end)
        for full_at in fills:
            # Solar fills only: no grid slots in the two hours before.
            if any(r["grid"] for r in rows if full_at - 7200 <= r["t"] < full_at):
                continue
            for back in (2 * 3600, 1.5 * 3600, 3600):
                t = full_at - back
                actual_h = sum(r["secs"] for r in rows if t <= r["t"] < full_at and r["net"] > 50) / 3600
                conn.execute("INSERT INTO topoff (t, soc, need_wh, eta, via, gain, charge_h) VALUES (?,?,?,?,?,?,?)",
                             (int(t), 90, 1000, t + 2 * back, "solar", 1.0, 2 * actual_h))
    m = topoff.learn(CONFIG, end)
    assert m["scored_fills"] >= 2 and m["gain"] > 1.3, m
    assert m["accuracy"]["near"]["bias_min"] > 0, m["accuracy"]  # they said later than it happened
    # Grid-fallback estimates are never scored: the bottom of the SOC scale is too unreliable.
    with history._connect() as conn:
        conn.execute("DELETE FROM topoff")
        conn.execute("INSERT INTO topoff (t, soc, need_wh, eta, via, gain, charge_h) VALUES (?,?,?,?,?,?,?)",
                     (int(fills[-1] - 3600), 90, 1000, fills[-1] + 99999, "grid_auto", 1.0, 1.0))
    m = topoff.learn(CONFIG, end)
    assert m["scored"] == 0 and m["gain"] == 1.0 and not m["accuracy"]


def test_tick_records_every_15_minutes() -> None:
    end = make_history()
    topoff._state["recorded"] = 0.0
    topoff.MODEL_PATH.unlink(missing_ok=True)
    for i in range(0, 3600, 5):
        topoff.tick(state(60, 500, end + i), {}, CONFIG, end + i)
    with history._connect(readonly=True) as conn:
        n = conn.execute("SELECT COUNT(*) FROM topoff WHERE t >= ?", (int(end),)).fetchone()[0]
    assert n == 4, n
    assert topoff.MODEL_PATH.exists()


SITE = dict(CONFIG, site=dict(CONFIG["site"], latitude=40.0, longitude=-75.0))


def real_sun(t: float, factor: float) -> float:
    """PV that follows the sun's real path over the site, for the nowcast checks."""
    return topoff.clear_sky(SITE, t) * 0.9 * factor


def test_sun_geometry() -> None:
    noon = datetime(2026, 11, 28, 16, 48, tzinfo=topoff.timezone.utc).timestamp()  # solar noon at 75 degrees west, late November
    elev, az = topoff.sun_position(40.0, -75.0, noon)
    assert abs(elev - 28.7) < 1.5 and abs(az - 180) < 5, (elev, az)
    morning = datetime(2026, 11, 28, 14, 0, tzinfo=topoff.timezone.utc).timestamp()
    assert topoff.sun_position(40.0, -75.0, morning)[1] < 150  # 9 AM: the sun is in the southeast
    night = datetime(2026, 11, 28, 5, 0, tzinfo=topoff.timezone.utc).timestamp()
    assert topoff.sun_position(40.0, -75.0, night)[0] < 0 and topoff.clear_sky(SITE, night) == 0.0
    assert topoff.clear_sky(SITE, noon) > 1000  # 2.4 kW south at 35 degrees, clear November noon


def test_nowcast_learns_and_follows_the_real_sun() -> None:
    """Days here keep their weather all day, so the sun right now is the best guess for hours, and the
    learner has to find that. Then on a bright day against a dim baseline, the estimate must follow the panels."""
    end = make_history(sunfn=real_sun, weather=[1.0, 0.2, 0.9, 0.15, 0.3, 1.0, 0.25])
    m = topoff.learn(SITE, end)
    assert 0.8 < m["clear_scale"] < 1.0, m["clear_scale"]  # the made-up panels make 90 % of clear sky
    assert m["persistence_h"] >= 3 and m["nowcast_gain"] > 1.2, (m["persistence_h"], m.get("nowcast_gain"))
    now = end + 10 * 3600  # 10 AM; the baseline is the median day, which is dim
    pv = real_sun(now, 1.0)
    net = pv - LOSS_A - LOSS_B * pv - LOAD
    est = topoff.estimate(dict(state(70, net, now), pv_watts=pv), {}, SITE, now, m, [])
    assert est["clearness"] > 0.8 and est["pv_now"] > 2 * est["pv_expected_now"], est
    assert est["eta"] and (est["eta_fades"] is None or est["eta_fades"] > est["eta"]), est
    assert est["eta_holds"] and est["eta_holds"] <= est["eta"], est
    # Near full the panels are throttled to the load, so they say nothing about the sky: no nowcast.
    est = topoff.estimate(dict(state(98, 50, now), pv_watts=200), {}, SITE, now, m, [])
    assert "clearness" not in est


def test_inverter_idle_learned_or_configured() -> None:
    import time as _t
    topoff.MODEL_PATH.unlink(missing_ok=True)
    assert topoff.inverter_idle(CONFIG, 1000) == (float(CONFIG["inverter"]["idle_watts"]), "configured")
    good = {"learned": _t.time(), "loss_a": 70.0, "loss_b": 0.1, "loss_night": 45.0, "loss_day_samples": 500}
    topoff.MODEL_PATH.write_text(json.dumps(good))
    assert topoff.inverter_idle(CONFIG, 1000) == (170.0, "learned") and topoff.inverter_idle(CONFIG, 0)[0] == 45.0
    os.utime(topoff.MODEL_PATH, (_t.time() + 1, _t.time() + 1))  # a newer file is read again
    topoff.MODEL_PATH.write_text(json.dumps(dict(good, loss_day_samples=50)))  # too little history to trust
    os.utime(topoff.MODEL_PATH, (_t.time() + 2, _t.time() + 2))
    assert topoff.inverter_idle(CONFIG, 1000)[1] == "configured"
    topoff.MODEL_PATH.write_text(json.dumps(dict(good, learned=_t.time() - 3 * 86400)))  # stale
    os.utime(topoff.MODEL_PATH, (_t.time() + 3, _t.time() + 3))
    assert topoff.inverter_idle(CONFIG, 1000)[1] == "configured"
    topoff.MODEL_PATH.unlink()


def test_battery_checks() -> None:
    import sungold_monitor as sm
    # The Pi's inverter as read on 2026-11-28: USE type, 57.6 V cap, 58.4 V boost and float, temperature compensation 5.
    regs = {"E003": 48, "E004": 0, "E006": 144, "E007": 146, "E008": 146, "E009": 146, "E014": 5, "E01B": 109, "E01F": 10,
            "E020": 100, "E20A": 1450, "E205": 400, "E20F": 2}
    texts = " | ".join(c["level"] + ": " + c["text"] for c in sm.battery_checks(regs, CONFIG))
    assert "warn: Temperature compensation" in texts and "warn: Float is 58.4 V (capped at 57.6 V)" in texts, texts
    assert "info: Boost is set to 58.4 V" in texts and "info: Max charge current is 145 A" in texts and "stays there until" in texts
    tuned = dict(regs, E008=144, E009=136, E014=0, E20A=1000, E020=40)
    assert sm.battery_checks(tuned, CONFIG) == [], sm.battery_checks(tuned, CONFIG)
    assert any("not below the charger's hard stop" in c["text"] for c in sm.battery_checks(dict(tuned, E01B=121), CONFIG))
    assert not any("Temperature" in c["text"] for c in sm.battery_checks(dict(regs, E004=8), CONFIG))  # a lithium type ignores it


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"{name}: ok")
