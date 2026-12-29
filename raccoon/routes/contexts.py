"""Read the complete contexts consumed by the application pages."""

import logging
import re
from datetime import datetime

from flask import jsonify, make_response, request, session
from flask_wtf.csrf import generate_csrf
from sqlalchemy.exc import NoResultFound, OperationalError

from raccoon.error_handlers import json_error_response
from raccoon.models.db import db
from raccoon.routes import (
    api_bp,
    get_db_workspace,
    json_error,
    json_success,
    load_upstream_sources,
    no_store,
    require_auth_and_db,
    require_session_and_db,
    spotify_redirect_url,
    usable_connection,
)
from raccoon.routes.operations import can_show_spotify_history
from raccoon.routes.playlist_refresh import playlist_refresh_requested
from raccoon.routes.proof_scope import (
    proof_read_scope_changed,
    proof_read_scope_error,
    read_history,
    spotify_grant_scope,
)
from raccoon.services import (
    ActivityLogService,
    DashboardService,
    PlaylistError,
    PlaylistService,
    PlaylistSnapshotService,
    ShuffleService,
    SpotifyNotConnected,
    UserSettingsService,
    agent_oauth,
    chat,
)
from raccoon.services.auth_notice import CONNECT_NOTICE, auth_notice, connect_notice
from raccoon.services.base import lock_not_available
from raccoon.services.operations.history import HistoryStore, get_history_scope
from raccoon.services.page_context_service import (
    activity_row,
    execution_row,
    playlist_row,
    recently_loaded,
)
from raccoon.services.playlist_preference_service import PlaylistPreferenceService
from raccoon.services.playlist_service import PlaylistAccessError, PlaylistNotFoundError
from raccoon.services.routine_activation_service import ROUTINE_STATES, routine_days, schedule_payloads
from raccoon.services.routine_problems import problem_routines
from raccoon.services.routine_starter_eligibility import (
    STARTER_SURFACES,
    record_starter_visit,
    starter_available,
    starter_eligibility,
    starter_grant,
    starter_session_state,
)
from raccoon.services.scheduler_service import SchedulerService
from raccoon.services.spotify_connect_flow import SpotifyConnectFlow, staged_app
from raccoon.services.starter_policy import starter_offer_enabled
from raccoon.services.track_lock_service import occurrence_date_from_spotify
from raccoon.services.user_service import verified_app_id
from raccoon.services.withdrawal_status import read_withdrawal_status
from raccoon.services.workshop_commit_service import (
    IncompletePlaylistRead,
    UnsupportedPlaylistItems,
    WorkshopCommitService,
)
from raccoon.services.workshop_recovery import pending_source_save
from raccoon.services.workspace_control import lock_claim_control, require_current_grant
from raccoon.spotify.api import playlist_item_count
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked, SpotifyDispatchBusyCancel
from raccoon.spotify.exceptions import (
    SpotifyError,
    SpotifyRateLimitError,
    SpotifyReadTransientError,
    spotify_failure_of,
)

logger = logging.getLogger(__name__)


def _playlist_sections(api, workspace, *, refresh=False):
    playlists = PlaylistService(api).get_user_playlists(skip_cache=refresh)
    try:
        preferences = PlaylistPreferenceService.get_workspace_preferences(workspace.id)
        favorites, visible, hidden = PlaylistPreferenceService.apply_preferences(playlists, preferences)
    except Exception:
        logger.warning("Could not load library ordering preferences", exc_info=True)
        favorites, visible, hidden, preferences = [], playlists, [], {}
    return favorites, visible, hidden, preferences


def _previous_login(workspace):
    stored = session.get("previous_login_at")
    if "previous_login_at" in session:
        return datetime.fromisoformat(stored) if stored else None
    return workspace.user.last_login_at


def read_setup(workspace):
    """The workspace's persisted setup. Reads only: no notice is consumed and no provider is called."""
    connection = workspace.spotify_connection
    flow = SpotifyConnectFlow(workspace.id).read()
    pending = staged_app(flow) is not None
    status = connection.status if verified_app_id(connection) else ("unchecked" if pending else "none")
    return {
        "spotify_app": status,
        "spotify_app_pending": pending,
        "spotify_connected": usable_connection(workspace) is not None,
        "spotify_grant_scope": spotify_grant_scope(workspace),
        "routine_starter_enabled": starter_offer_enabled(),
        "redirect_url": spotify_redirect_url(),
        "connect_notice": connect_notice(flow.get(CONNECT_NOTICE)),
        "broken_reason": connection.broken_reason if status == "broken" else None,
        "enabled_schedule_count": SchedulerService.count_enabled_schedules(workspace.id),
    }


def read_features(workspace):
    """Keep the existing session contract for older web clients."""
    return {
        "agent_connections": workspace.user.is_active, "chat": chat.setup_for(workspace.user) is not None,
        "mcp_url": agent_oauth.resource_url(),
    }


@api_bp.route("/session")
@no_store
def session_context():
    """Read who is signed in, their workspace and its setup, and consume one authored notice.

    A signed-in person with no Spotify connection that can act is still
    signed in: ``setup`` says what the workspace needs, and the CSRF token
    lets the setup pages save. ``setup.connect_notice`` is how the last
    connect ended short of connecting, kept until something clears it.
    ``setup.broken_reason`` is why a broken connection broke, and null
    otherwise; ``setup.enabled_schedule_count`` is how many of the
    workspace's schedules are enabled, so how many are paused while its
    connection can't act. ``setup.routine_starter_enabled`` reports
    whether scheduling is enabled for the setup link.
    """
    notice = auth_notice(session.pop("auth_notice", None))
    workspace = get_db_workspace(allow_paused=True)
    if workspace is None:
        return json_success("Session loaded.", signed_in=False, user=None, workspace=None, setup=None, notice=notice)
    person = workspace.user
    return json_success(
        "Session loaded.", signed_in=True, activity_feed_enabled=True, activity_email_settings_enabled=True,
        user={"id": str(person.id), "display_name": person.display_name, "image_url": person.profile_image_url},
        workspace={"id": workspace.id, "name": workspace.name},
        setup=read_setup(workspace), features=read_features(workspace),
        csrf_token=generate_csrf(), notice=notice,
    )


def _selected_activity_run(workspace):
    keys = request.args.getlist("execution_id")
    if (
        len(keys) != 1
        or not re.fullmatch(r"[1-9][0-9]{0,9}", keys[0])
        or int(keys[0]) > 2_147_483_647
        or not can_show_spotify_history(workspace)
    ):
        return None
    grant = starter_grant(workspace)
    try:
        control = lock_claim_control(db.session, workspace.id, nowait=True)
        if control is None or control.blocks_spotify:
            return None
        require_current_grant(*grant, storage=db.session, workspace_id=workspace.id)
    except (NoResultFound, SpotifyDispatchBlocked):
        return None
    return DashboardService.get_owned_execution(workspace.id, int(keys[0]))


@api_bp.get("/activity")
@no_store
def activity_context():
    """Read local activity and hide Spotify details when the grant cannot act."""
    from raccoon import is_db_available

    if not is_db_available():
        return json_error("Database is unavailable.", 503)
    workspace = get_db_workspace()
    if workspace is None:
        return json_error("Please log in first.", 401)
    if "execution_id" in request.args:
        execution = None if proof_read_scope_changed(workspace) else _selected_activity_run(workspace)
        return json_success("Activity run loaded.", execution=execution)
    return read_history(workspace.id, _recent_activity)


def _recent_activity(access):
    stats = DashboardService.get_quick_stats(access.id)
    if not access.history_visible:
        return json_success("Activity loaded.", stats=stats, activities=[], executions=[])
    return json_success(
        "Activity loaded.", stats=stats,
        activities=[activity_row(row) for row in ActivityLogService.get_recent(access.id, limit=100)],
        executions=[execution_row(row) for row in DashboardService.get_recent_executions(access.id, limit=20)],
    )


@api_bp.get("/activity/withdrawal")
@no_store
def withdrawal_activity_context():
    """Read just this signed-in workspace's local withdrawal status."""
    from raccoon import is_db_available

    if not is_db_available():
        return json_error("Database is unavailable.", 503)
    workspace = get_db_workspace(allow_paused=True)
    if workspace is None:
        return json_error("Please log in first.", 401)
    return jsonify(success=True, withdrawal_status=read_withdrawal_status(db.session, workspace.id))


@api_bp.route("/library")
@require_auth_and_db
def library_context(api=None, workspace=None):
    """Read ordered library rows; refresh bypasses Spotify's playlist-list cache."""
    try:
        favorites, visible, hidden, preferences = _playlist_sections(
            api, workspace, refresh=playlist_refresh_requested()
        )
    except PlaylistError:
        logger.warning("Could not load the library playlists", exc_info=True)
        return json_error("Could not load your library. Please try again.", 500)
    previous_login = _previous_login(workspace)
    news = DashboardService.count_activity_since(workspace.id, previous_login) if previous_login else 0
    history = HistoryStore().session_for(
        workspace.id, get_history_scope(session), [row["id"] for row in favorites + visible + hidden],
        legacy=session.get("playlist_states"),
    )
    methods = PlaylistPreferenceService.get_shuffle_methods(workspace.id)
    restorable = PlaylistSnapshotService.previous_versions(workspace.id)
    return json_success(
        "Library loaded.",
        sections={name: [playlist_row(row, projection="library", preference=preferences.get(row["id"]),
                                      session_state=history, shuffle_method=methods.get(row["id"]),
                                      has_automatic_snapshot=row["id"] in restorable) for row in rows]
                  for name, rows in (("favorites", favorites), ("playlists", visible), ("hidden", hidden))},
        algorithms=ShuffleService.list_algorithms(),
        shuffle_defaults=UserSettingsService.get_default_shuffle_settings(workspace.id),
        greeting={"is_new_user": bool(session.get("is_new_user")),
                  "is_returning_user": previous_login is not None, "display_name": workspace.user.display_name,
                  "activity_since_last_login_count": news,
                  "problem_routine_ids": problem_routines(db.session, workspace.id)},
    )


@api_bp.route("/routines")
@no_store
@require_auth_and_db
def routines_context(api=None, workspace=None):
    """Read full routine rows and the editable playlist names used by their forms."""
    from raccoon.services.routine_starter_progress import starter_card_progress

    if proof_read_scope_changed(workspace):
        return proof_read_scope_error()
    schedules = SchedulerService.get_workspace_schedules(workspace.id)
    rows = schedule_payloads(schedules)
    playlists = [{"id": row["id"], "name": row["name"], "track_count": playlist_item_count(row, default=None)}
                 for row in PlaylistService(api).get_user_playlists()]
    progress = {}
    if any(schedule.starter_policy_version is not None for schedule in schedules):
        progress = starter_card_progress(
            db.session, workspace.id, schedules, {row["schedule_id"]: row["registration"] for row in rows},
            grant=starter_grant(workspace) if can_show_spotify_history(workspace) else None,
            preferred_id=request.args.get("routine_id", type=int),
        )
    days = routine_days(rows)
    for row in rows:
        row["state_label"] = ROUTINE_STATES[row["state"]]
        row["weekdays"], _ = days[row["schedule_id"]]
        if (starter_progress := progress.get(row["schedule_id"])) is not None:
            row["starter_progress"] = starter_progress
    return json_success(
        "Routines loaded.",
        routines=rows,
        playlists=playlists,
    )


def _starter_unavailable():
    return json_success("Starter eligibility is unavailable.", status="unavailable")


def _starter_eligibility_input():
    surface = request.args.get("surface")
    if surface not in STARTER_SURFACES:
        return None, json_error("Choose the Library or Routines starter surface.", 400)
    workspace = get_db_workspace()
    grant = starter_grant(workspace)
    if not starter_available(db.session, workspace.id, grant, surface=surface):
        return None, _starter_unavailable()
    return (surface, grant), None


def _starter_eligibility_preflight(message, status_code):
    if status_code == 401 and get_db_workspace() is not None:
        return _starter_unavailable()
    return json_error_response(message, status_code, status="unavailable")


@require_auth_and_db(on_preflight_error=_starter_eligibility_preflight, parse_body=_starter_eligibility_input)
def _load_starter_eligibility(api=None, workspace=None, body=None):
    surface, grant = body
    eligibility = starter_eligibility(api, workspace, surface, grant, getattr(session, "sid", None))
    return json_success("Starter eligibility loaded.", **eligibility)


@api_bp.get("/routines/starter/eligibility")
@no_store
def routine_starter_eligibility():
    """Read offer eligibility without enrolling a prefetch or hidden offer."""
    try:
        return _load_starter_eligibility()
    except (PlaylistError, SpotifyError, SpotifyNotConnected) as error:
        response = make_response(_starter_unavailable())
        if retry_after := getattr(error, "retry_after", None):
            response.retry_after = retry_after
        return response


@api_bp.get("/routines/starter/session")
@no_store
def routine_starter_session():
    """Read browser draft and receipt authority from the local session."""
    from raccoon import is_db_available

    if not is_db_available():
        return json_error("Database is unavailable.", 503)
    workspace = get_db_workspace(allow_paused=True)
    if workspace is None:
        return json_error("Please log in first.", 401)
    try:
        return jsonify(success=True, **starter_session_state(db.session, workspace, getattr(session, "sid", None)))
    except OperationalError as error:
        if not lock_not_available(error):
            raise
        return json_error_response(
            "Workspace settings are changing. Try again.", 503, retryable=True,
        )
    finally:
        db.session.rollback()


@api_bp.post("/routines/starter/visit")
@no_store
@require_session_and_db
def routine_starter_visit(workspace=None):
    """Record an eligible rendered offer using only the session and local storage."""
    body = request.get_json(silent=True)
    if (
        not isinstance(body, dict) or set(body) != {"surface", "assertion"}
        or body["surface"] not in STARTER_SURFACES or not isinstance(body["assertion"], dict)
    ):
        return json_error("Send the starter surface and eligibility assertion.", 400)
    visit = record_starter_visit(workspace.id, starter_grant(workspace), body["surface"], body["assertion"])
    if visit is None:
        return json_error_response(
            "Starter eligibility changed or expired. Check eligibility again.", 409, error_code="starter_ineligible",
        )
    return json_success("Starter visit recorded.", **visit)


def _workshop_baseline(api, playlist_id, spotify_id, tracks):
    """Read ambiguous positions and their version together, never certify a cached copy by URI."""
    keys = [(row["uri"], occurrence_date_from_spotify(row.get("added_at"))) for row in tracks]
    if all(date is not None for _, date in keys) and len(set(keys)) == len(keys):
        return tracks, None
    try:
        observed = WorkshopCommitService(api).read_complete(playlist_id, spotify_id)
    except (IncompletePlaylistRead, UnsupportedPlaylistItems, SpotifyDispatchBusyCancel,
            SpotifyRateLimitError, SpotifyReadTransientError):
        return tracks, None
    if keys != [(row["uri"], occurrence_date_from_spotify(row.get("added_at"))) for row in observed.tracks]:
        return tracks, None
    # The stable observation owns all positional evidence. The current-state
    # reader omits artist URLs, an optional display detail in Workshop.
    return [dict(row, artist_urls=[]) for row in observed.tracks], observed.snapshot_id


@api_bp.route("/workshop/<playlist_id>")
@require_auth_and_db
def workshop_context(playlist_id, api=None, workspace=None):
    """Read an editable playlist, its tracks, navigation and loaded source history."""
    if proof_read_scope_changed(workspace):
        return proof_read_scope_error()
    playlists = PlaylistService(api)
    try:
        playlists.validate_user_can_edit(playlist_id, workspace.spotify_connection.spotify_id, lean=True)
        playlist = playlists.get_playlist(playlist_id)
    except (PlaylistNotFoundError, PlaylistAccessError) as error:
        if failure := spotify_failure_of(error):
            raise failure
        return json_error("That playlist doesn't exist or is not accessible.", 404)
    # Navigation is optional: the Workshop loads without it, a busy workspace included.
    try:
        favorites, visible, _hidden, _preferences = _playlist_sections(api, workspace)
        ordered = favorites + visible
    except (Exception, SpotifyDispatchBusyCancel):
        logger.warning("Could not load Workshop playlist navigation", exc_info=True)
        ordered = []
    ids = [row["id"] for row in ordered]
    index = ids.index(playlist_id) if playlist_id in ids else None
    previous = ordered[index - 1] if index is not None and index > 0 else None
    following = ordered[index + 1] if index is not None and index < len(ordered) - 1 else None
    sources = load_upstream_sources(workspace)
    data = playlist.to_dict()
    tracks = data.pop("tracks")
    tracks, snapshot_id = _workshop_baseline(api, playlist_id, workspace.spotify_connection.spotify_id, tracks)
    pending = pending_source_save(db.session, workspace, playlist_id, [row["uri"] for row in tracks])
    method = PlaylistPreferenceService.get_shuffle_methods(workspace.id).get(playlist_id)
    return json_success(
        "Workshop loaded.", playlist=data, tracks=tracks, algorithms=ShuffleService.list_algorithms(),
        shuffle_defaults=UserSettingsService.get_default_shuffle_settings(workspace.id),
        **({"shuffle_method": method} if method else {}),
        **({"snapshot_id": snapshot_id} if snapshot_id else {}),
        upstream_sources=sources,
        **({"pending_source_save": pending} if pending else {}),
        previous={"id": previous["id"], "name": previous["name"]} if previous else None,
        next={"id": following["id"], "name": following["name"]} if following else None,
        recently_loaded=recently_loaded(session.get("external_playlist_history")),
    )
