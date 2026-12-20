"""Reconcile the next possible dispatch against a complete settled observation.

Spotify's uncached reads can lag a write we already know succeeded: right after
an acknowledged write they may return the new track list with the previous
snapshot_id, or (briefly) the previous track list entirely. Snapshot strings are
opaque and unique per revision, so this module judges an observation by its
complete ordered content and known snapshots. Positional writes require an
exact revision carrying the expected occurrence order.
"""

from .planner import TRACK_ADDED_AT, advance, content, is_move

STALE_READ = "stale_read"
CURRENT, STALE, CHANGED = "current", "stale", "changed"


def _remember(points, state, snapshot):
    if isinstance(snapshot, str) and snapshot:
        points.append((state, snapshot))


def walk(resource, batches):
    """Return the expected state and snapshot, the earlier known points, and the first unacknowledged batch."""
    expected, snapshot = resource["baseline"], resource.get("snapshot_id")
    # A compensating resource carries the forward chain it replaces.
    earlier, pending = [(state, known) for state, known in resource.get("earlier", [])], None
    for item in batches:
        if item["state"] == "acknowledged":
            _remember(earlier, expected, snapshot)
            _remember(earlier, expected, item.get("snapshot_before"))
            expected, snapshot = advance(expected, item), item.get("snapshot_id")
        else:
            pending = item
            break
    return expected, snapshot, earlier, pending


def observation_verdict(observed, expected, snapshot, earlier):
    """Judge one complete observation against the expected state of a write chain.

    CURRENT: the ordered content equals the expected state and the snapshot is
    the expected one or one this run already passed through (a lagging read of
    our own write returns the previous revision). A snapshot this run has never
    seen, even over identical content, belongs to another writer: the fence
    stays for unknown snapshots, and Spotify has been seen lagging only to
    revisions the run already knows. For positional moves, only the exact
    expected revision and its fingerprints are current.
    STALE: content and snapshot together equal a point this run already passed.
    A snapshot is never reused by a later revision, so this is a lagging read
    of an older state, not an edit.
    CHANGED: anything else.
    """
    positional = TRACK_ADDED_AT in expected
    current = content(observed, occurrences=positional)
    observed_snapshot = observed.get("snapshot_id")
    if current.get("scope") == "metadata":
        # A snapshot is no evidence for metadata-only content.
        return CURRENT if current == expected else CHANGED
    if current == expected:
        if observed_snapshot == snapshot and snapshot:
            return CURRENT
        if any(observed_snapshot == known for _, known in earlier):
            return STALE if positional else CURRENT
        return CURRENT if not snapshot and not positional else CHANGED
    if any(current == state and observed_snapshot == known for state, known in earlier):
        return STALE
    # The track list can lag while the snapshot is already fresh: an earlier state under the
    # latest acknowledged snapshot. A real edit always moves the snapshot, so this is a lag too.
    if snapshot and observed_snapshot == snapshot and any(current == state for state, _ in earlier):
        return STALE
    return CHANGED


def reconcile_resource(resource, batches, observed):
    """Return proposed acknowledgements or a conflict; never dispatch Spotify writes."""
    expected, snapshot, earlier, pending = walk(resource, batches)
    if TRACK_ADDED_AT not in resource["baseline"] and any(is_move(item) for item in batches):
        # Version 1 move plans written without occurrence evidence cannot prove their positions.
        return [], "occurrence_identity_unavailable"
    current = content(observed, occurrences=TRACK_ADDED_AT in expected)
    if TRACK_ADDED_AT in expected and TRACK_ADDED_AT not in current:
        return [], "occurrence_identity_unavailable"
    metadata_only = current.get("scope") == "metadata"
    verdict = observation_verdict(observed, expected, snapshot, earlier)
    mismatch = STALE_READ if verdict == STALE else "external_edit"
    if pending is None or pending["state"] in ("prepared", "rejected"):
        return ([], None) if verdict == CURRENT else ([], mismatch)
    if pending["state"] != "dispatched":
        return [], "invalid_journal"
    if is_move(pending):
        if not snapshot or pending.get("snapshot_before") != snapshot:
            return [], "snapshot_ambiguous"
        if verdict == CURRENT:
            # The same revision and rows can lag our write. Only a reader that
            # independently proves the observation is settled can authorize replay.
            if observed.get("settled") is True and advance(expected, pending) != expected:
                return [], "replay_settled"
            return [], "unsettled_dispatch"
        if current == advance(expected, pending):
            # An external writer can produce the same rows at an unknown revision.
            # Only a durable write response identifies the revision we produced.
            return [], "snapshot_ambiguous"
        return [], "unsettled_dispatch" if verdict == STALE else "external_edit"
    # A dispatched batch may or may not have landed, so here the snapshot is
    # evidence: a landed write always moves it to a revision we have not seen.
    compatible = metadata_only or not snapshot or observed.get("snapshot_id") == snapshot
    # A snapshot this run already passed is the same signature as the pre-dispatch one: a lagging read.
    lagged = compatible or any(observed.get("snapshot_id") == known for _, known in earlier)
    if current == advance(expected, pending):
        # A no-effect batch is safe to acknowledge without guessing a duplicate-sensitive cursor.
        if current != expected or lagged:
            if current != expected and pending["path"].endswith("/items") and lagged:
                # The new content under the pre-dispatch snapshot is the signature of a
                # lagging read, but it cannot be told from a foreign identical edit, so
                # a dispatched batch is neither acknowledged nor replayed.
                return [], "snapshot_ambiguous"
            return [pending], None
    if current == expected and lagged:
        # Only the exact pre-dispatch snapshot proves a replay is safe; an earlier snapshot is
        # the lag signature of a write that may have landed, so it is never replayed.
        if compatible and observed.get("settled") is True:
            return [], "replay_settled"
        return [], "unsettled_dispatch"
    return [], mismatch
