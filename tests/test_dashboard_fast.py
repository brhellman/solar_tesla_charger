"""The dashboard's Fast charge button, end to end through /api/fast.

2026-11-27: every press answered 400 "event() got an unexpected keyword argument 'floor'" after the
FAST_CHARGE file was already written, so the car charged but the page showed an error.

Run from the app folder:  python3 tests/test_dashboard_fast.py
"""
import json
import os
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
import history  # noqa: E402
import sungold_monitor as m  # noqa: E402
from test_addons import call  # noqa: E402


def test_fast_button() -> None:
    tmp = Path(tempfile.mkdtemp())
    real = (m.FAST_PATH, m.PAUSE_PATH, m.CHECK_CAR_PATH, history.DB_PATH, m.Handler._authed)
    m.FAST_PATH, m.PAUSE_PATH, m.CHECK_CAR_PATH = tmp / "FAST_CHARGE", tmp / "DISABLED", tmp / "CHECK_CAR"
    history.DB_PATH = tmp / "history.db"
    m.Handler._authed = lambda self: self.headers.get("Cookie") == "in"
    dash = m.QuietServer(("127.0.0.1", 0), m.Handler)
    threading.Thread(target=dash.serve_forever, daemon=True).start()
    port = dash.server_address[1]
    try:
        m.PAUSE_PATH.write_text("paused\n")
        # Until full, grid allowed (the dropdown's first choice).
        assert call(port, "/api/fast", json.dumps({"on": True, "floor": 0}).encode()) == (200, {"fast": True})
        assert m.FAST_PATH.exists() and "floor_soc=0" in m.FAST_PATH.read_text()
        assert not m.PAUSE_PATH.exists() and m.CHECK_CAR_PATH.exists()  # unpaused, and the car is asked right away
        latest = history.events(1, 5)[0]
        assert "fast charge from the dashboard" in latest["detail"], latest
        # Off, then on again down to a shed-battery floor.
        assert call(port, "/api/fast", json.dumps({"on": False}).encode()) == (200, {"fast": False})
        assert not m.FAST_PATH.exists()
        assert call(port, "/api/fast", json.dumps({"on": True, "floor": 50}).encode()) == (200, {"fast": True})
        assert "floor_soc=50" in m.FAST_PATH.read_text()
        # Below the hard floor: refused, with a reason the page can show.
        m.FAST_PATH.unlink()
        code, body = call(port, "/api/fast", json.dumps({"on": True, "floor": 1}).encode())
        assert code == 400 and "hard floor" in body["error"] and not m.FAST_PATH.exists(), (code, body)
    finally:
        m.FAST_PATH, m.PAUSE_PATH, m.CHECK_CAR_PATH, history.DB_PATH, m.Handler._authed = real
        dash.shutdown()
        dash.server_close()


if __name__ == "__main__":
    test_fast_button()
    print("ok test_fast_button")
