"""Inspect and resume only source work attached to a verified Workshop save."""

from collections import Counter
from typing import NamedTuple

from pydantic import ValidationError
from sqlalchemy import select

from raccoon.models.db import JobExecution, PendingRaidTrack, db
from raccoon.schemas.owner import cleanup as schema
from raccoon.schemas.workshop_finalize_requests import ReviewedSourceRemoval
from raccoon.services import agent_grants, agent_read, agent_reorder
from raccoon.services import agent_playlist_targets as targets
from raccoon.services.agent_read import ToolError, make_ref, parse_ref, utc_text
from raccoon.services.agent_reorder_reader import read_preview_baseline
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.operations.commands import finalizer_capture as finalizers
from raccoon.services.operations.commands.schemas import WorkshopCommitCommand, WorkshopTask
from raccoon.services.owner import direct_order, drafts, inbox, selections
from raccoon.services.owner.library import _COLLABORATION
from raccoon.services.owner.routines import parse
from raccoon.services.playlist_service import PlaylistAccessError
from raccoon.services.workshop_commit_service import IncompletePlaylistRead, UnsupportedPlaylistItems
from raccoon.services.workspace_control import pause_cancellation
from raccoon.spotify.api import MAX_PLAYLIST_TRACKS
from raccoon.spotify.exceptions import SpotifyForbiddenError, SpotifyNotFoundError


def _verified_orders(command, journal, step, accepted):
    from raccoon.services.operations.commands.finalizers import PLAN_KEY

    runtime = journal["runtime"]
    terminal = runtime["terminal_finalization"]
    plan = runtime["prepared"][PLAN_KEY]
    before, after = accepted["before"], accepted["after"]
    playlist, source = command.playlist_id, command.source_playlist_id
    resources = set(command.reserved_targets)
    if (terminal["done"] is not True or terminal["state"] != "succeeded"
            or journal["boundaries"]["current"] is not None or step["state"] != "accepted"
            or runtime["local_steps"]["accept." + step["name"]] != accepted
            or set(before) != resources or set(after) != resources or plan["before"] != before
            or before[playlist]["track_uris"] != command.target_track_uris
            or after[playlist]["track_uris"] != command.target_track_uris):
        return False
    original = before[source]["track_uris"] if source else []
    proof = [original, before[source]["snapshot_id"] if source else None,
             command.target_track_uris, before[playlist]["snapshot_id"]]
    if command.reviewed_source and fingerprint(proof) != command.reviewed_source:
        return False
    if source is None:
        return True
    if hasattr(command, "baseline_track_uris"):
        expected = command.baseline_track_uris + command.track_uris
        if original not in (command.baseline_track_uris, expected):
            return False
    else:
        selected = set(_selected(command))
        expected = [uri for uri in original if uri not in selected]
    return after[source]["track_uris"] == expected and plan["desired"][source]["track_uris"] == expected


def effect(kind, state, journal, targets):
    """One verified finalizer and its local receipt, never the parent playlist's result."""
    from raccoon.services.operations.commands.finalizers import BINDING_KEY, HANDLERS

    if state != "succeeded" or not isinstance(journal, dict) or journal.get("status") != "succeeded":
        return "unknown"
    handler = HANDLERS[kind]
    try:
        command = handler.schema.model_validate(journal["runtime"]["prepared"][BINDING_KEY]["command"])
        steps = journal["boundaries"]["accepted"]
        if not isinstance(steps, list) or len(steps) != 1 or steps[0]["name"] != handler.label:
            return "unknown"
        accepted = steps[0]["result"]
        result = accepted["result"]
        if (not isinstance(result, dict) or result != journal["result"] or result.get("success") is not True
                or result.get("status") not in ("complete", "not_required") or result.get("error_code")
                or result.get("resource") != command.source_playlist_id
                or not isinstance(targets, list) or sorted(targets) != command.reserved_targets
                or result.get(handler.count_key) != len(_selected(command))
                or not isinstance(accepted["receipt"], dict)
                or not _verified_orders(command, journal, steps[0], accepted)):
            return "unknown"
        if kind == "workshop_finalize_raids":
            expected = [r.id for r in command.pending_rows if r.status == "pending"]
            status = "complete" if command.source_playlist_id else "not_required"
            if (result.get("source_status") != status or result.get("database_status") != "complete"
                    or accepted["receipt"].get("promoted_ids") != expected):
                return "unknown"
        return "target_verified"
    except (TypeError, KeyError, ValidationError):
        return "unknown"


def _capture(storage, workspace, playlist, desired, task):
    common = dict(source_playlist_id=task.source_id, target_track_uris=desired)
    try:
        if task.kind == "promote":
            return finalizers.capture_raids(storage, workspace, playlist, **common, track_ids=task.track_ids)
        if task.kind == "append":
            return finalizers.capture_append(storage, workspace, playlist, **common, track_uris=task.track_uris,
                                             baseline_track_uris=task.archive_before)
        return finalizers.capture_restore(storage, workspace, playlist, **common, track_uris=task.track_uris)
    except finalizers.FinalizerCaptureRejected:
        raise ToolError("review_changed") from None


def _identity(command):
    facts = command.model_dump(mode="json")
    for item in facts.get("pending_rows", ()):
        item.pop("status")
    return fingerprint(facts)


def _read(api, playlist, owner):
    observed = read_preview_baseline(api, playlist, owner)
    return list(observed.track_uris), observed.snapshot_id


def _selected(command):
    if hasattr(command, "pending_rows"):
        return [r.track_uri for r in command.pending_rows]
    return command.track_uris


def _matching(command, current):
    selected = set(_selected(command))
    return [uri for uri in current if uri in selected]


def _ambiguous(command, matches):
    requested = _selected(command)
    return (len(set(requested)) != len(requested) or len(set(matches)) != len(matches)
            or (not hasattr(command, "pending_rows") and len(matches) != len(requested)))


def _task(storage, workspace, playlist, desired, task):
    command = _capture(storage, workspace, playlist, desired, task)
    if _identity(command) != task.identity:
        raise ToolError("review_changed")
    return command


def _leaving(rows, before):
    """The removed copies in their old order. A song that the draft adds again does not leave."""
    fewer = Counter(before) - Counter(r["uri"] for r in rows)
    retained = {r["position"] for r in rows if r["source"] == "live"}
    leaving = []
    for position, uri in enumerate(before, 1):
        if position not in retained and fewer[uri]:
            fewer[uri] -= 1
            leaving.append(uri)
    return leaving


def _without_archive(code, reason, *, retryable=False):
    """Refuse the review of a save for its archive alone, and name the save that does not need one."""
    return ToolError(code, retryable=retryable,
                     next_action=f"{reason}, or remove without the archive (archive_removed: false).")


class RemovedSongs(NamedTuple):
    """The songs a save takes to the linked archive, and what its review says about them."""
    archive: str | None
    uris: list
    public: dict


def removed_songs(workspace, body, observed, choice):
    """An omitted choice follows the automatic setting of the linked archive."""
    leaving = _leaving(body["rows"], observed.track_uris)
    if choice and not leaving:
        raise ToolError("invalid_input")
    only_removed = RemovedSongs(None, [], {})
    if not leaving:
        return only_removed
    try:
        pair = selections.archive_pair(workspace, body["playlist"])
    except ToolError:
        if choice:
            raise
        return only_removed
    automatic, count = pair.auto_archive_on_remove, len(leaving)
    # The later step verifies its target as one of the owner's playlists.
    shared = body["role"] == _COLLABORATION
    if choice and shared:
        raise _without_archive("unsupported_change", "Songs removed from someone else's playlist cannot be archived "
                                                     "here. Archive them by hand first")
    if (automatic if choice is None else choice) and not shared:
        return RemovedSongs(pair.archive_playlist_id, leaving, {"to_archive_count": count, "archive_notice": (
            f"{count} removed {'song goes' if count == 1 else 'songs go'} to the linked archive in a step of its own. "
            "Confirm that step right after this save, before the playlist or the archive changes again. "
            f"Until then {'it is' if count == 1 else 'they are'} only removed."
        )})
    if not automatic:
        return only_removed
    return only_removed._replace(public={"archive_notice": (
        "1 removed song does not go to the linked archive, although it is set to receive removed songs automatically."
        if count == 1 else f"{count} removed songs do not go to the linked archive, although it is set to receive them "
                           "automatically."
    )})


def _archive_order(context, api, archive, *, saving):
    """The archive's complete order and size for a save. A review asks for the size only."""
    reason = direct_order.blocked_reason(context, archive)
    if reason == "playlist_busy":
        raise _without_archive(reason, "The linked archive is busy. Try again shortly", retryable=True)
    if reason:
        raise _without_archive(reason, "The linked archive needs a review. In Workshop, open it, then open Tools "
                                       "and select Review playlist hold")
    owner = targets.current_binding(context)[1]
    try:
        if not saving:
            return [], selections._summary(api, archive, owner)[2]
        order = _read(api, archive, owner)[0]
        return order, len(order)
    except UnsupportedPlaylistItems:
        raise _without_archive("unsupported_change", "The linked archive has items that cannot be checked. "
                                                     "Take them out first") from None
    except IncompletePlaylistRead:
        raise _without_archive("unavailable", "The linked archive could not be read completely. Try again shortly",
                               retryable=True) from None
    except (ToolError, PlaylistAccessError, SpotifyForbiddenError, SpotifyNotFoundError):
        raise _without_archive("not_found", "The linked archive cannot be opened in Spotify. "
                                            "Link another one first") from None


def build(context, body, removed, *, guarded_api, saving):
    """No source effects at Save. No new copy of the target in each linked task.

    The selection to approve leaves out the archive's order, so that another song in there needs no new review.
    """
    def seal(**fields):
        task = WorkshopTask(**fields, identity="0" * 64)
        command = _capture(db.session, workspace, playlist, desired, task)
        return task.model_copy(update={"identity": _identity(command)}), command

    workspace, playlist, rows = context.workspace_id, body["playlist"], body["rows"]
    desired = [r["uri"] for r in rows]
    staged = drafts.staged_sources(body)
    pending = {r["pending_id"]: r for r in staged if r["source"] == "inbox"}
    returning = [r for r in staged if r["source"] == "archive"]
    proposed, summaries = [], []
    if pending:
        collection = inbox.collection_binding(workspace, playlist)
        if "pending_collection" not in body or body["pending_collection"] != collection:
            raise ToolError("review_changed")
        source = collection["playlist_id"] if collection else None
        proposed.append(dict(kind="promote", source_id=source, track_ids=sorted(pending)))
        dates = dict(db.session.execute(select(PendingRaidTrack.id, PendingRaidTrack.created_at).where(
            PendingRaidTrack.workspace_id == workspace, PendingRaidTrack.id.in_(pending),
        )).all())
        if any(utc_text(dates.get(k)) != r["created_at"] for k, r in pending.items()):
            raise ToolError("review_changed")
    if returning:
        archive = selections._archive(workspace, playlist)["archive_playlist_id"]
        view = selections.list_archived_tracks(
            context, {"playlist_ref": body["playlist_ref"]}, guarded_api=guarded_api,
        )
        if any(r["archive_revision"] != view["revision"] for r in returning):
            raise ToolError("review_changed")
        proposed.append(dict(kind="return", source_id=archive, track_uris=[r["uri"] for r in returning]))
    current = {}
    tasks = []
    for fields in proposed:
        source = fields["source_id"]
        if source and source not in current:
            direct_order.check_available(context, source)
            current[source] = _read(guarded_api, source, targets.current_binding(context)[1])[0]
        before = current.get(source, [])
        task, command = seal(**fields)
        if task.kind == "promote" and any(
                row.status != "pending" or pending[row.id]["uri"] != row.track_uri for row in command.pending_rows):
            raise ToolError("review_changed")
        matches = _matching(command, before)
        # Check the full source again at save, even for a previously local-only promotion.
        if task.kind == "promote" and matches and returning and source == archive:
            raise ToolError("unsupported_change")
        if _ambiguous(command, matches):
            raise ToolError("unsupported_change")
        tasks.append(task)
        summaries.append({"kind": task.kind, "selected_count": len(_selected(command)),
                          "matching_source_count": len(matches), "affects_all_matching_copies": bool(source)})
        if source:
            selected = set(_selected(command))
            current[source] = [u for u in before if u not in selected]
    approved = list(tasks)
    if removed.archive:
        # An earlier task on the same archive has read it already. The songs then go to what that task leaves.
        order = current.get(removed.archive)
        order, size = ((order, len(order)) if order is not None else
                       _archive_order(context, guarded_api, removed.archive, saving=saving))
        if size + len(removed.uris) > MAX_PLAYLIST_TRACKS:
            raise _without_archive("unsupported_change", "The linked archive is full. Make room there first")
        fields = dict(kind="append", source_id=removed.archive, track_uris=removed.uris)
        approved.append(seal(**fields)[0])
        tasks.append(seal(**fields, archive_before=order)[0])
        # A review usually knows only the size. The step counts the copies that are in there already.
        summaries.append({"kind": "append", "selected_count": len(removed.uris), "matching_source_count": None,
                          "affects_all_matching_copies": False})
    return tasks, summaries, fingerprint([task.model_dump(mode="json") for task in approved])


def validate_tasks(storage, workspace, command):
    for task in command.cleanup:
        captured = _task(storage, workspace, command.playlist_id, command.track_uris, task)
        if task.kind == "promote" and any(r.status != "pending" for r in captured.pending_rows):
            raise ToolError("review_changed")


def _parent(storage, workspace, key):
    row = storage.scalar(select(JobExecution).filter_by(workspace_id=workspace, id=key, kind="workshop_commit")
                         .execution_options(populate_existing=True))
    if row is None or not isinstance(row.payload, dict) or not row.payload.get("command"):
        raise ToolError("not_found")
    journal = row.journal or {}
    if row.state != "succeeded" or agent_read._effect(
            row.state, journal.get("result"), journal, kind=row.kind, targets=row.targets) != "target_verified":
        raise ToolError("review_changed")
    return WorkshopCommitCommand.model_validate(row.payload["command"])


def _key(parent, index):
    return f"source-{parent}-{index}"


def _last(storage, workspace, parent, index, *, id_only=False):
    # Listing and the locked replay fence need only identity. Inspection also needs journal proof.
    return storage.scalar(select(JobExecution.id if id_only else JobExecution).where(
        JobExecution.workspace_id == workspace, JobExecution.request_key.startswith(_key(parent, index) + ":"),
    ).order_by(JobExecution.id.desc()).limit(1).execution_options(populate_existing=True))


def _summary(workspace, parent, index, task, last_id):
    return schema.CleanupTask(
        task_ref=make_ref("workshop.cleanup", workspace, parent * 4 + index),
        kind=task.kind, selected_count=len(task.track_ids or task.track_uris),
        last_run_ref=make_ref("run", workspace, last_id) if last_id else None,
    )


def list_cleanup(context, arguments):
    request = parse(schema.CleanupList, arguments)
    agent_grants.lock_current_grant(db.session, context)
    return list_for_parent(context.workspace_id, parse_ref("run", context.workspace_id, request.run_ref))


def list_for_parent(workspace, parent):
    saved = _parent(db.session, workspace, parent)
    return schema.CleanupPage(items=[
        _summary(workspace, parent, i, task, _last(db.session, workspace, parent, i, id_only=True))
        for i, task in enumerate(saved.cleanup)
    ]).model_dump(mode="json")


def _status(command, last, source, target):
    if target != command.target_track_uris:
        return "blocked"
    if last and last.state in ("queued", "running", "compensating"):
        return "pending"
    if last:
        # Live Spotify state alone cannot attest local publication. Require the worker receipt too.
        journal = last.journal or {}
        result = journal.get("result") or {}
        if last.state == "succeeded":
            from raccoon.services.operations.retention import retained_target_verified

            if last.kind != command.kind or (
                effect(last.kind, last.state, journal, last.targets) != "target_verified"
                and not retained_target_verified(last)
            ):
                return "unknown"
        elif last.state == "rolled_back":
            if (result.get("retryable") is not True or result.get("status") != "failed"
                    or result.get("source_status") not in ("restored", "not_required")
                    or agent_read._effect(last.state, result, journal) != "baseline_verified"):
                return "unknown"
        elif last.state == "failed" and journal == {"result": pause_cancellation()}:
            # Only the pre-dispatch cancellation, never a partially executed plan.
            pass
        elif last.state == "failed" and result.get("status") == "failed":
            safe_refusal = (result.get("error_code") in ("source_changed", "target_changed")
                            and result.get("affected_count") == 0 and journal.get("plans") == []
                            and (journal.get("boundaries") or {}).get("accepted") == [])
            if result.get("retryable") is not True and not safe_refusal:
                return "unknown"
        else:
            return "unknown"
    if hasattr(command, "baseline_track_uris"):
        if source == command.baseline_track_uris + command.track_uris:
            return "complete"
        if source != command.baseline_track_uris:
            return "unknown"
    elif not _matching(command, source) and all(
            row.status == "promoted" for row in getattr(command, "pending_rows", ())):
        return "complete"
    return "unknown" if last and last.state == "succeeded" else "ready"


def _inspect(context, ref, *, write=False, browser_api=None, expected_parent=None):
    workspace = context.workspace_id
    workspace_row, owner, binding = targets.current_binding(context)
    parent, index = divmod(parse_ref("workshop.cleanup", workspace, ref) or 0, 4)
    if expected_parent is not None and parent != expected_parent:
        raise ToolError("not_found")
    saved = _parent(db.session, workspace, parent)
    if index >= len(saved.cleanup):
        raise ToolError("not_found")
    task = saved.cleanup[index]
    command = _task(db.session, workspace, saved.playlist_id, saved.track_uris, task)

    def read(api):
        target = _read(api, saved.playlist_id, owner)
        source = _read(api, task.source_id, owner) if task.source_id else ([], None)
        return target, source

    orders = (read(browser_api) if browser_api is not None else
              targets.guarded_read(context, workspace_row, binding, read, write=write))
    (target, target_snapshot), (source, source_snapshot) = orders
    last = _last(db.session, workspace, parent, index)
    status = _status(command, last, source, target)
    matches = _matching(command, source)
    if status == "ready" and task.kind != "append" and (
            _ambiguous(command, matches) or (matches and not source_snapshot)):
        status = "blocked"
    if status == "ready" and any(direct_order.blocked_reason(context, p) for p in command.reserved_targets):
        status = "blocked"
    summary = _summary(workspace, parent, index, task, last.id if last else None)
    revision = selections._revision(context, binding, "cleanup", ref, summary.last_run_ref, status,
                                    command.model_dump(mode="json"), source, source_snapshot, target, target_snapshot)
    view = schema.CleanupView(
        **summary.model_dump(), revision=revision, status=status, retry_allowed=status == "ready",
        affects_all_matching_copies=bool(task.source_id and task.kind != "append"),
        matching_source_count=len(matches),
    ).model_dump(mode="json")
    plan = dict(action="cleanup." + task.kind, task_ref=ref, parent=parent, index=index, revision=revision,
                last=last.id if last else None,
                order_hash=fingerprint([source, source_snapshot, target, target_snapshot]),
                captured=fingerprint(command.model_dump(mode="json")),
                connection=fingerprint(agent_reorder._connection_scope(db.session, workspace)))
    # The order hash fences both playlists. The removal command additionally
    # binds the selected copies in provider order to the reviewed source snapshot.
    if status == "ready" and task.kind != "append" and matches:
        plan["source_review"] = ReviewedSourceRemoval(
            snapshot_id=source_snapshot, track_uris=matches,
        ).model_dump(mode="json")
    return view, plan, command


def browser_review(context, parent, ref, api, preview):
    """Validate the parent before provider work. Only the public view goes back to the browser."""
    if not isinstance(ref, str):
        raise ToolError("not_found")
    view, plan, command = _inspect(context, ref, expected_parent=parent, browser_api=api)
    if not view["retry_allowed"]:
        return view, None
    key = _key(parent, plan["index"]) + ":" + preview
    return {**view, "preview_ref": preview, "request_key": key}, {"plan": plan, "key": key, "kind": command.kind}


def browser_receipt(workspace, key, proof):
    """Recover only the exact admitted intent after eviction of a browser review."""
    existing = db.session.execute(select(JobExecution.kind, JobExecution.payload["intent"]).where(
        JobExecution.workspace_id == workspace, JobExecution.request_key == key,
    )).one_or_none()
    if existing:
        kind, intent = existing
        if isinstance(intent, dict) and intent.get("channel") == "web" and intent.get("cleanup_receipt") == proof:
            return kind, intent
    return None


def inspect_cleanup(context, arguments):
    request = parse(schema.CleanupInspect, arguments)
    return _inspect(context, request.task_ref)[0]


def prepare(context, args):
    request = parse(schema.CleanupRetry, args)
    view, plan, _ = _inspect(context, request.task_ref, write=True)
    if view["revision"] != request.expected_revision or not view["retry_allowed"]:
        raise ToolError("review_changed")
    return plan, {**view, "action": plan["action"], "changes_spotify": bool(
        view["kind"] == "append" or view["matching_source_count"],
    )}


def apply(context, plan, digest, *, on_admit):
    view, current, _ = _inspect(context, plan["task_ref"], write=True)
    if not view["retry_allowed"] or current != plan:
        raise ToolError("review_changed")
    parent, index = plan["parent"], plan["index"]

    def capture(storage):
        return capture_review(storage, context.workspace_id, plan), None

    return direct_order.admit(context, plan, digest, action=plan["action"], build=capture, on_admit=on_admit,
                              task_key=_key(parent, index))


def capture_review(storage, workspace, plan):
    """Recapture from the verified parent under the same admission lock on all transports."""
    from raccoon.services.agent_reorder_preview import ReorderRejected

    try:
        current = agent_reorder._connection_scope(storage, workspace)
    except ReorderRejected:
        raise ToolError("review_changed") from None
    if fingerprint(current) != plan["connection"]:
        raise ToolError("review_changed")
    parent, index = plan["parent"], plan["index"]
    if _last(storage, workspace, parent, index, id_only=True) != plan["last"]:
        raise ToolError("review_changed")
    saved = _parent(storage, workspace, parent)
    if index >= len(saved.cleanup):
        raise ToolError("review_changed")
    command = _task(storage, workspace, saved.playlist_id, saved.track_uris, saved.cleanup[index])
    if fingerprint(command.model_dump(mode="json")) != plan["captured"]:
        raise ToolError("review_changed")
    if "source_review" in plan:
        review = ReviewedSourceRemoval.model_validate(plan["source_review"])
        command = command.model_copy(update={"source_review": review})
    return command.model_copy(update={"reviewed_source": plan["order_hash"]})
