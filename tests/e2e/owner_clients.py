"""Owner transport drivers for the loopback harness. No live browser login or OS keychain."""

import json
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from tests.routes.test_agent_oauth import authorize_query, exchange
from tests.routes.test_owner_routines import Terminal

ROOT = Path(__file__).resolve().parents[2]
TOOLS = {command: tool for row in json.loads((ROOT / "tests/contracts/owner/coverage.json").read_text()).values()
         for command, tool in row.get("bindings", {}).items()}
SURFACES = pytest.mark.parametrize("surface", ["web", "cli", "mcp"])


APP = os.environ["RACCOON_E2E_APP_URL"]
BASE = "/agent-connections"


@pytest.fixture
def connection(alice):
    alice.ok("post", BASE + "/enable", json={})
    created = alice.post("/api" + BASE + "/grants", json={"label": "Harness"})
    assert created.status_code == 201
    grant = created.json()["grant"]["ref"]
    path = f"{BASE}/grants/{grant}"

    def invoke(method, **params):
        response = requests.post(
            APP + "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers={"Authorization": "Bearer " + created.json()["token"]}, timeout=30,
        )
        response.raise_for_status()
        return response.json()["result"]

    def call(name, /, *, expected_error=None, **arguments):
        result = invoke("tools/call", name=name, arguments=arguments)["structuredContent"]
        if expected_error:
            assert not result["ok"] and result["error"]["code"] == expected_error
            return
        assert result["ok"], result.get("error")
        return result["data"]

    assert "apply_preview" not in {tool["name"] for tool in invoke("tools/list")["tools"]}
    alice.ok("post", path + "/write-access", json={"write_enabled": True})
    assert "apply_preview" in {tool["name"] for tool in invoke("tools/list")["tools"]}
    return call, path


def authorize(owner):
    """Give the test browser the authorization decision. Exchange only with the harness."""
    profile = {"client_id": "raccoon-cli", "resource": APP + "/api/owner/v1",
               "redirect_uri": "http://127.0.0.1:49281/callback"}
    start = owner.get("/api/agent-oauth/authorize?" + authorize_query(**profile), allow_redirects=False)
    assert start.status_code == 302
    ref, = parse_qs(urlsplit(start.headers["Location"]).query)["request"]
    decision = owner.ok("post", "/agent-oauth/decision", json={"request": ref, "allow": True})
    callback = parse_qs(urlsplit(decision["redirect_url"]).query)
    assert callback["state"] == ["xyz"]
    issued = requests.post(APP + "/api/agent-oauth/token", data=exchange(callback["code"][0], **profile),
                           timeout=15, allow_redirects=False)
    assert issued.status_code == 200
    return issued.json()


@pytest.fixture
def terminal_cli(alice, monkeypatch, tmp_path):
    """Exercise the standalone parser, profile lifecycle and protocol with disposable local credentials."""
    monkeypatch.syspath_prepend(str(ROOT / "cli/src"))
    from raccoon_cli import main

    assert urlsplit(APP).hostname in ("localhost", "127.0.0.1")

    def post(path, body, *, token, timeout=30):
        assert path.startswith("/api/owner/v1/")
        reply = requests.post(APP + path, data=main.client.encode_arguments(body), timeout=timeout,
                              allow_redirects=False,
                              headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        return reply.status_code, reply.json()

    vault = {}

    def credentials(method, key, *values):
        if method == "get_password":
            return vault.get(key)
        if method == "set_password":
            vault[key], = values
        else:
            assert method == "delete_password"
            del vault[key]

    monkeypatch.setattr(main.profiles, "_folder", lambda: tmp_path / "raccoon")
    monkeypatch.setattr(main.profiles, "_credentials", credentials)
    monkeypatch.setattr(main.profiles.oauth, "login", lambda: authorize(alice))
    monkeypatch.setattr(main.client, "post", post)

    def run(*argv, expected=0):
        result, code = main.execute(list(argv))
        assert code == expected, result.get("status")
        return result

    return run


@pytest.fixture
def owner_cli(alice, terminal_cli):
    profile = terminal_cli("auth", "login")
    alice.ok("post", f"/cli-sessions/grants/{profile['grant_ref']}/write-access", json={"write_enabled": True})
    return terminal_cli


class Owner:
    """Drive the selected delegated surface. Tests use the product's actual web routes separately."""

    def __init__(self, surface, connection, owner_cli, monkeypatch):
        self.surface = surface
        self.call, _ = connection
        self.run = owner_cli
        self.patch = monkeypatch

    def cli(self, command, *, exit_code=0, **values):
        flags = []
        for key, value in values.items():
            text = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))
            flags.append("--" + key.replace("_", "-") + "=" + text)
        return self.run(*command.split(), *flags, expected=exit_code)

    def mcp(self, command, **values):
        return self.call(TOOLS[command], **values)

    def __call__(self, command, *, exit_code=0, **values):
        if self.surface == "cli":
            return self.cli(command, exit_code=exit_code, **values)
        assert self.surface == "mcp"
        return self.mcp(command, **values)

    def playlist(self, target):
        return self("playlist resolve", url=f"https://open.spotify.com/playlist/{target}")["playlist_ref"]

    def execute(self, alice, preview, *, effect="target_verified"):
        """Replaying the confirmation admits one operation. Wait for independent worker proof."""
        from tests.e2e.test_queued_routine_operations import _executions

        previous = _executions()
        receipt = self.apply(preview, queued=True)
        operation_id, = _executions().keys() - previous.keys()
        settled = alice.wait_operation(f"/api/operations/{operation_id}", operation_id)
        assert settled["state"] == "succeeded", settled
        run = receipt["run_ref"]
        assert alice.ok("get", f"/activity/runs/{run}")["operation"]["id"] == operation_id
        status = self.cli("operation get", run_ref=run)
        assert status == self.mcp("operation get", run_ref=run)
        assert status["state"] == "succeeded" and status["effect"] == effect
        return receipt

    def apply(self, preview, *, queued=False):
        assert preview["requires_confirmation"] and preview["status"] == "preview"
        ref = preview["preview_ref"]

        def decide():
            if self.surface == "mcp":
                return self.mcp("preview apply", preview_ref=ref, confirmed=True)
            assert self.surface == "cli"
            return self.cli("preview apply", preview_ref=ref, exit_code=6 if queued else 0)

        with self.patch.context() as streams:
            streams.setattr(sys, "stdin", Terminal("yes\n"))
            streams.setattr(sys, "stderr", Terminal())
            receipt = decide()
        assert decide() == receipt
        if queued:
            assert receipt["status"] == "accepted" and receipt["run_ref"]
        return receipt


@pytest.fixture
def owner(surface, connection, owner_cli, monkeypatch):
    return Owner(surface, connection, owner_cli, monkeypatch)
