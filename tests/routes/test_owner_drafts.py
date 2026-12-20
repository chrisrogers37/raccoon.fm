"""Owner draft transport exercises with a read-only provider and no server-side session writes."""

import json

import pytest

from raccoon.models.agent_preview import AgentPreview
from raccoon.models.db import WorkshopSession
from tests.routes.test_mcp_writes import worker as worker
from tests.routes.test_owner_selections import ARCHIVE, EXTERNAL, QUERY, _pair, _read
from tests.routes.test_owner_selections import choices as choices


def _stage(choices, edits=None):
    base = _read(choices, "get_workshop", playlist_ref=choices.target)
    return _read(choices, "stage_draft", playlist_ref=choices.target, expected_revision=base["revision"],
                 edits=[] if edits is None else edits)


def _which(page):
    return {"draft_ref": page["draft_ref"], "expected_revision": page["revision"]}


def test_move_duplicate_and_remove_are_revision_bound(choices):
    opened = _stage(choices)
    edits = [{"op": "move", "position": 3, "to": 1}, {"op": "remove", "position": 2}]
    args = {**_which(opened), "playlist_ref": choices.target, "edits": edits}
    after = _read(choices, "stage_draft", **args)
    assert [item["source_position"] for item in after["items"]] == [3, 2]
    _read(choices, "stage_draft", error="review_changed", **args)
    one = _read(choices, "get_draft", draft_ref=opened["draft_ref"], limit=1)
    two = _read(choices, "get_draft", draft_ref=opened["draft_ref"], limit=1, cursor=one["next_cursor"])
    assert one["items"] + two["items"] == after["items"]
    with choices.app.app_context():
        sealed = AgentPreview.query.one().plan
        assert b"spotify:" not in sealed and not WorkshopSession.query.count()
    assert _read(choices, "discard_draft", **_which(after)) == {"status": "discarded"}
    _read(choices, "get_draft", draft_ref=opened["draft_ref"], error="not_found")


def test_catalog_external_and_archive_picks_are_resolved_by_the_server(choices):
    catalog = {"query": QUERY}
    item = _read(choices, "search_tracks", **catalog)["items"][4]
    external = {"url": EXTERNAL}
    src = _read(choices, "find_external_playlist", **external)["tracks"]["items"]
    added = _stage(choices, [
        {"op": "add", "catalog": catalog, "occurrence_refs": [item["occurrence_ref"]], "position": 1},
        {"op": "missing", "external": external, "occurrence_refs": [src[0]["occurrence_ref"]]},
        {"op": "merge", "external": external, "occurrence_refs": [src[1]["occurrence_ref"]]},
    ])
    assert [r["source"] for r in added["items"]] == ["catalog", "live", "live", "live", "external"]
    _pair(choices)
    archive = _read(choices, "list_archived_tracks", playlist_ref=choices.target)
    selected = [archive["items"][1]["occurrence_ref"]]
    page = _read(choices, "stage_archived", **_which(added), archive_revision=archive["revision"],
                 occurrence_refs=selected)
    assert page["archive_count"] == 1 and page["items"][-1]["source_position"] == 8
    ordered = _read(choices, "shuffle_draft", **_which(page), algorithm_name="NewestFirstShuffle",
                    algorithm_params={"jitter": 1})
    assert [(r["source"], r["source_position"]) for r in ordered["items"]] == [
        ("live", 3), ("live", 1), ("live", 2), ("external", 2), ("catalog", 5), ("archive", 8),
    ]
    assert "added_at" not in json.dumps(ordered)
    _read(choices, "stage_archived", **_which(ordered), archive_revision=archive["revision"],
          occurrence_refs=selected, error="invalid_input")
    _read(choices, "stage_draft", **_which(ordered), playlist_ref=choices.target,
          edits=[{"op": "add", "catalog": catalog, "occurrence_refs": selected}], error="not_found")


@pytest.mark.parametrize("source", ["archive", "inbox"])
@pytest.mark.parametrize("remove_source", [True, False])
def test_catalog_copy_does_not_inherit_a_removed_source_task(choices, source, remove_source):
    from raccoon.models.db import db
    from tests.routes.test_owner_inbox import _pending
    from tests.routes.test_owner_selections import _entry

    draft = _stage(choices)
    if source == "archive":
        _pair(choices)
        choices.api.rows[ARCHIVE] = [_entry(6)]
        page = _read(choices, "list_archived_tracks", playlist_ref=choices.target)
        draft = _read(choices, "stage_archived", **_which(draft), archive_revision=page["revision"],
                      occurrence_refs=[page["items"][0]["occurrence_ref"]])
    else:
        with choices.app.app_context():
            db.session.add(_pending(choices.workspace, 6))
            db.session.commit()
        page = _read(choices, "get_inbox", playlist_ref=choices.target)
        draft = _read(choices, "stage_pending", **_which(draft), inbox_revision=page["revision"], all=True)
    pick = _read(choices, "search_tracks", query=QUERY)["items"][6]
    with_copy = _read(choices, "stage_draft", **_which(draft), playlist_ref=choices.target,
                      edits=[{"op": "add", "catalog": {"query": QUERY}, "occurrence_refs": [pick["occurrence_ref"]]}])
    assert with_copy["items"][-1]["duplicate_of"] == 4
    if source == "archive":
        _read(choices, "stage_draft", **_which(with_copy), playlist_ref=choices.target,
              edits=[{"op": "remove", "position": 4 if remove_source else 5}], error="unsupported_change")
        assert _read(choices, "get_draft", draft_ref=with_copy["draft_ref"]) == with_copy
        return
    edited = _read(choices, "stage_draft", **_which(with_copy), playlist_ref=choices.target,
                   edits=[{"op": "remove", "position": 4 if remove_source else 5}])
    assert edited["items"][-1]["source"] == ("catalog" if remove_source else source)
    assert edited["archive_count"] == 0
    assert edited["pending_count"] == int(source == "inbox" and not remove_source)


def test_inbox_bulk_skips_staged_picks_but_repeated_individual_pick_is_invalid(choices):
    from raccoon.models.db import db
    from tests.routes.test_owner_inbox import _pending

    with choices.app.app_context():
        db.session.add_all([_pending(choices.workspace, i) for i in (6, 7, 8)])
        db.session.commit()
    inbox = _read(choices, "get_inbox", playlist_ref=choices.target)
    one = dict(inbox_revision=inbox["revision"], pending_refs=[inbox["items"][1]["pending_ref"]])
    first = _read(choices, "stage_pending", **_which(_stage(choices)), **one)
    _read(choices, "stage_pending", **_which(first), **one, error="invalid_input")
    bulk = _read(choices, "stage_pending", **_which(first), inbox_revision=inbox["revision"], all=True)
    assert bulk["pending_count"] == 3
    assert [r["source_position"] for r in bulk["items"][3:]] == [2, 1, 3]


@pytest.mark.parametrize("inbox_first", [True, False])
def test_shared_source_allows_only_local_promotion_with_an_archive_return(choices, inbox_first, monkeypatch):
    from raccoon.models.db import RaidPlaylistLink, db
    from tests.routes.test_owner_inbox import _pending
    from tests.routes.test_owner_selections import _entry

    _pair(choices)
    with choices.app.app_context():
        db.session.add_all([_pending(choices.workspace, 6),
                            RaidPlaylistLink(workspace_id=choices.workspace, target_playlist_id="target",
                                             raid_playlist_id=ARCHIVE)])
        db.session.commit()
    choices.api.rows[ARCHIVE] = [_entry(i) for i in range(6, 32)]

    def stage(draft, inbox, **kwargs):
        if inbox:
            page = _read(choices, "get_inbox", playlist_ref=choices.target)
            return _read(choices, "stage_pending", **_which(draft), inbox_revision=page["revision"],
                         all=True, **kwargs)
        page = _read(choices, "list_archived_tracks", playlist_ref=choices.target)
        return _read(choices, "stage_archived", **_which(draft), archive_revision=page["revision"],
                     occurrence_refs=[page["items"][0]["occurrence_ref"]], **kwargs)

    first = stage(_stage(choices), inbox_first)
    stage(first, not inbox_first, error="unsupported_change")
    assert _read(choices, "get_draft", draft_ref=first["draft_ref"]) == first
    choices.api.rows[ARCHIVE].pop(0)
    first = stage(_stage(choices), inbox_first)
    from raccoon.services import agent_grants, agent_playlist_targets

    locked = False
    lock = agent_grants.lock_current_grant
    fetch = choices.api.get_playlist_items_raw

    def fence(*args, **kwargs):
        nonlocal locked
        locked = True
        return lock(*args, **kwargs)

    def fetch_before_fence(*args, **kwargs):
        if locked:
            pytest.fail("a second provider session would contend with our workspace lock")
        return fetch(*args, **kwargs)

    if inbox_first:
        page = _read(choices, "list_archived_tracks", playlist_ref=choices.target)
        tool = "stage_archived"
        options = dict(archive_revision=page["revision"], occurrence_refs=[page["items"][0]["occurrence_ref"]])
    else:
        page = _read(choices, "get_inbox", playlist_ref=choices.target)
        tool, options = "stage_pending", dict(inbox_revision=page["revision"], all=True)
    monkeypatch.setattr(agent_grants, "lock_current_grant", fence)
    monkeypatch.setattr(agent_playlist_targets, "lock_current_grant", fence)
    monkeypatch.setattr(choices.api, "get_playlist_items_raw", fetch_before_fence)
    both = _read(choices, tool, **_which(first), **options)
    assert locked
    assert both["archive_count"] == both["pending_count"] == 1


@pytest.mark.parametrize("inbox_first", [True, False])
@pytest.mark.parametrize("linked", [False, True])
def test_distinct_inbox_overlap_checks_the_entire_archive_before_staging(choices, inbox_first, linked):
    from raccoon.models.db import RaidPlaylistLink, db
    from tests.routes.test_owner_inbox import _pending
    from tests.routes.test_owner_selections import _entry

    _pair(choices)
    with choices.app.app_context():
        db.session.add(_pending(choices.workspace, 6))
        if linked:
            db.session.add(RaidPlaylistLink(workspace_id=choices.workspace, target_playlist_id="target",
                                           raid_playlist_id=EXTERNAL))
            choices.api.foreign.discard(EXTERNAL)
        db.session.commit()
    choices.api.rows[ARCHIVE] = [_entry(6)] + [_entry(i) for i in range(7, 31)] + [_entry(6)]
    choices.api.rows[EXTERNAL] = [_entry(6)]
    page = _read(choices, "list_archived_tracks", playlist_ref=choices.target)
    inbox = _read(choices, "get_inbox", playlist_ref=choices.target)
    calls = [
        ("stage_pending", dict(inbox_revision=inbox["revision"], all=True)),
        ("stage_archived", dict(archive_revision=page["revision"], all=True)),
    ]
    if not inbox_first:
        calls.reverse()
    draft = _read(choices, calls[0][0], **_which(_stage(choices)), **calls[0][1])

    def pages():
        page = _read(choices, "get_draft", draft_ref=draft["draft_ref"])
        while cursor := page.pop("next_cursor"):
            yield page
            page = _read(choices, "get_draft", draft_ref=draft["draft_ref"], cursor=cursor)
        yield page

    before = list(pages())
    _read(choices, calls[1][0], **_which(draft), **calls[1][1], error="unsupported_change")
    assert list(pages()) == before


@pytest.mark.parametrize("change", ["pair", "revision", "during_read", "split_shared_source"])
def test_inbox_overlap_cannot_rebind_an_earlier_archive_pick(choices, monkeypatch, change):
    from raccoon.models.db import PlaylistPair, RaidPlaylistLink, db
    from tests.routes.test_owner_inbox import _pending
    from tests.routes.test_owner_selections import OTHER, _entry

    _pair(choices)
    choices.api.foreign.discard(OTHER)
    for playlist in (ARCHIVE, OTHER):
        choices.api.rows[playlist] = [_entry(6)]
    with choices.app.app_context():
        if change == "split_shared_source":
            db.session.add(RaidPlaylistLink(workspace_id=choices.workspace, target_playlist_id="target",
                                            raid_playlist_id=ARCHIVE))
            db.session.add(_pending(choices.workspace, 7))
        else:
            db.session.add(_pending(choices.workspace, 6))
        db.session.commit()
    inbox = _read(choices, "get_inbox", playlist_ref=choices.target)
    archive = _read(choices, "list_archived_tracks", playlist_ref=choices.target)
    first = _read(choices, "stage_archived", **_which(_stage(choices)), archive_revision=archive["revision"], all=True)

    def relink():
        with choices.app.app_context():
            PlaylistPair.query.one().archive_playlist_id = OTHER
            db.session.commit()

    if change in ("pair", "split_shared_source"):
        relink()
    elif change == "revision":
        choices.api.rows[ARCHIVE] = [_entry(6), _entry(7)]
    else:
        get = choices.api.get_playlist_items_raw

        def move_during_read(playlist, **kwargs):
            if playlist == ARCHIVE:
                relink()
            return get(playlist, **kwargs)

        monkeypatch.setattr(choices.api, "get_playlist_items_raw", move_during_read)
    _read(choices, "stage_pending", **_which(first), inbox_revision=inbox["revision"], all=True, error="review_changed")
    assert _read(choices, "get_draft", draft_ref=first["draft_ref"]) == first


def test_archive_bulk_uses_all_25_visible_positions_and_accepts_a_paged_pick(choices):
    from tests.routes.test_owner_selections import _entry

    _pair(choices)
    choices.api.rows[ARCHIVE] = [_entry(i) for i in range(30, 56)]
    args = {"playlist_ref": choices.target}
    first = _read(choices, "list_archived_tracks", **args, limit=20)
    last = _read(choices, "list_archived_tracks", **args, cursor=first["next_cursor"])
    assert [r["position"] for r in last["items"]] == [22, 23, 24, 25, 26]
    pick = last["items"][-1]["occurrence_ref"]
    selected = _read(choices, "stage_archived", **_which(_stage(choices)), archive_revision=first["revision"],
                     occurrence_refs=[pick])
    assert selected["items"][-1]["source_position"] == 26
    draft = _read(choices, "stage_archived", **_which(_stage(choices)), archive_revision=first["revision"], all=True)
    tail = _read(choices, "get_draft", draft_ref=draft["draft_ref"], cursor=draft["next_cursor"])
    assert draft["archive_count"] == 25 and draft["track_count"] == 28
    assert [r["source_position"] for r in draft["items"][3:] + tail["items"]] == list(range(26, 1, -1))


def test_archive_staging_refuses_ambiguous_or_already_present_individual_picks(choices):
    _pair(choices)
    draft = _stage(choices)
    page = _read(choices, "list_archived_tracks", playlist_ref=choices.target)
    assert page["items"][-1]["duplicate_of"] == page["items"][0]["position"]
    for selected in (page["items"][0], page["items"][-1]):
        _read(choices, "stage_archived", **_which(draft), archive_revision=page["revision"],
              occurrence_refs=[selected["occurrence_ref"]], error="unsupported_change")
    choices.api.rows[ARCHIVE] = [choices.api.rows["target"][0]]
    fresh = _read(choices, "list_archived_tracks", playlist_ref=choices.target)
    _read(choices, "stage_archived", **_which(draft), archive_revision=fresh["revision"],
          occurrence_refs=[fresh["items"][0]["occurrence_ref"]], error="unsupported_change")
    assert _read(choices, "get_draft", draft_ref=draft["draft_ref"]) == draft
    both = {"all": True, "occurrence_refs": [fresh["items"][0]["occurrence_ref"]]}
    for invalid in ({}, {"all": False}, {"all": 1}, both):
        _read(choices, "stage_archived", **_which(draft), archive_revision=fresh["revision"],
              error="invalid_input", **invalid)
    bulk = _read(choices, "stage_archived", **_which(draft), archive_revision=fresh["revision"], all=True)
    assert bulk["items"] == draft["items"] and bulk["archive_count"] == 1


def test_newest_first_keeps_undated_catalog_additions_after_dated_copies(choices):
    catalog = {"query": QUERY}
    picks = _read(choices, "search_tracks", **catalog)["items"][3:5]
    draft = _stage(choices, [{"op": "add", "catalog": catalog, "position": 1,
                              "occurrence_refs": [p["occurrence_ref"] for p in picks]}])
    result = _read(choices, "shuffle_draft", **_which(draft), algorithm_name="NewestFirstShuffle",
                   algorithm_params={"jitter": 1})
    assert [(r["source"], r["source_position"]) for r in result["items"]] == [
        ("live", 3), ("live", 1), ("live", 2), ("catalog", 4), ("catalog", 5),
    ]


def test_inbox_preserves_structured_primary_artist_and_rejects_ambiguous_legacy_label(choices, monkeypatch):
    from raccoon.models.db import PendingRaidTrack, db
    from raccoon.services.operations.executors.collect_storage import stage_pending
    from raccoon.shuffle_algorithms.artist_spacing import ArtistSpacingShuffle
    from tests.routes.test_owner_selections import _track

    names = ["Private, Artist", "Guest"]
    with choices.app.app_context():
        stage_pending(db.session, choices.workspace, "target", [{**_track(8), "artists": names, "name": "Track"}])
        db.session.commit()
        pending = PendingRaidTrack.query.one()
        assert pending.to_dict()["track_artists"] == ", ".join(names)
        assert pending.to_dict()["track_artist_names"] == names

    def stage():
        page = _read(choices, "get_inbox", playlist_ref=choices.target)
        return _read(choices, "stage_pending", **_which(_stage(choices)), inbox_revision=page["revision"], all=True)

    choices.api.rows["target"][0]["item"]["artists"] = [{"name": names[0]}]
    original = ArtistSpacingShuffle.shuffle_indices

    def check(algorithm, tracks, **kwargs):
        assert tracks[0]["artists"] == tracks[-1]["artists"]
        assert names[0] not in json.dumps(tracks)
        return original(algorithm, tracks, **kwargs)

    monkeypatch.setattr(ArtistSpacingShuffle, "shuffle_indices", check)
    _read(choices, "shuffle_draft", **_which(stage()), algorithm_name="ArtistSpacingShuffle")
    with choices.app.app_context():
        PendingRaidTrack.query.one().track_artist_names = None
        db.session.commit()
    old = stage()
    _read(choices, "shuffle_draft", **_which(old), algorithm_name="ArtistSpacingShuffle", error="unsupported_order")
    assert _read(choices, "get_draft", draft_ref=old["draft_ref"]) == old


def test_album_sequence_joins_imports_to_matching_live_groups_privately(choices, monkeypatch):
    from raccoon.models.db import db
    from tests.routes.test_owner_inbox import _pending
    from tests.routes.test_owner_selections import SECRET, _entry

    # Freeze only the album permutation. Album grouping still runs in the real sampler.
    monkeypatch.setattr("raccoon.shuffle_algorithms.album_sequence.random.shuffle", lambda _: None)
    first = {"name": SECRET}
    for i in (0, 2):
        choices.api.rows["target"][i]["item"]["album"] = first
    choices.api.hits[4]["album"] = first
    choices.api.rows[EXTERNAL] = [_entry(50)]
    choices.api.rows[ARCHIVE] = [_entry(51)]
    choices.api.rows[ARCHIVE][0]["item"]["album"] = first
    _pair(choices)
    with choices.app.app_context():
        pending = _pending(choices.workspace, 52)
        pending.track_album = SECRET
        pending.track_artists = SECRET
        db.session.add(pending)
        db.session.commit()
    item = _read(choices, "search_tracks", query=QUERY)["items"][4]
    src = _read(choices, "find_external_playlist", url=EXTERNAL)["tracks"]["items"][0]
    added = _stage(choices, [
        {"op": "add", "external": {"url": EXTERNAL}, "occurrence_refs": [src["occurrence_ref"]]},
        {"op": "add", "catalog": {"query": QUERY}, "occurrence_refs": [item["occurrence_ref"]]},
    ])
    archive = _read(choices, "list_archived_tracks", playlist_ref=choices.target)
    archived = _read(choices, "stage_archived", **_which(added), archive_revision=archive["revision"],
                     occurrence_refs=[archive["items"][0]["occurrence_ref"]])
    inbox = _read(choices, "get_inbox", playlist_ref=choices.target)
    staged = _read(choices, "stage_pending", **_which(archived), inbox_revision=inbox["revision"], all=True)
    grouped = _read(choices, "shuffle_draft", **_which(staged), algorithm_name="AlbumSequenceShuffle")
    assert [(r["source"], r["source_position"]) for r in grouped["items"]] == [
        ("live", 1), ("live", 3), ("catalog", 5), ("archive", 1), ("inbox", 1),
        ("live", 2), ("external", 1),
    ]
    assert "album" not in json.dumps(grouped)

    # Every addition shares the live primary artist in this fixture, across all four selection paths.
    from raccoon.shuffle_algorithms.artist_spacing import ArtistSpacingShuffle

    original = ArtistSpacingShuffle.shuffle_indices
    checked = []

    def observe(self, tracks, **kwargs):
        checked.append([self._get_artist_name(t) for t in tracks])
        return original(self, tracks, **kwargs)

    monkeypatch.setattr(ArtistSpacingShuffle, "shuffle_indices", observe)
    spaced = _read(choices, "shuffle_draft", **_which(grouped), algorithm_name="ArtistSpacingShuffle")
    assert len(checked) == 1 and len(checked[0]) == 7 and len(set(checked[0])) == 1
    assert SECRET not in checked[0] and "Unknown" not in checked[0]
    assert SECRET not in json.dumps(spaced) and "artist_group" not in json.dumps(spaced)


@pytest.mark.parametrize("algorithm", ["NewestFirstShuffle", "ArtistSpacingShuffle", "AlbumSequenceShuffle"])
def test_order_only_saved_additions_require_fresh_details_for_sorting(choices, algorithm):
    _grant(choices)
    choice = _read(choices, "search_tracks", query=QUERY)["items"][5]
    draft = _stage(choices, [{"op": "add", "catalog": {"query": QUERY}, "occurrence_refs": [choice["occurrence_ref"]]}])
    saved = _apply(choices, _write(choices, "preview_saved_draft", **_which(draft), name="Private"))
    edit = {"op": "load", "session_ref": saved["session_ref"], "expected_revision": saved["revision"]}
    loaded = _stage(choices, [edit])
    _read(choices, "shuffle_draft", **_which(loaded), algorithm_name=algorithm, error="unsupported_order")
    _read(choices, "shuffle_draft", **_which(loaded), algorithm_name="BasicShuffle")


def test_saved_addition_with_exact_primary_artist_can_be_spaced_after_reload(choices):
    from raccoon.models.db import db
    from raccoon.services.workshop_draft_identity import valid_map

    _grant(choices)
    choice = _read(choices, "search_tracks", query=QUERY)["items"][5]
    draft = _stage(choices, [{"op": "add", "catalog": {"query": QUERY}, "occurrence_refs": [choice["occurrence_ref"]]}])
    saved = _apply(choices, _write(choices, "preview_saved_draft", **_which(draft), name="Private"))
    session = WorkshopSession.query.one()
    label = {"name": "Private track", "artists": ["Private artist"], "primary_exact": True}
    mapping = {**session.occurrence_map, "additions": {"3": label}}
    uris = json.loads(session.track_uris_json)
    assert valid_map(mapping, uris)
    assert not valid_map({**mapping, "additions": {"3": {**label, "artists": []}}}, uris)
    session.occurrence_map = mapping
    db.session.commit()
    ref = saved["session_ref"]
    revision = _read(choices, "get_saved_draft", session_ref=ref)["revision"]
    loaded = _stage(choices, [{"op": "load", "session_ref": ref, "expected_revision": revision}])
    spaced = _read(choices, "shuffle_draft", **_which(loaded), algorithm_name="ArtistSpacingShuffle")
    assert len(spaced["items"]) == 4 and "Private" not in json.dumps(spaced)


def test_shuffle_uses_original_positions_and_rejects_live_drift(choices):
    opened = _stage(choices)
    result = _read(choices, "shuffle_draft", **_which(opened), algorithm_name="NewestFirstShuffle",
                   algorithm_params={"jitter": 1})
    assert result["items"][0]["source_position"] == 3
    assert result["revision"] != opened["revision"]
    choices.api.snap += "changed"
    _read(choices, "stage_draft", **_which(result), playlist_ref=choices.target,
          edits=[{"op": "remove", "position": 1}], error="review_changed")
    _read(choices, "discard_draft", **_which(result))


def test_cli_workshop_has_same_private_grammar(choices, monkeypatch, capsys):
    from tests.routes.test_owner_routines import cli_for

    cli = cli_for(choices.app, choices.owner, monkeypatch, capsys)
    from tests.routes.test_owner_selections import URL

    ref = cli("playlist", "resolve", "--url", URL)["playlist_ref"]
    live = cli("workshop", "get", "--playlist-ref", ref)
    edits = [{"op": "move", "position": 3, "to": 1}]
    staged = cli("draft", "stage", "--playlist-ref", ref, "--expected-revision", live["revision"],
                 "--edits", json.dumps(edits))
    assert [row["source_position"] for row in staged["items"]] == [3, 1, 2]
    assert cli("draft", "get", "--draft-ref", staged["draft_ref"]) == staged
    _read(choices, "get_draft", draft_ref=staged["draft_ref"], error="not_found")


def _grant(choices):
    from tests.routes.test_agent_confirmed_changes import set_write

    set_write(choices.owner, choices.grant, True)


def _write(choices, tool, **args):
    from tests.routes.test_mcp_read_tools import call
    from tests.routes.test_owner_selections import _private

    reply = call(choices.app, choices.token, tool, args)
    _private(reply)
    assert reply["ok"], reply
    return reply["data"]


def _apply(choices, preview):
    args = {"preview_ref": preview["preview_ref"], "confirmed": True}
    receipt = _write(choices, "apply_preview", **args)
    assert receipt == _write(choices, "apply_preview", **args)
    return receipt


def test_session_lifecycle_preserves_exact_preview_and_quota(choices):
    _grant(choices)
    draft = _stage(choices, [{"op": "remove", "position": 3}])
    preview = _write(choices, "preview_saved_draft", **_which(draft), name="Night")
    listing = {"playlist_ref": choices.target}
    assert _read(choices, "list_saved_drafts", **listing)["items"] == []
    created = _apply(choices, preview)
    assert created["status"] == "applied" and created["track_count"] == 2
    selected = {"session_ref": created["session_ref"]}
    first = _read(choices, "get_saved_draft", **selected)
    assert not first["removed_identity"] and first["track_count"] == 2 and "Night" not in json.dumps(first)
    assert len(_read(choices, "list_saved_drafts", **listing)["items"]) == 1
    renamed = _apply(choices, _write(choices, "preview_saved_draft_edit", **selected,
                                     expected_revision=created["revision"], name="Day"))
    assert renamed["revision"] != created["revision"]
    assert _apply(choices, _write(choices, "preview_saved_draft_delete", **selected,
                                  expected_revision=renamed["revision"]))["status"] == "applied"
    assert not _read(choices, "list_saved_drafts", **listing)["items"]


def test_saved_draft_rechecks_revision_after_last_provider_read(choices, monkeypatch):
    from uuid import uuid4

    from raccoon.models import db
    from raccoon.services import agent_grants

    _grant(choices)
    saved = _apply(choices, _write(choices, "preview_saved_draft", **_which(_stage(choices)), name="Night"))
    summary = choices.api.get_playlist_summary
    lock = agent_grants.lock_current_grant
    events = []

    def concurrent_edit(*args, **kwargs):
        events.append("provider")
        metadata = summary(*args, **kwargs)
        WorkshopSession.query.one().revision = str(uuid4())
        db.session.flush()
        return metadata

    def record_lock(*args, **kwargs):
        events.append("lock")
        return lock(*args, **kwargs)

    monkeypatch.setattr(choices.api, "get_playlist_summary", concurrent_edit)
    monkeypatch.setattr(agent_grants, "lock_current_grant", record_lock)
    monkeypatch.setattr("raccoon.services.agent_playlist_targets.lock_current_grant", record_lock)
    _read(choices, "get_saved_draft", session_ref=saved["session_ref"], error="review_changed")
    assert events[:2] == ["provider", "lock"]


def test_save_cannot_use_edited_or_discarded_version(choices):
    from tests.routes.test_mcp_read_tools import call

    _grant(choices)
    draft = _stage(choices)
    preview = _write(choices, "preview_saved_draft", **_which(draft), name="Test")
    newer = _read(choices, "stage_draft", **_which(draft), playlist_ref=choices.target,
                  edits=[{"op": "move", "position": 2, "to": 3}])
    result = call(choices.app, choices.token, "apply_preview",
                  {"preview_ref": preview["preview_ref"], "confirmed": True})
    assert result["error"]["code"] == "review_changed"
    _read(choices, "discard_draft", **_which(newer))
    assert not _read(choices, "list_saved_drafts", playlist_ref=choices.target)["items"]


def test_draft_ref_cannot_be_applied_as_a_review(choices):
    from tests.routes.test_mcp_read_tools import call

    _grant(choices)
    draft = _stage(choices)
    result = call(choices.app, choices.token, "apply_preview",
                  {"preview_ref": draft["draft_ref"], "confirmed": True})
    assert result["error"]["code"] == "not_found"
    assert _read(choices, "get_draft", draft_ref=draft["draft_ref"]) == draft


def test_editable_picker_rechecks_collaboration_for_live_workshop_and_each_edit(choices):
    api = choices.api
    visible = [api.get_playlist_summary(EXTERNAL)]
    api.get_current_user_playlists = lambda: visible
    playlist = _read(choices, "list_playlists")["items"][0]["playlist_ref"]
    live = _read(choices, "get_workshop", playlist_ref=playlist)
    assert live["total"] == 3
    draft = _read(choices, "stage_draft", playlist_ref=playlist, expected_revision=live["revision"], edits=[])
    visible.clear()
    _read(choices, "get_workshop", playlist_ref=playlist, error="not_found")
    _read(choices, "stage_draft", playlist_ref=playlist, **_which(draft), edits=[], error="not_found")


@pytest.mark.parametrize("draft_source", [False, True])
def test_snapshot_of_editable_collaboration_rechecks_membership_before_provider_access(choices, draft_source, worker):
    _grant(choices)
    api = choices.api
    visible = [api.get_playlist_summary(EXTERNAL)]
    api.get_current_user_playlists = lambda: visible
    api.get_playlist = lambda target, **kwargs: api.get_playlist_summary(target, include_revision=True)
    playlist = _read(choices, "list_playlists")["items"][0]["playlist_ref"]
    args = {"playlist_ref": playlist}
    assert _read(choices, "list_snapshots", **args)["items"] == []
    if draft_source:
        current = _read(choices, "get_workshop", **args)
        draft = _read(choices, "stage_draft", **args, expected_revision=current["revision"],
                      edits=[{"op": "remove", "position": 3}])
        args.update(_which(draft))
    create = _write(choices, "preview_snapshot_create", **args)
    visible.clear()
    _read(choices, "apply_preview", preview_ref=create["preview_ref"], confirmed=True, error="not_found")
    visible.append(api.get_playlist_summary(EXTERNAL))
    saved = _apply(choices, create)
    assert saved["track_count"] == (2 if draft_source else 3)
    assert len(_read(choices, "list_snapshots", playlist_ref=playlist)["items"]) == 1
    selection = {"snapshot_ref": saved["snapshot_ref"], "expected_revision": saved["revision"]}
    assert _read(choices, "list_snapshot_tracks", snapshot_ref=saved["snapshot_ref"])["total"] == saved["track_count"]
    api.rows[EXTERNAL] = api.rows[EXTERNAL][:1]
    restore = _write(choices, "preview_snapshot_restore", **selection)
    assert restore["changes_spotify"]
    visible.clear()
    _read(choices, "apply_preview", preview_ref=restore["preview_ref"], confirmed=True, error="not_found")
    _read(choices, "preview_snapshot_restore", **selection, error="not_found")
    # The saved copy belongs to the workspace even after losing editor access.
    assert _apply(choices, _write(choices, "preview_snapshot_delete", **selection))["deleted_count"] == 1


def test_late_picker_draft_has_its_own_expiry(choices, monkeypatch):
    from types import SimpleNamespace

    from raccoon.services import agent_playlist_targets as targets

    timestamp = targets.time.time()
    clock = SimpleNamespace(time=lambda: timestamp)
    monkeypatch.setattr(targets, "time", clock)
    timestamp += targets.TTL_SECONDS - 15
    opened = _stage(choices)
    timestamp += 25
    _read(choices, "get_workshop", playlist_ref=choices.target, error="not_found")
    after = _read(choices, "stage_draft", **_which(opened), playlist_ref=opened["playlist_ref"],
                  edits=[{"op": "move", "position": 1, "to": 3}])
    assert after["revision"] != opened["revision"]


def test_saved_draft_keeps_the_selected_duplicate_across_rename_and_rejects_a_changed_baseline(choices):
    _grant(choices)
    original = _stage(choices, [{"op": "remove", "position": 1}])
    preview = _write(choices, "preview_saved_draft", **_which(original), name="Night")
    assert preview["saves_copy_identity"]
    receipt = _apply(choices, preview)
    session = WorkshopSession.query.one()
    mapping = session.occurrence_map
    assert mapping["sources"] == [1, 2] and mapping["snapshot_id"] is None
    selected = {"session_ref": receipt["session_ref"], "expected_revision": receipt["revision"]}
    renamed = _apply(choices, _write(choices, "preview_saved_draft_edit", **selected, name="Day"))
    assert WorkshopSession.query.one().occurrence_map == mapping
    edit = {"op": "load", **selected, "expected_revision": renamed["revision"]}
    loaded = _stage(choices, [edit])
    assert [item["source_position"] for item in loaded["items"]] == [2, 3]
    choices.api.rows["target"][2]["added_at"] = "2025-02-21T12:00:00Z"
    live = _read(choices, "get_workshop", playlist_ref=choices.target)
    _read(choices, "stage_draft", playlist_ref=choices.target, expected_revision=live["revision"],
          edits=[edit], error="review_changed")


def test_load_legacy_session_matches_only_unambiguous_copies_and_checks_revision(choices):
    _grant(choices)
    original = _stage(choices, [{"op": "remove", "position": 3}])
    receipt = _apply(choices, _write(choices, "preview_saved_draft", **_which(original), name="Night"))
    from raccoon.models.db import db

    # Simulate a saved browser session from before occurrence maps.
    WorkshopSession.query.one().occurrence_map = None
    db.session.commit()
    item = _read(choices, "list_saved_drafts", playlist_ref=choices.target)["items"][0]
    receipt = {**receipt, "revision": item["revision"]}
    edit = {"op": "load", "session_ref": receipt["session_ref"], "expected_revision": receipt["revision"]}
    workshop = _read(choices, "get_workshop", playlist_ref=choices.target)
    _read(choices, "stage_draft", playlist_ref=choices.target, expected_revision=workshop["revision"],
          edits=[edit], error="ambiguous_copy")
    choices.api.rows["target"].pop()
    loaded = _stage(choices, [edit])
    assert [r["source_position"] for r in loaded["items"]] == [1, 2]
    _apply(choices, _write(choices, "preview_saved_draft_edit", session_ref=receipt["session_ref"],
                           expected_revision=receipt["revision"], name="Earlier order"))
    _read(choices, "stage_draft", **_which(loaded), playlist_ref=choices.target, edits=[edit], error="review_changed")


def test_repeat_selections_share_one_fresh_page_per_normalized_window_per_draft(choices):
    catalog = {"query": QUERY}
    hit = _read(choices, "search_tracks", **catalog)["items"][0]["occurrence_ref"]
    other = _read(choices, "search_tracks", **catalog, offset=1)["items"][0]["occurrence_ref"]
    external = {"url": EXTERNAL}
    picks = _read(choices, "find_external_playlist", **external)["tracks"]["items"]
    edits = [
        {"op": "add", "catalog": catalog, "occurrence_refs": [hit]},
        {"op": "add", "external": external, "occurrence_refs": [picks[0]["occurrence_ref"]]},
        {"op": "add", "catalog": {"query": f" {QUERY} ", "offset": 0}, "occurrence_refs": [hit, hit]},
        {"op": "add", "external": {**external, "limit": 20}, "occurrence_refs": [picks[1]["occurrence_ref"]]},
        {"op": "add", "catalog": {**catalog, "offset": 1}, "occurrence_refs": [other]},
    ]
    api = choices.api
    api.searches.clear()
    api.pages.clear()
    draft = _stage(choices, edits)
    assert [item["source_position"] for item in draft["items"][3:]] == [1, 1, 1, 1, 2, 2]
    assert api.searches == [(QUERY, 0, 10, True), (QUERY, 1, 10, True)]
    assert [p for p in api.pages if p[0] == EXTERNAL] == [(EXTERNAL, 0, 3)]

    args = {**_which(draft), "playlist_ref": choices.target}
    invalid = {**edits[2], "occurrence_refs": [other]}
    _read(choices, "stage_draft", **args, edits=[edits[0], invalid], error="not_found")
    assert len(api.searches) == 3
    api.hits.reverse()
    _read(choices, "stage_draft", **args, edits=[edits[0]], error="not_found")
    assert len(api.searches) == 4
    assert _read(choices, "get_draft", draft_ref=draft["draft_ref"]) == draft


@pytest.mark.parametrize("separators", [None, (",", ":")])
def test_batch_budget_matches_cli_and_mcp_at_full_unicode_boundary(choices, capsys, monkeypatch, tmp_path, separators):
    from tests.routes.test_owner_routines import cli_for
    from tests.routes.test_owner_selections import URL

    def compact(body):
        return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()

    query = {"query": 'café "mix" 🎧', "limit": 2}
    cli = cli_for(choices.app, choices.owner, monkeypatch, capsys)
    ref = cli("playlist", "resolve", "--url", URL)["playlist_ref"]
    revision = cli("workshop", "get", "--playlist-ref", ref)["revision"]
    cli_items = cli("track", "search", "--query", query["query"], "--limit", "2")["items"]
    mcp_revision = _read(choices, "get_workshop", playlist_ref=choices.target)["revision"]
    mcp_items = _read(choices, "search_tracks", **query)["items"]
    choices.api.searches.clear()

    def batch(target, version, items):
        refs = [item["occurrence_ref"] for item in items]
        edits = [{"op": "add", "catalog": dict(query), "occurrence_refs": refs} for _ in range(50)]
        body = {"playlist_ref": target, "expected_revision": version, "edits": edits}
        # Harmless trailing spaces exercise the exact byte limit before search normalization.
        remaining = 8192 - len(compact(body))
        for i in range(remaining):
            edits[i % len(edits)]["catalog"]["query"] += " "
        assert len(compact(body)) == 8192
        return body

    args = batch(ref, revision, cli_items)
    path = tmp_path / "edits.json"
    path.write_bytes(compact(args["edits"]))
    staged = cli("draft", "stage", "--playlist-ref", ref, "--expected-revision", revision,
                 "--edits-file", str(path))

    def rpc(arguments):
        params = {"name": "stage_draft", "arguments": arguments, "_meta": {"progressToken": 123}}
        # JSON-RPC metadata and escaped Unicode need wire space beyond the normalized arguments.
        document = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        data = json.dumps(document, ensure_ascii=True, separators=separators).encode()
        assert len(data) > 8192
        response = choices.app.test_client().post("/mcp", data=data, content_type="application/json",
                                                  headers={"Authorization": f"Bearer {choices.token}"})
        assert response.status_code == 200
        return response.json["result"]["structuredContent"]

    other = batch(choices.target, mcp_revision, mcp_items)
    result = rpc(other)["data"]
    assert staged["track_count"] == result["track_count"] == 103
    assert staged["items"] == result["items"]
    other["edits"][0]["catalog"]["query"] += " "
    assert rpc(other)["error"]["code"] == "invalid_input"
    assert choices.api.searches == [(query["query"], 0, 2, True)] * 2


def test_unframed_request_cannot_exceed_wire_budget(choices):
    from raccoon.services.agent_read import MAX_WIRE_BYTES
    from tests.routes.test_cli_oauth import issue

    token = issue(choices.app, choices.owner)["access_token"]
    for path, bearer in (("/api/owner/v1/playlists/list", token), ("/mcp", choices.token)):
        response = choices.app.test_client().post(
            path, data=b"{}" + b" " * (MAX_WIRE_BYTES - 1), content_type="application/json",
            headers={"Authorization": f"Bearer {bearer}"},
            environ_overrides={"wsgi.input_terminated": True, "CONTENT_LENGTH": ""},
        )
        if path == "/mcp":
            assert response.status_code == 413 and response.json["error"]["code"] == -32600
        else:
            assert response.status_code == 400 and response.json["error"]["code"] == "invalid_input"


def test_named_session_copy_map_matches_the_browser_and_rejects_tampered_positions():
    from pathlib import Path
    from types import SimpleNamespace

    from raccoon.services.workshop_draft_identity import matches_map, occurrence_map

    vectors = Path(__file__).parents[1] / "fixtures/workshop_draft_identity.json"
    for case in json.loads(vectors.read_text()):
        observed = SimpleNamespace(
            track_uris=[f"spotify:track:{i:022d}" for i in (1, 2, 1)],
            track_added_at=["2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", case["date"]],
            snapshot_id="snapshot-2",
        )
        order = observed.track_uris[:2]
        mapping = occurrence_map("p", observed, order, [2, 1])
        assert mapping["fingerprint"] == case["expected"] and mapping["snapshot_id"] == case["snapshot"]
        assert matches_map(mapping, "p", observed, order)
        assert not matches_map({**mapping, "sources": [0, 1]}, "p", observed, order)
        assert not matches_map({**mapping, "sources": [True, 1]}, "p", observed, order)
        observed.snapshot_id = "another"
        assert matches_map(mapping, "p", observed, order) == (case["snapshot"] is None)
