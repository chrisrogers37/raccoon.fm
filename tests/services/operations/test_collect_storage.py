"""Required Collect/Drip database changes stay inside the caller's explicit transaction."""

import importlib
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from raccoon.enums import PendingRaidStatus
from raccoon.models.db import PendingRaidTrack, ScrapedPlaylistCache, UpstreamSource, db
from raccoon.services.pending_raid_service import PendingRaidSelectionError
from tests.services.operations.test_crash_recovery import uri
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import add_owners, new_workspace


def helpers():
    return importlib.import_module('raccoon.services.operations.executors.collect_storage')


@pytest.fixture
def owner(db_app):
    workspace = new_workspace(spotify_id='collector')
    db.session.add(workspace)
    db.session.commit()
    return workspace.id


def pending(workspace_id, value, status=PendingRaidStatus.PENDING, **fields):
    return PendingRaidTrack(**{'workspace_id': workspace_id, 'target_playlist_id': 'target', 'track_uri': value,
                               'track_name': 'Track', 'status': status, **fields})


def test_captures_exclude_all_historical_statuses_but_only_freeze_pending_promotion_rows(owner):
    store = helpers()
    db.session.add_all([pending(owner, uri(1)), pending(owner, uri(2), PendingRaidStatus.DISMISSED),
                        pending(owner, uri(3), PendingRaidStatus.PROMOTED)])
    db.session.commit()
    with Session(db.engine) as storage:
        assert store.capture_pending_uris(storage, owner, 'target') == (uri(1), uri(2), uri(3))
        rows = store.capture_pending_rows(storage, owner, 'target')
        assert [row.track_uri for row in rows] == [uri(1)]
        assert rows[0].status == 'pending'


def test_only_waiting_rows_without_a_name_get_one(owner):
    store = helpers()
    other = new_workspace(spotify_id='other')
    db.session.add(other)
    db.session.flush()
    bare = {'track_name': 'Unknown', 'track_artists': ''}
    db.session.add_all([
        pending(owner, uri(1), **bare), pending(owner, uri(2)),
        pending(owner, uri(3), track_name='Unknown', track_artists='A real artist'),
        pending(owner, uri(4), PendingRaidStatus.PROMOTED, **bare),
        pending(owner, uri(5), PendingRaidStatus.DISMISSED, **bare),
        pending(owner, uri(6), target_playlist_id='elsewhere', **bare), pending(other.id, uri(7), **bare),
        pending(owner, uri(8), track_name='Unknown', track_artists=None),
    ])
    db.session.commit()
    songs = [{'uri': uri(n), 'name': f'Song {n}', 'artists': ['First', 'Second'], 'album_name': 'Album',
              'album_image_url': 'https://i.example/1', 'duration_ms': 9} for n in range(1, 8)]
    with Session(db.engine) as storage:
        assert store.read_nameless_uris(storage, owner, 'target') == {uri(1), uri(8)}
        named, = store.name_waiting_rows(storage, owner, 'target', songs)
        storage.commit()
        # The second time there is nothing left to name.
        assert store.name_waiting_rows(storage, owner, 'target', songs) == []
    rows = {row.track_uri: row for row in PendingRaidTrack.query.all()}
    first = rows[uri(1)]
    assert first.id == named and (first.track_name, first.track_artists, first.track_artist_names) == (
        'Song 1', 'First, Second', ['First', 'Second'])
    assert (first.track_album, first.track_image_url, first.track_duration_ms) == ('Album', 'https://i.example/1', 9)
    assert first.status == PendingRaidStatus.PENDING and first.resolved_at is None
    assert [rows[uri(n)].track_name for n in range(2, 9)] == ['Track'] + ['Unknown'] * 6


@pytest.mark.integration
def test_a_row_that_is_being_written_right_now_is_not_named(postgres_repository):
    engine = postgres_repository.engine
    add_owners(engine, [1])
    with Session(engine) as storage, storage.begin():
        storage.add_all(pending(1, uri(n), track_name='Unknown', track_artists='') for n in (1, 2))
    songs = [{'uri': uri(n), 'name': f'Song {n}', 'artists': ['Artist']} for n in (1, 2)]
    with Session(engine) as held, held.begin():
        held.scalar(select(PendingRaidTrack).where(PendingRaidTrack.track_uri == uri(1)).with_for_update())
        with Session(engine) as storage, storage.begin():
            assert len(helpers().name_waiting_rows(storage, 1, 'target', songs)) == 1
    with Session(engine) as storage:
        assert {row.track_uri: row.track_name for row in storage.scalars(select(PendingRaidTrack))} == {
            uri(1): 'Unknown', uri(2): 'Song 2'}


def test_a_stored_song_fits_its_columns(owner):
    with Session(db.engine) as storage:
        row_id, = helpers().stage_pending(storage, owner, 'target', [{
            'uri': uri(1), 'name': 'n' * 900, 'artists': ['a' * 300] * 5, 'album_name': 'b' * 900,
            'album_image_url': 'https://i.example/' + 'c' * 1100, 'duration_ms': 5,
        }])
        row = storage.get(PendingRaidTrack, row_id)
        assert [len(row.track_name), len(row.track_artists), len(row.track_album)] == [500, 1000, 500]
        # A cut address leads nowhere, so a too long one is left out. The list of artists has no limit.
        assert row.track_image_url == '' and row.track_artist_names == ['a' * 300] * 5


def test_a_stored_song_leaves_out_characters_that_the_database_refuses(owner):
    with Session(db.engine) as storage:
        row_id, = helpers().stage_pending(storage, owner, 'target', [{
            'uri': uri(1), 'name': 'Night\0 \ud83dDrive \U0001f99d', 'artists': ['A\ud83d', 'B\0'],
            'album_name': '\0Al\ud83dbum', 'album_image_url': 'https://i.example/\0',
        }])
        row = storage.get(PendingRaidTrack, row_id)
        assert (row.track_name, row.track_artists, row.track_album) == ('Night Drive \U0001f99d', 'A, B', 'Album')
        assert row.track_artist_names == ['A', 'B'] and row.track_image_url == ''


def test_stage_returns_new_exact_ids_without_commit_or_reintroducing_historical_rows(owner):
    store = helpers()
    db.session.add(pending(owner, uri(1), PendingRaidStatus.DISMISSED))
    db.session.commit()
    with Session(db.engine) as storage:
        ids = store.stage_pending(storage, owner, 'target', [
            {'uri': uri(1)}, {'uri': uri(2), 'name': 'New', 'artists': ['First', 'Second'],
                             'source_playlist_id': 'upstream', 'source_name': 'Source'}, {'uri': uri(2)},
        ])
        assert len(ids) == 1
        row = storage.get(PendingRaidTrack, ids[0])
        assert row.track_artists == 'First, Second'
        assert row.source_playlist_id == 'upstream'
        assert store.stage_pending(storage, owner, 'target', [{'uri': uri(2)}]) == []
        storage.rollback()
    assert PendingRaidTrack.query.count() == 1


def test_promote_exact_captured_ids_does_not_expand_to_later_rows_and_rolls_back(owner):
    store = helpers()
    db.session.add(pending(owner, uri(1)))
    db.session.commit()
    with Session(db.engine) as storage:
        captured = store.capture_pending_rows(storage, owner, 'target')
        later = pending(owner, uri(2))
        storage.add(later)
        storage.flush()
        changed = store.promote_pending(storage, owner, 'target', captured)
        assert changed == [captured[0].id]
        assert storage.get(PendingRaidTrack, changed[0]).status == PendingRaidStatus.PROMOTED
        assert later.status == PendingRaidStatus.PENDING
        storage.rollback()
    assert PendingRaidTrack.query.one().status == PendingRaidStatus.PENDING


def test_promote_rejects_changed_uri_or_dismissed_capture_before_any_updates(owner):
    store = helpers()
    db.session.add_all([pending(owner, uri(1)), pending(owner, uri(2))])
    db.session.commit()
    with Session(db.engine) as storage:
        captured = store.capture_pending_rows(storage, owner, 'target')
        storage.get(PendingRaidTrack, captured[1].id).status = PendingRaidStatus.DISMISSED
        storage.flush()
        with pytest.raises(PendingRaidSelectionError):
            store.promote_pending(storage, owner, 'target', captured)
        assert storage.get(PendingRaidTrack, captured[0].id).status == PendingRaidStatus.PENDING


def test_source_tracking_and_scraper_cache_only_persist_with_final_receipt_commit(owner):
    store = helpers()
    source = UpstreamSource(workspace_id=owner, target_playlist_id='target', source_type='own',
                            source_playlist_id='upstream', raid_count=5)
    db.session.add(source)
    db.session.commit()
    now = datetime.now(timezone.utc)
    facts = [{'source_id': source.id, 'source_playlist_id': 'upstream', 'pathway': 'public_scraper',
              'status': 'partial', 'resolved_count': 7, 'resolved_at': now.isoformat()}]
    cache = [{'playlist_id': 'upstream', 'track_uris': [uri(1)], 'pathway': 'embed',
              'scraped_at': now.isoformat(), 'ttl_seconds': 3600}]
    with Session(db.engine) as storage:
        store.record_source_tracking(storage, owner, 'target', facts)
        store.apply_scraper_cache(storage, cache)
        row = storage.scalar(select(ScrapedPlaylistCache))
        assert row.track_uris == [uri(1)]
        assert row.expires_at == now + timedelta(seconds=3600)
        assert storage.get(UpstreamSource, source.id).last_track_count == 7
        storage.rollback()
    db.session.expire_all()
    assert db.session.get(UpstreamSource, source.id).last_resolved_at is None
    assert ScrapedPlaylistCache.query.count() == 0


def test_local_raid_receipt_keeps_required_staging_when_optional_activity_fails(owner, monkeypatch):
    store = helpers()

    def broken(*args, **kwargs):
        raise ValueError('optional logging unavailable')

    monkeypatch.setattr('raccoon.services.activity_log_service.ActivityLogService.log', broken)
    actions = {'pending_stage': {'target_playlist_id': 'target', 'tracks': [{'uri': uri(1)}]},
               'source_tracking': [], 'scraper_cache': [],
               'activities': [{'activity_type': 'raid', 'description': 'Collected', 'metadata': {}}]}
    with Session(db.engine) as storage:
        receipt = store.apply_raid_local(storage, owner, 'target', actions)
        assert len(receipt['staged_ids']) == 1
        assert receipt['activities'] == [{'status': 'failed', 'error_code': 'activity_log_failed'}]
        storage.commit()
    assert PendingRaidTrack.query.one().id == receipt['staged_ids'][0]


def test_local_drip_receipt_returns_exact_promoted_ids_and_lock_reconciliation(owner):
    store = helpers()
    db.session.add(pending(owner, uri(1)))
    db.session.commit()
    with Session(db.engine) as storage:
        rows = store.capture_pending_rows(storage, owner, 'target')
        actions = {'pending_promotion': {'target_playlist_id': 'target', 'rows': list(rows)},
                   'lock_reconcile': {'playlist_id': 'target', 'track_uris': [uri(1)]}}
        receipt = store.apply_drip_local(storage, owner, 'target', actions)
        assert receipt['promoted_ids'] == [rows[0].id]
        assert receipt['lock_reconcile']['status'] == 'complete'
        storage.rollback()
    assert PendingRaidTrack.query.one().status == PendingRaidStatus.PENDING


def test_optional_receipt_never_swallows_durable_control(owner, monkeypatch):
    from raccoon.services.operations.repository import LeaseLost

    store = helpers()
    error = LeaseLost('lease was lost')

    def broken(*args, **kwargs):
        raise error

    monkeypatch.setattr('raccoon.services.activity_log_service.ActivityLogService.log', broken)
    actions = {'pending_stage': {'target_playlist_id': 'target', 'tracks': []}, 'source_tracking': [],
               'scraper_cache': [], 'activities': [{'activity_type': 'raid', 'description': 'Collected'}]}
    with Session(db.engine) as storage, pytest.raises(LeaseLost) as caught:
        store.apply_raid_local(storage, owner, 'target', actions)
    assert caught.value is error
