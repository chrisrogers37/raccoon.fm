"""
Flask routes package for raccoon.fm.

This module handles HTTP requests and responses only.
All business logic is delegated to the services layer.

Feature modules register JSON endpoints on ``api_bp``, OAuth endpoints
on ``auth_bp``, and health on ``site_bp``.
"""

import functools
import logging
from typing import Optional
from urllib.parse import urlsplit

from flask import (
    Blueprint,
    current_app,
    g,
    jsonify,
    request,
    session,
)
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from raccoon.enums import ConnectionStatus
from raccoon.error_handlers import (
    format_validation_error,
    json_error_response,
)
from raccoon.routes.spotify_reads import run_with_read_limit
from raccoon.services import (
    AuthenticationError,
    AuthService,
    SpotifyAppBroken,
    SpotifyNotConnected,
)
from raccoon.services.credential_refresher import refresh_unavailable
from raccoon.services.live_operation_service import preflight_error_code
from raccoon.services.live_review_context import context_rejected
from raccoon.services.state_service import PLAYLIST_STATES_KEY
from raccoon.spotify.credentials import credentials_for
from raccoon.spotify.exceptions import spotify_failure_of

logger = logging.getLogger(__name__)
api_bp = Blueprint("api", __name__, url_prefix="/api")
auth_bp = Blueprint("auth", __name__)
site_bp = Blueprint("site", __name__)


# =============================================================================
# Helper Functions (shared across all route modules)
# =============================================================================


# The keys a session token carries a refresh token under, plaintext or encrypted. The session keeps none.
_SESSION_REFRESH_KEYS = frozenset({"refresh_token", "encrypted_refresh_token"})
_PLAYLIST_GRANT_GENERATION = "playlist_grant_generation"

# Who signed in: the person, their Google subject and their workspace. The
# Google callback writes all three.
IDENTITY_KEYS = ("user_id", "google_sub", "workspace_id")


def get_db_workspace(*, allow_paused=False):
    """The session's workspace, read once per request, or None when nobody is signed in.

    Its person (``workspace.user``) and Spotify connection
    (``workspace.spotify_connection``) are loaded with it. The session's person
    must be the one who signed in: the person must still hold the Google
    subject the session stored, and the workspace must be theirs. A session
    that fails either is signed out.

    The session keeps no refresh token: one a session still carries is
    dropped here, on its next request.

    A database error reading the workspace raises ``SpotifyRefreshUnavailable``,
    which is transient: the session is not signed out.
    """
    if "session_workspace" in g:
        return _available_workspace(g.session_workspace, allow_paused)
    token = session.get("spotify_token")
    if isinstance(token, dict) and not _SESSION_REFRESH_KEYS.isdisjoint(token):
        session["spotify_token"] = {key: value for key, value in token.items() if key not in _SESSION_REFRESH_KEYS}
    workspace = None
    user_id, google_sub, workspace_id = (session.get(key) for key in IDENTITY_KEYS)
    if user_id is not None or google_sub is not None or workspace_id is not None:
        from raccoon.models.db import db
        from raccoon.services.account_closure import SESSION_EPOCH_KEY, epoch_of, lifecycle_for

        try:
            found = _load_workspace(workspace_id) if isinstance(workspace_id, int) else None
            if found is not None and found.user_id == user_id and google_sub and found.user.google_sub == google_sub:
                lifecycle = lifecycle_for(db.session, user_id)
                if session.get(SESSION_EPOCH_KEY) == epoch_of(lifecycle):
                    workspace = found
        except SQLAlchemyError as error:
            # The same transient refusal as a refresh that can't reach the stored token.
            raise refresh_unavailable(error, None) from error
        if workspace is None:
            session.clear()
        else:
            _bind_session_playlist_state(workspace.spotify_connection)
    g.session_workspace = workspace
    return _available_workspace(workspace, allow_paused)


def _bind_session_playlist_state(connection):
    """Discard browser playlist state and the access token when consent changes."""
    generation = connection.control_generation if connection and connection.encrypted_refresh_token else None
    if generation != session.get(_PLAYLIST_GRANT_GENERATION, 0):
        session.pop(PLAYLIST_STATES_KEY, None)
        session.pop("external_playlist_history", None)
        session.pop("spotify_token", None)
        if generation:
            session[_PLAYLIST_GRANT_GENERATION] = generation
        else:
            session.pop(_PLAYLIST_GRANT_GENERATION, None)


def _available_workspace(workspace, allow_paused):
    if workspace is not None and (workspace.user.is_active or allow_paused):
        return workspace
    return None


def _load_workspace(workspace_id):
    """The workspace with its person and Spotify connection, or None."""
    from sqlalchemy.orm import joinedload

    from raccoon.models.db import Workspace, db

    return db.session.get(
        Workspace, workspace_id, options=[joinedload(Workspace.user), joinedload(Workspace.spotify_connection)]
    )


@auth_bp.teardown_app_request
def _forget_session_workspace(error):
    # The workspace is read once per request. An app context a caller pushed
    # can span several requests, so the cached one ends with its request.
    g.pop("session_workspace", None)


def usable_connection(workspace):
    """The workspace's Spotify connection when it can act, else None.

    It can act while its status is ok, which only a successful connect sets,
    with the account and its refresh token stored. A saved app that has not
    connected yet is unchecked, and holds no refresh token.
    """
    connection = workspace.spotify_connection
    if connection is None or connection.status != ConnectionStatus.OK:
        return None
    return connection


def connected_workspace():
    """The session's workspace while its Spotify connection can act.

    None when nobody is signed in. A signed-in person whose workspace has no
    usable connection gets ``SpotifyNotConnected``: a 401 whose error_code is
    spotify_not_connected, or spotify_app_broken (``SpotifyAppBroken``) while
    the connection is broken, so an open page reads the session again.
    """
    workspace = get_db_workspace()
    if workspace is not None and usable_connection(workspace) is None:
        connection = workspace.spotify_connection
        if connection is not None and connection.status == ConnectionStatus.BROKEN:
            raise SpotifyAppBroken()
        raise SpotifyNotConnected()
    return workspace


def signed_in_and_connected() -> bool:
    """Whether a person is signed in and their workspace's Spotify connection can act."""
    workspace = get_db_workspace()
    return workspace is not None and usable_connection(workspace) is not None


def require_auth():
    """
    Get an authenticated Spotify API client for the session's workspace, or None.

    None when nobody is signed in; ``SpotifyNotConnected`` when the workspace
    has no usable Spotify connection (``connected_workspace``). The client
    acts as the connection's account and refreshes from the refresh token
    stored on it. The session's access token is a cache, used only while it
    was issued for this connection's current credentials; without one the
    client gets a new one from the stored refresh token. When the stored token
    can't be reached just now, ``SpotifyRefreshUnavailable`` passes through:
    it is not "signed out". A refresh Spotify refuses raises its typed failure
    (``spotify_failure_of``), which has marked the connection broken and is
    answered as spotify_app_broken.

    Returns:
        SpotifyAPI if authenticated, None otherwise.
    """
    workspace = connected_workspace()
    if workspace is None:
        return None
    connection = workspace.spotify_connection
    try:
        return AuthService.get_authenticated_api(
            credentials_for(connection), session.get("spotify_token"), connection=connection
        )
    except AuthenticationError as error:
        failure = spotify_failure_of(error)
        if failure is not None:
            raise failure
        return None


def public_url(path: str) -> Optional[str]:
    """``path`` at the site's browser-facing origin: PUBLIC_ORIGIN's scheme, host and port.

    None when no public origin is configured, as in development.
    """
    parts = urlsplit((current_app.config.get("PUBLIC_ORIGIN") or "").strip())
    if not parts.scheme or not parts.hostname:
        return None
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    port = f":{parts.port}" if parts.port is not None else ""
    return f"{parts.scheme}://{host}{port}{path}"


def spotify_redirect_url() -> Optional[str]:
    """The Spotify callback every workspace's app sends the browser back to.

    The URL a person registers with their Spotify app, and the one the
    authorize URL and the code exchange send. None without a public origin.
    """
    return public_url("/spotify/callback")


def json_error(message: str, status_code: int = 400) -> tuple:
    """Return a JSON error response.

    Delegates to `error_handlers.json_error_response` so the error envelope
    is constructed in exactly one place. Both names exist because they
    serve different layers -- routes default to 400, the global handlers
    always know their status -- but the payload shape is defined once.
    """
    return json_error_response(message, status_code)


def json_success(message: str, **extra) -> dict:
    """Return a JSON success response."""
    return jsonify({
        "success": True,
        "message": message,
        "category": "success",
        **extra,
    })


def validate_json(schema_class):
    """
    Parse and validate the JSON request body against a Pydantic schema.

    Returns:
        (parsed_model, None) on success.
        (None, error_response_tuple) on failure.

    Usage::

        parsed, err = validate_json(MySchema)
        if err:
            return err
        # use parsed.field ...
    """
    data = request.get_json(silent=True)
    if not data:
        return None, json_error(
            "Request body must be JSON.", 400
        )
    if not isinstance(data, dict):
        return None, json_error("Request body must be a JSON object.", 400)

    try:
        return schema_class(**data), None
    except ValidationError as e:
        return None, json_error(
            f"Validation error: {format_validation_error(e)}",
            400,
        )


def _run_signed_in_view(view, preflight_error, *args, **kwargs):
    """End a busy manual or automatically authenticated Spotify read before view fallbacks."""
    from raccoon.models.db import db
    from raccoon.spotify.dispatch_guard import SpotifyDispatchBusyCancel, cancel_request_when_busy

    try:
        with cancel_request_when_busy():
            return run_with_read_limit(view, preflight_error, *args, **kwargs)
    except SpotifyDispatchBusyCancel as cancel:
        db.session.rollback()
        raise cancel.busy


def require_auth_and_db(f=None, *, on_preflight_error=None, parse_body=None):
    """
    Decorator that enforces database availability, a signed-in person and a
    Spotify connection that can act.

    Checks performed in order:
    1. is_db_available() -- returns 503 if DB is down
    2. connected_workspace() -- returns 401 if nobody is signed in, and
       raises SpotifyNotConnected (401 spotify_not_connected, or
       spotify_app_broken while it is broken) if the workspace's Spotify
       connection can't act
    3. parse_body(), when given -- returns its error response
    4. require_auth() -- returns 401 if no client can be built

    An optional ``parse_body`` returns (body, error response). It runs for a
    signed-in, connected session before the client is constructed, which may
    refresh a Spotify token over the network. Pass the accepted body to the view.

    Injects ``api`` (SpotifyAPI) and ``workspace`` (Workspace model)
    as keyword arguments to the wrapped function.

    ``on_preflight_error(message, status_code)`` optionally formats these
    gate failures and a refused Spotify data read.

    A Spotify request that finds the workspace busy ends the view, through any
    ``except Exception`` in it, with the app's busy answer (503 with
    Retry-After); the view's database session is rolled back first. A part of
    a view that is optional catches ``SpotifyDispatchBusyCancel`` to go on
    without it.

    Usage::

        @api_bp.route("/endpoint")
        @require_auth_and_db
        def my_route(api=None, workspace=None):
            # api and workspace are guaranteed non-None here
            ...
    """
    if f is None:
        return functools.partial(
            require_auth_and_db, on_preflight_error=on_preflight_error, parse_body=parse_body
        )
    preflight_error = on_preflight_error or json_error

    @functools.wraps(f)
    def decorated_function(*args, **kwargs):
        from raccoon import is_db_available

        if not is_db_available():
            return preflight_error("Database is unavailable.", 503)
        workspace = connected_workspace()
        if workspace is None:
            return preflight_error("Please log in first.", 401)

        if parse_body is not None:
            body, error = parse_body()
            if error is not None:
                return error
            kwargs["body"] = body

        api = require_auth()
        if not api:
            return preflight_error("Please log in first.", 401)

        kwargs["api"] = api
        kwargs["workspace"] = workspace

        # The authenticated client guards its own transport. The view may
        # also read public Spotify embed pages through a separate client.
        from raccoon.services.workspace_control import require_current_grant, reserve_grant_dispatch
        from raccoon.spotify.dispatch_guard import guard_spotify_dispatch, guard_spotify_wire

        connection = workspace.spotify_connection
        grant = (connection.id, connection.credential_generation, getattr(connection, "control_generation", 0))
        check = functools.partial(require_current_grant, *grant)
        reserve = functools.partial(reserve_grant_dispatch, workspace.id, *grant)
        with guard_spotify_dispatch(
            check, under_lock=lambda storage: require_current_grant(*grant, storage=storage),
        ), guard_spotify_wire(reserve):
            return _run_signed_in_view(f, preflight_error, *args, **kwargs)

    return decorated_function


def require_session_and_db(view=None, *, on_preflight_error=None):
    """Authorize queue requests from the session and database without Spotify I/O.

    The person must be signed in and their workspace's Spotify connection able
    to act (``connected_workspace``); no access token is needed, since the
    worker refreshes from the stored refresh token.
    """
    if view is None:
        return functools.partial(require_session_and_db, on_preflight_error=on_preflight_error)
    preflight_error = on_preflight_error or json_error

    @functools.wraps(view)
    def authorized(*args, **kwargs):
        from raccoon import is_db_available

        if not is_db_available():
            return preflight_error("Database is unavailable.", 503)
        workspace = connected_workspace()
        if workspace is None:
            return preflight_error("Please log in first.", 401)
        return _run_signed_in_view(view, preflight_error, *args, workspace=workspace, **kwargs)

    return authorized


def json_reply(reply):
    """A service's ``(payload, status)`` or ``(payload, status, headers)`` reply as a JSON response."""
    payload, status_code, *headers = reply
    return (jsonify(payload), status_code, *headers)


def context_preflight(kind="live_context"):
    """``on_preflight_error`` for a read-only review: it changed nothing and may be loaded again."""

    def preflight(message, status_code):
        return json_reply(context_rejected(
            preflight_error_code(status_code), status_code, message,
            retryable=status_code in (401, 429, 503), kind=kind,
        ))

    return preflight


def no_store(view):
    """Mark a view whose every response, errors included, must not be cached.

    The app's after_request hook sends ``Cache-Control: no-store`` for marked
    views, so CSRF, oversize, preflight and unexpected failures are covered too.
    Apply it between ``@api_bp.route`` and the view's other decorators.
    """
    view.no_store = True
    return view


def log_activity(
    workspace_id: int,
    activity_type,
    description: str,
    **kwargs,
) -> None:
    """
    Log a user activity. Never raises -- failures are logged as warnings.

    This is a convenience wrapper around ActivityLogService.log() that
    silences exceptions so activity logging never disrupts route handlers.

    Args:
        workspace_id: The internal database workspace ID.
        activity_type: An ActivityType enum value.
        description: Human-readable description of the action.
        **kwargs: Additional keyword args passed to ActivityLogService.log()
            (e.g., playlist_id, playlist_name, metadata).
    """
    try:
        from raccoon.services.activity_log_service import (
            ActivityLogService,
        )
        ActivityLogService.log(
            workspace_id=workspace_id,
            activity_type=activity_type,
            description=description,
            **kwargs,
        )
    except Exception as e:
        logger.warning("Activity logging failed: %s", e)


def load_schedule_context(workspace):
    """
    Load upstream sources and playlist pairs for schedule forms.

    Returns (upstream_sources_map, pairs_by_playlist) with graceful
    fallback to empty dicts if DB queries fail.
    """
    from raccoon.services import (
        PlaylistPairService,
        UpstreamSourceService,
    )

    upstream_sources_map = {}
    try:
        sources = (
            UpstreamSourceService
            .list_all_sources_for_workspace(
                workspace.id
            )
        )
        for src in sources:
            tid = src.target_playlist_id
            if tid not in upstream_sources_map:
                upstream_sources_map[tid] = []
            upstream_sources_map[tid].append(
                src.to_dict()
            )
    except Exception as e:
        logger.warning(
            "Could not load upstream sources: %s",
            e,
        )

    pairs_by_playlist = {}
    try:
        pairs = PlaylistPairService.get_pairs_for_workspace(
            workspace.id
        )
        pairs_by_playlist = {
            p.production_playlist_id: p.to_dict()
            for p in pairs
        }
    except Exception as e:
        logger.warning(
            "Could not load playlist pairs: %s",
            e,
        )

    return upstream_sources_map, pairs_by_playlist


# =============================================================================
# Import route modules to register their routes on the Blueprint.
# These must be at the bottom to avoid circular imports.
# =============================================================================

from raccoon.routes import (  # noqa: E402, F401
    account,
    activity_email,
    activity_feed,
    agent_connections,
    agent_oauth,
    chat,
    contexts,
    core,
    mcp,
    operations,
    owner,
    owner_cleanup,
    owner_continuations,
    playlist_pairs,
    playlist_preferences,
    playlist_setup,
    playlists,
    raid_panel,
    routines,
    schedules,
    settings,
    shuffle,
    snapshots,
    spotify_app,
    track_locks,
    waitlist,
    workshop,
)
