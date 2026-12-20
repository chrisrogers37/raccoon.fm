"""Owner-scoped operation status, independent of Spotify availability."""

from sqlalchemy import select

from raccoon.models.db import JobExecution, db
from raccoon.routes import (
    api_bp,
    get_db_workspace,
    json_error,
    json_success,
    no_store,
    require_auth_and_db,
    require_session_and_db,
    usable_connection,
)
from raccoon.routes.proof_scope import read_history
from raccoon.services import agent_read
from raccoon.services.workspace_control import read_control
from raccoon.spotify.dispatch_guard import SpotifyDispatchBusy


def can_show_spotify_history(workspace):
    return usable_connection(workspace) is not None and not read_control(db.session, workspace.id).blocks_spotify


def _local_operation_status(workspace_id, operation_id):
    """Read only the persisted status fields. No provider data or restoration evidence is needed."""
    from raccoon.services.operations.repository import public_operation

    row = db.session.execute(select(
        JobExecution.id, JobExecution.kind, JobExecution.state, JobExecution.started_at, JobExecution.completed_at,
    ).where(
        JobExecution.id == operation_id, JobExecution.workspace_id == workspace_id,
        JobExecution.kind.is_not(None), JobExecution.state.is_not(None),
    )).one_or_none()
    return public_operation(row, spotify_visible=False) if row is not None else None


@api_bp.get("/operations/<int:operation_id>")
@no_store
def operation_status(operation_id):
    """Return bounded progress and the stored result without private command or journal data."""
    from raccoon import is_db_available

    if not is_db_available():
        return json_error("Database is unavailable.", 503)
    workspace = get_db_workspace()
    if workspace is None:
        return json_error("Please log in first.", 401)
    return read_history(workspace.id, _operation_status, operation_id=operation_id)


def _operation_status(access, operation_id):
    from raccoon.services.operations.repository import OperationRepository

    if access.history_visible:
        operation = OperationRepository().get_owned(access.id, operation_id)
    else:
        operation = _local_operation_status(access.id, operation_id)
    if operation is None:
        return json_error("Operation not found.", 404)
    return json_success("Operation loaded.", operation=operation)


@api_bp.get("/activity/runs/<run_ref>")
@no_store
def activity_run(run_ref):
    """The owner's detail for one run named by the opaque reference an agent was given.

    This is the page behind the agent links, ``/activity/runs/<run_ref>`` on the site.
    It answers the same owned, reduced projection as ``/api/operations/<id>``, and the
    same 404 for a malformed, foreign or missing reference.
    """
    from raccoon import is_db_available

    if not is_db_available():
        return json_error("Database is unavailable.", 503)
    workspace = get_db_workspace()
    if workspace is None:
        return json_error("Please log in first.", 401)
    return read_history(workspace.id, _activity_run, run_ref=run_ref)


def _activity_run(access, run_ref):
    try:
        operation, status = agent_read.owned_run_detail(access, run_ref)
    except agent_read.ToolError as error:
        if error.code != "not_found":
            raise
        return json_error("Operation not found.", 404)
    return json_success(
        "Operation loaded.", operation=operation, run_ref=run_ref, effect=status["effect"],
        attention_resolution=status["attention_resolution"], next_action=status["next_action"],
    )


def _restore_error(error):
    from flask import jsonify

    from raccoon.services.api_response import error_payload

    extra = {"operation_id": error.operation_id} if error.operation_id is not None else {}
    return jsonify(
        error_payload(error.message, error.http_status, error_code=error.code, retryable=False, **extra)
    ), error.http_status


def _restore_parent(operation_id, workspace_id):
    from raccoon.services.operations.repository import OperationRepository
    from raccoon.services.operations.restoration import RestoreUnavailable

    parent = OperationRepository().get(operation_id)
    if parent is None or parent.workspace_id != workspace_id:
        raise RestoreUnavailable("operation_not_found", "Operation not found.", 404)
    return parent


@api_bp.get("/operations/<int:operation_id>/restore-context")
@no_store
@require_session_and_db
def operation_restore_context(operation_id, workspace=None):
    """Read fresh authorized comparison facts after the original owner's local check."""
    from raccoon.routes import require_auth
    from raccoon.services.operations.control import propagate_control
    from raccoon.services.operations.restoration import RestoreUnavailable, capture_restore
    from raccoon.services.operations.restore_review import build_context, read_metadata, read_tracks

    try:
        parent = _restore_parent(operation_id, workspace.id)
        captured = capture_restore(parent, workspace.id)
        from sqlalchemy.orm import Session

        from raccoon.services.operations.repository import OperationRepository
        from raccoon.services.operations.restore_attempts import require_no_attempt

        with Session(OperationRepository().engine) as storage:
            require_no_attempt(storage, workspace.id, operation_id)
        api = require_auth()
        if api is None:
            return json_error("Please log in first.", 401)
        context = build_context(
            captured,
            lambda resource: read_tracks(api, workspace, resource),
            lambda resource: read_metadata(api, workspace, resource),
        )
        return json_success("Restoration review loaded.", context=context)
    except RestoreUnavailable as error:
        return _restore_error(error)
    except SpotifyDispatchBusy:
        raise
    except Exception as error:
        propagate_control(error)
        from flask import jsonify

        from raccoon.services.api_response import error_payload
        from raccoon.services.playlist_service import PlaylistAccessError
        from raccoon.services.workshop_commit_service import IncompletePlaylistRead, UnsupportedPlaylistItems
        from raccoon.spotify.exceptions import SpotifyAuthError, SpotifyRateLimitError

        status, code, message, retryable, extra = (
            502,
            "restore_read_failed",
            "The current playlists could not be read. Try loading the review again.",
            True,
            {},
        )
        if isinstance(error, SpotifyRateLimitError):
            status, code, message = 429, "rate_limited", "Spotify is busy. Load the review again after its retry delay."
            if type(error.retry_after) is int and error.retry_after > 0:
                extra["retry_after"] = error.retry_after
        elif isinstance(error, SpotifyAuthError):
            status, code, message, retryable = 401, "authentication_required", "Please log in again.", False
        elif isinstance(error, PlaylistAccessError):
            status, code, message, retryable = (
                403,
                "restore_access_changed",
                "A reviewed playlist is unavailable or is no longer editable.",
                False,
            )
        elif isinstance(error, UnsupportedPlaylistItems):
            status, code, message, retryable = (
                422,
                "unsupported_playlist_items",
                "A reviewed playlist contains items that cannot be restored safely.",
                False,
            )
        elif isinstance(error, IncompletePlaylistRead):
            status, code, message = (
                409,
                "restore_read_changed",
                "The playlists changed while loading. Load the review again.",
            )

        response = jsonify(error_payload(message, status, error_code=code, retryable=retryable, **extra))
        if "retry_after" in extra:
            response.headers["Retry-After"] = str(extra["retry_after"])
        return response, status


@api_bp.post("/operations/<int:operation_id>/restore")
@no_store
@require_session_and_db
def operation_restore_admit(operation_id, workspace=None):
    """Queue one immutable server-derived restoration; no provider work at admission."""
    from flask import request, session
    from pydantic import ValidationError

    from raccoon.routes.queue import AdmissionRejected, enqueue_command
    from raccoon.services.operations.commands.restore import capture_command
    from raccoon.services.operations.history import HistoryStore, get_history_scope
    from raccoon.services.operations.restoration import RestoreUnavailable
    from raccoon.services.operations.restore_review import RestoreRequest
    from raccoon.services.state_service import PLAYLIST_STATES_KEY

    try:
        _restore_parent(operation_id, workspace.id)
    except RestoreUnavailable as error:
        return _restore_error(error)

    try:
        value = RestoreRequest.model_validate(request.get_json(silent=True))
    except ValidationError:
        return _restore_error(
            RestoreUnavailable(
                "invalid_restore_review", "Load a complete restoration review before confirming it.", 400
            )
        )

    def build(storage):
        try:
            command = capture_command(storage, workspace.id, operation_id, value.reviewed)
        except RestoreUnavailable as error:
            raise AdmissionRejected(_restore_error(error)) from error
        binding = HistoryStore(session=storage).capture(
            workspace.id, get_history_scope(session), command.reserved_targets, legacy=session.get(PLAYLIST_STATES_KEY)
        )
        return command, binding

    return enqueue_command(
        workspace,
        "operation_restore",
        {"operation_id": operation_id, "reviewed": value.reviewed.model_dump(mode="json")},
        build,
    )


@api_bp.post("/operations/hold-review")
@no_store
@require_session_and_db
def open_playlist_hold(workspace=None):
    """Open one private Workshop. The link neither loads approval nor releases a hold."""
    from flask import request

    from raccoon.services.owner.holds import workshop_target

    body = request.get_json(silent=True)
    if not isinstance(body, dict) or set(body) != {"ticket"} or request.args or "Authorization" in request.headers:
        return json_error("Invalid hold link.", 400)
    target = workshop_target(workspace, body["ticket"]) if can_show_spotify_history(workspace) else None
    if target is None:
        return json_error("This hold link is unavailable. Request a new review.", 404)
    return json_success("Playlist hold selected.", playlist_id=target)


@api_bp.route("/playlist/<playlist_id>/operation-review", methods=["GET", "POST"])
@no_store
@require_auth_and_db
def playlist_operation_review(playlist_id, api=None, workspace=None):
    """Review and acknowledge one playlist hold with the current editor's own credential."""
    from flask import request

    from raccoon.routes.playlist_editor import playlist_editor_request_error, read_editor_playlist
    from raccoon.services.operations.repository import OperationRepository

    error = playlist_editor_request_error(playlist_id, workspace)
    if error:
        return error
    applying = request.method == "POST"
    if applying:
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"review"} or not isinstance(body["review"], dict):
            return json_error("Load a playlist review before acknowledging it.", 400)

    spotify_id = workspace.spotify_connection.spotify_id
    playlist, error = read_editor_playlist(api, playlist_id, spotify_id, with_snapshot=True)
    if error:
        return error
    from raccoon.services.owner.holds import playlist_revision

    snapshot = playlist["snapshot_id"]
    revision = playlist_revision(playlist)
    repo = OperationRepository()
    if applying:
        if not repo.attention_review(workspace.id, playlist_id, snapshot, confirmation=body["review"],
                                     playlist_revision=revision):
            return json_error("This review has changed or expired. Review the playlist again.", 409)
        return json_success("Released the reviewed hold on this playlist.")
    review, recorded = repo.attention_hold(workspace.id, playlist_id, snapshot, playlist_revision=revision)
    evidence = None
    if recorded is not None:
        evidence, error = _compare_hold(api, spotify_id, playlist_id, snapshot, recorded)
        if error:
            return error
        # Metadata and edit access can change during paging without a new track snapshot.
        latest, error = read_editor_playlist(api, playlist_id, spotify_id, with_snapshot=True)
        if error:
            return error
        if playlist_revision(latest) != revision:
            return json_error("The playlist changed while loading. Review it again.", 409)
    metadata = {key: playlist.get(key) for key in ("name", "description", "public")} if review else None
    return json_success("Playlist review loaded.", review=review, current_metadata=metadata, evidence=evidence)


def _compare_hold(api, spotify_id, playlist_id, snapshot, recorded):
    from raccoon.services.playlist_service import PlaylistAccessError
    from raccoon.services.workshop_commit_service import (
        IncompletePlaylistRead,
        PlaylistChangedDuringRead,
        UnsupportedPlaylistItems,
        WorkshopCommitService,
    )
    from raccoon.spotify.exceptions import SpotifyForbiddenError, SpotifyNotFoundError

    if snapshot != recorded.snapshot_id and snapshot in recorded.prior_snapshots:
        return None, json_error("Spotify returned an earlier version. Review again shortly.", 409)

    # The repository transaction has ended. Compare a complete, stable read
    # with the same revision that was signed, never just its track count.
    try:
        current = WorkshopCommitService(api).read_complete(playlist_id, spotify_id)
        if current.snapshot_id != snapshot:
            raise PlaylistChangedDuringRead()
    except PlaylistChangedDuringRead:
        return None, json_error("The playlist changed while loading. Review it again.", 409)
    except (PlaylistAccessError, SpotifyForbiddenError, SpotifyNotFoundError):
        return None, json_error("This playlist is unavailable or you cannot edit it.", 403)
    except (IncompletePlaylistRead, UnsupportedPlaylistItems):
        current = None
    evidence = recorded.compare(snapshot, current)
    # The rows can lag even when both metadata reads show the acknowledged revision.
    if evidence["version_matches"] and evidence["order_matches"] is False:
        return None, json_error("Spotify returned inconsistent track data. Review again shortly.", 409)
    return evidence, None
