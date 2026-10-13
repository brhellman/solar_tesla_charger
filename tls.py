"""HTTPS for the dashboard without a public domain.

Safari (and so Bitwarden, 1Password, iCloud Keychain) will not fill
passwords on a plain HTTP page, and a Home Screen web app wants HTTPS too.
There is no public name to get a real certificate for, so the Pi runs its
own tiny certificate authority: one CA made once and kept for ten years,
and a server certificate signed by it for the Pi's names and addresses,
re-issued when those change or it nears expiry. Each phone or laptop
trusts the CA once (download ca.crt from the dashboard, see /setup).

Everything is done with the openssl command, which Raspberry Pi OS ships.
"""

from __future__ import annotations

import datetime as dt
import re
import socket
import ssl
import subprocess
from pathlib import Path

import pi
from common import HERE

CERT_DIR = HERE / "certs"
CA_KEY, CA_CRT, CA_DER = CERT_DIR / "ca.key", CERT_DIR / "ca.crt", CERT_DIR / "ca.der"
SERVER_KEY, SERVER_CRT, SERVER_SAN = CERT_DIR / "server.key", CERT_DIR / "server.crt", CERT_DIR / "server.san"
HOTSPOT_IP = "10.42.0.1"
CA_DAYS = 3650
SERVER_DAYS = 820  # Apple refuses TLS server certificates valid for more than 825 days
RENEW_WITHIN = dt.timedelta(days=60)
EC = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]


def _openssl(*args: str) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True, text=True, timeout=60)


def wanted_sans() -> str:
    """The names the certificate must cover, as an openssl subjectAltName value."""
    host = socket.gethostname().split(".")[0]
    names = [f"DNS:{host}.local", f"DNS:{host}", "DNS:localhost"]
    # The router's DNS may serve the Pi as host.<DHCP domain> (pfSense: register DHCP
    # leases in the resolver). Cover that name too, so phones that cannot do mDNS
    # across the Wi-Fi access points still get a clean padlock.
    for domain in dhcp_domains():
        names.append(f"DNS:{host}.{domain}")
    ips = sorted(set(pi.addresses() + [HOTSPOT_IP, "127.0.0.1"]))
    return ",".join(names + [f"IP:{ip}" for ip in ips])


def dhcp_domains() -> list[str]:
    """Search domains from resolv.conf, which DHCP fills in (empty when none)."""
    try:
        text = Path("/etc/resolv.conf").read_text(encoding="utf-8")
    except OSError:
        return []
    out: list[str] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in ("search", "domain"):
            for d in parts[1:]:
                d = d.strip(".")
                if "." in d and d != "local" and re.fullmatch(r"[A-Za-z0-9.-]+", d):
                    out.append(d)
    return list(dict.fromkeys(out))


def _expires_soon(cert: Path) -> bool:
    try:
        out = subprocess.run(["openssl", "x509", "-in", str(cert), "-noout", "-enddate"], capture_output=True, text=True, timeout=10).stdout
        end = dt.datetime.strptime(out.strip().partition("=")[2], "%b %d %H:%M:%S %Y %Z")
    except (OSError, subprocess.SubprocessError, ValueError):
        return True
    return end - dt.datetime.utcnow() < RENEW_WITHIN


def _make_ca() -> None:
    host = socket.gethostname().split(".")[0]
    _openssl(
        "req", "-x509", *EC, "-sha256", "-days", str(CA_DAYS),
        "-keyout", str(CA_KEY), "-out", str(CA_CRT), "-subj", f"/CN=Shed solar CA ({host})",
        "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        "-addext", "subjectKeyIdentifier=hash",
    )  # fmt: skip
    CA_KEY.chmod(0o600)
    # iOS installs a DER file as a profile when Safari downloads it.
    _openssl("x509", "-in", str(CA_CRT), "-outform", "DER", "-out", str(CA_DER))


def _make_server_cert(sans: str) -> None:
    host = socket.gethostname().split(".")[0]
    csr, ext = CERT_DIR / "server.csr", CERT_DIR / "server.ext"
    ext.write_text(
        "basicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
        f"extendedKeyUsage=serverAuth\nsubjectAltName={sans}\n"
        "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n",
        encoding="utf-8",
    )
    _openssl("req", "-new", *EC, "-keyout", str(SERVER_KEY), "-out", str(csr), "-subj", f"/CN={host}.local")
    SERVER_KEY.chmod(0o600)
    _openssl(
        "x509", "-req", "-in", str(csr), "-CA", str(CA_CRT), "-CAkey", str(CA_KEY), "-CAcreateserial",
        "-days", str(SERVER_DAYS), "-sha256", "-extfile", str(ext), "-out", str(SERVER_CRT),
    )  # fmt: skip
    SERVER_SAN.write_text(sans + "\n", encoding="utf-8")
    csr.unlink(missing_ok=True)
    ext.unlink(missing_ok=True)


def ensure_certs() -> str:
    """Make or refresh the certificates. Returns a note for the journal ('' if nothing changed).

    Raises on a missing openssl or a failed command; the caller then serves HTTP only.
    """
    CERT_DIR.mkdir(exist_ok=True)
    note = []
    if not (CA_KEY.exists() and CA_CRT.exists()):
        _make_ca()
        note.append("made the local certificate authority (trust certs/ca.crt once on each phone, see /setup)")
    elif not CA_DER.exists():
        _openssl("x509", "-in", str(CA_CRT), "-outform", "DER", "-out", str(CA_DER))
    sans = wanted_sans()
    current = SERVER_SAN.read_text(encoding="utf-8").strip() if SERVER_SAN.exists() else ""
    if not (SERVER_KEY.exists() and SERVER_CRT.exists()) or current != sans or _expires_soon(SERVER_CRT):
        _make_server_cert(sans)
        note.append(f"issued the dashboard certificate for {sans}")
    return "; ".join(note)


def context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(SERVER_CRT), str(SERVER_KEY))
    return ctx
