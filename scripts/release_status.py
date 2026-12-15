#!/usr/bin/env python3
"""Evaluate supplied release evidence and keep a private, local handoff ledger."""

import argparse
import fcntl
import json
import os
import re
import stat
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROLES = ("api", "worker", "web")
IDENTITY = ("release_id", "environment", "owner", "candidate_sha", "database_id")
CHECKS = {
    "candidate_checks", "exclusive_control", "producers_closed",
    "old_consumers_exited", "schema_verified", "api_ready", "worker_ready",
    "scheduler_ready", "staged_web_ready", "client_compatible",
    "routing_verified", "policy_restored",
}
MAX_AGE = timedelta(seconds=300)


def _fields(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() <= (
        set(required) | set(optional)
    ):
        raise ValueError("missing or unexpected fields")


def _string(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError("expected a nonempty string of at most 256 characters")


def _pattern(value, pattern):
    _string(value)
    if not re.fullmatch(pattern, value):
        raise ValueError("invalid commit or artifact fingerprint")


def _version(value):
    if type(value) is not int or value != 1:
        raise ValueError("expected schema_version 1")


def _number(value):
    if type(value) is not int or value < 0:
        raise ValueError("expected a nonnegative integer")


def _time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("expected a timestamp with an explicit time zone")
    return value.astimezone(timezone.utc)


def _items(values):
    if not isinstance(values, list) or not values:
        raise ValueError("expected a nonempty list")
    for value in values:
        _string(value)
    if len(set(values)) != len(values):
        raise ValueError("list entries must be unique")


def _validate_target(target):
    commits = ("candidate_sha", "candidate_tree", "tested_pr_head_sha", "tested_merge_sha")
    _fields(target, {
        *IDENTITY, *commits, "schema_version", "check_run_ids", "schema_path", "artifacts",
    })
    _version(target["schema_version"])
    for key in IDENTITY:
        _string(target[key])
    for key in commits:
        _pattern(target[key], r"[0-9a-fA-F]{40}")
    _items(target["check_run_ids"])
    _items(target["schema_path"])
    _fields(target["artifacts"], ROLES)
    for artifact in target["artifacts"].values():
        _fields(artifact, ("deployment_id", "digest"))
        _string(artifact["deployment_id"])
        _pattern(artifact["digest"], r"sha256:[0-9a-fA-F]{64}")


def _validate_observation(obs):
    _fields(obs, {
        *IDENTITY, "schema_version", "source", "sequence", "observed_at",
        "schema_revision", "serving", "checks", "holds",
    }, ("action",))
    _version(obs["schema_version"])
    for key in (*IDENTITY, "source"):
        _string(obs[key])
    _pattern(obs["candidate_sha"], r"[0-9a-fA-F]{40}")
    _number(obs["sequence"])
    _time(obs["observed_at"])
    if obs["schema_revision"] is not None:
        _string(obs["schema_revision"])
    _fields(obs["serving"], (), ROLES)
    for value in obs["serving"].values():
        if value is not None:
            _string(value)
    _fields(obs["checks"], (), CHECKS)
    if any(type(value) is not bool for value in obs["checks"].values()):
        raise ValueError("checks must be booleans")
    if not isinstance(obs["holds"], list):
        raise ValueError("holds must be a list")
    hold_ids = set()
    for hold in obs["holds"]:
        _fields(hold, ("id", "owner", "reason", "review_at"))
        for key in ("id", "owner", "reason"):
            _string(hold[key])
        _time(hold["review_at"])
        if hold["id"] in hold_ids:
            raise ValueError("duplicate hold ID")
        hold_ids.add(hold["id"])
    if "action" in obs:
        action = obs["action"]
        _fields(action, ("id", "kind", "state"))
        _string(action["id"])
        if action["kind"] not in ("migration", "worker", "promotion", "restore"):
            raise ValueError("unknown action kind")
        if action["state"] not in ("pending", "unknown", "resolved"):
            raise ValueError("unknown action state")


def _matches_identity(target, obs):
    return all(target[key] == obs[key] for key in IDENTITY)


def _deployment(target, role):
    return target["artifacts"][role]["deployment_id"]


def _has(obs, *names):
    return all(obs["checks"].get(name) is True for name in names)


def _target_route(target, obs):
    return (
        _has(obs, "routing_verified")
        and all(obs["serving"].get(role) == _deployment(target, role) for role in ROLES)
    )


def _handoff_ready(target, obs):
    return (
        _target_route(target, obs)
        and obs["schema_revision"] == target["schema_path"][-1]
        and _has(
            obs, "candidate_checks", "exclusive_control", "schema_verified",
            "api_ready", "worker_ready", "scheduler_ready", "client_compatible",
            "old_consumers_exited",
        )
    )


def _remember(target, observations, now):
    """Carry forward holds, unresolved actions and evidence of past promotion."""
    holds = {}
    actions = {}
    promoted = False
    for index, obs in enumerate(observations):
        if not _matches_identity(target, obs):
            continue
        observed_at = _time(obs["observed_at"])
        if observed_at > now:
            continue
        latest = index == len(observations) - 1
        can_resolve = not latest or now - observed_at <= MAX_AGE
        target_alias = obs["serving"].get("web") == _deployment(target, "web")
        promoted |= target_alias

        observed_holds = {hold["id"]: hold for hold in obs["holds"]}
        if (
            can_resolve and not observed_holds
            and _handoff_ready(target, obs) and _has(obs, "policy_restored")
        ):
            holds = {
                key: hold for key, hold in holds.items()
                if hold["owner"] != target["owner"]
            }
        for key, hold in observed_holds.items():
            if key not in holds or hold["owner"] == holds[key]["owner"]:
                holds[key] = hold

        action = obs.get("action")
        if action is None:
            continue
        key = action["id"], action["kind"]
        resolved = action["state"] == "resolved"
        if can_resolve and resolved and (action["kind"] != "promotion" or target_alias):
            actions.pop(key, None)
        elif not resolved or action["kind"] == "promotion":
            actions[key] = action
    return list(holds.values()), next(iter(actions.values()), None), promoted


def _evaluate(target, observations, now):
    holds, unresolved, promoted = _remember(target, observations, now)
    obs = observations[-1] if observations else None
    evidence = "missing"
    if obs is not None:
        age = now - _time(obs["observed_at"])
        if not _matches_identity(target, obs):
            evidence = "conflicting"
        elif age < timedelta(0):
            evidence = "future"
        elif age > MAX_AGE:
            evidence = "stale"
        else:
            evidence = "current"

    def report(state, next_action, reason):
        return {
            "advisory": True,
            "state": state,
            "next_action": next_action,
            "reasons": [reason],
            "effects": [],
            "retained_holds": holds,
            "release_id": target["release_id"],
            "environment": target["environment"],
            "owner": target["owner"],
            "candidate_sha": target["candidate_sha"],
            "expected_schema_revision": target["schema_path"][-1],
            "planned_deployments": {role: _deployment(target, role) for role in ROLES},
            "evidence": evidence,
            "latest_observation": obs,
        }

    if unresolved:
        state = "PROMOTION_UNKNOWN" if unresolved["kind"] == "promotion" else "HELD"
        reason = f"Reconcile action {unresolved['id']} ({unresolved['kind']}) with fresh evidence."
        return report(state, "reconcile_action", reason)
    if evidence in ("missing", "conflicting"):
        return report("HELD", "collect_evidence", "Supply evidence matching the release target.")
    if evidence != "current":
        return report("HELD", "collect_evidence", "The latest evidence is stale or future-dated.")
    if not _has(obs, "candidate_checks", "exclusive_control"):
        return report("HELD", "verify_control", "Confirm the candidate checks and exclusive control.")
    if set(obs["serving"]) != set(ROLES):
        return report("HELD", "collect_evidence", "Observe the serving identity of every role.")

    if promoted:
        if not _handoff_ready(target, obs):
            return report("HELD", "verify_routing", "Recheck the live candidate and service readiness.")
        if holds or not _has(obs, "policy_restored"):
            return report(
                "LIVE_HOLD_RETAINED", "review_retained_hold",
                "Confirm restoration of temporary controls and account for retained holds.",
            )
        return report("COMPLETE", "none", "Current route, services and policy restoration are verified.")

    if obs["serving"]["web"] is None or _has(obs, "routing_verified"):
        return report("HELD", "verify_routing", "Reconcile the observed route before considering promotion.")
    if not _has(obs, "producers_closed", "old_consumers_exited"):
        return report("HELD", "confirm_drain", "Verify producer closure and old consumer exit.")
    revision = obs["schema_revision"]
    if revision != target["schema_path"][-1] or not _has(obs, "schema_verified"):
        state = "QUIESCED" if revision == target["schema_path"][0] else "MIGRATING"
        return report(state, "inspect_migration", "Inspect actual committed schema against the target path.")
    if obs["serving"]["api"] != _deployment(target, "api") or not _has(obs, "api_ready"):
        return report("MIGRATING", "verify_api", "Verify the target API deployment and readiness.")
    if obs["serving"]["worker"] != _deployment(target, "worker") or not _has(
        obs, "worker_ready", "scheduler_ready"
    ):
        return report("API_READY", "verify_worker", "Verify the target worker and scheduler handoff.")
    if not _has(obs, "staged_web_ready", "client_compatible"):
        return report("WORKER_READY", "verify_web", "Verify the staged web artifact and client compatibility.")
    return report("WORKER_READY", "review_promotion", "Review the exact staged artifact for promotion.")


def evaluate(target, observation, now):
    """Return one advisory next action from a target and a supplied snapshot."""
    _validate_target(target)
    if observation is not None:
        _validate_observation(observation)
    return _evaluate(target, [] if observation is None else [observation], _time(now))


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _read_json(path):
    with path.open(encoding="utf-8") as file:
        return json.load(file, object_pairs_hook=_unique_object)


def _ensure_private_regular(fd):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
        raise ValueError("ledger and lock must be private regular files owned by the operator")


def _read_ledger(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as file:
        _ensure_private_regular(file.fileno())
        ledger = json.load(file, object_pairs_hook=_unique_object)
    _fields(ledger, ("schema_version", "revision", "target", "observations"))
    _version(ledger["schema_version"])
    _number(ledger["revision"])
    _validate_target(ledger["target"])
    if not isinstance(ledger["observations"], list) or ledger["revision"] != len(ledger["observations"]):
        raise ValueError("invalid ledger observation history")
    for obs in ledger["observations"]:
        _validate_observation(obs)
    return ledger


def _write_ledger(path, ledger):
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(ledger, file, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _mutate(args):
    path = args.ledger
    lock_path = path.with_name(f"{path.name}.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        _ensure_private_regular(fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        if args.command == "start":
            if os.path.lexists(path):
                raise ValueError("ledger already exists")
            target = _read_json(args.target)
            _validate_target(target)
            ledger = {"schema_version": 1, "revision": 0, "target": target, "observations": []}
        else:
            ledger = _read_ledger(path)
            if args.expect_revision != ledger["revision"]:
                raise ValueError("ledger revision conflict")
            obs = _read_json(args.observation)
            _validate_observation(obs)
            if any(ledger["target"][key] != obs[key] for key in ("release_id", "environment")):
                raise ValueError("observation identity does not match the release or environment")
            history = ledger["observations"]
            if history and _time(obs["observed_at"]) <= _time(history[-1]["observed_at"]):
                raise ValueError("out-of-order observation timestamp")
            if any(
                previous["source"] == obs["source"] and previous["sequence"] >= obs["sequence"]
                for previous in history
            ):
                raise ValueError("out-of-order observation sequence")
            history.append(obs)
            ledger["revision"] += 1
        _write_ledger(path, ledger)
        return {"advisory": True, "revision": ledger["revision"], "effects": []}
    finally:
        os.close(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("start", "observe", "status", "resume"):
        subparser = commands.add_parser(command)
        subparser.add_argument("ledger", type=Path)
        if command == "start":
            subparser.add_argument("target", type=Path)
        elif command == "observe":
            subparser.add_argument("observation", type=Path)
            subparser.add_argument("--expect-revision", type=int, required=True)
        else:
            subparser.add_argument("--now", help="Override the clock with an ISO-8601 timestamp")
    args = parser.parse_args(argv)
    try:
        if args.command in ("start", "observe"):
            result = _mutate(args)
        else:
            now = _time(args.now) if args.now is not None else datetime.now(timezone.utc)
            ledger = _read_ledger(args.ledger)
            result = _evaluate(ledger["target"], ledger["observations"], now)
            result["revision"] = ledger["revision"]
    except (OSError, ValueError) as error:
        print(f"release_status: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
