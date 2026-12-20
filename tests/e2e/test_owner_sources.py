"""Stage privately, settle both playlists for direct operations and verify source-only cleanup."""

from playwright.sync_api import expect

from tests.e2e.conftest import APP
from tests.e2e.owner_clients import SURFACES, Owner
from tests.e2e.test_live_operation_outcomes import SOURCE, TARGET, _collection
from tests.e2e.test_owner_copies import _draft_version
from tests.e2e.test_owner_setup import BASE
from tests.e2e.test_pages import Visit
from tests.e2e.test_pages import browser as browser
from tests.e2e.test_playlist_workspace import _close_tool, _open_tool, _panel, _rows, _uris
from tests.e2e.test_queued_direct_operations import complete
from tests.e2e.test_queued_routine_operations import _executions
from tests.e2e.test_workshop_source_recovery import ARCHIVE, _pair, _save


def stage_in_browser(browser, alice, title, before, selected):
    view = Visit(browser, "desktop")
    try:
        view.context.add_cookies([{"name": c.name, "value": c.value, "url": APP} for c in alice.http.cookies])
        page = view.page
        page.goto(APP + f"/workshop/{TARGET}", wait_until="networkidle")
        _open_tool(page, title)
        _panel(page).get_by_role("button", name="Add all to draft", exact=True).click()
        _close_tool(page)
        expect(_rows(page)).to_have_count(len(before) + len(selected))
        assert _uris(page) == before + selected
        assert not view.problems
    finally:
        view.close()


def _check_staged(owner, page, previous_count, source, count):
    # Archive displays its newest (last) entry first. Inbox is already newest first.
    positions = range(count, 0, -1) if source == "archive" else range(1, count + 1)
    rows = list(page["items"])
    while page["next_cursor"]:
        page = owner("draft get", draft_ref=page["draft_ref"], cursor=page["next_cursor"])
        assert page["items"]
        rows.extend(page["items"])
        assert len(rows) <= previous_count + count
    assert [(row["source"], row["source_position"]) for row in rows] == [
        *[("live", i + 1) for i in range(previous_count)], *[(source, pos) for pos in positions]
    ]
    ordered = owner("draft shuffle", **_draft_version(page), algorithm_name="NewestFirstShuffle",
                    algorithm_params={"jitter": 1})
    tail = list(ordered["items"])
    while ordered["next_cursor"]:
        ordered = owner("draft get", draft_ref=ordered["draft_ref"], cursor=ordered["next_cursor"])
        assert ordered["items"]
        tail.extend(ordered["items"])
        assert len(tail) <= len(rows)
    assert len(tail) == len(rows)
    assert [(row["source"], row["source_position"]) for row in tail[-count:]] == [
        (source, pos) for pos in positions
    ]


def draft(call, ref):
    initial = call("workshop get", playlist_ref=ref)
    staged = call("draft stage", playlist_ref=ref, expected_revision=initial["revision"], edits=[])
    return _draft_version(staged)


@SURFACES
def test_inbox(alice, fake, owner, surface, request, record_property):
    collection = _collection(alice)
    before = fake.uris(TARGET)
    web = surface == "web"
    ref = None if web else owner.playlist(TARGET)

    def run(action, endpoint):
        previous = _executions()
        start = fake.playlist(TARGET), fake.playlist(collection)
        if web:
            kind = {"collect": "raid", "add": "drip", "collect_and_add": "raid_and_drip"}[action]
            context = alice.ok("post", BASE + "/live-context", json={"kind": kind})["context"]
            assert context["steps"] == kind.split("_and_")
            assert _executions() == previous and start == (fake.playlist(TARGET), fake.playlist(collection))
            complete(alice, "/api" + BASE + "/" + endpoint, key=endpoint,
                     json={"reviewed_scope": context["review_binding"]["scope"]})
        else:
            view = owner("setup get", playlist_ref=ref)
            preview = owner("collection run", playlist_ref=ref, action=action, expected_revision=view["revision"])
            assert not preview["changes_schedule"]
            assert _executions() == previous and start == (fake.playlist(TARGET), fake.playlist(collection))
            owner.execute(alice, preview)
        assert len(_executions().keys() - previous.keys()) == 1
        assert not alice.ok("get", "/routines")["routines"]

    run("collect", "raid-now")
    collected = fake.uris(collection)
    assert len(collected) == len(set(collected)) == 5 and fake.uris(TARGET) == before
    assert set(collected) <= set(fake.uris(SOURCE)) - set(before)
    pending = BASE + "/pending-raids"
    tracks = alice.ok("get", pending)["tracks"]
    assert sorted(t["track_uri"] for t in tracks) == sorted(collected)
    if web:
        group, = alice.ok("get", "/inbox")["destinations"]
        assert group["target_playlist_id"] == TARGET and group["pending_count"] == len(tracks)
        assert [row["id"] for row in group["tracks"]] == [row["id"] for row in tracks[:3]]
        assert alice.ok("get", pending)["tracks"] == tracks
        stage_in_browser(request.getfixturevalue("browser"), alice, "Inbox", before,
                         [track["track_uri"] for track in tracks])
    else:
        group, = owner("inbox list")["items"]
        assert group["pending_count"] == len(tracks) and len(group["newest"]) == 3
        args = {"inbox_ref": group["inbox_ref"]}
        page = owner("inbox get", **args, limit=2)
        rows = page["items"] + owner("inbox get", **args, cursor=page["next_cursor"])["items"]
        assert len(rows) == 5 and owner("inbox get", playlist_ref=ref)["items"] == rows
        assert group["newest"] == rows[:3] and len({row["pending_ref"] for row in rows}) == len(tracks)
        stage = owner("inbox stage", **draft(owner, ref), inbox_revision=page["revision"], all=True)
        assert stage["pending_count"] == 5 and stage["track_count"] == len(before) + 5
        _check_staged(owner, stage, len(before), "inbox", 5)
    assert alice.ok("get", pending)["tracks"] == tracks
    assert fake.uris(TARGET) == before and fake.uris(collection) == collected
    for journey in ("S17", "S18", "S20"):
        record_property("owner." + journey, "verified_result")
    if web:
        link = alice.ok("get", BASE + "/raid-status")["raid_status"]["raid_link"]
        path = "/api" + pending + "/dismiss"
        review = {"track_uris": [tracks[0]["track_uri"]], "collection": {"id": link["id"], "playlist_id": collection}}
        body = {"track_ids": [tracks[0]["id"]], "reviewed_selection": review}
        previous = _executions()
        stale = {**body, "reviewed_selection": {**review, "track_uris": [tracks[1]["track_uri"]]}}
        assert alice.post(path, headers={"Idempotency-Key": "stale"}, json=stale).status_code == 409
        assert _executions() == previous and alice.ok("get", pending)["tracks"] == tracks
        complete(alice, path, key="dismiss", json=body)
        assert alice.ok("get", pending)["tracks"] == tracks[1:]
    else:
        chosen = [rows[0]["pending_ref"]]
        review = owner("inbox dismiss", **args, expected_revision=page["revision"], pending_refs=chosen)
        assert review["dismiss_count"] == 1
        owner.execute(alice, review)
        assert owner("inbox get", **args)["items"] == rows[1:]
    remaining = alice.ok("get", pending)["tracks"]
    assert remaining == tracks[1:] and fake.uris(TARGET) == before
    assert sorted(fake.uris(collection)) == sorted(t["track_uri"] for t in remaining)
    record_property("owner.S19", "verified_effect")
    for action, endpoint in (("add", "drip-now"), ("collect_and_add", "raid-and-drip")):
        available = fake.uris(collection)
        original = fake.uris(TARGET)
        run(action, endpoint)
        after = fake.uris(TARGET)
        added = after[:3]
        assert after[3:] == original and len(set(added)) == 3 and not set(added).intersection(original)
        left = fake.uris(collection)
        if action == "add":
            assert set(added) <= set(available)
            assert left == [uri for uri in available if uri not in added]
        else:
            pool = set(added + left)
            assert len(pool) == len(added + left) and set(available) <= pool
            fresh = pool - set(available)
            assert len(fresh) == 5 and fresh <= set(fake.uris(SOURCE)) - set(original)
        assert sorted(t["track_uri"] for t in alice.ok("get", pending)["tracks"]) == sorted(left)
    record_property("owner.S16", "verified_effect")


def prepare_archive(alice, fake):
    _pair(alice)
    source = fake.uris(SOURCE)[:3]
    _save(alice, ARCHIVE, fake.uris(ARCHIVE), source)
    return fake.uris(TARGET), source


def stage_archive(call, ref, page, count):
    return call("archive stage", **draft(call, ref), archive_revision=page["revision"],
                occurrence_refs=[i["occurrence_ref"] for i in page["items"][:count]])


@SURFACES
def test_archive(alice, fake, owner, surface, request, record_property):
    before, source = prepare_archive(alice, fake)
    web = surface == "web"
    path = BASE + "/pair/unarchive"
    if web:
        archived = alice.ok("get", BASE + "/pair/archive-tracks")
        assert archived["total"] == 3 and [t["uri"] for t in archived["tracks"]] == source
        stage_in_browser(request.getfixturevalue("browser"), alice, "Archive", before, source[::-1])
    else:
        ref = owner.playlist(TARGET)
        page = owner("archive list", playlist_ref=ref)
        assert page["total"] == 3 and [i["position"] for i in page["items"]] == [1, 2, 3]
        staged = owner("archive stage", **draft(owner, ref), archive_revision=page["revision"], all=True)
        assert staged["archive_count"] == 3 and staged["track_count"] == len(before) + 3
        _check_staged(owner, staged, len(before), "archive", 3)
    assert fake.uris(TARGET) == before and fake.uris(ARCHIVE) == source
    record_property("owner.S21", "verified_result")
    record_property("owner.S22", "verified_result")
    if web:
        preview = alice.ok("post", path + "/preview", json={
            "archive_playlist_id": ARCHIVE, "expected_total": 3, "positions": [1], "track_uris": source[:1],
        })["review"]
        assert preview["tracks_added"] == preview["removed_count"] == 1
        complete(alice, "/api" + path + "/confirm", key=preview["request_key"],
                 json={"preview_ref": preview["preview_ref"], "confirmed": True})
    else:
        preview = owner("archive unarchive", playlist_ref=ref, expected_revision=page["revision"],
                        occurrence_refs=[page["items"][0]["occurrence_ref"]])
        assert preview["tracks_added"] == preview["removed_count"] == 1 and not preview["changes_draft"]
        owner.execute(alice, preview)
    assert fake.uris(TARGET) == before + source[:1] and fake.uris(ARCHIVE) == source[1:]
    record_property("owner.S23", "verified_effect")


def save_return(alice, fake, client):
    before, source = prepare_archive(alice, fake)
    ref = client.playlist(TARGET)
    page = client("archive list", playlist_ref=ref)
    stage = stage_archive(client, ref, page, 1)
    review = client("workshop commit", **_draft_version(stage))
    assert review["source_tasks"][0]["matching_source_count"] == 1
    previous = _executions()
    receipt = client.execute(alice, review)
    operation, = _executions().keys() - previous.keys()
    assert fake.uris(TARGET) == before + source[:1] and fake.uris(ARCHIVE) == source
    return operation, receipt["run_ref"], source


@SURFACES
def test_cleanup(alice, fake, owner, surface, connection, owner_cli, monkeypatch, record_property):
    # Activity must also resume a save made outside the browser.
    web = surface == "web"
    client = Owner("mcp", connection, owner_cli, monkeypatch) if web else owner
    operation, run, source = save_return(alice, fake, client)
    path = f"/operations/{operation}/cleanup"
    saved = fake.playlist(TARGET)
    archive = fake.playlist(ARCHIVE)
    old = _executions()
    if web:
        task, = alice.ok("get", path)["items"]
    else:
        task, = owner("cleanup list", run_ref=run)["items"]
    lookup = {"task_ref": task["task_ref"]}

    def inspect():
        if web:
            return alice.ok("post", path + "/review", json=lookup)["review"]
        return owner("cleanup inspect", **lookup)

    view = inspect()
    assert view["kind"] == "return" and view["matching_source_count"] == 1
    assert view["status"] == "ready" and view["retry_allowed"] and not view["target_write"]
    assert _executions() == old and fake.playlist(ARCHIVE) == archive and fake.playlist(TARGET) == saved
    record_property("owner.S24", "verified_result")

    # A refused child needs a new source review. Never replay the verified target.
    delete = "DELETE /playlists/{playlist_id}/items"
    cursor = len(fake.calls())

    def attempts():
        return [(call["operation"], call["playlist_id"]) for call in fake.calls()[cursor:] if "attempt_id" in call]

    fake.arm(operation=delete, kind="quota", playlist_id=ARCHIVE)
    if web:
        failed = alice.queued(path + "/confirm", headers={"Idempotency-Key": view["request_key"]},
                              json={"preview_ref": view["preview_ref"], "confirmed": True})
    else:
        preview = owner("cleanup retry", **lookup, expected_revision=view["revision"])
        receipt = owner.apply(preview, queued=True)
        child = alice.ok("get", f"/activity/runs/{receipt['run_ref']}")["operation"]["id"]
        failed = alice.wait_operation(f"/api/operations/{child}", child)
    assert failed["state"] == "failed" and failed["result"]["retryable"]
    assert failed["result"]["error_code"] == "source_write_rejected" and failed["result"]["affected_count"] == 0
    assert attempts() == [(delete, ARCHIVE)]
    assert fake.playlist(ARCHIVE) == archive and fake.playlist(TARGET) == saved
    refused, = _executions().keys() - old.keys()
    assert refused == failed["id"]
    first = view
    view = inspect()
    assert view["retry_allowed"] and view["revision"] != first["revision"] and view["last_run_ref"]
    if web:
        assert view["request_key"] != first["request_key"]
    old = _executions()
    if web:
        complete(alice, "/api" + path + "/confirm", key=view["request_key"],
                 json={"preview_ref": view["preview_ref"], "confirmed": True})
    else:
        preview = owner("cleanup retry", **lookup, expected_revision=view["revision"])
        assert preview["changes_spotify"] and not preview["target_write"]
        owner.execute(alice, preview)
    final = inspect()
    assert final["status"] == "complete" and not final["retry_allowed"]
    assert len(_executions().keys() - old.keys()) == 1
    assert fake.uris(ARCHIVE) == source[1:] and fake.playlist(TARGET) == saved
    assert attempts() == [(delete, ARCHIVE)] * 2
    record_property("owner.S25", "verified_effect")


def test_changed_archive_is_not_a_new_cleanup_approval(alice, fake, connection, owner_cli, monkeypatch):
    client = Owner("mcp", connection, owner_cli, monkeypatch)
    operation, _, source = save_return(alice, fake, client)
    path = f"/operations/{operation}/cleanup"
    task, = alice.ok("get", path)["items"]
    lookup = {"task_ref": task["task_ref"]}
    first = alice.ok("post", path + "/review", json=lookup)["review"]
    saved = fake.playlist(TARGET)
    _save(alice, ARCHIVE, source, source + source[:1])
    changed = fake.playlist(ARCHIVE)
    blocked = alice.ok("post", path + "/review", json=lookup)["review"]
    assert blocked["status"] == "blocked" and not blocked["retry_allowed"]
    assert blocked["matching_source_count"] == 2 and "preview_ref" not in blocked
    refused = alice.queued(path + "/confirm", headers={"Idempotency-Key": first["request_key"]},
                           json={"preview_ref": first["preview_ref"], "confirmed": True})
    assert refused["state"] == "failed" and refused["result"]["error_code"] == "source_changed"
    assert fake.playlist(TARGET) == saved and fake.playlist(ARCHIVE) == changed
