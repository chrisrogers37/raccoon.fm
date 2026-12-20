"""
Tests for Flask app factory and Redis initialization.

Tests cover create_app, Redis session storage, and cache helper functions.
"""

import pickle
from unittest.mock import MagicMock, Mock, patch

import msgspec
import pytest
import redis


class TestCreateApp:
    """Tests for create_app function."""

    def test_create_app_development_config(self):
        """Should create app with development config."""
        with patch.dict(
            "os.environ",
            {
                "REDIS_URL": "",
            },
        ):
            from raccoon import create_app

            app = create_app("development")

            assert app is not None
            assert app.config["DEBUG"] is True

    def test_create_app_uses_app_config_default(self):
        """Should use APP_CONFIG when config_name not provided."""
        with patch.dict(
            "os.environ",
            {
                "APP_CONFIG": "development",
                "REDIS_URL": "",
            },
        ):
            from raccoon import create_app

            app = create_app()

            assert app.config["DEBUG"] is True

    def test_create_app_with_redis_url(self, monkeypatch):
        """Should configure Redis session when REDIS_URL provided."""
        from config import DevConfig

        monkeypatch.setattr(DevConfig, "REDIS_URL", "redis://localhost:6379/0")
        mock_redis = MagicMock(spec=redis.Redis)
        mock_redis.ping.return_value = True

        with patch.dict(
            "os.environ",
            {
                "REDIS_URL": "redis://localhost:6379/0",
            },
        ):
            with patch("raccoon.redis.from_url", return_value=mock_redis):
                from raccoon import create_app

                app = create_app("development")

                assert app.config["SESSION_TYPE"] == "redis"
                assert app.config.get("SESSION_REDIS") is mock_redis
                assert app.session_interface.key_prefix == "shuffify:login:"

    def test_create_app_redis_connection_failure_fallback(self):
        """Should fall back to filesystem when Redis connection fails."""
        with patch.dict(
            "os.environ",
            {
                "REDIS_URL": "redis://localhost:6379/0",
            },
        ):
            with patch("raccoon.redis.from_url") as mock_from_url:
                mock_redis = Mock()
                mock_redis.ping.side_effect = redis.ConnectionError(
                    "Connection refused"
                )
                mock_from_url.return_value = mock_redis

                from raccoon import create_app

                app = create_app("development")

                assert app.config["SESSION_TYPE"] == "filesystem"

    def test_create_app_no_redis_url(self):
        """Should use filesystem sessions when REDIS_URL not set."""
        with patch.dict(
            "os.environ",
            {},
            clear=True,
        ):
            # Force no REDIS_URL
            import os

            from raccoon import create_app

            os.environ.pop("REDIS_URL", None)

            app = create_app("development")

            assert app.config["SESSION_TYPE"] == "filesystem"

    def test_create_app_registers_blueprints(self):
        """Register authentication, site, and API blueprints."""
        with patch.dict(
            "os.environ",
            {
                "REDIS_URL": "",
            },
        ):
            from raccoon import create_app

            app = create_app("development")

            assert {"auth", "site", "api"} <= app.blueprints.keys()
            # Check that routes are registered
            rules = [rule.rule for rule in app.url_map.iter_rules()]
            assert "/api/session" in rules
            assert "/" not in rules
            assert "/health" in rules

    def test_create_app_debug_adds_no_cache_headers(self):
        """Should add no-cache headers in debug mode."""
        with patch.dict(
            "os.environ",
            {
                "REDIS_URL": "",
            },
        ):
            from raccoon import create_app

            app = create_app("development")

            with app.test_client() as client:
                response = client.get("/health")
                assert "no-cache" in response.headers.get("Cache-Control", "")

    def test_create_app_fails_fast_on_malformed_token_key(self, monkeypatch):
        """An explicitly configured but unusable TOKEN_ENCRYPTION_KEY
        must fail the boot, not warn and run with token encryption
        silently disabled (scheduled jobs would die quietly)."""
        from config import TestConfig
        from raccoon.services.token_service import (
            TokenEncryptionError,
            TokenService,
        )

        monkeypatch.setattr(TestConfig, "TOKEN_ENCRYPTION_KEY", "not-a-key")
        from raccoon import create_app

        with pytest.raises(TokenEncryptionError, match="Fernet"):
            create_app("testing")
        TokenService.reset()

    def test_scheduler_less_process_exits_cleanly(self):
        """No exit hook imports the scheduler module after threading has shut down.

        A fresh interpreter, because exit hooks only run at interpreter exit.
        """
        import os
        import subprocess
        import sys
        from pathlib import Path

        # "import pytest" first: config.py then skips load_dotenv. A minimal
        # environment, with Redis off, so nothing is contacted.
        result = subprocess.run(
            [sys.executable, "-c", "import pytest; from raccoon import create_app; create_app('testing')"],
            cwd=Path(__file__).resolve().parent.parent,
            env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "/tmp"), "REDIS_URL": ""},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert "Exception ignored in atexit" not in result.stderr, result.stderr


class TestGetSpotifyCache:
    """Tests for get_spotify_cache function."""

    def test_get_spotify_cache_returns_none_when_redis_not_configured(self):
        """Should return None when Redis not configured."""
        import raccoon

        raccoon._redis_client = None

        result = raccoon.get_spotify_cache()
        assert result is None

    def test_get_spotify_cache_returns_cache_with_defaults(self):
        """Should return SpotifyCache with default settings outside Flask context."""
        import raccoon
        from raccoon.spotify.cache import SpotifyCache

        mock_redis = Mock(spec=redis.Redis)
        raccoon._redis_client = mock_redis

        result = raccoon.get_spotify_cache()

        assert isinstance(result, SpotifyCache)
        assert result._redis is mock_redis

        # Clean up
        raccoon._redis_client = None

    def test_get_spotify_cache_uses_flask_config(self):
        """Should use Flask config settings when in app context."""
        from flask import Flask

        import raccoon
        from raccoon.spotify.cache import SpotifyCache

        mock_redis = Mock(spec=redis.Redis)
        raccoon._redis_client = mock_redis

        # Create a minimal Flask app for the test to avoid Redis connection
        app = Flask(__name__)
        app.config["CACHE_KEY_PREFIX"] = "test:cache:"
        app.config["CACHE_DEFAULT_TTL"] = 300
        app.config["CACHE_PLAYLIST_TTL"] = 120  # Custom TTL
        app.config["CACHE_USER_TTL"] = 600

        with app.app_context():
            result = raccoon.get_spotify_cache()

            assert isinstance(result, SpotifyCache)
            assert result._playlist_ttl == 120

        # Clean up
        raccoon._redis_client = None


class TestRedisClientCreation:
    """Tests for _create_redis_client function."""

    def test_create_redis_client_success(self):
        """Should create Redis client from URL."""
        from raccoon import _create_redis_client

        with patch("raccoon.redis.from_url") as mock_from_url:
            mock_client = Mock(spec=redis.Redis)
            mock_from_url.return_value = mock_client

            result = _create_redis_client("redis://localhost:6379/0")

            assert result is mock_client
            mock_from_url.assert_called_once_with(
                "redis://localhost:6379/0", decode_responses=False
            )


class TestConfigIntegration:
    """Tests for configuration integration with Redis."""

    def test_config_has_redis_settings(self):
        """Should have Redis configuration settings."""
        from config import Config

        assert hasattr(Config, "REDIS_URL")
        assert hasattr(Config, "SESSION_TYPE")
        assert hasattr(Config, "SESSION_KEY_PREFIX")
        assert hasattr(Config, "CACHE_KEY_PREFIX")
        assert hasattr(Config, "CACHE_PLAYLIST_TTL")
        assert hasattr(Config, "CACHE_USER_TTL")

    def test_production_config_requires_redis_url(self):
        """Production config should have REDIS_URL from environment."""
        from config import ProdConfig

        assert hasattr(ProdConfig, "REDIS_URL")

    def test_development_config_has_default_redis_url(self):
        """Development config should have default Redis URL."""
        from config import DevConfig

        # Should have a default for local development
        assert DevConfig.REDIS_URL is not None or hasattr(DevConfig, "REDIS_URL")


class TestSecretKeyValidation:
    """Tests for SECRET_KEY enforcement in production config."""

    def test_production_requires_secret_key(self):
        """validate_required_env_vars should reject missing SECRET_KEY in production."""
        from config import validate_required_env_vars

        with patch.dict(
            "os.environ",
            {},
            clear=False,
        ):
            # Remove SECRET_KEY if present
            import os

            os.environ.pop("SECRET_KEY", None)
            with pytest.raises(ValueError, match="SECRET_KEY"):
                validate_required_env_vars("production")

    def test_production_passes_with_secret_key(self):
        """validate_required_env_vars should pass when SECRET_KEY is set in production."""
        from config import validate_required_env_vars

        with patch.dict(
            "os.environ",
            {
                "SECRET_KEY": "a-real-secret-from-env",
            },
        ):
            validate_required_env_vars("production")  # Should not raise

    def test_development_allows_missing_secret_key(self):
        """validate_required_env_vars should not require SECRET_KEY in development."""
        from config import validate_required_env_vars

        with patch.dict(
            "os.environ",
            {},
            clear=False,
        ):
            import os

            os.environ.pop("SECRET_KEY", None)
            validate_required_env_vars("development")  # Should not raise

    def test_prod_config_no_weak_default(self):
        """ProdConfig should not inherit the weak dev default for SECRET_KEY."""
        from config import ProdConfig

        # ProdConfig.SECRET_KEY should be whatever os.environ.get returns,
        # NOT the hardcoded 'a_default_secret_key_for_development'
        assert ProdConfig.SECRET_KEY != "a_default_secret_key_for_development"

    def test_base_config_no_hardcoded_fallback(self):
        """Base Config should not have a hardcoded SECRET_KEY fallback."""
        from config import Config

        assert Config.SECRET_KEY != "a_default_secret_key_for_development"

    def test_dev_config_always_has_secret_key(self):
        """DevConfig should auto-generate a SECRET_KEY if not in env."""
        from config import DevConfig

        assert DevConfig.SECRET_KEY is not None
        assert len(DevConfig.SECRET_KEY) > 0

    def test_test_config_has_explicit_secret_key(self):
        """TestConfig should have an explicit SECRET_KEY."""
        from config import TestConfig

        assert TestConfig.SECRET_KEY == "test-secret-key"


class TestRedisProductionRequirement:
    """Production requires Redis; every other config falls back without it.

    Production keeps sessions and rate-limit counters in Redis, so a
    production boot without it fails, rather than keep sessions on the
    container's disk and count limits in each process's memory.
    """

    @pytest.mark.parametrize("redis_url", [None, ""])
    def test_production_refuses_to_boot_without_redis_url(
        self, monkeypatch, production_boot_env, no_schema_check, redis_url
    ):
        from config import ProdConfig
        from raccoon import create_app

        monkeypatch.setattr(ProdConfig, "REDIS_URL", redis_url)
        with pytest.raises(RuntimeError, match="REDIS_URL"):
            create_app("production")

    @pytest.mark.parametrize("failure", [redis.ConnectionError, redis.TimeoutError])
    def test_production_refuses_to_boot_when_redis_is_unreachable(
        self, production_boot_env, no_schema_check, production_redis, failure
    ):
        from raccoon import create_app

        production_redis.ping.side_effect = failure("Redis unavailable")
        with pytest.raises(RuntimeError, match="unreachable") as excinfo:
            create_app("production")
        assert isinstance(excinfo.value.__cause__, failure)

    def test_development_falls_back_to_filesystem(self):
        """Development should fall back to filesystem when Redis fails."""
        with patch.dict(
            "os.environ",
            {
                "REDIS_URL": "redis://localhost:6379/0",
            },
        ):
            with patch("raccoon.redis.from_url") as mock_from_url:
                mock_redis_client = Mock()
                mock_redis_client.ping.side_effect = redis.ConnectionError(
                    "Connection refused"
                )
                mock_from_url.return_value = mock_redis_client

                from raccoon import create_app

                app = create_app("development")
                assert app.config["SESSION_TYPE"] == "filesystem"


class TestLoginSessionStore:
    """Production's Redis session store keeps MessagePack maps and reads nothing else."""

    @pytest.fixture
    def stored(self, production_redis):
        """The values on the Redis stand-in, by key."""
        values = {}

        def put(name, value, ex):
            values[name] = value
            return True

        production_redis.get.side_effect = values.get
        production_redis.set.side_effect = put
        production_redis.delete.side_effect = lambda name: values.pop(name, None)
        return values

    @pytest.fixture
    def production_app(self, production_boot_env, no_schema_check, stored):
        from raccoon import create_app

        return create_app("production")

    @pytest.mark.parametrize(
        "value",
        [pickle.dumps({"workspace_id": 1}), msgspec.msgpack.encode([["workspace_id", 1]])],
        ids=["pickled", "not_a_map"],
    )
    def test_a_value_that_is_not_a_msgpack_map_opens_a_new_empty_session(
        self, production_app, stored, monkeypatch, value
    ):
        loads = Mock(side_effect=AssertionError("pickle.loads called"))
        monkeypatch.setattr(pickle, "loads", loads)
        stored[production_app.config["SESSION_KEY_PREFIX"] + "planted"] = value
        client = production_app.test_client()
        client.set_cookie(production_app.config["SESSION_COOKIE_NAME"], "planted")

        with client.session_transaction() as login:
            assert login.sid != "planted"
            assert dict(login) == {}
        loads.assert_not_called()

    def test_a_session_round_trips_as_a_msgpack_map(self, production_app, stored):
        client = production_app.test_client()
        with client.session_transaction() as login:
            login["workspace_id"] = 1
            sid = login.sid

        key = production_app.config["SESSION_KEY_PREFIX"] + sid
        assert msgspec.msgpack.decode(stored[key]) == {"workspace_id": 1}
        with client.session_transaction() as login:
            assert (login.sid, dict(login)) == (sid, {"workspace_id": 1})


class TestLimiterProductionRequirement:
    """Production refuses to boot when the rate limiter cannot start."""

    def test_production_refuses_to_boot_when_the_limiter_fails(
        self, production_boot_env, no_schema_check, production_redis
    ):
        from raccoon import create_app

        with patch("raccoon.Limiter", autospec=True, side_effect=RuntimeError("storage unavailable")):
            with pytest.raises(RuntimeError, match="storage unavailable"):
                create_app("production")

    def test_production_refuses_a_redis_that_cannot_count_requests(
        self, production_boot_env, production_redis, no_schema_check
    ):
        from raccoon import create_app

        production_redis.register_script.return_value.side_effect = redis.exceptions.ReadOnlyError("read-only")
        with pytest.raises(RuntimeError, match="rate-limit counter") as exc:
            create_app("production")
        assert isinstance(exc.value.__cause__, redis.exceptions.ReadOnlyError)
        production_redis.ping.assert_called_once()

    def test_development_boots_without_a_limiter_when_it_fails(self):
        env = {"REDIS_URL": ""}
        with patch.dict("os.environ", env):
            with patch("raccoon.Limiter", autospec=True, side_effect=RuntimeError("storage unavailable")):
                from raccoon import create_app

                app = create_app("development")
        assert "limiter" not in app.extensions


class TestSecurityHeaders:
    """Tests for security response headers."""

    def test_x_content_type_options_present(self, client):
        """All responses should include X-Content-Type-Options: nosniff."""
        response = client.get("/health")
        assert response.headers.get("X-Content-Type-Options") == "nosniff"

    def test_x_frame_options_present(self, client):
        """All responses should include X-Frame-Options: DENY."""
        response = client.get("/health")
        assert response.headers.get("X-Frame-Options") == "DENY"

    def test_referrer_policy_present(self, client):
        """All responses should include Referrer-Policy."""
        response = client.get("/health")
        assert (
            response.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
        )

    def test_hsts_not_present_in_debug_mode(self):
        """HSTS should NOT be sent in debug/development mode."""
        import os
        from unittest.mock import patch

        os.environ.pop("DATABASE_URL", None)

        with patch.dict(
            "os.environ",
            {},
        ):
            from raccoon import create_app

            app = create_app("development")
            app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"

            with app.test_client() as debug_client:
                response = debug_client.get("/health")
                assert "Strict-Transport-Security" not in response.headers

    def test_hsts_present_in_production_mode(self, production_boot_env, production_redis, no_schema_check):
        from raccoon import create_app

        response = create_app("production").test_client().get("/health")
        hsts = response.headers["Strict-Transport-Security"]
        assert "max-age=31536000" in hsts
        assert "includeSubDomains" in hsts
        assert "preload" in hsts

    def test_csp_header_present(self, client):
        """All responses should include Content-Security-Policy."""
        response = client.get("/health")
        csp = response.headers.get("Content-Security-Policy")
        assert csp is not None

    def test_csp_default_src_self(self, client):
        """CSP should restrict default-src to 'self'."""
        csp = client.get("/health").headers["Content-Security-Policy"]
        assert "default-src 'self'" in csp

    def test_csp_allows_no_inline_script_or_nonce_exception(self, client):
        csp = client.get("/health").headers["Content-Security-Policy"]
        assert "'unsafe-inline'" not in csp
        assert "'nonce-" not in csp

    def test_static_csp_is_consistent_across_requests(self, client):
        csp1 = client.get("/health").headers["Content-Security-Policy"]
        csp2 = client.get("/health").headers["Content-Security-Policy"]
        assert csp1 == csp2
        assert "script-src 'self'" in csp1

    def test_csp_script_and_style_sources_are_self_only(self, client):
        csp = client.get("/health").headers["Content-Security-Policy"]
        directives = {part.strip().split()[0]: part.strip().split()[1:] for part in csp.split(";") if part.strip()}
        assert directives["script-src"] == directives["style-src"] == ["'self'"]

    def test_csp_script_src_permits_no_external_script_host(self, client):
        csp = client.get("/health").headers["Content-Security-Policy"]
        script_src = next(d.split()[1:] for d in csp.split(";") if d.strip().startswith("script-src"))
        external = [s for s in script_src if s.startswith("http")]
        assert external == []

    def test_csp_script_src_does_not_allow_tailwind_cdn(self, client):
        """Tailwind is compiled into the frontend bundle and is never fetched.

        An allow-list entry no template uses is standing permission for a
        host that has no reason to execute here.
        """
        csp = client.get("/health").headers["Content-Security-Policy"]
        assert "cdn.tailwindcss.com" not in csp

    # Spotify serves cover art from many scdn.co and spotifycdn.com
    # subdomains; mosaic is the four-up cover a playlist gets when it has no
    # custom art. Each host is checked against the sources img-src declares,
    # not by matching a substring of the policy.
    SPOTIFY_IMAGE_HOSTS = [
        "i.scdn.co",
        "mosaic.scdn.co",
        "thisis-images.scdn.co",
        "daily-mix.scdn.co",
        "newjams-images.scdn.co",
        "lineup-images.scdn.co",
        "charts-images.scdn.co",
        "seeded-session-images.scdn.co",
        "image-cdn-ak.spotifycdn.com",
        "image-cdn-fa.spotifycdn.com",
        "seed-mix-image.spotifycdn.com",
    ]

    @staticmethod
    def _img_src_permits(csp, host):
        """Does img-src actually admit this host? Sources, not substrings."""
        import re as _re

        m = _re.search(r"img-src ([^;]+)", csp)
        assert m, "img-src directive absent -- this check would permit anything"
        for src in m.group(1).split():
            if not src.startswith("http"):
                continue
            pattern = src.split("://", 1)[1]
            if pattern.startswith("*."):
                if host.endswith(pattern[1:]):
                    return True
            elif host == pattern:
                return True
        return False

    def test_csp_img_src_allows_every_spotify_cover_host(self, client):
        """A cover host the policy omits renders as broken alt text."""
        csp = client.get("/health").headers["Content-Security-Policy"]
        missing = [
            h for h in self.SPOTIFY_IMAGE_HOSTS
            if not self._img_src_permits(csp, h)
        ]
        assert not missing, (
            "img-src does not permit these Spotify image hosts, so covers "
            f"served from them fail to load: {missing}"
        )

    def test_img_src_matcher_rejects_an_unrelated_host(self, client):
        """The matcher above must be able to say no, or it proves nothing."""
        csp = client.get("/health").headers["Content-Security-Policy"]
        assert not self._img_src_permits(csp, "evil.example.com")
        assert not self._img_src_permits(csp, "scdn.co.evil.example.com")

    def test_csp_blocks_object_embeds(self, client):
        """CSP should block object/embed elements."""
        csp = client.get("/health").headers["Content-Security-Policy"]
        assert "object-src 'none'" in csp

    def test_csp_frame_ancestors_none(self, client):
        """CSP should prevent framing (reinforces X-Frame-Options)."""
        csp = client.get("/health").headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in csp

    def test_csp_on_non_health_routes(self, client):
        """CSP should be present on all routes."""
        response = client.get("/")
        assert response.headers.get("Content-Security-Policy") is not None

    def test_security_headers_on_non_health_routes(self, client):
        """Security headers should be on all routes, not just /health."""
        response = client.get("/")
        assert response.headers.get("X-Content-Type-Options") == "nosniff"
        assert response.headers.get("X-Frame-Options") == "DENY"
        assert (
            response.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
        )


def test_factory_never_starts_scheduler_even_when_enabled(monkeypatch):
    from config import TestConfig
    from raccoon import create_app

    monkeypatch.setattr(TestConfig, "SCHEDULER_ENABLED", True)
    monkeypatch.setattr("raccoon.services.worker_scheduler.WorkerScheduler.start",
                        lambda *args: pytest.fail("API started worker scheduler"))
    app = create_app("testing")
    assert "scheduler" not in app.extensions
