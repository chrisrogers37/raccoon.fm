"""Derive scheduled BasicShuffle proof from the frozen plan and wire journal."""

from collections import Counter
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import NoResultFound

from raccoon.services.operations.commands.routine_facts import plan_key
from raccoon.services.operations.journal import OperationDeferred
from raccoon.services.operations.planner import content, replay, state_hash
from raccoon.services.workspace_control import lock_claim_control

STARTER_TERMINAL_STEP = "starter.terminal.v1"
STARTER_ROLLBACK_STEP = "starter.rollback.v1"


def is_scheduled_starter(operation):
    return bool(
        operation.kind == "schedule_run"
        and operation.scheduled_for is not None
        and operation.starter_incarnation
        and (operation.payload or {}).get("command", {}).get("triggered_by") == "scheduler"
    )


def starter_grant_current(storage, operation):
    """Serialize with withdrawal while checking the execution's captured grant."""
    try:
        control = lock_claim_control(storage, operation.workspace_id)
    except NoResultFound:
        return False
    if control is None:
        raise OperationDeferred(datetime.now(timezone.utc) + timedelta(seconds=1))
    return not control.blocks_spotify and control.generation == operation.control_generation


def _leads_to(expected, baseline, batches, path):
    """Whether the recorded requests of a replacement take a playlist from `baseline` to `expected`.

    They are replayed as recorded, not planned again: a run keeps the requests it was recorded with.
    """
    try:
        states = [baseline, *replay(baseline, batches)]
        hashes = [state_hash(state) for state in states]
        return states[-1] == expected and all(
            (item["method"], item["path"], item["before_hash"], item["after_hash"])
            == ("POST" if index else "PUT", path, hashes[index], hashes[index + 1])
            for index, item in enumerate(batches)
        )
    except (KeyError, TypeError, ValueError):
        return False


def starter_readback_candidate(operation, document):
    """Return the sole target and change count if its full forward chain can be proved."""
    if (
        not is_scheduled_starter(operation)
        or document.get("phase") != "forward"
        or (document.get("status") != "succeeded" or document.get("abort") or document.get("compensation"))
    ):
        return None
    command = operation.payload["command"]
    definition = command.get("definition", {})
    target = command.get("playlist_id")
    if (definition.get("job_type"), definition.get("algorithm_name")) != ("shuffle", "BasicShuffle"):
        return None
    if operation.targets != [target]:
        return None
    boundaries = document.get("boundaries", {})
    accepted = boundaries.get("accepted", [])
    if boundaries.get("current") is not None or len(accepted) != 1 or accepted[0].get("name") != "shuffle":
        return None
    plans = document.get("plans", [])
    resources = document.get("resources", {})
    if len(plans) != 1 or set(resources) != {target} or (accepted[0].get("start"), accepted[0].get("end")) != (0, 1):
        return None
    prepared = document.get("runtime", {}).get("prepared", {}).get(plan_key("shuffle"), {})
    config = prepared.get("config", {})
    if (
        prepared.get("version"),
        config.get("workspace_id"),
        config.get("target_playlist_id"),
        config.get("algorithm_name"),
    ) != (1, operation.workspace_id, target, "BasicShuffle"):
        return None
    before = prepared.get("before", {}).get(target)
    desired = prepared.get("desired", {}).get(target)
    if not before or not desired:
        return None
    try:
        baseline, expected = content(before), content(desired)
        original, ordered = baseline["track_uris"], expected["track_uris"]
    except (KeyError, TypeError, ValueError):
        return None
    pins = config.get("locked_positions")
    if not isinstance(pins, list) or Counter(original) != Counter(ordered):
        return None
    for pin in pins:
        if not isinstance(pin, list) or len(pin) != 2:
            return None
        position, uri = pin
        if (
            type(position) is not int
            or not 0 <= position < len(original)
            or original[position] != uri
            or ordered[position] != uri
        ):
            return None
    stored, replacement = resources[target], plans[0]
    snapshot = before.get("snapshot_id")
    if (
        not isinstance(snapshot, str)
        or not snapshot
        or stored.get("snapshot_id") != snapshot
        or stored.get("baseline") != baseline
        or stored.get("scope") != "tracks"
        or replacement.get("kind") != "replace"
        or replacement.get("resource") != target
        or replacement.get("baseline") != baseline
        or replacement.get("desired") != expected
    ):
        return None
    batches = replacement.get("batches", [])
    if not _leads_to(expected, baseline, batches, f"/playlists/{target}/items"):
        return None
    known_snapshots = {snapshot}
    for recorded in batches:
        snapshot = recorded.get("snapshot_id")
        if (
            recorded.get("state") != "acknowledged"
            or recorded.get("inferred")
            or recorded.get("direct_ack") is not True
            or not isinstance(recorded.get("snapshot_before"), str)
            or recorded["snapshot_before"] not in known_snapshots
            or not isinstance(snapshot, str)
            or not snapshot
            or snapshot in known_snapshots
        ):
            return None
        known_snapshots.add(snapshot)
    return target, sum(left != right for left, right in zip(original, ordered))


def durable_starter_readback(document):
    """Read the bounded receipt committed under the grant lock with terminal finalization."""
    runtime = document.get("runtime", {})
    terminal = runtime.get("terminal_finalization", {})
    count = runtime.get("local_steps", {}).get(STARTER_TERMINAL_STEP)
    if terminal.get("state") == "succeeded" and terminal.get("done") is True and type(count) is int and count >= 0:
        return count
    return None


def durable_starter_rollback(document):
    """Confirm the terminal receipt for a restored playlist under the captured grant."""
    runtime = document.get("runtime", {})
    terminal = runtime.get("terminal_finalization", {})
    return (
        terminal.get("state") == "rolled_back"
        and terminal.get("done") is True
        and runtime.get("local_steps", {}).get(STARTER_ROLLBACK_STEP) is True
    )


def has_durable_starter_terminal(document, state):
    if state == "succeeded":
        return durable_starter_readback(document) is not None
    return state == "rolled_back" and durable_starter_rollback(document)


def starter_outcome(state, result, document, changed_positions):
    if state == "succeeded":
        if changed_positions is None:
            return "uncertain"
        return "verified" if changed_positions > 0 else "unchanged"
    if state == "rolled_back":
        return "rolled_back"
    if (
        state == "needs_attention"
        or result.get("target_status") == "unknown"
        or any(
            batch.get("state") in {"dispatched", "acknowledged"}
            for entry in document.get("plans", [])
            for batch in entry.get("batches", [])
        )
    ):
        return "uncertain"
    if result.get("status") == "skipped" or result.get("error_code") == "schedule_disabled":
        return "skipped"
    return "failed"
