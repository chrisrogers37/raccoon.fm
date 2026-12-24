"""Tests for Sentry initialization in the Flask app factory."""

import json
import re
from unittest.mock import patch

import pytest

from raccoon import (
    _SENTRY_PII_DENYLIST,
    _SENTRY_PII_EXACT_KEYS,
    _SENTRY_SECRET_CONFIG_ATTRS,
    _SENTRY_SECRET_URL_CONFIG_ATTRS,
    _init_sentry,
    _register_sentry_secret_values,
    _sentry_key_is_sensitive,
    _sentry_sensitive_key_pattern,
    _strip_pii,
)


class _FakeConfig:
    """Stand-in for a config class with knobs for each test."""

    SENTRY_DSN = ""
    SENTRY_ENVIRONMENT = "production"
    SENTRY_TRACES_SAMPLE_RATE = 0.0
    SENTRY_PROFILES_SAMPLE_RATE = 0.0
    SENTRY_RELEASE = ""


@pytest.fixture(autouse=True)
def _clear_registered_secrets():
    """Keep the known-secret registry out of neighbouring tests.

    The registry is module-global and create_app registers into it, so any
    test that builds an app would otherwise leave TestConfig's SECRET_KEY
    armed for the rest of the session. _FakeConfig declares no secrets, so
    registering it empties the registry.
    """
    _register_sentry_secret_values(_FakeConfig)
    yield
    _register_sentry_secret_values(_FakeConfig)


# ---------------------------------------------------------------------------
# _init_sentry
# ---------------------------------------------------------------------------


class TestInitSentry:
    def test_empty_dsn_is_no_op(self):
        """No DSN → sentry_sdk.init is never called."""
        cfg = _FakeConfig
        with patch("sentry_sdk.init") as mock_init:
            assert _init_sentry(cfg) is False
            mock_init.assert_not_called()

    def test_dsn_set_invokes_init_with_kwargs(self):
        """DSN set → init is called with the expected kwargs."""

        class Cfg(_FakeConfig):
            SENTRY_DSN = "https://abc@o0.ingest.sentry.io/0"
            SENTRY_ENVIRONMENT = "staging"
            SENTRY_TRACES_SAMPLE_RATE = 0.1
            SENTRY_PROFILES_SAMPLE_RATE = 0.05
            SENTRY_RELEASE = "deadbeef"

        with patch("sentry_sdk.init") as mock_init:
            assert _init_sentry(Cfg) is True
            mock_init.assert_called_once()
            kwargs = mock_init.call_args.kwargs
            assert kwargs["dsn"] == Cfg.SENTRY_DSN
            assert kwargs["environment"] == "staging"
            assert kwargs["traces_sample_rate"] == 0.1
            assert kwargs["profiles_sample_rate"] == 0.05
            assert kwargs["release"] == "deadbeef"
            assert kwargs["send_default_pii"] is False
            # Frame locals carry OAuth codes and token dicts on the token
            # paths; the before_send walk is a backstop, not a substitute.
            assert kwargs["include_local_variables"] is False
            assert kwargs["before_send"] is _strip_pii
            # Three integrations: Flask, SQLAlchemy, Logging.
            assert len(kwargs["integrations"]) == 3

    def test_release_falls_back_to_none_when_empty(self):
        class Cfg(_FakeConfig):
            SENTRY_DSN = "https://x@y/1"
            SENTRY_RELEASE = ""

        with patch("sentry_sdk.init") as mock_init:
            _init_sentry(Cfg)
            assert mock_init.call_args.kwargs["release"] is None


# ---------------------------------------------------------------------------
# _strip_pii
# ---------------------------------------------------------------------------


class TestStripPii:
    def test_redacts_known_sensitive_keys(self):
        event = {
            "request": {
                "headers": {
                    "Authorization": "Bearer secret-token",
                    "Cookie": "session=abc",
                    "User-Agent": "pytest",
                },
                "data": {"refresh_token": "shh", "playlist_id": "p1"},
            },
            "extra": {
                "encrypted_refresh_token": "0xdeadbeef",
                "user_email": "user@example.com",
                "schedule_id": 11,
            },
        }
        cleaned = _strip_pii(event, hint=None)

        headers = cleaned["request"]["headers"]
        assert headers["Authorization"] == "[Filtered]"
        assert headers["Cookie"] == "[Filtered]"
        assert headers["User-Agent"] == "pytest"

        data = cleaned["request"]["data"]
        assert data["refresh_token"] == "[Filtered]"
        assert data["playlist_id"] == "p1"

        extra = cleaned["extra"]
        assert extra["encrypted_refresh_token"] == "[Filtered]"
        assert extra["user_email"] == "[Filtered]"
        assert extra["schedule_id"] == 11

    def test_passes_clean_events_through(self):
        event = {
            "request": {"headers": {"User-Agent": "pytest"}},
            "extra": {"schedule_id": 7, "tracks_total": 241},
        }
        cleaned = _strip_pii(event, hint=None)
        assert cleaned["request"]["headers"]["User-Agent"] == "pytest"
        assert cleaned["extra"] == {
            "schedule_id": 7,
            "tracks_total": 241,
        }

    def test_handles_nested_lists_and_dicts(self):
        event = {
            "extra": {
                "items": [
                    {"refresh_token": "x", "name": "ok"},
                    {"playlist_id": "p"},
                ]
            }
        }
        cleaned = _strip_pii(event, hint=None)
        items = cleaned["extra"]["items"]
        assert items[0]["refresh_token"] == "[Filtered]"
        assert items[0]["name"] == "ok"
        assert items[1]["playlist_id"] == "p"

    def test_non_dict_event_returns_unchanged(self):
        assert _strip_pii("not a dict", hint=None) == "not a dict"
        assert _strip_pii(None, hint=None) is None


# ---------------------------------------------------------------------------
# _strip_pii -- free-text (value-level) scrubbing
# ---------------------------------------------------------------------------


class TestStripPiiFreeText:
    """Value-level scrubbing of secrets no key names.

    Key-based redaction cannot see a secret interpolated into a string. These
    cover log message text, exception strings and breadcrumb messages, plus
    string leaves elsewhere in the event.
    """

    # Structurally realistic, obviously fake. Spotify access tokens carry a
    # BQ prefix and refresh tokens an AQ prefix, both far longer than an ID.
    ACCESS_TOKEN = "BQDfaketokenAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    REFRESH_TOKEN = "AQDfakerefreshAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    # A real playlist ID shape -- diagnostic content that must survive.
    PLAYLIST_ID = "37i9dQZF1DXcBWIGoYBM5M"

    def test_token_interpolated_into_log_message_is_redacted(self):
        """logger.error(f"...{token}") must not egress the token."""
        event = {
            "logentry": {
                "message": f"Token exchange failed: {self.ACCESS_TOKEN}",
                "formatted": f"Token exchange failed: {self.ACCESS_TOKEN}",
            }
        }
        cleaned = _strip_pii(event, hint=None)

        assert self.ACCESS_TOKEN not in cleaned["logentry"]["message"]
        assert self.ACCESS_TOKEN not in cleaned["logentry"]["formatted"]
        # The diagnostic half of the message survives.
        assert "Token exchange failed" in cleaned["logentry"]["message"]

    def test_oauth_shaped_token_in_logentry_params_is_redacted(self):
        """The SHAPE locator reaches params -- and that is all this proves.

        The value matches ``_SENTRY_OAUTH_TOKEN_RE``, so the shape rule alone
        satisfies the assertion; a bare unshaped value leaks, as the bound test
        below records. The labelled and Bearer params tests below cover params
        handling for values without that shape.
        """
        event = {
            "logentry": {
                "message": "Token refresh failed for %s",
                "params": [self.REFRESH_TOKEN],
            }
        }
        cleaned = _strip_pii(event, hint=None)

        assert self.REFRESH_TOKEN not in str(cleaned["logentry"]["params"])

    def test_token_interpolated_into_exception_string_is_redacted(self):
        """exception.values[].value is free text and must be scrubbed."""
        event = {
            "exception": {
                "values": [
                    {
                        "type": "SpotifyTokenError",
                        "value": f"refresh rejected: {self.REFRESH_TOKEN}",
                    }
                ]
            }
        }
        cleaned = _strip_pii(event, hint=None)

        value = cleaned["exception"]["values"][0]["value"]
        assert self.REFRESH_TOKEN not in value
        assert "refresh rejected" in value
        # Untouched neighbours stay untouched.
        assert cleaned["exception"]["values"][0]["type"] == "SpotifyTokenError"

    def test_token_in_breadcrumb_message_is_redacted(self):
        event = {
            "breadcrumbs": {
                "values": [
                    {
                        "category": "auth",
                        "message": f"exchanging code for {self.ACCESS_TOKEN}",
                    }
                ]
            }
        }
        cleaned = _strip_pii(event, hint=None)

        assert self.ACCESS_TOKEN not in cleaned["breadcrumbs"]["values"][0]["message"]

    def test_breadcrumbs_as_bare_list_are_scrubbed(self):
        """Older payload shape: breadcrumbs is a list, not {"values": [...]}."""
        event = {
            "breadcrumbs": [
                {"message": f"token={self.ACCESS_TOKEN}"},
            ]
        }
        cleaned = _strip_pii(event, hint=None)

        assert self.ACCESS_TOKEN not in cleaned["breadcrumbs"][0]["message"]

    def test_repr_of_token_dict_in_message_is_redacted_by_label_alone(self):
        """A repr'd token dict is redacted by its labels alone.

        The values sit under ``access_token``/``refresh_token`` -- both on
        ``_SENTRY_PII_DENYLIST`` -- and have no OAuth shape, so only the LABEL
        locator can satisfy this.
        """
        event = {
            "logentry": {
                "message": (
                    "Token exchange failed: "
                    "{'access_token': 'EXAMPLE-not-a-real-access-token', "
                    "'expires_in': 3600, "
                    "'refresh_token': 'EXAMPLE-not-a-real-refresh-token'}"
                )
            }
        }
        cleaned = _strip_pii(event, hint=None)

        message = cleaned["logentry"]["message"]
        assert "EXAMPLE-not-a-real-access-token" not in message
        assert "EXAMPLE-not-a-real-refresh-token" not in message
        # Non-sensitive fields of the same dict stay readable.
        assert "3600" in message

    def test_repr_of_token_dict_in_message_is_redacted_by_shape_alone(self):
        """The other half: shape with no denylisted key to ride on.

        ``payload_id`` is on neither denylist, so the label locator cannot fire
        and only the OAuth shape rule can satisfy this. Together with the test
        above, the pair distinguishes which locator does the work.
        """
        event = {
            "logentry": {
                "message": (f"Token exchange failed: {{'payload_id': '{self.ACCESS_TOKEN}', 'expires_in': 3600}}")
            }
        }
        cleaned = _strip_pii(event, hint=None)

        message = cleaned["logentry"]["message"]
        assert self.ACCESS_TOKEN not in message
        assert "3600" in message

    def test_query_string_credential_in_message_is_redacted(self):
        """An OAuth callback URL logged whole carries ?code=..."""
        event = {
            "logentry": {
                "message": (
                    "callback hit: /callback?code=AQDfakeauthcodeAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA&state=xyz"
                )
            }
        }
        cleaned = _strip_pii(event, hint=None)

        message = cleaned["logentry"]["message"]
        assert "AQDfakeauthcode" not in message
        assert "state=xyz" not in message

    # The labelled and Bearer tests below use secrets that do NOT match the
    # BQ/AQ shape rule, so each isolates one locator; the shape rule alone
    # satisfies every assertion above.

    def test_labelled_secret_without_token_shape_is_redacted(self):
        """A client_secret is caught by its label, not by its shape."""
        event = {"logentry": {"message": "exchange rejected: client_secret=EXAMPLE-not-a-real-client-secret"}}
        cleaned = _strip_pii(event, hint=None)

        assert "EXAMPLE-not-a-real-client-secret" not in cleaned["logentry"]["message"]
        assert "exchange rejected" in cleaned["logentry"]["message"]

    def test_bearer_value_without_token_shape_is_redacted(self):
        """Bearer names its own value -- no key and no recognisable shape."""
        event = {"logentry": {"message": "retrying with Bearer EXAMPLE-not-a-real-bearer-value"}}
        cleaned = _strip_pii(event, hint=None)

        assert "EXAMPLE-not-a-real-bearer-value" not in cleaned["logentry"]["message"]
        assert "retrying with Bearer" in cleaned["logentry"]["message"]

    # The two below mirror that pair at the params position. The OAuth-shaped
    # params test above is satisfied by the shape rule alone; these use values
    # the shape rule cannot match, so each isolates one locator and fails if
    # that locator is removed.

    def test_labelled_secret_without_token_shape_in_params_is_redacted(self):
        """A client_secret in params is caught by its label, not its shape."""
        event = {
            "logentry": {
                "message": "exchange rejected: %s",
                "params": ["client_secret=EXAMPLE-not-a-real-client-secret"],
            }
        }
        cleaned = _strip_pii(event, hint=None)

        params = str(cleaned["logentry"]["params"])
        assert "EXAMPLE-not-a-real-client-secret" not in params
        assert "client_secret" in params

    def test_bearer_value_without_token_shape_in_params_is_redacted(self):
        """Bearer names its own value in params -- no key, no shape."""
        event = {
            "logentry": {
                "message": "retrying with %s",
                "params": ["Bearer EXAMPLE-not-a-real-bearer-value"],
            }
        }
        cleaned = _strip_pii(event, hint=None)

        params = str(cleaned["logentry"]["params"])
        assert "EXAMPLE-not-a-real-bearer-value" not in params
        assert "Bearer" in params

    def test_unshaped_secret_in_params_survives_the_best_effort_bound(self):
        """A secret with NO shape, NO label and NO registration is NOT redacted.

        This test asserts the leak on purpose. It is the executable form of the
        bound the ``_strip_pii`` docstring (``raccoon/__init__.py``) states in
        prose -- value matching is "best-effort", "a
        backstop for the credential someone interpolates into a message, not a
        licence to do so". The four value locators are registered-secret,
        Bearer, labelled, and OAuth/Fernet shape; a value that is none of those
        has no locator at all, so it passes through untouched.

        The assertion pins that bound in code: if the walk is extended to cover
        such values, this test fails, and its inverted assertion then guards
        the wider coverage.

        One position is enough: ``_scrub_text`` is a pure function of its string
        argument with no per-position branching, so the gap is a property of the
        shape, not of params.
        """
        event = {
            "logentry": {
                "message": "sync failed for %s (attempt %s)",
                "params": ["unshapedsecretvalue12345", "3"],
            }
        }
        cleaned = _strip_pii(event, hint=None)

        params = cleaned["logentry"]["params"]
        # (1) the bare secret is still there -- current behaviour, not aspiration
        assert "unshapedsecretvalue12345" in str(params)
        # (2) a neighbouring non-secret survives untouched, so this is not
        #     vacuously passing on an event the redactor never walked
        assert "3" in str(params)
        assert params[1] == "3"

    def test_labelled_secret_in_dict_repr_is_redacted(self):
        """Quoted key/value pairs from a repr'd dict are labelled too."""
        event = {"exception": {"values": [{"value": "auth payload {'password': 'example-password', 'retries': 2}"}]}}
        cleaned = _strip_pii(event, hint=None)

        value = cleaned["exception"]["values"][0]["value"]
        assert "example-password" not in value
        assert "'retries': 2" in value

    def test_top_level_message_is_scrubbed(self):
        """capture_message() writes event["message"], not event["logentry"]."""
        event = {"message": f"manual capture: {self.ACCESS_TOKEN}"}
        cleaned = _strip_pii(event, hint=None)

        assert self.ACCESS_TOKEN not in cleaned["message"]
        assert "manual capture" in cleaned["message"]

    def test_secret_under_a_harmless_key_is_scrubbed(self):
        """Any string leaf the walk reaches, not only the named surfaces.

        These four nodes are walked for their sensitive *keys* already; the
        secret here sits in the text of a value whose key is innocuous.
        """
        event = {
            "extra": {"detail": f"exchange failed for code={self.ACCESS_TOKEN}"},
            "contexts": {"trace": {"note": f"Bearer {self.ACCESS_TOKEN}"}},
            "request": {"query_string": f"code={self.ACCESS_TOKEN}&state=xyz"},
            "breadcrumbs": {"values": [{"data": {"url": f"/token?code={self.ACCESS_TOKEN}"}}]},
        }
        cleaned = json.dumps(_strip_pii(event, hint=None))

        assert self.ACCESS_TOKEN not in cleaned
        assert "state=xyz" not in cleaned

    def test_diagnostic_identifiers_survive(self):
        """Redaction must not gut the payload Sentry exists to show."""
        event = {
            "logentry": {
                "message": (
                    f"shuffle failed for playlist {self.PLAYLIST_ID} "
                    "(status_code=429, schedule_id=11, tracks_total=241)"
                )
            },
            "exception": {
                "values": [
                    {
                        "type": "SpotifyRateLimitError",
                        "value": "429 Too Many Requests, retry after 30s",
                    }
                ]
            },
        }
        cleaned = _strip_pii(event, hint=None)

        message = cleaned["logentry"]["message"]
        assert self.PLAYLIST_ID in message
        assert "429" in message
        assert "schedule_id=11" in message
        assert "tracks_total=241" in message
        assert cleaned["exception"]["values"][0]["value"] == "429 Too Many Requests, retry after 30s"

    def test_missing_free_text_surfaces_are_tolerated(self):
        """Events without logentry/exception/breadcrumbs pass through."""
        event = {"extra": {"schedule_id": 7}}
        assert _strip_pii(event, hint=None)["extra"] == {"schedule_id": 7}

        malformed = {
            "logentry": "not a dict",
            "exception": {"values": "not a list"},
            "breadcrumbs": 3,
        }
        # Must not raise.
        _strip_pii(malformed, hint=None)


class TestKnownSecretScrubbing:
    """Exact-value redaction of secrets the process already holds."""

    def test_worker_control_token_is_redacted_from_free_text(self):
        class Cfg(_FakeConfig):
            WORKER_CONTROL_TOKEN = "private-worker-control-token"

        _register_sentry_secret_values(Cfg)

        event = {"logentry": {"message": "failed using private-worker-control-token"}}
        assert "private-worker-control-token" not in _strip_pii(event, hint=None)["logentry"]["message"]

    def test_the_token_encryption_key_is_redacted_from_free_text(self):
        class Cfg(_FakeConfig):
            TOKEN_ENCRYPTION_KEY = "s3cr3t-encryption-key-value"

        _register_sentry_secret_values(Cfg)

        event = {"logentry": {"message": "auth failed using s3cr3t-encryption-key-value as the secret"}}
        cleaned = _strip_pii(event, hint=None)

        assert "s3cr3t-encryption-key-value" not in cleaned["logentry"]["message"]
        assert "auth failed using" in cleaned["logentry"]["message"]

    def test_secret_key_is_redacted_from_exception_text(self):
        class Cfg(_FakeConfig):
            SECRET_KEY = "flask-signing-key-abcdef"

        _register_sentry_secret_values(Cfg)

        event = {"exception": {"values": [{"value": "bad signature for flask-signing-key-abcdef"}]}}
        cleaned = _strip_pii(event, hint=None)

        assert "flask-signing-key-abcdef" not in cleaned["exception"]["values"][0]["value"]

    @pytest.mark.parametrize("password", ["p%21ss%2Fword", "p!ss/word"])
    def test_the_database_password_is_redacted_as_the_url_spells_it_and_decoded(self, password):
        class Cfg(_FakeConfig):
            SQLALCHEMY_DATABASE_URI = "postgresql://user:p%21ss%2Fword@db.example.invalid/example"

        _register_sentry_secret_values(Cfg)

        event = {"logentry": {"message": f"connection failed with {password}"}}
        assert _strip_pii(event, hint=None)["logentry"]["message"] == "connection failed with [Filtered]"

    def test_short_or_empty_config_values_are_not_registered(self):
        """A blank or trivially short secret must not redact everything."""

        class Cfg(_FakeConfig):
            GOOGLE_CLIENT_SECRET = ""
            SECRET_KEY = "dev"

        _register_sentry_secret_values(Cfg)

        event = {"logentry": {"message": "dev server started"}}
        cleaned = _strip_pii(event, hint=None)

        assert cleaned["logentry"]["message"] == "dev server started"

    def test_init_registers_config_secrets(self):
        class Cfg(_FakeConfig):
            SENTRY_DSN = "https://x@y/1"
            TOKEN_ENCRYPTION_KEY = "registered-via-init-secret"

        with patch("sentry_sdk.init"):
            _init_sentry(Cfg)

        event = {"logentry": {"message": "leak registered-via-init-secret here"}}
        assert "registered-via-init-secret" not in _strip_pii(event, hint=None)["logentry"]["message"]

    def test_the_google_client_secret_is_redacted_from_a_message_a_breadcrumb_and_a_request_body(self):
        class Cfg(_FakeConfig):
            SENTRY_DSN = "https://x@y/1"
            GOOGLE_CLIENT_SECRET = "google-client-secret-marker-9a1158"

        with patch("sentry_sdk.init"):
            _init_sentry(Cfg)

        secret = Cfg.GOOGLE_CLIENT_SECRET
        event = {
            "exception": {"values": [{"value": f"the token request failed with {secret}"}]},
            "breadcrumbs": {"values": [{"message": f"posting the code grant with {secret}"}]},
            "request": {"data": f"grant_type=authorization_code&secret_value={secret}"},
        }
        cleaned = json.dumps(_strip_pii(event, hint=None))

        assert secret not in cleaned
        for diagnostic in ("the token request failed", "posting the code grant", "grant_type=authorization_code"):
            assert diagnostic in cleaned


class TestSecretPolicyDoesNotRot:
    """Guards on the places where redaction coverage can silently stop."""

    # Config attributes whose *name* looks secret-shaped. Adding a new
    # secret setting to config.py and forgetting to register it is a
    # leak every other layer reports as green.
    SECRET_SHAPED = re.compile(r"SECRET|TOKEN|KEY|PASSWORD|DSN|URL|URI|CRED", re.I)

    # Deliberately not secrets. Each entry is a decision, not an oversight.
    NOT_SECRETS = {
        "CACHE_KEY_PREFIX",  # a namespace string, e.g. "shuffify:cache:"
        "SESSION_KEY_PREFIX",  # ditto
        "GOOGLE_REDIRECT_URI",  # public; registered with the Google OAuth client
        "SENTRY_DSN",  # write-only ingest key, public by Sentry's own design
    }

    def test_every_secret_shaped_config_attr_is_classified(self):
        from config import Config

        classified = set(_SENTRY_SECRET_CONFIG_ATTRS) | set(_SENTRY_SECRET_URL_CONFIG_ATTRS) | self.NOT_SECRETS
        unclassified = sorted(
            attr
            for attr in dir(Config)
            if attr.isupper() and self.SECRET_SHAPED.search(attr) and attr not in classified
        )

        assert not unclassified, (
            f"{unclassified} look secret-shaped but are neither registered for redaction nor acknowledged as non-secret"
        )

    def test_derived_key_pattern_agrees_with_the_predicate(self):
        """The regex must open a match on every key the predicate calls sensitive.

        The pattern is a second encoding of the same policy. Over-matching is
        visible (something harmless gets redacted); under-matching is silent,
        and no other test would see it.
        """
        probe = re.compile(_sentry_sensitive_key_pattern() + "$", re.IGNORECASE)

        for key in list(_SENTRY_PII_DENYLIST) + list(_SENTRY_PII_EXACT_KEYS):
            for candidate in (key, key.upper(), f"spotify_{key}", f"{key}_1"):
                if _sentry_key_is_sensitive(candidate):
                    assert probe.match(candidate), f"pattern misses {candidate!r}"

    def test_exact_keys_keep_their_boundaries_in_text(self):
        """ "code" must not redact status_code -- the reason the exact list exists."""
        assert not _sentry_key_is_sensitive("status_code")

        event = {"logentry": {"message": "request failed status_code=429"}}
        cleaned = _strip_pii(event, hint=None)

        assert "status_code=429" in cleaned["logentry"]["message"]


# ---------------------------------------------------------------------------
# Defensive: missing sentry-sdk shouldn't crash _init_sentry
# ---------------------------------------------------------------------------


class TestInitSentryGracefulImport:
    def test_missing_sentry_sdk_returns_false(self):
        """If sentry-sdk is somehow not installed, init must not crash."""
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "sentry_sdk" or name.startswith("sentry_sdk."):
                raise ImportError("sentry_sdk not installed")
            return real_import(name, *args, **kwargs)

        class Cfg(_FakeConfig):
            SENTRY_DSN = "https://x@y/1"

        with patch.object(builtins, "__import__", side_effect=fake_import):
            assert _init_sentry(Cfg) is False
