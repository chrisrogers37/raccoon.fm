"""Preflight rules for the exact Workshop draft, before any Spotify access."""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from raccoon.services.occurrence_moves import positional_save_fits_budget
from raccoon.shuffle_algorithms.utils import assign_occurrence_sources

WorkshopSaveMode = Literal["unchanged", "move", "add", "remove", "replace"]
READ_PAGE_SIZE = 50
_ISO_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")


@dataclass(frozen=True)
class SavePlan:
    mode: WorkshopSaveMode | None = None
    error: str | None = None
    uris: tuple[str, ...] = ()
    position: int | None = None


def _date_identity(stamp):
    if stamp and _ISO_STAMP.fullmatch(stamp):
        try:
            return datetime.fromisoformat(stamp).astimezone(timezone.utc).isoformat(timespec="milliseconds")
        except (ValueError, OverflowError):
            pass
    return stamp or None


def ambiguous_groups(baseline, added_at):
    """Repeated songs with missing or shared dates depend on a stable snapshot."""
    counts = Counter(baseline)
    groups, seen = set(), set()
    for uri, stamp in zip(baseline, added_at):
        if counts[uri] < 2:
            continue
        stamp = _date_identity(stamp)
        if stamp is None or (uri, stamp) in seen:
            groups.add(uri)
        seen.add((uri, stamp))
    return groups


def crosses_identical_rows(baseline, added_at, sources):
    """A provider read cannot prove a change to the order of identical copies."""
    latest = {}
    for source in sources:
        row = (baseline[source], _date_identity(added_at[source]))
        if latest.get(row, -1) > source:
            return True
        latest[row] = source
    return False


def large_workshop_order(baseline, sources):
    """Only a large permutation of unique rows can use reviewed replacement."""
    return (len(baseline) > 100 and len(set(baseline)) == len(baseline)
            and sources is not None and len(sources) == len(baseline) and None not in sources)


def rows_to_move(observed, desired):
    """The current row for each place of ``desired``, or None when the save cannot move the rows.

    A moved row keeps its added date. Copies of one song keep the order they have now.
    """
    try:
        sources = assign_occurrence_sources(observed.tracks, desired)
    except ValueError:
        return None
    plan = plan_workshop_save(observed.track_uris, desired, sources, observed.track_added_at, observed.snapshot_id,
                              observed_pages=observed.read_pages)
    return sources if plan.mode == "move" else None


def plan_workshop_save(baseline, desired, sources, added_at, snapshot_id, *, reviewed_mode=None, observed_pages=0):
    """Classify the reviewed effect. Keep in sync with core/save-plan.ts."""
    if sources is None or added_at is None:
        return SavePlan(error="missing_row_provenance")
    if list(sources) == list(range(len(baseline))):
        return SavePlan(mode="unchanged")
    if list(baseline) == list(desired) and None in sources:
        return SavePlan(error="same_uri_replacement")
    retained = [source for source in sources if source is not None]
    if len(retained) == len(baseline) == len(desired):
        # A pinned order or an older review may have selected a date-preserving
        # move. Never silently switch the reviewed method at admission or dispatch.
        replaceable = large_workshop_order(baseline, sources)
        if reviewed_mode == "replace" and replaceable:
            return SavePlan(mode="replace")
        if not positional_save_fits_budget(sources, read_page_size=READ_PAGE_SIZE, observed_pages=observed_pages):
            if replaceable and reviewed_mode is None:
                return SavePlan(mode="replace")
            return SavePlan(error="positional_save_too_large")
        if crosses_identical_rows(baseline, added_at, sources):
            return SavePlan(error="indistinguishable_occurrences")
        if not snapshot_id and ambiguous_groups(baseline, added_at):
            return SavePlan(error="occurrence_snapshot_required")
        return SavePlan(mode="move")
    if not snapshot_id and ambiguous_groups(baseline, added_at):
        return SavePlan(error="occurrence_snapshot_required")

    if len(retained) == len(baseline) and retained == list(range(len(baseline))):
        start = sources.index(None)
        stop = start + len(desired) - len(baseline)
        if all(source is None for source in sources[start:stop]):
            return SavePlan(mode="add", uris=tuple(desired[start:stop]), position=start)

    if len(retained) == len(desired) and retained == sorted(retained):
        remaining_uris = set(desired)
        retained_sources = set(retained)
        removed_uris = dict.fromkeys(uri for i, uri in enumerate(baseline) if i not in retained_sources)
        if not remaining_uris.intersection(removed_uris):
            return SavePlan(mode="remove", uris=tuple(removed_uris))

    return SavePlan(mode="replace")


def pinned_save_error(mode, baseline, added_at, snapshot_id, sources, pins):
    """Refuse a save that cannot keep every locked copy. Keep in sync with core/save-plan.ts."""
    if not pins or mode not in ("add", "remove", "replace"):
        return None
    if mode == "replace":
        return "pin_unresolved"
    from raccoon.services.track_lock_service import ObservedPinRows, TrackLockConflict

    rows = ObservedPinRows(
        [{"uri": uri, "added_at": stamp} for uri, stamp in zip(baseline, added_at, strict=True)],
        snapshot_id,
    )
    try:
        locked = rows.resolve_locks(pins)
    except TrackLockConflict:
        locked = {}
    if len(locked) != len(pins) or any(i >= len(sources) or sources[i] != i for i in locked):
        return "pin_moved"
    return None


SAVE_PLAN_ERRORS = {
    "missing_row_provenance": "The exact draft rows could not be verified. Your edits are still here.",
    "indistinguishable_occurrences": (
        "Spotify cannot verify a swap between copies of the same song with identical or missing added dates. "
        "Undo that swap or edit the draft before saving."
    ),
    "occurrence_snapshot_required": (
        "Spotify did not provide the playlist version needed to identify these copies. "
        "Your edits are still here."
    ),
    "positional_save_too_large": (
        "This reorder needs too many Spotify requests to save safely. "
        "Undo the shuffle or save smaller changes."
    ),
    "same_uri_replacement": "To replace a track with the same song, save the removal before adding it again.",
    "review_mode_changed": "The Spotify save method changed. Review this draft again before saving.",
    "pin_moved": (
        "This save cannot keep every locked track in place. "
        "Undo the change, or use Unlock all tracks now in Track locks."
    ),
    "pin_unresolved": (
        "This save would replace the whole playlist and reset its locked tracks. "
        "Undo the change, try a smaller one, or use Unlock all tracks now in Track locks."
    ),
}
