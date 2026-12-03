"""Install and manage the two VPS services. JSON on stdout is private."""

import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request

BASE = Path("/etc/clash-vps-bootstrap")
STATE = BASE / "identity.json"
NODE = "clash-vps-node.service"
SUBSCRIPTION = "clash-vps-subscription.service"
UNITS = Path("/etc/systemd/system")
BIN = Path("/usr/bin/sing-box")
HANDSHAKE = "www.cloudflare.com"
HERE = Path(__file__).resolve().parent
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fetch(url, maximum=16384):
    with OPENER.open(url, timeout=15) as response:
        body = response.read(maximum + 1)
    if len(body) > maximum:
        raise RuntimeError("Download exceeded the expected size")
    return body


def run(*command, **kwargs):
    subprocess.run(command, stdin=subprocess.DEVNULL, stdout=sys.stderr, check=True, **kwargs)


def status(service, operation):
    return subprocess.run(
        ["systemctl", operation, "--quiet", service],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def atomic_write(path, data, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        name = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            name.replace(path)
        finally:
            name.unlink(missing_ok=True)


def provision_binary():
    if BIN.is_file() and os.access(BIN, os.X_OK):
        return
    apt_key = Path("/etc/apt/keyrings/clash-vps-sagernet.asc")
    apt_source = Path("/etc/apt/sources.list.d/clash-vps-sagernet.sources")
    apt_key.parent.mkdir(mode=0o755, exist_ok=True)
    source = (f"Types: deb\nURIs: https://deb.sagernet.org/\nSuites: *\n"
              f"Components: *\nSigned-By: {apt_key}\n").encode()
    if apt_source.exists() and apt_source.read_bytes() != source:
        raise RuntimeError("The APT source file is already in use")
    if not apt_key.exists():
        key = fetch("https://sing-box.app/gpg.key")
        if not key.startswith(b"-----BEGIN PGP PUBLIC KEY BLOCK-----"):
            raise RuntimeError("The SagerNet signing key did not download correctly")
        atomic_write(apt_key, key, 0o644)
    atomic_write(apt_source, source, 0o644)
    apt_args = ("-o", "Acquire::Retries=2", "-o", "Acquire::http::Timeout=15", "-o", "Acquire::https::Timeout=15")
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
    run("apt-get", *apt_args, "update", env=env)
    run("apt-get", *apt_args, "-y", "--no-install-recommends", "install", "sing-box", env=env)


def identity(path):
    if path.exists():
        result = json.loads(path.read_text())
        if result.get("schema") != 1:
            raise RuntimeError("Unsupported deployment identity version")
        return result
    keys = subprocess.check_output([BIN, "generate", "reality-keypair"], text=True)
    private = re.search(r"^PrivateKey:\s+([\w-]{43})$", keys, re.MULTILINE)
    public = re.search(r"^PublicKey:\s+([\w-]{43})$", keys, re.MULTILINE)
    if not private or not public:
        raise RuntimeError("The sing-box REALITY key generator returned an unexpected format")
    return {
        "schema": 1,
        "uuid": subprocess.check_output([BIN, "generate", "uuid"], text=True).strip(),
        "private_key": private[1], "public_key": public[1],
        "short_id": secrets.token_hex(8), "token": secrets.token_urlsafe(32),
    }


def node_config(keys, port, listen="0.0.0.0"):
    return {
        "log": {"level": "warn"},
        "inbounds": [{
            "type": "vless", "tag": "vless-in", "listen": listen, "listen_port": port,
            "users": [{"name": "clash", "uuid": keys["uuid"], "flow": "xtls-rprx-vision"}],
            "tls": {"enabled": True, "server_name": HANDSHAKE, "reality": {
                "enabled": True, "handshake": {"server": HANDSHAKE, "server_port": 443},
                "private_key": keys["private_key"], "short_id": [keys["short_id"]],
            }},
        }],
        "outbounds": [{"type": "direct", "tag": "direct"}],
        "route": {"final": "direct"},
    }


def clash_profile(keys, host, port, rules):
    return f"""allow-lan: false
mode: rule
log-level: warning
proxies:
  - name: VPS-REALITY
    type: vless
    server: {json.dumps(host)}
    port: {port}
    uuid: {json.dumps(keys["uuid"])}
    network: tcp
    udp: true
    tls: true
    flow: xtls-rprx-vision
    servername: {HANDSHAKE}
    client-fingerprint: chrome
    reality-opts:
      public-key: {json.dumps(keys["public_key"])}
      short-id: {json.dumps(keys["short_id"])}
proxy-groups:
  - name: Proxy
    type: select
    proxies: [VPS-REALITY]
""" + rules


def unit(description, start, credentials):
    return f"""[Unit]
Description={description}
Wants=network-online.target
After=network-online.target

[Service]
Type=exec
DynamicUser=yes
{credentials}
ExecStart={start}
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=strict
PrivateTmp=yes
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
AmbientCapabilities=CAP_NET_BIND_SERVICE
Restart=on-failure
RestartSec=3s

[Install]
WantedBy=multi-user.target
""".encode()


def require_available(port):
    with socket.socket() as probe:
        try:
            probe.bind(("0.0.0.0", port))
        except OSError as exc:
            raise RuntimeError(f"TCP {port} is unavailable: {exc.strerror}") from None


def wait_ready(service, port):
    for _ in range(30):
        if status(service, "is-active"):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                    return
            except OSError:
                pass
        time.sleep(0.2)
    raise RuntimeError(f"{service} did not open TCP {port}; see journalctl -u {service}")


def configure(args):
    services = (NODE, SUBSCRIPTION)
    previous = {service: (status(service, "is-active"), status(service, "is-enabled")) for service in services}
    if not STATE.exists() and (
        any((UNITS / service).exists() or any(previous[service]) for service in services) or
        (BASE.exists() and any(BASE.iterdir()))
    ):
        raise RuntimeError("A deployment path is already occupied by an unmanaged installation")

    prior = json.loads(STATE.read_text()) if STATE.exists() else {}
    for service, port, key in [
        (NODE, args.proxy_port, "proxy_port"), (SUBSCRIPTION, args.subscription_port, "subscription_port"),
    ]:
        if not (previous[service][0] and prior.get(key) == port):
            require_available(port)

    certificate_lines = ""
    if args.tls_cert:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(args.tls_cert, args.tls_key)
        certificate_lines = f"\nLoadCredential=cert:{args.tls_cert}\nLoadCredential=key:{args.tls_key}"

    egress = str(ipaddress.IPv4Address(fetch("https://api.ipify.org", 128).decode().strip()))
    provision_binary()
    keys = identity(STATE)
    keys.update(proxy_port=args.proxy_port, subscription_port=args.subscription_port)

    node = json.dumps(node_config(keys, args.proxy_port), indent=2).encode()
    profile = clash_profile(keys, args.host, args.proxy_port, (HERE.parent / "rules/clash.yaml").read_text()).encode()
    files = {
        STATE: (json.dumps(keys).encode(), 0o600),
        BASE / "node.json": (node, 0o600),
        BASE / "subscription.yaml": (profile, 0o600),
        BASE / "token": (keys["token"].encode(), 0o600),
        BASE / "subscription.py": ((HERE / "subscription.py").read_bytes(), 0o700),
        UNITS / NODE: (unit("Single sing-box VLESS + REALITY node",
                            f"{BIN} -c %d/node.json run",
                            f"LoadCredential=node.json:{BASE}/node.json"), 0o644),
        UNITS / SUBSCRIPTION: (unit("Clash Verge subscription endpoint",
                                    f"/usr/bin/python3 %d/server.py {args.subscription_port}",
                                    f"LoadCredential=server.py:{BASE}/subscription.py\n"
                                    f"LoadCredential=profile:{BASE}/subscription.yaml\n"
                                    f"LoadCredential=token:{BASE}/token{certificate_lines}"), 0o644),
    }
    with tempfile.NamedTemporaryFile() as check:
        check.write(node)
        check.flush()
        run(str(BIN), "check", "-c", check.name)

    BASE.mkdir(mode=0o700, exist_ok=True)
    changed = {p: (value, mode) for p, (value, mode) in files.items() if not p.exists() or p.read_bytes() != value or p.stat().st_mode & 0o777 != mode}
    snapshots = {p: (p.read_bytes(), p.stat().st_mode & 0o777) if p.is_file() else None for p in changed}
    relevant = {
        NODE: {BASE / "node.json", UNITS / NODE},
        SUBSCRIPTION: {BASE / "subscription.yaml", BASE / "token", BASE / "subscription.py", UNITS / SUBSCRIPTION},
    }
    started = []
    try:
        for path, (value, mode) in changed.items():
            atomic_write(path, value, mode)
        if any(path.parent == UNITS for path in changed):
            run("systemctl", "daemon-reload")
        for service, port in [(NODE, args.proxy_port), (SUBSCRIPTION, args.subscription_port)]:
            if relevant[service].intersection(changed) or not all(previous[service]):
                started.append(service)
                run("systemctl", "enable", service)
                run("systemctl", "restart", service)
            wait_ready(service, port)
    except Exception:
        # Restore only files and units managed by this project.
        for path, snapshot in snapshots.items():
            if snapshot is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write(path, *snapshot)
        subprocess.run(["systemctl", "daemon-reload"], stdout=sys.stderr, check=False)
        for service in reversed(started):
            was_active, was_enabled = previous[service]
            subprocess.run(["systemctl", "restart" if was_active else "stop", service], stdout=sys.stderr, check=False)
            if not was_enabled:
                subprocess.run(["systemctl", "disable", service], stdout=sys.stderr, check=False)
        raise

    proto = "https" if args.tls_cert else "http"
    return {
        "url": f"{proto}://{args.subscription_host}:{args.subscription_port}/{keys['token']}/subscription.yaml",
        "egress": egress, "sha256": hashlib.sha256(profile).hexdigest(),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", required=True)
    parser.add_argument("--subscription-host", required=True)
    parser.add_argument("--proxy-port", required=True, type=int)
    parser.add_argument("--subscription-port", required=True, type=int)
    parser.add_argument("--tls-cert")
    parser.add_argument("--tls-key")
    args = parser.parse_args()
    try:
        if os.geteuid() != 0 or not shutil.which("systemctl"):
            raise RuntimeError("A root session on a systemd-based VPS is required")
        release = Path("/etc/os-release").read_text()
        if not re.search(r'^ID="?debian"?$', release, re.MULTILINE) or not re.search(
            r'^VERSION_ID="?(12|13)"?$', release, re.MULTILINE
        ):
            raise RuntimeError("This installer targets Debian 12 and 13")
        for name in (args.tls_cert, args.tls_key):
            if name and not re.fullmatch(r"/[A-Za-z0-9_./-]+", name):
                raise RuntimeError("TLS paths must be absolute VPS paths without whitespace")
        if bool(args.tls_cert) != bool(args.tls_key):
            raise RuntimeError("Supply both TLS paths or neither")
        if args.proxy_port == args.subscription_port or any(
            not 1 <= port <= 65535 for port in (args.proxy_port, args.subscription_port)
        ):
            raise RuntimeError("Choose two distinct TCP ports between 1 and 65535")
        with open("/run/lock/clash-vps-bootstrap.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            print(json.dumps(configure(args)), flush=True)
    except (RuntimeError, OSError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"VPS setup failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
