"""The browser's short-lived review selects one exact pair and one idempotent admission key."""

import secrets
import time
from contextlib import ExitStack
from typing import Annotated, Literal

from flask import jsonify, request, session
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from raccoon.error_handlers import json_error_response
from raccoon.routes import json_error
from raccoon.routes.proof_scope import spotify_grant_scope
from raccoon.routes.queue import AdmissionRejected, enqueue_command
from raccoon.schemas.workshop_finalize_requests import PlaylistID, TrackURI
from raccoon.services.agent_read import ToolError
from raccoon.services.agent_reorder_preview import ReorderRejected
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.operations.history import HistoryStore, get_history_scope
from raccoon.services.owner import unarchive
from raccoon.services.playlist_lock import lock_configuration_targets
from raccoon.services.playlist_service import PlaylistAccessError, PlaylistNotFoundError
from raccoon.services.state_service import PLAYLIST_STATES_KEY, StateError
from raccoon.services.worker_control import WorkerControlClient, review_worker_ready
from raccoon.services.workshop_commit_service import IncompletePlaylistRead
from raccoon.spotify.api import MAX_PLAYLIST_TRACKS

_REVIEWS = "archive_return_reviews"
_CHANGED = "The archive return changed or expired. Refresh the archive and review it again."
# A return changes two playlists, so these say "one of these", never "this playlist".
_BLOCKED = {
    "playlist_busy": "An operation is using one of these playlists. Try again shortly.",
    "check_playlist": "One of these playlists needs a review. In Workshop, open it, then open Tools and select "
                      "Review playlist hold.",
}


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    archive_playlist_id: PlaylistID
    expected_total: int = Field(ge=1, le=MAX_PLAYLIST_TRACKS)
    positions: list[Annotated[int, Field(ge=1, le=MAX_PLAYLIST_TRACKS)]] = Field(min_length=1, max_length=25)
    track_uris: list[TrackURI] = Field(min_length=1, max_length=25)


class Confirm(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    preview_ref: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirmed: Literal[True]


def parse(schema):
    try:
        return schema.model_validate(request.get_json(silent=True)), None
    except ValidationError:
        return None, json_error("Choose the archive tracks and confirm the exact review.", 400)


def review(playlist_id, body, workspace, api):
    from raccoon.routes.owner import BrowserRead

    login = spotify_grant_scope(workspace)
    if not login:
        return json_error(_CHANGED, 409)
    try:
        command, summary = unarchive.browser_review(BrowserRead(workspace.id), api, workspace, playlist_id, body)
    except (ToolError, ReorderRejected, PlaylistAccessError, PlaylistNotFoundError, IncompletePlaylistRead) as error:
        code = getattr(error, "code", None)
        if code in _BLOCKED:
            return json_error_response(_BLOCKED[code], 409, error_code=code, retryable=error.retryable)
        return json_error("Cannot verify this archive selection. Refresh both playlists and try again.", 409)
    ref, key, now = secrets.token_hex(32), secrets.token_hex(32), int(time.time())
    pending = {k: v for k, v in session.get(_REVIEWS, {}).items() if v["expires"] > now and v["login"] == login}
    pending[ref] = {"login": login, "expires": now + 600, "key": key, "command": command.model_dump(mode="json")}
    session[_REVIEWS] = dict(list(pending.items())[-5:])
    return jsonify(success=True, review={
        **summary, "preview_ref": ref, "request_key": key, "playlist_id": playlist_id,
        "archive_playlist_id": command.archive_playlist_id,
    })


def confirm(playlist_id, workspace):
    decision, error = parse(Confirm)
    if error:
        return error
    saved = session.get(_REVIEWS, {}).get(decision.preview_ref)
    login, key = spotify_grant_scope(workspace), request.headers.get("Idempotency-Key")
    if not login or not key or request.json.get("confirmed") is not True:
        return json_error(_CHANGED, 409)
    with ExitStack() as locks:
        def build(storage):
            # Replay lookup precedes this callback, even if a newer preview displaced the original.
            if (not saved or saved["expires"] <= time.time() or saved["login"] != login or saved["key"] != key
                    or saved["command"]["playlist_id"] != playlist_id):
                raise AdmissionRejected(json_error(_CHANGED, 409))
            worker = WorkerControlClient().registrations([])
            if not review_worker_ready(worker, "unarchive_review_version"):
                raise AdmissionRejected(json_error("Archive returns are temporarily unavailable.", 503))
            expected = saved["command"]
            resources = [playlist_id, expected["archive_playlist_id"]]
            if not lock_configuration_targets(locks, resources, session=storage):
                raise AdmissionRejected(json_error("The playlists are busy. Try again shortly.", 409))
            try:
                command = unarchive.recapture_review(storage, workspace.id, expected)
                history = HistoryStore(session=storage).capture(
                    workspace.id, get_history_scope(session), command.reserved_targets,
                    legacy=session.get(PLAYLIST_STATES_KEY),
                )
                return command, history
            except (ToolError, StateError) as error:
                raise AdmissionRejected(json_error(_CHANGED, 409)) from error

        intent = {"playlist_id": playlist_id, "reviewed_scope": fingerprint([decision.preview_ref, login])}
        return enqueue_command(workspace, "unarchive", intent, build)
