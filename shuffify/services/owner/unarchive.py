"""Review an immediate two-playlist return independently of Workshop draft finalization."""

from contextlib import ExitStack

from shuffify.models.db import db
from shuffify.schemas.owner.unarchive import Unarchive
from shuffify.services import agent_playlist_targets as targets
from shuffify.services.agent_read import ToolError
from shuffify.services.agent_reorder import _connection_scope, _pins, history_scope
from shuffify.services.agent_reorder_reader import read_preview_baseline
from shuffify.services.live_review_bindings import fingerprint
from shuffify.services.operations.action_plans import UNARCHIVE_PLAN_V1
from shuffify.services.operations.commands.archive_move import ArchiveMoveRejected, capture_unarchive, order_digest
from shuffify.services.operations.history import HistoryError, HistoryStore
from shuffify.services.owner import direct_order, selections
from shuffify.services.owner.routines import parse
from shuffify.services.playlist_lock import lock_configuration_targets
from shuffify.services.workshop_commit_service import PlaylistChangedDuringRead, UnsupportedPlaylistItems
from shuffify.spotify.api import MAX_PLAYLIST_TRACKS

ACTION = "archive.unarchive"


def _capture(storage, workspace_id, playlist_id, uris, orders):
    try:
        return capture_unarchive(storage, workspace_id, playlist_id, uris, reviewed_orders=orders)
    except ArchiveMoveRejected as error:
        if error.retryable:
            raise ToolError("unavailable", retryable=True) from None
        raise ToolError("review_changed") from None


def prepare(context, args):
    request = parse(Unarchive, args)
    workspace, owner, binding = targets.current_binding(context)
    target = targets.open_reference(context, binding, request.playlist_ref)
    pair = selections._archive(workspace.id, target)
    archive = pair["archive_playlist_id"]
    for resource in (target, archive):
        direct_order.check_available(context, resource)
    positions = {}

    def read(api):
        # Review both complete orders and the displayed window before the final grant lock.
        orders = _orders(api, owner, target, archive)
        window = selections.list_archived_tracks(
            context, {"playlist_ref": request.playlist_ref}, selected=positions, guarded_api=api,
        )
        return orders, window

    before, page = targets.guarded_read(context, workspace, binding, read, write=True)
    if (request.expected_revision != page["revision"] or selections._archive(workspace.id, target) != pair
            or page["total"] != len(before[archive]["track_uris"])):
        raise ToolError("review_changed")
    choices = {entry["occurrence_ref"]: entry["position"] for entry in page["items"]}
    if not set(request.occurrence_refs) <= choices.keys():
        raise ToolError("not_found")
    chosen = [choices[ref] for ref in request.occurrence_refs]
    uris = [positions[position] for position in chosen]
    if any(before[archive]["track_uris"][position - 1] != positions[position] for position in positions):
        raise ToolError("review_changed")
    command, summary = _review(context, target, pair, before, chosen, uris)
    plan = {
        "action": ACTION, "revision": request.expected_revision,
        "request": request.model_dump(mode="json"), "command": command.model_dump(mode="json"),
        "connection": fingerprint(_connection_scope(db.session, workspace.id)),
    }
    return plan, {**summary, "playlist_ref": request.playlist_ref, "archive_revision": request.expected_revision}


def browser_review(context, api, workspace, target, selection):
    """The browser already sees its displayed tracks. Match their exact positions before issuing a review."""
    pair = selections._archive(workspace.id, target)
    archive = pair["archive_playlist_id"]
    if archive != selection.archive_playlist_id:
        raise ToolError("review_changed")
    for resource in (target, archive):
        direct_order.check_available(context, resource)
    before = _orders(api, workspace.spotify_connection.spotify_id, target, archive)
    if len(before[archive]["track_uris"]) != selection.expected_total:
        raise ToolError("review_changed")
    return _review(context, target, pair, before, selection.positions, selection.track_uris)


def _orders(api, owner, target, archive):
    # Removal affects every matching copy, including those beyond the displayed window.
    try:
        return {key: read_preview_baseline(api, key, owner).journal_observation() for key in (target, archive)}
    except PlaylistChangedDuringRead:
        raise ToolError("review_changed") from None
    except UnsupportedPlaylistItems:
        raise ToolError("unsupported_order") from None


def _review(context, target, pair, before, chosen, uris):
    archive = pair["archive_playlist_id"]
    rows = before[archive]["track_uris"]
    if (len(set(chosen)) != len(uris) or len(uris) != len(chosen)
            or any(not max(0, len(rows) - 25) < index <= len(rows) for index in chosen)
            or [rows[index - 1] for index in chosen] != uris):
        raise ToolError("review_changed")
    if len(before[target]["track_uris"]) + len(uris) > MAX_PLAYLIST_TRACKS:
        raise ToolError("unsupported_order")
    command = _capture(db.session, context.workspace_id, target, uris, order_digest(before))
    if command.pair_id != pair["id"] or command.archive_playlist_id != archive:
        raise ToolError("review_changed")
    selected = set(uris)
    removed = sum(uri in selected for uri in before[archive]["track_uris"])
    affected = sum(pin.track_uri in selected for pin in _pins(db.session, context, archive))
    return command, {
        "action": ACTION,
        "append_positions": chosen, "tracks_added": len(uris), "removed_count": removed,
        "additional_copies_removed": removed - len(uris), "archive_pins_affected": affected,
        "target_total_after": len(before[target]["track_uris"]) + len(uris),
        "archive_total_after": len(before[archive]["track_uris"]) - removed,
        "changes_spotify": True, "changes_timers": False, "changes_draft": False,
        "consequence": "Append the selected copies in order. Remove every matching copy from the archive, "
                       "including older duplicates and their pins.",
    }


def recapture_review(storage, workspace_id, expected):
    command = _capture(storage, workspace_id, expected["playlist_id"],
                       expected["track_uris"], expected["reviewed_orders"])
    if command.model_dump(mode="json") != expected:
        raise ToolError("review_changed")
    return command


def apply(context, plan, digest, *, on_admit):
    if prepare(context, plan["request"])[0] != plan:
        raise ToolError("review_changed")
    expected = plan["command"]
    target = expected["playlist_id"]
    with ExitStack() as locks:
        def capture(storage):
            resources = sorted([target, expected["archive_playlist_id"]])
            if not lock_configuration_targets(locks, resources, session=storage):
                raise ToolError("playlist_busy", retryable=True)
            command = recapture_review(storage, context.workspace_id, expected)
            try:
                history = HistoryStore(session=storage).capture(
                    context.workspace_id, history_scope(context), command.reserved_targets,
                )
            except HistoryError:
                raise ToolError("unavailable", retryable=True) from None
            return command, history

        return direct_order.admit(context, plan, digest, action=ACTION, build=capture, on_admit=on_admit)


def _verified(journal, resources):
    runtime = journal["runtime"]
    terminal = runtime["terminal_finalization"]
    command = runtime["prepared"]["unarchive.binding.v1"]["command"]
    plan = runtime["prepared"][UNARCHIVE_PLAN_V1]
    target, archive = command["playlist_id"], command["archive_playlist_id"]
    added = command["track_uris"]
    boundary, = journal["boundaries"]["accepted"]
    step = boundary["result"]
    before, after = step["before"], step["after"]
    result = journal["result"]
    if (terminal["done"] is not True or terminal["state"] != "succeeded" or result["success"] is not True
            or result["status"] != "complete" or result.get("error_code")
            or journal["boundaries"]["current"] is not None or boundary["state"] != "accepted"
            or boundary["name"] != "unarchive" or runtime["local_steps"]["accept.unarchive"] != step
            or resources != sorted([target, archive]) or target == archive or not added
            or set(before) != set(resources) or set(after) != set(resources) or plan["before"] != before
            or result["playlist_id"] != target or result["archive_playlist_id"] != archive
            or step["receipt"] != result["bookkeeping"] or set(step["receipt"]["locks"]) != set(resources)
            or command.get("reviewed_orders") and order_digest(before) != command["reviewed_orders"]):
        return False
    selected = set(added)
    removed = [uri for uri in before[archive]["track_uris"] if uri in selected]
    expected = {
        target: before[target]["track_uris"] + added,
        archive: [uri for uri in before[archive]["track_uris"] if uri not in selected],
    }
    return (
        step["choices"] == {"requested_uris": added, "removed_uris": removed}
        and step["result"] == plan["result"] and all(result[key] == value for key, value in step["result"].items())
        and result["unarchived_count"] == result["tracks_added"] == len(added)
        and result["removed_count"] == len(removed) and result["tracks_total"] == len(expected[target])
        and all(after[key]["track_uris"] == plan["desired"][key]["track_uris"] == expected[key] for key in resources)
    )


def effect(state, journal, resources):
    try:
        if state == "succeeded" and _verified(journal, resources):
            return "target_verified"
    except (TypeError, AttributeError, KeyError, ValueError, IndexError):
        pass
    return "unknown"
