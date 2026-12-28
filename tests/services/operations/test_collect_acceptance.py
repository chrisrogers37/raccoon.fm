"""Collect partials and pending receipts share a durable accepted step, including lost replies."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from sqlalchemy import update

from raccoon.models.db import JobExecution, PendingRaidTrack, ScrapedPlaylistCache, db
from raccoon.services.operations.executors.collect_storage import apply_raid_local
from raccoon.services.operations.executors.raid import RaidConfig, RaidSource, execute_raid, prepare_raid
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.operations.runtime import OperationRuntime, VerifiedStepError
from raccoon.services.source_resolver.base import ResolveResult, song_details
from raccoon.services.source_resolver.public_scraper_pathway import ScrapeOutcome
from raccoon.spotify.api import SpotifyAPI
from raccoon.spotify.auth import TokenInfo
from raccoon.spotify.exceptions import SpotifyForbiddenError
from tests.services.operations.test_collect_drip_executors import Runtime
from tests.services.operations.test_crash_recovery import Crash, World, uri
from tests.workspaces import new_workspace


@pytest.fixture
def accepted_runtime(db_app, sample_token, monkeypatch):
    workspace = new_workspace(spotify_id='collector')
    db.session.add(workspace)
    db.session.commit()
    world = World([uri(1)])
    world.playlists['collection'] = deepcopy(world.playlists['target'])
    world.playlists['collection']['track_uris'] = []
    repository = OperationRepository()
    row = repository.enqueue(
        kind='test', workspace_id=workspace.id, targets=['target', 'collection'], payload={'version': 1},
    )
    source_calls = []

    class Resolver:
        def __init__(self, **kwargs):
            pass

        def resolve(self, source, api):
            source_calls.append(source.id)
            return ResolveResult([uri(2)], 'fixture', False, partial=True)

    monkeypatch.setattr('raccoon.services.operations.executors.raid.SourceResolver', Resolver)

    def build():
        lease = repository.claim(operation_id=row.id)
        assert lease is not None
        client = SpotifyAPI(TokenInfo.from_dict(sample_token), auto_refresh=False)
        client.get_tracks = lambda values: [{'uri': value, 'name': value} for value in values]

        def request(method, url, **kwargs):
            response = world.dispatch(method, urlsplit(url).path.removeprefix('/v1'), kwargs['json'])
            return SimpleNamespace(status_code=200, content=b'json' if response else b'', json=lambda: response)

        client._http._session.request = request
        runtime = OperationRuntime(repository, lease, api_factory=lambda _user: client)
        runtime.read_resource = world.read
        runtime.read_snapshot = lambda resource: world.read(resource)["snapshot_id"]
        return runtime

    config = RaidConfig(workspace.id, 'target', 'collection', sources=(RaidSource(None, 'external', 'upstream'),))
    return repository, row.id, world, build, config, source_calls


def collect(runtime, config):
    def commit(storage, applied):
        receipt = apply_raid_local(storage, runtime.workspace.id, config.target_playlist_id, applied['local_actions'])
        return {**applied, 'receipt': receipt}

    return runtime.composite_step('raid', lambda: execute_raid(runtime, config, prepare_key='raid.v1'), commit)


def test_partial_healthy_contribution_is_accepted_with_exact_pending_ids(accepted_runtime):
    repository, operation_id, world, build, config, source_calls = accepted_runtime
    runtime = build()
    with runtime.journal.observe():
        result = collect(runtime, config)
    assert result['result']['success'] is False
    assert result['result']['aggregate_status'] == 'partial'
    assert result['result']['error_code'] == 'source_resolution_failed'
    ids = result['receipt']['staged_ids']
    assert ids == [PendingRaidTrack.query.one().id]
    assert world.playlists['collection']['track_uris'] == [uri(2)]
    assert len(world.writes) == 1
    assert source_calls == [None]
    document = repository.get(operation_id).journal
    assert document['boundaries']['accepted'][0]['result']['receipt']['staged_ids'] == ids
    assert document['runtime']['local_steps']['accept.raid']['result']['success'] is False


def nameless_run(accepted_runtime, monkeypatch):
    """A Collect whose source names a new song and one that waits in the Inbox without a name."""
    repository, operation_id, world, build, config, _source_calls = accepted_runtime
    db.session.add(PendingRaidTrack(workspace_id=config.workspace_id, target_playlist_id='target', track_uri=uri(5),
                                    track_name='Unknown', track_artists=''))
    db.session.commit()
    songs = song_details([{'uri': uri(n), 'name': f'Song {n}', 'artists': [{'name': 'Artist'}]} for n in (2, 5, 7)])
    monkeypatch.setattr('raccoon.services.operations.executors.raid.SourceResolver', lambda **kwargs: SimpleNamespace(
        resolve=lambda source, api: ResolveResult([uri(2), uri(5)], 'fixture', True, details=songs),
    ))
    return repository, operation_id, world, build, replace(config, pending_track_uris=(uri(5),))


def names():
    db.session.expire_all()
    return {row.track_uri: row.track_name for row in PendingRaidTrack.query.all()}


def test_a_waiting_song_without_a_name_gets_it_from_the_source_that_is_read_anyway(accepted_runtime, monkeypatch):
    repository, operation_id, world, build, config = nameless_run(accepted_runtime, monkeypatch)
    runtime = build()
    with runtime.journal.observe():
        result = collect(runtime, config)
    assert names() == {uri(2): 'Song 2', uri(5): 'Song 5'}
    assert result['receipt']['waiting_songs']['status'] == 'complete'
    # The journal has the two songs of this run, not every song of the source, and the waiting one is not added again.
    prepared = repository.get(operation_id).journal['runtime']['prepared']['raid.v1']['local_actions']
    assert [song['uri'] for song in prepared['pending_stage']['tracks'] + prepared['waiting_songs']] == [uri(2), uri(5)]
    assert world.playlists['collection']['track_uris'] == [uri(2)]


def test_one_run_names_a_limited_number_of_waiting_songs(accepted_runtime, monkeypatch):
    _repository, _operation_id, _world, build, config = nameless_run(accepted_runtime, monkeypatch)
    db.session.add(PendingRaidTrack(workspace_id=config.workspace_id, target_playlist_id='target', track_uri=uri(7),
                                    track_name='Unknown', track_artists=''))
    db.session.commit()
    monkeypatch.setattr('raccoon.services.operations.executors.raid.MAX_WAITING_NAMED', 1)
    runtime = build()
    with runtime.journal.observe():
        collect(runtime, replace(config, pending_track_uris=(uri(5), uri(7))))
    assert names() == {uri(2): 'Song 2', uri(5): 'Song 5', uri(7): 'Unknown'}


def test_a_failure_to_name_waiting_songs_changes_nothing_else(accepted_runtime, monkeypatch):
    _repository, _operation_id, _world, build, config = nameless_run(accepted_runtime, monkeypatch)

    def unavailable(*args, **kwargs):
        raise ValueError('unavailable')

    monkeypatch.setattr('raccoon.services.operations.executors.collect_storage.name_waiting_rows', unavailable)
    runtime = build()
    with runtime.journal.observe():
        result = collect(runtime, config)
    assert result['receipt']['waiting_songs'] == {'status': 'failed', 'error_code': 'waiting_songs_failed'}
    assert names() == {uri(2): 'Song 2', uri(5): 'Unknown'}


def test_a_run_prepared_by_an_older_version_is_finished_from_its_journal(accepted_runtime, monkeypatch):
    from raccoon.services.operations.executors import collect_common

    repository, operation_id, world, build, config = nameless_run(accepted_runtime, monkeypatch)
    verify = collect_common.verify_resources

    def lost(*args, **kwargs):
        verify(*args, **kwargs)
        raise Crash()

    monkeypatch.setattr(collect_common, 'verify_resources', lost)
    runtime = build()
    with runtime.journal.observe(), pytest.raises(Crash):
        collect(runtime, config)
    monkeypatch.setattr(collect_common, 'verify_resources', verify)
    # An older version stored a song beyond its 50 lookups by its address only, and nothing about waiting songs.
    journal = deepcopy(repository.get(operation_id).journal)
    actions = journal['runtime']['prepared']['raid.v1']['local_actions']
    del actions['waiting_songs']
    actions['pending_stage']['tracks'] = [{'uri': uri(2), 'source_playlist_id': 'upstream', 'source_name': None}]
    with repository.engine.begin() as connection:
        connection.execute(update(JobExecution).where(JobExecution.id == operation_id).values(
            journal=journal, lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        ))
    recovered = build()
    with recovered.journal.observe():
        assert recovered.journal.resume()['state'] == 'succeeded'
        result = collect(recovered, config)
    assert 'waiting_songs' not in result['receipt'] and len(world.writes) == 1
    assert names() == {uri(2): 'Unknown', uri(5): 'Unknown'}


def test_optional_activity_failure_under_real_observer_cannot_rollback_required_staging(
    accepted_runtime, monkeypatch,
):
    repository, operation_id, _world, build, config, _source_calls = accepted_runtime

    def unavailable(*args, **kwargs):
        raise ValueError('activity unavailable')

    monkeypatch.setattr('raccoon.services.activity_log_service.ActivityLogService.log', unavailable)
    runtime = build()
    with runtime.journal.observe():
        result = collect(runtime, config)
    ids = result['receipt']['staged_ids']
    assert ids == [PendingRaidTrack.query.one().id]
    assert result['receipt']['activities'] == [{'status': 'failed', 'error_code': 'activity_log_failed'}]
    assert repository.get(operation_id).journal['boundaries']['accepted'][0]['result']['receipt']['staged_ids'] == ids


def test_lost_acceptance_reply_does_not_repeat_resolution_append_or_pending_staging(accepted_runtime, monkeypatch):
    repository, operation_id, world, build, config, source_calls = accepted_runtime
    local_step = repository.local_step

    def lost(*args, **kwargs):
        local_step(*args, **kwargs)
        raise Crash()

    monkeypatch.setattr(repository, 'local_step', lost)
    runtime = build()
    with runtime.journal.observe(), pytest.raises(Crash):
        collect(runtime, config)
    monkeypatch.setattr(repository, 'local_step', local_step)
    with repository.engine.begin() as connection:
        connection.execute(update(JobExecution).where(JobExecution.id == operation_id).values(
            lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        ))
    recovered = build()
    with recovered.journal.observe():
        result = collect(recovered, config)
    assert result['receipt']['staged_ids'] == [PendingRaidTrack.query.one().id]
    assert len(world.writes) == 1
    assert source_calls == [None]


def test_required_stage_failure_keeps_verified_spotify_facts_for_orchestrator_attention(accepted_runtime, monkeypatch):
    repository, operation_id, world, build, config, _source_calls = accepted_runtime

    def fail(*args, **kwargs):
        raise ValueError('mandatory staging unavailable')

    monkeypatch.setattr('raccoon.services.operations.executors.collect_storage.stage_pending', fail)
    runtime = build()
    with runtime.journal.observe(), pytest.raises(VerifiedStepError) as caught:
        collect(runtime, config)
    assert isinstance(caught.value.__cause__, ValueError)
    assert str(caught.value.__cause__) == 'mandatory staging unavailable'
    document = repository.get(operation_id).journal
    assert document['boundaries']['current']['verified']['proof']
    assert document['boundaries']['accepted'] == []
    assert PendingRaidTrack.query.count() == 0
    assert world.playlists['collection']['track_uris'] == [uri(2)]
    assert len(world.writes) == 1


def test_crash_after_ack_before_local_receipt_reuses_resolution_and_exact_append(accepted_runtime, monkeypatch):
    from raccoon.services.operations.executors import collect_common

    repository, operation_id, world, build, config, source_calls = accepted_runtime
    verify = collect_common.verify_resources

    def lost(*args, **kwargs):
        verify(*args, **kwargs)
        raise Crash()

    monkeypatch.setattr(collect_common, 'verify_resources', lost)
    runtime = build()
    with runtime.journal.observe(), pytest.raises(Crash):
        collect(runtime, config)
    assert PendingRaidTrack.query.count() == 0
    monkeypatch.setattr(collect_common, 'verify_resources', verify)
    with repository.engine.begin() as connection:
        connection.execute(update(JobExecution).where(JobExecution.id == operation_id).values(
            lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        ))
    recovered = build()
    with recovered.journal.observe():
        assert recovered.journal.resume()['state'] == 'succeeded'
        result = collect(recovered, config)
    assert result['receipt']['staged_ids'] == [PendingRaidTrack.query.one().id]
    assert len(world.writes) == 1
    assert source_calls == [None]


def test_required_promotion_failure_keeps_both_verified_drip_orders(accepted_runtime, monkeypatch):
    from raccoon.services.operations.executors.collect_storage import apply_drip_local
    from raccoon.services.operations.executors.drip import DripConfig, PendingRow, execute_drip

    repository, operation_id, world, build, config, _source_calls = accepted_runtime
    world.playlists['collection']['track_uris'] = [uri(2), uri(2)]
    pending = PendingRaidTrack(workspace_id=config.workspace_id, target_playlist_id='target',
                               track_uri=uri(2), track_name='Track')
    db.session.add(pending)
    db.session.commit()
    captured = DripConfig(config.workspace_id, 'target', 'collection', force=True,
                          pending_rows=(PendingRow(pending.id, uri(2)),))

    def fail(*args, **kwargs):
        raise ValueError('mandatory promotion unavailable')

    monkeypatch.setattr('raccoon.services.operations.executors.collect_storage.promote_pending', fail)
    runtime = build()
    with runtime.journal.observe(), pytest.raises(VerifiedStepError) as caught:
        runtime.composite_step(
            'drip', lambda: execute_drip(runtime, captured, prepare_key='drip.v1'),
            lambda storage, applied: apply_drip_local(storage, config.workspace_id, 'target', applied['local_actions']),
        )
    assert isinstance(caught.value.__cause__, ValueError)
    assert str(caught.value.__cause__) == 'mandatory promotion unavailable'
    document = repository.get(operation_id).journal
    assert document['boundaries']['current']['verified']['proof']
    assert world.playlists['target']['track_uris'] == [uri(2), uri(2), uri(1)]
    assert world.playlists['collection']['track_uris'] == []
    assert PendingRaidTrack.query.one().status == 'pending'
    assert len(world.writes) == 2


def test_scraper_preparation_returns_cache_receipt_without_database_mutation(db_app, monkeypatch):
    workspace = new_workspace(spotify_id='collector')
    db.session.add(workspace)
    db.session.commit()
    world = World([uri(1)])
    runtime = Runtime(world)
    runtime.workspace.id = workspace.id
    runtime.repository = SimpleNamespace(engine=db.engine)

    def forbidden(*args, **kwargs):
        raise SpotifyForbiddenError('Foreign playlist')

    runtime.api.get_playlist_tracks = forbidden
    monkeypatch.setattr('raccoon.services.source_resolver.public_scraper_pathway.PublicScraperPathway._scrape_embed',
                        lambda *args: ScrapeOutcome([uri(2)], True))
    config = RaidConfig(workspace.id, 'target', sources=(RaidSource(None, 'external', 'upstream'),))
    prepared = prepare_raid(runtime, config, prepare_key='raid.v1')
    assert ScrapedPlaylistCache.query.count() == 0
    assert PendingRaidTrack.query.count() == 0
    assert world.writes == []
    with runtime.journal.observe():
        result = execute_raid(runtime, config, prepare_key='raid.v1')
    assert result['local_actions']['scraper_cache'] == prepared['local_actions']['scraper_cache']
    assert ScrapedPlaylistCache.query.count() == 0
    with db.session.begin_nested():
        receipt = apply_raid_local(db.session, workspace.id, 'target', result['local_actions'])
    assert receipt['scraper_cache'][0]['status'] == 'complete'
    assert ScrapedPlaylistCache.query.one().track_uris == [uri(2)]
