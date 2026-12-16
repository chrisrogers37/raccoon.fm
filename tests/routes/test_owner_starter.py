"""The starter picker, visit and proof have separate, workspace-bound effects."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import patch

import pytest
from sqlalchemy.exc import SQLAlchemyError

from shuffify.models.agent_preview import AgentPreview
from shuffify.models.db import JobExecution, RoutineActivationReceipt, RoutineStarterVisit, Schedule, Workspace, db
from shuffify.services import agent_grants, agent_read, signed_digest
from shuffify.services.routine_starter_eligibility import VISIT_ASSERTION_AGE_S, starter_grant, visit_assertion
from shuffify.services.starter_provenance import starter_incarnation
from tests.routes.test_agent_confirmed_changes import set_write
from tests.routes.test_agent_connections import create
from tests.routes.test_mcp_playlist_targets import connected, provider
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.routes.test_starter_activation import StarterSpotify
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_routine_graph_activation import saved
from tests.services.test_routine_starter_progress import make_starter

LIBRARY = {"surface": "library"}
ROUTINES = {"surface": "routines"}


@pytest.fixture
def owner(db_app):
    db_app.config["SCHEDULER_ENABLED"] = True
    client, wid, token, grant = connected(db_app)
    set_write(client, grant, True)
    api = StarterSpotify()
    api.owner = "owner-a"

    def send(name, args):
        return call(db_app, token, name, args)

    with provider(api):
        yield db.session.get(Workspace, wid), api, send, client, grant


def _offer(send, surface=LIBRARY):
    reply = send("get_starter", surface)
    assert reply["ok"], reply
    return reply["data"]


def _scope(send):
    return {"playlist_ref": send("resolve_playlist", {"name": "Morning Mix"})["data"]["playlist_ref"]}


def test_visibility_pagination_example_and_reads_never_record_visits(owner):
    workspace, api, send, *_ = owner
    api.playlists["target"]["name"] = "Private target!"
    api.playlists["other"] = {"owner": "foreign", "collaborative": True, "name": "Shared"}
    first = _offer(send, {**LIBRARY, "limit": 1})
    assert first["status"] == "eligible" and len(first["playlist_refs"]) == 1 and first["next_cursor"]
    second = _offer(send, {**LIBRARY, "cursor": first["next_cursor"]})
    assert second["playlist_refs"]
    owned = sum(p.get("owner", api.owner) == api.owner for p in api.playlists.values())
    assert len(second["playlist_refs"]) + 1 == owned
    assert send("get_starter", {**ROUTINES, "cursor": first["next_cursor"]})["error"]["code"] == "invalid_cursor"
    ref = send("resolve_playlist", {"name": "Private target!"})["data"]["playlist_ref"]
    row = saved(workspace, "target")
    example = _offer(send, {**LIBRARY, "playlist_ref": ref})["example"]
    assert example["can_create"] and example["sampled_positions"] == [1, 2, 3]
    assert sorted(example["sampled_source_positions"]) == [1, 2, 3]
    assert example["candidate_routine_refs"] == [agent_read.make_ref("routine", workspace.id, row.id)]
    output = json.dumps([first, second, example])
    assert all(value not in output for value in ("Private target!", "owner-a", "spotify:track:", "Shared", "artist"))
    assert not RoutineStarterVisit.query.count() and not AgentPreview.query.count() and not api.writes


def test_record_is_explicit_bound_and_returns_original_visit_without_provider_io(owner):
    workspace, api, send, _, _ = owner
    library = _offer(send)
    routines = _offer(send, ROUTINES)
    before = list(api.calls)
    assert not RoutineStarterVisit.query.count()
    first = send("record_starter_visit", {**LIBRARY, "visit_ref": library["visit_ref"]})
    assert first["ok"] and first["data"]["status"] == "recorded"
    assert send("record_starter_visit", {**LIBRARY, "visit_ref": library["visit_ref"]}) == first
    assert send("record_starter_visit", {**ROUTINES, "visit_ref": routines["visit_ref"]}) == first
    visit = RoutineStarterVisit.query.one()
    assert visit.workspace_id == workspace.id and visit.surface == "library"
    assert first["data"]["eligible_at"] == visit.eligible_at.isoformat()
    assert api.calls == before and not Schedule.query.count() and not JobExecution.query.count()


@pytest.mark.parametrize("change", ["disabled", "existing", "none", "read_only"])
def test_offer_gates_do_not_leak_a_visit_ref(owner, db_app, change):
    workspace, api, send, client, grant = owner
    if change == "disabled":
        db_app.config["SCHEDULER_ENABLED"] = False
    elif change == "existing":
        saved(workspace, "target", enabled=False)
    elif change == "none":
        api.playlists.clear()
    else:
        set_write(client, grant, False)
    view = _offer(send, ROUTINES)
    assert not view.get("visit_ref")
    if change in ("disabled", "existing"):
        assert view["status"] == "unavailable" and not api.calls
    else:
        assert view["status"] == ("no_candidate" if change == "none" else "eligible")
    assert not RoutineStarterVisit.query.count()


@pytest.mark.parametrize("change", ["surface", "new_grant", "expired", "generation", "existing", "browser"])
def test_foreign_stale_or_transferred_visit_is_refused(owner, change, db_app, monkeypatch):
    workspace, api, send, client, _ = owner
    ref = _offer(send, ROUTINES)["visit_ref"]
    args = {**ROUTINES, "visit_ref": ref}
    before = list(api.calls)
    if change == "surface":
        args.update(LIBRARY)
    elif change == "new_grant":
        grant, other = create(client)
        set_write(client, grant["ref"], True)

        def send(name, payload):
            return call(db_app, other, name, payload)
    elif change == "expired":
        issued = signed_digest._now(None)
        monkeypatch.setattr(signed_digest, "_now", lambda now: issued + VISIT_ASSERTION_AGE_S + 1)
    elif change == "generation":
        workspace.spotify_connection.credential_generation += 1
        db.session.commit()
    elif change == "existing":
        saved(workspace, "target")
    else:
        browser = visit_assertion(workspace.id, starter_grant(workspace), "routines")
        args["visit_ref"] = agent_read._b64(browser["issued_at"].to_bytes(8) + bytes.fromhex(browser["signature"]))
        raw = agent_read._unb64(ref)
        response = client.post("/api/routines/starter/visit", json={**ROUTINES, "assertion": {
            "version": 1, "issued_at": int.from_bytes(raw[:8]), "signature": raw[8:].hex(),
        }})
        assert response.status_code == 409
    assert send("record_starter_visit", args)["error"]["code"] == "review_changed"
    assert not RoutineStarterVisit.query.count() and api.calls == before


def test_only_verified_scheduled_incarnation_satisfies_progress(owner):
    workspace, api, send, *_ = owner
    row = make_starter(workspace)
    slot = row.starter_first_due_at
    ref = agent_read.make_ref("routine", workspace.id, row.id)
    args = {**ROUTINES, "routine_ref": ref}
    db.session.add(JobExecution(workspace_id=workspace.id, schedule_id=row.id, kind="schedule_run",
                                started_at=slot, state="succeeded", status="success",
                                result_json={"metadata": {"triggered_by": "manual"}}))
    db.session.commit()
    with patch("shuffify.services.owner.starter.get_schedule_registrations", return_value={
        row.id: {"starter_timing": {"state": "future"}},
    }):
        progress = _offer(send, args)["progress"]
        assert progress["state"] == "waiting" and not progress["run_ref"]
        job = JobExecution(
            workspace_id=workspace.id, schedule_id=row.id, kind="schedule_run", scheduled_for=slot,
            started_at=slot, state="queued", status="queued",
            starter_incarnation=starter_incarnation(row.id, row.created_at),
        )
        db.session.add(job)
        db.session.commit()
        assert _offer(send, args)["progress"]["state"] == "delayed"
        job.state, job.status, job.completed_at = "succeeded", "success", slot + timedelta(seconds=30)
        job.starter_outcome_version, job.starter_outcome, job.starter_changed_positions = 1, "verified", 3
        db.session.commit()
        proof = _offer(send, args)["progress"]
        assert proof["state"] == "verified" and proof["changed_positions"] == 3
        assert proof["run_ref"] == agent_read.make_ref("run", workspace.id, job.id)
        with patch.object(agent_read, "_spotify_visible", return_value=False):
            assert send("get_starter", args)["error"]["code"] == "unavailable"
    assert not api.calls and not RoutineStarterVisit.query.count()


def test_explicit_activation_reuses_policy_and_recovers_receipt_without_recording_visit(owner):
    _, api, send, *_ = owner
    when = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%H:%M")
    args = {**_scope(send), "policy_version": 1, "timing": {"kind": "daily", "time": when, "timezone": "UTC"}}
    assert send("preview_starter", {**args, "policy_version": True})["error"]["code"] == "invalid_input"
    assert send("preview_starter", {**args, "timing": {"kind": "interval", "interval": "daily"}})["error"]
    preview = send("preview_starter", args)["data"]
    assert preview["requires_confirmation"] and preview["first_due_at"] and preview["starter_policy_version"] == 1
    assert not Schedule.query.count() and not RoutineStarterVisit.query.count()
    decision = {"preview_ref": preview["preview_ref"], "confirmed": True}
    accepted = send("apply_preview", decision)
    assert accepted["ok"] and accepted == send("apply_preview", decision)
    assert Schedule.query.one().starter_policy_version == 1
    assert RoutineActivationReceipt.query.count() == 1 and not RoutineStarterVisit.query.count()
    assert not JobExecution.query.count() and not api.writes


def test_failed_audit_transaction_does_not_enroll_or_consume_the_reference(owner):
    _, _, send, *_ = owner
    args = {**LIBRARY, "visit_ref": _offer(send)["visit_ref"]}
    with patch.object(agent_grants, "record_call", side_effect=SQLAlchemyError):
        assert send("record_starter_visit", args)["error"]["code"] == "unavailable"
    assert not RoutineStarterVisit.query.count()
    assert send("record_starter_visit", args)["ok"] and RoutineStarterVisit.query.count() == 1


@pytest.mark.integration
def test_parallel_clients_serialize_the_first_visit(postgres_app):
    postgres_app.config["SCHEDULER_ENABLED"] = True
    client, _, token, grant = connected(postgres_app)
    set_write(client, grant, True)
    api = StarterSpotify()
    api.owner = "owner-a"
    barrier = Barrier(2, timeout=10)

    def send(name, args):
        return call(postgres_app, token, name, args)

    def visit(args):
        barrier.wait()
        return send("record_starter_visit", args)

    with provider(api):
        offers = [{**surface, "visit_ref": _offer(send, surface)["visit_ref"]} for surface in (LIBRARY, ROUTINES)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(visit, args) for args in offers]
        first, second = [future.result(timeout=15) for future in pending]
    assert first["ok"] and first == second
    with postgres_app.app_context():
        assert RoutineStarterVisit.query.count() == 1
        assert not Schedule.query.count() and not JobExecution.query.count()
