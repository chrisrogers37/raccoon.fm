"""Read-only picker and live inspection against retained outcomes, with no provider transport."""

from shuffify.models.db import JobExecution, db
from shuffify.services import agent_read
from tests.routes.test_cli_oauth import issue
from tests.routes.test_mcp_playlist_targets import URL, connected, provider
from tests.routes.test_mcp_playlist_targets import api as api
from tests.routes.test_mcp_read_tools import add_run, call
from tests.routes.test_owner_library import app as app
from tests.routes.test_owner_settings import device_call
from tests.routes.test_owner_snapshots import CURRENT, DESIRED, private
from tests.routes.test_owner_snapshots import connected as world


def test_visible_picker_shares_filters_rechecks_access_and_separates_cursors(app, api):
    owner, _, token, _ = connected(app)
    cli = issue(app, owner)
    with provider(api):
        all_rows = call(app, token, "list_playlists", {"refresh": True})["data"]["items"]
        assert any(item["blocked_reason"] == "owner_required" for item in all_rows)
        assert not any(item["preferences"]["hidden"] for item in all_rows)
        selected = call(app, token, "list_playlists", {"access": "owned"})["data"]["items"]
        assert selected and len(selected) < len(all_rows) and all(item["owned"] for item in selected)
        terminal = device_call(app, cli, "/playlists/list", {"access": "owned"})["data"]["items"]
        assert len(terminal) == len(selected)
        for row, other in zip(selected, terminal, strict=True):
            assert row.pop("playlist_ref") != other.pop("playlist_ref")
            assert row == other
        first = call(app, token, "list_playlists", {"limit": 1})["data"]
        args = {"cursor": first["next_cursor"]}
        assert call(app, token, "list_playlists", args)["data"]["items"]
        assert call(app, token, "list_library", args)["error"]["code"] == "invalid_cursor"
        assert call(app, token, "list_playlists", {**args, "access": "owned"})["error"]["code"] == "invalid_cursor"
        restricted = next(item["playlist_ref"] for item in all_rows if not item["owned"])
        assert call(app, token, "inspect_playlist", {"playlist_ref": restricted})["error"]["code"] == "not_found"
    assert not api.writes


def retained(workspace, kind, resource):
    identifier = add_run(workspace, kind=kind, state="needs_attention", journal={
        "result": {"operation": {"resources": [{"resource": "target", **resource}]}},
    })
    row = db.session.get(JobExecution, identifier)
    row.targets = ["target"]
    db.session.commit()
    return agent_read.make_ref("run", workspace, identifier)


def test_exact_order_inspection_is_independent_of_the_retained_run(db_app):
    with world(db_app) as (owner, workspace, token, fixture, ref):
        cli = issue(db_app, owner)
        selected = device_call(db_app, cli, "/playlists/resolve", {"url": URL})["data"]["playlist_ref"]
        args = {"playlist_ref": ref}
        fresh = call(db_app, token, "inspect_playlist", args)["data"]
        assert fresh["inspection_only"] and fresh["comparison"] == "intent_unavailable"
        assert fresh["run"] is None and fresh["track_count"] == len(CURRENT)
        unrelated = agent_read.make_ref("run", workspace, add_run(workspace))
        wrong = call(db_app, token, "inspect_playlist", {**args, "run_ref": unrelated})
        assert wrong["error"]["code"] == "not_found"
        run = retained(workspace, "shuffle", {"desired_track_uris": DESIRED})
        args["run_ref"] = run
        mismatch = call(db_app, token, "inspect_playlist", args)["data"]
        assert mismatch["comparison"] == "mismatch"
        fixture.playlists["target"]["track_uris"] = DESIRED
        cli_args = {"playlist_ref": selected, "run_ref": run}
        checked = device_call(db_app, cli, "/playlists/inspect", cli_args)["data"]
        assert checked["comparison"] == "match"
        assert mismatch["run"] == checked["run"] and checked["run"]["state"] == "needs_attention"
        assert checked["run"]["effect"] == "unknown"
        assert not fixture.writes
        private(checked)


def test_visibility_uses_metadata_even_if_order_is_unsupported(db_app):
    with world(db_app) as (_, workspace, token, fixture, ref):
        current = fixture.playlists["target"]
        current["track_uris"] = ["unsupported"]
        run = retained(workspace, "visibility", {"desired_metadata": {"public": False}})
        for public, state in ((True, "mismatch"), (False, "match")):
            current["metadata"]["public"] = public
            checked = call(db_app, token, "inspect_playlist", {"playlist_ref": ref, "run_ref": run})["data"]
            assert checked["kind"] == "visibility" and checked["comparison"] == state
            assert checked["public"] is public and checked["track_count"] is None
            assert checked["run"]["state"] == "needs_attention"
        assert not fixture.writes


def test_workshop_inspection_requires_single_verified_saved_order(db_app):
    with world(db_app) as (_, workspace, token, fixture, ref):
        saved = {"success": True, "target_status": "saved", "saved_track_uris": DESIRED, "current_track_uris": DESIRED}

        def inspect(result, *, targets=None, kind="workshop_commit", state="succeeded"):
            identifier = add_run(workspace, kind=kind, state=state, journal={"result": result})
            row = db.session.get(JobExecution, identifier)
            row.targets = targets or ["target"]
            db.session.commit()
            run = agent_read.make_ref("run", workspace, identifier)
            observed = call(db_app, token, "inspect_playlist", {"playlist_ref": ref, "run_ref": run})["data"]
            private(observed)
            return observed["comparison"]

        assert inspect(saved) == "mismatch"
        fixture.playlists["target"]["track_uris"] = DESIRED
        assert inspect({**saved, "target_status": "already_applied"}) == "match"
        assert inspect(saved, targets=["target", "other"]) == "intent_unavailable"
        assert inspect(saved, kind="shuffle") == "intent_unavailable"
        assert inspect(saved, state="failed") == "intent_unavailable"
        assert inspect({**saved, "current_track_uris": CURRENT}) == "intent_unavailable"
        for malformed in (None, "bad", [1], [""]):
            bad = {**saved, "saved_track_uris": malformed, "current_track_uris": malformed}
            assert inspect(bad) == "intent_unavailable"
        assert not fixture.writes
