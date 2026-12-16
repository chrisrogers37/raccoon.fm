import base64
import hashlib
import http.client
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from unittest.mock import Mock
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from raccoon_cli import client, main, oauth, profiles
from raccoon_cli.client import Problem

IDENTITY = {"workspace_ref": "W" * 32, "grant_ref": "G" * 22}
TOKEN = {
    **IDENTITY,
    "access_token": "sfc1_" + "A" * 43,
    "refresh_token": "sfr1_" + "R" * 43,
    "expires_in": 900,
    "token_type": "Bearer",
    "scope": "workspace:read",
}
NEXT = {**TOKEN, "access_token": "sfc1_" + "B" * 43, "refresh_token": "sfr1_" + "S" * 43}


@pytest.fixture
def store(monkeypatch):
    db = {}
    keyring = Mock()
    keyring.get_password.side_effect = lambda service, key: db.get((service, key))
    keyring.set_password.side_effect = lambda service, key, value: db.__setitem__((service, key), value)
    keyring.delete_password.side_effect = lambda service, key: db.pop((service, key))
    monkeypatch.setattr(profiles, "_keyring", lambda: keyring)
    monkeypatch.setattr(oauth, "login", Mock(return_value=TOKEN))
    return db


def test_loopback_pkce_wrong_state_is_ignored(monkeypatch, capsys):
    sent = []
    pending = {}
    statuses = []

    def authorize(url):
        parsed = urlsplit(url)
        assert parsed.scheme == "https" and parsed.netloc == "raccoon.fm"
        assert parsed.path == "/api/agent-oauth/authorize"
        pending.update({k: v[0] for k, v in parse_qs(parsed.query).items()})
        redirect = urlsplit(pending["redirect_uri"])
        assert redirect.scheme == "http" and redirect.hostname == "127.0.0.1" and redirect.path == "/callback"

        def callback():
            for state in ("invalid", pending["state"]):
                conn = http.client.HTTPConnection("127.0.0.1", redirect.port, timeout=5)
                conn.request("GET", "/callback?" + urlencode({"state": state, "code": "code-not-for-logs"}))
                response = conn.getresponse()
                statuses.append(response.status)
                assert b"code-not-for-logs" not in response.read()
                conn.close()

        thread = threading.Thread(target=callback)
        thread.start()
        sent.append(thread)
        return True

    monkeypatch.setattr(oauth.webbrowser, "open", authorize)
    exchange = Mock(return_value=(200, TOKEN))
    monkeypatch.setattr(client, "post", exchange)
    assert oauth.login() == TOKEN
    sent[0].join(timeout=5)
    assert statuses == [400, 200]
    path, fields = exchange.call_args.args
    assert path == "/api/agent-oauth/token" and fields["code"] == "code-not-for-logs"
    assert fields["client_id"] == pending["client_id"] == "raccoon-cli"
    assert fields["resource"] == pending["resource"] == "https://raccoon.fm/api/owner/v1"
    assert fields["redirect_uri"] == pending["redirect_uri"]
    assert "code_verifier" not in pending and pending["code_challenge_method"] == "S256"
    digest = hashlib.sha256(fields["code_verifier"].encode()).digest()
    assert pending["code_challenge"] == base64.urlsafe_b64encode(digest).decode().rstrip("=")
    assert capsys.readouterr() == ("", "")


def test_no_keychain_stops_before_authorization(monkeypatch, capsys):
    login = Mock()
    monkeypatch.setattr(oauth, "login", login)
    assert main.main(["auth", "login", "--json"]) == 3
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "secure_store_required"
    login.assert_not_called()


def test_pending_browser_login_does_not_block_existing_workspaces(store, monkeypatch):
    profiles.connect("home")
    waiting, finish = threading.Event(), threading.Event()

    def pending():
        waiting.set()
        assert finish.wait(10)
        return {**NEXT, "grant_ref": "Z" * 22}

    monkeypatch.setattr(oauth, "login", pending)
    with ThreadPoolExecutor(max_workers=2) as pool:
        login = pool.submit(profiles.connect, "work")
        try:
            assert waiting.wait(3)
            existing = pool.submit(profiles.manage, "workspace use", "home")
            assert existing.result(timeout=2) == {"workspace": "home", "default": True}
            duplicate = pool.submit(profiles.connect, "work")
            with pytest.raises(Problem, match="sign_in_in_progress") as busy:
                duplicate.result(timeout=2)
            assert busy.value.exit_code == 4
        finally:
            finish.set()
        assert login.result()["workspace"] == "work"
    assert profiles.select(None)[0] == "home"
    assert profiles.select("work")[0] == "work"


@pytest.mark.parametrize("revoked", [True, False])
def test_older_cli_claims_alias_during_consent(store, monkeypatch, capsys, revoked):
    other = {**NEXT, "workspace_ref": "X" * 32, "grant_ref": "Y" * 22}

    def pending():
        # Earlier clients serialized login on the index lock alone.
        with profiles._index() as config:
            profiles._save_tokens(IDENTITY, TOKEN)
            config["profiles"]["work"] = IDENTITY
            config["default"] = "work"
        return other

    def logout(token, path, body):
        assert (token, path, body) == (other["access_token"], "/auth/logout", {})
        with profiles._lock(".lock", wait=False):
            pass  # Slow cleanup must leave the workspace index available.
        if not revoked:
            raise Problem("transport_unknown", 8)
        return {"revoked": True}

    monkeypatch.setattr(oauth, "login", pending)
    operation = Mock(side_effect=logout)
    monkeypatch.setattr(client, "operation", operation)
    result = main.main(["auth", "login", "--workspace", "work", "--json"])
    out, err = capsys.readouterr()
    error = json.loads(out)["error"]
    assert not err and len(store) == 1 and operation.call_count == 1
    assert other["access_token"] not in out and other["refresh_token"] not in out
    assert profiles.select(None) == ("work", IDENTITY, TOKEN["access_token"])
    if revoked:
        assert result == 4 and error["code"] == "alias_in_use"
    else:
        assert result == 8 and error["code"] == "revocation_unknown"
        assert error["grant_ref"] == other["grant_ref"] and error["management_url"] == profiles.SESSIONS_URL
        assert error["next_action"] == "revoke_session_in_settings"


def test_login_never_revokes_an_already_saved_grant(store, monkeypatch):
    profiles.connect("work")
    operation = Mock()
    monkeypatch.setattr(client, "operation", operation)
    with pytest.raises(Problem, match="alias_in_use"):
        profiles._finish_login("work", IDENTITY, TOKEN)
    operation.assert_not_called()
    assert profiles.select(None)[1] == IDENTITY


@pytest.mark.parametrize("failure,code,exit_code", [
    (KeyboardInterrupt, "interrupted", 130),
    (OSError, "local_io_error", 8),
    (Problem("secure_store_required", 3), "secure_store_required", 3),
])
def test_failed_login_save_identifies_session_for_cleanup(store, monkeypatch, capsys, failure, code, exit_code):
    monkeypatch.setattr(profiles, "_save_tokens", Mock(side_effect=failure))
    assert main.main(["auth", "login", "--json"]) == exit_code
    out, err = capsys.readouterr()
    error = json.loads(out)["error"]
    assert error["code"] == code and error["grant_ref"] == IDENTITY["grant_ref"]
    assert error["management_url"] == profiles.SESSIONS_URL and "revoke" in error["next_action"]
    assert not err and TOKEN["access_token"] not in out and TOKEN["refresh_token"] not in out
    assert not store and not profiles.manage("workspace list", None)["items"]


def test_expired_browser_login_explains_how_to_resume(store, capsys):
    oauth.login.side_effect = Problem("sign_in_expired", 3)
    assert main.main(["auth", "login", "--workspace", "work", "--json"]) == 3
    out, err = capsys.readouterr()
    failure = json.loads(out)["error"]
    assert failure["code"] == "sign_in_expired"
    assert "raccoon auth login --workspace work" in failure["next_action"]
    assert "http" not in out and not err
    assert not store and not profiles.manage("workspace list", None)["items"]


def test_human_login_provides_browser_instructions_before_waiting(store, capsys):
    def browser():
        out, err = capsys.readouterr()
        assert not out and "browser" in err and "10 minutes" in err
        assert "http" not in err and "Ctrl+C" in err
        return TOKEN

    oauth.login.side_effect = browser
    assert main.main(["auth", "login"]) == 0


def test_identity_selection_and_logout(store, monkeypatch, tmp_path, capsys):
    assert main.main(["auth", "login", "--json"]) == 0
    assert profiles.select(None) == ("home", IDENTITY, TOKEN["access_token"])
    assert main.main(["auth", "login", "--json"]) == 4
    other = {"workspace_ref": "X" * 32, "grant_ref": "Y" * 22}
    oauth.login.return_value = {**NEXT, **other}
    assert main.main(["auth", "login", "--workspace", "work", "--json"]) == 0
    assert main.main(["auth", "status", "--json"]) == 3  # Two aliases, no default.
    assert main.main(["workspace", "list", "--json"]) == 0
    assert main.main(["workspace", "use", "--workspace", "home", "--json"]) == 0
    assert profiles.select(None)[1] == IDENTITY and profiles.select("work")[1] == other
    with pytest.raises(Problem, match="workspace_changed"):
        profiles.select("work", expected=IDENTITY)
    transport = Mock(side_effect=[
        {**IDENTITY, "write_enabled": True, "expires_at": "2026-12-14T11:15:00Z",
         "session_expires_at": "2027-01-13T11:00:00Z"}, {"revoked": True},
    ])
    monkeypatch.setattr(client, "operation", transport)
    assert main.main(["auth", "status", "--json"]) == 0
    assert main.main(["auth", "logout", "--json"]) == 0
    assert [c.args for c in transport.call_args_list] == [(TOKEN["access_token"], path, {})
                                                         for path in ("/auth/status", "/auth/logout")]
    assert len(store) == 1 and profiles.select(None)[0] == "work"
    assert main.main(["auth", "forget", "--json"]) == 0
    assert not store
    out, err = capsys.readouterr()
    assert "CLI session may still be active" in out
    status = next(data["data"] for data in map(json.loads, out.splitlines())
                  if "access_expires_at" in data.get("data", {}))
    assert status == {
        **IDENTITY, "workspace": "home", "write_enabled": True, "access_expires_at": "2026-12-14T11:15:00Z",
        "session_expires_at": "2027-01-13T11:00:00Z", "management_url": "https://raccoon.fm/settings#cli-sessions",
    }
    contents = "".join(p.read_text() for p in tmp_path.rglob("*") if p.is_file())
    assert all(data[key] not in out + err + contents for data in (TOKEN, NEXT)
               for key in ("access_token", "refresh_token"))


def test_offline_logout_does_not_claim_revocation(store, monkeypatch, capsys):
    profiles.connect("home")
    monkeypatch.setattr(client, "operation", Mock(side_effect=Problem("transport_unknown", 8)))
    assert main.main(["auth", "logout", "--json"]) == 8
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "revocation_unknown" and error["local_access_removed"] and not store
    assert error["next_action"] == "revoke_session_in_settings" and error["grant_ref"] == IDENTITY["grant_ref"]
    assert error["management_url"] == "https://raccoon.fm/settings#cli-sessions"
    assert profiles.manage("workspace list", None)["items"] == []


def test_refresh_is_serialized_and_bound_to_the_selected_session(store, monkeypatch):
    oauth.login.return_value = {**TOKEN, "expires_in": 120}
    profiles.connect("home")
    post = Mock(return_value=(200, NEXT))
    monkeypatch.setattr(client, "post", post)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: profiles.select(None, preview=True), range(3)))
    assert all(row[2] == NEXT["access_token"] for row in results)
    post.assert_called_once_with("/api/agent-oauth/token", {
        **client.CLIENT, "grant_type": "refresh_token", "refresh_token": TOKEN["refresh_token"],
    })
    assert TOKEN["refresh_token"] not in str(store)
    assert NEXT["refresh_token"] in str(store)


@pytest.mark.parametrize("failure", [
    Problem("transport_unknown", 8), {**NEXT, "grant_ref": "Y" * 22}, {**NEXT, "workspace_ref": "X" * 32},
])
def test_no_retry_after_ambiguous_or_mismatched_refresh(store, monkeypatch, failure):
    oauth.login.return_value = {**TOKEN, "expires_in": 15}
    profiles.connect("home")
    exchange = Mock(side_effect=[failure])
    monkeypatch.setattr(client, "exchange", exchange)
    with pytest.raises(Problem):
        profiles.select(None, preview=True)
    with pytest.raises(Problem, match="sign_in_required"):
        profiles.select(None, preview=True)
    assert exchange.call_count == 1 and all(raw == "{}" for raw in store.values())


@pytest.mark.parametrize("status,code,exit_code", [
    (401, "authentication_required", 3), (403, "scope_denied", 3), (429, "rate_limited", 5),
    (410, "review_expired", 4), (409, "write_completion_unknown", 8), (400, "invalid_input", 2),
])
def test_response_mapping(monkeypatch, status, code, exit_code):
    error = {"code": code, "message": "SECRET"}
    monkeypatch.setattr(client, "post", Mock(return_value=(status, {"v": 1, "ok": False, "error": error})))
    with pytest.raises(Problem) as error:
        client.operation("token", "/example", {})
    assert error.value.exit_code == exit_code
    assert "SECRET" not in str(error.value.details)


def test_https_no_cookie_no_redirect(monkeypatch):
    connection = Mock()
    response = connection.return_value.getresponse.return_value
    response.status = 307
    response.headers = Message()
    response.headers["Content-Type"] = "application/json"
    response.headers["Location"] = "https://untrusted.invalid"
    response.read.return_value = b'{"v":1,"ok":true,"data":{}}'
    monkeypatch.setattr(client.http.client, "HTTPSConnection", connection)
    with pytest.raises(Problem, match="invalid_response"):
        client.operation("example", "/routines/list", {"weekday": "fri"})
    connection.assert_called_once_with("raccoon.fm", timeout=30)
    request = connection.return_value.request
    request.assert_called_once_with("POST", "/api/owner/v1/routines/list", b'{"weekday":"fri"}',
                                    {"Content-Type": "application/json", "Authorization": "Bearer example"})


@pytest.mark.parametrize("command", ["playlist", "library"])
@pytest.mark.parametrize("remaining,cursor,refresh", [
    (661, False, False), (660, False, True), (1, False, True), (1, True, False), (0, True, True),
])
def test_picker_refresh_margin_and_cursor_continuations(store, monkeypatch, command, remaining, cursor, refresh):
    monkeypatch.setattr(profiles.time, "time", lambda: 1000)
    profiles.connect("home")
    monkeypatch.setattr(profiles.time, "time", lambda: 1000 + TOKEN["expires_in"] - remaining)
    exchange = Mock(return_value=NEXT)
    send = Mock(return_value={"items": []})
    monkeypatch.setattr(client, "exchange", exchange)
    monkeypatch.setattr(client, "operation", send)
    args = ["--cursor", "C" * 32] if cursor else ["--refresh", "true"]
    assert main.execute([command, "list", *args])[1] == 0
    assert exchange.call_count == int(refresh)
    assert send.call_args.args[0] == (NEXT if refresh else TOKEN)["access_token"]
