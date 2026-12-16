"""One reviewed Collect, Add, or Collect and Add through the existing direct executors."""

from contextlib import ExitStack

from pydantic import ValidationError

from shuffify.models.db import db
from shuffify.schemas.owner.immediate import CollectionRunPreview
from shuffify.schemas.playlist_setup_requests import RAID_COUNT_RANGE
from shuffify.services import agent_playlist_targets as targets
from shuffify.services import playlist_setup_service as setup
from shuffify.services.agent_playlist_match import confirm_owned
from shuffify.services.agent_read import ToolError
from shuffify.services.agent_reorder import _connection_scope
from shuffify.services.live_executor_context_service import LiveExecutorContextService
from shuffify.services.live_review_bindings import fingerprint
from shuffify.services.live_review_scope import DIRECT_STEPS, ReviewChanged
from shuffify.services.operations.commands.routine_capture import (
    DIRECT_MODELS,
    CaptureNotFound,
    CaptureRejected,
    capture_direct,
    require_review,
)
from shuffify.services.operations.executors.raid import RaidSource
from shuffify.services.owner import direct_order, library, routines
from shuffify.services.playlist_lock import lock_configuration_targets

_KINDS = {"collect": "raid", "add": "drip", "collect_and_add": "raid_and_drip"}


def _review(api, workspace, owner, target, kind, extras):
    confirm_owned(api, owner, target)
    payload, status = LiveExecutorContextService(api).direct(kind, target, workspace, extras)
    if status == 200:
        return payload["context"]
    if status in (403, 404):
        raise ToolError("not_found")
    if status == 429:
        raise ToolError("rate_limited", retryable=True)
    if status >= 500:
        raise ToolError("unavailable", retryable=True)
    raise ToolError("setup_prerequisites")


def _state(workspace_id, target, revision, *, storage=None):
    state = setup.read_state(workspace_id, target, storage=storage)
    if setup.configuration_revision(state) != revision:
        raise ToolError("review_changed")
    return state


def _capture(storage, workspace_id, plan):
    target = plan["playlist_id"]
    _state(workspace_id, target, plan["revision"], storage=storage)
    try:
        command = capture_direct(
            storage, workspace_id, target, _KINDS[plan["action"]],
            source_playlist_ids=plan["extras"], reviewed=plan["reviewed"],
        )
        require_review(command)
        return command
    except (CaptureNotFound, CaptureRejected, ReviewChanged, ValidationError):
        raise ToolError("review_changed") from None


def prepare(context, args):
    request = routines.parse(CollectionRunPreview, args)
    workspace, owner, binding = targets.current_binding(context)
    target = targets.open_reference(context, binding, request.playlist_ref)
    # Additional playlists are read-only discovery inputs. Their refs never grant write access.
    extras = [library._local_target(context, binding, ref)[0] for ref in request.source_playlist_refs or []]
    state = _state(workspace.id, target, request.expected_revision)
    kind = _KINDS[request.action]
    steps = DIRECT_STEPS[kind]
    if "raid" in steps and any(
        not setup.source_is_complete(row) or type(row.raid_count) is not int
        or not RAID_COUNT_RANGE[0] <= row.raid_count <= RAID_COUNT_RANGE[1]
        for row in state.sources
    ):
        raise ToolError("setup_prerequisites")
    review = targets.guarded_read(
        context, workspace, binding,
        lambda api: _review(api, workspace, owner, target, kind, extras or None), write=True,
    )
    plan = {
        "playlist_id": target, "action": request.action, "extras": extras or None,
        "revision": request.expected_revision, "reviewed": {"reviewed_scope": review["review_binding"]["scope"]},
        "connection": fingerprint(_connection_scope(db.session, workspace.id)),
    }
    command = _capture(db.session, workspace.id, plan)
    for resource in command.reserved_targets:
        direct_order.check_available(context, resource)
    public = {
        "action": f"collection.{request.action}", "trigger": "manual", "changes_schedule": False,
        "playlist_ref": request.playlist_ref, "revision": request.expected_revision, "steps": review["steps"],
        "resources": [{key: row[key] for key in ("role", "access", "mutation_type")} for row in review["resources"]],
    }
    if "raid" in steps:
        sources = command.config.sources
        # The web request preserves duplicates. The executor deduplicates against earlier and saved sources.
        additional = set(extras) - {row.source_playlist_id for row in sources}
        public["collect"] = {
            "source_playlist_refs": request.source_playlist_refs or [],
            "saved_source_count": len(sources), "additional_source_count": len(additional),
            "maximum_per_extra_source": RaidSource.raid_count,
            "saved_source_limits": [source.raid_count for source in sources],
            "linked_collection": command.config.link is not None,
            "selection": "at_execution",
        }
    if "drip" in steps:
        public["add"] = {
            "count": review["action"]["count"], "saved_enabled": review["current"]["drip_enabled"],
            "gate": "forced", "changes_saved_setting": False, "selection": "at_execution",
            "placement": "prepend", "collection_removal": "all_matching_copies",
        }
    if len(steps) > 1:
        public["collect_retained_if_add_fails"] = True
    return plan, public


def apply(context, plan, digest, *, on_admit):
    """Admission owns the receipt and queue transaction. No provider dispatch or scheduler action."""
    with ExitStack() as locks:
        def capture(storage):
            if not lock_configuration_targets(locks, [plan["playlist_id"]], session=storage):
                raise ToolError("playlist_busy", retryable=True)
            return _capture(storage, context.workspace_id, plan), None

        return direct_order.admit(
            context, plan, digest, action=f"collection.{plan['action']}", build=capture, on_admit=on_admit,
        )


def _unchanged_playlists(step, boundary, child, target, count):
    """A zero-length dispatch range needs an observation of the same rows on both sides."""
    before = child.get("before")
    return (
        boundary.get("start") == boundary.get("end") == 0
        and isinstance(before, dict) and isinstance(before.get(target), dict)
        and isinstance(before[target].get("track_uris"), list) and before == child.get("after")
        and child["result"].get("tracks_added") == count
        and all(not r["dispatched"] and r.get("affected_count") == 0 and r["status"] in ("complete", "not_required")
                for r in step["resources"])
    )


def _complete_effect(journal, detail, effect):
    """Check every child, including local bookkeeping that a provider receipt cannot prove."""
    target = detail.get("resource_ids", {}).get("target")
    boundaries = journal.get("boundaries")
    accepted = boundaries.get("accepted") if isinstance(boundaries, dict) else None
    if (not target or journal.get("compensation") or not isinstance(accepted, list)
            or len(accepted) != len(detail["steps"]) or boundaries.get("current") is not None):
        return "unknown"
    staged = False
    for step, boundary in zip(detail["steps"], accepted, strict=True):
        if (not isinstance(boundary, dict) or boundary.get("name") != step["step"]
                or boundary.get("state") != "accepted" or step["status"] != "complete"):
            return "unknown"
        child = boundary.get("result")
        result = child.get("result") if isinstance(child, dict) else None
        if not isinstance(result, dict) or result.get("success") is not True or result.get("skipped_reason"):
            return "unknown"
        count = routines.pending_count(step, child, target)
        if count is None:
            return "unknown"
        if effect != "target_verified":
            if journal.get("plans") != [] or not _unchanged_playlists(step, boundary, child, target, count):
                return "unknown"
            staged |= count > 0
    if effect == "target_verified":
        return effect
    if staged:
        return "inbox_verified" if detail["operation"] == "raid" else "unknown"
    return "unchanged_verified"


def evidence(operation_id, state, journal, kind):
    """Apply the worker's settled result checks to the corresponding direct operation only."""
    detail = routines._settled_detail(operation_id, state, journal)
    expected = next((name for name, model in DIRECT_MODELS.items() if model.kind == kind), None)
    if (not expected or not detail or detail["operation"] != expected
            or [step["step"] for step in detail["steps"]] != list(DIRECT_STEPS[expected])
            or journal["result"].get("execution_id") != operation_id):
        return "unknown", None, None
    result = journal["result"]
    effect, _ = routines._proof(operation_id, state, journal, detail)
    if state == "succeeded":
        if (detail.get("execution_record") != "complete" or detail["outcome"] != "complete"
                or result.get("success") is not True or result.get("execution_state") != "recorded"
                or result.get("error_code")):
            effect = "unknown"
        else:
            effect = _complete_effect(journal, detail, effect)
    return effect, None, routines._project_detail(detail, effect)
