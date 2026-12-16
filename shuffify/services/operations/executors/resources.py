"""Bind frozen complete resource reads to the journal, including read-only dependencies."""

from copy import deepcopy

from shuffify.services.operations.action_plans import matches_frozen_actions
from shuffify.services.operations.journal import NeedsAttention


def recover_verification_boundary(journal):
    """Recover an older worker's complete frozen action list before the first recovery read."""
    document = journal.doc
    boundaries = document.get("boundaries")
    current = boundaries.get("current") if isinstance(boundaries, dict) else None
    if not isinstance(current, dict) or "verification_end" in current or document.get("phase") != "forward":
        return
    if type(boundaries.get("revision")) is not int or boundaries["revision"] < 0:
        return
    start, plans = current.get("start"), document.get("plans")
    if type(start) is not int or start < 0 or not isinstance(plans, list):
        return
    runtime = document.get("runtime")
    prepared = runtime.get("prepared") if isinstance(runtime, dict) else None
    active = plans[start:]
    if matches_frozen_actions(current.get("name"), prepared, active):
        journal.expect_verification(len(active))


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
