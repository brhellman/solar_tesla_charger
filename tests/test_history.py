"""Checks for history.py against a throwaway database.

Run from the app folder:  python3 -m pytest tests/   or   python3 tests/test_history.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
TMP = Path(tempfile.mkdtemp(prefix="solar-history-"))
os.environ["SOLAR_RUN_DIR"] = str(TMP / "run")

import history  # noqa: E402

history.DB_PATH = TMP / "history.db"
history.BACKUP_PATH = TMP / "history.db.bak"
history.ENERGY_PATH = TMP / "energy_log.jsonl"

CONFIG = json.loads((HERE / "config.example.json").read_text())


def reading(pv: float, soc: float = 60, load: float = 100, temp: float | None = 41.5) -> dict:
    return {"pv1_watts": pv * 0.4, "pv2_watts": pv * 0.6, "pv_watts": pv, "battery_soc": soc, "battery_volts": 52.4,
            "load_watts": load, "grid_import_watts": 0, "grid_active": False, "inverter_mode": "B", "grid_voltage": 121.0,
            "battery_charge_amps": 5, "battery_discharge_amps": 0, "pv1_voltage": 150, "pv2_voltage": 160,
            "inverter_temp_c": temp}


def status(now: float, tag: str, charging: bool = False, amps: int = 0, policy_ok: bool = True) -> dict:
    return {"time_epoch": now, "charging": charging, "amps": amps, "tag": tag, "policy_ok": policy_ok,
            "battery_mode": "reserve", "car_soc": 55, "car_limit": 70}


def test_samples_and_days() -> None:
    rec = history.Recorder()
    t0 = 1_800_000_000 - (1_800_000_000 % 300)  # slot-aligned
    # 5 minutes charging at 7 A with 2 kW of PV, then 5 minutes blocked by policy, then 5 minutes with the charger dead.
    for i in range(0, 300, 10):
        rec.add(reading(2000), status(t0 + i, "hold7", True, 7), CONFIG, now=t0 + i)
    for i in range(300, 600, 10):
        rec.add(reading(300, soc=35), status(t0 + i, "low", policy_ok=False), CONFIG, now=t0 + i)
    for i in range(600, 900, 10):
        rec.add(reading(0, temp=None), {"time_epoch": t0 - 1000, "charging": True, "amps": 7}, CONFIG, now=t0 + i)
    rec.close()
    rows = history.to_csv("5min", 0).splitlines()
    assert len(rows) == 4, rows  # header + 3 slots
    with history._connect(readonly=True) as conn:
        first, second, third = conn.execute("SELECT * FROM samples ORDER BY t").fetchall()
    assert abs(first["car_wh"] - 7 * CONFIG["tesla"]["charge_voltage"] * 290 / 3600) < 0.1
    assert first["car_secs"] == 290 and first["battery_mode"] == "reserve" and first["car_soc"] == 55
    assert first["temp_c"] == 41.5 and first["ambient_c"] is None and first["grid_v"] == 121.0
    assert second["batt_blocked_secs"] == 300 and second["low_secs"] == 300 and second["car_secs"] == 0
    assert third["nodata_secs"] == 300 and third["car_secs"] == 0 and third["temp_c"] is None, dict(third)
    day = history.days(0)
    assert len(day) == 1 and day[0]["nodata_hours"] == round(300 / 3600, 2) and day[0]["temp_max"] == 41.5
    tot = history.totals(day)
    assert tot["temp_max"] == 41.5 and tot["soc_min"] == 35 and tot["batt_blocked_hours"] == round(300 / 3600, 2)
    assert history.months(day)[0]["days"] == 1
    assert "no inverter data" in history.report(0)


def test_events_and_sessions() -> None:
    base = {"soc": 60, "car_soc": 50, "battery_mode": "reserve"}
    history.event("charger", "command", "start 6 A", {"action": "start", "amps": 6, "ok": True, **base})
    history.event("charger", "command", "start 9 A FAILED", {"action": "start", "amps": 9, "ok": False, **base})
    history.event("charger", "command", "set 8 A", {"action": "set", "amps": 8, "ok": True, **base})
    history.event("charger", "command", "stop", {"action": "stop", "amps": 0, "ok": True, "tag": "stop", "reason": "pv 100 | below keep threshold", **base, "car_soc": 58})
    history.event("charger", "car", "taking over", {"action": "adopt", "amps": 5, **base})
    history.event("dashboard", "settings", "settings changed", history.diff({"a": 1, "b": 2}, {"a": 1, "b": 3}))
    sess = history.sessions(0)
    assert len(sess) == 2, sess
    assert sess[0]["adopted"] and sess[0]["ended"] == "" and sess[0]["end"] is None
    assert sess[1]["amps_max"] == 8 and sess[1]["ended"] == history.ENDED_LABELS["stop"] and sess[1]["car_soc_end"] == 58
    assert sess[1]["ended_detail"] == "pv 100 | below keep threshold"
    assert history.today_summary()["today"] is None or "pv_kwh" in history.today_summary()["today"]
    evs = history.events(0)
    assert evs[0]["kind"] == "settings" and evs[0]["data"] == {"b": [2, 3]}
    assert history.describe_diff({"b": [2, 3]}) == "b: 2 -> 3"
    assert len(history.events(0, kinds=("command",))) == 4
    assert history.to_csv("events", 0).count("\n") == len(history.events(0)) + 1
    assert history.to_csv("sessions", 0).count("\n") == 3 and history.to_csv("sessions", 0).startswith("time,end_time,hours")


def test_snapshot_hides_secrets() -> None:
    cfg = json.loads(json.dumps(CONFIG))
    cfg["tesla_api"]["tessie_token"] = "secret-token"
    cfg.setdefault("notify", {})["ntfy_url"] = "https://ntfy.sh/a-private-topic"  # knowing the topic is reading it
    snap = history.config_snapshot(cfg, {"battery_mode": "sun_only"})
    assert "secret-token" not in json.dumps(snap)
    assert "a-private-topic" not in json.dumps(snap) and snap["config"]["notify.ntfy_url"] is True
    assert snap["settings"]["battery_mode"] == "sun_only"


def test_srne_temperatures() -> None:
    import sungold_monitor as m

    a = (62, 524, 0xFFF6, 0, 0, 0, 0, 1500, 20, 300, 0, 2, 0, 0, 300, 1600, 30, 480)
    b = (4000, 1210, 0, 6000, 1200, 50, 6000, 50, 0, 600, 650, 0, 0, 10)
    st = m.parse_srne(a, 3, b, (), True, (415, 388, 300))
    assert st["inverter_temp_c"] == 41.5 and st["temps_c"] == [41.5, 38.8, 30.0] and st["pv_watts"] == 780
    st = m.parse_srne(a, 3, b, (), True, (0xFFCE, 388, 300))  # -5.0 C, signed
    assert st["temps_c"][0] == -5.0
    st = m.parse_srne(a, 3, b, (), True, ())
    assert st["inverter_temp_c"] is None and st["temps_c"] == []
    st = m.parse_srne(a, 3, b, (), True, (9000, 388, 300))  # junk register ignored
    assert st["inverter_temp_c"] == 38.8


def test_srne_faults() -> None:
    import sungold_monitor as m

    assert m.parse_srne_faults((0, 0, 0, 0)) == []
    got = m.parse_srne_faults((30, 14, 30, 99))
    assert [f["code"] for f in got] == [30, 14, 99]
    assert not got[0]["serious"] and got[1]["serious"] and got[2]["text"] == "unknown code 99"

    watch, logged = m.FaultWatch(), []
    real_event, real_notify = m.history.event, m.notify
    m.history.event = lambda *a, **k: logged.append(a[2])
    m.notify = lambda *a, **k: logged.append("NOTIFY " + a[1])
    try:
        for _ in range(2):  # not steady yet: shown, not logged
            st = {"faults": m.parse_srne_faults((20, 0, 0, 0))}
            watch.update(st, {})
        assert logged == [] and st["faults"][0]["code"] == 20
        watch.update({"faults": m.parse_srne_faults((20, 0, 0, 0))}, {})
        assert any("fault 20" in x for x in logged) and "NOTIFY Inverter fault 20" in logged
        st = {"faults": None}  # a skipped read keeps the recorded set
        watch.update(st, {})
        assert st["faults"][0]["code"] == 20 and st["faults"][0]["since"]
        logged.clear()
        for _ in range(3):
            watch.update({"faults": m.parse_srne_faults((30, 0, 0, 0))}, {})
        assert any("cleared" in x for x in logged) and any("notice 30" in x for x in logged)
        assert not any(x.startswith("NOTIFY") for x in logged)  # a low-battery notice is not a phone alert
    finally:
        m.history.event, m.notify = real_event, real_notify


def test_srne_settings() -> None:
    import sungold_monitor as m

    # a real read from the shed inverter (2026-11-12), 48 V system
    regs = {"E003": 48, "E004": 0, "E00C": 118, "E00E": 100, "E01B": 109, "E022": 135, "E00F": 8, "E01E": 13,
            "E204": 2, "E20F": 2, "E210": 0, "E20A": 1450, "E21E": 2}
    named = {r["menu"]: r["value"] for r in m.describe_settings(regs)}
    assert named["14"] == "47.2 V" and named["15"] == "40.0 V" and named["04"] == "43.6 V" and named["05"] == "54.0 V"
    assert named["59"] == "8 %" and named["58"] == "13 %" and named["08"].startswith("USE")
    assert named["01"].startswith("SBU") and named["06"].startswith("SNU") and named["25"] == "off" and named["07"] == "145 A"
    menus = [r["menu"] for r in m.describe_settings(regs)]
    assert menus == sorted(menus, key=lambda x: x or "99")


def test_forecast_and_day_zoom() -> None:
    import forecast

    cfg = json.loads(json.dumps(CONFIG)); cfg["site"].update(latitude=40.0, longitude=-75.0)
    assert forecast.planes(cfg) == [(35.0, 0.0, 2.36)]  # two identical south planes merge into one call
    cfg["array"]["pv2"].update(azimuth=90, panel_count=1)  # east-facing single panel
    assert forecast.planes(cfg) == [(35.0, 0.0, 1.18), (35.0, -90.0, 0.59)]
    assert forecast.enabled(cfg) and not forecast.enabled(json.loads(json.dumps(CONFIG)))  # 0,0 = unset
    cfg["site"]["forecast"] = False
    assert not forecast.enabled(cfg)
    parsed = forecast.parse({"watt_hours_day": {"2027-01-15": 5200}, "watts": {"2027-01-15 08:00:00": 100, "2027-01-15 12:00:00": 1800, "bad": 1}})
    assert parsed["days"] == {"2027-01-15": 5.2} and len(parsed["watts"]) == 2
    history.store_forecast("2027-01-15", 5.2, parsed["watts"])
    history.store_forecast("2027-01-15", 4.0, parsed["watts"])  # a later forecast for the same day
    fc = history.forecast_for("2027-01-15")
    assert fc["kwh_ahead"] == 5.2 and fc["kwh"] == 4.0 and len(fc["watts"]) == 2
    rows = history.days(0)
    assert rows[0]["day"] == "2027-01-15" and rows[0]["forecast_kwh"] == 5.2
    curve = history.day_curve("2027-01-15")
    assert len(curve) == 3 and curve[0]["pv_w"] == 2000 and history.day_bounds() == ("2027-01-15", "2027-01-15")
    assert history.day_curve("1999-01-01") == []


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"{name}: ok")
