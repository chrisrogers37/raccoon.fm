"""Opaque choices through the public agent and CLI adapters, using synthetic provider pages."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import jsonschema
import pytest

from raccoon.models.db import JobExecution, PlaylistPair, PlaylistSnapshot, Workspace, db
from raccoon.services import agent_read
from raccoon.services.track_lock_service import TrackLockService
from raccoon.spotify.api import SpotifyAPI
from raccoon.spotify.exceptions import SpotifyForbiddenError, SpotifyRateLimitError, SpotifyUserNotAllowed
from tests.playlist_setup_fixtures import add_pair
from tests.routes.live_review_helpers import serving
from tests.routes.test_agent_connections import create, stored_text
from tests.routes.test_agent_oauth import ORIGIN
from tests.routes.test_mcp_playlist_targets import D1, D2, URL, connected, provider, ref_of, revoke
from tests.routes.test_mcp_read_tools import call, rpc
from tests.routes.test_owner_routines import cli_for
from tests.routes.test_owner_snapshots import save, selected
from tests.services.operations.test_crash_recovery import uri
from tests.spotify.test_api import valid_token_info as valid_token_info

EXTERNAL = "Q" * 22
OTHER = "X" * 22
ARCHIVE = "Y" * 22
SECRET = "PRIVATE LABEL"
QUERY = "owner supplied phrase"


def _track(index):
    return {"id": uri(index)[-22:], "uri": uri(index), "name": SECRET, "artists": [{"name": SECRET}]}


def _entry(index, date=D1):
    return {"item": _track(index), "added_at": date.isoformat()}


class Catalog:
    """Only reads are implemented. Calls leave inspectable footprint but never access a live provider."""

    def __init__(self):
        self.rows = {
            "target": [_entry(1), _entry(2), _entry(1, D2)],
            ARCHIVE: [_entry(i) for i in range(30)] + [_entry(6, D2)],
            EXTERNAL: [_entry(2), _entry(1), _entry(2)],
            OTHER: [_entry(3)],
        }
        self.snap = "private-revision"
        self.foreign = {EXTERNAL, OTHER}
        self.hits = [_track(i) for i in range(10)]
        self.pages = []
        self.searches = []
        self.blocked = False
        self.drift = False

    def get_playlist_summary(self, playlist, *, include_revision=False):
        result = {"id": playlist, "owner": {"id": "someone" if playlist in self.foreign else "owner-a"},
                  "collaborative": True, "name": SECRET}
        if include_revision:
            result.update(snapshot_id=self.snap, items={"total": len(self.rows[playlist])})
        return result

    def get_playlist_items_raw(self, playlist, *, limit, offset, fields=None):
        self.pages.append((playlist, offset, limit))
        if self.blocked:
            raise SpotifyForbiddenError(SECRET)
        rows = self.rows[playlist]
        if self.drift:
            self.snap += "changed"
        return {"offset": offset, "total": len(rows), "items": rows[offset:offset + limit],
                "next": None if offset + limit >= len(rows) else f"?offset={offset + limit}"}

    def search_tracks(self, *, query, offset, limit, skip_cache):
        self.searches.append((query, offset, limit, skip_cache))
        return self.hits[:limit]

    def search_playlists(self, query, *, limit, skip_cache):
        assert limit == 10 and skip_cache
        return [{"id": playlist, "name": SECRET, "owner_display_name": SECRET, "total_tracks": len(self.rows[playlist])}
                for playlist in (EXTERNAL, OTHER)]


def _private(result):
    text = json.dumps(result)
    for raw in [EXTERNAL, OTHER, ARCHIVE, SECRET, QUERY, "spotify:", "open.spotify", uri(1)[-22:],
                "private-revision", "someone", "owner-a", D1.isoformat(), D2.isoformat(), "Secret playlist"]:
        assert raw not in text


@pytest.fixture
def choices(db_app):
    db_app.config["PUBLIC_ORIGIN"] = ORIGIN
    owner, workspace, token, grant = connected(db_app)
    api = Catalog()
    with provider(api):
        target = ref_of(db_app, token, url=URL)
        yield SimpleNamespace(app=db_app, owner=owner, workspace=workspace, token=token,
                              grant=grant, target=target, api=api)
    with db_app.app_context():
        assert not JobExecution.query.count()
        assert QUERY not in stored_text() and SECRET not in stored_text()


def _read(choices, tool, *, error=None, token=None, **args):
    result = call(choices.app, token or choices.token, tool, args)
    _private(result)
    if error:
        assert not result["ok"] and result["error"]["code"] == error, result
        return result["error"]
    assert result["ok"], result
    jsonschema.validate(result["data"], agent_read._DATA[tool])
    return result["data"]


def _pair(choices):
    with choices.app.app_context():
        add_pair(db.session.get(Workspace, choices.workspace), ARCHIVE, target="target")


def test_workshop_has_fresh_owner_check_duplicate_identity_pin_proof_and_revision_bound_cursor(choices):
    with choices.app.app_context():
        TrackLockService.toggle_lock(choices.workspace, "target", uri(1), 2, added_at=D2)
    args = {"playlist_ref": choices.target}
    first = _read(choices, "get_workshop", **args, limit=1)
    assert first["status"] == "ready" and first["total"] == 3 and first["pin_state"] == "verified"
    assert first["items"][0]["pinned"] is False
    tail = _read(choices, "get_workshop", **args, cursor=first["next_cursor"])
    assert tail["revision"] == first["revision"] and tail["next_cursor"] is None
    assert [(row["position"], row["duplicate_of"], row["pinned"]) for row in tail["items"]] == [
        (2, None, False), (3, 1, True),
    ]
    assert len({row["occurrence_ref"] for row in first["items"] + tail["items"]}) == 3
    assert _read(choices, "get_workshop", **args)["items"] == first["items"] + tail["items"]
    choices.api.rows["target"][2]["added_at"] = D1.isoformat()
    _read(choices, "get_workshop", **args, cursor=first["next_cursor"], error="invalid_cursor")
    unresolved = _read(choices, "get_workshop", **args)
    assert unresolved["pin_state"] == "unresolved" and all(row["pinned"] is None for row in unresolved["items"])
    choices.api.foreign.add("target")
    _read(choices, "get_workshop", **args, error="not_found")


def test_live_incomplete_or_unsupported_order_never_becomes_a_selection(choices):
    choices.api.drift = True
    _read(choices, "get_workshop", playlist_ref=choices.target, error="unavailable")
    choices.api.drift = False
    choices.api.rows["target"][2]["item"]["restrictions"] = {"reason": SECRET}
    result = _read(choices, "get_workshop", playlist_ref=choices.target, limit=1)
    assert result["status"] == "unsupported" and not result["items"] and result["revision"] is None


def test_snapshot_choices_reuse_exact_row_version_without_provider_and_reject_deleted_rows(choices):
    with choices.app.app_context():
        key = save(choices.workspace, [uri(1), uri(2), uri(1)])
    snap = selected(choices.app, choices.token, choices.target)
    args = {"snapshot_ref": snap["snapshot_ref"]}
    first = _read(choices, "list_snapshot_tracks", **args, limit=1)
    tail = _read(choices, "list_snapshot_tracks", **args, cursor=first["next_cursor"])
    assert first["revision"] == tail["revision"] == snap["expected_revision"]
    assert tail["items"][1]["duplicate_of"] == 1 and tail["items"][1]["pinned"] is None
    assert first["items"][0]["occurrence_ref"] != tail["items"][1]["occurrence_ref"]
    _read(choices, "list_snapshot_tracks", snapshot_ref=choices.target, error="not_found")
    assert not choices.api.pages
    live = _read(choices, "get_workshop", playlist_ref=choices.target)
    assert first["items"][0]["occurrence_ref"] != live["items"][0]["occurrence_ref"]
    _read(choices, "get_workshop", playlist_ref=choices.target, cursor=first["next_cursor"], error="invalid_cursor")
    with choices.app.app_context():
        db.session.delete(db.session.get(PlaylistSnapshot, key))
        db.session.commit()
    _read(choices, "list_snapshot_tracks", **args, error="not_found")


def test_archive_cannot_page_beyond_recent_window_or_continue_after_relink(choices):
    args = {"playlist_ref": choices.target}
    _read(choices, "list_archived_tracks", **args, error="not_found")
    _pair(choices)
    first = _read(choices, "list_archived_tracks", **args, limit=2)
    assert first["total"] == 31 and [r["position"] for r in first["items"]] == [7, 8]
    tail = _read(choices, "list_archived_tracks", **args, cursor=first["next_cursor"])
    assert tail["items"][-1]["duplicate_of"] == 7 and tail["items"][-1]["position"] == 31
    assert tail["next_cursor"] is None and choices.api.pages == [(ARCHIVE, 6, 25)] * 2
    choices.api.foreign.add(ARCHIVE)
    _read(choices, "list_archived_tracks", **args, error="not_found")
    with choices.app.app_context():
        PlaylistPair.query.one().archive_playlist_id = OTHER
        db.session.commit()
    choices.api.foreign.remove(OTHER)
    _read(choices, "list_archived_tracks", **args, cursor=first["next_cursor"], error="invalid_cursor")


def test_catalog_preserves_positions_across_unavailable_results_and_search_window(choices):
    choices.api.hits[1]["is_playable"] = False
    choices.api.hits[2]["linked_from"] = _track(10)
    choices.api.hits[3] = _track(0)
    args = {"query": f" {QUERY} ", "offset": 12, "limit": 4}
    page = _read(choices, "search_tracks", **args)
    assert choices.api.searches == [(QUERY, 12, 4, True)]
    assert page["next_offset"] == 16
    assert [(r["position"], r["duplicate_of"]) for r in page["items"]] == [(13, None), (16, 13)]
    assert _read(choices, "search_tracks", **args) == page
    choices.api.hits[0] = _track(7)
    changed = _read(choices, "search_tracks", **args)
    assert changed["revision"] != page["revision"] and changed["items"][0] != page["items"][0]
    last = _read(choices, "search_tracks", query=QUERY, offset=990)
    assert last["next_offset"] is None


@pytest.mark.parametrize("tool, args", [
    ("search_tracks", {"query": "  "}),
    ("search_tracks", {"query": QUERY, "offset": 991}),
    ("search_tracks", {"query": QUERY, "offset": True}),
    ("search_tracks", {"query": QUERY, "limit": 11}),
    ("search_tracks", {"query": QUERY, "track_uri": uri(1)}),
    ("find_external_playlist", {"query": QUERY, "url": EXTERNAL}),
    ("find_external_playlist", {"url": "https://invalid.example/playlist/" + EXTERNAL}),
    ("find_external_playlist", {"query": None}),
    ("find_external_playlist", {}),
    ("list_archived_tracks", {"playlist_ref": "stub", "limit": 26}),
    ("get_workshop", {"playlist_ref": "stub", "limit": 51}),
    ("list_snapshot_tracks", {"snapshot_ref": "stub", "limit": "3"}),
])
def test_closed_requests(choices, tool, args):
    _read(choices, tool, **args, error="invalid_input")
    assert not choices.api.pages and not choices.api.searches


def test_external_matches_are_read_only_and_do_not_cross_grants_or_cursor_scopes(choices):
    lookup = "find_external_playlist"
    search = _read(choices, lookup, query=QUERY, limit=1)
    assert search["mode"] == "search" and search["tracks"] is None and len(search["playlists"]) == 1
    cursor = search["next_cursor"]
    rest = _read(choices, lookup, query=QUERY, cursor=cursor)
    assert rest["playlists"][0]["position"] == 2 and rest["next_cursor"] is None
    _read(choices, lookup, query="different", cursor=cursor, error="invalid_cursor")
    ref = search["playlists"][0]["playlist_ref"]
    _read(choices, "get_workshop", playlist_ref=ref, error="not_found")
    _read(choices, lookup, playlist_ref=choices.target, error="not_found")
    start = _read(choices, lookup, playlist_ref=ref, limit=1)
    tracks = start["tracks"]
    assert tracks["source"] == "external" and start["next_cursor"] == tracks["next_cursor"]
    url = "https://open.spotify.com/playlist/" + EXTERNAL
    tail = _read(choices, lookup, url=url, cursor=start["next_cursor"])
    assert tail["tracks"]["revision"] == tracks["revision"] and tail["next_cursor"] is None
    assert [row["position"] for row in tail["tracks"]["items"]] == [2, 3]
    assert _read(choices, lookup, url=EXTERNAL)["tracks"]["items"][0] == tracks["items"][0]
    _read(choices, lookup, url=OTHER, cursor=start["next_cursor"], error="invalid_cursor")
    _, token = create(choices.owner)
    _read(choices, lookup, playlist_ref=ref, token=token, error="not_found")
    _read(choices, lookup, url=url, cursor=start["next_cursor"], token=token, error="invalid_cursor")
    second = _read(choices, lookup, url=url, token=token)
    assert second["tracks"]["items"][0]["occurrence_ref"] != tracks["items"][0]["occurrence_ref"]
    choices.api.snap += "new"
    _read(choices, lookup, playlist_ref=ref, cursor=start["next_cursor"], error="invalid_cursor")


def test_external_restricted_incomplete_changed_and_unsupported_inputs_never_provide_refs(choices):
    lookup = "find_external_playlist"
    choices.api.blocked = True
    restricted = _read(choices, lookup, url=EXTERNAL)
    assert restricted["tracks"]["status"] == "restricted" and restricted["tracks"]["items"] == []
    choices.api.blocked = False
    choices.api.drift = True
    _read(choices, lookup, url=EXTERNAL, error="unavailable")
    choices.api.drift = False
    choices.api.rows[EXTERNAL][1] = {}
    malformed = _read(choices, lookup, url=EXTERNAL)["tracks"]
    assert malformed["status"] == "unsupported" and not malformed["items"]
    choices.api.rows[EXTERNAL][1] = _entry(1)
    choices.api.rows[EXTERNAL][1]["item"]["linked_from"] = _track(8)
    available = _read(choices, lookup, url=EXTERNAL)
    assert [row["position"] for row in available["tracks"]["items"]] == [1, 3]


def _load_external(choices, valid_token_info, fault=None, *, selection=None, pages=None):
    def get(path, *, params=None):
        if path.endswith("/items"):
            if pages is not None:
                pages.append((params["offset"], params["limit"]))
            page = choices.api.get_playlist_items_raw(EXTERNAL, **params)
            if not params["offset"]:
                if fault == "short":
                    page["items"].pop()
                if fault == "edit":
                    choices.api.rows[EXTERNAL][0] = _entry(93)
                    choices.api.snap += "-changed"
            elif fault == "offset":
                page["offset"] -= 1
            elif fault == "total":
                page["total"] += 1
            return page
        return choices.api.get_playlist_summary(EXTERNAL, include_revision=True)

    with patch("raccoon.spotify.api.SpotifyHTTPClient", autospec=True) as http:
        http.return_value.get.side_effect = get
        http.return_value.get_all_pages.side_effect = AssertionError("Import must validate each page")
        with serving(SpotifyAPI(valid_token_info)):
            return choices.owner.post(
                "/api/workshop/load-external-playlist", json={"url": EXTERNAL, **(selection or {})},
            )


def test_browser_single_import_rechecks_just_its_own_slot_and_source_revision(choices, valid_token_info):
    rows = [_entry(i) for i in range(1, 54)]
    choices.api.rows[EXTERNAL] = rows
    first = _load_external(choices, valid_token_info).json
    selected = {"source_position": 52, "source_revision": first["source_revision"]}
    rows[1] = {"item": None}
    pages = []
    current = _load_external(choices, valid_token_info, selection=selected, pages=pages)
    assert current.json["tracks"] == [first["tracks"][51]]
    assert pages == [(51, 1)]
    rows[51] = {"item": None}
    assert not _load_external(choices, valid_token_info, selection=selected).json["tracks"]
    rows[51] = _entry(52)
    choices.api.snap += "-changed"
    assert _load_external(choices, valid_token_info, selection=selected).status_code == 409


@pytest.mark.parametrize("fault", ["short", "edit", "offset", "total"])
def test_browser_recheck_refuses_incomplete_or_mixed_source_pages(choices, valid_token_info, fault):
    choices.api.rows[EXTERNAL] = [_entry(i) for i in range(1, 54)]
    first = _load_external(choices, valid_token_info)
    assert first.status_code == 200 and first.json["tracks"][-1]["source_position"] == 53
    changed = _load_external(choices, valid_token_info, fault)
    assert changed.status_code == 409 and "tracks" not in changed.json
    assert SECRET not in changed.text


def test_accessible_external_playlist_with_only_gaps_is_not_restricted(choices, valid_token_info):
    choices.api.rows[EXTERNAL] = [{"item": {"id": "episode", "type": "episode"}}, {"item": None}]
    web = _load_external(choices, valid_token_info)
    assert web.json["mode"] == "tracks" and web.json["tracks"] == []
    remote = _read(choices, "find_external_playlist", url=EXTERNAL)["tracks"]
    assert remote["status"] == "ready" and remote["items"] == []


def test_external_choices_keep_provider_slots_across_gaps(choices, monkeypatch, capsys, valid_token_info):
    rows = [{"item": None}, _entry(2), {"item": {"uri": uri(2)}},
            {"track": _track(2), "added_at": D2.isoformat()},
            {"item": {"uri": "spotify:local:unavailable", "is_local": True}}, _entry(3)]
    choices.api.rows[EXTERNAL] = rows
    web = _load_external(choices, valid_token_info)
    assert web.status_code == 200
    assert [(t["source_position"], t["added_at"]) for t in web.json["tracks"]] == [
        (2, D1.isoformat()), (4, D2.isoformat()), (6, D1.isoformat()),
    ]
    cli = cli_for(choices.app, choices.owner, monkeypatch, capsys)
    local = cli("playlist", "external", "--url", EXTERNAL)["tracks"]
    remote = _read(choices, "find_external_playlist", url=EXTERNAL)["tracks"]
    for page in (local, remote):
        assert page["total"] == 6 and page["status"] == "ready"
        assert [(r["position"], r["duplicate_of"]) for r in page["items"]] == [(2, None), (4, 2), (6, None)]
        assert len({r["occurrence_ref"] for r in page["items"]}) == 3
        _private(page)
    first = _read(choices, "find_external_playlist", url=EXTERNAL, limit=1)
    assert first["tracks"]["items"] == [] and first["next_cursor"]
    following = _read(choices, "find_external_playlist", url=EXTERNAL, cursor=first["next_cursor"])
    assert following["tracks"]["items"] == remote["items"]

    # A previously selectable row cannot be added once it becomes unavailable.
    base = _read(choices, "get_workshop", playlist_ref=choices.target)
    ref = remote["items"][1]["occurrence_ref"]
    args = dict(playlist_ref=choices.target, expected_revision=base["revision"],
                edits=[{"op": "add", "external": {"url": EXTERNAL}, "occurrence_refs": [ref]}])
    saved = rows[3]
    rows[3] = {"track": None}
    _read(choices, "stage_draft", **args, error="not_found")
    rows[3] = saved
    draft = _read(choices, "stage_draft", **args)
    assert draft["items"][-1]["source_position"] == 4
    sorted_draft = _read(choices, "shuffle_draft", draft_ref=draft["draft_ref"], expected_revision=draft["revision"],
                         algorithm_name="NewestFirstShuffle", algorithm_params={"jitter": 1})
    assert [(item["source"], item["source_position"]) for item in sorted_draft["items"][:2]] == [
        ("live", 3), ("external", 4),
    ]


def test_external_gap_never_becomes_a_choice_or_relaxes_complete_orders(choices):
    _pair(choices)
    for source in (EXTERNAL, ARCHIVE, "target"):
        choices.api.rows[source][-1]["item"]["is_local"] = True
    external = _read(choices, "find_external_playlist", url=EXTERNAL)["tracks"]
    assert [item["position"] for item in external["items"]] == [1, 2]
    for tool in ("get_workshop", "list_archived_tracks"):
        page = _read(choices, tool, playlist_ref=choices.target)
        assert page["status"] == "unsupported" and not page["items"] and page["revision"] is None


@pytest.mark.parametrize("restriction", [{"is_playable": False}, {"restrictions": {}}, {"linked_from": _track(8)}])
def test_unavailable_imports_are_not_selectable_from_any_client(
    choices, monkeypatch, capsys, valid_token_info, restriction,
):
    choices.api.hits[1].update(restriction)
    choices.api.rows[EXTERNAL][1]["item"].update(restriction)
    with patch("raccoon.spotify.api.SpotifyHTTPClient", autospec=True) as http:
        http.return_value.get.return_value = {"tracks": {"items": choices.api.hits}}
        with serving(SpotifyAPI(valid_token_info)):
            search = choices.owner.post("/api/workshop/search", json={"query": QUERY})
    external = _load_external(choices, valid_token_info)
    assert search.status_code == 200 and search.json["more"]
    assert [row["uri"] for row in search.json["tracks"]] == [t["uri"] for i, t in enumerate(choices.api.hits) if i != 1]
    assert external.status_code == 200
    assert [row["source_position"] for row in external.json["tracks"]] == [1, 3]
    cli = cli_for(choices.app, choices.owner, monkeypatch, capsys)
    local = cli("playlist", "external", "--url", EXTERNAL)
    for page in (local, _read(choices, "find_external_playlist", url=EXTERNAL)):
        assert page["tracks"]["status"] == "ready"
        assert [row["position"] for row in page["tracks"]["items"]] == [1, 3]
    for page in (cli("track", "search", "--query", QUERY), _read(choices, "search_tracks", query=QUERY)):
        assert [t["position"] for t in page["items"]] == [1, *range(3, 11)]


def test_external_restriction_on_later_page_preserves_only_eligible_choices(choices, valid_token_info):
    choices.api.rows[EXTERNAL] = [_entry(i) for i in range(1, 23)]
    choices.api.rows[EXTERNAL][20]["item"]["linked_from"] = _track(8)
    web = _load_external(choices, valid_token_info)
    assert web.status_code == 200
    first = _read(choices, "find_external_playlist", url=EXTERNAL)["tracks"]
    second = _read(choices, "find_external_playlist", url=EXTERNAL, cursor=first["next_cursor"])["tracks"]
    positions = [item["position"] for item in first["items"] + second["items"]]
    assert positions == [*range(1, 21), 22] == [t["source_position"] for t in web.json["tracks"]]
    choices.api.rows[EXTERNAL][0]["item"]["is_playable"] = False
    current = _read(choices, "get_workshop", playlist_ref=choices.target)
    _read(choices, "stage_draft", playlist_ref=choices.target, expected_revision=current["revision"],
          edits=[{"op": "add", "external": {"url": EXTERNAL},
                  "occurrence_refs": [first["items"][0]["occurrence_ref"]]}], error="not_found")


def test_foreign_empty_listing_is_restricted_but_provider_denial_is_not_a_read(choices, monkeypatch):
    lookup = "find_external_playlist"

    def empty(*args, **kwargs):
        return {"offset": 0, "total": 0, "items": []}

    monkeypatch.setattr(choices.api, "get_playlist_items_raw", empty)
    blocked = _read(choices, lookup, url=EXTERNAL)
    assert blocked["tracks"]["status"] == "restricted" and not blocked["tracks"]["items"]
    choices.api.foreign.remove(EXTERNAL)
    _read(choices, lookup, url=EXTERNAL, error="unavailable")

    def denied(*args, **kwargs):
        raise SpotifyUserNotAllowed(SECRET)

    monkeypatch.setattr(choices.api, "get_playlist_items_raw", denied)
    _read(choices, lookup, url=EXTERNAL, error="not_found")


def test_external_position_ref_also_binds_the_observed_row(choices):
    def first():
        page = _read(choices, "find_external_playlist", url=EXTERNAL, limit=1)
        return page["tracks"]["items"][0]["occurrence_ref"]

    original = first()
    choices.api.rows[EXTERNAL][0] = _entry(2, D2)
    another_date = first()
    choices.api.rows[EXTERNAL][0] = _entry(5, D2)
    assert len({original, another_date, first()}) == 3


def test_provider_error_and_revocation_during_lookup_are_closed(choices, monkeypatch):
    def busy(**kwargs):
        raise SpotifyRateLimitError(SECRET, retry_after=7)

    monkeypatch.setattr(choices.api, "search_tracks", busy)
    failure = _read(choices, "search_tracks", query=QUERY, error="rate_limited")
    assert failure["retryable"] and failure["retry_after_s"] == 7

    def withdraw(**kwargs):
        revoke(choices.owner, choices.grant)
        return [_track(5)]

    monkeypatch.setattr(choices.api, "search_tracks", withdraw)
    response = rpc(choices.app, choices.token, "tools/call", {"name": "search_tracks", "arguments": {"query": QUERY}})
    assert response.status_code == 401
    _private(response.json)


def test_cli_generated_bindings_follow_the_same_guard_and_positions(choices, monkeypatch, capsys):
    _pair(choices)
    with choices.app.app_context():
        save(choices.workspace)
    cli = cli_for(choices.app, choices.owner, monkeypatch, capsys)
    playlist = cli("playlist", "resolve", "--url", URL)["playlist_ref"]
    current = cli("workshop", "get", "--playlist-ref", playlist, "--limit", "1")
    tail = cli("workshop", "get", "--playlist-ref", playlist, "--cursor", current["next_cursor"])
    assert tail["items"][1]["duplicate_of"] == 1
    archived = cli("archive", "list", "--playlist-ref", playlist, "--limit", "2")
    assert archived["items"][0]["position"] == 7
    snapshot = cli("snapshot", "list", "--playlist-ref", playlist)["items"][0]
    saved = cli("snapshot", "tracks", "--snapshot-ref", snapshot["snapshot_ref"], "--limit", "2")
    assert saved["revision"] == snapshot["revision"] and saved["next_cursor"]
    page = cli("track", "search", "--query", QUERY, "--limit", "2", "--offset", "5")
    assert page["items"][0]["position"] == 6 and page["next_offset"] == 7
    results = cli("playlist", "external", "--query", QUERY, "--limit", "1")
    external = cli("playlist", "external", "--playlist-ref", results["playlists"][0]["playlist_ref"])
    assert external["tracks"]["total"] == 3
    _private([current, tail, archived, saved, page, results, external])
