"""Real queue/runtime/history transactions drive direct Spotify API mutations."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from sqlalchemy import update

from raccoon.models.db import ActivityLog, JobExecution, PlaylistSnapshot, db
from raccoon.services.live_review_bindings import undo_bindings
from raccoon.services.operations.commands.direct import shuffle, snapshot_restore, undo, visibility
from raccoon.services.operations.history import HistoryStore
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.operations.runtime import OperationRuntime
from raccoon.services.state_service import UndoSelection
from raccoon.services.workshop_commit_service import WorkshopCommitService
from raccoon.spotify.http_client import SpotifyHTTPClient
from raccoon.worker import OperationWorker
from tests.services.operations.test_crash_recovery import Crash, World, uri
from tests.services.operations.test_queued_direct_services import api_for
from tests.workspaces import new_workspace

SCOPE = 'direct-worker-' + 'a' * 32
HANDLERS = {'shuffle': shuffle, 'undo': undo, 'snapshot_restore': snapshot_restore, 'visibility': visibility}


@pytest.fixture
def setup(db_app):
    workspace = new_workspace(spotify_id='owner', display_name='Owner')
    db.session.add(workspace)
    db.session.commit()
    repository = OperationRepository()
    world = World([uri(1), uri(2), uri(1)])
    world.playlists['target']['metadata']['description'] = None
    algorithms = []
    return db_app, workspace.id, repository, world, algorithms


def worker_for(app, repository, world):
    def factory(workspace):
        api = api_for(world)
        client = SpotifyHTTPClient('fixture')

        def request(method, url, **kwargs):
            result = world.dispatch(method, urlsplit(url).path.removeprefix('/v1'), kwargs['json'])
            return SimpleNamespace(status_code=200, content=b'json' if result else b'', json=lambda: result)
        client._session.request = request
        api._http = client
        return api
    return OperationWorker(app, repository=repository, handlers=HANDLERS, api_factory=factory, heartbeat_interval=0)


def accept(repository, workspace_id, kind, command, legacy=None):
    history = HistoryStore(repository.engine).capture(workspace_id, SCOPE, ['target'], legacy=legacy)
    return repository.enqueue(kind=kind, workspace_id=workspace_id, targets=['target'], payload={
        'version': 1, 'command': {'playlist_id': 'target', **command}, 'history': history,
    })


def expire(operation_id):
    db.session.execute(update(JobExecution).where(JobExecution.id == operation_id).values(
        lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    ))
    db.session.commit()


@pytest.mark.parametrize('cut', ['prepared', 'target_output', 'history_output', 'history_checkpoint'])
def test_shuffle_crashes_reuse_one_frozen_order_and_one_confirmed_history_receipt(setup, monkeypatch, cut):
    app, workspace_id, repository, world, algorithms = setup
    desired = [uri(2), uri(1), uri(1)]

    def calculate(*args, **kwargs):
        algorithms.append(args)
        return desired
    monkeypatch.setattr('raccoon.services.live_playlist_service.ShuffleService.execute', calculate)
    accepted = accept(repository, workspace_id, 'shuffle', {'algorithm': 'BasicShuffle', 'params': {}})
    runner = worker_for(app, repository, world)
    prepare, step = OperationRuntime.prepare, OperationRuntime.step
    stopped = []

    def crash_prepare(runtime, name, calculate):
        value = prepare(runtime, name, calculate)
        if cut == 'prepared' and not stopped:
            stopped.append(True)
            raise Crash()
        return value

    def crash_step(runtime, name, execute):
        if cut in {'target_output', 'history_output'} and name == {
            'target_output': 'direct.target.v1', 'history_output': 'direct.history.v1',
        }[cut] and not stopped:
            def interrupt():
                execute()
                stopped.append(True)
                raise Crash()
            return step(runtime, name, interrupt)
        value = step(runtime, name, execute)
        if cut == 'history_checkpoint' and name == 'direct.history.v1' and not stopped:
            stopped.append(True)
            raise Crash()
        return value
    monkeypatch.setattr(OperationRuntime, 'prepare', crash_prepare)
    monkeypatch.setattr(OperationRuntime, 'step', crash_step)
    with pytest.raises(Crash):
        runner.run_once(accepted.id)
    assert repository.get(accepted.id).state == 'running'
    expire(accepted.id)
    assert runner.run_once(accepted.id) is True
    finished = repository.get(accepted.id)
    assert finished.state == 'succeeded'
    assert len(algorithms) == 1
    assert len(world.writes) == 1
    assert world.playlists['target']['track_uris'] == desired
    entry, receipt = HistoryStore(repository.engine).load(workspace_id, SCOPE, 'target')
    assert receipt == accepted.id
    assert entry == {'states': [[uri(1), uri(2), uri(1)], desired], 'current_index': 1}
    assert db.session.query(JobExecution).count() == 1
    assert db.session.query(ActivityLog).count() == 1
    snapshots = db.session.query(PlaylistSnapshot).all()
    assert len(snapshots) == 1
    assert snapshots[0].job_execution_id == accepted.id


def test_visibility_worker_has_no_track_reader_and_does_not_publish_history(setup):
    app, workspace_id, repository, world, _ = setup
    accepted = accept(repository, workspace_id, 'visibility', {'public': True})
    runner = worker_for(app, repository, world)
    factory = runner.api_factory

    def metadata_only(workspace):
        api = factory(workspace)
        api.get_playlist_items_raw = lambda *a, **k: pytest.fail('Visibility read track items')
        return api
    runner.api_factory = metadata_only
    assert runner.run_once(accepted.id) is True
    row = repository.get(accepted.id)
    assert row.state == 'succeeded'
    assert row.journal['resources']['target']['scope'] == 'metadata'
    assert row.journal['result']['public'] is True
    assert world.playlists['target']['track_uris'] == [uri(1), uri(2), uri(1)]
    assert 'history' not in row.journal


@pytest.mark.parametrize('kind', ['undo', 'snapshot_restore'])
def test_restores_finish_the_selected_history_without_an_extra_execution(setup, kind):
    app, workspace_id, repository, world, _ = setup
    desired = [uri(2), uri(1), uri(1)]
    legacy = {'target': {'states': [desired, list(world.playlists['target']['track_uris'])], 'current_index': 1}}
    command = {'selection': legacy['target']} if kind == 'undo' else {'snapshot': {
        'id': 17, 'workspace_id': workspace_id, 'playlist_id': 'target', 'track_uris': desired,
    }}
    accepted = accept(repository, workspace_id, kind, command, legacy=legacy)
    assert worker_for(app, repository, world).run_once(accepted.id) is True
    row = repository.get(accepted.id)
    assert row.state == 'succeeded'
    assert world.playlists['target']['track_uris'] == desired
    assert len(world.writes) == 1
    entry, receipt = HistoryStore(repository.engine).load(workspace_id, SCOPE, 'target')
    assert receipt == accepted.id
    assert entry['current_index'] == (0 if kind == 'undo' else 2)
    assert db.session.query(JobExecution).count() == 1


def test_worker_undo_bounds_legacy_history_at_the_selected_revision(setup):
    app, workspace_id, repository, world, _ = setup
    initial = list(world.playlists['target']['track_uris'])
    previous = initial[1:] + initial[:1]
    old_states = [[uri(n)] * 251 for n in range(100, 218)]
    selection = {'states': [previous, initial, *old_states], 'current_index': 1}
    accepted = accept(repository, workspace_id, 'undo', {'selection': selection}, legacy={'target': selection})

    assert worker_for(app, repository, world).run_once(accepted.id)
    assert repository.get(accepted.id).state == 'succeeded'
    assert world.playlists['target']['track_uris'] == previous
    assert HistoryStore(repository.engine).load(workspace_id, SCOPE, 'target') == (
        {'states': [previous, initial, *old_states[:98]], 'current_index': 0},
        accepted.id,
    )


def test_stale_review_remains_a_rich_no_effect_worker_failure(setup, monkeypatch):
    app, workspace_id, repository, world, _ = setup
    monkeypatch.setattr('raccoon.services.live_playlist_service.ShuffleService.execute',
                        lambda *a, **k: pytest.fail('A stale review ran the algorithm'))
    accepted = accept(repository, workspace_id, 'shuffle', {
        'algorithm': 'BasicShuffle', 'params': {}, 'reviewed': {'reviewed_scope': '0' * 64},
    })
    assert worker_for(app, repository, world).run_once(accepted.id) is True
    row = repository.get(accepted.id)
    assert row.state == 'failed'
    assert row.journal['result']['operation']['error_code'] == 'review_changed'
    assert world.writes == []
    assert db.session.query(PlaylistSnapshot).count() == db.session.query(ActivityLog).count() == 0


def test_history_confirmation_failure_keeps_verified_spotify_and_publishes_no_receipt(setup, monkeypatch):
    app, workspace_id, repository, world, _ = setup
    desired = [uri(2), uri(1), uri(1)]
    monkeypatch.setattr('raccoon.services.live_playlist_service.ShuffleService.execute', lambda *a, **k: desired)

    def unavailable(*args, **kwargs):
        raise RuntimeError('history unavailable')
    monkeypatch.setattr('raccoon.services.state_service.StateService.record_verified_change', unavailable)
    accepted = accept(repository, workspace_id, 'shuffle', {'algorithm': 'BasicShuffle', 'params': {}})
    assert worker_for(app, repository, world).run_once(accepted.id) is True
    row = repository.get(accepted.id)
    assert row.state == 'needs_attention'
    assert row.journal['runtime']['history_unconfirmed'] is True
    assert row.journal['result']['operation']['error_code'] == 'history_confirmation_failed'
    assert world.playlists['target']['track_uris'] == desired
    assert len(world.writes) == 1
    assert HistoryStore(repository.engine).load(workspace_id, SCOPE, 'target') == (None, None)


def test_a_real_429_defers_the_worker_without_a_false_step_result_or_history(setup, monkeypatch):
    app, workspace_id, repository, world, _ = setup
    monkeypatch.setattr('raccoon.services.live_playlist_service.ShuffleService.execute',
                        lambda *a, **k: [uri(2), uri(1), uri(1)])
    accepted = accept(repository, workspace_id, 'shuffle', {'algorithm': 'BasicShuffle', 'params': {}})
    runner = worker_for(app, repository, world)
    factory, attempts = runner.api_factory, []

    def limited(workspace):
        api = factory(workspace)
        api._http._session.request = lambda *a, **k: attempts.append(a) or SimpleNamespace(
            status_code=429, headers={'Retry-After': '120'},
        )
        return api
    runner.api_factory = limited
    assert runner.run_once(accepted.id) is False
    row = repository.get(accepted.id)
    assert row.state == 'running'
    assert row.journal['plans'][0]['batches'][0]['state'] == 'rejected'
    assert not row.journal.get('runtime', {}).get('steps')
    assert len(attempts) == 1
    expire(accepted.id)  # Even an eager reclaim must obey the provider's durable deadline.
    runner.api_factory = lambda workspace: pytest.fail('Deferred recovery constructed Spotify')
    assert runner.run_once(accepted.id) is False
    assert len(attempts) == 1
    assert world.writes == []
    assert HistoryStore(repository.engine).load(workspace_id, SCOPE, 'target') == (None, None)


def test_lost_ack_fence_is_reconciled_without_repeating_the_http_write(setup, monkeypatch):
    from raccoon.services.operations.repository import LeaseLost

    app, workspace_id, repository, world, _ = setup
    desired = [uri(2), uri(1), uri(1)]
    monkeypatch.setattr('raccoon.services.live_playlist_service.ShuffleService.execute', lambda *a, **k: desired)
    accepted = accept(repository, workspace_id, 'shuffle', {'algorithm': 'BasicShuffle', 'params': {}})
    checkpoint, stopped = repository.checkpoint, []

    def fence(lease, document, **kwargs):
        if not stopped and any(batch['state'] == 'acknowledged'
                               for plan in document.get('plans', []) for batch in plan['batches']):
            stopped.append(True)
            raise LeaseLost('reclaimed')
        return checkpoint(lease, document, **kwargs)
    monkeypatch.setattr(repository, 'checkpoint', fence)
    runner = worker_for(app, repository, world)
    assert runner.run_once(accepted.id) is False
    assert repository.get(accepted.id).state == 'running'
    assert len(world.writes) == 1
    expire(accepted.id)
    assert runner.run_once(accepted.id) is True
    assert repository.get(accepted.id).state == 'succeeded'
    assert len(world.writes) == 1
    entry, _ = HistoryStore(repository.engine).load(workspace_id, SCOPE, 'target')
    assert entry['states'] == [[uri(1), uri(2), uri(1)], desired]


def test_metadata_noop_recovery_does_not_report_stale_visibility_after_an_external_edit(setup, monkeypatch):
    app, workspace_id, repository, world, _ = setup
    accepted = accept(repository, workspace_id, 'visibility', {'public': False})
    original, stopped = OperationRuntime.prepare, []

    def interrupt(runtime, name, calculate):
        result = original(runtime, name, calculate)
        if name == 'visibility.action.v1' and not stopped:
            stopped.append(True)
            raise Crash()
        return result
    monkeypatch.setattr(OperationRuntime, 'prepare', interrupt)
    runner = worker_for(app, repository, world)
    with pytest.raises(Crash):
        runner.run_once(accepted.id)
    world.playlists['target']['metadata']['public'] = True
    world.playlists['target']['snapshot_id'] = 'external-edit'
    expire(accepted.id)
    assert runner.run_once(accepted.id) is True
    row = repository.get(accepted.id)
    assert row.state == 'needs_attention'
    assert row.journal['result']['success'] is False
    assert row.journal['result']['operation']['resources'][0]['current_metadata'] == {'public': True}
    assert world.playlists['target']['metadata']['public'] is True
    assert world.writes == []


ORDER = [uri(number) for number in (4, 3, 2, 1)]


def dated_undo(repository, workspace_id, world, reviewed=None):
    """Four songs with a date each, and the reverse order as the previous version."""
    world.playlists['target'].update(track_uris=ORDER[::-1], track_added_at=['d1', 'd2', 'd3', 'd4'])
    selection = {'states': [ORDER, ORDER[::-1]], 'current_index': 1}
    command = {'selection': selection, **({'reviewed': reviewed} if reviewed else {})}
    return accept(repository, workspace_id, 'undo', command, legacy={'target': selection})


def undo_review(moving):
    return undo_bindings('target', UndoSelection((tuple(ORDER), tuple(ORDER[::-1])), 1), ORDER[::-1], moving=moving)


@pytest.mark.parametrize('moving', [None, True, False])
def test_an_undo_is_written_the_reviewed_way(setup, moving):
    app, workspace_id, repository, world, _ = setup
    accepted = dated_undo(repository, workspace_id, world, None if moving is None else undo_review(moving))
    assert worker_for(app, repository, world).run_once(accepted.id) is True
    assert repository.get(accepted.id).state == 'succeeded'
    assert world.playlists['target']['track_uris'] == ORDER
    if moving is False:
        assert [set(body) for _, _, body in world.writes] == [{'uris'}]
    else:
        assert world.playlists['target']['track_added_at'] == ['d4', 'd3', 'd2', 'd1']
        assert len(world.writes) == 3 and all('range_start' in body for _, _, body in world.writes)
    entry, _ = HistoryStore(repository.engine).load(workspace_id, SCOPE, 'target')
    assert entry['current_index'] == 0


def test_an_undo_reviewed_as_moves_is_never_written_anew(setup, monkeypatch):
    app, workspace_id, repository, world, _ = setup
    accepted = dated_undo(repository, workspace_id, world, undo_review(True))
    monkeypatch.setattr('raccoon.services.live_playlist_service.rows_to_move', lambda *args: None)
    assert worker_for(app, repository, world).run_once(accepted.id) is True
    row = repository.get(accepted.id)
    assert row.state == 'failed' and row.journal['result']['operation']['error_code'] == 'review_changed'
    assert world.writes == []


def first_look_after(monkeypatch, world, moves, change):
    """`change` happens to the list right before the first complete look after the last move."""
    look, looked = WorkshopCommitService.read_complete, []

    def read(self, *args, **kwargs):
        if len(world.writes) == moves and not looked:
            looked.append(change())
        return look(self, *args, **kwargs)
    monkeypatch.setattr(WorkshopCommitService, 'read_complete', read)


def test_an_undo_waits_when_the_look_after_its_last_move_shows_the_old_list(setup, monkeypatch):
    app, workspace_id, repository, world, _ = setup
    accepted = dated_undo(repository, workspace_id, world, undo_review(True))
    old = deepcopy(world.playlists['target'])
    first_look_after(monkeypatch, world, 3, lambda: world.playlists.update(target=old))
    assert worker_for(app, repository, world).run_once(accepted.id) is False
    row = repository.get(accepted.id)
    # It looks again later. Nothing has failed, so nothing is taken back.
    assert row.state == 'running' and not row.journal.get('abort') and not row.journal.get('result')
    assert len(world.writes) == 3


def test_an_undo_notices_copies_that_changed_places_after_its_last_move(setup, monkeypatch):
    app, workspace_id, repository, world, _ = setup
    now, before = [uri(2), uri(1), uri(1)], [uri(1), uri(2), uri(1)]
    world.playlists['target'].update(track_uris=now, track_added_at=['d2', 'old', 'new'])
    selection = {'states': [before, now], 'current_index': 1}
    accepted = accept(repository, workspace_id, 'undo', {'selection': selection}, legacy={'target': selection})
    first_look_after(monkeypatch, world, 1, lambda: world.playlists['target'].update(
        track_added_at=['new', 'd2', 'old'], snapshot_id='somebody',
    ))
    worker_for(app, repository, world).run_once(accepted.id)
    row = repository.get(accepted.id)
    assert row.state == 'needs_attention' and not (row.journal.get('result') or {}).get('success')
    assert len(world.writes) == 1
    assert HistoryStore(repository.engine).load(workspace_id, SCOPE, 'target') == (None, None)
