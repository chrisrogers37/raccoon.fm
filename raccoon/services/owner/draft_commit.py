"""Freeze the reviewed Workshop draft, then enqueue one ordinary durable target commit."""

from contextlib import ExitStack

from raccoon.models.db import db
from raccoon.schemas.owner.drafts import DraftCommit
from raccoon.services import agent_playlist_targets as targets
from raccoon.services import agent_reorder
from raccoon.services.agent_read import ToolError, utc_text
from raccoon.services.agent_reorder_preview import validated_moves, validated_occurrences
from raccoon.services.agent_reorder_review import pin_evidence
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.operations.commands.schemas import WorkshopCommitCommand
from raccoon.services.operations.history import HistoryStore
from raccoon.services.owner import cleanup, direct_order, drafts
from raccoon.services.owner.routines import parse
from raccoon.services.playlist_lock import lock_configuration_targets
from raccoon.services.state_service import StateError
from raccoon.services.workshop_save_plan import large_workshop_order, plan_workshop_save

ACTION = "workshop.commit"


def _review(context, request, *, saving=False):
    row, body = drafts.load(context, request.draft_ref, request.expected_revision)
    workspace, _, binding = targets.current_binding(context)
    playlist = body["playlist"]

    def read(api):
        _, target, state = drafts.current(context, body["playlist_ref"], guarded_api=api)
        if target != playlist or state.revision != body["baseline"]:
            raise ToolError("review_changed")
        drafts._check(body)
        direct_order.check_available(context, playlist)
        leaving = cleanup.removed_songs(context.workspace_id, body, state.observed, request.archive_removed)
        return state, leaving, cleanup.build(context, body, leaving, guarded_api=api, saving=saving)

    state, leaving, (tasks, summaries, selection) = targets.guarded_read(
        context, workspace, binding, read, write=True,
    )
    observed = state.observed
    pins = list(state.locks.values())
    rows = body["rows"]
    sources = [r["position"] - 1 if r["source"] == "live" else None for r in rows]
    count = len(observed.track_uris)
    inserted = sources.count(None)
    removed = count - len(rows) + inserted
    membership = bool(inserted or removed)
    changes = sources != list(range(count))
    replace_order = changes and not pins and large_workshop_order(observed.track_uris, sources)
    moves = 0
    mode = "unchanged" if not changes else "replace" if replace_order else "move"
    if membership:
        save = plan_workshop_save(
            observed.track_uris, [r["uri"] for r in rows], sources,
            observed.track_added_at, observed.snapshot_id, observed_pages=observed.read_pages,
        )
        if save.error:
            raise ToolError("ambiguous_copy")
        # drafts._check proved each pinned source stayed at its original slot. Only
        # incremental edits can retain the provider identity of those exact copies.
        if pins and save.mode not in ("add", "remove"):
            raise ToolError("pin_unresolved")
        mode = save.mode
    elif changes:
        _, locked = validated_occurrences(observed, pins)
        moves = None if replace_order else validated_moves(sources, count, locked, observed_pages=observed.read_pages)
    public = {
        "action": ACTION, "playlist_ref": body["playlist_ref"], "draft_ref": request.draft_ref,
        "revision": body["revision"], "track_count": len(rows), "previous_count": count,
        "added_count": inserted, "removed_count": removed, "pinned_positions": body["pins"],
        "position_mapping": [s + 1 if s is not None else None for s in sources],
        "move_count": moves, "changes_spotify": changes, "resets_add_dates": mode == "replace",
        "order_method": mode,
        "clears_playlist": bool(count and not rows),
        **leaving.public,
    }
    if tasks:
        public["source_tasks"] = summaries
        public["cleanup_notice"] = (
            "This only saves the target. After verification use list_cleanup and review each source task separately, "
            "in the order listed."
        )
    if not changes and not tasks:
        return None, {**public, "status": "no_changes"}, None
    if membership and mode == "replace":
        public["warning"] = "Replacing membership can reset Spotify add dates. Null positions are new draft rows."
    elif replace_order:
        public["warning"] = "Replacing this large order can reset Spotify add dates used by Newest First."
    expiry = min([row.expires_at, *(p.expires_at for p in pins if p.expires_at)])
    plan = {
        "action": ACTION, "playlist_id": playlist, "draft_ref": request.draft_ref, "revision": body["revision"],
        "pin_revision": fingerprint(pin_evidence(pins)), "membership": membership, "draft_hash": fingerprint(body),
        "order_method": mode,
        "tasks": fingerprint(summaries) if tasks else None, "archive_removed": request.archive_removed,
        "selection": selection,
        "connection": fingerprint(agent_reorder._connection_scope(db.session, context.workspace_id)),
    }
    if replace_order:
        plan["replace_order"] = True
    return plan, {**public, "expires_at": utc_text(expiry)}, (binding, observed, sources, tasks)


def prepare(context, args):
    return _review(context, parse(DraftCommit, args))[:2]


def apply(context, plan, digest, *, on_admit):
    choice = {} if plan["archive_removed"] is None else {"archive_removed": plan["archive_removed"]}
    request = DraftCommit(draft_ref=plan["draft_ref"], expected_revision=plan["revision"], **choice)
    current, _, details = _review(context, request, saving=True)
    if current != plan:
        raise ToolError("review_changed")
    binding, observed, sources, tasks = details
    playlist = plan["playlist_id"]
    with ExitStack() as locks:
        def capture(storage):
            if not lock_configuration_targets(locks, [playlist], session=storage):
                raise ToolError("playlist_busy", retryable=True)
            _, body = drafts.load(context, request.draft_ref, request.expected_revision, lock=True,
                                  storage=storage, binding=binding)
            pins = agent_reorder._pins(storage, context, playlist)
            if fingerprint(body) != plan["draft_hash"] or fingerprint(pin_evidence(pins)) != plan["pin_revision"]:
                raise ToolError("review_changed")
            try:
                if plan["order_method"] == "move":
                    command, history = agent_reorder.capture_reorder(
                        storage, context, playlist, observed, sources, plan["pin_revision"],
                    )
                    if tasks:
                        command = command.model_copy(update={"cleanup": tasks})
                        cleanup.validate_tasks(storage, context.workspace_id, command)
                    return command, history
                command = WorkshopCommitCommand(
                    playlist_id=playlist, baseline_track_uris=list(observed.track_uris), sources=sources,
                    baseline_added_at=observed.track_added_at, track_uris=[r["uri"] for r in body["rows"]],
                    baseline_snapshot_id=observed.snapshot_id, reviewed_mode=plan["order_method"],
                    membership_pin_revision=plan["pin_revision"], triggered_by="agent", cleanup=tasks,
                )
                cleanup.validate_tasks(storage, context.workspace_id, command)
                history = HistoryStore(session=storage).capture(
                    context.workspace_id, agent_reorder.history_scope(context), [playlist],
                )
                return command, history
            except StateError:
                raise ToolError("review_changed") from None

        return direct_order.admit(context, plan, digest, action=ACTION, build=capture, on_admit=on_admit)
