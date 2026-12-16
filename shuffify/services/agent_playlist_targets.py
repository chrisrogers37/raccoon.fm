"""Read-only, grant-bound playlist references and Raccoon setup checks. No playlist metadata leaves here."""

import secrets
import struct
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from shuffify.models.db import db
from shuffify.schemas.playlist_setup_requests import is_playlist_id
from shuffify.services import agent_grants, signed_digest
from shuffify.services import agent_playlist_match as match
from shuffify.services.agent_grants import (
    SCOPE_READ,
    AgentAuthError,
    lock_current_grant,
    playlist_access_current,
)
from shuffify.spotify.dispatch_guard import SpotifyDispatchBlocked, SpotifyDispatchBusy, guard_spotify_dispatch
from shuffify.spotify.exceptions import (
    SpotifyAuthError,
    SpotifyError,
    SpotifyForbiddenError,
    SpotifyNotFoundError,
    SpotifyQuotaExceededError,
    SpotifyRateLimitError,
    SpotifyRefreshUnavailable,
)

PURPOSE = "shuffify.agent.playlist_target.v1"
TTL_SECONDS = 600
MAX_REF, MAX_PIN = 512, 10000


def _fail(code, retryable=False, retry_after_s=None):
    from shuffify.services.agent_read import ToolError

    return ToolError(code, retryable=retryable, retry_after_s=retry_after_s)


def current_binding(context):
    """Bind the provider read to the currently connected workspace and its control state."""
    from shuffify.routes import usable_connection
    from shuffify.services.agent_read import _workspace
    from shuffify.services.workspace_control import read_control

    if SCOPE_READ not in context.scopes:
        raise _fail("not_found")
    workspace = _workspace(context.workspace_id)
    control = read_control(db.session, workspace.id)
    connection = usable_connection(workspace)
    if control.state != "active" or connection is None or not connection.spotify_id:
        raise _fail("unavailable")
    # Pausing and resuming updates changed_at without advancing the disconnect generation.
    binding = (connection.id, connection.credential_generation, connection.control_generation,
               control.generation, control.changed_at)
    return workspace, connection.spotify_id, binding


def binding_bytes(context, binding, role):
    parts = (PURPOSE, context.grant_id, context.generation, context.workspace_id, *binding)
    # Keep the existing wire format for owned playlist references.
    if role != "playlist":
        parts = (*parts, role)
    return ":".join(str(part) for part in parts).encode()


def seal_reference(context, binding, playlist_id, *, role="playlist"):
    from shuffify.services.agent_read import _b64

    body = struct.pack(">Q", int(time.time()) + TTL_SECONDS) + playlist_id.encode("ascii")
    nonce = secrets.token_bytes(12)
    return _b64(nonce + AESGCM(signed_digest.key(PURPOSE)).encrypt(nonce, body, binding_bytes(context, binding, role)))


def open_reference(context, binding, ref, *, role="playlist"):
    """The playlist ID a reference names for exactly this grant and state; anything else is not_found."""
    from shuffify.services.agent_read import _unb64

    try:
        if not isinstance(ref, str) or not 0 < len(ref) <= MAX_REF:
            raise ValueError
        raw = _unb64(ref)
        body = AESGCM(signed_digest.key(PURPOSE)).decrypt(raw[:12], raw[12:], binding_bytes(context, binding, role))
        if len(body) < 9 or struct.unpack(">Q", body[:8])[0] <= time.time():
            raise ValueError
        playlist_id = body[8:].decode("ascii")
        if not is_playlist_id(playlist_id):
            raise ValueError
    except (ValueError, TypeError, InvalidTag, struct.error):
        raise _fail("not_found") from None
    return playlist_id


def guarded_read(context, workspace, binding, read, *, write=False):
    """Run Spotify ``read`` with closed errors, then prove the workspace did not change underneath it."""
    from shuffify.services.agent_read import ToolError
    from shuffify.services.executors.base_executor import JobExecutionError, JobExecutorService
    from shuffify.services.playlist_service import PlaylistAccessError, PlaylistError
    from shuffify.services.track_lock_service import TrackLockError
    from shuffify.services.workshop_commit_service import IncompletePlaylistRead, UnsupportedPlaylistItems
    from shuffify.services.workspace_control import read_control

    def still_allowed(storage):
        # The shared dispatch hook runs under the workspace lock for each page and refresh.
        control = read_control(storage, context.workspace_id)
        if (control.state != "active" or control.changed_at != binding[-1]
                or not playlist_access_current(storage, context)):
            raise SpotifyDispatchBlocked()

    result = failure = None
    try:
        with guard_spotify_dispatch(None, under_lock=still_allowed):
            result = read(JobExecutorService._get_spotify_api(workspace))
    except ToolError as error:
        failure = error
    except match.MatchError as error:
        failure = _fail(error.code, error.code == "unavailable")
    except SpotifyRateLimitError as error:
        failure = _fail("rate_limited", not isinstance(error, SpotifyQuotaExceededError), error.retry_after)
    except (PlaylistAccessError, SpotifyForbiddenError, SpotifyNotFoundError):
        failure = _fail("not_found")
    except SpotifyAuthError:
        failure = _fail("unavailable")
    except (SpotifyDispatchBusy, SpotifyRefreshUnavailable) as error:
        failure = _fail("unavailable", True, error.retry_after)
    except (SpotifyError, JobExecutionError, PlaylistError, TrackLockError, IncompletePlaylistRead,
            UnsupportedPlaylistItems, KeyError, TypeError, ValueError, AttributeError):
        failure = _fail("unavailable", True)
    # Wait for any concurrent owner change, only after the last network request. This runs before
    # either a result or a translated provider failure is delivered, so neither can outlive the grant.
    check_grant = agent_grants.require_write if write else lock_current_grant
    grant = check_grant(db.session, context)
    if SCOPE_READ not in context.scopes or grant.scope != SCOPE_READ:
        raise AgentAuthError("invalid")
    require_current_binding(context, workspace, binding, write=write)
    if failure is not None:
        raise failure
    return result


def require_current_binding(context, workspace, binding, *, write):
    """Check the original Spotify connection under the caller's workspace lock."""
    from shuffify.services.agent_read import ToolError

    db.session.expire(workspace, ["spotify_connection"])
    if workspace.spotify_connection is not None:
        db.session.expire(workspace.spotify_connection)
    try:
        current = current_binding(context)[2]
    except ToolError:
        if write:
            raise _fail("review_changed") from None
        raise
    if current != binding:
        raise _fail("review_changed") if write else _fail("unavailable", True)


def resolve_playlist(context, arguments):
    """``{"status": "ambiguous"}`` or ``{"status": "matched", "playlist_ref": ...}`` for an owned playlist."""
    workspace, owner, binding = current_binding(context)
    if not isinstance(arguments, dict) or set(arguments) not in ({"name"}, {"url"}):
        raise _fail("invalid_input")

    def read(api):
        try:
            return match.resolve(api, owner, dict(arguments))
        except match.MatchError as error:
            if error.code == "ambiguous":
                return None
            raise

    playlist_id = guarded_read(context, workspace, binding, read)
    if playlist_id is None:
        return {"status": "ambiguous"}
    return {"status": "matched", "playlist_ref": seal_reference(context, binding, playlist_id)}


def _pin_check(observed, locks, slot, *, creating=False):
    from shuffify.services.track_lock_service import ObservedPinRows, TrackLockConflict

    if not locks:
        return "not_pinned"
    rows = ObservedPinRows(observed.tracks, observed.snapshot_id)
    saved = [lock for lock in locks if lock.position == slot]
    try:
        positions = rows.resolve_locks(locks)
        if not saved:
            return "needs_review" if slot in positions else "not_pinned"
        # A saved pin can now be elsewhere. Only an unclaimed, distinguishable
        # occurrence can be pinned here. Keep/unpin still require the original.
        if creating and slot not in positions and slot < len(rows.keys) and len(positions) == len(locks):
            uri, added = rows.keys[slot]
            same = [pin for pin in saved if pin.track_uri == uri]
            if not same:
                return "not_pinned"
            if len(same) == 1 and rows.dated_position(uri, added) == slot:
                # Workshop can relocate one stale copy, but cannot displace
                # another active pin occupying its new same-track slot.
                destination = next(iter(rows.resolve_locks(same)), None)
                if destination is not None and not any(p.track_uri == uri and p.position == destination for p in locks):
                    return "not_pinned"
        if len(saved) == 1 and slot in positions:
            lock = saved[0]
            # Two dated copies can trade places without leaving an empty slot.
            if (lock.occurrence_added_at or lock.occurrence_snapshot_id) and slot in rows.resolve_locks(saved):
                return "verified"
    except TrackLockConflict:
        pass
    return "needs_review"


def get_playlist_setup(context, arguments):
    """Counts and flags for one owned playlist's setup, with an optional exact-position pin check."""
    if not isinstance(arguments, dict) or set(arguments) not in ({"playlist_ref"}, {"playlist_ref", "pin_position"}):
        raise _fail("invalid_input")
    position = arguments.get("pin_position")
    if "pin_position" in arguments and (type(position) is not int or not 1 <= position <= MAX_PIN):
        raise _fail("invalid_input")
    return inspect_setup(context, arguments["playlist_ref"], position)


def inspect_setup(context, playlist_ref, position, *, proposal=None, metadata_reader=None):
    """Inspect an optional proposal and current settings under one grant and configuration revision."""
    workspace, owner, binding = current_binding(context)
    playlist_id = open_reference(context, binding, playlist_ref)
    return inspect_bound_setup(
        workspace, owner, playlist_id, playlist_ref, position, proposal=proposal, metadata_reader=metadata_reader,
        run_read=lambda read: guarded_read(context, workspace, binding, read),
        resolve=lambda ref, role: open_reference(context, binding, ref, role=role),
        seal=lambda value, role: seal_reference(context, binding, str(value), role=role),
    )


def setup_revision(state, pins):
    """One private fingerprint for the compared setup, its schedules and every active pin."""
    from shuffify.services.agent_read import utc_text
    from shuffify.services.live_review_bindings import fingerprint
    from shuffify.services.playlist_setup_service import configuration_revision

    rows = sorted((p.id, p.position, p.track_uri, utc_text(p.occurrence_added_at), p.occurrence_snapshot_id,
                   p.lock_tier, utc_text(p.expires_at)) for p in pins)
    return fingerprint([configuration_revision(state), rows])


def inspect_bound_setup(workspace, owner, playlist_id, playlist_ref, position, *, proposal, run_read, resolve, seal,
                        metadata_reader=None, include_revision=False):
    """Compare one setup through the caller's own authorized reader and reference format."""
    from shuffify.services import playlist_setup_service
    from shuffify.services.live_review_scope import fresh_reads
    from shuffify.services.track_lock_service import TrackLockService
    from shuffify.services.workshop_commit_service import WorkshopCommitService

    def inputs():
        with fresh_reads():
            state = playlist_setup_service.read_state(workspace.id, playlist_id)
            locks = TrackLockService.get_locks_for_playlist(workspace.id, playlist_id)
            return state, locks, setup_revision(state, locks)

    state, locks, before = inputs()
    collection_id = state.link.raid_playlist_id if state.link else None
    if proposal is not None:
        changes = proposal.resolve(state, resolve)

    def read(api):
        match.confirm_owned(api, owner, playlist_id)
        linked = "missing"
        if collection_id is not None:
            linked = "unavailable"
            if collection_id != playlist_id and is_playlist_id(collection_id):
                try:
                    match.confirm_owned(api, owner, collection_id)
                    linked = "owned"
                except (match.MatchError, SpotifyForbiddenError, SpotifyNotFoundError):
                    pass
        observed = None
        if position is not None and (locks or proposal is not None):
            observed = WorkshopCommitService(api).read_complete(playlist_id, owner, require_owner=True)
        projection = None
        if proposal is not None:
            projection = proposal.evaluate(api, workspace, state, changes, linked)
        metadata = metadata_reader(api, owner, playlist_id) if metadata_reader is not None else None
        return linked, observed, projection, metadata

    linked, observed, projection, metadata = run_read(read)
    state, locks, after = inputs()
    if before != after:
        raise _fail("unavailable", True)
    check = "not_requested" if position is None else _pin_check(
        observed, locks, position - 1, creating=bool(proposal and proposal.pin and proposal.pin["action"] == "pin"),
    )
    current = {
        "playlist_ref": playlist_ref,
        "owned": True,
        "saved_source_count": len(state.sources),
        "linked_collection": linked,
        "automatic_add": bool(state.link and state.link.drip_enabled),
        "active_pin_count": len(locks),
        "pin_check": check,
        "existing_routine_count": len(state.schedules),
    }
    if metadata_reader is not None:
        return current, metadata
    if proposal is None:
        return current
    comparison = proposal.result(current, state, observed, projection, seal)
    return (comparison, before) if include_revision else comparison
