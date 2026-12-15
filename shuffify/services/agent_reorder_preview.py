"""Calculate the exact Newest First permutation of a complete owned playlist."""

from dataclasses import dataclass
from datetime import datetime

from shuffify.services.occurrence_moves import positional_save_fits_budget, range_move_count
from shuffify.services.shuffle_service import ShuffleService
from shuffify.services.track_lock_service import ObservedPinRows, TrackLockConflict, occurrence_date_from_spotify
from shuffify.services.workshop_commit_service import _READ_PAGE_SIZE
from shuffify.spotify.api import MAX_PLAYLIST_TRACKS

ALGORITHM = "NewestFirstShuffle"


class ReorderRejected(Exception):
    """A fixed code safe to translate for an agent."""

    def __init__(self, code, *, retryable=False, retry_after_s=None):
        super().__init__(code)
        self.code, self.retryable, self.retry_after_s = code, retryable, retry_after_s


@dataclass(frozen=True)
class RoutineOrder:
    sources: list[int]
    moves: int | None
    method: str
    digest: str


def _order_digest(snapshot_id, rows, sources, method):
    """Preserve the original positional-only digest when replaying a v1 review."""
    from shuffify.services.live_review_bindings import fingerprint

    return fingerprint({
        "snapshot_id": snapshot_id, "rows": rows, "sources": sources,
        **({"method": method} if method is not None else {}),
    })


def exact_order_digest(observed, sources, *, method=None):
    rows = [[row["uri"], row["added_at"]] for row in observed.tracks]
    return _order_digest(observed.snapshot_id, rows, sources, method)


def frozen_order_digest(baseline, sources, method):
    rows = list(zip(baseline["track_uris"], baseline["track_added_at"], strict=True))
    return _order_digest(baseline["snapshot_id"], rows, sources, method)


def validated_occurrences(observed, pins):
    """Prove the identity of every dated row and exact pin before any order is calculated."""
    if len(observed.tracks) > MAX_PLAYLIST_TRACKS:
        raise ReorderRejected("unsupported_order")
    rows = ObservedPinRows(observed.tracks, observed.snapshot_id)
    for track in observed.tracks:
        try:
            date = datetime.fromisoformat(track["added_at"])
            if date.utcoffset() is None:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise ReorderRejected("missing_date") from None
    if len(set(rows.keys)) != len(rows.keys):
        raise ReorderRejected("indistinguishable_copies")

    try:
        resolved = rows.resolve_locks(pins)
    except TrackLockConflict:
        raise ReorderRejected("pin_unresolved") from None
    if len(resolved) != len(pins):
        raise ReorderRejected("pin_unresolved")
    for pin in pins:
        # A dated pin may be relinked by Workshop after it moves. For this
        # review we require the same occurrence to still be in its pinned slot.
        evidence = pin.occurrence_added_at or pin.occurrence_snapshot_id
        if not evidence or pin.position not in resolved or resolved[pin.position][0] != pin.track_uri:
            raise ReorderRejected("pin_unresolved")
        if pin.occurrence_added_at is not None:
            value = pin.occurrence_added_at
            date = occurrence_date_from_spotify(value if isinstance(value, str) else value.isoformat())
            if rows.keys[pin.position][1] != date:
                raise ReorderRejected("pin_unresolved")
    return rows, {slot: pin[0] for slot, pin in resolved.items()}


def _newest_order(observed, pins):
    """Use occurrence evidence to keep each active pin at its saved position."""
    rows, locked = validated_occurrences(observed, pins)
    tracks = [{"uri": uri, "added_at": date.isoformat()} for uri, date in rows.keys]
    sources = list(ShuffleService.execute_occurrences(
        ALGORITHM, tracks, {"jitter": 1}, locked_positions=locked,
    ).sources) if tracks else []
    return sources, locked


def preview_newest_first(observed, pins):
    """One-off reorders and existing reviews always preserve the original added dates."""
    sources, locked = _newest_order(observed, pins)
    return sources, validated_moves(sources, len(observed.tracks), locked, observed_pages=observed.read_pages)


def _permutation_moves(sources, count, locked):
    if sorted(sources) != list(range(count)) or any(sources[slot] != slot for slot in locked):
        raise ReorderRejected("unsupported_order")
    return range_move_count(sources) if any(slot != source for slot, source in enumerate(sources)) else 0


def _check_move_budget(sources, observed_pages):
    if not positional_save_fits_budget(sources, read_page_size=_READ_PAGE_SIZE, observed_pages=observed_pages):
        raise ReorderRejected("too_many_moves")


def validated_moves(sources, count, locked, *, observed_pages):
    """A permutation must leave exact pins in place and fit the positional worker's read/write budget."""
    moves = _permutation_moves(sources, count, locked)
    if moves:
        _check_move_budget(sources, observed_pages)
    return moves


def preview_routine_order(observed, pins):
    """Choose and bind the write method before the owner confirms a manual saved run."""
    sources, locked = _newest_order(observed, pins)
    count = len(observed.tracks)
    moves = _permutation_moves(sources, count, locked)
    if not moves:
        method = "no_change"
    elif count <= 100 or moves == 1:
        _check_move_budget(sources, observed.read_pages)
        method = "move"
    else:
        # Replacement re-stamps all rows. A duplicate URI would destroy copy-level proof.
        if len({row["uri"] for row in observed.tracks}) != count:
            raise ReorderRejected("indistinguishable_copies")
        # Even a unique pin would lose its identity if the second batch failed and
        # compensation rebuilt the original URIs with different dates.
        if locked:
            raise ReorderRejected("pin_unresolved")
        method, moves = "replace", None
    return RoutineOrder(sources, moves, method, exact_order_digest(observed, sources, method=method))
