"""Bind frozen complete resource reads to the journal, including read-only dependencies."""

from copy import deepcopy

from shuffify.services.operations.journal import NeedsAttention


def recover_verification_boundary(journal):
    """Recover an older worker's complete frozen action list before the first recovery read."""
    current = journal.doc.get("boundaries", {}).get("current")
    if not current or "verification_end" in current or journal.doc["phase"] != "forward":
        return
    name = current["name"]
    if name in {"rotate", "raid", "drip"}:
        key = f"routine.{name}.plan.v1"
    elif name in {"finalize_raids", "archive_append", "finalize_restore"}:
        key = "finalizer.plan.v1"
    elif name in {"unarchive", "dismiss_cleanup"}:
        key = "unarchive.plan.v1" if name == "unarchive" else "dismiss.cleanup.v1"
    else:
        return
    prepared = journal.doc.get("runtime", {}).get("prepared", {}).get(key)
    actions = prepared.get("actions") if isinstance(prepared, dict) else None
    plans = journal.doc["plans"][current["start"]:]
    if not isinstance(actions, list) or not actions or len(actions) != len(plans):
        return
    # A prefix or a different frozen intent cannot establish completion.
    for action, plan in zip(actions, plans):
        intent = plan.get("intent")
        if not isinstance(action, dict) or not isinstance(intent, dict):
            return
        if any(action.get(field) != intent.get(field) for field in ("kind", "resource", "track_uris", "position")):
            return
    journal.expect_verification(len(actions))


def observe_resources(runtime, before):
    """Persist/fresh-check all inputs before the first mutation; recovery keeps checking them."""
    for resource, frozen in sorted(before.items()):
        runtime.check_pending_control()
        runtime.journal.observe_resource(resource, expected_baseline=frozen)


def expected_baseline(runtime, resource, frozen):
    """Only our acknowledged writes can advance a frozen baseline's snapshot."""
    expected = deepcopy(frozen)
    for step in runtime.get_journal().get('plans', [])[:runtime.journal.cursor]:
        if step['resource'] != resource:
            continue
        for item in step['batches']:
            if item['state'] != 'acknowledged':
                raise NeedsAttention('unfinished_plan')
            if item.get('snapshot_id'):
                expected['snapshot_id'] = item['snapshot_id']
    return expected


def verify_resources(runtime, desired, label):
    after = {}
    for resource, frozen in desired.items():
        runtime.check_pending_control()
        expected = expected_baseline(runtime, resource, frozen)
        after[resource] = runtime.journal.read_for_verification(resource, label, expected)
    protect_verified_resources(runtime)
    return after


def protect_verified_resources(runtime):
    """Retain a composite's complete fresh proof before local control or output I/O."""
    current = runtime.journal.doc.get('boundaries', {}).get('current')
    if current is not None and runtime.verified_step_failure is None:
        runtime.protect_verified(current['name'], {})
