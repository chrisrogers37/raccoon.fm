import ipaddress
import logging
import os
import re
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import msgspec
import redis
from flask import Flask, Request, current_app, request
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_migrate import Migrate
from flask_session import Session
from flask_session.base import Serializer
from flask_wtf.csrf import CSRFProtect
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from werkzeug.middleware.proxy_fix import ProxyFix

from config import config, validate_required_env_vars
from raccoon.error_reporting import sent_separately

logger = logging.getLogger(__name__)

# Global Redis client for caching (initialized in create_app)
_redis_client: Optional[redis.Redis] = None
_migrate: Optional[Migrate] = None
_limiter: Optional[Limiter] = None


def _create_redis_client(redis_url: str) -> redis.Redis:
    """
    Create a Redis client from URL.

    Args:
        redis_url: Redis connection URL.

    Returns:
        Redis client instance.

    Raises:
        redis.ConnectionError: If connection fails.
    """
    return redis.from_url(redis_url, decode_responses=False)


def get_spotify_cache():
    """
    Get a SpotifyCache instance for Spotify API caching.

    Returns:
        SpotifyCache instance if Redis is configured, None otherwise.

    Example:
        from raccoon import get_spotify_cache
        from raccoon.spotify import SpotifyAPI

        cache = get_spotify_cache()
        api = SpotifyAPI(token_info, auth_manager, cache=cache)
    """
    if _redis_client is None:
        return None

    from flask import current_app

    from raccoon.spotify.cache import SpotifyCache

    # Get TTL settings from config if available
    try:
        config = current_app.config
        return SpotifyCache(
            _redis_client,
            key_prefix=config.get("CACHE_KEY_PREFIX", "shuffify:cache:"),
            default_ttl=config.get("CACHE_DEFAULT_TTL", 300),
            playlist_ttl=config.get("CACHE_PLAYLIST_TTL", 60),
            user_ttl=config.get("CACHE_USER_TTL", 600),
        )
    except RuntimeError:
        # Not in Flask context - use defaults
        return SpotifyCache(_redis_client)


def get_spotify_grant_cache(scope):
    """Bind response storage to the same consent as the authenticated client."""
    cache = get_spotify_cache()
    return cache.for_grant(scope) if cache is not None and scope is not None else cache


def is_db_available() -> bool:
    """
    Check if the SQLAlchemy database is initialized and available.

    Returns:
        True if database is available, False otherwise.
    """
    try:
        from flask import current_app

        from raccoon.models.db import db

        # Verify we're in app context and db is initialized
        if not current_app:
            return False
        # Quick test query
        db.session.execute(db.text("SELECT 1"))
        return True
    except Exception:
        return False


# =============================================================================
# App Factory Helpers
# =============================================================================


def _is_production(app):
    return app.config.get("CONFIG_NAME") == "production"


def _init_redis(app):
    """Configure Redis for session storage and caching.

    Production requires Redis: an unset REDIS_URL or a failed connection
    stops the boot. Other configs fall back to filesystem sessions when
    REDIS_URL is unset or unreachable; the Spotify API cache is then
    disabled and Flask-Limiter uses in-memory storage.
    """
    redis_url = app.config.get("REDIS_URL")
    if redis_url:
        try:
            client = _create_redis_client(redis_url)
            client.ping()
            app.config["SESSION_REDIS"] = client
            logger.info(
                "Redis session storage configured: %s",
                _loggable_redis_url(redis_url),
            )
            logger.info("Redis caching enabled")
            return client
        except (redis.ConnectionError, redis.TimeoutError) as e:
            if _is_production(app):
                raise RuntimeError(
                    f"Redis at {_loggable_redis_url(redis_url)} is unreachable, and production requires it"
                ) from e
            logger.warning(
                "Redis connection failed: %s. Falling back to filesystem sessions.",
                e,
            )
    elif _is_production(app):
        raise RuntimeError("REDIS_URL is not set, and production requires Redis")
    else:
        logger.warning("REDIS_URL not configured. Using filesystem sessions.")

    app.config["SESSION_TYPE"] = "filesystem"
    app.config["SESSION_FILE_DIR"] = "./.flask_session/"
    os.makedirs(app.config["SESSION_FILE_DIR"], exist_ok=True)
    return None


class LoginSessionSerializer(Serializer):
    """Login sessions as MessagePack maps, written and read by msgspec alone.

    A stored value that does not decode to a map with string keys counts as
    no session, so the store opens a new, empty one, as for an unknown id.
    No other decoder, pickle included, ever reads a stored value.
    """

    def __init__(self):
        self.encoder = msgspec.msgpack.Encoder()
        self.decoder = msgspec.msgpack.Decoder(dict[str, Any])

    def encode(self, session) -> bytes:
        return self.encoder.encode(dict(session))

    def decode(self, serialized_data: bytes) -> dict | None:
        try:
            return self.decoder.decode(serialized_data)
        except msgspec.DecodeError:
            return None


def _init_login_session(app):
    Session(app)
    interface = app.session_interface
    interface.serializer = LoginSessionSerializer()
    save_session = interface.save_session

    def save_login_session(app, session, response):
        if request.endpoint == "api.live_context" or (
            request.endpoint == "api.shuffle"
            and (request.is_json or library_review.is_review_key(request.headers.get("Idempotency-Key")))
        ):
            # Read-only contexts and detached decisions never write login state.
            # Include early exits during authentication, before the view runs.
            response.vary.add("Cookie")
            return
        if request.endpoint == "api.claim_waitlist_invitation":
            # Claiming an invitation uses its own cookie. A claim that raced
            # logout or SID rotation must never resave the old login session.
            response.vary.add("Cookie")
            return
        if request.endpoint in {"api.save_spotify_app", "auth.spotify_connect", "auth.spotify_callback"}:
            # These routes store their changes in the dedicated Spotify flow.
            # Any response can arrive after logout or a Google SID rotation.
            # Saving the request's old snapshot would revive the retired login.
            response.vary.add("Cookie")
            return
        save_session(app, session, response)

    interface.save_session = save_login_session

    from raccoon.services import library_review
    from raccoon.services.spotify_connect_flow import init_spotify_flow_store

    init_spotify_flow_store(app)
    library_review.init_library_reviews(app)


def _address_key():
    """Rate-limit key for the client address.

    An IPv6 address counts by its /64, the smallest block a network is
    assigned, so one network can't spread its requests over many buckets. An
    IPv4-mapped IPv6 address counts as its IPv4 address.
    """
    address = get_remote_address()
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address
    if parsed.version == 4:
        return address
    if parsed.ipv4_mapped is not None:
        return str(parsed.ipv4_mapped)
    return str(ipaddress.IPv6Network((int(parsed), 64), strict=False))


def _user_or_address_key():
    """Rate-limit key: "user:" and the signed-in person's id, else "ip:" and the address key.

    A person keeps one bucket whatever address a request comes from, and
    people who share an address keep separate buckets.
    """
    from raccoon.routes import get_db_workspace

    workspace = get_db_workspace()
    return f"user:{workspace.user_id}" if workspace is not None else f"ip:{_address_key()}"


def _signed_in_queue_request():
    """What the queue routes admit: a signed-in person whose Spotify connection can act."""
    from raccoon.routes import signed_in_and_connected

    return signed_in_and_connected()


# Route guards: each row is the limit, when a request is exempt, and the
# function that keys its bucket. Public endpoints are guarded per address; a
# workspace's Spotify app save is guarded per person. The four queue routes
# historically also throttled signed-out traffic. Signed-in submissions share
# a budget at command capture so a route guard cannot intercept a replay or
# key conflict.
RATE_LIMITS = {
    "api.claim_waitlist_invitation": ("10/minute", None, _address_key),
    "api.join_waitlist": ("5/minute; 30/day", None, _address_key),
    "auth.login": ("10/minute", None, _address_key),
    "auth.google_callback": ("10/minute", None, _address_key),
    "auth.spotify_connect": ("10/minute", None, _address_key),
    "auth.spotify_callback": ("10/minute", None, _address_key),
    "api.shuffle": ("5/minute", _signed_in_queue_request, _address_key),
    "api.workshop_commit": ("10/minute", _signed_in_queue_request, _address_key),
    "api.run_schedule_now": ("5/minute", _signed_in_queue_request, _address_key),
    "api.playlist_setup_create_playlist": ("10/minute", _signed_in_queue_request, _address_key),
    "api.save_spotify_app": ("10/minute", None, _user_or_address_key),
    "api.chat_message": ("20/minute", None, _user_or_address_key),
    "api.chat_confirm": ("20/minute", None, _user_or_address_key),
    "api.chat_cancel": ("20/minute", None, _user_or_address_key),
}


def _init_limiter(app, redis_client):
    """Initialize Flask-Limiter for rate limiting.

    Returns the Limiter. When it cannot be set up, production stops the
    boot; other configs log the failure and return None.
    """
    try:
        if redis_client is not None:
            storage_uri = app.config.get("REDIS_URL")
            logger.info("Rate limiter using Redis storage")
        else:
            storage_uri = "memory://"
            logger.warning(
                "Rate limiter using in-memory storage. "
                "Rate limits will not persist across restarts."
            )

        limiter = Limiter(
            app=app,
            key_func=_user_or_address_key,
            storage_uri=storage_uri,
            default_limits=[],
            strategy="fixed-window",
        )
        if _is_production(app):
            # RedisStorage connects lazily. Use the same atomic write as a
            # fixed-window hit, with a short-lived counter outside user budgets.
            try:
                limiter.storage.incr(f"raccoon:boot:{uuid4().hex}", expiry=1)
            except redis.RedisError as error:
                raise RuntimeError("Production Redis could not write a rate-limit counter") from error
        logger.info("Flask-Limiter initialized")
        return limiter
    except Exception as e:
        if _is_production(app):
            raise
        logger.warning(
            "Flask-Limiter initialization failed: %s. "
            "Rate limiting will be unavailable.",
            e,
        )
        return None


def _apply_rate_limits(app, limiter):
    """Bind the shared queue budget and the route guards, each keyed by its own function.

    An endpoint that is not registered, such as a renamed route, stops the
    boot rather than go without its limit.
    """
    missing = [endpoint for endpoint in RATE_LIMITS if endpoint not in app.view_functions]
    if missing:
        raise RuntimeError(f"Rate-limited endpoints are not registered: {', '.join(missing)}")
    app.extensions["interactive_queue_limit"] = (
        limiter.shared_limit("10/minute", scope="interactive-queue") if limiter is not None else nullcontext()
    )
    app.extensions["waitlist_global_limit"] = (
        limiter.shared_limit("300/hour", scope="waitlist-intake", key_func=lambda: "global")
        if limiter is not None
        else nullcontext()
    )
    if limiter is None:
        return
    app.extensions["spotify_read_limit"] = limiter.shared_limit("200/minute", scope="interactive-spotify-resource")
    for endpoint, (limit, exempt_when, key_func) in RATE_LIMITS.items():
        guard = limiter.limit(limit, key_func=key_func, exempt_when=exempt_when)
        app.view_functions[endpoint] = guard(app.view_functions[endpoint])
    logger.info(
        "Route guards: %s",
        ", ".join(
            f"{endpoint}={limit} by {key_func.__name__}" for endpoint, (limit, _, key_func) in RATE_LIMITS.items()
        ),
    )


def _init_token_encryption(app):
    """Initialize Fernet token encryption service."""
    from raccoon.services.token_service import TokenService

    key = app.config.get("TOKEN_ENCRYPTION_KEY")
    if not key:
        logger.warning(
            "TOKEN_ENCRYPTION_KEY is not set; refresh tokens cannot be "
            "stored and scheduled operations will be unavailable."
        )
        return
    # A configured key that cannot be used is an operator error: fail the
    # boot rather than run with token encryption silently disabled.
    TokenService.initialize(key)
    logger.info("Token encryption service initialized")


# Break-glass override for the production schema guard. When set, the app
# factory downgrades the schema-drift check from a startup failure to an ERROR
# log. It exists so a
# misfiring guard can be cleared from the platform console in one restart,
# rather than blocking every deploy until a code change ships.
SCHEMA_DRIFT_OVERRIDE_VAR = "RACCOON_ALLOW_SCHEMA_DRIFT"

# Internal handshake, set by whatever process applies migrations. Not an
# operator knob. `flask db upgrade` imports run.py and builds the whole
# application, so without this the schema check would fire inside the
# migration step and refuse to let it run: the check would be asserting the
# very invariant that step exists to establish.
MIGRATION_STEP_VAR = "RACCOON_MIGRATION_STEP"

_TRUTHY = ("1", "true", "yes", "on")
_PREVIOUS_SCHEMA_ENV = {
    SCHEMA_DRIFT_OVERRIDE_VAR: "SHUFFIFY_ALLOW_SCHEMA_DRIFT",
    MIGRATION_STEP_VAR: "SHUFFIFY_MIGRATION_STEP",
}


def _env_is_true(name):
    value = os.getenv(name)
    if value is None and name in _PREVIOUS_SCHEMA_ENV:
        value = os.getenv(_PREVIOUS_SCHEMA_ENV[name])
    return (value or "").strip().lower() in _TRUTHY


class SchemaOutOfDateError(RuntimeError):
    """The database schema is behind the Alembic migration chain.

    Raised during app construction in production. It propagates out of
    ``create_app()`` deliberately: serving requests against a schema the
    code does not expect corrupts data and returns errors that look like
    application bugs, which is strictly worse than refusing to start.
    """


def _schema_revision_state(migrations_dir):
    """Return ``(current_revision, head_revisions)`` for the database schema.

    ``current_revision`` is the revision stamped in ``alembic_version``, or
    None when that table does not exist (a database that has never been
    migrated). ``head_revisions`` is the set of tip revisions in
    ``migrations/versions`` -- a set rather than a single value so a branched
    chain reports honestly instead of raising.
    """
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    from raccoon.models.db import db

    heads = set(ScriptDirectory(migrations_dir).get_heads())
    with db.engine.connect() as connection:
        current = MigrationContext.configure(connection).get_current_revision()
    return current, heads


def _verify_schema_at_head(migrations_dir):
    """Fail fast when the production schema is not at the migration head.

    With ``MIGRATE_ON_STARTUP=False``, migrations are expected to be applied by
    a separate step before Gunicorn starts, so by the time the app factory runs
    "schema is at head" is an invariant to check rather than work to do. The
    check is satisfied entirely from the image -- the migration chain ships
    with the code -- so it cannot block a boot on infrastructure that has not
    been provisioned.

    The migration step itself is exempt: it builds the app in order to apply
    the migrations, and would otherwise be refused for the schema state it is
    about to correct.

    Raises:
        SchemaOutOfDateError: If the schema is behind head and the override
            is not set.
    """
    if _env_is_true(MIGRATION_STEP_VAR):
        logger.info("Schema check skipped -- this process is the migration step")
        return

    current, heads = _schema_revision_state(migrations_dir)

    if current is not None and current in heads:
        logger.info("Database schema verified at Alembic head (%s)", current)
        return

    message = (
        "Database schema is not at Alembic head: current=%s, head=%s. "
        "The app does not apply migrations at startup; apply them "
        "with 'SCHEDULER_ENABLED=false RACCOON_MIGRATION_STEP=1 flask db upgrade', "
        "or set %s=true to start anyway and serve "
        "against the current schema."
        % (
            current or "none (database never migrated)",
            ",".join(sorted(heads)) or "none",
            SCHEMA_DRIFT_OVERRIDE_VAR,
        )
    )

    if _env_is_true(SCHEMA_DRIFT_OVERRIDE_VAR):
        logger.error(
            "%s [%s is set -- starting anyway]", message, SCHEMA_DRIFT_OVERRIDE_VAR
        )
        return

    raise SchemaOutOfDateError(message)


def _upgrade_schema():
    """Apply pending Alembic migrations in-process.

    The development path. Production must not migrate here -- running the
    upgrade from the app factory would put schema mutation inside every
    process that serves requests.
    """
    from flask_migrate import upgrade

    upgrade()
    logger.info("Alembic migrations applied")


# Startup log lines name the database and Redis they connected to. Ordinary log
# handlers bypass the Sentry scrubber, so the password is masked here. Each URL
# is parsed the way the library that connects with it parses it: the two
# disagree about where an unencoded "@" ends the password, so one parser cannot
# safely mask both. A URL that cannot be parsed is not echoed at all.
_UNPARSEABLE_URL = "<unparseable URL>"


def _is_secret_query_key(key):
    """A query parameter that can carry a credential to the connecting library.

    psycopg2 hands query parameters to connect() unchanged -- including ``dsn``,
    a whole connection string -- and redis-py passes unknown ones on as
    connection arguments (``ssl_password``, say). Anything naming a password is
    masked, whatever its spelling.
    """
    key = key.lower()
    return "pass" in key or key == "dsn"


def _loggable_db_url(url):
    """The database URL with its password masked, as SQLAlchemy reads it."""
    try:
        parsed = make_url(url)
    except (ArgumentError, ValueError):
        return _UNPARSEABLE_URL
    if parsed.password is not None and str(url).count("@") > 1:
        # An unencoded "@" in the password. SQLAlchemy ends the password at the
        # first one, so the rest lands in the host, database or query.
        return _UNPARSEABLE_URL
    query = {k: "***" if _is_secret_query_key(k) else v for k, v in parsed.query.items()}
    return parsed.set(query=query).render_as_string(hide_password=True)


def _loggable_redis_url(url):
    """The Redis URL with its credentials masked, as redis-py (urllib) reads it."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return _UNPARSEABLE_URL
    if not parts.scheme:
        return _UNPARSEABLE_URL
    # urllib ends the credentials at the last "@".
    netloc = "***@" + parts.netloc.rpartition("@")[2] if "@" in parts.netloc else parts.netloc
    rendered = f"{parts.scheme}://{netloc}{parts.path}"
    if parts.query:
        pairs = parts.query.split("&")
        masked = [
            pair.partition("=")[0] + "=***" if _is_secret_query_key(unquote(pair.partition("=")[0])) else pair
            for pair in pairs
        ]
        rendered += "?" + "&".join(masked)
    return rendered


def _init_database(app):
    """Initialize SQLAlchemy and reconcile the database schema.

    Schema handling is declared per environment by two config attributes:

    - ``TESTING`` builds tables straight from the models; there is no
      migration chain to apply against in-memory SQLite.
    - ``MIGRATE_ON_STARTUP=False`` (production) means something outside the
      app is expected to have run ``flask db upgrade`` already, so the factory
      only verifies the result and refuses to serve a stale one.
    - ``MIGRATE_ON_STARTUP=True`` applies migrations in-process.
    - In a migration-step process (``RACCOON_MIGRATION_STEP``) the factory
      does none of these: the step's own commands build, upgrade and stamp.

    ``DevConfig`` sets ``TESTING=True``, so development takes the
    ``create_all()`` branch and never reaches the migration chain. Turning
    that flag off routes development through ``_upgrade_schema``.
    """
    global _migrate
    try:
        from raccoon.models.db import db

        db.init_app(app)
        _migrate = Migrate(app, db)

        with app.app_context():
            migration_step = _env_is_true(MIGRATION_STEP_VAR)
            creates_tables = app.config.get("TESTING")
            if not migration_step and (creates_tables or db.engine.dialect.name == "sqlite"):
                from sqlalchemy.exc import SQLAlchemyError

                from raccoon.identity_schema import startup_problem

                try:
                    with db.engine.connect() as connection:
                        problem = startup_problem(connection, creates_tables=creates_tables)
                except SQLAlchemyError as exc:
                    raise SchemaOutOfDateError("Unable to verify the workspace identity schema.") from exc
                if problem:
                    raise SchemaOutOfDateError(problem)
            if migration_step:
                logger.info(
                    "Schema check skipped -- this process is the migration step"
                )
            elif creates_tables:
                db.create_all()
            else:
                migrations_dir = os.path.join(
                    os.path.dirname(os.path.dirname(__file__)), "migrations"
                )
                if not os.path.isdir(migrations_dir):
                    logger.warning(
                        "No migrations/ directory found. "
                        "Using db.create_all() as fallback. "
                        "Run 'flask db init && flask db migrate' "
                        "to set up Alembic migrations."
                    )
                    db.create_all()
                elif app.config.get("MIGRATE_ON_STARTUP", True):
                    _upgrade_schema()
                else:
                    _verify_schema_at_head(migrations_dir)

        logger.info(
            "SQLAlchemy database initialized: %s",
            _loggable_db_url(app.config["SQLALCHEMY_DATABASE_URI"]),
        )
    except SchemaOutOfDateError:
        # Never absorbed into the generic handler below -- a stale schema is
        # the one database condition the app must not serve through.
        raise
    except Exception as e:
        logger.error(
            "Database initialization failed: %s "
            "[type=%s]. Persistence features will "
            "be unavailable.",
            e,
            type(e).__name__,
            exc_info=True,
        )


_SENTRY_PII_DENYLIST = (
    "refresh_token",
    "access_token",
    "encrypted_refresh_token",
    "encrypted_",
    "authorization",
    "cookie",
    "secret_key",
    "client_secret",
    "email",
    "session",
    "token_data",
    "token_info",
    # An OpenID Connect ID token names the person who signed in.
    "id_token",
    # A PKCE code verifier: no shape tells it from a state value.
    "verifier",
)

# Keys redacted on an exact match rather than a substring match. An OAuth
# authorization code lives under the bare key "code"; matching that as a
# substring would also redact status_code, error_code, and similar
# diagnostic values that Sentry exists to show.
_SENTRY_PII_EXACT_KEYS = (
    "code",
    "password",
    "token",
    "secret",
    "client_id",
    "previous_client_id",
    "dashboard_url",
    "address",
)

# Whole query fields are redacted in structured events only.
_SENTRY_QUERY_KEYS = frozenset({"query_string", "url.query", "http.query"})


def _sentry_key_is_sensitive(key):
    """True when a payload key must have its value redacted.

    Keys only -- the value itself is never examined. See _strip_pii for what
    that leaves uncovered.
    """
    lowered = str(key).lower()
    if lowered in _SENTRY_QUERY_KEYS or lowered in _SENTRY_PII_EXACT_KEYS:
        return True
    return any(token in lowered for token in _SENTRY_PII_DENYLIST)


_SENTRY_REDACTED = "[Filtered]"

# Config attributes whose values are secrets in their own right. Registered at
# init so free-text redaction can match them exactly -- no false positives, but
# only covers what the process knows at startup. Per-user OAuth material is not
# knowable here and is matched by shape instead.
_SENTRY_SECRET_CONFIG_ATTRS = (
    "GOOGLE_CLIENT_SECRET",
    "SECRET_KEY",
    "EMAIL_SMTP_PASSWORD",
    "RESEND_API_KEY",
    "OPENAI_API_KEY",
    "WAITLIST_TELEGRAM_BOT_TOKEN",
    "WAITLIST_TELEGRAM_WEBHOOK_SECRET",
    "TOKEN_ENCRYPTION_KEY",
    "WORKER_CONTROL_TOKEN",
    "EDGE_ORIGIN_SECRET",
    "EDGE_ORIGIN_SECRET_NEXT",
)

# Config attributes holding a URL whose password component is a secret. The
# URL itself is diagnostic and stays readable; only the password is registered.
# _init_database logs a failed connect at ERROR with exc_info, which is exactly
# the path that puts a DSN into an exception string.
_SENTRY_SECRET_URL_CONFIG_ATTRS = (
    "SQLALCHEMY_DATABASE_URI",
    "DATABASE_URL",
    "REDIS_URL",
    "WORKER_CONTROL_URL",
)

# A secret shorter than this is not safe to substring-match: a three-character
# SECRET_KEY would blank an unrelated fragment of every message containing it.
_SENTRY_MIN_SECRET_LEN = 8

_sentry_known_secrets: tuple = ()

# "Bearer <token>" -- the value sits under no key; the auth scheme names it.
_SENTRY_BEARER_RE = re.compile(r"\b(Bearer\s+)([A-Za-z0-9._~+/=-]{8,})", re.IGNORECASE)


def _sentry_sensitive_key_pattern():
    """Derive the free-text key pattern from the substring and exact denylists.

    Only a *sensitive* key may open a match. Letting any key open one lets a
    harmless pair swallow a sensitive pair inside its value span: in
    "rejected: client_secret=abc" the key "rejected" matches, its value runs to
    the end, the pair is judged harmless, and the credential is consumed
    without ever being examined.

    Derived rather than hand-written so the denylists stay the single source of
    truth. Exact keys keep their boundaries -- "code" must not match inside
    "status_code", which is the distinction _SENTRY_PII_EXACT_KEYS exists for.

    The group is atomic. Without it the pattern is quadratic: inside one
    unbroken word-character run every denylist occurrence opens a candidate
    key, and when the separator then fails the trailing ``*`` backtracks across
    the rest of the run re-failing the lookahead at each step. Exception
    strings are built from uncapped third-party response bodies, and Sentry
    serialises to 100_000 characters before before_send sees the text, so that
    is reachable input, not a theoretical one. Committing to the first split is
    safe here because every successful key match ends at the same place: the
    run boundary the trailing lookahead requires.
    """
    substring = "|".join(re.escape(token) for token in _SENTRY_PII_DENYLIST)
    exact = "|".join(re.escape(key) for key in _SENTRY_PII_EXACT_KEYS)
    return (
        r"(?<![A-Za-z0-9_-])"
        rf"(?>[A-Za-z0-9_-]*(?:{substring})[A-Za-z0-9_-]*|(?:{exact}))"
        r"(?![A-Za-z0-9_-])"
    )


# key=value, key: value, 'key': 'value' -- the same key policy the dict walk
# uses, projected onto text. Deriving the key from the shared denylists rather
# than carrying a second one means widening a list improves both surfaces.
_SENTRY_LABELLED_RE = re.compile(
    rf"""(?P<key>{_sentry_sensitive_key_pattern()})
        (?P<pre>['"]?\s*[=:]\s*)
        (?P<quote>['"]?)
        (?P<value>[^\s'",;&}}\]]+)""",
    re.VERBOSE | re.IGNORECASE,
)

# Backreferences by name: keep the key, separator and opening quote, drop the
# value. A template rather than a callback -- the pattern admits only sensitive
# keys, so a per-match Python call would have nothing left to decide.
_SENTRY_LABELLED_SUB = r"\g<key>\g<pre>\g<quote>" + _SENTRY_REDACTED

# Spotify OAuth material is recognisable by prefix and length: access tokens
# carry BQ, refresh tokens and authorization codes AQ, and Fernet ciphertext
# (the at-rest form of a refresh token) gAAAAA. The 38-character tail keeps the
# pattern clear of 22-character Spotify object IDs, which are exactly the
# diagnostic content Sentry exists to show.
_SENTRY_OAUTH_TOKEN_RE = re.compile(r"\b(?:BQ|AQ)[A-Za-z0-9_-]{38,}")
_SENTRY_FERNET_RE = re.compile(r"\bgAAAAA[A-Za-z0-9_=-]{20,}")
# A JSON Web Token, such as a Google ID token: a header and claims that each
# open with '{"' (eyJ in base64url), then a signature, which an unsigned
# token leaves empty. Google access tokens open with ya29.
# A token starts only where the character before it can't belong to one, the
# key pattern's guard. With \b, every eyJ after a hyphen in one long run would
# open a scan to the end of that run, which is quadratic in the run's length.
_SENTRY_JWT_RE = re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")
_SENTRY_GOOGLE_TOKEN_RE = re.compile(r"\bya29\.[A-Za-z0-9._-]{20,}")


def _register_sentry_secret_values(config_class):
    """Snapshot the secrets this process holds, for exact-match redaction.

    Replaces the registry rather than extending it, so re-initialising against
    a different config cannot leave a stale value behind. Returns the registry
    for inspection.
    """
    global _sentry_known_secrets

    values = []
    for attr in _SENTRY_SECRET_CONFIG_ATTRS:
        raw = getattr(config_class, attr, None)
        candidates = raw if isinstance(raw, (list, tuple, set)) else [raw]
        for candidate in candidates:
            if isinstance(candidate, bytes):
                candidate = candidate.decode("utf-8", "replace")
            if isinstance(candidate, str) and len(candidate) >= _SENTRY_MIN_SECRET_LEN:
                values.append(candidate)

    for attr in _SENTRY_SECRET_URL_CONFIG_ATTRS:
        url = getattr(config_class, attr, None)
        if not isinstance(url, str) or "@" not in url:
            continue
        try:
            password = urlsplit(url).password
        except ValueError:
            continue
        if password:
            values.extend(v for v in {password, unquote(password)} if len(v) >= _SENTRY_MIN_SECRET_LEN)

    # Longest first, so a secret containing another is redacted whole.
    _sentry_known_secrets = tuple(sorted(set(values), key=len, reverse=True))
    return _sentry_known_secrets


_CALLBACK_QUERY_RE = re.compile(r"""(/(?:auth/google/|spotify/)?callback/?)\?[^\s"'<>]*""")


def _scrub_text(text):
    """Redact secret-shaped spans from free text.

    Only the matched span is replaced, never the whole string, so the
    surrounding diagnostic survives. Four locators run: exact known secrets,
    Bearer values, values under a sensitive label, and OAuth material matched
    by shape (Spotify's tokens and codes, Fernet ciphertext, JSON Web Tokens
    and Google access tokens).

    One adjacency is load-bearing: Bearer must precede the label locator. On
    "Authorization: Bearer <token>" the label locator's value stops at
    whitespace, so running it first redacts the word "Bearer" and leaves the
    token on the wire.
    """
    if not isinstance(text, str) or not text:
        return text

    text = _CALLBACK_QUERY_RE.sub(r"\1", text)
    for secret in _sentry_known_secrets:
        text = text.replace(secret, _SENTRY_REDACTED)

    text = _SENTRY_BEARER_RE.sub(lambda m: m.group(1) + _SENTRY_REDACTED, text)

    # Only the value is dropped. The closing quote sits outside the match --
    # the value class excludes it -- so the opening one is all that is re-emitted.
    text = _SENTRY_LABELLED_RE.sub(_SENTRY_LABELLED_SUB, text)
    for shape in (_SENTRY_OAUTH_TOKEN_RE, _SENTRY_FERNET_RE, _SENTRY_JWT_RE, _SENTRY_GOOGLE_TOKEN_RE):
        text = shape.sub(_SENTRY_REDACTED, text)
    return text


def _strip_pii(event, hint):
    """Sentry before_send hook: redact sensitive keys and secret-shaped values.

    Walks request headers, request data, extras, contexts, breadcrumbs, and
    exception stack-trace frame variables; replaces any value whose key is
    sensitive with a fixed redaction sentinel. Cookies and Authorization are
    stripped wholesale.

    Frame variables are the last line of defense, not the first: capture is
    disabled at the SDK level in _init_sentry. This walk keeps secrets out of
    the payload even if a stack trace arrives carrying them anyway.

    Two policies run in the same walk. A value under a sensitive *key* is
    replaced wholesale. Every string *leaf* additionally goes through
    _scrub_text, which redacts secret-shaped spans in place -- so a credential
    interpolated into a string, which no key names, is caught too:
    ``logger.error("failed for %s", token)`` does not egress the token.
    That closes log message text (``logentry``), exception strings
    (``exception.values[].value``), breadcrumb messages and everything else
    the walk reaches for free.

    The two policies differ in kind. Key matching is exact: nothing under a
    sensitive key escapes. Value matching is best-effort -- it recognises the
    secrets this process holds (including the password inside a configured
    connection string), Bearer values, values under a sensitive label, and
    OAuth material by shape. It is a backstop for the credential
    someone interpolates into a message, not a licence to do so; prefer
    ``extra={"token": token}``, which the exact pass covers.

    Known bound: this governs the Sentry egress only. The same interpolated
    secret still reaches stderr and the platform log store through the ordinary
    logging handlers, which this hook is not in the path of.

    An event made from a report_failure line is dropped instead: report_failure
    sends that failure itself, stack included.
    """
    if sent_separately(hint):
        return None

    def _redact(obj):
        if isinstance(obj, dict):
            return {
                k: (_SENTRY_REDACTED if _sentry_key_is_sensitive(k) else _redact(v))
                for k, v in obj.items()
            }
        if isinstance(obj, (list, tuple)):
            return [_redact(item) for item in obj]
        # String leaves get the value-level pass. Scrubbing here rather than at
        # an enumerated list of fields is what makes the free-text cover fail
        # closed: a payload field nobody listed is still walked.
        if isinstance(obj, str):
            return _scrub_text(obj)
        return obj

    def _redact_stacktrace(stacktrace):
        if not isinstance(stacktrace, dict):
            return
        frames = stacktrace.get("frames")
        if not isinstance(frames, list):
            return
        for frame in frames:
            if isinstance(frame, dict) and "vars" in frame:
                frame["vars"] = _redact(frame["vars"])

    if not isinstance(event, dict):
        return event

    if "request" in event:
        event["request"] = _redact(event["request"])
    if "extra" in event:
        event["extra"] = _redact(event["extra"])
    if "spans" in event:
        event["spans"] = _redact(event["spans"])
    if "contexts" in event:
        event["contexts"] = _redact(event["contexts"])
    if "breadcrumbs" in event:
        event["breadcrumbs"] = _redact(event["breadcrumbs"])
    # Free-text nodes the walk above is not applied to. logentry carries
    # message, formatted and params, and _redact handles all three shapes --
    # params is record.args, a list or a mapping.
    if "logentry" in event:
        event["logentry"] = _redact(event["logentry"])
    if isinstance(event.get("message"), str):
        event["message"] = _scrub_text(event["message"])

    exception = event.get("exception")
    if isinstance(exception, dict):
        for value in exception.get("values") or []:
            if isinstance(value, dict):
                if isinstance(value.get("value"), str):
                    value["value"] = _scrub_text(value["value"])
                _redact_stacktrace(value.get("stacktrace"))
    _redact_stacktrace(event.get("stacktrace"))

    threads = event.get("threads")
    if isinstance(threads, dict):
        for value in threads.get("values") or []:
            if isinstance(value, dict):
                _redact_stacktrace(value.get("stacktrace"))

    return event


def _init_sentry(config_class):
    """Initialize sentry_sdk if SENTRY_DSN is configured.

    Safe no-op when the DSN is empty (dev, tests, or production with
    Sentry disabled). Imports sentry_sdk lazily so the module is
    optional at install time.
    """
    # Registered before the DSN guard so the scrubber is armed regardless of
    # whether this particular process ends up sending events.
    _register_sentry_secret_values(config_class)

    dsn = getattr(config_class, "SENTRY_DSN", "") or ""
    if not dsn:
        logger.info("Sentry disabled (no SENTRY_DSN configured)")
        return False

    try:
        import sentry_sdk
        from sentry_sdk.integrations.flask import FlaskIntegration
        from sentry_sdk.integrations.logging import LoggingIntegration
        from sentry_sdk.integrations.sqlalchemy import (
            SqlalchemyIntegration,
        )
    except ImportError as e:
        logger.warning("sentry-sdk not installed: %s. Skipping Sentry init.", e)
        return False

    release = getattr(config_class, "SENTRY_RELEASE", "") or None

    sentry_sdk.init(
        dsn=dsn,
        environment=getattr(config_class, "SENTRY_ENVIRONMENT", "production"),
        traces_sample_rate=getattr(config_class, "SENTRY_TRACES_SAMPLE_RATE", 0.0),
        profiles_sample_rate=getattr(config_class, "SENTRY_PROFILES_SAMPLE_RATE", 0.0),
        send_default_pii=False,
        # OAuth codes, token dicts, and credentials live in the frame locals
        # of the token-exchange and refresh paths, which log at ERROR with
        # exc_info. Capturing locals would ship them to a third-party store.
        include_local_variables=False,
        # Request bodies carry what people enter. _strip_pii removes secrets
        # but not names or addresses, so bodies are not sent at all.
        max_request_body_size="never",
        release=release,
        integrations=[
            FlaskIntegration(),
            SqlalchemyIntegration(),
            # Breadcrumbs start at WARNING: _strip_pii removes secrets but
            # not names or addresses, so lower lines are not sent at all.
            LoggingIntegration(
                level=logging.WARNING,
                event_level=logging.WARNING,
            ),
        ],
        before_send=_strip_pii,
        before_send_transaction=_strip_pii,
    )
    logger.info(
        "Sentry initialized (environment=%s)",
        getattr(config_class, "SENTRY_ENVIRONMENT", "production"),
    )
    return True


def _apply_security_headers(app):
    """Protect backend responses with the shared same-origin asset policy."""
    from raccoon.spotify.endpoints import ACCOUNTS_BASE_URL

    @app.after_request
    def set_security_headers(response):
        # Views marked @no_store (fresh reviews and checks) are never reused,
        # including their CSRF, oversize, preflight and unexpected failures.
        if getattr(app.view_functions.get(request.endpoint), "no_store", False):
            response.headers["Cache-Control"] = "no-store"
        # Prevent MIME-type sniffing
        response.headers["X-Content-Type-Options"] = "nosniff"
        # Prevent clickjacking
        response.headers["X-Frame-Options"] = "DENY"
        # Control referrer information leakage
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self'; "
            "img-src 'self' https://*.scdn.co https://*.spotifycdn.com data:; "
            "connect-src 'self' https://*.scdn.co https://*.spotifycdn.com; "
            "font-src 'self'; "
            "object-src 'none'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            f"form-action 'self' {ACCOUNTS_BASE_URL}"
        )

        # HSTS: only in production (development uses HTTP)
        if not app.debug:
            response.headers["Strict-Transport-Security"] = (
                "max-age=31536000; includeSubDomains; preload"
            )

        # No-cache headers for development mode
        if app.debug:
            response.headers["Cache-Control"] = (
                "no-cache, no-store, must-revalidate, public, max-age=0"
            )
            response.headers["Expires"] = 0
            response.headers["Pragma"] = "no-cache"

        return response


# =============================================================================
# App Factory
# =============================================================================

_FORM_MIMETYPES = frozenset({"application/x-www-form-urlencoded", "multipart/form-data"})


class BoundedRequest(Request):
    """Flask's request, with a form body held to MAX_FORM_MEMORY_SIZE.

    The app-wide CSRF check parses the form of every POST before any auth
    check. Werkzeug leaves every body to MAX_CONTENT_LENGTH, which has to fit
    the Workshop's JSON, so a form body is held to the smaller form limit
    here: the app's forms are a few fields, and it takes no uploads.
    """

    @property
    def max_content_length(self) -> int | None:
        limit = super().max_content_length
        form_limit = current_app.config["MAX_FORM_MEMORY_SIZE"] if current_app else None
        if form_limit is not None and self.mimetype in _FORM_MIMETYPES:
            return form_limit if limit is None else min(limit, form_limit)
        return limit

    @max_content_length.setter
    def max_content_length(self, value: int | None) -> None:
        Request.max_content_length.fset(self, value)  # a view can still set its own


def _keep_existing_sqlite_database(app):
    """Continue to use a local database created under the original default filename."""
    if "DATABASE_URL" in os.environ:
        return
    previous_name = {
        "sqlite:///raccoon.db": "shuffify.db",
        "sqlite:///raccoon_dev.db": "shuffify_dev.db",
    }.get(app.config["SQLALCHEMY_DATABASE_URI"])
    if previous_name and (Path(app.instance_path) / previous_name).exists():
        app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{previous_name}"


def create_app(config_name=None):
    """Create the API application."""
    if config_name is None:
        config_name = os.getenv("APP_CONFIG", "production")

    # Ensure config_name is a string
    if not isinstance(config_name, str):
        config_name = "production"  # Default to production if not a string

    logging.basicConfig(
        level=logging.DEBUG if config_name != "production" else logging.INFO
    )
    # Flask-Limiter logs each breach at INFO with its key, the client's
    # address. The app's 429 handler logs the breach without it.
    logging.getLogger("flask-limiter").setLevel(logging.WARNING)

    logger.info("Creating app with config: %s", config_name)

    # Validate required environment variables
    try:
        validate_required_env_vars(config_name)
        logger.info("Environment validation passed")
    except ValueError as e:
        logger.error("Environment validation failed: %s", str(e))
        if config_name == "production":
            raise  # Fail fast in production
        else:
            logger.warning(
                "Continuing in development mode with missing environment variables"
            )

    # Initialize Sentry before Flask so FlaskIntegration can hook
    # the WSGI app on construction.
    _init_sentry(config[config_name])

    app = Flask(__name__, template_folder=None)
    app.request_class = BoundedRequest
    app.config.from_object(config[config_name])
    _keep_existing_sqlite_database(app)

    from raccoon.csrf_origin import CanonicalCsrfOrigin, is_local_http_origin
    from raccoon.edge_origin import EdgeVisitorAddress

    # Trust one level of proxy so request.remote_addr reflects the real client IP.
    public_origin = app.config.get("PUBLIC_ORIGIN", "")
    # A local http origin, outside production, is the site the test harness
    # serves: the browser and the app see the same host, so there is nothing
    # to canonicalize. Any other origin must pass CanonicalCsrfOrigin's checks.
    if public_origin and not (config_name != "production" and is_local_http_origin(public_origin)):
        app.wsgi_app = CanonicalCsrfOrigin(
            app.wsgi_app, public_origin,
            app.config.get("WTF_CSRF_METHODS", {"POST", "PUT", "PATCH", "DELETE"}),
        )
    # Inside ProxyFix, so a request the site's edge forwarded can replace the
    # address ProxyFix sets with the visitor's.
    app.wsgi_app = EdgeVisitorAddress(app.wsgi_app, app.config)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    logger.info("CONFIG_NAME: %s", app.config.get("CONFIG_NAME", config_name))
    from raccoon.services.chat import describe

    logger.info("Conversation: %s", describe(app.config))

    # Initialize extensions
    csrf = CSRFProtect(app)
    global _redis_client, _limiter
    _redis_client = _init_redis(app)
    _init_login_session(app)
    _limiter = _init_limiter(app, _redis_client)
    _init_token_encryption(app)
    _init_database(app)

    # Register blueprints
    from raccoon.routes import api_bp, auth_bp, site_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(site_bp)
    app.register_blueprint(api_bp)

    # Public waitlist POSTs take bounded JSON and check the browser origin.
    csrf.exempt(app.view_functions["api.join_waitlist"])
    csrf.exempt(app.view_functions["api.claim_waitlist_invitation"])
    # Telegram authenticates callbacks with its configured webhook secret and private operator ID.
    csrf.exempt(app.view_functions["api.telegram_waitlist_callback"])
    # The bearer-only agent endpoint reads no cookie; it checks the browser Origin itself.
    csrf.exempt(app.view_functions["site.mcp"])
    # The OAuth token endpoint takes a code or refresh token from a native client and reads no cookie.
    csrf.exempt(app.view_functions["api.agent_oauth_token"])
    # These endpoints accept only an owner CLI bearer. Session views retain CSRF checks.
    csrf.exempt(app.view_functions["api.cli_operation"])
    _apply_rate_limits(app, _limiter)

    # Register global error handlers
    from raccoon.error_handlers import register_error_handlers
    from raccoon.services.blocking_incidents import register_blocking_incidents

    register_blocking_incidents(app)
    register_error_handlers(app)

    from raccoon.request_deadline import register_spotify_deadline

    register_spotify_deadline(app)

    if _limiter is not None:
        from raccoon.routes.playlist_refresh import apply_playlist_refresh_limit

        apply_playlist_refresh_limit(app, _limiter)

    # Register operational CLI commands
    from raccoon.cli import register_cli

    register_cli(app)

    # API construction never starts a scheduler; the worker owns its memory jobs.
    from raccoon.services.schedule_notifications import install_schedule_notifications

    install_schedule_notifications()

    _apply_security_headers(app)

    return app
