"""
Sign-in, Spotify connect, logout and process health routes.
"""

import hmac
import logging
import re
import secrets
import time
from datetime import datetime, timezone
from functools import partial

from flask import (
    current_app,
    jsonify,
    redirect,
    request,
    session,
)
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from raccoon.enums import ActivityType, BrokenReason, ConnectionStatus
from raccoon.models.db import SpotifyConnection, db
from raccoon.routes import (
    auth_bp,
    get_db_workspace,
    log_activity,
    no_store,
    site_bp,
    spotify_redirect_url,
)
from raccoon.routes.waitlist import INVITATION_COOKIE, invitation_cookie_options
from raccoon.services import (
    AuthService,
    LoginHistoryService,
    UserService,
    UserServiceError,
    account_closure,
    agent_oauth,
    google_oidc,
)
from raccoon.services.auth_notice import (
    CONNECT_NOTICE,
    CONNECT_NOTICE_CODES,
    GOOGLE_SIGN_IN,
    stored_notice,
)
from raccoon.services.blocking_incidents import BlockingIncident, report_blocking_incident
from raccoon.services.spotify_connect_flow import ATTEMPT_TTL_SECONDS, SpotifyConnectFlow, staged_app
from raccoon.services.spotify_connection_health import ConnectionRef, SpotifyConnectionHealth
from raccoon.services.user_service import (
    GoogleInvitationRequired,
    SpotifyAccountInUse,
    SpotifyAppInUse,
    SpotifyConnectionChanged,
    StaleGoogleReturn,
    WrongSpotifyAccount,
    connection_version,
)
from raccoon.services.workspace_control import (
    can_start_connect,
    read_control,
    require_current_attempt,
    require_current_grant,
    reserve_attempt_dispatch,
    reserve_grant_dispatch,
)
from raccoon.spotify.auth import code_challenge, new_code_verifier
from raccoon.spotify.credentials import SpotifyCredentials, credentials_for
from raccoon.spotify.dispatch_guard import (
    SpotifyDispatchBlocked,
    SpotifyDispatchBusy,
    guard_spotify_dispatch,
    guard_spotify_wire,
)
from raccoon.spotify.exceptions import (
    SpotifyAppRejected,
    SpotifyAppUnavailable,
    SpotifyGrantRevoked,
    SpotifyUserNotAllowed,
)

logger = logging.getLogger(__name__)

# RFC 6749's authorization error codes (4.1.2.1). The callback logs an error
# value Spotify returned only when it is one of these: the rest of the query
# is whatever the browser sent.
_AUTHORIZATION_ERRORS = frozenset(
    {
        "invalid_request",
        "unauthorized_client",
        "access_denied",
        "unsupported_response_type",
        "invalid_scope",
        "server_error",
        "temporarily_unavailable",
    }
)
_BLOCKING_AUTHORIZATION_ERRORS = frozenset({"unauthorized_client", "server_error", "temporarily_unavailable"})

# The connect notice for each failure the connect callback sorts; any other
# failure is authentication_failed.
_CONNECT_FAILURE_NOTICES = (
    (SpotifyGrantRevoked, "oauth_failed"),
    (SpotifyAppRejected, "spotify_app_rejected"),
    (SpotifyUserNotAllowed, "spotify_user_not_allowed"),
    (SpotifyConnectionChanged, "invalid_state"),
    (SpotifyDispatchBlocked, "invalid_state"),
    (SpotifyDispatchBusy, "invalid_state"),
    (WrongSpotifyAccount, "wrong_spotify_account"),
    (SpotifyAccountInUse, "spotify_account_in_use_elsewhere"),
    (SpotifyAppInUse, "app_in_use_elsewhere"),
)


def _auth_notice(code, flow):
    """Store one authored notice of a flow for the session API."""
    notice = stored_notice(code, flow)
    if notice is not None:
        session["auth_notice"] = notice


def _state_matches(stored, returned):
    """Whether the state a provider returned is the one stored, compared as UTF-8 bytes.

    compare_digest raises TypeError on a str that is not ASCII, so any value,
    however odd, is a refusal and never a 500.
    """
    return (
        isinstance(stored, str)
        and bool(stored)
        and hmac.compare_digest(stored.encode(), (returned or "").encode())
    )


def _mark_broken(connection, failure, generation, control_generation, store, version):
    """Mark a connection that has connected before broken, when Spotify refused its app.

    A reconnect goes through the connection's own app, so ``invalid_client``
    at the code exchange means what it means on any other call. No other
    failure marks anything: ``invalid_grant`` at the exchange is a code that
    expired or was used, and "not registered" at the profile read is about
    the account that has just authorized, which need not be the stored one.
    ``generation`` is the one the connect started from.

    Returns:
        Whether the connection is now broken.
    """
    if not isinstance(failure, SpotifyAppRejected):
        return False
    try:
        return SpotifyConnectionHealth.mark_broken(
            connection, BrokenReason.APP_REJECTED, generation, control_generation=control_generation,
            attempt_is_current=lambda storage: store.lock_and_check(storage, version),
        )
    except Exception as error:
        logger.warning(
            "The Spotify connection of workspace %s could not be marked broken (%s)",
            connection.workspace_id,
            type(error).__name__,
        )
        return False


def _connect_notice(store, version, code, status, *, allow_pending=False):
    """Publish an outcome only while its flow is still current."""
    if code not in CONNECT_NOTICE_CODES:
        raise ValueError(f"{code!r} is not a connect notice")
    try:
        with store.locked() as flow:
            if (
                flow.get("version") == version
                and (allow_pending or "attempt" not in flow)
                and (code != "invalid_state" or CONNECT_NOTICE not in flow)
            ):
                flow[CONNECT_NOTICE] = code
                store.write(flow)
    except Exception as error:
        logger.warning("Spotify connect notice could not be saved (%s)", type(error).__name__)
    return redirect("/setup/problem" if status == ConnectionStatus.BROKEN else "/setup/4")


def _retire_spotify_flow():
    """Discard the old SID's attempt before clearing or rotating the login."""
    workspace_id = session.get("workspace_id")
    if workspace_id is None:
        return
    try:
        store = SpotifyConnectFlow(workspace_id)
        with store.locked():
            store.write({})
    except Exception as error:
        logger.warning("Spotify authorization could not be cleared (%s)", type(error).__name__)


def _connect_redirect_url():
    """The Spotify callback URL that the authorize URL and the code exchange send.

    Raises:
        SpotifyAppUnavailable: If the site has no public origin, so there is
            no callback for Spotify to send the browser back to.
    """
    redirect_uri = spotify_redirect_url()
    if redirect_uri is None:
        raise SpotifyAppUnavailable("No public origin is set for the Spotify callback")
    return redirect_uri


def _log_oauth_error(flow, error):
    code = error if error in _AUTHORIZATION_ERRORS else "other"
    logger.warning("%s returned an authorization error: %s", flow, code)


def _callback_refusal(flow):
    """The refusal for an error or a missing code that a provider returned, or None."""
    error = request.args.get("error")
    if error:
        _log_oauth_error(flow, error)
        return "access_denied" if error == "access_denied" else "oauth_failed"
    if not request.args.get("code"):
        # INFO, not ERROR: Sentry records WARNING and up, and anyone can send one.
        logger.info("No authorization code in the %s callback", flow)
        return "missing_code"
    return None


# =============================================================================
# Process Health
# =============================================================================


@site_bp.route("/health")
def health():
    """Health check for Docker, Railway's deploy check and monitoring.

    Answers 200 when the database answers a query and 503 when it does not.
    """
    from raccoon import is_db_available

    db_healthy = is_db_available()

    return (
        jsonify(
            {
                "status": "healthy" if db_healthy else "degraded",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ),
        200 if db_healthy else 503,
    )


# =============================================================================
# Sign-in with Google
# =============================================================================


@auth_bp.route("/login")
@no_store
def login():
    """Start Google sign-in.

    Signing in replaces the session, so, as with logout, another site must not
    start it: a request marked Sec-Fetch-Site: cross-site goes back to the home
    page and leaves the session unchanged. The state is kept under its own
    session key, ``google_state``, and the nonce is derived from it, so the
    Spotify connect flow can neither consume nor overwrite it.
    """
    if request.headers.get("Sec-Fetch-Site") == "cross-site":
        return redirect("/")
    if not request.args.get("legal_consent"):
        _auth_notice("consent_required", GOOGLE_SIGN_IN)
        return redirect("/")
    client_id = current_app.config.get("GOOGLE_CLIENT_ID")
    redirect_uri = current_app.config.get("GOOGLE_REDIRECT_URI")
    if not client_id or not redirect_uri:
        logger.error("Login error: Google sign-in is not configured")
        report_blocking_incident(BlockingIncident.SIGN_IN_UNAVAILABLE)
        _auth_notice("login_failed", GOOGLE_SIGN_IN)
        return redirect("/")

    state = f"{account_closure.utcnow().isoformat()}|{secrets.token_urlsafe(32)}"
    session["google_state"] = state
    destination = request.args.get("next", "")
    session.pop("google_activity_return", None)
    selected_run = re.fullmatch(r"/activity\?execution_id=([1-9][0-9]{0,9})", destination)
    if (selected_run and int(selected_run[1]) <= 2_147_483_647) or re.fullmatch(
        r"/activity(?:#(?:entry|incident|run)-[1-9][0-9]{0,9}|/runs/[A-Za-z0-9_-]{32})?", destination
    ):
        session["google_activity_return"] = {"state": state, "path": destination}
    session.pop("google_agent_return", None)
    agent_ref = destination[len("agent-"):] if destination.startswith("agent-") else None
    pending = (session.get(agent_oauth.PENDING_KEY) or {}).get(agent_ref)
    if pending and agent_oauth.available():
        # The pending request crosses the session rotation inside the sign-in state, like the activity return.
        session["google_agent_return"] = {"state": state, "ref": agent_ref, "pending": pending}
    if destination == "waitlist":
        session["google_waitlist_return"] = state
    else:
        session.pop("google_waitlist_return", None)
    invitation_token = request.cookies.get(INVITATION_COOKIE)
    if invitation_token:
        session["google_invitation"] = {"state": state, "token": invitation_token}
    else:
        session.pop("google_invitation", None)
    logger.debug("Redirecting to Google")
    response = redirect(
        google_oidc.authorization_url(
            client_id=client_id, redirect_uri=redirect_uri, state=state
        )
    )
    if invitation_token is not None:
        response.delete_cookie(INVITATION_COOKIE, **invitation_cookie_options())
    return response


def _lock_signed_in_account(user_id, account_epoch):
    """Lock the account if it is still the one that signed in, else roll back."""
    if not account_closure.lock_active_session(db.session, user_id, account_epoch):
        db.session.rollback()
        return False
    return True


@auth_bp.route("/auth/google/callback")
@no_store
def google_callback():
    """Finish Google sign-in.

    ``google_state`` is taken out of the session first, whatever the outcome:
    a state is used once. The person is found by their Google subject, or
    created with a first workspace, in a transaction that commits before the
    session changes, so a failed sign-in leaves the session as it was. Then
    the session is cleared, its ID regenerated, and the person, their
    Google subject and their first workspace written to it. Login history and
    activity are best effort, and name the person by internal id only.
    """
    activity_return = session.pop("google_activity_return", None)
    agent_return = session.pop("google_agent_return", None)
    waitlist_return = session.pop("google_waitlist_return", None)
    stored_state = session.pop("google_state", None)
    invitation = session.pop("google_invitation", None)
    session.modified = True
    valid_state = _state_matches(stored_state, request.args.get("state"))
    refusal = _callback_refusal("Google")
    if refusal is not None:
        if valid_state and request.args.get("error") in _BLOCKING_AUTHORIZATION_ERRORS:
            report_blocking_incident(BlockingIncident.SIGN_IN_UNAVAILABLE)
        _auth_notice(refusal, GOOGLE_SIGN_IN)
        return redirect("/")
    if not valid_state:
        logger.error("Google sign-in state mismatch: possible CSRF attack")
        _auth_notice("invalid_state", GOOGLE_SIGN_IN)
        return redirect("/")

    config = current_app.config
    try:
        id_token = google_oidc.exchange_code(
            code=request.args["code"],
            redirect_uri=config.get("GOOGLE_REDIRECT_URI"),
            client_id=config.get("GOOGLE_CLIENT_ID"),
            client_secret=config.get("GOOGLE_CLIENT_SECRET"),
        )
        identity = google_oidc.verify_id_token(
            google_oidc.decode_id_token(id_token),
            client_id=config.get("GOOGLE_CLIENT_ID"),
            nonce=google_oidc.nonce_for(stored_state),
        )
    except google_oidc.GoogleSignInRefused as refused:
        if refused.provider_unavailable:
            report_blocking_incident(BlockingIncident.SIGN_IN_UNAVAILABLE)
        logger.warning("Google sign-in refused: %s", refused.reason)
        _auth_notice("oauth_failed", GOOGLE_SIGN_IN)
        return redirect("/")

    try:
        started_at = (
            datetime.fromisoformat(stored_state.split("|", 1)[0]) if "|" in stored_state else None
        )
        token = invitation["token"] if invitation and _state_matches(invitation["state"], stored_state) else None
        result = UserService.sign_in_with_google(
            identity, oauth_return=True, started_at=started_at, invitation_token=token,
        )
        workspace_id = result.workspace.id
        user_id = result.workspace.user_id
    except (StaleGoogleReturn, ValueError):
        _auth_notice("invalid_state", GOOGLE_SIGN_IN)
        return redirect("/")
    except GoogleInvitationRequired:
        _auth_notice("invitation_required", GOOGLE_SIGN_IN)
        return redirect("/signin?error=claim_refused" if token else "/signin?error=not_admitted")
    except (UserServiceError, SQLAlchemyError) as error:
        db.session.rollback()
        logger.error("Failed to save the sign-in: %s", type(error).__name__)
        report_blocking_incident(BlockingIncident.SIGN_IN_UNAVAILABLE)
        _auth_notice("authentication_failed", GOOGLE_SIGN_IN)
        return redirect("/")
    _retire_spotify_flow()
    session.clear()
    # Flask-Session only rotates a nonempty session. Set the onboarding flag
    # first so rotation also works when google_state was the sole entry.
    # Identity is written only after rotation succeeds.
    session["is_new_user"] = result.is_new
    current_app.session_interface.regenerate(session)
    session["user_id"] = user_id
    session["google_sub"] = identity.sub
    session["workspace_id"] = workspace_id
    if result.account_epoch is not None:
        session[account_closure.SESSION_EPOCH_KEY] = result.account_epoch
    if result.paused:
        return redirect("/settings")
    previous = result.previous_login_at
    session["previous_login_at"] = previous.isoformat() if previous else None

    try:
        if not _lock_signed_in_account(user_id, result.account_epoch):
            session.clear()
            return redirect("/")
        LoginHistoryService.record_login(
            user_id=user_id,
            request=request,
            session_id=getattr(session, "sid", None),
            login_type="oauth_initial",
        )
    except Exception as error:
        db.session.rollback()
        # Login history failure should NOT block login
        logger.warning("Failed to record login history (%s)", type(error).__name__)

    try:
        if not _lock_signed_in_account(user_id, result.account_epoch):
            session.clear()
            return redirect("/")
        log_activity(
            workspace_id=workspace_id,
            activity_type=ActivityType.LOGIN,
            description="Signed in with Google",
        )
    except SQLAlchemyError as error:
        db.session.rollback()
        logger.warning("Failed to prepare login activity (%s)", type(error).__name__)
    logger.info("User %s authenticated successfully", user_id)
    if waitlist_return == stored_state and identity.sub in config["WAITLIST_OPERATOR_SUBJECTS"]:
        return redirect("/ops/waitlist")
    if activity_return and activity_return["state"] == stored_state:
        return redirect(activity_return["path"])
    if agent_return and agent_return["state"] == stored_state and agent_oauth.available():
        session[agent_oauth.PENDING_KEY] = {agent_return["ref"]: agent_return["pending"]}
        return redirect(f"/settings/agent-connections/authorize?request={agent_return['ref']}")
    return redirect("/")


# =============================================================================
# Connecting Spotify, through the workspace's own Spotify app
# =============================================================================


@auth_bp.route("/spotify/connect")
def spotify_connect():
    """Start PKCE for the staged app or reconnect through the confirmed one."""
    if request.headers.get("Sec-Fetch-Site") == "cross-site":
        return redirect("/")
    workspace = get_db_workspace()
    if workspace is None:
        return redirect("/")
    control = read_control(db.session, workspace.id)
    if not can_start_connect(db.session, workspace.id, control):
        return redirect("/")
    store = SpotifyConnectFlow(workspace.id)
    state = secrets.token_urlsafe(32)
    verifier = new_code_verifier()
    version = None
    try:
        with store.locked() as flow:
            version = flow.get("version")
            previous_client_id, generation = connection_version(workspace.spotify_connection)
            candidate = staged_app(flow)
            client_id = candidate["client_id"] if candidate else previous_client_id
            if not client_id:
                return redirect("/setup/3")
            # Building the URL is local. Never hold this lock for token or profile calls.
            auth_url = AuthService.get_auth_url(
                SpotifyCredentials(client_id),
                state=state,
                code_challenge=code_challenge(verifier),
                redirect_uri=_connect_redirect_url(),
            )
            expires_at = candidate["expires_at"] if candidate else time.time() + ATTEMPT_TTL_SECONDS
            flow.update(version=state, expires_at=expires_at, attempt={
                "state": state,
                "verifier": verifier,
                "client_id": client_id,
                "previous_client_id": previous_client_id,
                "credential_generation": generation,
                **({"account_epoch": session[account_closure.SESSION_EPOCH_KEY]}
                   if account_closure.SESSION_EPOCH_KEY in session else {}),
                **({"control_generation": control.generation} if control.generation else {}),
            })
            flow.pop(CONNECT_NOTICE, None)
            if candidate is None:
                flow.pop("candidate", None)
            store.write(flow)
    except Exception as error:
        logger.warning("Spotify connect could not start (%s)", type(error).__name__)
        report_blocking_incident(BlockingIncident.SPOTIFY_UNAVAILABLE)
        return _connect_notice(store, version, "authentication_failed", None, allow_pending=True)
    logger.debug("Redirecting to Spotify")
    return redirect(auth_url)


@auth_bp.route("/spotify/callback")
def spotify_callback():
    """Consume a PKCE attempt once, then claim it only if it stayed current."""
    workspace = get_db_workspace()
    if workspace is None:
        return redirect("/")
    workspace_id = workspace.id
    store = SpotifyConnectFlow(workspace_id)
    version, status = None, None
    try:
        with store.locked() as flow:
            pending = flow.get("attempt")
            version = flow.get("version")
            candidate = staged_app(flow)
            connection = workspace.spotify_connection
            connection_ref = ConnectionRef(connection.id, workspace_id) if connection is not None else None
            credential_control_generation = connection.control_generation if connection is not None else None
            status = connection.status if connection is not None and not candidate else None
            previous_client_id, generation = connection_version(connection)
            client_id = candidate["client_id"] if candidate else previous_client_id
            matching_state = pending and _state_matches(pending.get("state"), request.args.get("state"))
            if matching_state:
                del flow["attempt"]
                store.write(flow)
            valid = (
                matching_state
                and client_id
                and flow["expires_at"] > time.time()
                and isinstance(pending.get("verifier"), str)
                and pending["client_id"] == client_id
                and pending["previous_client_id"] == previous_client_id
                and pending["credential_generation"] == generation
                and pending.get("account_epoch") == session.get(account_closure.SESSION_EPOCH_KEY)
            )
    except Exception as error:
        logger.warning("Spotify connect state could not be read (%s)", type(error).__name__)
        report_blocking_incident(BlockingIncident.SPOTIFY_UNAVAILABLE)
        return _connect_notice(store, version, "authentication_failed", status)
    if not valid:
        logger.warning("Spotify connect refused for workspace %s: the state does not match", workspace_id)
        return _connect_notice(store, version, "invalid_state", status)
    returned_error = request.args.get("error")
    if returned_error:
        _log_oauth_error("Spotify", returned_error)
        if returned_error in _BLOCKING_AUTHORIZATION_ERRORS:
            report_blocking_incident(BlockingIncident.SPOTIFY_UNAVAILABLE)
        return _connect_notice(
            store, version, "access_denied" if returned_error == "access_denied" else "spotify_error", status
        )
    code = request.args.get("code")
    if not code:
        logger.warning("No authorization code in the Spotify callback")
        return _connect_notice(store, version, "missing_code", status)
    try:
        control_generation = pending.get("control_generation", 0)

        def check_attempt():
            require_current_attempt(workspace_id, control_generation)
            if not store.is_current(version):
                raise SpotifyDispatchBlocked()

        def check_attempt_under_lock(storage):
            current = storage.scalar(
                select(SpotifyConnection).where(SpotifyConnection.workspace_id == workspace_id)
            )
            if connection_version(current) != (previous_client_id, generation) or not store.is_current(version):
                raise SpotifyDispatchBlocked()

        check_attempt()
        reserve = partial(reserve_attempt_dispatch, workspace_id, control_generation)
        with guard_spotify_dispatch(check_attempt, under_lock=check_attempt_under_lock), guard_spotify_wire(reserve):
            token_data, profile = AuthService.exchange_code_for_account(
                SpotifyCredentials(client_id),
                code,
                code_verifier=pending["verifier"],
                redirect_uri=_connect_redirect_url(),
            )
        binding = UserService.connect_spotify(
            workspace,
            profile,
            token_data.get("refresh_token"),
            client_id=client_id,
            expected_version=(previous_client_id, generation),
            attempt_is_current=lambda: store.is_current(version),
            control_generation=control_generation,
        )
    except Exception as failure:
        notice = next(
            (notice for kind, notice in _CONNECT_FAILURE_NOTICES if isinstance(failure, kind)),
            "authentication_failed",
        )
        logger.warning("Spotify connect for workspace %s ended in %s: %s", workspace_id, notice, type(failure).__name__)
        if notice in {"authentication_failed", "spotify_app_rejected", "spotify_user_not_allowed"}:
            report_blocking_incident(BlockingIncident.SPOTIFY_UNAVAILABLE)
        if connection_ref is not None and not candidate and _mark_broken(
            connection_ref, failure, generation, credential_control_generation, store, version
        ):
            status = ConnectionStatus.BROKEN
        return _connect_notice(store, version, notice, status)

    try:
        with store.locked() as flow:
            if flow.get("version") == version:
                store.write({})
    except Exception as error:
        logger.warning("Completed Spotify authorization could not be cleared (%s)", type(error).__name__)
    if token_data.get("refresh_token"):
        logger.debug("Stored encrypted refresh token for connection %s", binding["connection_id"])
    logger.info("Connected Spotify to workspace %s", workspace_id)
    return redirect("/")


# =============================================================================
# Logout
# =============================================================================


@auth_bp.route("/logout", methods=["POST"])
def logout():
    """Clear session and log out.

    POST-only and CSRF-protected (via the app-wide CSRFProtect): logout is a
    state-changing operation, so a GET link or cross-site `<img src>` must not
    be able to force-logout users. A Spotify access token in the session is
    revoked best effort, as the workspace's saved app; Google sign-in keeps no
    Google token to revoke.
    """
    # Best-effort token revocation (fire-and-forget)
    try:
        access_token = (session.get("spotify_token") or {}).get("access_token")
        workspace = get_db_workspace() if access_token else None
        connection = workspace.spotify_connection if workspace else None
        if connection is not None:
            from raccoon.services.auth_service import bound_session_token

            if bound_session_token(session.get("spotify_token"), connection):
                grant = (connection.id, connection.credential_generation, connection.control_generation)
                reserve = partial(reserve_grant_dispatch, workspace.id, *grant)
                check = partial(require_current_grant, *grant)
                with guard_spotify_dispatch(check), guard_spotify_wire(reserve):
                    AuthService.revoke_access_token(credentials_for(connection), access_token)
    except Exception as e:
        logger.warning("Token revocation failed during logout: %s", e)

    # Record logout event and activity before clearing session
    try:
        workspace = get_db_workspace()
        if workspace:
            flask_session_id = getattr(session, "sid", None)
            LoginHistoryService.record_logout(
                user_id=workspace.user_id,
                session_id=flask_session_id,
            )
            log_activity(
                workspace_id=workspace.id,
                activity_type=ActivityType.LOGOUT,
                description="Logged out",
            )
    except Exception as e:
        logger.warning("Failed to record logout: %s", e)

    _retire_spotify_flow()
    session.clear()
    return redirect("/")
