"""Direct playlist visibility and one sampled, occurrence-preserving shuffle."""

import hmac
from contextlib import ExitStack

from shuffify.models.db import db
from shuffify.schemas.owner.direct import ShufflePreview, VisibilityPreview
from shuffify.services import agent_grants, agent_reorder, signed_digest
from shuffify.services import agent_playlist_targets as targets
from shuffify.services.agent_read import ToolError, utc_text
from shuffify.services.agent_reorder_preview import validated_moves, validated_occurrences
from shuffify.services.agent_reorder_reader import read_preview_baseline
from shuffify.services.agent_reorder_review import pin_evidence
from shuffify.services.live_review_bindings import fingerprint, privacy_scope
from shuffify.services.operations.commands.schemas import VisibilityCommand
from shuffify.services.owner import direct_order, library
from shuffify.services.owner.routines import parse
from shuffify.services.playlist_lock import lock_configuration_targets
from shuffify.services.shuffle_service import ShuffleError, ShuffleService
from shuffify.services.state_service import StateError
from shuffify.services.workshop_commit_service import PlaylistChangedDuringRead, UnsupportedPlaylistItems

VISIBILITY = "preview_playlist_visibility"
SHUFFLE = "preview_playlist_shuffle"


def _revision(context, binding, playlist_id, *facts):
    value = fingerprint([targets.binding_bytes(context, binding, "direct").hex(), playlist_id, *facts])
    return hmac.digest(signed_digest.key("raccoon.owner.direct.v1"), value.encode(), "sha256").hex()


def _visibility(context, playlist_id, public, target):
    workspace, owner, binding = target
    metadata = targets.guarded_read(
        context, workspace, binding, lambda api: library._owned_metadata(api, owner, playlist_id), write=True,
    )
    current = metadata["public"]
    if current is None:
        raise ToolError("unavailable", retryable=True)
    return {
        "action": direct_order.VISIBILITY, "playlist_id": playlist_id, "public": public, "current_public": current,
        "revision": _revision(context, binding, playlist_id, current, public),
        "connection": fingerprint(agent_reorder._connection_scope(db.session, workspace.id)),
    }


def _baseline(context, playlist_id, target):
    workspace, owner, binding = target

    def read(api):
        try:
            return read_preview_baseline(api, playlist_id, owner)
        except PlaylistChangedDuringRead:
            raise ToolError("review_changed") from None
        except UnsupportedPlaylistItems:
            raise ToolError("unsupported_order") from None

    return targets.guarded_read(context, workspace, binding, read, write=True)


def _shuffle_revision(context, binding, playlist_id, observed):
    # The transcript binds every ordering input. Rotating artwork URLs do not change an order.
    fields = ("uri", "added_at", "artists", "album_name", "name")
    rows = [[track[field] for field in fields] for track in observed.tracks]
    return _revision(context, binding, playlist_id, observed.snapshot_id, observed.name, rows)


def _shuffle(context, request, playlist_id, target):
    observed = _baseline(context, playlist_id, target)
    if not observed.tracks:
        raise ToolError("unsupported_order")
    direct_order.check_available(context, playlist_id)
    pins = agent_reorder._pins(db.session, context, playlist_id)
    _, locked = validated_occurrences(observed, pins)
    options = request.normalized_params()
    if request.algorithm_name == "AlbumSequenceShuffle" and any(not row.get("album_name") for row in observed.tracks):
        raise ToolError("unsupported_order")
    try:
        # Random algorithms sample exactly once. Approval freezes these source positions.
        sources = list(ShuffleService.execute_occurrences(
            request.algorithm_name, list(observed.tracks), dict(options), locked_positions=locked,
        ).sources)
    except ShuffleError:
        raise ToolError("unsupported_order") from None
    moves = validated_moves(sources, len(observed.tracks), locked, observed_pages=observed.read_pages)
    public = {
        "action": direct_order.SHUFFLE, "playlist_ref": request.playlist_ref,
        "algorithm_name": request.algorithm_name, "algorithm_params": options,
        "track_count": len(sources), "move_count": moves, "pinned_count": len(locked),
        "pinned_positions": sorted(position + 1 for position in locked),
        "position_mapping": [source + 1 for source in sources] if moves else [],
        "changes_spotify": bool(moves),
    }
    if not moves:
        return None, {**public, "status": "no_changes"}
    revision = _shuffle_revision(context, target[2], playlist_id, observed)
    plan = {
        "action": direct_order.SHUFFLE, "playlist_id": playlist_id, "revision": revision,
        "connection": fingerprint(agent_reorder._connection_scope(db.session, context.workspace_id)),
        "sources": sources, "pin_revision": fingerprint(pin_evidence(pins)),
    }
    expires = min([agent_grants.utcnow() + agent_reorder.REVIEW_TTL, *(p.expires_at for p in pins if p.expires_at)])
    return plan, {**public, "revision": revision, "expires_at": utc_text(expires)}


def prepare(context, tool, args):
    if tool not in (SHUFFLE, VISIBILITY):
        raise ToolError("invalid_input")
    request = parse(ShufflePreview if tool == SHUFFLE else VisibilityPreview, args)
    target = targets.current_binding(context)
    playlist_id = targets.open_reference(context, target[2], request.playlist_ref)
    if tool == SHUFFLE:
        return _shuffle(context, request, playlist_id, target)
    plan = _visibility(context, playlist_id, request.public, target)
    direct_order.check_available(context, playlist_id)
    changes = plan["current_public"] != request.public
    public = {
        "action": direct_order.VISIBILITY, "playlist_ref": request.playlist_ref, "revision": plan["revision"],
        "current_public": plan["current_public"], "public": request.public, "changes_spotify": changes,
    }
    return (plan, public) if changes else (None, {**public, "status": "no_changes"})


def apply(context, plan, digest, *, on_admit):
    target = targets.current_binding(context)
    playlist_id = plan["playlist_id"]
    action = plan["action"]
    if action == direct_order.VISIBILITY:
        if _visibility(context, playlist_id, plan["public"], target) != plan:
            raise ToolError("review_changed")

        def metadata(_storage):
            return VisibilityCommand(
                playlist_id=playlist_id, public=plan["public"],
                reviewed={"reviewed_scope": privacy_scope(playlist_id, plan["public"])},
            ), None

        return direct_order.admit(context, plan, digest, action=action, build=metadata, on_admit=on_admit)
    if action != direct_order.SHUFFLE:
        raise ToolError("review_changed")
    observed = _baseline(context, playlist_id, target)
    if _shuffle_revision(context, target[2], playlist_id, observed) != plan["revision"]:
        raise ToolError("review_changed")
    with ExitStack() as locks:
        def capture(storage):
            if not lock_configuration_targets(locks, [playlist_id], session=storage):
                raise ToolError("playlist_busy", retryable=True)
            pins = agent_reorder._pins(storage, context, playlist_id)
            if fingerprint(pin_evidence(pins)) != plan["pin_revision"]:
                raise ToolError("review_changed")
            try:
                return agent_reorder.capture_reorder(
                    storage, context, playlist_id, observed, plan["sources"], plan["pin_revision"],
                )
            except StateError:
                raise ToolError("review_changed") from None

        return direct_order.admit(context, plan, digest, action=action, build=capture, on_admit=on_admit)
