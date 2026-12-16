"""Public Inbox selections and the worker's local-first dismissal, with fixture Spotify only."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier

import jsonschema
import pytest

from shuffify.models.db import JobExecution, PendingRaidTrack, RaidPlaylistLink, db
from shuffify.services import agent_read
from shuffify.services.owner import inbox as service
from shuffify.services.owner.inbox import effect
from shuffify.spotify.exceptions import SpotifyForbiddenError
from tests.routes.test_agent_confirmed_changes import set_write
from tests.routes.test_agent_connections import create, sign_in
from tests.routes.test_agent_oauth import ORIGIN
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_mcp_writes import worker as worker
from tests.routes.test_owner_routines import Terminal, cli_for
from tests.routes.test_owner_settings import connect
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_crash_recovery import uri
from tests.services.operations.test_dismiss_commands import inbox as inbox
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.operations.test_routine_commands import routine as routine
from tests.workspaces import session_values


@pytest.fixture
def owner(inbox, worker, monkeypatch):
    app = inbox.app
    monkeypatch.setitem(app.config, "PUBLIC_ORIGIN", ORIGIN)
    client = app.test_client()
    with client.session_transaction() as state:
        state.update(session_values(inbox.workspace, access_token=None))
    grant, token = create(client)
    set_write(client, grant["ref"], True)

    def send(tool, args=None):
        return call(app, token, tool, args)

    return client, send


def _pending(workspace, number, target="target"):
    return PendingRaidTrack(
        workspace_id=workspace, target_playlist_id=target, track_uri=uri(number), track_name="Private track",
        source_name="Private discovery", source_playlist_id="privateOrigin", status="pending",
    )


def _args(send):
    [group] = send("list_inbox")["data"]["items"]
    page = send("get_inbox", {"inbox_ref": group["inbox_ref"]})["data"]
    return {"inbox_ref": group["inbox_ref"], "expected_revision": page["revision"],
            "pending_refs": [item["pending_ref"] for item in page["items"]]}


def _approval(send, args):
    review = send("preview_inbox_dismiss", args)
    assert review["ok"], review
    return {"preview_ref": review["data"]["preview_ref"], "confirmed": True}


def _private(*responses):
    text = json.dumps(responses)
    assert all(s not in text for s in ("spotify:", "track_uri", "playlist_id", "Private", "privateOrigin",
                                       "Example track", "dismissed_ids", "Collection", "Target"))


def test_inbox_exact_selection_replay_and_verified_collection_cleanup(inbox, owner, monkeypatch, capsys):
    client, send = owner
    cli = cli_for(inbox.app, client, monkeypatch, capsys)
    [group] = cli("inbox", "list")["items"]
    destination = group["inbox_ref"]
    page = cli("inbox", "get", "--inbox-ref", destination)
    assert page["items"] == group["newest"]
    selected = [item["pending_ref"] for item in page["items"]]
    assert selected == _args(send)["pending_refs"]
    review = cli("inbox", "dismiss", "--inbox-ref", destination, "--pending-refs", json.dumps(selected),
                 "--expected-revision", page["revision"])
    assert review["pending_refs"] == selected and review["collection_cleanup"] == "remove_all_matching_copies"
    assert review["dismissal_retained_if_cleanup_fails"] and not review["target_playlist_changes"]
    assert not JobExecution.query.count() and not inbox.factories
    later = _pending(inbox.workspace.id, 7)
    db.session.add(later)
    db.session.commit()
    inbox.world.playlists["collection"]["track_uris"].append(uri(7))
    target = deepcopy(inbox.world.playlists["target"])
    confirm = ["preview", "apply", "--preview-ref", review["preview_ref"]]
    with monkeypatch.context() as streams:
        streams.setattr(sys, "stdin", Terminal("y\n"))
        streams.setattr(sys, "stderr", Terminal())
        receipt = cli(*confirm, expected=6)
    assert receipt["action"] == "inbox.dismiss" and receipt == cli(*confirm, expected=6)
    query = {"run_ref": receipt["run_ref"]}
    assert send("get_run", query)["data"]["effect"] == "unknown"
    operation = JobExecution.query.one()
    assert operation.kind == "pending_dismiss" and operation.targets == ["collection", "target"]
    assert set(operation.payload) == {"version", "command", "intent"}
    assert operation.payload["command"]["selection"] == "selected"
    assert [row["id"] for row in operation.payload["command"]["pending_rows"]] == inbox.pending_ids
    assert not inbox.factories and not inbox.world.writes
    assert PendingRaidTrack.query.filter_by(status="pending").count() == 3
    completed = inbox.run_dismiss(operation)
    assert completed.state == "succeeded"
    status = send("get_run", query)["data"]
    assert status["effect"] == "target_verified"
    missing = deepcopy(completed.journal)
    missing["boundaries"]["accepted"].pop()
    assert effect("succeeded", missing) == "unknown"
    drift = deepcopy(completed.journal)
    drift["result"].update(source_status="not_required", source_playlist_id=None)
    assert effect("succeeded", drift) == "unknown"
    assert cli("operation", "get", "--run-ref", query["run_ref"]) == status
    assert cli(*confirm, expected=6) == receipt and JobExecution.query.count() == 1
    assert inbox.world.playlists["collection"]["track_uris"] == [uri(7)]
    assert inbox.world.playlists["target"] == target
    assert [method for method, _, _ in inbox.world.writes] == ["DELETE"]
    assert _args(send)["pending_refs"] == [agent_read.make_ref("pending", inbox.workspace.id, later.id)]
    _private(group, page, review, receipt, status)


def test_failed_cleanup_retains_db_dismissal_and_reports_partial(inbox, owner, monkeypatch):
    _, send = owner
    approved = _approval(send, _args(send))
    receipt = send("apply_preview", approved)["data"]

    def fail(method, path, body):
        assert method == "DELETE" and "collection" in path
        raise SpotifyForbiddenError("Private provider refusal")

    monkeypatch.setattr(inbox.world, "dispatch", fail)
    completed = inbox.run_dismiss(JobExecution.query.one())
    assert completed.journal["result"]["database_status"] == "complete" and completed.state != "succeeded"
    result = send("get_run", {"run_ref": receipt["run_ref"]})["data"]
    assert result["effect"] == "partial_known" and not send("list_inbox")["data"]["items"]
    assert send("apply_preview", approved)["data"] == receipt
    _private(receipt, result)


def test_no_link_never_requests_provider_and_requires_accepted_local_evidence(inbox, owner):
    _, send = owner
    RaidPlaylistLink.query.delete()
    db.session.commit()
    args = _args(send)
    args["pending_refs"] = args["pending_refs"][:1]
    change = _approval(send, args)
    review = send("get_preview", {"preview_ref": change["preview_ref"]})["data"]
    assert review["collection_cleanup"] == "not_required" and review["dismiss_count"] == 1
    receipt = send("apply_preview", change)["data"]
    completed = inbox.run_dismiss(JobExecution.query.one())
    assert not inbox.factories and not inbox.world.writes and len(_args(send)["pending_refs"]) == 1
    assert send("get_run", {"run_ref": receipt["run_ref"]})["data"]["effect"] == "target_verified"
    assert effect("succeeded", {"result": completed.journal["result"]}) == "unknown"


def test_mixed_foreign_or_promoted_refs_are_never_silently_trimmed(inbox, owner):
    client, send = owner
    args = _args(send)
    assert send("get_playlist", {"playlist_ref": args["inbox_ref"]})["error"]["code"] == "not_found"
    _, other = create(client)
    assert call(inbox.app, other, "get_inbox", {"inbox_ref": args["inbox_ref"]})["error"]["code"] == "not_found"
    _, foreign, _ = sign_in(inbox.app, "foreign")
    elsewhere = _pending(inbox.workspace.id, 10, target="elsewhere")
    another = _pending(foreign, 11)
    promoted = _pending(inbox.workspace.id, 12)
    promoted.status = "promoted"
    db.session.add_all([elsewhere, another, promoted])
    db.session.commit()
    for row in (elsewhere, another, promoted):
        wrong_ref = agent_read.make_ref("pending", row.workspace_id, row.id)
        wrong = {**args, "pending_refs": [args["pending_refs"][0], wrong_ref]}
        assert send("preview_inbox_dismiss", wrong)["error"]["code"] == "not_found"
    for extra in ({"pending_refs": []}, {"pending_refs": None}, {"pending_refs": args["pending_refs"] * 2},
                  {"playlist_ref": args["inbox_ref"]}, {"track_ids": inbox.pending_ids}, {"all": True},
                  {"confirmed": True}, {"pending_refs": [1]}, {"pending_refs": [uri(5)]}):
        assert send("preview_inbox_dismiss", {**args, **extra})["error"]["code"] == "invalid_input"
    assert not JobExecution.query.count() and not inbox.factories


@pytest.mark.parametrize("change", ["promoted", "changed_uri", "changed_link"])
def test_edits_to_selected_rows_or_link_invalidate_confirmation(inbox, owner, change):
    _, send = owner
    args = _args(send)
    approval = _approval(send, args)
    assert send("apply_preview", {**approval, "confirmed": False})["error"]["code"] == "invalid_input"
    item = db.session.get(PendingRaidTrack, inbox.pending_ids[0])
    if change == "promoted":
        item.status = "promoted"
    elif change == "changed_uri":
        item.track_uri = uri(14)
    else:
        RaidPlaylistLink.query.one().raid_playlist_id = "replacement"
    db.session.commit()
    assert send("apply_preview", approval)["error"]["code"] == "review_changed"
    if change != "changed_link":
        assert send("preview_inbox_dismiss", args)["error"]["code"] == "review_changed"
    assert not JobExecution.query.count() and not inbox.factories


@pytest.mark.parametrize("resource", ["target", "collection"])
def test_busy_and_held_targets_block_preview_and_admission(inbox, owner, resource):
    _, send = owner
    args = _args(send)
    approval = _approval(send, args)
    busy = inbox.repository.enqueue(kind="shuffle", workspace_id=inbox.workspace.id, targets=[resource], payload={})
    for state, expected in (("queued", "playlist_busy"), ("needs_attention", "check_playlist")):
        db.session.get(JobExecution, busy.id).state = state
        db.session.commit()
        assert send("preview_inbox_dismiss", args)["error"]["code"] == expected
        assert send("apply_preview", approval)["error"]["code"] == expected
    assert JobExecution.query.count() == 1 and not inbox.factories


def test_destination_pages_are_scoped_distinct_and_content_free(inbox, owner):
    client, send = owner
    _, token = create(client)
    db.session.add_all(_pending(inbox.workspace.id, i, f"z{i}") for i in range(21))
    db.session.commit()
    first = send("list_inbox")["data"]
    second = send("list_inbox", {"cursor": first["next_cursor"]})["data"]
    assert len(first["items"]) == 20 and len(second["items"]) == 2 and second["next_cursor"] is None
    assert len({row["pending_ref"] for g in first["items"] + second["items"] for row in g["newest"]}) == 23
    assert call(inbox.app, token, "list_inbox", {"cursor": first["next_cursor"]})["error"]["code"] == "invalid_cursor"
    ref = first["items"][0]["inbox_ref"]
    assert send("list_inbox", {"cursor": ref})["error"]["code"] == "invalid_cursor"
    assert send("get_inbox", {"inbox_ref": first["next_cursor"]})["error"]["code"] == "not_found"
    page = send("get_inbox", {"inbox_ref": ref, "limit": 1})["data"]
    assert page["pending_count"] == 2 and page["next_cursor"]
    db.session.add(_pending(inbox.workspace.id, 23))
    db.session.commit()
    assert send("get_inbox", {"inbox_ref": ref, "cursor": page["next_cursor"]})["error"]["code"] == "invalid_cursor"
    jsonschema.validate(first, agent_read._DATA["list_inbox"])
    jsonschema.validate(page, agent_read._DATA["get_inbox"])
    _private(first, second, page)


def test_large_inbox_requires_separately_reviewed_batches(inbox, owner):
    _, send = owner
    RaidPlaylistLink.query.delete()
    db.session.add_all(_pending(inbox.workspace.id, i) for i in range(100, 299))
    db.session.commit()
    [group] = send("list_inbox")["data"]["items"]
    params = {"inbox_ref": group["inbox_ref"], "limit": 50}
    assert group["pending_count"] == 201 and len(group["newest"]) == 3
    refs = []
    while True:
        page = send("get_inbox", params)["data"]
        refs.extend(row["pending_ref"] for row in page["items"])
        if not page["next_cursor"]:
            break
        params["cursor"] = page["next_cursor"]
    assert len(set(refs)) == 201
    bulk = {"inbox_ref": group["inbox_ref"], "pending_refs": refs, "expected_revision": page["revision"]}
    assert send("preview_inbox_dismiss", bulk)["error"]["code"] == "invalid_input"
    approval = _approval(send, {**bulk, "pending_refs": refs[:200]})
    first = send("apply_preview", approval)["data"]
    assert inbox.run_dismiss(JobExecution.query.one()).journal["result"]["dismissed_count"] == 200
    remaining = _args(send)
    assert remaining["pending_refs"] == refs[200:] and remaining["expected_revision"] != bulk["expected_revision"]
    second = send("apply_preview", _approval(send, remaining))["data"]
    assert first["run_ref"] != second["run_ref"] and JobExecution.query.count() == 2
    result = inbox.run_dismiss(JobExecution.query.filter_by(state="queued").one())
    assert result.journal["result"]["dismissed_count"] == 1
    assert not send("list_inbox")["data"]["items"] and not inbox.factories


@pytest.mark.integration
def test_concurrent_confirmations_publish_one_matching_receipt(postgres_app, worker, monkeypatch):
    app = postgres_app
    _, wid, token = connect(app)
    with app.app_context():
        db.session.add(_pending(wid, 1))
        db.session.commit()

    def send(tool, args=None):
        return call(app, token, tool, args)

    approval = _approval(send, _args(send))
    real = service.apply
    barrier = Barrier(2, timeout=10)

    def simultaneous(*args, **kwargs):
        barrier.wait()
        return real(*args, **kwargs)

    monkeypatch.setattr(service, "apply", simultaneous)
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = [pool.submit(send, "apply_preview", approval) for _ in range(2)]
        first, second = [reply.result(timeout=15) for reply in replies]
    assert first == second and first["data"]["status"] == "accepted"
    with app.app_context():
        operation = JobExecution.query.one()
        assert operation.kind == "pending_dismiss" and operation.workspace_id == wid
        assert first["data"]["run_ref"] == agent_read.make_ref("run", wid, operation.id)
        assert PendingRaidTrack.query.one().status == "pending"
