import base64
import os
import re
import secrets
import sys
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from dotenv import load_dotenv

# Don't load .env when running under pytest — test fixtures control the
# environment.  Without this guard, load_dotenv() injects the DATABASE_URL
# from a developer's .env at module-import time, before any fixture can
# override it, and tests connect to that database.
#
# The local test harness (APP_CONFIG=harness) skips it for the same reason:
# scripts/harness.sh sets every variable the run needs, and a developer's .env
# may hold real credentials.
if "pytest" not in sys.modules and os.getenv("APP_CONFIG") != "harness":
    load_dotenv()


def _resolve_database_url(fallback: str) -> str:
    """
    Resolve DATABASE_URL with PostgreSQL compatibility fixes.

    Bare ``postgres://`` and ``postgresql://`` URLs explicitly select the
    psycopg2 driver installed by Shuffify. SQLAlchemy 2.1 otherwise defaults
    to psycopg3, which is not installed. Explicit driver URLs are preserved.

    Args:
        fallback: Default database URL if DATABASE_URL env var is not set.

    Returns:
        Resolved database URL string.
    """
    url = os.getenv("DATABASE_URL", fallback)
    if url and url.startswith(("postgres://", "postgresql://")):
        url = "postgresql+psycopg2://" + url.split("://", 1)[1]
    return url


# A value the site's edge sends the api in a header (EDGE_ORIGIN_SECRET, and
# EDGE_ORIGIN_SECRET_NEXT while it changes): at least 32 characters of the
# URL-safe base64 alphabet, which a header carries exactly as it was set.
_EDGE_ORIGIN_VALUE = re.compile(r"[A-Za-z0-9_-]{32,}")


def validate_required_env_vars(config_name=None):
    """Validate that all required environment variables are present.

    Args:
        config_name: The configuration profile being used. When 'production',
            SECRET_KEY is required (no weak default allowed).
    """
    if config_name == "harness":
        HarnessConfig.assert_safe()

    required_vars = []
    if config_name == "production":
        required_vars.append("SECRET_KEY")
        process_role = os.getenv("SHUFFIFY_PROCESS_ROLE")
        if process_role in {"api", "worker"} and not os.getenv("DATABASE_URL"):
            raise ValueError(
                "DATABASE_URL is required for the production API and worker; "
                "set the owner-managed database URL"
            )
        # Both processes read stored refresh tokens; without the key every
        # login would silently skip storing one.
        if process_role in {"api", "worker"} and not os.getenv("TOKEN_ENCRYPTION_KEY"):
            raise ValueError(
                "TOKEN_ENCRYPTION_KEY is required for the production API and worker"
            )
        # Only the worker owns provider credentials and the operator recipient.
        # A missing recipient pauses that audience independently of the transport.
        if process_role == "worker":
            from shuffify.services.email_delivery import EmailTransportError, get_email_transport
            from shuffify.services.waitlist import normalize_email

            try:
                get_email_transport(os.environ)
            except EmailTransportError as error:
                raise ValueError(str(error)) from error
            recipient = os.getenv("BLOCKING_INCIDENT_OPERATOR_EMAIL")
            if recipient and not normalize_email(recipient):
                raise ValueError("BLOCKING_INCIDENT_OPERATOR_EMAIL must be a valid address")
        # The split Railway API sits behind Vercel, whose browser-facing HTTPS
        # origin differs from the API host. Requiring it only for the API keeps
        # private workers unchanged.
        public_origin = os.getenv("PUBLIC_ORIGIN")
        if process_role == "api" and not public_origin:
            raise ValueError(
                "PUBLIC_ORIGIN is required for the production API behind the split frontend"
            )
        if public_origin and urlsplit(public_origin).scheme != "https":
            raise ValueError("PUBLIC_ORIGIN must be an HTTPS origin in production")
        # Only the API signs people in with Google, and only it takes the
        # visitor's address from the site's edge.
        if process_role == "api":
            required_vars.extend(
                ["GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REDIRECT_URI", "EDGE_ORIGIN_SECRET"]
            )
            for name in ("EDGE_ORIGIN_SECRET", "EDGE_ORIGIN_SECRET_NEXT"):
                value = os.getenv(name)
                if value and not _EDGE_ORIGIN_VALUE.fullmatch(value):
                    raise ValueError(
                        f"{name} must be at least 32 characters, each an ASCII letter, a digit, '-' or '_'"
                    )
        # The overrides exist for the local fakes. In production either would
        # redirect OAuth -- and what each token endpoint is sent -- away from
        # the provider, so its presence is a boot failure.
        for override in ("SPOTIFY_BASE_URL", "GOOGLE_BASE_URL"):
            if os.getenv(override):
                raise ValueError(f"{override} must not be set in production")
    missing = [var for var in required_vars if not os.getenv(var)]
    if missing:
        raise ValueError(f"Missing required environment variables: {missing}")


# OAuth client credentials the local test harness runs with. They are not
# registered with Spotify or Google, so no real token can ever be minted from
# them. HARNESS_FAKE_CLIENT_ID is the harness's own Spotify app, a public app
# (PKCE) with no secret, shaped as Spotify issues one: scripts/harness.sh
# registers it with the fake Spotify, and its login check saves it. The
# harness refuses to start with any other Google credentials.
HARNESS_FAKE_CLIENT_ID = "0123456789abcdef0123456789abcdef"
HARNESS_FAKE_GOOGLE_CLIENT_ID = "harness-fake-google-client-id"
HARNESS_FAKE_GOOGLE_CLIENT_SECRET = "harness-fake-google-client-secret"


class HarnessSafetyError(RuntimeError):
    """The harness config was pointed at something other than this machine.

    Deliberately not a ValueError: create_app() logs and continues past a
    ValueError from env validation for every non-production config, and this
    must stop the process instead.
    """


def _is_loopback_url(url: str) -> bool:
    """True when the URL's host is ``localhost`` or a loopback IP literal."""
    # Imported here: shuffify imports this module, so a top-level import of
    # the package would be circular.
    from shuffify.loopback import is_loopback_host

    return bool(url) and is_loopback_host(urlsplit(url).hostname or "")


# libpq connects from C, outside the harness network guard, so the database
# host is checked as libpq will receive it: SQLAlchemy's connect arguments,
# joined the way psycopg2.connect() joins them, then read by libpq's own
# connection-string parser. Checking the URL text instead misses every place
# the parsers disagree -- a "#" before the query, ?dsn=, a key with a stray
# space -- and each of those can name another host.
def _libpq_conninfo(url: str):
    """The connection parameters libpq receives for this URL, or None."""
    import psycopg2.extensions
    from sqlalchemy.engine import make_url

    try:
        sa_url = make_url(url)
        if sa_url.get_backend_name() != "postgresql" or sa_url.get_driver_name() != "psycopg2":
            return None
        cargs, cparams = sa_url.get_dialect()().create_connect_args(sa_url)
        kwargs = dict(cparams)
        dsn = kwargs.pop("dsn", cargs[0] if cargs else None)
        return psycopg2.extensions.parse_dsn(psycopg2.extensions.make_dsn(dsn, **kwargs))
    except Exception:  # noqa: BLE001 - anything unreadable is refused
        return None


def _is_local_database_url(url: str) -> bool:
    """True when every host libpq could connect to for this URL is local."""
    from shuffify.loopback import is_loopback_host

    conninfo = _libpq_conninfo(url)
    # A service definition can supply a host of its own.
    if conninfo is None or "service" in conninfo:
        return False
    hosts = conninfo.get("host", "").split(",")
    addrs = [addr for addr in conninfo.get("hostaddr", "").split(",") if addr]
    return all(h.startswith("/") or is_loopback_host(h) for h in hosts) and all(map(is_loopback_host, addrs))


# libpq reads these from the environment, and either one can send a connection
# elsewhere even when the connection string names a local host.
_LIBPQ_REDIRECT_ENV = ("PGHOSTADDR", "PGSERVICE")


class Config:
    """Base configuration."""

    SECRET_KEY = os.environ.get("SECRET_KEY")

    # Fernet key that encrypts stored refresh tokens. Required for the
    # production API and worker.
    TOKEN_ENCRYPTION_KEY = os.environ.get("TOKEN_ENCRYPTION_KEY")

    SESSION_COOKIE_NAME = os.getenv("SESSION_COOKIE_NAME", "shuffify_session")

    # Google sign-in: an OAuth client of a Google Cloud project. The redirect
    # URI must equal one registered with that client, byte for byte.
    GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")
    GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET")
    GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI")

    # Redis configuration
    REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

    # Session configuration - Redis-based storage
    SESSION_TYPE = "redis"
    SESSION_PERMANENT = False
    PERMANENT_SESSION_LIFETIME = 3600  # 1 hour
    SESSION_KEY_PREFIX = "shuffify:login:"  # A new value orphans every stored session.

    # Session security settings for OAuth
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"  # More permissive for OAuth flows
    SESSION_COOKIE_SECURE = True

    # Browser-facing origin when an HTTPS proxy rewrites the backend Host.
    PUBLIC_ORIGIN = os.getenv("PUBLIC_ORIGIN", "")

    # The value the site's edge sends with a visitor's address
    # (shuffify.edge_origin). The second is also accepted while the value changes.
    EDGE_ORIGIN_SECRET = os.getenv("EDGE_ORIGIN_SECRET", "")
    EDGE_ORIGIN_SECRET_NEXT = os.getenv("EDGE_ORIGIN_SECRET_NEXT", "")

    # Workspace agent access (owner-managed bearer grants). Off unless "true".
    AGENT_ACCESS_ENABLED = os.getenv("AGENT_ACCESS_ENABLED") == "true"
    # None: every workspace is eligible while the switch is on (development, test).
    # ProdConfig sets a set of workspace IDs instead.
    AGENT_ACCESS_WORKSPACE_IDS = None
    # Opt-in browser sign-in for workspace reads. Requires agent access.
    AGENT_OAUTH_ENABLED = os.getenv("AGENT_OAUTH_ENABLED") == "true"
    # Also publishes the draft-only draft_routine and draft_routine_graph tools to agents that may already
    # use /mcp. One switch lists and runs both. Off unless "true".
    AGENT_ROUTINE_DRAFTS_ENABLED = os.getenv("AGENT_ROUTINE_DRAFTS_ENABLED") == "true"

    WAITLIST_TELEGRAM_BOT_TOKEN = os.getenv("WAITLIST_TELEGRAM_BOT_TOKEN", "")
    WAITLIST_TELEGRAM_WEBHOOK_SECRET = os.getenv("WAITLIST_TELEGRAM_WEBHOOK_SECRET", "")
    WAITLIST_TELEGRAM_OPERATOR_ID = os.getenv("WAITLIST_TELEGRAM_OPERATOR_ID", "")
    WAITLIST_OPERATOR_SUBJECTS = frozenset(
        subject.strip() for subject in os.getenv("WAITLIST_OPERATOR_SUBJECTS", "").split(",") if subject.strip()
    )
    WAITLIST_OPERATOR_EMAIL = os.getenv("WAITLIST_OPERATOR_EMAIL", "")
    EMAIL_TRANSPORT_BACKEND = os.getenv("EMAIL_TRANSPORT_BACKEND", "disabled")
    EMAIL_FROM = os.getenv("EMAIL_FROM", "")
    RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
    EMAIL_SMTP_HOST = os.getenv("EMAIL_SMTP_HOST", "")
    EMAIL_SMTP_PORT = os.getenv("EMAIL_SMTP_PORT", "465")
    EMAIL_SMTP_USERNAME = os.getenv("EMAIL_SMTP_USERNAME", "")
    EMAIL_SMTP_PASSWORD = os.getenv("EMAIL_SMTP_PASSWORD", "")

    # The largest body accepted other than a form, which is held to Flask's
    # MAX_FORM_MEMORY_SIZE (shuffify.BoundedRequest). A body that declares a
    # bigger length gets a 413 before it is read; one sent without a length
    # (chunked) is cut off at the limit. The largest legitimate body is the
    # Workshop's preview shuffle, a full object per track: 10,000 tracks with
    # long titles are 5.3 MiB.
    MAX_CONTENT_LENGTH = 8 * 1024 * 1024

    # Redis caching configuration for Spotify API responses
    CACHE_KEY_PREFIX = "shuffify:cache:"
    CACHE_DEFAULT_TTL = 300  # 5 minutes default TTL
    CACHE_PLAYLIST_TTL = 60  # 1 minute for playlist data (changes frequently)
    CACHE_USER_TTL = 600  # 10 minutes for user profile data

    # Source resolver — HTTP timeout (seconds) for public Spotify scrapes.
    # Tunable per-environment so production can dial down latency budget
    # without code changes. Retry/backoff constants live in the pathway
    # module since they're stable algorithmic knobs, not ops controls.
    SOURCE_RESOLVER_TIMEOUT = int(os.getenv("SOURCE_RESOLVER_TIMEOUT", "10"))

    # Database configuration
    SQLALCHEMY_DATABASE_URI = _resolve_database_url("sqlite:///shuffify.db")
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # Keep bound values out of the exception text SQLAlchemy builds, and so out
    # of logs and error reports. A subclass's dict replaces this one, so
    # ProdConfig spreads it into its own.
    SQLALCHEMY_ENGINE_OPTIONS = {"hide_parameters": True}

    # Schema management: whether the app applies Alembic migrations itself
    # during startup. False means something outside the app is expected to
    # have run them already, and the app factory only verifies the schema is
    # at head, refusing to serve if it is not.
    MIGRATE_ON_STARTUP = True

    # Scheduler configuration
    SCHEDULER_ENABLED = True
    SCHEDULER_THREAD_POOL_SIZE = int(os.getenv("SCHEDULER_THREAD_POOL_SIZE", "10"))
    SCHEDULER_TIMEZONE = os.getenv("SCHEDULER_TIMEZONE", "UTC")
    WORKER_CONTROL_URL = os.getenv("WORKER_CONTROL_URL", "")
    WORKER_CONTROL_TOKEN = os.getenv("WORKER_CONTROL_TOKEN", "")
    WORKER_CONTROL_HOST = os.getenv("WORKER_CONTROL_HOST", "127.0.0.1")
    WORKER_CONTROL_PORT = int(os.getenv("WORKER_CONTROL_PORT", "5001"))
    WORKER_CONTROL_TIMEOUT = float(os.getenv("WORKER_CONTROL_TIMEOUT", "0.5"))

    # Application settings
    DEBUG = False
    PORT = int(os.getenv("PORT", 8000))

    BLOCKING_INCIDENT_OPERATOR_EMAIL = os.getenv("BLOCKING_INCIDENT_OPERATOR_EMAIL", "")

    # Sentry observability (no-op when SENTRY_DSN is empty)
    SENTRY_DSN = os.getenv("SENTRY_DSN", "")
    SENTRY_ENVIRONMENT = os.getenv("SENTRY_ENVIRONMENT", "production")
    SENTRY_TRACES_SAMPLE_RATE = float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.0"))
    SENTRY_PROFILES_SAMPLE_RATE = float(os.getenv("SENTRY_PROFILES_SAMPLE_RATE", "0.0"))
    SENTRY_RELEASE = os.getenv("GIT_SHA", "")


def _agent_workspace_ids(raw):
    """Workspace IDs allowed agent access: comma-separated positive integers.

    Unset or empty means none. Anything else in the list (a wildcard, a
    non-number, zero, a negative) makes the whole selection empty, so a typo
    never widens it. So does a number above the 32-bit ID range.
    """
    parts = [part.strip() for part in (raw or "").split(",")]
    # Length is checked before int(): a huge digit string must not reach the parser, and an ID is a 32-bit key.
    if not all(part.isascii() and part.isdigit() and len(part) <= 10 and 0 < int(part) <= 2_147_483_647
               for part in parts):
        return frozenset()
    return frozenset(int(part) for part in parts)


class ProdConfig(Config):
    """Production configuration."""

    CONFIG_NAME = "production"
    # An allowlisted subject can sign up without redeeming a waitlist invitation.
    GOOGLE_SIGNUP_SUBJECTS = frozenset(
        subject.strip() for subject in os.getenv("GOOGLE_SIGNUP_SUBJECTS", "").split(",") if subject.strip()
    )
    SECRET_KEY = os.environ.get("SECRET_KEY")  # No fallback — validated on startup
    # Production agent access also needs this server-side allowlist; not set means no workspace.
    AGENT_ACCESS_WORKSPACE_IDS = _agent_workspace_ids(os.getenv("AGENT_ACCESS_WORKSPACE_IDS"))
    DEBUG = False
    TESTING = False

    # Migrations are not applied at startup; apply them as a separate release
    # step (``flask db upgrade``) before the app starts.
    MIGRATE_ON_STARTUP = False
    SCHEDULER_ENABLED = os.getenv("SCHEDULER_ENABLED", "true").lower() == "true"
    SESSION_COOKIE_SECURE = True
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"

    # Production Redis settings - require REDIS_URL to be set
    REDIS_URL = os.getenv("REDIS_URL")  # Must be explicitly set in production

    # Production database - PostgreSQL
    SQLALCHEMY_DATABASE_URI = _resolve_database_url("sqlite:///shuffify.db")

    # PostgreSQL engine options: connection pooling, SSL for managed providers,
    # and a connect timeout, so a new connection to a host that does not answer
    # fails after 3 seconds instead of when the operating system gives up.
    SQLALCHEMY_ENGINE_OPTIONS = {
        **Config.SQLALCHEMY_ENGINE_OPTIONS,
        "pool_size": 5,
        "pool_recycle": 300,
        "pool_pre_ping": True,
        "connect_args": (
            {"sslmode": "require", "connect_timeout": 3}
            if os.getenv("DATABASE_URL", "").startswith("postgres")
            else {}
        ),
    }


class DevConfig(Config):
    """Development configuration."""

    CONFIG_NAME = "development"
    SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_hex(32)
    # Without a configured key, stored tokens last as long as the process.
    TOKEN_ENCRYPTION_KEY = os.getenv("TOKEN_ENCRYPTION_KEY") or Fernet.generate_key().decode()
    DEBUG = True
    TESTING = True
    SESSION_COOKIE_SECURE = False

    # Development Redis settings - fallback to localhost
    REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

    # Development database - PostgreSQL if DATABASE_URL is set, else SQLite
    SQLALCHEMY_DATABASE_URI = _resolve_database_url("sqlite:///shuffify_dev.db")

    SCHEDULER_ENABLED = os.getenv("SCHEDULER_ENABLED", "true").lower() == "true"


class TestConfig(Config):
    """Test configuration for isolated, in-memory test runs.

    Uses SQLite in-memory so Flask-SQLAlchemy auto-configures StaticPool,
    ensuring all connections share the same database within a test.
    """

    CONFIG_NAME = "testing"
    SECRET_KEY = "test-secret-key"
    # Pinned so tests are hermetic regardless of developer env: never an
    # exported key, Redis or Sentry project. The token key is a fixed
    # test-only value.
    TOKEN_ENCRYPTION_KEY = base64.urlsafe_b64encode(b"shuffify-test-token-key-32-bytes").decode()
    REDIS_URL = "redis://localhost:6379/0"
    SENTRY_DSN = ""
    TESTING = True
    AGENT_ACCESS_ENABLED = False
    AGENT_OAUTH_ENABLED = False
    AGENT_ROUTINE_DRAFTS_ENABLED = False
    BLOCKING_INCIDENT_OPERATOR_EMAIL = ""
    WAITLIST_OPERATOR_EMAIL = ""
    EMAIL_TRANSPORT_BACKEND = "disabled"
    WTF_CSRF_ENABLED = False
    SESSION_COOKIE_SECURE = False
    PUBLIC_ORIGIN = ""
    EDGE_ORIGIN_SECRET = ""
    EDGE_ORIGIN_SECRET_NEXT = ""
    GOOGLE_CLIENT_ID = "test-google-client-id"
    GOOGLE_CLIENT_SECRET = "test-google-client-secret"
    GOOGLE_REDIRECT_URI = "http://127.0.0.1:8000/auth/google/callback"
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SCHEDULER_ENABLED = False


class HarnessConfig(Config):
    """Local end-to-end test harness (scripts/harness.sh).

    Production-shaped where it matters: PostgreSQL, Redis, CSRF on, the
    scheduler running, a new database built from the models by
    ``flask create-schema``, and migrations applied by ``flask db upgrade`` before
    the app starts, with the app factory only verifying the schema is at head
    -- the path ProdConfig expects. Unlike DevConfig it does
    not set TESTING, so it never falls back to ``db.create_all()``.

    Everything it talks to must be on this machine. ``assert_safe`` enforces
    that before the app is built.
    """

    CONFIG_NAME = "harness"
    SECRET_KEY = os.getenv("SECRET_KEY")  # generated per checkout by harness.sh
    DEBUG = False
    TESTING = False
    MIGRATE_ON_STARTUP = False
    # Served over plain http://localhost, which is also its PUBLIC_ORIGIN.
    SESSION_COOKIE_SECURE = False
    # No defaults: harness.sh always sets both, and a missing value must fail
    # assert_safe rather than fall back to something nobody chose.
    REDIS_URL = os.getenv("REDIS_URL", "")
    SQLALCHEMY_DATABASE_URI = _resolve_database_url("")
    SCHEDULER_ENABLED = os.getenv("SCHEDULER_ENABLED", "true").lower() == "true"

    @classmethod
    def assert_safe(cls) -> None:
        """Refuse to run unless every external dependency is local and fake."""
        problems = []
        if not _is_local_database_url(cls.SQLALCHEMY_DATABASE_URI):
            problems.append("DATABASE_URL must be a PostgreSQL (psycopg2) URL whose every libpq host is on localhost")
        if any(os.environ.get(name) for name in _LIBPQ_REDIRECT_ENV):
            problems.append(f"{'/'.join(_LIBPQ_REDIRECT_ENV)} must not be set (libpq would connect where they say)")
        if cls.EMAIL_TRANSPORT_BACKEND != "disabled" and (
            cls.EMAIL_TRANSPORT_BACKEND != "smtp" or cls.EMAIL_SMTP_HOST != "127.0.0.1"
        ):
            problems.append("Harness email must use the loopback SMTP sink")
        if not cls.REDIS_URL.startswith("redis://") or not _is_loopback_url(cls.REDIS_URL):
            problems.append("REDIS_URL must be a redis:// URL on localhost")
        if cls.SENTRY_DSN:
            problems.append("SENTRY_DSN must be empty (harness errors must not reach Sentry)")
        # The base the Spotify client will actually use, resolved from
        # SPOTIFY_BASE_URL at import.
        from shuffify.spotify import endpoints

        if not _is_loopback_url(endpoints.API_BASE_URL):
            problems.append("SPOTIFY_BASE_URL must point at the local fake Spotify")
        if (
            cls.GOOGLE_CLIENT_ID != HARNESS_FAKE_GOOGLE_CLIENT_ID
            or cls.GOOGLE_CLIENT_SECRET != HARNESS_FAKE_GOOGLE_CLIENT_SECRET
        ):
            problems.append("Google client credentials must be the harness fakes, never real ones")
        # Both Google hosts, resolved from GOOGLE_BASE_URL at import.
        from shuffify.services import google_oidc

        if not (_is_loopback_url(google_oidc.AUTHORIZE_URL) and _is_loopback_url(google_oidc.TOKEN_URL)):
            problems.append("GOOGLE_BASE_URL must point at the local fake Google")
        if not _is_loopback_url(cls.PUBLIC_ORIGIN):
            problems.append("PUBLIC_ORIGIN must be the harness's own origin on localhost")
        if not cls.SECRET_KEY:
            problems.append("SECRET_KEY must be set")
        # A harness run exists to catch schema drift, so the break-glass
        # override that tolerates it has no place here. Read exactly as the
        # app factory reads it.
        from shuffify import SCHEMA_DRIFT_OVERRIDE_VAR, _env_is_true

        if _env_is_true(SCHEMA_DRIFT_OVERRIDE_VAR):
            problems.append(f"{SCHEMA_DRIFT_OVERRIDE_VAR} must not be set")
        if problems:
            raise HarnessSafetyError("Refusing to start the harness config: " + "; ".join(problems))


# Dictionary for easy config selection
config = {
    "development": DevConfig,
    "production": ProdConfig,
    "testing": TestConfig,
    "harness": HarnessConfig,
    "default": DevConfig,
}
