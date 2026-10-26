"""Headless Pi management for the dashboard: status, Wi-Fi, restarts.

Privileged actions go through sudo with the fixed allowlist that install.sh
writes to /etc/sudoers.d/solar. Nothing here passes free-form text to a shell.
Everything degrades to "n/a" on a machine without systemd or NetworkManager,
so the dashboard still works on a laptop.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime
from typing import Any

from common import HERE, RESTART_MARK_PATH, VERSION_PATH, ssh_options, ssh_target

HOTSPOT_SSID = socket.gethostname()  # install.sh names the fallback hotspot after the Pi
HOTSPOT_CONNECTION = "shed-hotspot"
HOTSPOT_PATH = HERE / "hotspot.txt"  # password, written by install.sh
HOTSPOT_URL = "https://10.42.0.1:8443"  # the certificate covers this address too
SERVICES = {"charger": "solar-tesla", "reader": "sungold-monitor"}

ACTIONS = {
    "restart_charger": ["systemctl", "restart", "solar-tesla"],
    "restart_reader": ["systemctl", "restart", "sungold-monitor"],
    "reboot": ["systemctl", "reboot"],
    "poweroff": ["systemctl", "poweroff"],
}

SSID_PATTERN = re.compile(r"^[^\x00-\x1f-][^\x00-\x1f]{0,31}$")


def _run(argv: list[str], timeout: float = 10) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _sudo(argv: list[str], timeout: float = 20) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sudo", "-n", *argv], capture_output=True, text=True, timeout=timeout)


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


# ---------------------------------------------------------------- status


def cpu_temp() -> float | None:
    raw = _read("/sys/class/thermal/thermal_zone0/temp")
    return round(int(raw) / 1000, 1) if raw.isdigit() else None


def throttle_note() -> str:
    """Pi firmware flags: power or heat trouble now, or since boot."""
    # vcgencmd asks the firmware directly; the sysfs file is missing on recent kernels.
    raw = _run(["vcgencmd", "get_throttled"]).partition("=")[2].strip() or _read("/sys/devices/platform/soc/soc:firmware/get_throttled")
    try:
        bits = int(raw, 16) if raw else 0
    except ValueError:
        return ""
    now = [name for bit, name in ((0, "under-voltage"), (1, "frequency capped"), (2, "throttled"), (3, "soft temp limit")) if bits >> bit & 1]
    past = [name for bit, name in ((16, "under-voltage"), (17, "frequency capped"), (18, "throttled"), (19, "soft temp limit")) if bits >> bit & 1]
    if now:
        return "NOW: " + ", ".join(now) + " (check the power supply)"
    if past:
        return "since boot: " + ", ".join(past)
    return ""


def uptime() -> str:
    raw = _read("/proc/uptime").split()
    if not raw:
        return ""
    seconds = int(float(raw[0]))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    return f"{days} d {hours} h {rest // 60} min" if days else f"{hours} h {rest // 60} min"


def memory_free_mb() -> int | None:
    for line in _read("/proc/meminfo").splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    return None


def disk_free_gb() -> float:
    usage = shutil.disk_usage(str(HERE))
    return round(usage.free / 1e9, 1)


def addresses() -> list[str]:
    found = [ip for ip in _run(["hostname", "-I"]).split() if ":" not in ip]
    if not found:
        for line in _run(["ip", "-4", "-o", "addr", "show", "scope", "global"]).splitlines():
            parts = line.split()
            if len(parts) >= 4:
                found.append(parts[3].split("/")[0])
    return found


def wifi_status() -> dict[str, Any]:
    """Active Wi-Fi network and signal, from NetworkManager."""
    info: dict[str, Any] = {"ssid": "", "signal": None, "hotspot": False, "available": bool(shutil.which("nmcli"))}
    if not info["available"]:
        return info
    for line in _run(["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi"]).splitlines():
        parts = line.split(":")
        if len(parts) >= 3 and parts[0] == "yes":
            info["ssid"] = parts[1]
            info["signal"] = int(parts[2]) if parts[2].isdigit() else None
            break
    active = _run(["nmcli", "-t", "-f", "NAME", "con", "show", "--active"]).splitlines()
    info["hotspot"] = HOTSPOT_CONNECTION in active
    return info


def service_states() -> dict[str, str]:
    if not shutil.which("systemctl"):
        return {name: "n/a" for name in SERVICES}
    return {name: _run(["systemctl", "is-active", unit]) or "unknown" for name, unit in SERVICES.items()}


def time_synced() -> bool | None:
    raw = _run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"])
    return {"yes": True, "no": False}.get(raw)


def version() -> str:
    """What is installed: the VERSION file from update.sh/prepare_card.sh, else the newest code file's date."""
    try:
        return VERSION_PATH.read_text(encoding="utf-8").strip()[:80]
    except OSError:
        pass
    try:
        newest = max(p.stat().st_mtime for p in HERE.glob("*.py"))
        return "files dated " + datetime.fromtimestamp(newest).strftime("%Y-%m-%d %H:%M")
    except (OSError, ValueError):
        return "unknown"


def status() -> dict[str, Any]:
    hotspot_password = _read(str(HOTSPOT_PATH))
    return {
        "hostname": socket.gethostname(),
        "version": version(),
        "addresses": addresses(),
        "wifi": wifi_status(),
        "uptime": uptime(),
        "cpu_temp": cpu_temp(),
        "throttle": throttle_note(),
        "memory_free_mb": memory_free_mb(),
        "disk_free_gb": disk_free_gb(),
        "time_synced": time_synced(),
        "services": service_states(),
        "sudo_ok": _run(["sudo", "-n", "-l"]) != "" if shutil.which("sudo") else False,
        "hotspot": {"ssid": HOTSPOT_SSID, "password": hotspot_password, "url": HOTSPOT_URL} if hotspot_password else None,
        "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }


# ---------------------------------------------------------------- actions


def run_action(name: str) -> str:
    if name not in ACTIONS:
        raise ValueError("unknown action")
    argv = ACTIONS[name]
    if name == "restart_reader":
        # We are the reader. Answer first, then let systemd restart us.
        threading.Timer(0.7, lambda: _sudo(argv)).start()
        return "restarting the inverter reader and dashboard; reload in a few seconds"
    if name == "restart_charger":
        RESTART_MARK_PATH.touch()  # the charger sees this and leaves the car charging; the new one takes over
    proc = _sudo(argv, timeout=30)
    if proc.returncode != 0:
        raise ValueError((proc.stderr or proc.stdout).strip()[-300:] or f"{name} failed")
    return {
        "restart_charger": "charger restarted",
        "reboot": "rebooting; the dashboard is back in about a minute",
        "poweroff": "shutting down; wait for the green light to stop blinking, then unplug",
    }[name]


# ---------------------------------------------------------------- wi-fi


def wifi_list() -> list[dict[str, Any]]:
    """Visible networks, strongest first, one entry per SSID."""
    if not shutil.which("nmcli"):
        return []
    proc = _sudo(["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "dev", "wifi", "list", "--rescan", "yes"], timeout=30)
    best: dict[str, dict[str, Any]] = {}
    for line in proc.stdout.splitlines():
        ssid, _, rest = line.partition(":")
        signal, _, security = rest.partition(":")
        if not ssid or ssid == HOTSPOT_SSID or not signal.isdigit():
            continue
        entry = {"ssid": ssid, "signal": int(signal), "secure": security.strip() not in {"", "--"}}
        if ssid not in best or entry["signal"] > best[ssid]["signal"]:
            best[ssid] = entry
    return sorted(best.values(), key=lambda e: -e["signal"])


def wifi_join(ssid: str, password: str) -> str:
    ssid = str(ssid or "").strip()
    password = str(password or "")
    if not SSID_PATTERN.match(ssid):
        raise ValueError("network name must be 1 to 32 characters and not start with '-'")
    if password and not 8 <= len(password) <= 63:
        raise ValueError("Wi-Fi password must be 8 to 63 characters (or blank for an open network)")
    if not shutil.which("nmcli"):
        raise ValueError("NetworkManager is not available on this machine")
    was_known = ssid in known_networks()
    argv = ["nmcli", "dev", "wifi", "connect", ssid]
    if password:
        argv += ["password", password]
    proc = _sudo(argv, timeout=60)
    if proc.returncode != 0:
        # Drop a profile this attempt created, so NetworkManager does not keep
        # retrying it. A profile that already worked before is left alone.
        if not was_known:
            _sudo(["nmcli", "con", "delete", "id", ssid])
        raise ValueError((proc.stderr or proc.stdout).strip()[-300:] or "could not join")
    return f"joined {ssid}; the Pi keeps this network and reconnects to it after a reboot"


def wifi_forget(ssid: str) -> str:
    ssid = str(ssid or "").strip()
    if not SSID_PATTERN.match(ssid) or ssid == HOTSPOT_CONNECTION:
        raise ValueError("bad network name")
    proc = _sudo(["nmcli", "con", "delete", "id", ssid])
    if proc.returncode != 0:
        raise ValueError((proc.stderr or proc.stdout).strip()[-300:] or "not found")
    return f"forgot {ssid}"


def known_networks() -> list[str]:
    if not shutil.which("nmcli"):
        return []
    out = []
    for line in _run(["nmcli", "-t", "-f", "NAME,TYPE", "con", "show"]).splitlines():
        name, _, kind = line.partition(":")
        if kind == "802-11-wireless" and name != HOTSPOT_CONNECTION:
            out.append(name)
    return out


# ---------------------------------------------------------------- bluetooth via the pi zero

BLE_ACTIONS = {
    # what: (args after "-vin VIN", needs key, timeout)
    "reach": (["body-controller-state"], False, 40),
    "pair": (["add-key-request", "{public}", "owner", "cloud_key"], False, 90),
    "test": (["ping"], True, 60),
}
DEADMAN_SCRIPT = HERE / "zero" / "deadman.sh"  # the car Pi's dead-man stop, installed over ssh by install_deadman()


def install_deadman(config: dict[str, Any], timeout: float = 60) -> str:
    """Put zero/deadman.sh and its minute timer on the car Pi (sudo there, as the card's user-data allows).
    Safe to run again: it replaces the script and the units. The shed charger keeps the timer armed on its own."""
    ble = config["tesla_api"].get("ble", {})
    host = ble.get("ssh_host", "")
    if not host:
        raise ValueError("no car Pi SSH host set under Car connection")
    user = host.rpartition("@")[0]
    if not user:
        raise ValueError("the car Pi SSH host needs the form user@host, so the timer can run as that user")
    script = DEADMAN_SCRIPT.read_text(encoding="utf-8")
    remote = (
        "set -e; sudo -n true 2>/dev/null || { echo 'the car Pi user has no passwordless sudo; run the install by hand, see BLUETOOTH.md'; exit 3; }; "
        "sudo -n mkdir -p /usr/local/lib/car-zero; "
        f"printf '%s' {shlex.quote(script)} | sudo -n tee /usr/local/lib/car-zero/deadman.sh >/dev/null; "
        "sudo -n chmod 755 /usr/local/lib/car-zero/deadman.sh; "
        "printf '[Unit]\nDescription=car Pi: stop the car when the shed Pi falls silent mid-session\n\n[Service]\nType=oneshot\n"
        f"User={shlex.quote(user)}\nExecStart=/bin/bash /usr/local/lib/car-zero/deadman.sh\n' | sudo -n tee /etc/systemd/system/solar-deadman.service >/dev/null; "
        "printf '[Unit]\nDescription=car Pi: dead-man check every minute\n\n[Timer]\nOnBootSec=2min\nOnUnitActiveSec=1min\nAccuracySec=10s\n\n"
        "[Install]\nWantedBy=timers.target\n' | sudo -n tee /etc/systemd/system/solar-deadman.timer >/dev/null; "
        "sudo -n systemctl daemon-reload; sudo -n systemctl enable --now solar-deadman.timer >/dev/null 2>&1; "
        "systemctl is-active solar-deadman.timer"
    )
    try:
        proc = subprocess.run(["ssh", *ssh_options(), ssh_target(host), remote], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ValueError(f"no answer from {host} within {timeout} s. Is the car Pi powered and on Wi-Fi?") from None
    out = (proc.stdout + "\n" + proc.stderr).strip()
    if proc.returncode != 0 or not out.endswith("active"):
        raise ValueError(out[-400:] or "install failed")
    return ("dead-man stop installed on the car Pi: if the shed Pi stops talking to it for 15 minutes during a charging "
            "session, the car Pi stops the car itself")


def zero_link(config: dict[str, Any], timeout: float = 20) -> str:
    """SSH to the car Pi and report what is there, without touching the car."""
    ble = config["tesla_api"].get("ble", {})
    host, key_file = ble.get("ssh_host", ""), str(ble.get("key_file", ""))
    if not host:
        raise ValueError("no car Pi SSH host set under Car connection")
    check = (
        "echo \"host: $(hostname) ($(hostname -I 2>/dev/null | cut -d' ' -f1))\"; "
        "command -v tesla-control >/dev/null && echo 'tesla-control: installed' || echo 'tesla-control: MISSING'; "
        f"test -r {shlex.quote(key_file)} && echo 'car key: present' || echo 'car key: MISSING at {key_file}'; "
        "if ls /sys/class/bluetooth 2>/dev/null | grep -q .; then "
        "  b=0; for r in /sys/class/rfkill/rfkill*; do [ \"$(cat $r/type 2>/dev/null)\" = bluetooth ] && b=$(cat $r/soft); done; "
        "  e=$(journalctl -k 2>/dev/null | grep -c -E 'hci0: .*(tx timeout|failed|Failed)'); "
        "  if [ \"$b\" = 1 ]; then echo 'bluetooth: adapter found but BLOCKED by rfkill (unblocks 30 s after boot)'; "
        "  elif [ \"$e\" -gt 0 ]; then echo \"bluetooth: adapter found, but $e init errors since boot: if Find the car fails, power-cycle this Pi with a better supply\"; "
        "  else echo 'bluetooth: adapter found'; fi; "
        "else echo 'bluetooth: NO ADAPTER'; fi; "
        "systemctl is-active -q bluetooth 2>/dev/null && echo 'bluetoothd: RUNNING (should be off)' || echo 'bluetoothd: off, good'; "
        "if systemctl is-active -q solar-deadman.timer 2>/dev/null; then "
        "  if [ -f ~/.solar/armed ]; then echo \"dead-man stop: installed, ARMED (last heartbeat $(( ($(date +%s) - $(stat -c %Y ~/.solar/armed)) / 60 )) min ago)\"; "
        "  else echo 'dead-man stop: installed, idle'; fi; "
        "else echo 'dead-man stop: NOT INSTALLED (Settings > Pair a car > Install dead-man stop)'; fi; "
        # Same firmware flags as the Pi tab: bit 0 under-voltage now, bit 16 since boot.
        "t=$(vcgencmd get_throttled 2>/dev/null | cut -d= -f2); "
        "[ -n \"$t\" ] || t=$(cat /sys/devices/platform/soc/soc:firmware/get_throttled 2>/dev/null); "
        "t=${t:-0}; v=$((16#${t#0x})); "
        "if [ $((v & 1)) -ne 0 ]; then echo 'power: UNDER-VOLTAGE NOW (fix the supply or cable)'; "
        "elif [ $((v & 65536)) -ne 0 ]; then echo \"power: under-voltage happened since boot ($(journalctl -k 2>/dev/null | grep -ci 'undervoltage detected') times); use a 5 V 2.5 A supply and a short thick cable\"; "
        "else echo 'power: ok, no under-voltage since boot'; fi; "
        "c=$(cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null) && echo \"temperature: $((c / 1000)) C\""
    )
    try:
        proc = subprocess.run(["ssh", *ssh_options(), ssh_target(host), check], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ValueError(f"no answer from {host} within {timeout} s. Is the car Pi powered and on Wi-Fi?") from None
    if proc.returncode != 0:
        err = proc.stderr.strip().splitlines()
        raise ValueError(f"cannot reach {host}: {err[-1] if err else 'ssh failed'}. Is the car Pi powered and on Wi-Fi? Has it finished its first boot?")
    return proc.stdout.strip()


def ble_action(config: dict[str, Any], what: str, car: str = "1") -> str:
    """Run tesla-control on the car Pi the same way the charger does, for setup checks.
    car: "1" or "2", which car's VIN (two cars share the outlet, each needs the key paired)."""
    if what == "link":
        return zero_link(config)
    if what == "deadman":
        return install_deadman(config)
    if what not in BLE_ACTIONS:
        raise ValueError("unknown Bluetooth action")
    args, needs_key, timeout = BLE_ACTIONS[what]
    ble = config["tesla_api"].get("ble", {})
    vin = str(config["tesla"].get("vin2" if car == "2" else "vin", ""))
    key_file = str(ble.get("key_file", ""))
    if not vin or vin.startswith("YOUR"):
        raise ValueError(f"enter the {'second car' if car == '2' else 'Tesla'} VIN under Car connection and save first")
    if not key_file:
        raise ValueError("enter the Bluetooth private key path under Car connection and save first")
    public = os.path.join(os.path.dirname(key_file), "public.pem")
    argv = [ble.get("command", "tesla-control"), "-ble", "-vin", vin]
    if needs_key:
        argv += ["-key-file", key_file]
    argv += [a.replace("{public}", public) for a in args]
    if ble.get("ssh_host"):
        argv = ["ssh", *ssh_options(), ssh_target(ble["ssh_host"]), shlex.join(argv)]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ValueError(f"no answer within {timeout} s. Is the car Pi on, within Bluetooth range of the car, and is the car awake?") from None
    out = (proc.stdout + "\n" + proc.stderr).strip()
    if proc.returncode != 0:
        raise ValueError(out[-500:] or f"tesla-control exited with {proc.returncode}")
    return out[-500:] or {"reach": "the car Pi can see the car", "pair": "request sent; tap your key card on the console", "test": "the paired key works"}[what]


def journal(lines: int = 150) -> list[str]:
    """Recent journal for both services and the network watchdog."""
    if not shutil.which("journalctl"):
        return []
    out = _run(
        ["journalctl", "-n", str(lines), "--no-pager", "-o", "short-iso", "-q",
         "-u", "sungold-monitor", "-u", "solar-tesla", "-t", "solar-net"],  # fmt: skip
        timeout=15,
    )
    return out.splitlines()
