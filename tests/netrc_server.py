"""A loopback server whose host an invented .netrc file holds credentials for.

A client that sends a credential passes requests an auth of its own, so the
credentials a .netrc file holds for the host never reach the server. A test
points one client at the server and reads the Authorization header, if any,
that each request arrived with.
"""

import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

NETRC_LOGIN = "invented-login"
NETRC_PASSWORD = "invented-password"


@contextmanager
def netrc_named_server(monkeypatch, tmp_path, body: bytes):
    """Answer every request with ``body`` as JSON, on a loopback port whose host the file NETRC names holds
    credentials for; yield the server's origin and the (path, Authorization header) of each request."""
    netrc = tmp_path / "netrc"
    netrc.write_text(f"machine 127.0.0.1 login {NETRC_LOGIN} password {NETRC_PASSWORD}\n")
    monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    received = []

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            received.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = answer

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    try:
        # The file names this host: a request sent with no auth of its own would carry its credentials.
        assert requests.utils.get_netrc_auth(origin) == (NETRC_LOGIN, NETRC_PASSWORD)
        yield origin, received
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
