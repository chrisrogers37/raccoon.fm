"""Owner lifecycle changes use the same saved routine policy as the web editor."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import patch as mock_patch

import pytest

from raccoon.enums import ActivityType, JobType
from raccoon.models.agent_preview import AgentPreview
from raccoon.models.db import ActivityLog, JobExecution, RoutineActivationReceipt, Schedule, Workspace, db
from raccoon.services import agent_writes, routine_policy, scheduler_service
from raccoon.services.agent_read import make_ref
from raccoon.services.owner import schedules
from raccoon.services.schedule_utils import schedule_revision
from tests.paths import api_path
from tests.playlist_setup_fixtures import TARGET, SetupSpotify, add_link, add_pair, add_source
from tests.routes.live_review_helpers import reviewed_delete
from tests.routes.test_agent_confirmed_changes import set_write
from tests.routes.test_mcp_playlist_targets import connected, provider
from tests.routes.test_mcp_read_tools import add_run, call
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.routes.test_starter_activation import StarterSpotify
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_routine_graph_activation import accept, graph_args, saved
from tests.workspaces import session_values


def test_stale_browser_delete_refused_like_hosted_preview(db_app):
    client, wid, token, grant = connected(db_app)
    set_write(client, grant, True)
    api = SetupSpotify(owner="owner-a")
    with provider(api), mock_patch("raccoon.routes.require_auth", return_value=api):
        def send(tool, args):
            return call(db_app, token, tool, args)

        row = saved(db.session.get(Workspace, wid), TARGET)
        ident = row.id
        path = api_path(f"/schedules/{ident}")
        hosted = _review(send, row)
        assert client.delete(path).status_code == 409
        listed = client.get(api_path(f"/playlist/{TARGET}/routines/context")).json["routines"][0]
        review = {
            "expected_revision": listed["schedule_revision"], "intent": listed["delete_intent"], "confirmed": True,
        }
        row.schedule_value = "weekly"
        db.session.commit()
        assert _apply(send, hosted)["error"]["code"] == "review_changed"
        refused = client.delete(path, json=review)
        assert refused.status_code == 409 and refused.json["error_code"] == "review_changed"
        assert "expired" in refused.json["message"] and "confirm deletion again" in refused.json["message"]
        db.session.expire_all()
        assert db.session.get(Schedule, ident).schedule_value == "weekly" and not api.writes


@pytest.fixture
def owner(db_app):
    client, wid, token, ref = connected(db_app)
    set_write(client, ref, True)
    api = SetupSpotify(owner="owner-a")
    with provider(api):
        yield db.session.get(Workspace, wid), api, lambda tool, args: call(db_app, token, tool, args)


def _args(row, **kwargs):
    return {
        "routine_ref": make_ref("routine", row.workspace_id, row.id),
        "expected_revision": schedule_revision(row), **kwargs,
    }


def _review(send, row, enabled=None):
    if enabled is None:
        reply = send(schedules.DELETE, _args(row))
    else:
        reply = send(schedules.STATE, _args(row, desired_enabled=enabled))
    assert reply["ok"], reply
    return reply["data"]


def _apply(send, review):
    return send("apply_preview", {"preview_ref": review["preview_ref"], "confirmed": True})


@pytest.mark.parametrize("job", list(JobType))
def test_pause_resume_and_delete_each_family_is_reviewed_and_replayable(owner, job):
    workspace, api, send = owner
    add_source(workspace, "src1")
    add_link(workspace, enabled=True)
    add_pair(workspace)
    params = {"target_size": 100} if job == "rotate" else {}
    row = saved(workspace, TARGET, job, params=params)
    ident = row.id
    pause = _review(send, row, False)
    assert pause["enabled"] is True and pause["desired_enabled"] is False and pause["runs_now"] is False
    assert pause["job_type"] == job and pause["timing"]["timezone"] == "UTC"
    assert pause["requires_confirmation"] and row.is_enabled
    assert not api.calls and not JobExecution.query.count()
    assert send("get_preview", {"preview_ref": pause["preview_ref"]})["data"] == pause
    paused = _apply(send, pause)
    assert paused["ok"] and paused["data"]["enabled"] is False
    assert _apply(send, pause) == paused
    db.session.expire_all()
    assert row.is_enabled is False and schedule_revision(row) == paused["data"]["revision"]
    unchanged = _review(send, row, False)
    assert unchanged["status"] == "no_changes" and "preview_ref" not in unchanged
    assert not api.calls
    resume = _review(send, row, True)
    reads = len(api.calls)
    assert reads > 0 and not row.is_enabled
    assert "Morning Mix" not in json.dumps(resume) and "owner-a" not in json.dumps(resume)
    resumed = _apply(send, resume)
    assert resumed["ok"], resumed
    assert len(api.calls) > reads and not api.writes
    assert _apply(send, resume) == resumed
    db.session.expire_all()
    assert row.is_enabled and schedule_revision(row) == resumed["data"]["revision"]
    assert not JobExecution.query.count()
    delete = _review(send, row)
    assert delete["retains_run_receipts"] and delete["retains_snapshots"] and not delete["deletes_playlist"]
    assert delete["removes_legacy_history"] and db.session.get(Schedule, ident)
    deleted = _apply(send, delete)
    assert deleted["ok"] and deleted["data"]["deleted"] is True
    assert _apply(send, delete) == deleted
    db.session.expire_all()
    assert not db.session.get(Schedule, ident) and not api.writes


@pytest.mark.parametrize("invalid", [None, 0, 1, "false", [], {}])
def test_state_requires_explicit_boolean_without_bypass(owner, invalid):
    workspace, api, send = owner
    row = saved(workspace, TARGET)
    args = _args(row, desired_enabled=invalid)
    assert send(schedules.STATE, args)["error"]["code"] == "invalid_input"
    assert send(schedules.STATE, _args(row))["error"]["code"] == "invalid_input"
    assert send(schedules.DELETE, _args(row, confirmed=True))["error"]["code"] == "invalid_input"
    assert not AgentPreview.query.count() and not api.calls


@pytest.mark.parametrize("enabled", [False, True, None])
def test_changed_definition_or_cross_workspace_reference_refuses_before_mutating(owner, enabled):
    workspace, api, send = owner
    row = saved(workspace, TARGET, enabled=not enabled)
    args = _args(row, routine_ref=make_ref("routine", workspace.id + 1, row.id))
    assert send(schedules.DELETE, args)["error"]["code"] == "not_found"
    preview = _review(send, row, enabled)
    row.schedule_value = "weekly"
    db.session.commit()
    api.calls.clear()
    assert _apply(send, preview)["error"]["code"] == "review_changed"
    db.session.expire_all()
    assert row.is_enabled is not enabled and row.schedule_value == "weekly" and not api.calls


def test_resume_rechecks_eligibility_capacity_and_dependencies(owner, monkeypatch):
    workspace, api, send = owner
    row = saved(workspace, TARGET, "raid", enabled=False)
    args = _args(row, desired_enabled=True)
    assert send(schedules.STATE, args)["error"]["code"] == "setup_prerequisites"
    source = add_source(workspace, "src1")
    preview = _review(send, row, True)
    source.raid_count += 1
    db.session.commit()
    assert _apply(send, preview)["error"]["code"] == "review_changed"
    preview = _review(send, row, True)
    saved(workspace, "other")
    monkeypatch.setattr(routine_policy, "MAX_PER_WORKSPACE", 1)
    assert _apply(send, preview)["error"]["code"] == "setup_prerequisites"
    assert send(schedules.STATE, args)["error"]["code"] == "setup_prerequisites"
    assert not row.is_enabled and not api.writes


def test_resume_requires_current_edit_rights(owner):
    workspace, api, send = owner
    row = saved(workspace, TARGET, enabled=False)
    preview = _review(send, row, True)
    api.playlists[TARGET]["owner"] = "another-account"
    assert _apply(send, preview)["error"]["code"] == "not_found"
    assert not row.is_enabled and not api.writes


def test_membership_change_invalidates_delete_and_reveals_effects(owner):
    workspace, _, send = owner
    first = saved(workspace, "another")
    second = saved(workspace, TARGET)
    old = _review(send, second)
    accept(workspace, graph_args((1, [], None), (2, [1], None)), {1: first.id, 2: second.id})
    db.session.commit()
    assert _apply(send, old)["error"]["code"] == "review_changed"
    pause = _review(send, second, False)
    assert pause["graph_role"] == "linked" and pause["graph_effect"] == "block_graph"
    assert _apply(send, pause)["ok"]
    resume = _review(send, second, True)
    assert resume["graph_effect"] == "recheck_all_members" and _apply(send, resume)["ok"]
    delete = _review(send, first)
    sibling = _review(send, second)
    assert delete["graph_role"] == "anchor" and delete["graph_effect"] == "others_continue"
    assert _apply(send, delete)["ok"] and db.session.get(Schedule, second.id)
    assert _apply(send, sibling)["error"]["code"] == "review_changed"


def test_delete_keeps_durable_receipt_and_rolls_back_if_confirmation_cannot_be_saved(owner, monkeypatch):
    workspace, _, send = owner
    row = saved(workspace, TARGET)
    run_id = add_run(workspace.id, kind="schedule_run", schedule_id=row.id)
    db.session.commit()
    ident = row.id
    delete = _review(send, row)
    with monkeypatch.context() as patch:
        def stale(*args):
            raise schedules.ToolError("review_expired")

        patch.setattr(agent_writes, "_finish", stale)
        assert _apply(send, delete)["error"]["code"] == "review_expired"
    db.session.expire_all()
    assert db.session.get(Schedule, ident) and db.session.get(JobExecution, run_id).schedule_id == ident
    assert _apply(send, delete)["ok"]
    db.session.expire_all()
    assert db.session.get(JobExecution, run_id).schedule_id is None


def _create(send, job="shuffle", **kwargs):
    ref = send("resolve_playlist", {"name": "Morning Mix"})["data"]["playlist_ref"]
    payload = {
        "playlist_ref": ref, "job_type": job,
        "timing": {"kind": "weekly", "weekday": "fri", "time": "18:00", "timezone": "America/New_York"},
    }
    if "shuffle" in job:
        payload.update(algorithm_name="NewestFirstShuffle", algorithm_params={"jitter": 1})
    elif job == "rotate":
        payload.update(algorithm_params={"target_size": 100, "protect_count": 2})
    elif "drip" in job:
        payload.update(algorithm_params={"drip_count": 3})
    return {**payload, **kwargs}


@pytest.mark.parametrize("job", list(JobType))
def test_create_and_edit_share_normalized_review_and_durable_receipts(owner, job):
    workspace, api, send = owner
    add_source(workspace, "src1")
    add_link(workspace, enabled=True)
    add_pair(workspace)
    args = _create(send, job)
    result = send(schedules.CREATE, args)
    assert result["ok"], result
    review = result["data"]
    assert review["job_type"] == job and review["timing"] == args["timing"]
    assert review["source_count"] == 1 and review["desired_enabled"] is True and not review["runs_now"]
    assert not any(secret in json.dumps(review) for secret in ("owner-a", "Morning Mix", "src1", "col1", "arc1"))
    assert not Schedule.query.count() and not RoutineActivationReceipt.query.count()
    applied = _apply(send, review)
    assert applied["ok"], applied
    assert _apply(send, review) == applied
    assert send("get_preview", {"preview_ref": review["preview_ref"]}) == applied
    row = Schedule.query.one()
    assert row.id == RoutineActivationReceipt.query.one().schedule_id == applied["data"]["schedule_id"]
    assert row.job_type == job and row.is_enabled and row.schedule_value == "0 18 * * fri"
    assert row.timezone == "America/New_York" and row.algorithm_params == args.get("algorithm_params", {})
    assert row.target_playlist_id == TARGET and schedule_revision(row) == applied["data"]["revision"]
    assert not JobExecution.query.count() and not api.writes
    assert send(schedules.CREATE, args)["error"]["code"] == "existing_routine"
    assert send(schedules.CREATE, {**args, "create_another": True})["data"]["same_kind_count"] == 1
    pause = _review(send, row, False)
    assert _apply(send, pause)["ok"]
    db.session.expire_all()
    edit = send(schedules.EDIT, _args(row, timing={"kind": "daily", "time": "06:05", "timezone": "Asia/Tokyo"}))
    assert edit["ok"], edit
    assert not edit["data"]["desired_enabled"] and edit["data"]["algorithm_params"] == row.algorithm_params
    assert row.schedule_value == "0 18 * * fri"
    changed = _apply(send, edit["data"])
    assert changed["ok"], changed
    assert _apply(send, edit["data"]) == changed
    db.session.expire_all()
    assert changed["data"]["enabled"] is False and not row.is_enabled
    assert row.schedule_value == "5 6 * * *" and row.timezone == "Asia/Tokyo"
    assert row.algorithm_params == args.get("algorithm_params", {}) and row.job_type == job
    assert RoutineActivationReceipt.query.count() == 2 and Schedule.query.count() == 1
    assert not JobExecution.query.count() and not api.writes


def test_a_saved_weekday_number_can_be_sent_back_as_it_was_read(owner):
    workspace, _, send = owner
    row = saved(workspace, TARGET, kind="cron", value="0 9 * * 1-5")
    timing = send("get_routine", {"schedule_id": row.id})["data"]["timing"]
    assert timing == {"kind": "advanced", "expression": "0 9 * * 1-5", "timezone": "UTC"}
    review = send(schedules.EDIT, _args(row, timing=timing, algorithm_params={"keep_first": 3}))["data"]
    assert review["timing"] == timing and _apply(send, review)["ok"]
    db.session.expire_all()
    assert row.schedule_value == "0 9 * * 1-5" and row.algorithm_params == {"keep_first": 3}


def test_edit_preserves_legacy_sources_and_replaces_only_supplied_fields(owner):
    workspace, _, send = owner
    row = saved(workspace, TARGET, "raid_and_shuffle", ids=["src1"], params={"keep_first": 2}, enabled=False)
    assert send(schedules.EDIT, _args(row, desired_enabled=True))["error"]["code"] == "invalid_input"
    same = send(schedules.EDIT, _args(row, algorithm_params={"keep_first": 2}))
    assert same["data"]["status"] == "no_changes" and "preview_ref" not in same["data"]
    review = send(schedules.EDIT, _args(row, job_type="raid", algorithm_name=None,
                                        algorithm_params={}, desired_enabled=True))["data"]
    assert review["desired_enabled"] and review["source_count"] == 1 and "src1" not in json.dumps(review)
    assert _apply(send, review)["ok"]
    db.session.expire_all()
    assert row.job_type == "raid" and row.algorithm_name is None and row.algorithm_params == {}
    assert row.is_enabled and row.source_playlist_ids == ["src1"] and row.schedule_value == "daily"


@pytest.mark.parametrize("timing", [
    {"kind": "daily", "time": "01:05", "timezone": "not-a-zone"},
    {"kind": "weekly", "time": "01:00"},
    {"kind": "advanced", "expression": "*/5 * * * *"},
    {"kind": "advanced", "expression": "0 9 * * 1-5"},
    {"kind": "interval", "interval": "daily", "time": "01:00"},
])
def test_definition_rejects_bad_timing_and_arbitrary_worker_options(owner, timing):
    _, api, send = owner
    args = _create(send)
    for patch in ({"timing": timing}, {"algorithm_params": {"jitter": True}}, {"request_key": "mine"},
                  {"create_another": 1}, {"desired_enabled": False}, {"source_playlist_ids": ["src1"]}):
        result = send(schedules.CREATE, {**args, **patch})
        assert result["error"]["code"] == "invalid_input", result
    assert not AgentPreview.query.count() and not api.writes


@pytest.mark.parametrize("change", ["duplicate", "provider", "credentials", "source", "graph", "definition"])
def test_activation_detects_changes_after_review(owner, change):
    workspace, api, send = owner
    row = saved(workspace, TARGET) if change in ("graph", "definition") else None
    if row:
        preview = send(schedules.EDIT, _args(row, algorithm_params={"keep_first": 3}))["data"]
    else:
        preview = send(schedules.CREATE, _create(send))["data"]
    if change == "duplicate":
        saved(workspace, TARGET)
    elif change == "provider":
        api.playlists[TARGET]["name"] = "Unexpected"
    elif change == "credentials":
        workspace.spotify_connection.credential_generation += 1
    elif change == "source":
        add_source(workspace, "src1")
    elif change == "graph":
        second = saved(workspace, "another")
        accept(workspace, graph_args((1, [], None), (2, [1], None)), {1: row.id, 2: second.id})
        db.session.commit()
        changed = send(schedules.EDIT, _args(row, algorithm_params={"keep_first": 3}))
        assert changed["error"]["code"] == "routine_graph_linked"
    else:
        row.is_enabled = False
    db.session.commit()
    count = Schedule.query.count()
    result = _apply(send, preview)
    assert result["error"]["code"] == "review_changed", result
    assert not RoutineActivationReceipt.query.count() and not api.writes and Schedule.query.count() == count


def test_activation_receipt_and_preview_roll_back_as_one_and_retry_once(owner, monkeypatch):
    _, _, send = owner
    review = send(schedules.CREATE, _create(send, timing={"kind": "advanced", "expression": "5 7 * * sat"}))["data"]
    with monkeypatch.context() as patch:
        def fail(*args):
            assert Schedule.query.count() == RoutineActivationReceipt.query.count() == 1
            raise schedules.ToolError("review_expired")

        patch.setattr(agent_writes, "_finish", fail)
        assert _apply(send, review)["error"]["code"] == "review_expired"
    assert Schedule.query.count() == RoutineActivationReceipt.query.count() == 0
    first = _apply(send, review)
    assert first["ok"] and _apply(send, review) == first
    row = Schedule.query.one()
    assert row.advanced_cron and row.timezone == "UTC" and row.schedule_value == "5 7 * * sat"
    assert RoutineActivationReceipt.query.count() == 1
    delete = _review(send, row)
    assert _apply(send, delete)["ok"]
    assert _apply(send, review) == first
    assert not Schedule.query.count() and RoutineActivationReceipt.query.count() == 1


def test_rebind_only_missing_target_without_starting_it(owner):
    workspace, _, send = owner
    row = saved(workspace, TARGET)
    ref = _create(send)["playlist_ref"]
    assert send(schedules.EDIT, _args(row, playlist_ref=ref))["error"]["code"] == "invalid_input"
    row.target_playlist_id = ""
    db.session.commit()
    assert send(schedules.EDIT, _args(row, playlist_ref=ref, desired_enabled=True))["error"]["code"] == "invalid_input"
    preview = send(schedules.EDIT, _args(row, playlist_ref=ref))["data"]
    assert preview["rebind_target"] and preview["desired_enabled"] is False
    assert _apply(send, preview)["ok"]
    db.session.expire_all()
    assert row.target_playlist_id == TARGET and not row.is_enabled


@pytest.mark.integration
def test_simultaneous_browser_deletions_recover_the_same_receipt(postgres_app):
    first, wid, _, _ = connected(postgres_app)
    second = postgres_app.test_client()
    with postgres_app.app_context():
        workspace = db.session.get(Workspace, wid)
        row = saved(workspace, TARGET)
        path = api_path(f"/schedules/{row.id}")
        review = reviewed_delete(row)
        with second.session_transaction() as session:
            session.update(session_values(workspace))

    # Both requests must first observe the original row and an absent receipt.
    barrier = Barrier(2, timeout=10)
    acquire = scheduler_service.playlist_lock

    def synchronize(*args, **kwargs):
        barrier.wait()
        return acquire(*args, **kwargs)

    api = SetupSpotify(owner="owner-a")
    with mock_patch("raccoon.routes.require_auth", return_value=api):
        with mock_patch.object(scheduler_service, "playlist_lock", synchronize), ThreadPoolExecutor(2) as pool:
            pending = [pool.submit(client.delete, path, json=review) for client in (first, second)]
            replies = [result.result(timeout=15) for result in pending]
        assert [reply.status_code for reply in replies] == [200, 200]
        assert replies[0].json == replies[1].json and replies[0].json["deleted"]
        wrong = {**review, "expected_revision": "0" * 64}
        assert first.delete(path, json=wrong).status_code == 404
    with postgres_app.app_context():
        assert not Schedule.query.count() and not api.writes
        assert ActivityLog.query.filter_by(workspace_id=wid, activity_type=ActivityType.SCHEDULE_DELETE).count() == 1


@pytest.mark.integration
@pytest.mark.parametrize("enabled", [False, True, None])
def test_simultaneous_decisions_recover_exact_state_or_delete_receipt(postgres_app, monkeypatch, enabled):
    app = postgres_app
    client, wid, token, grant = connected(app)
    set_write(client, grant, True)

    def send(tool, args):
        return call(app, token, tool, args)

    wait = Barrier(2, timeout=10)
    apply = schedules.apply

    def synchronize(*args, **kwargs):
        wait.wait()
        return apply(*args, **kwargs)

    monkeypatch.setattr(schedules, "apply", synchronize)
    with provider(SetupSpotify(owner="owner-a")):
        with app.app_context():
            row = saved(db.session.get(Workspace, wid), TARGET, enabled=not enabled)
            review = _review(send, row, enabled)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [pool.submit(_apply, send, review) for _ in range(2)]
            first, second = [reply.result(timeout=15) for reply in outcomes]
        assert first == second and first["ok"], (first, second)
        with app.app_context():
            assert AgentPreview.query.one().receipt == first["data"]
            if enabled is None:
                assert not Schedule.query.count()
            else:
                assert Schedule.query.one().is_enabled is enabled


@pytest.mark.parametrize("change", ["none", "past_due", "not_viable"])
def test_starter_review_binds_first_due_and_checks_playlist_again(owner, db_app, monkeypatch, change):
    workspace, _, send = owner
    db_app.config["SCHEDULER_ENABLED"] = True
    after = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(minutes=4)
    api = StarterSpotify()
    api.owner = workspace.spotify_connection.spotify_id
    with provider(api):
        args = _create(send, algorithm_name="BasicShuffle", algorithm_params={"keep_first": 0},
                       timing={"kind": "daily", "time": after.strftime("%H:%M"), "timezone": "UTC"},
                       starter_policy_version=1)
        review = send(schedules.CREATE, args)
        assert review["ok"], review
        preview = review["data"]
        assert datetime.fromisoformat(preview["first_due_at"]) == datetime.fromisoformat(preview["expires_at"]) == after
        if change == "past_due":
            class Clock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return after

            monkeypatch.setattr("raccoon.services.routine_activation_service.datetime", Clock)
            assert _apply(send, preview)["error"]["code"] == "review_expired"
        elif change == "not_viable":
            api.tracks = [api.tracks[0]] * 3
            assert _apply(send, preview)["error"]["code"] == "review_changed"
        else:
            applied = _apply(send, preview)
            assert applied["ok"] and _apply(send, preview) == applied
            row = Schedule.query.one()
            assert row.starter_policy_version == 1 and row.starter_first_due_at == after
    assert Schedule.query.count() == (1 if change == "none" else 0)
    assert not JobExecution.query.count() and not api.writes


@pytest.mark.parametrize("enabled", [False, True, None])
def test_state_and_delete_recheck_the_exact_timer_under_lock(owner, monkeypatch, enabled):
    workspace, _, send = owner
    row = saved(workspace, TARGET, enabled=not enabled)
    preview = _review(send, row, enabled)
    acquire = schedules.lock_configuration_targets

    def change_before_acquiring(*args, **kwargs):
        # Simulate the winning writer becoming visible just before the locked read.
        Schedule.query.filter_by(id=row.id).update({"schedule_value": "weekly"}, synchronize_session=False)
        return acquire(*args, **kwargs)

    monkeypatch.setattr(schedules, "lock_configuration_targets", change_before_acquiring)
    assert _apply(send, preview)["error"]["code"] == "review_changed"
    assert not AgentPreview.query.one().receipt


@pytest.mark.parametrize("action", ["state", "delete", "edit", "create"])
def test_busy_target_does_not_consume_an_approved_preview(owner, monkeypatch, action):
    workspace, _, send = owner
    if action == "create":
        preview = send(schedules.CREATE, _create(send))["data"]
    else:
        row = saved(workspace, TARGET)
        if action == "edit":
            preview = send(schedules.EDIT, _args(row, algorithm_params={"keep_first": 1}))["data"]
        else:
            preview = _review(send, row, False if action == "state" else None)
    with monkeypatch.context() as patch:
        patch.setattr(schedules, "lock_configuration_targets", lambda *args, **kwargs: False)
        busy = _apply(send, preview)
        assert busy["error"]["code"] == "playlist_busy" and busy["error"]["retryable"] is True
    assert _apply(send, preview)["ok"]


@pytest.mark.integration
@pytest.mark.parametrize("editing", [False, True])
def test_racing_definition_approvals_can_only_save_one_activation(postgres_app, editing, monkeypatch):
    client, wid, token, grant = connected(postgres_app)
    set_write(client, grant, True)

    def send(tool, args):
        return call(postgres_app, token, tool, args)

    barrier = Barrier(2, timeout=10)
    apply = schedules.apply

    def join(*args, **kwargs):
        barrier.wait()
        return apply(*args, **kwargs)

    with provider(SetupSpotify(owner="owner-a")):
        with postgres_app.app_context():
            if editing:
                row = saved(db.session.get(Workspace, wid), TARGET)
                preview = send(schedules.EDIT, _args(row, algorithm_params={"keep_first": 1}))["data"]
            else:
                preview = send(schedules.CREATE, _create(send))["data"]
        with monkeypatch.context() as patch:
            patch.setattr(schedules, "apply", join)
            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = [pool.submit(_apply, send, preview) for _ in range(2)]
                replies = [request.result(timeout=15) for request in pending]
        recovered = _apply(send, preview)
        assert recovered["ok"] and recovered in replies, replies
        for reply in replies:
            assert reply == recovered or reply["error"] == {"code": "playlist_busy", "retryable": True}
        with postgres_app.app_context():
            assert Schedule.query.count() == RoutineActivationReceipt.query.count() == 1
            assert AgentPreview.query.one().receipt == recovered["data"]
