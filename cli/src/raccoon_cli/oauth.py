"""First-party OAuth authorization code flow. The callback is local and short lived."""

import base64
import hashlib
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from . import client
from .client import Problem


class Callback(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass  # The request URL contains a code.

    def do_GET(self):
        url = urlsplit(self.path)
        params = parse_qs(url.query, keep_blank_values=True)
        state = params.get("state", [])
        valid = (
            url.path == "/callback" and not url.scheme and not url.netloc and not url.fragment
            and self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"
            and len(state) == 1 and state[0].isascii()
            and secrets.compare_digest(state[0], self.server.state)
        )
        codes = params.get("code", [])
        if valid and "error" in params:
            self.server.result = ""
        elif valid and len(codes) == 1 and codes[0]:
            self.server.result = codes[0]
        recognized = self.server.result is not None
        self.send_response(200 if recognized else 400)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(b"Return to your raccoon.fm terminal." if recognized else b"Invalid callback.")


class Listener(HTTPServer):
    result = None

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(3)
        return connection, address

    def handle_error(self, request, client_address):
        pass  # No callback contents or tracebacks on stderr.


def login():
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    with Listener(("127.0.0.1", 0), Callback) as server:
        server.state = state
        redirect = f"http://127.0.0.1:{server.server_port}/callback"
        query = urlencode({
            **client.CLIENT, "response_type": "code", "scope": "workspace:read", "state": state,
            "redirect_uri": redirect, "code_challenge_method": "S256", "code_challenge": challenge,
        })
        if not webbrowser.open(f"{client.ORIGIN}{client.OAUTH_PATH}/authorize?{query}"):
            raise Problem("browser_required", 3)
        deadline = time.monotonic() + 600
        while server.result is None:
            server.timeout = deadline - time.monotonic()
            if server.timeout <= 0:
                raise Problem("sign_in_expired", 3)
            server.handle_request()
        if not server.result:
            raise Problem("access_denied", 3)
    return client.exchange(
        grant_type="authorization_code", code=server.result, code_verifier=verifier, redirect_uri=redirect,
    )
