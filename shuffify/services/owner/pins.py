"""Read, review and apply a saved Workshop pin without exposing the playlist's tracks."""

import hmac

from shuffify.enums import ActivityType
from shuffify.models.db import db
from shuffify.schemas.owner.pins import PinClear, PinDetail, PinGet, PinList, PinPage, PinUpdate, SavedPin
from shuffify.services import agent_playlist_match, signed_digest
from shuffify.services import agent_playlist_targets as targets
from shuffify.services.activity_log_service import ActivityLogService
from shuffify.services.agent_read import ToolError, make_ref, parse_ref, utc_text
from shuffify.services.agent_reorder_review import pin_evidence
from shuffify.services.live_review_bindings import fingerprint
from shuffify.services.live_review_scope import fresh_reads
from shuffify.services.owner.routines import _next_cursor, _page_bounds, parse
from shuffify.services.playlist_lock import PlaylistBusyError
from shuffify.services.track_lock_service import (
    STANDARD_EXPIRY_DAYS,
    ObservedPinRows,
    TrackLockConflict,
    TrackLockService,
    mutate_pins,
)
from shuffify.services.workshop_commit_service import UnsupportedPlaylistItems, WorkshopCommitService

UPDATE = "preview_pin_update"
CLEAR = "preview_pin_clear"


def _target(context, request):
    workspace, owner, binding = targets.current_binding(context)
    target = targets.open_reference(context, binding, request.playlist_ref)
    return workspace, owner, binding, target


def _observe(context, target, *, write):
    workspace, owner, binding, playlist_id = target

    def read(api):
        try:
            return WorkshopCommitService(api).read_complete(playlist_id, owner, require_owner=True)
        except UnsupportedPlaylistItems:
            # A saved pin can still be removed by its own identity, even if some tracks cannot be shown.
            agent_playlist_match.confirm_owned(api, owner, playlist_id)
            return None

    return targets.guarded_read(context, workspace, binding, read, write=write)


class PinState:
    """One freshly read order and the active pins protected by its revision."""

    def __init__(self, context, target, observed):
        workspace, _, binding, playlist_id = target
        self.workspace_id = workspace.id
        self.observed = observed
        self.rows = ObservedPinRows(observed.tracks, observed.snapshot_id) if observed else None
        with fresh_reads():
            locks = TrackLockService.get_locks_for_playlist(workspace.id, playlist_id)
        self.locks = {lock.id: lock for lock in sorted(locks, key=lambda pin: (pin.position, pin.id))}
        state = fingerprint({
            "scope": targets.binding_bytes(context, binding, "pins").hex(), "playlist": playlist_id,
            "snapshot": observed.snapshot_id if observed else None,
            "rows": [(uri, utc_text(date)) for uri, date in self.rows.keys] if self.rows else None,
            "pins": pin_evidence(locks), "tiers": [lock.lock_tier for lock in self.locks.values()],
        })
        self.revision = hmac.digest(signed_digest.key("raccoon.owner.pins.v1"), state.encode(), "sha256").hex()
        self.pins = {key: self._project(lock) for key, lock in self.locks.items()}
        slots = [pin.current_position for pin in self.pins.values()]
        self.unresolved = None in slots or len(set(slots)) != len(slots)

    def _project(self, lock):
        slot, proof = None, "unresolved"
        if self.rows is not None and (lock.occurrence_added_at is not None or lock.occurrence_snapshot_id):
            slot = self.rows.pin_position(lock.position, lock.track_uri,
                                          lock.occurrence_added_at, lock.occurrence_snapshot_id)
            if slot is not None:
                proof = "snapshot" if lock.occurrence_snapshot_id else "date"
        return SavedPin(
            pin_ref=make_ref("pin", self.workspace_id, lock.id), stored_position=lock.position + 1,
            current_position=slot + 1 if slot is not None else None, proof=proof, tier=lock.lock_tier,
            expires_at=utc_text(lock.expires_at),
        )

    def overview(self, request):
        return {
            "playlist_ref": request.playlist_ref, "revision": self.revision,
            "track_count": len(self.rows.keys) if self.rows else None, "active_pin_count": len(self.pins),
        }

    def clear_ids(self, request):
        if request.pin_refs is None:
            return list(self.pins)
        requested = set(request.pin_refs)
        selected = [key for key, pin in self.pins.items() if pin.pin_ref in requested]
        if len(selected) != len(request.pin_refs):
            raise ToolError("not_found")
        return selected

    def selection(self, request):
        if request.pin_ref is not None:
            key = parse_ref("pin", self.workspace_id, request.pin_ref)
            pin = self.pins.get(key)
            if pin is None:
                raise ToolError("not_found")
            return pin.current_position, pin, pin.proof
        if self.rows is None or self.unresolved:
            raise ToolError("pin_unresolved")
        position = request.position
        if position > len(self.rows.keys):
            raise ToolError("invalid_input")
        pin = next((item for item in self.pins.values() if item.current_position == position), None)
        if pin is not None:
            return position, pin, pin.proof
        uri, date = self.rows.keys[position - 1]
        proof = "date" if self.rows.dated_position(uri, date) == position - 1 else (
            "snapshot" if self.rows.snapshot_id else "unresolved"
        )
        return position, None, proof


def _inspect(context, request):
    target = _target(context, request)
    observed = _observe(context, target, write=False)
    return PinState(context, target, observed)


def list_pins(context, arguments):
    request = parse(PinList, arguments)
    state = _inspect(context, request)
    key = state.revision.encode()
    start, total = _page_bounds(request, key, len(state.pins))
    items = list(state.pins.values())[start:start + request.limit]
    end = start + len(items)
    cursor = _next_cursor(key, end, total) if end < total else None
    return PinPage(**state.overview(request), items=items, next_cursor=cursor).model_dump(mode="json")


def get_pin(context, arguments):
    request = parse(PinGet, arguments)
    state = _inspect(context, request)
    position, pin, proof = state.selection(request)
    return PinDetail(**state.overview(request), position=position, pin=pin, proof=proof).model_dump(mode="json")


def _review(request, state):
    if request.expected_revision != state.revision:
        raise ToolError("review_changed")
    public = {**state.overview(request), "spotify_write_now": False}
    if isinstance(request, PinClear):
        selected = state.clear_ids(request)
        public.update(action="pin.clear", selection="all", remove_count=len(selected))
        if request.pin_refs is not None:
            public.update(selection="selected", selected_pins=[state.pins[key].model_dump() for key in selected])
        changed = bool(selected)
    else:
        position, pin, proof = state.selection(request)
        public.update(action=f"pin.{request.action}", position=position, proof=proof,
                      saved_pin=pin.model_dump() if pin else None)
        if request.action == "unpin":
            changed = pin is not None
        elif proof == "unresolved" or state.unresolved:
            raise ToolError("pin_unresolved")
        elif request.action == "pin":
            public.update(tier="standard", lifetime_days=STANDARD_EXPIRY_DAYS)
            changed = pin is None
        else:
            if pin is None:
                raise ToolError("not_found")
            public.update(tier="super", lifetime_days=None)
            changed = pin.tier == "standard"
    if not changed:
        public["status"] = "no_changes"
    expiries = [pin.expires_at for pin in state.pins.values() if pin.expires_at]
    if expiries:
        public["expires_at"] = min(expiries)
    return public


def _request(tool, args):
    if tool not in (UPDATE, CLEAR):
        raise ToolError("invalid_input")
    return parse(PinUpdate if tool == UPDATE else PinClear, args)


def prepare(context, tool, args):
    request = _request(tool, args)
    target = _target(context, request)
    observed = _observe(context, target, write=True)
    public = _review(request, PinState(context, target, observed))
    return {"tool": tool, "args": args}, public


def _stage(request, state, playlist_id, review):
    if review.get("status") == "no_changes":
        raise ToolError("review_changed")
    wid = state.workspace_id
    receipt = {"status": "applied", "action": review["action"], "playlist_ref": request.playlist_ref}
    saved = review.get("saved_pin")
    lock_id = parse_ref("pin", wid, saved["pin_ref"]) if saved else None
    if isinstance(request, PinClear) or request.action == "unpin":
        # Never fall back to deletion by track URI. It can identify several different pins.
        lock_ids = state.clear_ids(request) if isinstance(request, PinClear) else [lock_id]
        if not lock_ids or None in lock_ids:
            raise ToolError("review_changed")
        count = TrackLockService.bulk_unlock(wid, playlist_id, lock_ids=lock_ids, commit=False)
        if count != len(lock_ids):
            raise ToolError("review_changed")
        kind, metadata = ActivityType.TRACK_UNLOCK, {"count": count}
        receipt.update(removed=count)
        if isinstance(request, PinClear) and request.pin_refs is not None:
            receipt["pin_refs"] = [item["pin_ref"] for item in review["selected_pins"]]
    else:
        slot = review["position"] - 1
        uri, date = state.rows.keys[slot]
        result = TrackLockService.toggle_lock(
            wid, playlist_id, uri, slot, lock_id=lock_id, added_at=date, create_only=lock_id is None,
            verify_pin_position=lock_id is not None, snapshot_id=state.rows.snapshot_id,
            create_snapshot_id=state.rows.snapshot_id if review["proof"] == "snapshot" else None,
            read_tracks=lambda: state.observed.tracks, commit=False,
        )
        if not result or result["lock_tier"] != review["tier"]:
            raise ToolError("review_changed")
        receipt.update(pin_ref=make_ref("pin", wid, result["id"]), tier=result["lock_tier"],
                       position=slot + 1, expires_at=result["expires_at"])
        kind, metadata = ActivityType.TRACK_LOCK, {"position": slot, "lock_tier": result["lock_tier"]}
    ActivityLogService.log(wid, kind, "Updated Workshop pins", playlist_id=playlist_id,
                           metadata=metadata, commit=False)
    return receipt


def apply(context, plan, *, prior_receipt, on_apply):
    """Use the existing execution and configuration locks through receipt commit."""
    request = _request(plan["tool"], plan["args"])
    observed = None

    def read_selection():
        nonlocal observed
        observed = _observe(context, target, write=True)

    def mutate(_observe_rows):
        previous = prior_receipt()
        if previous is not None:
            return previous
        state = PinState(context, target, observed)
        review = _review(request, state)
        receipt = _stage(request, state, target[-1], review)
        on_apply(receipt)
        db.session.commit()  # mutate_pins rolls back uncommitted work when it releases its locks.
        return receipt

    try:
        target = _target(context, request)
        return mutate_pins(target[-1], mutate, read_selection=read_selection, workspace_id=context.workspace_id)
    except PlaylistBusyError:
        raise ToolError("playlist_busy", retryable=True) from None
    except TrackLockConflict:
        raise ToolError("pin_unresolved") from None
    except ToolError as error:
        if error.code in ("not_found", "invalid_input"):
            raise ToolError("review_changed") from None
        raise
