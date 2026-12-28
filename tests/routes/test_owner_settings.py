"""Owner settings share the web services. Agent-safe responses never show a recipient or private JSON."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import pytest

from raccoon.models.activity_email import ActivityEmailPreference
from raccoon.models.agent_preview import AgentPreview
from raccoon.models.db import WorkspaceSettings, db
from raccoon.services import activity_deliveries, agent_read, agent_writes
from raccoon.services.owner import settings
from raccoon.services.user_settings_service import UserSettingsService
from tests.routes.test_activity_email import choose
from tests.routes.test_agent_confirmed_changes import set_write
from tests.routes.test_agent_connections import create, sign_in
from tests.routes.test_agent_oauth import ORIGIN
from tests.routes.test_cli_oauth import SESSIONS, issue
from tests.routes.test_mcp_read_tools import call, rpc
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_activity_deliveries import record, rows

MAIL = "hidden-person@example.test"
PARTIAL = "routine_partial"


def connect(app):
    app.config["PUBLIC_ORIGIN"] = ORIGIN
    owner, workspace, _ = sign_in(app, email=MAIL, email_verified=True, activity_email_claim_current=True)
    grant, token = create(owner)
    set_write(owner, grant["ref"], True)
    return owner, workspace, token


def reviewed(app, token, tool, data):
    response = call(app, token, tool, data)
    assert response["ok"], response
    preview = response["data"]
    assert preview["status"] == "preview" and preview["requires_confirmation"]
    return {"preview_ref": preview["preview_ref"], "confirmed": True}


def device_call(app, cli, path, args):
    response = app.test_client().post("/api/owner/v1" + path, json=args,
                                      headers={"Authorization": f"Bearer {cli['access_token']}"})
    assert response.cache_control.no_store
    return response.json


def device(app, owner):
    cli = issue(app, owner)
    permission = f"{SESSIONS}/grants/{cli['grant_ref']}/write-access"
    assert owner.post(permission, json={"write_enabled": True}).status_code == 200
    return cli


@pytest.mark.parametrize("fixture", ["db_app", pytest.param("postgres_app", marks=pytest.mark.integration)])
def test_review_preserves_omissions_and_receipt_for_cli_and_mcp(request, fixture):
    app = request.getfixturevalue(fixture)
    owner, workspace, token = connect(app)
    cli = device(app, owner)
    with app.app_context():
        UserSettingsService.update(workspace, default_algorithm="NewestFirstShuffle",
                                   default_algorithm_params={"jitter": 1}, max_snapshots_per_playlist=12,
                                   extra={"internal": "never-visible"}, theme="light")
    before = call(app, token, "get_settings")["data"]
    assert device_call(app, cli, "/settings/get", {})["data"] == before
    assert "never-visible" not in json.dumps(before)
    assert before["default_algorithm_params"] == {"jitter": 1}
    assert before["default_algorithm"] == "NewestFirstShuffle" and before["auto_snapshot_enabled"]
    change = {"default_algorithm": "", "auto_snapshot_enabled": False, "expected_revision": before["revision"]}
    approval = reviewed(app, token, "preview_settings", change)
    cli_preview = device_call(app, cli, "/settings/preview", change)["data"]
    assert cli_preview["changes"] == {"default_algorithm": None, "auto_snapshot_enabled": False}
    assert call(app, token, "get_settings")["data"] == before
    assert device_call(app, cli, "/previews/apply", approval)["error"]["code"] == "not_found"
    assert call(app, token, "apply_preview", {**approval, "confirmed": False})["error"]["code"] == "invalid_input"
    result = call(app, token, "apply_preview", approval)["data"]
    assert result["status"] == "applied" and result["revision"] != before["revision"]
    assert call(app, token, "apply_preview", approval)["data"] == result
    assert device_call(app, cli, "/previews/apply", {
        "preview_ref": cli_preview["preview_ref"], "confirmed": True,
    })["error"]["code"] == "review_changed"
    after = device_call(app, cli, "/settings/get", {})["data"]
    assert after["revision"] == result["revision"] and not after["auto_snapshot_enabled"]
    assert after["default_algorithm"] is None and after["max_snapshots_per_playlist"] == 12
    assert "dashboard_show_recent_activity" not in after
    with app.app_context():
        row = WorkspaceSettings.query.filter_by(workspace_id=workspace).one()
        assert row.extra == {"internal": "never-visible"} and row.theme == "light"
        assert row.default_algorithm_params == {"jitter": 1}


def test_minimal_read_never_creates_a_row_and_invalid_settings_never_create_a_review(db_app):
    owner, workspace, token = connect(db_app)
    _, read_only = create(owner)
    tools = rpc(db_app, read_only, "tools/list").json["result"]["tools"]
    names = {item["name"] for item in tools}
    assert {"get_settings", "get_activity_email"} <= names
    assert not {"preview_settings", "preview_activity_email"} & names
    values = call(db_app, read_only, "get_settings")["data"]
    assert values["max_snapshots_per_playlist"] == 10
    for invalid in ({}, {"max_snapshots_per_playlist": 0}, {"max_snapshots_per_playlist": 51},
                    {"max_snapshots_per_playlist": True}, {"max_snapshots_per_playlist": "12"},
                    {"auto_snapshot_enabled": "false"}, {"dashboard_show_recent_activity": True},
                    {"extra": {}}, {"default_algorithm": "MadeUpShuffle"}, {"workspace_id": workspace}):
        result = call(db_app, token, "preview_settings", {"expected_revision": values["revision"], **invalid})
        assert result["error"]["code"] == "invalid_input"
    no_op = call(db_app, token, "preview_settings", {
        "expected_revision": values["revision"], "max_snapshots_per_playlist": 10,
    })
    assert no_op["data"]["status"] == "no_changes" and "preview_ref" not in no_op["data"]
    assert not AgentPreview.query.count() and not WorkspaceSettings.query.count()


def test_receipt_failure_rolls_back_preferences_and_allows_reconciliation(db_app, monkeypatch):
    _, workspace, token = connect(db_app)
    data = call(db_app, token, "get_settings")["data"]
    approval = reviewed(db_app, token, "preview_settings", {
        "expected_revision": data["revision"], "max_snapshots_per_playlist": 50,
    })

    def expire(*args):
        raise agent_read.ToolError("review_expired")

    with monkeypatch.context() as changes:
        changes.setattr(agent_writes, "_finish", expire)
        assert call(db_app, token, "apply_preview", approval)["error"]["code"] == "review_expired"
    assert not WorkspaceSettings.query.filter_by(workspace_id=workspace).count()
    assert call(db_app, token, "apply_preview", approval)["data"]["status"] == "applied"
    assert WorkspaceSettings.query.filter_by(workspace_id=workspace).one().max_snapshots_per_playlist == 50


def test_an_agent_reads_and_changes_email_choices_beside_a_saved_one_that_nothing_records(db_app):
    db_app.config["EMAIL_TRANSPORT"] = [].append
    owner, workspace, token = connect(db_app)
    assert choose(owner, workspace, "preference", type="settings_change", enabled=True).status_code == 200
    before = call(db_app, token, "get_activity_email")["data"]
    assert before["delivery"] == "off"
    assert "settings_change" not in {option["value"] for option in before["types"]}
    change = {"enabled": False, "expected_revision": before["revision"]}
    assert call(db_app, token, "preview_activity_email", {**change, "type": "settings_change"})[
        "error"]["code"] == "invalid_input"
    assert call(db_app, token, "preview_activity_email", {**change, "type": PARTIAL})["data"]["status"] == "no_changes"


@pytest.mark.parametrize("fixture", ["db_app", pytest.param("postgres_app", marks=pytest.mark.integration)])
def test_activity_preference_is_prospective_and_web_changes_invalidate_confirmation(request, fixture):
    app = request.getfixturevalue(fixture)
    sent = []
    app.config["EMAIL_TRANSPORT"] = sent.append
    owner, workspace, token = connect(app)
    cli = device(app, owner)
    before = call(app, token, "get_activity_email")["data"]
    assert before["delivery"] == "off" and before["web_url"] == ORIGIN + "/settings"
    web = owner.get("/api/activity/email").json
    command = device_call(app, cli, "/email/get", {})["data"]
    assert command == before
    assert command["types"] == web["types"]
    assert command["manual_routine_failures"] == web["manual_routine_failures"] == "activity_only"
    assert command["scheduled_routine_alerts"] == web["scheduled_routine_alerts"] == "per_type"
    assert all(option["value"] != "manual_routine_failures" for option in command["types"])
    assert MAIL not in json.dumps(before)
    data = {"type": PARTIAL, "enabled": True, "expected_revision": before["revision"]}
    preview = device_call(app, cli, "/email/preview", data)["data"]
    assert not preview["cancel_queued"] and preview["future_events_only"]
    change = {"preview_ref": preview["preview_ref"], "confirmed": True}
    result = device_call(app, cli, "/previews/apply", change)["data"]
    assert result["status"] == "applied" and result["delivery"] == "enabled"
    assert device_call(app, cli, "/previews/apply", change)["data"] == result
    after = call(app, token, "get_activity_email")["data"]
    assert after["revision"] == result["revision"] and after["delivery"] == "enabled"
    assert [option["value"] for option in after["types"] if option["enabled"]] == [PARTIAL]
    approval = reviewed(app, token, "preview_activity_email", {
        "type": PARTIAL, "enabled": False, "expected_revision": after["revision"],
    })
    for enabled in [False, True]:
        assert choose(owner, workspace, "preference", type=PARTIAL, enabled=enabled).status_code == 200
    assert call(app, token, "apply_preview", approval)["error"]["code"] == "review_changed"
    with app.app_context():
        current = db.session.get(ActivityEmailPreference, (workspace, PARTIAL))
        assert current.enabled and current.version == 3
    assert sent == []


def test_address_and_verification_remain_web_only_and_invalidate_review(db_app):
    db_app.config["EMAIL_TRANSPORT"] = lambda message: pytest.fail("No email should be sent here")
    owner, workspace, token = connect(db_app)
    before = call(db_app, token, "get_activity_email")["data"]
    args = {"type": PARTIAL, "enabled": True, "expected_revision": before["revision"]}
    approval = reviewed(db_app, token, "preview_activity_email", args)
    pending = "do-not-send@example.test"
    assert choose(owner, workspace, "replace", address=pending).status_code == 200
    changed = call(db_app, token, "get_activity_email")["data"]
    assert changed["next_action"] == "verify_in_settings" and changed["delivery"] == "verification_pending"
    assert not any(address in json.dumps(changed) for address in [MAIL, pending])
    assert call(db_app, token, "apply_preview", approval)["error"]["code"] == "review_changed"
    for invalid in ({"address": pending}, {"action": "use_sign_in"}, {"token": "x" * 43},
                    {"enabled": 1}, {"type": "unknown"}):
        reply = call(db_app, token, "preview_activity_email", {**args, **invalid})
        assert reply["error"]["code"] == "invalid_input"
        assert pending not in json.dumps(reply)
    assert not ActivityEmailPreference.query.count()


def test_turning_off_an_activity_type_cancels_queued_mail_only_after_confirmation(db_app):
    db_app.config["EMAIL_TRANSPORT"] = lambda message: pytest.fail("No email should be sent here")
    owner, workspace, token = connect(db_app)
    assert choose(owner, workspace, "preference", type="shuffle", enabled=True).status_code == 200
    record(workspace)
    assert activity_deliveries.reconcile_activity_email() == 1
    current = call(db_app, token, "get_activity_email")["data"]
    approval = reviewed(db_app, token, "preview_activity_email", {
        "expected_revision": current["revision"], "type": "shuffle", "enabled": False,
    })
    assert rows()[0].state == "pending"
    receipt = call(db_app, token, "apply_preview", approval)["data"]
    assert receipt["delivery"] == "off"
    assert rows()[0].state == "canceled"
    assert call(db_app, token, "apply_preview", approval)["data"] == receipt


@pytest.mark.integration
def test_competing_confirmations_receive_one_preference_receipt(postgres_app, monkeypatch):
    app = postgres_app
    _, workspace, token = connect(app)
    revision = call(app, token, "get_settings")["data"]["revision"]
    approval = reviewed(app, token, "preview_settings", {
        "expected_revision": revision, "auto_snapshot_enabled": False,
    })
    apply = settings.apply
    both = Barrier(2, timeout=10)

    def synchronize(*args, **kwargs):
        both.wait()
        return apply(*args, **kwargs)

    monkeypatch.setattr(settings, "apply", synchronize)
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = [pool.submit(call, app, token, "apply_preview", approval) for _ in range(2)]
        first, second = [reply.result(timeout=15) for reply in replies]
    assert first == second and first["data"]["status"] == "applied"
    with app.app_context():
        assert WorkspaceSettings.query.filter_by(workspace_id=workspace).one().auto_snapshot_enabled is False
        assert AgentPreview.query.one().receipt == first["data"]


def test_stored_preferences_are_typed_and_cannot_change_activity_delivery(db_app):
    owner, workspace, token = connect(db_app)
    cli = device(db_app, owner)
    before = call(db_app, token, "get_settings")["data"]
    delivery = call(db_app, token, "get_activity_email")["data"]
    patch = {
        "expected_revision": before["revision"], "theme": "dark", "notifications_enabled": True,
        "default_algorithm": "BasicShuffle", "default_algorithm_params": {"keep_first": 2},
    }
    mcp = call(db_app, token, "preview_settings", patch)["data"]
    terminal = device_call(db_app, cli, "/settings/preview", patch)["data"]
    assert mcp["changes"] == terminal["changes"] == {k: v for k, v in patch.items() if k != "expected_revision"}
    assert mcp["saved_only"] == ["notifications_enabled", "theme"] and mcp["changes_activity_email"] is False
    result = device_call(db_app, cli, "/previews/apply", {"preview_ref": terminal["preview_ref"], "confirmed": True})
    assert result["data"]["status"] == "applied"
    assert call(db_app, token, "get_activity_email")["data"] == delivery
    saved = UserSettingsService.get_default_shuffle_settings(workspace)
    assert saved == {"algorithm": "BasicShuffle", "params": {"keep_first": 2}}
    now = call(db_app, token, "get_settings")["data"]
    assert now["theme"] == "dark" and now["notifications_enabled"] is True
    assert now["default_algorithm_params"] == saved["params"]
    clear = reviewed(db_app, token, "preview_settings", {
        "expected_revision": now["revision"], "notifications_enabled": False, "default_algorithm_params": {},
    })
    applied = call(db_app, token, "apply_preview", clear)["data"]
    assert applied["changes"] == {"notifications_enabled": False, "default_algorithm_params": {}}
    assert UserSettingsService.get_default_shuffle_settings(workspace)["params"] == {}
    assert call(db_app, token, "get_activity_email")["data"] == delivery


def test_option_replacement_clears_unknown_values_only_on_explicit_request(db_app):
    _, workspace, token = connect(db_app)
    UserSettingsService.update(workspace, default_algorithm="BasicShuffle", default_algorithm_params={
        "custom": "never-emit-this-private-value",
    })
    settings = call(db_app, token, "get_settings")["data"]
    assert settings["default_algorithm_params"] == {}
    expected = {"expected_revision": settings["revision"]}
    for invalid in (
        {"notifications_enabled": 0}, {"theme": "arbitrary"}, {"default_algorithm_params": None},
        {"default_algorithm_params": {"keep_first": False}}, {"default_algorithm_params": {"keep_first": -1}},
        {"default_algorithm_params": {"jitter": 3}}, {"default_algorithm_params": {"custom": "secret"}},
        {"default_algorithm": None, "default_algorithm_params": {"keep_first": 1}},
    ):
        assert call(db_app, token, "preview_settings", {**expected, **invalid})["error"]["code"] == "invalid_input"
    review = call(db_app, token, "preview_settings", {**expected, "default_algorithm_params": {}})["data"]
    assert "never-emit-this-private-value" not in json.dumps([settings, review])
    assert review["replaces_saved_options"] and review["changes"] == {"default_algorithm_params": {}}
    approval = {"preview_ref": review["preview_ref"], "confirmed": True}
    assert call(db_app, token, "apply_preview", approval)["data"]["status"] == "applied"
    assert UserSettingsService.get_or_create(workspace).default_algorithm_params == {}


def test_destination_defaults_are_reviewed_without_exposing_retired_values(db_app):
    owner, workspace, token = connect(db_app)
    cli = device(db_app, owner)
    stored = {"keep_first": 2, "jitter": 7, "retired": "never-share-legacy-data"}
    UserSettingsService.update(workspace, default_algorithm="BasicShuffle", default_algorithm_params=stored)
    before = call(db_app, token, "get_settings")["data"]
    assert before["default_algorithm_params"] == {"keep_first": 2}
    args = {"expected_revision": before["revision"], "default_algorithm": "NewestFirstShuffle"}
    for preview in (
        call(db_app, token, "preview_settings", args)["data"],
        device_call(db_app, cli, "/settings/preview", args)["data"],
    ):
        assert preview["effective_algorithm_params"]["jitter"] == 7
        assert preview["changes"] == {"default_algorithm": "NewestFirstShuffle"}
        assert preview["replaces_saved_options"] is False and "never-share-legacy-data" not in json.dumps(preview)
    confirmation = {"preview_ref": preview["preview_ref"], "confirmed": True}
    assert device_call(db_app, cli, "/previews/apply", confirmation)["data"]["status"] == "applied"
    effective = UserSettingsService.get_default_shuffle_settings(workspace)["params"]
    assert effective == preview["effective_algorithm_params"]
    assert UserSettingsService.get_or_create(workspace).default_algorithm_params == stored


def test_web_patch_rejects_revision_stale_after_owner_client_and_invalidates_pending_review(db_app):
    owner, workspace, token = connect(db_app)
    with patch("raccoon.routes.require_auth", autospec=True, return_value=object()):
        browser = owner.get("/api/settings").json
        assert browser["revision"] == call(db_app, token, "get_settings")["data"]["revision"]
        args = {"expected_revision": browser["revision"], "auto_snapshot_enabled": False}
        approval = reviewed(db_app, token, "preview_settings", args)
        saved = call(db_app, token, "apply_preview", approval)["data"]
        stale = owner.post("/api/settings", json={**args, "theme": "dark", "auto_snapshot_enabled": True})
        assert stale.status_code == 409
        assert UserSettingsService.get_or_create(workspace).auto_snapshot_enabled is False
        pending = reviewed(db_app, token, "preview_settings", {
            "expected_revision": saved["revision"], "max_snapshots_per_playlist": 14,
        })
        current = owner.post("/api/settings", json={"expected_revision": saved["revision"], "theme": "dark"})
        assert current.status_code == 200 and current.json["revision"] != browser["revision"]
        assert current.json["settings"]["theme"] == "dark"
        assert current.json["settings"]["auto_snapshot_enabled"] is False
        assert current.json["revision"] == call(db_app, token, "get_settings")["data"]["revision"]
        assert call(db_app, token, "apply_preview", pending)["error"]["code"] == "review_changed"
        for invalid in (None, "", 42):
            assert owner.post("/api/settings", json={"expected_revision": invalid, "theme": "light"}).status_code == 400
        assert owner.post("/api/settings", json={"theme": "light"}).status_code == 200
