"""Recovery covers authorized editors and metadata without exporting private provider text."""

from copy import deepcopy
from urllib.parse import urlsplit

import pytest

from shuffify.models.db import JobExecution, db
from shuffify.services import agent_grants, agent_playlist_targets, agent_read
from shuffify.services.owner import library
from shuffify.spotify.exceptions import SpotifyForbiddenError
from tests.routes.test_mcp_playlist_targets import provider
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_mcp_writes import worker as worker
from tests.routes.test_owner_recovery import held
from tests.routes.test_owner_settings import reviewed
from tests.routes.test_owner_snapshots import DESCRIPTION, PLAYLIST, connected, private
from tests.services.operations.test_queued_direct_services import api_for


def metadata_hold(workspace, world, **details):
    world.playlists["target"]["metadata"].update(name=PLAYLIST, description=DESCRIPTION)
    journal = world.journal()
    journal.begin_step("original")
    journal.freeze_details("target", **details)
    journal.resume()
    journal._attention("external_edit")
    parent = JobExecution(
        workspace_id=workspace, kind="visibility", targets=["target"], state="needs_attention",
        status="failed", journal=deepcopy(journal.doc),
    )
    db.session.add(parent)
    db.session.commit()
    world.writes.clear()
    return {"run_ref": agent_read.make_ref("run", workspace, parent.id)}


def test_visibility_keep_requires_current_metadata_and_keeps_restoration_available(db_app, worker):
    with connected(db_app) as (_, workspace, token, world, ref):
        parent = metadata_hold(workspace, world, public=True)
        args = {"playlist_ref": ref}
        result = call(db_app, token, "get_playlist_hold", args)
        assert result["ok"], result
        hold = result["data"]
        private(hold)
        assert hold["metadata_fields"] == ["public"] and hold["current_public"] is True and hold["revision"]
        assert not hold["order_only"] and not hold["requires_owner_review"]
        review = reviewed(db_app, token, "preview_hold_keep", {**args, "expected_revision": hold["revision"]})
        world.playlists["target"]["metadata"]["public"] = False
        assert call(db_app, token, "apply_preview", review)["error"]["code"] == "review_changed"
        new = call(db_app, token, "get_playlist_hold", args)["data"]
        assert new["held"] and new["current_public"] is False and new["revision"] != hold["revision"]
        review = reviewed(db_app, token, "preview_hold_keep", {**args, "expected_revision": new["revision"]})
        assert call(db_app, token, "apply_preview", review)["data"]["released_holds"] == 1
        assert not call(db_app, token, "get_playlist_hold", args)["data"]["held"]
        fresh = call(db_app, token, "preview_operation_restore", parent)
        assert fresh["ok"] and fresh["data"]["resources"][0]["desired_public"] is False
        assert not world.writes


def test_private_text_handoff_is_an_exact_expiring_navigation_only(db_app, worker, monkeypatch):
    with connected(db_app) as (browser, workspace, token, world, ref):
        parent = metadata_hold(workspace, world, name="New name")
        args = {"playlist_ref": ref}
        view = call(db_app, token, "get_playlist_hold", args)["data"]
        assert view["requires_owner_review"] and view["metadata_fields"] == ["name"]
        link = call(db_app, token, "preview_hold_keep", {**args, "expected_revision": view["revision"]})["data"]
        restore = call(db_app, token, "preview_operation_restore", parent)["data"]
        for review in (link, restore):
            private(review)
            assert review["status"] == "owner_review_required" and "preview_ref" not in review
            assert "target" not in review["web_url"]
        assert urlsplit(restore["web_url"]).path == agent_read.run_path(parent["run_ref"])
        handoff = urlsplit(link["web_url"])
        assert handoff.path == "/workshop" and handoff.fragment.startswith("hold=")
        ticket = handoff.fragment.split("=")[1]
        path = "/api/operations/hold-review"
        response = browser.post(path, json={"ticket": ticket})
        assert response.status_code == 200 and response.json["playlist_id"] == "target"
        assert browser.post(path, json={"ticket": ticket + "x"}).status_code == 404
        assert db_app.test_client().post(path, json={"ticket": ticket}).status_code in (401, 403)
        with monkeypatch.context() as local:
            local.setattr("shuffify.services.owner.holds.time", type("Clock", (), {"time": lambda: 10**11}))
            assert browser.post(path, json={"ticket": ticket}).status_code == 404
        assert call(db_app, token, "get_playlist_hold", args)["data"] == view
        assert JobExecution.query.count() == 1 and not world.writes


def test_collaborator_reference_requires_membership_for_each_decision(db_app):
    with connected(db_app) as (_, workspace, token, world, _):
        held(workspace, world)
        api = api_for(world)
        world.playlists["target"]["metadata"].update(owner={"id": "someone-else"}, collaborative=True)
        context = agent_grants.authenticate(db.session, f"Bearer {token}")
        _, _, binding = agent_playlist_targets.current_binding(context)
        ref = agent_playlist_targets.seal_reference(context, binding, "target", role=library._COLLABORATION)
        db.session.commit()
        allowed = True

        def proof(target, fields, limit):
            assert target == "target" and fields == "total" and limit == 1
            if not allowed:
                raise SpotifyForbiddenError("Removed")
            return {"total": 2}

        api.get_playlist_items_raw = proof
        with provider(api):
            args = {"playlist_ref": ref}
            hold = call(db_app, token, "get_playlist_hold", args)["data"]
            assert hold["access"] == "collaborator" and hold["held"]
            review = reviewed(db_app, token, "preview_hold_keep", {**args, "expected_revision": hold["revision"]})
            allowed = False
            assert call(db_app, token, "apply_preview", review)["error"]["code"] == "not_found"
            allowed = True
            assert call(db_app, token, "get_playlist_hold", args)["data"] == hold
            assert call(db_app, token, "apply_preview", review)["data"]["released_holds"] == 1
        assert not world.writes


@pytest.mark.parametrize("limit", [1000, 32768])
def test_large_scope_reviews_include_every_guard_or_require_private_review(db_app, worker, monkeypatch, limit):
    with connected(db_app) as (_, workspace, token, world, _):
        target = held(workspace, world)
        parent = JobExecution.query.one()
        guards = [f"guard{i}" for i in range(21)]
        for key in guards:
            world.playlists[key] = deepcopy(world.playlists["target"])
        parent.targets = ["target", *guards]
        db.session.commit()
        monkeypatch.setattr(agent_read, "MAX_RESPONSE_BYTES", limit)
        review = call(db_app, token, "preview_operation_restore", target)
        assert review["ok"], review
        data = review["data"]
        private(data)
        if limit == 1000:
            assert data["status"] == "owner_review_required" and "preview_ref" not in data
            assert data["resource_count"] == 22 and data["write_count"] == 1
        else:
            assert len(data["resources"]) == 22
            assert len([r for r in data["resources"] if r["role"] == "guard" and r["current_count"] == 2]) == 21
            world.playlists["guard19"]["snapshot_id"] = "edited"
            decision = {"preview_ref": data["preview_ref"], "confirmed": True}
            assert call(db_app, token, "apply_preview", decision)["error"]["code"] == "review_changed"
        assert not world.writes and JobExecution.query.count() == 1


@pytest.mark.parametrize("plans", [None, [], [{"resource": "target", "kind": "future_write"}]])
def test_missing_or_unknown_plan_can_only_open_a_private_review(db_app, plans):
    with connected(db_app) as (browser, workspace, token, world, ref):
        held(workspace, world)
        parent = JobExecution.query.one()
        parent.journal = {**parent.journal, "plans": plans}
        db.session.commit()
        args = {"playlist_ref": ref}
        view = call(db_app, token, "get_playlist_hold", args)["data"]
        assert view["held"] and view["requires_owner_review"] and view["revision"]
        handoff = call(db_app, token, "preview_hold_keep", {**args, "expected_revision": view["revision"]})["data"]
        assert handoff["status"] == "owner_review_required" and handoff["reason"] == "unknown_scope"
        assert "preview_ref" not in handoff
        path = urlsplit(handoff["web_url"])
        assert path.path == "/workshop"
        reply = browser.post("/api/operations/hold-review", json={"ticket": path.fragment.split("=")[1]})
        assert reply.json["playlist_id"] == "target"
        assert call(db_app, token, "get_playlist_hold", args)["data"] == view and not world.writes
