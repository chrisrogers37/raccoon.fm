"""Plan and check an in-place reorder that keeps every row's ``added_at``.

Replacement cannot specify the original ``added_at``. Use positional moves
and verify the dates against readback. These helpers are pure: they
compute the moves for a permutation given as per-slot source indices, and
compare what Spotify returns with the rows each slot should hold. Nothing
here talks to Spotify.
"""

from bisect import bisect_left
from typing import List, Optional, Sequence, Tuple

Fingerprint = Tuple[str, Optional[str]]

# At 200 ms per request this budgets 150 s of provider I/O within the
# worker's 240 s attempt, leaving room for checkpoints and latency.
_POSITIONAL_REQUEST_BUDGET = 750
# Spotify documents a 100-URI write limit. Range moves use indices, not URIs.
# Keep each range at most this large until larger ranges have live evidence.
_MAX_RANGE_ROWS = 100


def _stationary_sources(sources: Sequence[Optional[int]]) -> set[int]:
    """Find a longest increasing subsequence of baseline indices to leave in place."""
    if any(source is None for source in sources) or sorted(sources) != list(range(len(sources))):
        raise ValueError("Only a rearrangement of the existing rows can be moved in place.")
    tails = []
    tail_slots = []
    previous = [-1] * len(sources)
    for slot, source in enumerate(sources):
        rank = bisect_left(tails, source)
        if rank:
            previous[slot] = tail_slots[rank - 1]
        if rank == len(tails):
            tails.append(source)
            tail_slots.append(slot)
        else:
            tails[rank] = source
            tail_slots[rank] = slot

    stationary = set()
    slot = tail_slots[-1] if tail_slots else -1
    while slot != -1:
        stationary.add(sources[slot])
        slot = previous[slot]
    return stationary


def positional_save_requests(sources: Sequence[int], *, read_page_size: int, observed_pages: int = 0) -> int:
    """Estimate requests using at least as many pages as the latest complete read.

    Preparation and service readback each scan once, and so does the journal
    before each move. It uses paired scans for freezing, opening and closing
    dispatch, accepting the step, and final worker verification before
    publication. Budget for independent pairs even when a fresh Workshop
    move can share consecutive scans before its first write. That keeps
    recovery and admission limits stable. Each scan is bracketed by two metadata reads,
    and each pair includes a final metadata check. Further changes to page
    lengths, retries, and the pair after a look that does not show the
    expected rows remain subject to the worker's existing deadlines.
    """
    rows = len(sources)
    pages = max(1, observed_pages, (rows + read_page_size - 1) // read_page_size)
    scan = pages + 2
    paired_scan = 2 * scan + 1
    moves = range_move_count(sources)
    return 2 * scan + 5 * paired_scan + moves * (scan + 1)


def positional_save_fits_budget(sources: Sequence[int], *, read_page_size: int, observed_pages: int = 0) -> bool:
    return positional_save_requests(
        sources, read_page_size=read_page_size, observed_pages=observed_pages,
    ) <= _POSITIONAL_REQUEST_BUDGET


def plan_moves(sources: Sequence[Optional[int]]) -> List[Tuple[int, int]]:
    """Moves of one row, as (range_start, insert_before), that turn the
    baseline order into the slot order ``sources`` (baseline index per slot).

    ``insert_before`` follows Spotify: the index in the list before the row
    is taken out. Only a pure permutation can be moved; adds and removals
    need a different write, so None entries or a non-permutation raise
    ValueError. Rows retained in baseline order stay in place relative to
    one another, minimizing the number of single-row writes.
    """
    stationary = _stationary_sources(sources)
    anchors = (source for source in sources if source in stationary)
    anchor = next(anchors, None)
    current = list(range(len(sources)))
    moves = []
    for source in sources:
        if source == anchor:
            anchor = next(anchors, None)
            continue
        start = current.index(source)
        before = len(current) if anchor is None else current.index(anchor)
        moves.append((start, before))
        current.insert(before - 1 if start < before else before, current.pop(start))
    return moves


def _blocks(sources: Sequence[int]) -> tuple[list[int], list[int]]:
    """Partition the target into contiguous ascending runs of original positions.

    Each run can be moved intact. Number runs in original order so the existing
    single-item planner can treat a run as one item. Split long runs *before*
    choosing stationary blocks so the request budget counts actual writes.
    """
    if (any(type(source) is not int for source in sources)
            or sorted(sources) != list(range(len(sources)))):
        raise ValueError("Only a rearrangement of the existing rows can be moved in place.")
    lengths = {}
    slot = 0
    while slot < len(sources):
        start = sources[slot]
        length = 1
        while (length < _MAX_RANGE_ROWS and slot + length < len(sources)
               and sources[slot + length] == start + length):
            length += 1
        lengths[start] = length
        slot += length

    by_position = sorted(lengths)
    rank = {source: index for index, source in enumerate(by_position)}
    return [rank[source] for source in lengths], [lengths[source] for source in by_position]


def range_move_count(sources: Sequence[int]) -> int:
    """Count block writes without simulating every move of an over-budget permutation."""
    order, _ = _blocks(sources)
    return len(order) - len(_stationary_sources(order))


def plan_ranges(sources: Sequence[int]) -> list[tuple[int, int, int]]:
    """Translate block moves to Spotify (start, insert_before, length) on the evolving playlist."""
    order, lengths = _blocks(sources)
    moves = []
    for start, before in plan_moves(order):
        # Both indices refer to the same pre-move snapshot, including for forward moves.
        moves.append((sum(lengths[:start]), sum(lengths[:before]), lengths[start]))
        length = lengths.pop(start)
        lengths.insert(before - 1 if start < before else before, length)
    return moves


def fingerprints(tracks: Sequence[dict]) -> List[Fingerprint]:
    """(uri, added_at) per row: the identity Spotify lets us observe."""
    return [(track["uri"], track.get("added_at")) for track in tracks]


def verify_occurrences(
    baseline: Sequence[Fingerprint],
    sources: Sequence[int],
    observed: Sequence[Fingerprint],
) -> bool:
    """True when each slot holds the very row (same URI *and* added_at) that
    ``sources`` assigned to it.

    A URI-only comparison cannot see two copies swap. Rows with the same
    fingerprint are indistinguishable, so their swap is not a difference.
    """
    return [baseline[source] for source in sources] == list(observed)
