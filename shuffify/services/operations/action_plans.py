"""Persisted names and action matching for composite playlist writes.

Keep the v1 keys here when a writer moves to a newer format. Retire inference
only once all writers (including rollback versions) persist verification_end
and no resumable job or restorable backup can supply a boundaryless v1 step.
"""

FINALIZER_PLAN_V1 = "finalizer.plan.v1"
UNARCHIVE_PLAN_V1 = "unarchive.plan.v1"
DISMISS_CLEANUP_V1 = "dismiss.cleanup.v1"


def routine_plan_v1(step):
    return f"routine.{step}.plan.v1"


# Only these steps persisted an ordered action list. Shuffle has a routine
# key too, but its frozen data cannot establish a verification boundary.
_ACTION_KEYS_V1 = {
    "raid": routine_plan_v1("raid"),
    "rotate": routine_plan_v1("rotate"),
    "drip": routine_plan_v1("drip"),
    "finalize_raids": FINALIZER_PLAN_V1,
    "archive_append": FINALIZER_PLAN_V1,
    "finalize_restore": FINALIZER_PLAN_V1,
    "unarchive": UNARCHIVE_PLAN_V1,
    "dismiss_cleanup": DISMISS_CLEANUP_V1,
}


def _matches(action, plan):
    """Compare v1 intent fields. A remove records its revision guard on each batch."""
    if not isinstance(action, dict) or not isinstance(plan, dict):
        return False
    kind, resource, tracks = action.get("kind"), action.get("resource"), action.get("track_uris")
    if (kind not in ("add", "remove") or not isinstance(resource, str) or not resource
            or plan.get("kind") != kind or plan.get("resource") != resource
            or not isinstance(tracks, list) or not tracks
            or not all(isinstance(uri, str) and uri for uri in tracks)):
        return False

    intent = plan.get("intent")
    expected = {"kind": kind, "resource": resource, "track_uris": tracks}
    if kind == "add":
        # Rotation omits the position for appends. Drip prepends at integer zero.
        position = action.get("position")
        if position is not None and (type(position) is not int or position < 0):
            return False
        expected["position"] = position
        # Dict equality alone would treat False or 0.0 as the integer position 0.
        if not isinstance(intent, dict) or type(intent.get("position")) is not type(position):
            return False
    elif "position" in action:
        return False
    if intent != expected:
        return False

    batches = plan.get("batches")
    bound = action.get("snapshot_bound", False)
    return (type(bound) is bool and (not bound or kind == "remove")
            and isinstance(batches, list) and bool(batches)
            and all(isinstance(batch, dict) and batch.get("snapshot_bound", False) is bound for batch in batches))


def matches_frozen_actions(step, prepared, plans):
    """Require one matching plan per frozen action. The journal separately checks every acknowledgement."""
    key = _ACTION_KEYS_V1.get(step) if isinstance(step, str) else None
    frozen = prepared.get(key) if key and isinstance(prepared, dict) else None
    if not isinstance(frozen, dict):
        return False
    # Some v1 preparations (including dismissal) have no inner version.
    version = frozen.get("version", 1)
    if type(version) is not int or version != 1:
        return False
    actions = frozen.get("actions")
    return (isinstance(actions, list) and bool(actions) and len(actions) == len(plans)
            and all(_matches(action, plan) for action, plan in zip(actions, plans)))
