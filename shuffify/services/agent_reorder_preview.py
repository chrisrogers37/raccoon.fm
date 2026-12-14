"""Calculate the exact Newest First permutation of a complete owned playlist."""

from datetime import datetime

from shuffify.services.occurrence_moves import plan_moves, positional_save_fits_budget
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


def preview_newest_first(observed, pins):
    """Use occurrence evidence to keep each active pin at its saved position."""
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
            date = occurrence_date_from_spotify(pin.occurrence_added_at.isoformat())
            if rows.keys[pin.position][1] != date:
                raise ReorderRejected("pin_unresolved")
    tracks = [{"uri": uri, "added_at": date.isoformat()} for uri, date in rows.keys]
    sources = list(ShuffleService.execute_occurrences(
        ALGORITHM, tracks, {"jitter": 1}, locked_positions={slot: pin[0] for slot, pin in resolved.items()},
    ).sources) if tracks else []
    if sorted(sources) != list(range(len(tracks))) or any(sources[slot] != slot for slot in resolved):
        raise ReorderRejected("unsupported_order")
    changed = any(slot != source for slot, source in enumerate(sources))
    if changed and not positional_save_fits_budget(sources, read_page_size=_READ_PAGE_SIZE):
        raise ReorderRejected("too_many_moves")
    return sources, len(plan_moves(sources)) if changed else 0
