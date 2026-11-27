"""Add-on tabs: /addon/<name>/... goes to the service registered in addons/<name>.json, behind the dashboard's login."""
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import sungold_monitor as m  # noqa: E402


class FakeAddon(BaseHTTPRequestHandler):
    seen: list = []

    def do_GET(self) -> None:  # noqa: N802
        self.reply(404 if self.path == "/nope" else 401 if self.path == "/locked" else 200)

    def do_POST(self) -> None:  # noqa: N802
        self.reply(200, self.rfile.read(int(self.headers["Content-Length"])).decode())

    def reply(self, code: int, body: str = "") -> None:
        FakeAddon.seen.append((self.command, self.path, body, self.headers.get("Cookie"), self.headers.get("Content-Type")))
        data = json.dumps({"path": self.path, "body": body}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        return


def call(port: int, path: str, body: bytes | None = None, cookie: str = "in", ctype: str = "application/json"):
    headers = {"Cookie": cookie, **({"Content-Type": ctype} if body is not None else {})}
    try:
        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, headers=headers)) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_addon_proxy() -> None:
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), FakeAddon)
    dash = m.QuietServer(("127.0.0.1", 0), m.Handler)
    for server in (upstream, dash):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    real_dir, real_authed = m.ADDONS_DIR, m.Handler._authed
    m.ADDONS_DIR = Path(tempfile.mkdtemp())
    (m.ADDONS_DIR / "hvac.json").write_text(json.dumps({
        "label": "Heat", "url": f"http://127.0.0.1:{upstream.server_address[1]}", "style": {"--ink": "#fff", "color": "red"}}))
    (m.ADDONS_DIR / "elsewhere.json").write_text(json.dumps({"url": "http://192.168.1.1"}))  # not this Pi: ignored
    (m.ADDONS_DIR / "broken.json").write_text("{")
    m.Handler._authed = lambda self: self.headers.get("Cookie") == "in"
    port = dash.server_address[1]
    try:
        # the browser learns the tab's name, label and colours, never where the service listens
        assert call(port, "/api/addons") == (200, [{"name": "hvac", "label": "Heat", "short_label": "", "style": {"--ink": "#fff"}}])
        assert call(port, "/addon/elsewhere/")[0] == 404 and call(port, "/addon/nope/x")[0] == 404
        FakeAddon.seen.clear()
        assert call(port, "/addon/hvac/api/history?hours=24") == (200, {"path": "/api/history?hours=24", "body": ""})
        assert call(port, "/addon/hvac/api/control", b'{"mode":"heat"}') == (200, {"path": "/api/control", "body": '{"mode":"heat"}'})
        # the dashboard's session cookie stays here; the add-on's own errors pass through
        assert FakeAddon.seen == [("GET", "/api/history?hours=24", "", None, None),
                                      ("POST", "/api/control", '{"mode":"heat"}', None, "application/json")]
        assert call(port, "/addon/hvac/nope")[0] == 404
        assert call(port, "/addon/hvac/locked")[0] == 502  # its 401 must not look like this dashboard's login

        FakeAddon.seen.clear()  # no login, a form post from another site, an oversized body: none reach it
        assert call(port, "/addon/hvac/api/state", cookie="out")[0] == 401
        assert call(port, "/addon/hvac/api/control", b"{}", cookie="out")[0] == 401
        assert call(port, "/addon/hvac/api/control", b"mode=off", ctype="application/x-www-form-urlencoded")[0] == 415
        assert call(port, "/addon/hvac/api/schedules", b" " * 70_000)[0] == 413
        assert FakeAddon.seen == []

        upstream.shutdown()
        upstream.server_close()
        assert call(port, "/addon/hvac/api/state")[0] == 502  # not installed, or stopped
    finally:
        m.ADDONS_DIR, m.Handler._authed = real_dir, real_authed
        dash.shutdown()
        dash.server_close()


if __name__ == "__main__":
    test_addon_proxy()
    print("ok")
