#!/usr/bin/env python3
"""Deploy over SSH and verify the published Clash subscription externally."""

import argparse
import gzip
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = Path(__file__).resolve().parent
CLASH_VERGE = Path("/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo")
GEODATA = (
    Path.home() / "Library/Application Support/io.github.clash-verge-rev.clash-verge-rev",
    Path.home() / ".config/mihomo",
)

BOOTSTRAP = """
set -eu
umask 077
if [ "$(id -u)" != 0 ]; then
    printf 'Use a root SSH session or --sudo with noninteractive sudo.\n' >&2
    exit 1
fi
. /etc/os-release
case "$ID:$VERSION_ID" in
    debian:12|debian:13) ;;
    *) printf 'This installer targets Debian 12 and 13.\n' >&2; exit 1 ;;
esac
if ! python3 -c 'import ssl, urllib.request' 2>/dev/null || [ ! -s /etc/ssl/certs/ca-certificates.crt ]; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get -o Acquire::Retries=2 update >&2
    apt-get -o Acquire::Retries=2 -y --no-install-recommends install python3 ca-certificates >&2
fi
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
tar -xzf - -C "$work"
python3 "$work/server/install.py"
"""

MAX_PROFILE_BYTES = 64 * 1024
MIHOMO_RELEASE = "v1.19.33"
MIHOMO_ASSETS = {
    ("Darwin", "aarch64"): ("darwin-arm64", "060b64b0f2c9a310831db0fe4adb2878de67bfa606c311813c1f13966aa504b6"),
    ("Darwin", "x86_64"): ("darwin-amd64-compatible", "eefe967b74312f70b64efa0dfa54929d00c7af8e94416e1b12df09863a40f35b"),
    ("Linux", "aarch64"): ("linux-arm64", "ba408b317080ee265c46cb923a50018c1b82cbd708551cdd46a1e3e307396187"),
    ("Linux", "x86_64"): ("linux-amd64-compatible", "386508bfb1c72c43b6a0eda73708ecdce82546581b0ebcb16366c53757c622b6"),
}


def valid_host(value):
    try:
        return str(ipaddress.IPv4Address(value))
    except ValueError:
        pass
    labels = value.rstrip(".").split(".")
    if len(value) <= 253 and all(
        re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label) for label in labels
    ):
        return value.rstrip(".")
    raise argparse.ArgumentTypeError("Use an IPv4 address or a DNS name")


def port(value):
    number = int(value)
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("Port must be between 1 and 65535")
    return number


def options():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", help="SSH target such as root@vpn.example.com")
    parser.add_argument("--host", type=valid_host, help="Public node address if different from the SSH target")
    parser.add_argument("--subscription-host", type=valid_host, help="Public subscription address if different")
    parser.add_argument("--ssh-port", type=port, default=22)
    parser.add_argument("--proxy-port", type=port, default=443)
    parser.add_argument("--subscription-port", type=port, default=9090)
    parser.add_argument("--sudo", action="store_true", help="Use sudo -n on the VPS")
    parser.add_argument("--tls-cert", help="Absolute path of a CA-signed full chain on the VPS")
    parser.add_argument("--tls-key", help="Absolute path of its matching key on the VPS")
    parser.add_argument("--mihomo", type=Path, help="Path to a recent Mihomo executable on this computer")
    args = parser.parse_args()
    user, separator, host = args.target.rpartition("@")
    if (separator and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", user)) or args.target.startswith("-"):
        parser.error("Use an SSH target such as root@vpn.example.com")
    try:
        ssh_host = valid_host(host)
    except argparse.ArgumentTypeError as exc:
        parser.error(str(exc))
    args.host = args.host or ssh_host
    args.subscription_host = args.subscription_host or args.host
    if args.proxy_port == args.subscription_port:
        parser.error("Node and subscription ports must differ")
    if bool(args.tls_cert) != bool(args.tls_key):
        parser.error("Supply both TLS paths or neither")
    return args


def get_mihomo(explicit, directory):
    if explicit:
        candidate = explicit.expanduser().resolve()
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            raise RuntimeError("--mihomo must point to an executable file")
        return candidate
    installed = shutil.which("mihomo")
    if installed:
        return Path(installed)
    if CLASH_VERGE.is_file() and os.access(CLASH_VERGE, os.X_OK):
        return CLASH_VERGE
    machine = platform.machine().lower()
    machine = {"arm64": "aarch64", "amd64": "x86_64"}.get(machine, machine)
    asset = MIHOMO_ASSETS.get((platform.system(), machine))
    if not asset:
        raise RuntimeError("Install Mihomo and pass --mihomo on this platform")
    variant, expected = asset
    name = f"mihomo-{variant}-{MIHOMO_RELEASE}.gz"
    url = f"https://github.com/MetaCubeX/mihomo/releases/download/{MIHOMO_RELEASE}/{name}"
    print(f"Downloading the pinned Mihomo verifier {MIHOMO_RELEASE}.", file=sys.stderr)
    with urllib.request.urlopen(url, timeout=20) as response:
        package = response.read(60 * 1024 * 1024 + 1)
    if hashlib.sha256(package).hexdigest() != expected:
        raise RuntimeError("The official Mihomo download failed SHA256 verification")
    binary = directory / "mihomo"
    binary.write_bytes(gzip.decompress(package))
    binary.chmod(0o700)
    return binary


def pack():
    stream = io.BytesIO()
    paths = ["server/install.py", "server/subscription.py", "rules/clash.yaml"]
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for name in paths:
            data = (HERE / name).read_bytes()
            entry = tarfile.TarInfo(name)
            entry.mode = 0o600
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    return stream.getvalue()


def install(args):
    flags = [
        "--host", args.host, "--subscription-host", args.subscription_host,
        "--proxy-port", str(args.proxy_port), "--subscription-port", str(args.subscription_port),
    ]
    if args.tls_cert:
        flags.extend(["--tls-cert", args.tls_cert, "--tls-key", args.tls_key])
    remote = BOOTSTRAP.rstrip() + " " + shlex.join(flags)
    command = ("sudo -n " if args.sudo else "") + "sh -c " + shlex.quote(remote)
    result = subprocess.run(
        ["ssh", "-T", "-p", str(args.ssh_port), "-o", "StrictHostKeyChecking=yes",
         "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
         "--", args.target, command],
        input=pack(), stdout=subprocess.PIPE, check=True,
    )
    return json.loads(result.stdout)


def download(result):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    endpoint = urllib.parse.urlsplit(result["url"])
    with opener.open(result["url"], timeout=12) as response:
        if response.geturl() != result["url"]:
            raise RuntimeError("Subscription redirected to a different URL")
        content = response.read(MAX_PROFILE_BYTES + 1)
    if len(content) > MAX_PROFILE_BYTES or hashlib.sha256(content).hexdigest() != result["sha256"]:
        raise RuntimeError("Public subscription does not match the VPS file")
    invalid = endpoint._replace(path="/subscription.yaml").geturl()
    try:
        with opener.open(invalid, timeout=8):
            pass
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return content
        raise RuntimeError(f"Tokenless request returned HTTP {exc.code}, expected 404") from None
    raise RuntimeError("Subscription is available at the tokenless path")


def wait_for_listener(process, port):
    for _ in range(45):
        if process.poll() is not None:
            break
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return
        except OSError:
            time.sleep(0.15)
    raise RuntimeError("The isolated Mihomo listener failed to start")


def verify_egress(profile, core, expected):
    with tempfile.TemporaryDirectory(prefix="clash-vps-check-") as work:
        directory = Path(work)
        for name in ("geosite.dat", "Country.mmdb"):
            for source in GEODATA:
                data = source / name
                if data.is_file():
                    shutil.copyfile(data, directory / name)
                    break
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            listen_port = reservation.getsockname()[1]
        config = directory / "profile.yaml"
        config.write_bytes(f'mixed-port: {listen_port}\nbind-address: "127.0.0.1"\n'.encode() + profile)
        command = [core, "-d", directory, "-f", config]
        with (directory / "mihomo.log").open("w+") as log:
            check = subprocess.run(command + ["-t"], stdout=log, stderr=log, timeout=45)
            if check.returncode:
                raise RuntimeError("Mihomo did not validate the downloaded YAML; check its version and GeoSite files")
            with subprocess.Popen(command, stdout=log, stderr=log) as process:
                try:
                    wait_for_listener(process, listen_port)
                    curl = [
                        "curl", "--proxy", f"http://127.0.0.1:{listen_port}", "--noproxy", "",
                        "--fail", "--silent", "--connect-timeout", "7", "--max-time", "10",
                    ]
                    for url in ("https://api.ipify.org", "https://api4.ipify.org"):
                        probe = subprocess.run(curl + [url], capture_output=True, text=True)
                        if probe.returncode == 0:
                            if probe.stdout.strip() != expected:
                                raise RuntimeError("The proxy exit does not match the IPv4 reported by the VPS")
                            return
                    raise RuntimeError("No HTTPS probe completed through the downloaded profile")
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()


def main():
    args = options()
    try:
        if not all(shutil.which(name) for name in ("ssh", "curl")):
            raise RuntimeError("Install OpenSSH and curl on the deployment computer")
        with tempfile.TemporaryDirectory(prefix="clash-vps-tools-") as temporary:
            core = get_mihomo(args.mihomo, Path(temporary))
            result = install(args)
            print("VPS services started. Checking from the deployment computer.", file=sys.stderr)
            profile = download(result)
            verify_egress(profile, core, result["egress"])
            print(f"Verified proxy exit: {result['egress']}")
            print(f"Private Clash Verge subscription: {result['url']}")
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
        print(f"Deployment or verification incomplete: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
