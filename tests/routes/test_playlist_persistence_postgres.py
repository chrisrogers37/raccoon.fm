"""A retired Spotify grant cannot author playlist data after its SQL scrub."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
import requests
from flask import request
from sqlalchemy import select
from sqlalchemy.orm import Session

from raccoon import routes
from raccoon.models.db import PlaylistPreference, PlaylistShuffleMethod, PlaylistSnapshot, db
from raccoon.services import account_closure
from tests.routes.test_core_routes import spotify_callback
from tests.routes.test_spotify_app import APP, dashboard, signed_in
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_repository import postgres_repository as postgres_repository

SNAPSHOT = "/api/playlist/p1/snapshots"
ORDER = "/api/playlist-preferences/order"
RESET = "/api/playlist-preferences/reset"
METHOD = "/api/playlist-preferences/p1/shuffle-method"
SAVED_ORDER = ["spotify:track:b", "spotify:track:a", "spotify:track:b"]
SPACING = {"algorithm": "ArtistSpacingShuffle", "params": {"min_spacing": 4}}


@pytest.mark.integration
@pytest.mark.parametrize("reconnect_before_resume", [False, True], ids=["erased", "reconnected"])
@pytest.mark.parametrize(("path", "body", "expected_preferences"), [
    pytest.param(SNAPSHOT, {"playlist_name": "Saved mix", "track_uris": SAVED_ORDER}, [], id="snapshot"),
    pytest.param(ORDER, {"playlist_ids": ["p2", "p1"]}, [
        ("p1", 1, False, False), ("p2", 0, False, False),
    ], id="order"),
    pytest.param("/api/playlist-preferences/p1/toggle-hidden", None, [
        ("p1", 0, True, False),
    ], id="hidden"),
    pytest.param("/api/playlist-preferences/p1/toggle-pinned", None, [
        ("p1", 0, False, True),
    ], id="pinned"),
    pytest.param(RESET, None, [], id="reset"),
    pytest.param(METHOD, SPACING, [], id="shuffle-method"),
    pytest.param(METHOD, None, [], id="shuffle-method-cleared"),
])
def test_authorized_playlist_write_cannot_resume_after_grant_erasure(
    postgres_app, monkeypatch, reconnect_before_resume, path, body, expected_preferences,
):
    app = postgres_app
    verb = "POST" if path != METHOD else "PUT" if body else "DELETE"
    monkeypatch.setitem(app.config, "PUBLIC_ORIGIN", "http://127.0.0.1:5000")

    def unexpected_http(*args, **kwargs):
        pytest.fail("Playlist persistence test attempted provider HTTP")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", unexpected_http)
    monkeypatch.setattr("raccoon.routes.AuthService.get_authenticated_api", lambda *args, **kwargs: object())

    current = signed_in(app)

    def connect():
        assert current.put("/api/workspace/spotify-app", json={"dashboard_url": dashboard(APP)}).status_code == 200
        assert spotify_callback(current).location == "/"
        assert current.get("/api/account/status").json["connected"]

    def persisted():
        with app.app_context(), Session(db.engine) as storage:
            snapshots = [(row.playlist_id, row.track_uris) for row in storage.scalars(select(PlaylistSnapshot))]
            preferences = [
                (row.spotify_playlist_id, row.sort_order, row.is_hidden, row.is_pinned)
                for row in storage.scalars(select(PlaylistPreference).order_by(PlaylistPreference.spotify_playlist_id))
            ]
            methods = [
                (row.spotify_playlist_id, row.algorithm) for row in storage.scalars(select(PlaylistShuffleMethod))
            ]
        return snapshots, preferences, methods

    connect()
    old_snapshot = {"playlist_name": "Old mix", "track_uris": ["spotify:track:old"]}
    assert current.post(SNAPSHOT, json=old_snapshot).status_code == 200
    assert current.post(ORDER, json={"playlist_ids": ["old"]}).status_code == 200
    assert current.put(METHOD, json=SPACING).status_code == 200
    spacing = [("p1", "ArtistSpacingShuffle")]
    assert persisted() == ([("p1", ["spotify:track:old"])], [("old", 0, False, False)], spacing)

    stale = app.test_client()
    with current.session_transaction() as original, stale.session_transaction() as copied:
        copied.update(original)

    authorized, resume = Event(), Event()
    run = routes.run_with_read_limit

    def pause_after_authorization(view, refuse, *args, **kwargs):
        if request.headers.get("X-Test-Pause") == "yes":
            authorized.set()
            assert resume.wait(30)
        return run(view, refuse, *args, **kwargs)

    monkeypatch.setattr(routes, "run_with_read_limit", pause_after_authorization)
    fresh_preferences, fresh_methods = [], []
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(stale.open, path, method=verb, json=body, headers={"X-Test-Pause": "yes"})
        try:
            assert authorized.wait(10)
            withdrawn = current.post("/api/account/disconnect")
            assert (withdrawn.status_code, withdrawn.json["state"]) == (200, "withdrawn")
            with app.app_context(), Session(db.engine) as storage:
                assert account_closure.maintain_page(storage)["grants_erased"] == 1
            assert persisted() == ([], [], [])
            if reconnect_before_resume:
                connect()
                if path == RESET:
                    assert current.post(ORDER, json={"playlist_ids": ["fresh"]}).status_code == 200
                    fresh_preferences = [("fresh", 0, False, False)]
                if path == METHOD:
                    assert current.put(METHOD, json={"algorithm": "BasicShuffle", "params": {}}).status_code == 200
                    fresh_methods = [("p1", "BasicShuffle")]
        finally:
            resume.set()
        refused = pending.result(timeout=10)

    assert (refused.status_code, refused.json.get("error_code"), persisted()) == (
        401, "spotify_not_connected", ([], fresh_preferences, fresh_methods),
    )

    if not reconnect_before_resume:
        connect()
    fresh = current.open(path, method=verb, json=body)
    assert fresh.status_code == 200, fresh.json
    assert persisted() == (
        [("p1", SAVED_ORDER)] if path == SNAPSHOT else [], expected_preferences, spacing if verb == "PUT" else [],
    )
