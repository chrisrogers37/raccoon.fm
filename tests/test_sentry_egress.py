"""Outbound-payload tests for Sentry secret egress.

These tests assert on the bytes that would leave the process, not on
configuration. A scrubber verified only in isolation can pass while the real
SDK still ships secrets from a code path the scrubber never walks. Each test
therefore boots the real _init_sentry
against a local HTTP sink, drives a real error path, and inspects what the
SDK actually POSTed.
"""

import gzip
import json
import logging
import string
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest
from sentry_sdk.transport import Transport

from raccoon import _init_sentry, _strip_pii
from raccoon.spotify.auth import SpotifyAuthManager
from raccoon.spotify.credentials import SpotifyCredentials
from raccoon.spotify.exceptions import SpotifyTokenError
from tests.google_sign_in import unsigned_id_token

# Distinctive values so a substring search over the payload cannot produce a
# false negative through coincidental encoding.
AUTH_CODE = "SECRETMARKER-auth-code-8f14e45fceea"
ACCESS_TOKEN = "SECRETMARKER-access-token-c9f0f895fb98"
REFRESH_TOKEN = "SECRETMARKER-refresh-token-45c48cce2e2d"
CLIENT_SECRET = "SECRETMARKER-client-secret-d3d9446802a4"
SPOTIFY_VERIFIER = "SECRETMARKER-spotify-verifier-6512bd43d9caa6e02c990b0a82652dca"
REDIRECT = "http://127.0.0.1:8000/spotify/callback"
# URL-safe characters to fill a Spotify-shaped token to the lengths Spotify issues.
SPOTIFY_TOKEN_FILLER = "SECRETMARKERspotify" * 20
ALL_SECRETS = (AUTH_CODE, ACCESS_TOKEN, REFRESH_TOKEN, CLIENT_SECRET, SPOTIFY_VERIFIER)

# The markers above are deliberately unlike real OAuth material, so they
# exercise the key and known-secret paths. This one carries the BQ prefix
# and length that the shape locator keys on.
SHAPED_ACCESS_TOKEN = "BQ" + "SECRETMARKERaccesstoken" + "A" * 35

# Each test logs through shuffify's loggers, which a migration run earlier in
# the session may have disabled.
pytestmark = pytest.mark.usefixtures("shuffify_logs")


class _SinkHandler(BaseHTTPRequestHandler):
    """Collects envelope bodies, transparently decompressing them."""

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        encoding = (self.headers.get("Content-Encoding") or "").lower()
        if encoding == "gzip":
            body = gzip.decompress(body)
        elif encoding == "deflate":
            body = zlib.decompress(body)
        self.server.captured.append(body)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


@pytest.fixture
def sentry_sink():
    """A local Sentry ingest that records raw envelope bodies."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SinkHandler)
    server.captured = []
    # Default poll_interval is 0.5s, which server.shutdown() blocks on --
    # half a second of teardown per test, for six tests.
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def sentry_client_teardown():
    """Close the global Sentry client so it cannot leak into other tests."""
    yield
    import sentry_sdk

    client = sentry_sdk.get_client()
    if client is not None:
        client.close(timeout=2.0)
    sentry_sdk.init(dsn="")


def _sink_config(server):
    port = server.server_address[1]

    class SinkConfig:
        SENTRY_DSN = f"http://aaaabbbbccccdddd@127.0.0.1:{port}/1"
        SENTRY_ENVIRONMENT = "test"
        SENTRY_TRACES_SAMPLE_RATE = 0.0
        SENTRY_PROFILES_SAMPLE_RATE = 0.0
        SENTRY_RELEASE = ""
        # Production's API always holds this, and _init_sentry registers it
        # for exact-match free-text redaction. Declaring it here keeps the
        # sink boot faithful to the real one.
        GOOGLE_CLIENT_SECRET = CLIENT_SECRET

    return SinkConfig


def _trigger_token_exchange_error():
    """Drive the real exchange_code failure path.

    A malformed expires_in makes TokenInfo.from_dict raise while OAuth
    material is still in scope. The error log reports only the exception type.
    """
    credentials = SpotifyCredentials(
        client_id="test-client-id",
    )
    manager = SpotifyAuthManager(credentials)

    class _MalformedResponse:
        status_code = 200
        text = "ok"

        @staticmethod
        def json():
            return {
                "access_token": ACCESS_TOKEN,
                "refresh_token": REFRESH_TOKEN,
                "token_type": "Bearer",
                "expires_in": "not-a-number",
            }

    with patch("raccoon.spotify.auth.requests.post", return_value=_MalformedResponse):
        with pytest.raises(SpotifyTokenError):
            manager.exchange_code(AUTH_CODE, code_verifier=SPOTIFY_VERIFIER, redirect_uri=REDIRECT)


def _flush_and_read(server):
    import sentry_sdk

    # flush() can return without delivering when the transport worker is
    # starved — on a loaded machine that turns "no secrets on the wire" into
    # a race that passes for the wrong reason. Wait for the envelope itself.
    sentry_sdk.flush(timeout=30)
    deadline = time.monotonic() + 30
    while not server.captured and time.monotonic() < deadline:
        time.sleep(0.05)
    return b"\n".join(server.captured).decode("utf-8", errors="replace")


class TestSentryEgress:
    """What actually leaves the process on a token-path exception."""

    @pytest.mark.parametrize("path,flow", [("/spotify/callback", "Spotify"), ("/auth/google/callback", "Google")])
    def test_callback_query_is_absent_from_logs_and_reports(
        self, path, flow, sentry_sink, sentry_client_teardown, caplog
    ):
        from flask import Flask, request

        from raccoon.routes.core import _log_oauth_error

        config = _sink_config(sentry_sink)
        config.SENTRY_TRACES_SAMPLE_RATE = 1.0
        assert _init_sentry(config)
        app = Flask(__name__)

        @app.get(path)
        def callback():
            _log_oauth_error(flow, request.args["error"])
            return "", 204

        query = {name: f"sample-{name}-value" for name in ("code", "state", "error", "error_description")}
        assert app.test_client().get(path, query_string=query).status_code == 204
        payload = _flush_and_read(sentry_sink)
        assert "returned an authorization error" in payload
        assert '"transaction"' in payload
        assert f"{flow} returned an authorization error: other" in caplog.text
        assert all(value not in payload and value not in caplog.text for value in query.values())

    def test_token_exchange_error_sends_no_secrets(
        self, sentry_sink, sentry_client_teardown
    ):
        """The real failure path must not put OAuth material on the wire."""
        assert _init_sentry(_sink_config(sentry_sink)) is True

        _trigger_token_exchange_error()
        payload = _flush_and_read(sentry_sink)

        # The report must still be delivered — scrubbing is not silencing.
        assert payload, "no envelope was sent; the error path stopped reporting"
        assert "Token exchange failed (TypeError)" in payload
        assert '"exception"' not in payload

        for secret in ALL_SECRETS:
            assert secret not in payload, f"{secret[:24]}... egressed to Sentry"

    def test_scrubber_catches_frame_vars_when_capture_is_forced_on(
        self, sentry_sink, sentry_client_teardown
    ):
        """Second layer holds on its own.

        Frame-local capture is disabled at init, so the before_send walk over
        exception frames would be untestable — and silently rot — without
        forcing capture back on. This pins it as live defense in depth.
        """
        import sentry_sdk

        real_init = sentry_sdk.init

        def _init_with_locals(*args, **kwargs):
            kwargs["include_local_variables"] = True
            return real_init(*args, **kwargs)

        with patch("sentry_sdk.init", side_effect=_init_with_locals):
            assert _init_sentry(_sink_config(sentry_sink)) is True

        def emit_with_locals(code, code_verifier, token_data, client_secret, diagnostic):
            try:
                raise RuntimeError("Simulated application failure")
            except RuntimeError:
                _emit_error("Simulated frame redaction check", exc_info=True)

        emit_with_locals(
            AUTH_CODE, SPOTIFY_VERIFIER, {"access_token": ACCESS_TOKEN, "refresh_token": REFRESH_TOKEN},
            CLIENT_SECRET, "safe-frame-local-2e17",
        )
        payload = _flush_and_read(sentry_sink)

        assert '"vars"' in payload, (
            "frame locals were not captured; this test no longer exercises "
            "the scrubber walk it exists to pin"
        )
        assert "safe-frame-local-2e17" in payload
        for secret in ALL_SECRETS:
            assert secret not in payload, f"{secret[:24]}... survived scrubbing"


def _emit_error(message, *args, exc_info=False, extra=None):
    """Log a real ERROR through a shuffify logger so the integration sees it.

    The record goes to Logger.handle, where logger.error sends its records,
    so every handler, the Sentry LoggingIntegration included, takes it the
    way it takes a production log call. event_level=WARNING means it becomes
    a Sentry event.
    """
    logger = logging.getLogger("shuffify.tests.free_text_egress")
    record = logging.LogRecord(
        logger.name, logging.ERROR, __file__, 0, message, args, sys.exc_info() if exc_info else None
    )
    record.__dict__.update(extra or {})
    logger.handle(record)


class TestFreeTextEgress:
    """Secrets interpolated into text, not stored under a key.

    Key-based redaction cannot see these. Each test asserts both that the
    secret is off the wire and that the surface carrying it was actually
    present -- a payload that never contained the message would satisfy the
    first assertion while proving nothing.
    """

    def test_interpolated_secrets_in_log_message_do_not_egress(
        self, sentry_sink, sentry_client_teardown
    ):
        """f-string interpolation into the message text."""
        assert _init_sentry(_sink_config(sentry_sink)) is True

        _emit_error(
            f"Token exchange failed for {SHAPED_ACCESS_TOKEN} " f"using {CLIENT_SECRET}"
        )
        payload = _flush_and_read(sentry_sink)

        assert payload, "no envelope was sent"
        # The message still arrived; only the secret spans were replaced.
        assert "Token exchange failed" in payload
        assert SHAPED_ACCESS_TOKEN not in payload
        assert CLIENT_SECRET not in payload

    def test_secret_in_log_params_does_not_egress(
        self, sentry_sink, sentry_client_teardown
    ):
        """logger.error("... %s", token) puts the token in logentry.params."""
        assert _init_sentry(_sink_config(sentry_sink)) is True

        _emit_error("Token refresh failed for %s", SHAPED_ACCESS_TOKEN)
        payload = _flush_and_read(sentry_sink)

        assert "Token refresh failed" in payload
        assert SHAPED_ACCESS_TOKEN not in payload

    def test_secret_in_exception_string_does_not_egress(
        self, sentry_sink, sentry_client_teardown
    ):
        """exception.values[].value is free text the key walk never reads."""
        assert _init_sentry(_sink_config(sentry_sink)) is True

        try:
            raise SpotifyTokenError(f"refresh rejected: refresh_token={REFRESH_TOKEN}")
        except SpotifyTokenError:
            _emit_error("token refresh failed", exc_info=True)

        payload = _flush_and_read(sentry_sink)

        assert '"exception"' in payload
        assert "refresh rejected" in payload
        assert REFRESH_TOKEN not in payload

    def test_secret_in_breadcrumb_message_does_not_egress(
        self, sentry_sink, sentry_client_teardown
    ):
        """Breadcrumbs ride along with the next event and carry free text."""
        import sentry_sdk

        assert _init_sentry(_sink_config(sentry_sink)) is True

        sentry_sdk.add_breadcrumb(
            category="auth", message=f"exchanging code={AUTH_CODE}"
        )
        _emit_error("auth flow failed")
        payload = _flush_and_read(sentry_sink)

        assert '"breadcrumbs"' in payload
        assert "exchanging" in payload
        assert AUTH_CODE not in payload


class TestPersonalDataEgress:
    """Only warnings and errors ride along with an event as breadcrumbs.

    Redaction removes secrets by key and by shape, and a name is neither, so a
    line below WARNING that names a person is kept off the wire by not being
    sent at all.
    """

    DISPLAY_NAME = "Marker Display Name 5d41"

    def test_an_info_line_naming_a_person_does_not_egress(
        self, sentry_sink, sentry_client_teardown, shuffify_logs
    ):
        assert _init_sentry(_sink_config(sentry_sink)) is True

        logging.getLogger("raccoon.routes.core").info(
            "User %s authenticated successfully", self.DISPLAY_NAME
        )
        _emit_error("sign-in follow-up failed")
        payload = _flush_and_read(sentry_sink)

        # The line was logged, so the integration saw it, and the event arrived.
        assert self.DISPLAY_NAME in shuffify_logs.text
        assert "sign-in follow-up failed" in payload
        assert self.DISPLAY_NAME not in payload


class TestEdgeHeaderEgress:
    """A report carries neither edge header's value, nor a value the api shares with the edge.

    Sentry records request headers when the request arrives, before the app
    removes the edge's two headers. Each case leaves the work to one redaction:
    a header's value under its name, with no value registered, or a registered
    value in an exception's text, with no header.
    """

    VISITOR = "203.0.113.42"
    PRESENTED = "presented-edge-origin-value-4b8e1c0d"
    EDGE_VALUE = "SECRETMARKER-edge-origin-0f5a9c1e7d3b"

    @pytest.mark.parametrize(
        ("header", "value"),
        [
            ("X-Raccoon-Visitor-Authorization", VISITOR),
            ("X-Raccoon-Origin-Authorization", PRESENTED),
            ("X-Middleware-Request-X-Raccoon-Visitor-Authorization", VISITOR),
            ("X-Middleware-Request-X-Raccoon-Origin-Authorization", PRESENTED),
        ],
        ids=["visitor", "origin", "middleware-visitor", "middleware-origin"],
    )
    def test_an_edge_header_is_redacted_by_its_name(self, sentry_sink, sentry_client_teardown, header, value):
        from flask import Flask

        assert _init_sentry(_sink_config(sentry_sink))
        app = Flask(__name__)

        @app.get("/api/example")
        def example():
            _emit_error("the example request failed")
            return "", 204

        headers = {header: value, "X-Example-Marker": "kept-header-7c1d"}
        assert app.test_client().get("/api/example", headers=headers).status_code == 204
        payload = _flush_and_read(sentry_sink)

        # The event arrived with the request's headers.
        assert "the example request failed" in payload
        assert "kept-header-7c1d" in payload
        assert value not in payload

    @pytest.mark.parametrize("attr", ["EDGE_ORIGIN_SECRET", "EDGE_ORIGIN_SECRET_NEXT"])
    def test_a_configured_edge_value_is_redacted_from_an_exception(self, sentry_sink, sentry_client_teardown, attr):
        config = _sink_config(sentry_sink)
        setattr(config, attr, self.EDGE_VALUE)
        assert _init_sentry(config)

        # The value is in the exception's text alone: in a log line it would stay
        # in the breadcrumbs of later reports, where nothing registers it.
        try:
            raise ValueError(f"the edge sent {self.EDGE_VALUE}")
        except ValueError:
            _emit_error("the edge request failed", exc_info=True)
        payload = _flush_and_read(sentry_sink)

        assert "the edge sent" in payload
        assert self.EDGE_VALUE not in payload


class TestIssuedTokenShapes:
    """Unit-level coverage of the shape locator: a code or token of a shape Spotify issues is redacted whole."""

    # Prefix and length of each, as Spotify issues them: a code, an access token from a code exchange and
    # one from a refresh, and a refresh token.
    SHAPES = {"code": ("AQ", 295), "access-token": ("BQ", 254), "refreshed-access-token": ("BQ", 386),
              "refresh-token": ("AQ", 131)}

    @pytest.mark.parametrize("prefix, length", list(SHAPES.values()), ids=list(SHAPES))
    def test_a_token_of_an_issued_shape_is_redacted_whole(self, prefix, length):
        # Spelled with every character a URL-safe token may hold.
        url_safe = string.ascii_letters + string.digits + "-_"
        token = prefix + (url_safe * 7)[: length - len(prefix)]
        assert len(token) == length

        event = _strip_pii({"message": f"Spotify sent {token} back"}, None)

        assert event["message"] == "Spotify sent [Filtered] back"


class TestStripPiiExceptionFrames:
    """Unit-level coverage of the exception-frame walk."""

    def _event_with_vars(self, frame_vars):
        return {
            "exception": {
                "values": [
                    {
                        "type": "TypeError",
                        "stacktrace": {"frames": [{"vars": dict(frame_vars)}]},
                    }
                ]
            }
        }

    def test_redacts_bare_code_and_token_dicts(self):
        event = self._event_with_vars(
            {
                "code": AUTH_CODE,
                "token_data": {"access_token": ACCESS_TOKEN},
                "token_info": {"refresh_token": REFRESH_TOKEN},
            }
        )

        scrubbed = _strip_pii(event, None)

        frame = scrubbed["exception"]["values"][0]["stacktrace"]["frames"][0]
        assert frame["vars"]["code"] == "[Filtered]"
        assert frame["vars"]["token_data"] == "[Filtered]"
        assert frame["vars"]["token_info"] == "[Filtered]"
        assert AUTH_CODE not in json.dumps(scrubbed)

    def test_redacts_a_client_id_under_its_key(self):
        event = self._event_with_vars({"client_id": "fedcba9876543210fedcba9876543210"})

        frame = _strip_pii(event, None)["exception"]["values"][0]["stacktrace"]["frames"][0]

        assert frame["vars"]["client_id"] == "[Filtered]"

    def test_keeps_diagnostic_keys_that_merely_contain_code(self):
        """Over-redaction defeats the point of the error reporter."""
        event = self._event_with_vars({"status_code": 500, "error_code": "E42"})

        frame = _strip_pii(event, None)["exception"]["values"][0]["stacktrace"][
            "frames"
        ][0]

        assert frame["vars"]["status_code"] == 500
        assert frame["vars"]["error_code"] == "E42"

    def test_walks_threads_and_top_level_stacktrace(self):
        event = {
            "stacktrace": {"frames": [{"vars": {"code": AUTH_CODE}}]},
            "threads": {
                "values": [{"stacktrace": {"frames": [{"vars": {"code": AUTH_CODE}}]}}]
            },
        }

        scrubbed = _strip_pii(event, None)

        assert AUTH_CODE not in json.dumps(scrubbed)

    def test_tolerates_frames_without_vars(self):
        event = {
            "exception": {
                "values": [{"stacktrace": {"frames": [{"filename": "a.py"}]}}]
            }
        }

        assert _strip_pii(event, None) == event


class TestSpotifyConnectEgress:
    """What leaves the process when Spotify connect material reaches an event."""

    def test_a_refresh_token_and_a_kept_verifier_under_keys_do_not_egress(self, sentry_sink, sentry_client_teardown):
        assert _init_sentry(_sink_config(sentry_sink)) is True

        kept = {
            "state": "connect-state", "verifier": SPOTIFY_VERIFIER, "workspace_id": 7,
            "client_id": "fedcba9876543210fedcba9876543210", "credential_generation": 3,
            "previous_client_id": "beef" * 8,
        }
        _emit_error("spotify connect failed", extra={
            "refresh_token": REFRESH_TOKEN, "spotify_connect": kept, "dashboard_url": "cafe" * 8,
        })
        payload = _flush_and_read(sentry_sink)

        assert "spotify connect failed" in payload
        assert '"refresh_token"' in payload and '"spotify_connect"' in payload
        assert REFRESH_TOKEN not in payload
        assert SPOTIFY_VERIFIER not in payload
        assert "fedcba9876543210fedcba9876543210" not in payload
        assert "beef" * 8 not in payload
        assert "cafe" * 8 not in payload

    @pytest.mark.parametrize("prefix, length", list(TestIssuedTokenShapes.SHAPES.values()),
                             ids=list(TestIssuedTokenShapes.SHAPES))
    def test_a_token_of_an_issued_shape_in_a_message_or_an_exception_does_not_egress(
        self, sentry_sink, sentry_client_teardown, prefix, length
    ):
        assert _init_sentry(_sink_config(sentry_sink)) is True
        token = prefix + SPOTIFY_TOKEN_FILLER[: length - len(prefix)]

        try:
            raise ValueError(f"Spotify answered with {token}")
        except ValueError:
            _emit_error(f"the connect kept {token}", exc_info=True)
        payload = _flush_and_read(sentry_sink)

        assert "Spotify answered with" in payload and "the connect kept" in payload
        assert token not in payload
        assert "SECRETMARKER" not in payload


# Google sign-in material: an ID token as the sign-in receives one (unsigned,
# an empty third segment), the same token signed, a Google access token, and a
# PKCE code verifier, which has no shape a scrubber could know.
ID_TOKEN = unsigned_id_token("marker-state", sub="SECRETMARKER-google-sub-1679091c")
SIGNED_ID_TOKEN = ID_TOKEN + "c2lnbmF0dXJlLW1hcmtlci04ZjE0ZTQ1Zg"
GOOGLE_ACCESS_TOKEN = "ya29." + "SECRETMARKERgoogleaccesstoken" + "A" * 30
CODE_VERIFIER = "SECRETMARKER-code-verifier-c81e728d9d4c2f636f067f89cc14862c"


class TestGoogleSignInEgress:
    """What leaves the process when Google sign-in material reaches an event."""

    def test_an_id_token_and_a_code_verifier_under_keys_do_not_egress(self, sentry_sink, sentry_client_teardown):
        assert _init_sentry(_sink_config(sentry_sink)) is True

        _emit_error("google sign-in failed", extra={"id_token": ID_TOKEN, "code_verifier": CODE_VERIFIER})
        payload = _flush_and_read(sentry_sink)

        assert "google sign-in failed" in payload
        assert '"id_token"' in payload and '"code_verifier"' in payload
        assert ID_TOKEN not in payload
        assert CODE_VERIFIER not in payload

    @pytest.mark.parametrize(
        "token", [ID_TOKEN, SIGNED_ID_TOKEN, GOOGLE_ACCESS_TOKEN], ids=["unsigned-jwt", "jwt", "google-access-token"]
    )
    def test_a_token_in_a_message_or_an_exception_does_not_egress(self, sentry_sink, sentry_client_teardown, token):
        assert _init_sentry(_sink_config(sentry_sink)) is True

        try:
            raise ValueError(f"Google answered with {token}")
        except ValueError:
            _emit_error(f"the sign-in kept {token}", exc_info=True)
        payload = _flush_and_read(sentry_sink)

        assert "Google answered with" in payload and "the sign-in kept" in payload
        assert token not in payload
        assert "SECRETMARKER" not in payload

    def test_the_id_token_key_redacts_a_value_of_any_shape(self):
        # The key carries it: a value cut short or wrapped has no token shape to match.
        opaque = "SECRETMARKER-opaque-sign-in-value"

        event = _strip_pii({"extra": {"id_token": opaque}, "message": f"kept id_token={opaque}"}, None)

        assert event["extra"]["id_token"] == "[Filtered]"
        assert event["message"] == "kept id_token=[Filtered]"

    @pytest.mark.parametrize("token", [ID_TOKEN, SIGNED_ID_TOKEN, GOOGLE_ACCESS_TOKEN])
    def test_a_token_is_redacted_whole(self, token):
        event = _strip_pii({"message": f"Google sent {token} back"}, None)

        assert event["message"] == "Google sent [Filtered] back"


class _RecordingTransport(Transport):
    """Keeps each envelope the SDK hands over instead of sending it.

    The HTTP sink above receives envelopes on the SDK's worker thread, so it
    cannot show that no second event is still on its way. This transport is
    called as each event is captured, so a count of its events is exact, and
    serialize() gives the bytes an HTTP transport would send.
    """

    def __init__(self):
        super().__init__()
        self.envelopes = []

    def capture_envelope(self, envelope):
        self.envelopes.append(envelope)

    def events(self):
        return [event for envelope in self.envelopes if (event := envelope.get_event()) is not None]

    def payload(self):
        return b"".join(envelope.serialize() for envelope in self.envelopes).decode("utf-8", errors="replace")


class _RecordedConfig:
    # The recording transport stands in for HTTP, so this DSN is never contacted.
    SENTRY_DSN = "http://aaaabbbbccccdddd@127.0.0.1:9/1"
    SENTRY_ENVIRONMENT = "test"
    SENTRY_TRACES_SAMPLE_RATE = 0.0
    SENTRY_PROFILES_SAMPLE_RATE = 0.0
    SENTRY_RELEASE = ""


class _NoDsnConfig(_RecordedConfig):
    SENTRY_DSN = ""


def _init_recording(config):
    """Run the real _init_sentry, handing the SDK a recording transport."""
    import sentry_sdk

    transport = _RecordingTransport()
    real_init = sentry_sdk.init

    def init(*args, **kwargs):
        return real_init(*args, transport=transport, **kwargs)

    with patch("sentry_sdk.init", side_effect=init):
        initialized = _init_sentry(config)
    return initialized, transport


def _app_failing_in(where):
    """A Flask app with the real error handlers whose one API route fails in the view or after it."""
    from flask import Flask

    from raccoon.error_handlers import register_error_handlers

    app = Flask(__name__)
    register_error_handlers(app)

    def fail():
        raise RuntimeError(f"the request carried {SHAPED_ACCESS_TOKEN}")

    @app.post("/api/failure")
    def failure():
        if where == "view":
            fail()
        return {"success": True}

    @app.after_request
    def after(response):
        # Flask runs this again on the error response, so it fails only once.
        if where == "after_request" and response.status_code == 200:
            fail()
        return response

    return app


def _stack(event):
    [exception] = event["exception"]["values"]
    return exception["type"], [frame["function"] for frame in exception["stacktrace"]["frames"]]


class TestUnexpectedFailureReports:
    """An unexpected failure reaches Sentry as one event carrying its stack."""

    @pytest.mark.parametrize("where", ["view", "after_request"])
    def test_an_unhandled_route_error_sends_one_event_with_its_stack(
        self, sentry_client_teardown, shuffify_logs, where
    ):
        initialized, transport = _init_recording(_RecordedConfig)
        assert initialized
        body = {"note": "Marker playlist note 7e2a"}

        response = _app_failing_in(where).test_client().post("/api/failure", json=body)

        assert response.status_code == 500
        [event] = transport.events()
        kind, functions = _stack(event)
        assert kind == "RuntimeError" and "fail" in functions
        payload = transport.payload()
        assert "the request carried" in payload
        assert body["note"] not in payload
        assert "SECRETMARKER" not in payload
        [line] = [record for record in shuffify_logs.records if record.msg == "Internal server error in %s (%s)"]
        assert line.exc_info is None and line.module == "error_handlers"

    def test_a_worker_failure_sends_one_event_with_its_stack(self, db_app, sentry_client_teardown, shuffify_logs):
        from raccoon.models.db import db
        from raccoon.services.operations.repository import OperationRepository
        from raccoon.worker import OperationWorker
        from tests.workspaces import new_workspace

        workspace = new_workspace(spotify_id="alice", display_name="Alice")
        db.session.add(workspace)
        db.session.commit()
        repository = OperationRepository()
        accepted = repository.enqueue(kind="example", workspace_id=workspace.id, targets=["a"], payload={})

        def fail(_runtime):
            raise RuntimeError(f"the command carried {SHAPED_ACCESS_TOKEN}")

        initialized, transport = _init_recording(_RecordedConfig)
        assert initialized
        worker = OperationWorker(db_app, repository=repository, handlers={"example": fail}, heartbeat_interval=0)

        assert worker.run_once()

        assert repository.get(accepted.id).state == "failed"
        [event] = transport.events()
        kind, functions = _stack(event)
        assert kind == "RuntimeError" and "fail" in functions
        assert "SECRETMARKER" not in transport.payload()
        [line] = [record for record in shuffify_logs.records if record.msg == "Operation %s did not complete (%s)"]
        assert line.getMessage() == f"Operation {accepted.id} did not complete (RuntimeError)"
        assert line.exc_info is None and line.module == "worker"

    def test_without_a_dsn_a_route_error_is_logged_and_nothing_is_sent(self, sentry_client_teardown, shuffify_logs):
        initialized, transport = _init_recording(_NoDsnConfig)
        assert initialized is False

        response = _app_failing_in("view").test_client().post("/api/failure", json={})

        assert response.status_code == 500
        assert "Internal server error in failure (RuntimeError)" in shuffify_logs.text
        assert transport.envelopes == []
