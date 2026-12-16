"""Private Settings reviews authenticate independently of the connection that started them."""

import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import select

from shuffify.models.agent_grant import AgentGrant
from shuffify.models.agent_preview import AgentPreview
from shuffify.models.db import JobExecution, db
from shuffify.services import agent_grants
from shuffify.services.owner.bindings import READS
from tests.routes.test_agent_confirmed_changes import set_write
from tests.routes.test_agent_connections import create, sign_in
from tests.routes.test_agent_oauth import ORIGIN, start
from tests.routes.test_mcp_read_tools import call, rpc
from tests.routes.test_owner_settings import MAIL, connect, device, device_call

RESOLVE = "/api/owner/web/v1/continuations/resolve"


def instruction(review):
    url = urlsplit(review["web_url"])
    assert review["status"] == "owner_review_required" and review["changes_applied"] is False
    assert review["web_url"].startswith(ORIGIN + "/settings#owner-review=") and not url.query
    return url.fragment.removeprefix("owner-review=")


def resolve(owner, token, status=200, **kwargs):
    result = owner.post(RESOLVE, json={"instruction": token}, **kwargs)
    assert result.status_code == status and result.cache_control.no_store
    return result.json


def test_all_reviews_require_web_identity_and_do_not_apply_changes(db_app):
    owner, workspace, _ = connect(db_app)
    grant, token = create(owner, label="Sensitive name")
    cli = device(db_app, owner)
    cases = {
        "email recipient": {"action": "confirm"},
        "spotify setup": {},
        "spotify connect": {"intent": "repair"},
        "spotify disconnect": {},
        "account change": {"action": "close"},
        "connection list": {},
        "connection set": {"enabled": False},
        "connection create": {"label": "Sensitive name", "expires_in_days": 28},
        "connection rotate": {"grant_ref": grant["ref"], "expires_in_days": 7},
        "connection write": {"grant_ref": grant["ref"], "enabled": True},
        "connection revoke": {"grant_ref": cli["grant_ref"]},
        "connection history": {"limit": 10, "cursor": "54"},
        "connection consent": {"request_ref": parse_qs(urlsplit(start(owner)).query)["request"][0]},
    }
    operations = [op for op in READS if op.domain == "continuations"]
    assert {op.command for op in operations} == cases.keys()
    catalog = {tool["name"]: tool for tool in rpc(db_app, token, "tools/list").json["result"]["tools"]}
    before = owner.get("/api/account/status").json
    for operation in operations:
        assert catalog[operation.tool]["annotations"]["readOnlyHint"] is True
        args = cases[operation.command]
        mcp = call(db_app, token, operation.tool, args)["data"]
        terminal = device_call(db_app, cli, operation.path, args)["data"]
        assert mcp["workspace_ref"] == terminal["workspace_ref"] and mcp["action"] == terminal["action"]
        for review, source in ((mcp, "mcp"), (terminal, "cli")):
            public = json.dumps(review)
            assert all(key not in public for key in (MAIL, "Sensitive name", token, cli["access_token"]))
            decoded = resolve(owner, instruction(review))["review"]
            assert decoded["command"] == operation.command and decoded["options"] == args
            assert decoded["source"] == source
            if "grant_ref" in args:
                assert decoded["audience"] == ("cli" if operation.command == "connection revoke" else "mcp")
    assert owner.get("/api/account/status").json == before
    assert not db.session.scalar(select(JobExecution.id)) and not db.session.scalar(select(AgentPreview.digest))
    grants = db.session.scalars(select(AgentGrant).where(AgentGrant.workspace_id == workspace)).all()
    assert len(grants) == 3 and all(row.state == "active" and row.generation == 1 for row in grants)
    assert not next(row for row in grants if row.ref == grant["ref"]).write_enabled


def test_review_expiry_wrong_workspace_tamper_and_bearer_refusal(db_app, monkeypatch):
    owner, _, token = connect(db_app)
    other, _, _ = sign_in(db_app, "owner-b")
    review = call(db_app, token, "start_spotify_disconnect")["data"]
    opaque = instruction(review)
    resolve(db_app.test_client(), opaque, 401)
    resolve(owner, opaque, 401, headers={"Authorization": "Bearer " + token})
    missing = resolve(other, opaque, 404)
    assert resolve(owner, opaque[1:], 404) == missing
    assert resolve(owner, "a" * 32, 404) == missing
    assert resolve(owner, opaque, 403, headers={"Origin": "https://other.example"})
    assert resolve(owner, opaque)["review"]["command"] == "spotify disconnect"
    now = agent_grants.utcnow()
    monkeypatch.setattr(agent_grants, "utcnow", lambda: now + timedelta(minutes=10))
    assert resolve(owner, opaque, 404) == missing


def test_source_and_target_permission_changes_invalidate_request(db_app):
    owner, _, token = connect(db_app)
    own = call(db_app, token, "get_account_status")["data"]["connection"]
    target, _ = create(owner)
    foreign, _, _ = sign_in(db_app, "owner-b")
    other, _ = create(foreign)

    def review(ref):
        return instruction(call(db_app, token, "manage_connection_write", {"grant_ref": ref, "enabled": True})["data"])

    missing = review("x" * 22)
    outside = review(other["ref"])
    signed = review(target["ref"])
    assert len(missing) == len(outside) == len(signed)
    assert resolve(owner, missing, 404) == resolve(owner, outside, 404)
    assert resolve(owner, signed)["review"]["options"]["grant_ref"] == target["ref"]
    set_write(owner, target["ref"], True)
    resolve(owner, signed, 404)
    signed = review(target["ref"])
    set_write(owner, own["grant_ref"], False)
    resolve(owner, signed, 404)
    signed = review(target["ref"])
    assert owner.post("/api/agent-connections/disable", json={}).status_code == 200
    resolve(owner, signed, 404)


def test_private_inputs_and_implicit_changes_are_rejected(db_app):
    owner, _, token = connect(db_app)
    for tool, args in (
        ("manage_email_recipient", {"action": "replace", "address": MAIL}),
        ("manage_email_recipient", {"action": "confirm", "token": "private"}),
        ("start_account_change", {"action": "close", "confirmed": True}),
        ("start_spotify_setup", {"url": "https://example.invalid"}),
        ("manage_connection_access", {"enabled": 1}),
        ("manage_connection_create", {"expires_in_days": 0}),
        ("manage_connection_create", {"label": "  "}),
        ("manage_connection_consent", {"request_ref": "bad"}),
        ("manage_connection_history", {"cursor": "1.5"}),
    ):
        result = call(db_app, token, tool, args)
        assert result["error"]["code"] == ("invalid_cursor" if "cursor" in args else "invalid_input")
    request = call(db_app, token, "manage_connection_consent", {"request_ref": "o" * 22})["data"]
    resolve(owner, instruction(request), 404)
    label = "🌱" * 40
    issued = call(db_app, token, "manage_connection_create", {"label": label})["data"]
    assert resolve(owner, instruction(issued))["review"]["options"]["label"] == label
    db_app.config["PUBLIC_ORIGIN"] = ""
    assert call(db_app, token, "manage_connections")["error"]["code"] == "unavailable"


def test_changes_that_end_access_use_private_status_and_restore_needs_no_old_link(db_app):
    owner, _, token = connect(db_app)
    cli = device(db_app, owner)
    ref = call(db_app, token, "get_account_status")["data"]["connection"]["grant_ref"]
    for action in ("close", "restore"):
        args = {"action": action}
        for reply in (
            call(db_app, token, "start_account_change", args),
            device_call(db_app, cli, "/account/change", args),
        ):
            review = reply["data"]
            assert review["check_status_with"] == "owner_only" and review["changes_applied"] is False
            if action == "restore":
                assert review["web_url"] == ORIGIN + "/settings" and review["expires_at"] is None
            else:
                assert resolve(owner, instruction(review))["review"]["options"] == args
    for name in ("manage_connection_revoke", "manage_connection_rotate"):
        result = call(db_app, token, name, {"grant_ref": ref})["data"]
        assert result["check_status_with"] == "owner_only"
    assert call(db_app, token, "manage_connection_write", {
        "grant_ref": ref, "enabled": False,
    })["data"]["check_status_with"] == "get_account_status"
    assert device_call(db_app, cli, "/connection/revoke", {
        "grant_ref": cli["grant_ref"],
    })["data"]["check_status_with"] == "owner_only"
    assert owner.get("/api/account/status").json["state"] == "active"
