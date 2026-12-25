"""Retain linked source work in the keyed target operation's private intent.

This is a recovery record, never authority to write. Each source command still
passes normal admission, ownership checks, and the worker's live preconditions.
"""
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import or_, select

from raccoon.models.db import JobExecution
from raccoon.schemas.workshop_finalize_requests import (
    FinalizeArchiveRequest,
    FinalizeRaidRequest,
    FinalizeRestoreRequest,
)
from raccoon.services.operations.repository import ACTIVE_STATES, public_operation


class _Step(BaseModel):
    kind: Literal["raid_promotion", "archive_restore", "archive_append"]
    key: str = Field(strict=True, min_length=1, max_length=128, pattern=r"^[!-~]+$")
    source_name: str | None = Field(default=None, max_length=512)
    body: dict


class _Plan(BaseModel):
    steps: list[_Step] = Field(min_length=1, max_length=3)


_STEPS = {
    "raid_promotion": (FinalizeRaidRequest, "workshop_finalize_raids", "Finish pending tracks"),
    "archive_restore": (FinalizeRestoreRequest, "workshop_finalize_restore", "Finish archive restorations"),
    "archive_append": (FinalizeArchiveRequest, "workshop_archive_append", "Finish archiving removed tracks"),
}


def capture_source_plan(raw, target, desired, parent_key, connection):
    """Normalize a compact, ordered plan. The target order is stored only once."""
    if not parent_key:
        raise ValueError("A reviewed source plan requires an idempotency key.")
    steps = []
    keys = {parent_key}
    last = -1
    for step in _Plan.model_validate(raw).steps:
        index = list(_STEPS).index(step.kind)
        if index <= last or not step.key.strip() or step.key in keys:
            raise ValueError("Source steps need distinct keys and a fixed order.")
        last = index
        keys.add(step.key)
        schema, _, _ = _STEPS[step.kind]
        parsed = schema.model_validate({**step.body, "target_track_uris": desired})
        if parsed.inspect_only or parsed.source_playlist_id == target:
            raise ValueError("Invalid source request.")
        if step.kind != "archive_append" and parsed.source_playlist_id and not parsed.source_review:
            raise ValueError("A linked source requires a reviewed order.")
        exclude = {"inspect_only", "target_track_uris"}
        if getattr(parsed, "source_review", None) is None:
            exclude.add("source_review")
        body = parsed.model_dump(exclude=exclude)
        steps.append({"key": step.key, "kind": step.kind, "source_name": step.source_name, "body": body})
    return {"version": 1, "connection_id": connection.id, "spotify_id": connection.spotify_id, "steps": steps}


def _completed(operation):
    result = operation.get("result") or {}
    return (operation["state"] == "succeeded" and result.get("success") is True
            and result.get("status") in ("complete", "not_required"))


def _refused(operation):
    """The worker turned this step down before it sent Spotify anything.

    It counts its batches when it first stores a plan, and it sends nothing without one.
    """
    result = operation.get("result") or {}
    return operation["state"] == "failed" and (
        result.get("target_status") == "not_written"
        or result.get("status") == "failed" and not operation["progress"].get("total_batches")
    )


def still_open(receipt, order):
    """Whether a step of this save can still change something, or its outcome is unclear.

    A step runs only against the playlist exactly as saved. One that was
    refused, or can only be tried again on an order that is gone, is over.
    """
    children = {item["key"]: item["operation"] for item in receipt["children"]}
    over = set()
    for task in receipt["tasks"]:
        operation = children.get(task["key"])
        if operation is None:
            if not over.intersection(task["dependsOn"]):
                return True
        elif _completed(operation):
            continue
        elif (operation["result"] or {}).get("retryable") is True:
            if operation["state"] not in ("failed", "rolled_back") or order == receipt["track_uris"]:
                return True
        elif not _refused(operation):
            return True
        over.add(task["key"])
    return False


def _matching_child(children, row, key, kind, expected):
    # A re-reviewed retry has a different key. Never infer a retry from
    # similar work by the same person on the same playlist.
    linked = dict(expected, workshop_parent_key=row.request_key)
    for child in children:
        if (child.id <= row.id or child.kind != kind or not child.request_key
                or expected["playlist_id"] not in (child.targets or [])):
            continue
        intent = (child.payload or {}).get("intent")
        if intent == linked or (child.request_key == key and intent == expected):
            return child
    return None


def _receipt(storage, row, target, children):
    intent = row.intent
    tasks, observed = [], []
    for step in intent["source_plan"]["steps"]:
        key, kind = step["key"], step["kind"]
        _, operation_kind, label = _STEPS[kind]
        body = dict(step["body"], target_track_uris=intent["track_uris"])
        child = _matching_child(children, row, key, operation_kind, {"playlist_id": target, **body})
        if child:
            key = child.request_key
            observed.append({"key": key, "operation": public_operation(child)})
        source = body["source_playlist_id"]
        dependencies = [t["key"] for t in tasks if t["body"]["source_playlist_id"] == source
                        and kind == "archive_append"]
        tasks.append({
            "id": key, "key": key, "kind": kind, "label": label, "body": body,
            "source": {"id": source, "name": step["source_name"] or source} if source else None,
            "dependsOn": dependencies, "selectedCount": len(body.get("track_ids") or body.get("track_uris")),
        })
    if len(observed) == len(tasks) and all(_completed(item["operation"]) for item in observed):
        return None
    operation = public_operation(storage.get(JobExecution, row.id))
    recovery = operation["recovery"]
    if recovery.get("resolved_operation_id") or target in recovery.get("acknowledged_targets", []):
        return None
    return {
        "key": row.request_key, "operation": operation, "tasks": tasks, "children": observed,
        "baseline_track_uris": intent["baseline_track_uris"], "track_uris": intent["track_uris"],
        "reviewed_mode": intent.get("reviewed_mode"),
    }


def _unfinished(storage, workspace, target):
    """Read the unfinished saves for this owner, Spotify account and playlist, newest first.

    Batch lookups so a long history of completed saves doesn't require one
    query per playlist edit. Only load the target journal for open receipts.
    """
    plan = JobExecution.payload["intent"]["source_plan"]
    query = select(
        JobExecution.id, JobExecution.request_key, JobExecution.payload["intent"].label("intent"),
    ).where(
        JobExecution.workspace_id == workspace.id,
        JobExecution.kind == "workshop_commit",
        JobExecution.targets[0].as_string() == target,
        JobExecution.state.in_([*ACTIVE_STATES, "succeeded", "needs_attention"]),
        plan["version"].as_integer() == 1,
        plan["connection_id"].as_integer() == workspace.spotify_connection.id,
        plan["spotify_id"].as_string() == workspace.spotify_connection.spotify_id,
    ).order_by(JobExecution.id.desc())
    for rows in storage.execute(query.execution_options(yield_per=12)).partitions():
        keys = [step["key"] for row in rows for step in row.intent["source_plan"]["steps"]]
        parents = [row.request_key for row in rows]
        children = storage.scalars(select(JobExecution).where(
            JobExecution.workspace_id == workspace.id, JobExecution.id > rows[-1].id,
            JobExecution.kind.in_([entry[1] for entry in _STEPS.values()]),
            or_(JobExecution.request_key.in_(keys),
                JobExecution.payload["intent"]["workshop_parent_key"].as_string().in_(parents)),
        ).order_by(JobExecution.id.desc())).all()
        for row in rows:
            if receipt := _receipt(storage, row, target, children):
                yield receipt


def pending_source_save(storage, workspace, target, order):
    """The save to continue on this playlist, whose current order is ``order``, or None.

    Saves whose steps are over keep nobody waiting, but no refused one drops
    out of sight: those beside the returned one are listed in it.
    """
    saves = list(_unfinished(storage, workspace, target))
    if not saves:
        return None
    save = next((item for item in saves if still_open(item, order)), saves[0])
    refused = [item for item in saves if item is not save and not still_open(item, order)]
    return {**save, "refused": [{**item, "operation": {**item["operation"], "result": None}} for item in refused]}


def source_save_open(storage, workspace, target, order):
    """Whether a step of an earlier save still has to be settled before this playlist changes again."""
    return any(still_open(item, order) for item in _unfinished(storage, workspace, target))
