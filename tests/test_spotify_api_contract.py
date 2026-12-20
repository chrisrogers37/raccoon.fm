"""The injected Spotify client is a SpotifyAPI, and call sites match it.

Every call on the injected client must name a method that exists on
SpotifyAPI: a wrong name fails at runtime, in whichever route happens to be
exercised, not at import.

These are static and exhaustive on purpose: they cover routes no functional
test drives.
"""

import ast
import pathlib

import pytest

from raccoon.routes import require_auth
from raccoon.spotify.api import SpotifyAPI
from tests.paths import api_path

SOURCE_DIRS = [
    pathlib.Path("raccoon/routes"),
    pathlib.Path("raccoon/services"),
    # Playlist.from_spotify lives here and calls the injected client, so
    # models/ is scanned along with routes/ and services/.
    pathlib.Path("raccoon/models"),
]


def _source_files():
    for directory in SOURCE_DIRS:
        yield from sorted(directory.rglob("*.py"))


def _api_call_sites():
    """Map every ``api.<attr>`` / ``self._api.<attr>`` to where it is used."""
    called = {}
    for path in _source_files():
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute):
                continue
            base = node.value
            is_api = (isinstance(base, ast.Name) and base.id == "api") or (
                isinstance(base, ast.Attribute) and base.attr == "_api"
            )
            if is_api:
                called.setdefault(node.attr, set()).add(f"{path}:{node.lineno}")
    return called


class TestApiCallSites:
    def test_every_call_site_resolves_on_spotify_api(self):
        available = {a for a in dir(SpotifyAPI) if not a.startswith("__")}
        unknown = {
            method: sorted(sites)
            for method, sites in _api_call_sites().items()
            if method not in available
        }
        assert unknown == {}

    def test_the_scan_actually_finds_call_sites(self):
        """Guard the check above against passing because it found nothing."""
        assert len(_api_call_sites()) >= 10


class TestInjectedClient:
    def test_require_auth_returns_a_spotify_api(self, app):
        from flask import session

        from raccoon.models.db import db
        from tests.workspaces import make_workspace, session_values

        with app.app_context():
            workspace = make_workspace()
            db.session.commit()
            signed_in = session_values(workspace)
        with app.test_request_context():
            session.update(signed_in)
            assert isinstance(require_auth(), SpotifyAPI)

    def test_no_route_still_declares_a_client_kwarg(self):
        """The decorator injects ``api``; a route declaring ``client`` is a TypeError.

        Nothing statically references the injected name, so a wrong parameter
        name is invisible until that route is requested.
        """
        stale = []
        for path in sorted(pathlib.Path("raccoon/routes").glob("*.py")):
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef):
                    args = node.args.args + node.args.kwonlyargs
                    if any(a.arg == "client" for a in args):
                        stale.append(f"{path}:{node.lineno} {node.name}")
        assert stale == []

    def test_routes_do_declare_the_injected_kwarg(self):
        """Counterpart to the check above, so it cannot pass vacuously."""
        declaring = 0
        for path in sorted(pathlib.Path("raccoon/routes").glob("*.py")):
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef):
                    args = node.args.args + node.args.kwonlyargs
                    if any(a.arg == "api" for a in args):
                        declaring += 1
        assert declaring >= 50


AUTHENTICATED_GET_ROUTES = [
    api_path("/api/user-playlists"),
    api_path("/workshop/playlist123"),
    api_path("/playlist/playlist123/routines/context"),
    "/api/activity",
    "/api/routines",
    "/api/settings",
    "/api/library",
    api_path("/playlist/playlist123/pair"),
]


class TestAuthenticatedRouteDispatch:
    """Routes dispatch through the real decorator with the network stubbed.

    Stubbed at the HTTP boundary rather than at SpotifyAPI: a mocked API would
    answer to any method name and prove nothing about the names routes call.
    """

    @pytest.mark.parametrize("route", AUTHENTICATED_GET_ROUTES)
    def test_route_dispatches(self, auth_client, route, monkeypatch):
        from unittest.mock import MagicMock

        http = MagicMock()
        http.get.return_value = {
            "id": "playlist123",
            "name": "Contract",
            "owner": {"id": "user123"},
            "tracks": {"total": 0, "items": []},
            "collaborative": False,
            "items": [],
            "total": 0,
        }
        http.get_all_pages.return_value = []
        http.post.return_value = {"snapshot_id": "s"}
        http.put.return_value = {"snapshot_id": "s"}
        http.delete.return_value = None
        monkeypatch.setattr(
            "raccoon.spotify.api.SpotifyHTTPClient", lambda *a, **kw: http
        )

        response = auth_client.get(route)

        # Any real answer is fine -- 2xx, a redirect, even a 4xx. Only a route
        # that raised or 500'd indicates broken client wiring.
        assert response.status_code < 500
