"""Read plausible starter targets and record the first eligible surface visit."""

from datetime import datetime, timezone
from hmac import digest

from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from raccoon.models.db import RoutineStarterVisit, Schedule, db
from raccoon.schemas.playlist_setup_requests import is_playlist_id
from raccoon.services import signed_digest, starter_policy
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.playlist_service import PlaylistService
from raccoon.services.workspace_control import (
    lock_control,
    read_control,
    require_current_grant,
    require_retained_grant,
)
from raccoon.spotify.api import playlist_item_count
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked

STARTER_SURFACES = ("library", "routines")
VISIT_PURPOSE = "shuffify.starter.visit.v1"
VISIT_ASSERTION_AGE_S = 300
SESSION_PURPOSE = "shuffify.starter.session.v1"


def starter_grant(workspace):
    connection = workspace.spotify_connection
    return connection.id, connection.credential_generation, connection.control_generation


def _starter_blocker(storage, workspace_id, grant, control=None):
    if not starter_policy.starter_offer_enabled():
        return "scheduler_paused"
    if (control or read_control(storage, workspace_id)).state != "active":
        return "workspace_paused"
    try:
        require_current_grant(*grant, storage=storage, workspace_id=workspace_id)
    except SpotifyDispatchBlocked:
        return "spotify_unavailable"
    return None


def starter_available(storage, workspace_id, grant, *, surface=None, control=None):
    """Check the shared launch conditions, including any surface-specific condition."""
    if _starter_blocker(storage, workspace_id, grant, control):
        return False
    return surface != "routines" or storage.scalar(
        select(Schedule.id).where(Schedule.workspace_id == workspace_id).limit(1)
    ) is None


def starter_browser_scope(workspace, grant, login_session_id):
    binding = fingerprint({
        "person_id": workspace.user_id,
        "workspace_id": workspace.id,
        "grant": grant,
        "login_session_id": login_session_id,
    })
    return digest(signed_digest.key(SESSION_PURPOSE), binding.encode("ascii"), "sha256").hex()


def starter_session_state(storage, workspace, login_session_id):
    """Bind browser storage to the current login and retained workspace grant."""
    unavailable = {"scope": None, "available": False}
    if not login_session_id or workspace.spotify_connection is None or not workspace.user.is_active:
        return unavailable
    grant = starter_grant(workspace)
    try:
        control = lock_control(storage, workspace.id, shared=True, nowait=True)
        require_retained_grant(*grant, storage=storage, workspace_id=workspace.id)
    except (NoResultFound, SpotifyDispatchBlocked):
        return unavailable
    scope = starter_browser_scope(workspace, grant, login_session_id)
    blocker = _starter_blocker(storage, workspace.id, grant, control)
    if blocker:
        return {"scope": scope, "available": False, "unavailable_reason": blocker}
    return {"scope": scope, "available": True}


def starter_playlist_candidate(playlist, owner_id):
    """Use list metadata to rule out known unusable targets before detailed review."""
    owner = playlist.get("owner")
    playlist_id = playlist.get("id")
    count = playlist_item_count(playlist, default=None)
    return (
        bool(owner_id) and isinstance(owner, dict) and owner.get("id") == owner_id
        and is_playlist_id(playlist_id)
        and (count is None or count >= 2)
    )


def _visit_binding(workspace_id, grant, surface, principal=None):
    connection_id, credential_generation, control_generation = grant
    return {
        **({"principal": principal} if principal is not None else {}),
        "workspace_id": workspace_id, "connection_id": connection_id, "surface": surface,
        "credential_generation": credential_generation, "control_generation": control_generation,
    }


def starter_candidates(api, workspace, surface, grant):
    """List plausible, owned targets or None when the offer is no longer available."""
    workspace_id = workspace.id
    owner_id = workspace.spotify_connection.spotify_id
    playlists = PlaylistService(api).get_user_playlists()
    if not starter_available(db.session, workspace_id, grant, surface=surface):
        return None
    candidates = {}
    for row in playlists:
        if starter_playlist_candidate(row, owner_id):
            name = row.get("name")
            candidates.setdefault(row["id"], {"id": row["id"], "name": name if isinstance(name, str) else "Playlist",
                                              "track_count": playlist_item_count(row, default=None)})
    return list(candidates.values())


def visit_assertion(workspace_id, grant, surface, *, principal=None):
    return signed_digest.issue(VISIT_PURPOSE, _visit_binding(workspace_id, grant, surface, principal))


def starter_eligibility(api, workspace, surface, grant, login_session_id):
    if not login_session_id:
        return {"status": "unavailable"}
    candidates = starter_candidates(api, workspace, surface, grant)
    if candidates is None:
        return {"status": "unavailable"}
    if not candidates:
        return {"status": "no_candidate"}
    return {
        "status": "eligible",
        "scope": starter_browser_scope(workspace, grant, login_session_id),
        "assertion": visit_assertion(workspace.id, grant, surface),
        "playlists": candidates,
    }


def stage_starter_visit(workspace_id, grant, surface, assertion, *, principal=None):
    """Stage the first eligible visit without committing the caller's confirmation or audit transaction."""
    storage = db.session
    control = lock_control(storage, workspace_id)
    binding = _visit_binding(workspace_id, grant, surface, principal)
    if (
        not starter_available(storage, workspace_id, grant, surface=surface, control=control)
        or signed_digest.verify(VISIT_PURPOSE, binding, assertion, max_age_s=VISIT_ASSERTION_AGE_S)
    ):
        return None

    visit = storage.scalar(select(RoutineStarterVisit).where(RoutineStarterVisit.workspace_id == workspace_id))
    if visit is None:
        visit = RoutineStarterVisit(
            workspace_id=workspace_id, surface=surface, eligible_at=datetime.now(timezone.utc),
            credential_generation=grant[1], control_generation=grant[2],
        )
        storage.add(visit)
    return {"eligible_at": visit.eligible_at.isoformat(), "surface": visit.surface}


def record_starter_visit(workspace_id, grant, surface, assertion):
    """Serialize enrollment with other visits, routine creation and grant controls."""
    storage = db.session
    try:
        result = stage_starter_visit(workspace_id, grant, surface, assertion)
        if result is None:
            return None
        storage.commit()
        return result
    except NoResultFound:
        return None  # The workspace disappeared before its control lock could be acquired.
    finally:
        # Close the transaction on refusals as well as failed writes.
        storage.rollback()
