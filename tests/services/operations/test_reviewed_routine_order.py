"""Manual and scheduled Newest First runs bind one write path to their dated sources."""

import pytest
import requests
from pydantic import ValidationError

from raccoon.models.db import Schedule, db
from raccoon.services.agent_reorder_preview import (
    ReorderRejected,
    exact_order_digest,
    preview_newest_first,
    preview_routine_order,
)
from raccoon.services.operations.commands.routine_capture import capture_schedule, command_scope
from raccoon.services.operations.commands.routine_facts import plan_key, proves_playlist_write
from raccoon.services.operations.commands.routine_schemas import CapturedLock, ScheduleRunCommand
from raccoon.services.operations.planner import advance
from raccoon.services.workshop_commit_service import ObservedPlaylist
from raccoon.worker import OperationWorker
from tests.services.operations.test_crash_recovery import Crash, expire_lease, uri
from tests.services.operations.test_routine_commands import handlers
from tests.services.operations.test_routine_commands import routine as routine

OLD, MID, NEW, RESET = [f"2026-01-0{day}T00:00:00Z" for day in range(1, 5)]


def _observed(n, *, duplicate=False, dates=None, pages=2):
    uris = [uri(i) for i in range(n)]
    if duplicate:
        uris[-1] = uris[0]
    dates = dates or [OLD] * (n - 2) + [MID, NEW]
    return ObservedPlaylist(
        name="Target", track_uris=tuple(uris), snapshot_id="snapshot-0", loaded_at=OLD, read_pages=pages,
        tracks=tuple({"uri": u, "added_at": stamp} for u, stamp in zip(uris, dates, strict=True)),
    )


@pytest.mark.parametrize("size,method,moves", [(99, "move", 2), (100, "move", 2), (101, "replace", None)])
def test_exact_review_selects_method_before_applying_the_move_budget(size, method, moves):
    observed = _observed(size)
    order = preview_routine_order(observed, [])
    assert (order.method, order.moves) == (method, moves)
    assert order.sources == [size - 1, size - 2, *range(size - 2)]
    assert order.digest != exact_order_digest(observed, order.sources)
    # Standalone reorder reviews and previously accepted commands remain positional.
    assert preview_newest_first(observed, []) == (order.sources, 2)


def test_a_single_range_or_identity_keeps_duplicate_dates_even_above_100():
    observed = _observed(101, duplicate=True, dates=[OLD] * 100 + [NEW])
    order = preview_routine_order(observed, [])
    assert (order.method, order.moves, order.sources) == ("move", 1, [100, *range(100)])
    sorted_order = preview_routine_order(_observed(101, duplicate=True, dates=[NEW] + [OLD] * 100), [])
    assert (sorted_order.method, sorted_order.moves) == ("no_change", 0)


def test_replacement_cannot_leave_a_unique_pin_stale_after_compensation():
    pin = CapturedLock(position=0, track_uri=uri(0), occurrence_added_at=OLD)
    with pytest.raises(ReorderRejected) as refused:
        preview_routine_order(_observed(101), [pin])
    assert refused.value.code == "pin_unresolved"
    assert preview_routine_order(_observed(100), [pin]).method == "move"
    assert preview_routine_order(_observed(101, dates=[OLD] * 100 + [NEW]), [pin]).method == "move"


def test_unprovable_replacement_and_protected_move_over_budget_fail_closed():
    observed = _observed(101, duplicate=True)
    pin = CapturedLock(position=0, track_uri=uri(0), occurrence_added_at=OLD)
    with pytest.raises(ReorderRejected) as refused:
        preview_routine_order(observed, [pin])
    assert refused.value.code == "indistinguishable_copies"
    with pytest.raises(ReorderRejected) as refused:
        preview_routine_order(_observed(100, pages=100), [])
    assert refused.value.code == "too_many_moves"


def test_reverse_order_at_100_moves_every_row_but_one():
    dates = [f"2026-01-01T{index // 60:02d}:{index % 60:02d}:00Z" for index in range(100)]
    order = preview_routine_order(_observed(100, dates=dates), [])
    assert (order.method, order.moves, order.sources) == ("move", 99, [*reversed(range(100))])


def _enqueue(routine, *, legacy=False, method=None, observed=None, scheduled=False):
    observed = observed or _observed(101)
    routine.world.playlists["target"].update(track_uris=list(observed.track_uris),
                                             track_added_at=observed.track_added_at)
    if scheduled:
        row, command = routine.enqueue("shuffle", origin="scheduler", params={"jitter": 1},
                                       algorithm="NewestFirstShuffle")
        assert command.exact_order_digest is None and command.reviewed is None
        return row
    schedule = Schedule(
        workspace_id=routine.workspace.id, target_playlist_id="target", target_playlist_name="Target",
        job_type="shuffle", algorithm_name="NewestFirstShuffle", algorithm_params={"jitter": 1},
        is_enabled=True, schedule_type="interval", schedule_value="daily",
    )
    db.session.add(schedule)
    db.session.commit()
    command = capture_schedule(db.session, routine.workspace.id, schedule.id)
    payload = command.model_dump(mode="json")
    assert "exact_order_method" not in payload and "exact_order_digest" not in payload
    payload["reviewed"] = {"reviewed_scope": command_scope(command)}
    if legacy:
        sources, _ = preview_newest_first(observed, [])
        payload["exact_order_digest"] = exact_order_digest(observed, sources)
    else:
        order = preview_routine_order(observed, [])
        payload.update(exact_order_method=method or order.method, exact_order_digest=order.digest)
    assert ScheduleRunCommand.model_validate(payload).model_dump(mode="json") == payload
    return routine.repository.enqueue(
        kind=command.kind, workspace_id=routine.workspace.id, targets=command.reserved_targets,
        schedule_id=schedule.id, payload={"version": 1, "command": payload},
    )


@pytest.mark.parametrize("jitter", [1, 5])
def test_a_long_playlist_keeps_its_order_when_every_request_gets_its_own_date(routine, monkeypatch, jitter):
    """Spotify may date the tracks of each request separately, and the next run sorts by those dates."""
    playlist, dispatch = routine.world.playlists["target"], routine.world.dispatch
    newest_first = [uri(index) for index in range(250)]
    dates = {track: f"2025-01-01T00:{(249 - rank) // 60:02d}:{(249 - rank) % 60:02d}Z"
             for rank, track in enumerate(newest_first)}
    playlist.update(track_uris=newest_first[::-1], track_added_at=[dates[track] for track in newest_first[::-1]])

    def send(method, path, body):
        response = dispatch(method, path, body)
        dates.update(dict.fromkeys(body["uris"], f"2026-01-01T00:00:{len(routine.world.writes):02d}Z"))
        playlist["track_added_at"] = [dates[track] for track in playlist["track_uris"]]
        return response

    monkeypatch.setattr(routine.world, "dispatch", send)
    for _ in range(3):
        row, _command = routine.enqueue("shuffle", origin="scheduler", params={"jitter": jitter},
                                        algorithm="NewestFirstShuffle")
        assert routine.run(row).state == "succeeded"
        # The jitter mixes tracks only within windows of its own size.
        for start in range(0, 250, jitter):
            window = slice(start, start + jitter)
            assert set(playlist["track_uris"][window]) == set(newest_first[window]), start
    assert len(routine.world.writes) == (3 if jitter == 1 else 9)


@pytest.mark.parametrize("scheduled", [False, True])
@pytest.mark.parametrize("interrupted", [None, 1, 2])
def test_approved_replacement_survives_lost_response_without_replanning_or_duplicate_batch(
    routine, monkeypatch, interrupted, scheduled,
):
    row = _enqueue(routine, scheduled=scheduled)
    dispatch = routine.world.dispatch
    playlist = routine.world.playlists["target"]

    def send(method, path, body):
        response = dispatch(method, path, body)
        playlist["track_added_at"] = [RESET] * len(playlist["track_uris"])
        if len(routine.world.writes) == interrupted:
            raise Crash()
        return response

    monkeypatch.setattr(routine.world, "dispatch", send)
    if interrupted:
        with pytest.raises(Crash):
            routine.run(row)
        expire_lease(routine.repository, row.id)
        monkeypatch.setattr("raccoon.services.operations.executors.shuffle.preview_routine_order",
                            lambda *args: pytest.fail("A prepared plan cannot be recomputed."))
    completed = routine.run(row)
    assert completed.state == "succeeded", completed.journal["result"]
    assert [(method, len(body["uris"])) for method, _, body in routine.world.writes] == [("PUT", 100), ("POST", 1)]
    assert playlist["track_uris"] == [uri(100), uri(99), *(uri(i) for i in range(99))]
    assert playlist["track_added_at"] == [RESET] * 101
    frozen = completed.journal["runtime"]["prepared"][plan_key("shuffle")]
    assert frozen["version"] == 2 and frozen["config"]["exact_order_method"] == "replace"
    assert "track_added_at" not in frozen["desired"]["target"]
    assert proves_playlist_write(row.id, completed.journal["result"], completed.journal)


def test_timer_refuses_to_rebuild_duplicate_tracks(routine):
    observed = _observed(101, duplicate=True)
    row = _enqueue(routine, observed=observed, scheduled=True)
    completed = routine.run(row)
    assert completed.state == "failed"
    assert completed.journal["result"]["error_code"] == "indistinguishable_copies"
    assert routine.world.writes == []
    assert routine.world.playlists["target"]["track_added_at"] == observed.track_added_at


@pytest.mark.parametrize("change", ["method", "dates", "snapshot"])
def test_changed_binding_cannot_authorize_a_different_write(routine, change):
    row = _enqueue(routine, method="move" if change == "method" else None)
    playlist = routine.world.playlists["target"]
    if change == "dates":
        playlist["track_added_at"][0] = "2025-01-01T00:00:00Z"
    elif change == "snapshot":
        playlist["snapshot_id"] = "changed"
    assert routine.run(row).state == "failed"
    assert not routine.world.writes


def test_method_requires_an_exact_reviewed_manual_command(routine):
    command = _enqueue(routine).payload["command"]
    for altered in ({"triggered_by": "scheduler"}, {"reviewed": None}, {"exact_order_digest": None},
                    {"exact_order_method": "fallback"}):
        with pytest.raises(ValidationError):
            ScheduleRunCommand.model_validate({**command, **altered})


@pytest.mark.parametrize("legacy,size,scheduled", [(True, 101, False), (False, 100, False), (False, 100, True)])
@pytest.mark.parametrize("interrupted", [1, 2])
@pytest.mark.parametrize("acknowledged", [True, False])
def test_positional_recovery_uses_acknowledged_moves_only(
    routine, monkeypatch, legacy, size, scheduled, interrupted, acknowledged,
):
    observed = _observed(size, duplicate=True)
    row = _enqueue(routine, legacy=legacy, observed=observed, scheduled=scheduled)
    world = routine.world
    playlist = world.playlists["target"]

    def move(method, path, body):
        assert body["snapshot_id"] == playlist["snapshot_id"]
        assert "range_start" in body
        world.writes.append((method, path, body))
        playlist.update(advance(playlist, {"method": method, "path": path, "body": body}))
        playlist["snapshot_id"] = f"snapshot-{len(world.writes)}"
        if not acknowledged and len(world.writes) == interrupted:
            raise Crash()
        return {"snapshot_id": playlist["snapshot_id"]}

    checkpoint = routine.repository.checkpoint

    def after_ack(lease, document, **kwargs):
        result = checkpoint(lease, document, **kwargs)
        if acknowledged and document.get("plans"):
            batches = document["plans"][0]["batches"]
            if batches[interrupted - 1]["state"] == "acknowledged":
                raise Crash()
        return result

    monkeypatch.setattr(world, "dispatch", move)
    with monkeypatch.context() as interruption:
        interruption.setattr(routine.repository, "checkpoint", after_ack)
        with pytest.raises(Crash):
            routine.run(row)
    expire_lease(routine.repository, row.id)
    completed = routine.run(row)
    if not acknowledged:
        # Matching dates alone cannot prove which writer produced an unacknowledged revision.
        assert completed.state == "needs_attention"
        assert completed.journal["recovery"]["reason"] == "snapshot_ambiguous"
        assert len(world.writes) == interrupted
        return
    assert completed.state == "succeeded", completed.journal["result"]
    assert len(world.writes) == 2
    assert playlist["track_added_at"] == [NEW, MID] + [OLD] * (size - 2)
    assert playlist["track_uris"] == [uri(0), uri(size - 2), *(uri(i) for i in range(size - 2))]
    frozen = completed.journal["runtime"]["prepared"][plan_key("shuffle")]
    assert frozen["version"] == (1 if legacy else 2)
    assert frozen["config"].get("exact_order_method") == (None if legacy else "move")


@pytest.mark.parametrize("scheduled", [False, True])
def test_identity_above_100_is_a_verified_run_without_a_write(routine, scheduled):
    row = _enqueue(routine, scheduled=scheduled, observed=_observed(101, dates=[NEW, MID] + [OLD] * 99))
    completed = routine.run(row)
    assert completed.state == "succeeded"
    assert completed.journal["plans"] == [] and not routine.world.writes
    resource, = completed.journal["result"]["operation"]["resources"]
    assert (resource["status"], resource["affected_count"]) == ("not_required", 0)


@pytest.mark.parametrize("size,expected", [(100, "needs_attention"), (101, "rolled_back")])
def test_rejected_second_write_keeps_recovery_scoped_to_the_approved_method(routine, size, expected):
    observed = _observed(size)
    row = _enqueue(routine, observed=observed)
    world = routine.world
    playlist = world.playlists["target"]
    attempts = []

    def provider(workspace):
        api = routine.factory(workspace)
        send = api._http._session.request

        def transport(method, url, **kwargs):
            body = kwargs["json"]
            attempts.append(body)
            if len(attempts) == 2:
                response = requests.Response()
                response.status_code, response._content = 400, b"{}"
                return response
            if "range_start" in body:
                playlist.update(advance(playlist, {"method": method, "path": "/playlists/target/items", "body": body}))
                playlist["snapshot_id"] = "snapshot-1"
                response = requests.Response()
                response.status_code, response._content = 200, b'{"snapshot_id":"snapshot-1"}'
                return response
            response = send(method, url, **kwargs)
            playlist["track_added_at"] = [RESET] * len(playlist["track_uris"])
            return response

        api._http._session.request = transport
        return api

    worker = OperationWorker(
        routine.app, repository=routine.repository, handlers=handlers(), api_factory=provider, heartbeat_interval=0
    )
    assert worker.run_once(row.id)
    completed = routine.repository.get(row.id)
    assert completed.state == expected, completed.journal["result"]
    assert not proves_playlist_write(row.id, completed.journal["result"], completed.journal)
    if size == 100:
        assert len(attempts) == 2 and all("range_start" in body for body in attempts)
        assert completed.journal["recovery"]["reason"] == "move_compensation_unsupported"
    else:
        assert playlist["track_uris"] == list(observed.track_uris)
        assert playlist["track_added_at"] != observed.track_added_at


@pytest.mark.parametrize("restart", [False, True])
def test_replacement_rechecks_dates_after_freeze_before_dispatch(routine, monkeypatch, restart):
    row = _enqueue(routine)
    checkpoint = routine.repository.checkpoint

    def freeze(lease, document, **kwargs):
        result = checkpoint(lease, document, **kwargs)
        if document.get("plans") and not routine.world.writes:
            # Keep URIs and revision unchanged while invalidating the approved sorting dates.
            routine.world.playlists["target"]["track_added_at"][0] = RESET
            if restart:
                raise Crash()
        return result

    with monkeypatch.context() as interruption:
        interruption.setattr(routine.repository, "checkpoint", freeze)
        if restart:
            with pytest.raises(Crash):
                routine.run(row)
            assert not routine.world.writes
        else:
            completed = routine.run(row)
    if restart:
        expire_lease(routine.repository, row.id)
        completed = routine.run(row)
    assert completed.state == "failed"
    assert completed.journal["result"]["error_code"] == "review_changed"
    assert not routine.world.writes
