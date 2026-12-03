"""Serve exactly one subscription using systemd's private credentials directory."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import os
from pathlib import Path
import ssl
import sys


class Handler(BaseHTTPRequestHandler):
    timeout = 10
    server_version = "Subscription"
    sys_version = ""

    def do_GET(self):
        self.serve_profile(True)

    def do_HEAD(self):
        self.serve_profile(False)

    def serve_profile(self, include_body):
        requested = self.path.partition("?")[0].encode("utf-8")
        if not hmac.compare_digest(requested, self.server.endpoint):
            self.send_error(404)
            return
        profile = self.server.profile
        self.send_response(200)
        self.send_header("Content-Type", "application/yaml; charset=utf-8")
        self.send_header("Content-Length", str(len(profile)))
        self.send_header("Cache-Control", "private, no-store")
        self.end_headers()
        if include_body:
            self.wfile.write(profile)

    def log_message(self, format, *args):
        # Never record a URL containing the subscription token.
        pass


def main():
    port = int(sys.argv[1])
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    token = (credentials / "token").read_bytes().strip()
    with ThreadingHTTPServer(("0.0.0.0", port), Handler) as server:
        server.endpoint = b"/" + token + b"/subscription.yaml"
        server.profile = (credentials / "profile").read_bytes()
        if (credentials / "cert").is_file():
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.minimum_version = ssl.TLSVersion.TLSv1_2
            tls.load_cert_chain(credentials / "cert", credentials / "key")
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
