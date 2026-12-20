"""Pins belong to one row of a playlist, not to every row sharing a URI."""

from datetime import datetime, timedelta, timezone

import pytest

from raccoon.enums import LockTier
from raccoon.models.db import TrackLock, db
from raccoon.services.track_lock_service import TrackLockConflict, TrackLockService
from tests.workspaces import new_workspace

PLAYLIST = "playlist_dup"
K, H, FOURTH = "spotify:track:k", "spotify:track:h", "spotify:track:i"
DUP = "spotify:track:dup"
BEFORE = [K, DUP, H, FOURTH, DUP]  # [K, O, H, I, N]


@pytest.fixture
def workspace(app_ctx):
    row = new_workspace(spotify_id="lock_occ_user", display_name="Lock Occ")
    db.session.add(row)
    db.session.commit()
    return row


def positions(workspace):
    return sorted(
        (lock.position, lock.track_uri, lock.lock_tier)
        for lock in TrackLockService.get_locks_for_playlist(workspace.id, PLAYLIST)
    )


def test_pinning_the_second_copy_leaves_the_first_pin_alone(workspace):
    first = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1)
    second = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 4)
    assert first["id"] != second["id"]
    assert positions(workspace) == [
        (1, DUP, LockTier.STANDARD), (4, DUP, LockTier.STANDARD),
    ]


def test_toggle_by_lock_id_cycles_only_that_pin(workspace):
    first = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1)
    TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 4)
    upgraded = TrackLockService.toggle_lock(
        workspace.id, PLAYLIST, DUP, 1, lock_id=first["id"],
    )
    assert upgraded["lock_tier"] == LockTier.SUPER
    assert positions(workspace) == [
        (1, DUP, LockTier.SUPER), (4, DUP, LockTier.STANDARD),
    ]
    TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1, lock_id=first["id"])
    assert positions(workspace) == [(4, DUP, LockTier.STANDARD)]


def test_observed_positions_refuse_an_unanchored_dated_tie(workspace):
    date = datetime(2026, 10, 16, tzinfo=timezone.utc)
    TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1, added_at=date)
    rows = [{"uri": DUP, "added_at": date.isoformat()}] * 2

    with pytest.raises(TrackLockConflict, match="Remove the affected lock"):
        TrackLockService.get_observed_locked_positions(workspace.id, PLAYLIST, rows, "fresh")


def test_noop_reconciliation_preserves_legacy_pin_with_tied_predating_dates(workspace):
    pin = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1)
    date = "2026-10-16T00:00:00Z"
    uris = [DUP, DUP]
    TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, uris, before_uris=uris, before_added_at=[date, date], after_added_at=[date, date],
        before_snapshot_id="same", after_snapshot_id="same",
    )

    saved = db.session.get(TrackLock, pin["id"])
    assert (saved.position, saved.occurrence_added_at, saved.occurrence_snapshot_id) == (1, None, None)


def test_lock_id_for_another_uri_conflicts_and_changes_nothing(workspace):
    other = TrackLockService.toggle_lock(workspace.id, PLAYLIST, K, 0)
    with pytest.raises(TrackLockConflict):
        TrackLockService.toggle_lock(
            workspace.id, PLAYLIST, DUP, 1, lock_id=other["id"],
        )
    assert positions(workspace) == [(0, K, LockTier.STANDARD)]


def test_reconcile_keeps_the_pin_on_the_original_copy(workspace):
    TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1)
    after = [DUP, DUP, K, H, FOURTH]  # newest copy N (old 4) first, O (old 1) still at 1
    TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, after, sources=[4, 1, 0, 2, 3], before_uris=BEFORE,
    )
    assert positions(workspace) == [(1, DUP, LockTier.STANDARD)]


def test_reconcile_follows_the_pinned_copy_when_it_moves(workspace):
    TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 4)  # the newer copy
    after = [DUP, DUP, K, H, FOURTH]
    TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, after, sources=[4, 1, 0, 2, 3], before_uris=BEFORE,
    )
    assert positions(workspace) == [(0, DUP, LockTier.STANDARD)]


def test_reconcile_drops_only_the_removed_copys_pin(workspace):
    TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1)
    TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 4)
    after = [K, DUP, H, FOURTH]  # O (old 1) removed
    TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, after, sources=[0, 4, 2, 3], before_uris=BEFORE,
    )
    assert positions(workspace) == [(1, DUP, LockTier.STANDARD)]


def test_reconcile_with_a_stale_position_and_one_copy_follows_that_copy(workspace):
    TrackLockService.toggle_lock(workspace.id, PLAYLIST, H, 0)  # stale: H sits at 2
    TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, [H, K, DUP, FOURTH, DUP],
        sources=[2, 0, 1, 3, 4], before_uris=BEFORE,
    )
    assert positions(workspace) == [(0, H, LockTier.STANDARD)]


def test_reconcile_never_guesses_between_copies_with_a_stale_position(workspace):
    TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 0)  # K sits at 0
    TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, [DUP, DUP, K, H, FOURTH],
        sources=[4, 1, 0, 2, 3], before_uris=BEFORE,
    )
    assert positions(workspace) == []


def test_legacy_reconcile_keeps_a_pin_whose_slot_still_holds_the_uri(workspace):
    TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1)
    TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, [DUP, DUP, K, H, FOURTH],
    )
    assert positions(workspace) == [(1, DUP, LockTier.STANDARD)]


def test_legacy_reconcile_does_not_pick_a_copy_when_the_slot_changed(workspace):
    TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1)
    TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, [K, H, DUP, FOURTH, DUP],
    )
    assert positions(workspace) == []


def test_legacy_reconcile_still_moves_a_unique_uri(workspace):
    TrackLockService.toggle_lock(workspace.id, PLAYLIST, H, 2)
    TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, [H, K, DUP, FOURTH, DUP],
    )
    assert positions(workspace) == [(0, H, LockTier.STANDARD)]


def test_locked_uris_are_unchanged_for_rotation(workspace):
    TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1)
    assert TrackLockService.get_locked_uris(workspace.id, PLAYLIST) == {DUP}
    assert TrackLockService.get_locked_positions(workspace.id, PLAYLIST) == {1: DUP}


def test_toggle_stores_the_pinned_rows_added_at_and_serializes_it(workspace):
    added = datetime(2026, 10, 16, tzinfo=timezone.utc)
    result = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1, added_at=added)
    assert result["added_at"] == added.isoformat()
    legacy = TrackLockService.toggle_lock(workspace.id, PLAYLIST, K, 0)
    assert legacy["added_at"] is None
    upgraded = TrackLockService.toggle_lock(
        workspace.id, PLAYLIST, DUP, 1, lock_id=result["id"],
    )
    assert upgraded["added_at"] == added.isoformat()


def test_stale_lock_id_conflicts_even_for_the_same_uri_and_slot(workspace):
    first = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1)
    other = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 4)
    with pytest.raises(TrackLockConflict):
        TrackLockService.toggle_lock(
            workspace.id, PLAYLIST, DUP, 1, lock_id=other["id"] + 999,
        )
    assert first["id"] != other["id"]
    assert positions(workspace) == [
        (1, DUP, LockTier.STANDARD), (4, DUP, LockTier.STANDARD),
    ]


def test_deleted_lock_id_cannot_cycle_a_recreated_pin(workspace):
    added = datetime(2026, 10, 16, tzinfo=timezone.utc)
    pin = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1, added_at=added)
    TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1, lock_id=pin["id"])
    assert TrackLockService.toggle_lock(
        workspace.id, PLAYLIST, DUP, 1, lock_id=pin["id"],
    ) is None

    replacement = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1, added_at=added)
    assert replacement["id"] > pin["id"]
    with pytest.raises(TrackLockConflict):
        TrackLockService.toggle_lock(
            workspace.id, PLAYLIST, DUP, 1, lock_id=pin["id"], added_at=added,
        )
    assert positions(workspace) == [(1, DUP, LockTier.STANDARD)]


def test_conflicting_added_at_refuses_to_retarget_by_id_or_slot(workspace):
    old = datetime(2026, 10, 16, tzinfo=timezone.utc)
    new = datetime(2026, 12, 11, 23, 42, tzinfo=timezone.utc)
    pin = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1, added_at=old)
    for kwargs in ({"lock_id": pin["id"]}, {}):
        with pytest.raises(TrackLockConflict):
            TrackLockService.toggle_lock(
                workspace.id, PLAYLIST, DUP, 1, added_at=new, **kwargs,
            )
    assert positions(workspace) == [(1, DUP, LockTier.STANDARD)]
    same = TrackLockService.toggle_lock(
        workspace.id, PLAYLIST, DUP, 1, lock_id=pin["id"], added_at=old,
    )
    assert same["lock_tier"] == LockTier.SUPER


@pytest.mark.parametrize("keep_old", [True, False])
def test_dated_pin_follows_verified_old_row_from_a_stale_duplicate_slot(workspace, keep_old):
    old = datetime(2026, 10, 16, tzinfo=timezone.utc)
    new = "2026-12-11T23:42:00Z"
    pin = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1, added_at=old)
    # A Spotify edit swapped the copies: the old pin's slot now holds the newer row.
    # This save keeps the newer row and either moves or removes the old one.
    sources = [1, 4, 2, 3, 0] if keep_old else [1, 2, 3, 0]
    before_dates = [None, new, None, None, "2026-10-15T20:00:00-04:00"]
    TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, [BEFORE[i] for i in sources],
        sources=sources, before_uris=BEFORE, before_added_at=before_dates,
        after_added_at=[before_dates[i] for i in sources],
    )
    result = TrackLockService.get_locks_for_playlist(workspace.id, PLAYLIST)
    if keep_old:
        assert [(lock.id, lock.position, lock.occurrence_added_at) for lock in result] == [
            (pin["id"], 1, old),
        ]
    else:
        assert result == []


def test_legacy_reconcile_keeps_one_pin_when_two_copies_collapse_to_one_slot(workspace):
    on_slot = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1)
    TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 4)
    updated = TrackLockService.update_positions_after_reorder(workspace.id, PLAYLIST, [K, DUP])
    assert updated == 1
    result = TrackLockService.get_locks_for_playlist(workspace.id, PLAYLIST)
    assert [(lock.id, lock.position) for lock in result] == [(on_slot["id"], 1)]


def test_legacy_reconcile_prefers_active_pin_when_both_pins_move_to_one_slot(workspace):
    expired = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1)
    active = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 4)
    db.session.get(TrackLock, expired["id"]).expires_at = datetime(2000, 1, 1, tzinfo=timezone.utc)
    db.session.commit()
    updated = TrackLockService.update_positions_after_reorder(workspace.id, PLAYLIST, [DUP])
    assert updated == 1
    result = TrackLockService.get_locks_for_playlist(workspace.id, PLAYLIST)
    assert [(lock.id, lock.position) for lock in result] == [(active["id"], 0)]


@pytest.mark.parametrize("sources", [[4, 1], [1], None])
def test_legacy_pin_follows_the_only_predating_copy_and_rebinds_after_replacement(workspace, sources):
    pin = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1)
    created = datetime.fromisoformat(pin["created_at"])
    old, new, replacement = [
        (created + timedelta(days=days)).isoformat() for days in (-1, 1, 2)
    ]
    surviving_sources = [1] if sources is None else sources
    TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, [DUP] * len(surviving_sources),
        sources=sources, before_uris=BEFORE, before_added_at=[None, new, None, None, old],
        after_added_at=[replacement] * len(surviving_sources) if sources else [new],
    )

    result = TrackLockService.get_locks_for_playlist(workspace.id, PLAYLIST)
    if sources == [4, 1]:
        assert [(lock.id, lock.position, lock.to_dict()["added_at"]) for lock in result] == [
            (pin["id"], 0, replacement),
        ]
    else:
        assert result == []


@pytest.mark.parametrize("same_date", [True, False])
def test_legacy_pin_uses_exact_slot_for_indistinguishable_predating_copies(workspace, same_date):
    pin = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1)
    created = datetime.fromisoformat(pin["created_at"])
    earlier, old, replacement = [
        (created + timedelta(days=days)).isoformat() for days in (-2, -1, 1)
    ]
    TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, [DUP, DUP],
        sources=[4, 1], before_uris=BEFORE,
        before_added_at=[None, old, None, None, old if same_date else earlier],
        after_added_at=[replacement, replacement],
    )

    result = TrackLockService.get_locks_for_playlist(workspace.id, PLAYLIST)
    if same_date:
        assert [(lock.id, lock.position, lock.to_dict()["added_at"]) for lock in result] == [
            (pin["id"], 1, replacement),
        ]
    else:
        assert result == []


def test_legacy_pin_does_not_follow_a_slot_holding_only_a_newer_copy(workspace):
    pin = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 0)
    newer = (datetime.fromisoformat(pin["created_at"]) + timedelta(days=1)).isoformat()
    updated = TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, [DUP],
        sources=[0], before_uris=[DUP], before_added_at=[newer], after_added_at=[newer],
    )
    assert updated == 0
    assert positions(workspace) == []


@pytest.mark.parametrize("pin_kind", ["dated", "legacy", "undated"])
def test_replacement_without_sources_rebinds_a_uri_unique_on_both_sides(workspace, pin_kind):
    original = datetime.now(timezone.utc) - timedelta(days=1)
    pin = TrackLockService.toggle_lock(
        workspace.id, PLAYLIST, DUP, 1, added_at=original if pin_kind == "dated" else None,
    )
    created = datetime.fromisoformat(pin["created_at"])
    replacement = (created + timedelta(days=1)).isoformat()
    TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, [DUP, K],
        before_uris=[K, DUP], before_added_at=[None, None if pin_kind == "undated" else original.isoformat()],
        after_added_at=[replacement, replacement],
    )
    result = TrackLockService.get_locks_for_playlist(workspace.id, PLAYLIST)
    assert [(lock.id, lock.position, lock.to_dict()["added_at"]) for lock in result] == [
        (pin["id"], 0, replacement),
    ]


def test_no_sources_does_not_rebind_a_missing_dated_occurrence_to_a_new_copy(workspace):
    old = datetime(2026, 10, 16, tzinfo=timezone.utc)
    newer = "2026-12-10T00:00:00Z"
    TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1, added_at=old)
    updated = TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, [DUP],
        before_uris=[K, DUP], before_added_at=[None, newer], after_added_at=[newer],
    )
    assert updated == 0
    assert positions(workspace) == []


@pytest.mark.parametrize(
    "before_date, after_date",
    [(None, None), (None, "2099-01-01T00:00:00Z"), ("2026-10-16T00:00:00Z", "2026-10-16T00:00:00Z")],
)
def test_no_sources_does_not_transfer_a_pin_when_indistinguishable_copies_collapse(
    workspace, before_date, after_date,
):
    TrackLockService.toggle_lock(
        workspace.id, PLAYLIST, DUP, 0,
        added_at=datetime.fromisoformat(before_date) if before_date is not None else None,
    )
    updated = TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, [DUP],
        before_uris=[DUP, DUP], before_added_at=[before_date, before_date],
        after_added_at=[after_date],
    )
    assert updated == 0
    assert positions(workspace) == []


def test_no_sources_keeps_a_distinct_dated_copy_when_its_sibling_is_removed(workspace):
    before_date = "2026-10-16T00:00:00Z"
    pin = TrackLockService.toggle_lock(
        workspace.id, PLAYLIST, DUP, 1, added_at=datetime.fromisoformat(before_date),
    )
    updated = TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, [DUP],
        before_uris=[DUP, DUP], before_added_at=["2026-12-10T00:00:00Z", before_date],
        after_added_at=[before_date],
    )
    assert updated == 1
    result = TrackLockService.get_locks_for_playlist(workspace.id, PLAYLIST)
    assert [(lock.id, lock.position) for lock in result] == [(pin["id"], 0)]


def test_legacy_pin_does_not_transfer_to_known_predating_copy_with_undated_sibling(workspace):
    pin = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 0)
    created = datetime.fromisoformat(pin["created_at"])
    old = (created - timedelta(days=1)).isoformat()
    replacement = (created + timedelta(days=1)).isoformat()

    updated = TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, [DUP],
        sources=[1], before_uris=[DUP, DUP], before_added_at=[None, old],
        after_added_at=[replacement],
    )

    assert updated == 0
    assert positions(workspace) == []


@pytest.mark.parametrize("after_date", [None, "unavailable"])
def test_verified_surviving_pin_keeps_known_timestamp_when_after_date_is_missing(workspace, after_date):
    old = datetime(2026, 10, 16, tzinfo=timezone.utc)
    pin = TrackLockService.toggle_lock(workspace.id, PLAYLIST, DUP, 1, added_at=old)
    TrackLockService.update_positions_after_reorder(
        workspace.id, PLAYLIST, [DUP],
        sources=[1], before_uris=[K, DUP], before_added_at=[None, old.isoformat()],
        after_added_at=[after_date],
    )
    result = TrackLockService.get_locks_for_playlist(workspace.id, PLAYLIST)
    assert [(lock.id, lock.position, lock.occurrence_added_at) for lock in result] == [
        (pin["id"], 0, old),
    ]
