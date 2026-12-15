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
    "routing_verified", "previous_route_verified", "policy_restored",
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
        "previous_web_deployment_id",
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

    previous_web = target["previous_web_deployment_id"]
    _string(previous_web)
    if previous_web == _deployment(target, "web"):
        raise ValueError("previous and candidate web deployments must be distinct")


def _validate_attestation(value, fields=(), optional=()):
    required = (*fields, "verified_by", "evidence_id")
    _fields(value, required, optional)
    for key in required:
        _string(value[key])


def _validate_observation(obs):
    _fields(obs, {
        *IDENTITY, "schema_version", "source", "sequence", "observed_at",
        "schema_revision", "serving", "checks", "holds",
    }, ("action", "hold_resolutions"))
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
    hold_keys = set()
    for hold in obs["holds"]:
        _fields(hold, ("id", "owner", "reason", "review_at"))
        for key in ("id", "owner", "reason"):
            _string(hold[key])
        _time(hold["review_at"])
        key = hold["id"], hold["owner"]
        if key in hold_keys:
            raise ValueError("duplicate hold ID and owner")
        hold_keys.add(key)
    hold_resolutions = obs.get("hold_resolutions", [])
    if not isinstance(hold_resolutions, list):
        raise ValueError("hold_resolutions must be a list")
    for resolution in hold_resolutions:
        _validate_attestation(resolution, ("id", "owner"))
    if "action" in obs:
        action = obs["action"]
        _fields(action, ("id", "kind", "state"), ("resolution",))
        _string(action["id"])
        if action["kind"] not in ("migration", "worker", "promotion", "restore"):
            raise ValueError("unknown action kind")
        if action["state"] not in ("pending", "unknown", "resolved"):
            raise ValueError("unknown action state")

        if "resolution" in action:
            if action["state"] != "resolved":
                raise ValueError("only resolved actions can include a resolution")
            resolution = action["resolution"]
            _validate_attestation(resolution, ("outcome",), ("reconciles",))
            if resolution["outcome"] not in ("applied", "no_effect"):
                raise ValueError("unknown resolution outcome")
            reconciles = resolution.get("reconciles", [])
            if not isinstance(reconciles, list):
                raise ValueError("reconciles must be a list of evidence IDs")
            for evidence_id in reconciles:
                _string(evidence_id)


def _matches_identity(target, obs):
    return all(target[key] == obs[key] for key in IDENTITY)


def _require_scope(target, obs):
    if any(target[key] != obs[key] for key in ("release_id", "environment")):
        raise ValueError("observation identity does not match the release or environment")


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


def _previous_route(target, obs):
    return (
        obs["serving"].get("web") == target["previous_web_deployment_id"]
        and _has(obs, "previous_route_verified")
    )


def _resolution_matches_route(target, obs, action, target_alias):
    if action["kind"] != "promotion":
        return True
    if action["resolution"]["outcome"] == "applied":
        return target_alias
    return _previous_route(target, obs)


def _record_receipt(seen, key, evidence_id):
    receipts = seen.setdefault(key, set())
    new_receipt = evidence_id not in receipts
    receipts.add(evidence_id)
    return new_receipt


def _remember(target, observations):
    """Replay adverse facts and attestations using the original recording clock."""
    holds = {}
    hold_receipts = {}
    actions = {}
    terminal = {}
    conflicts = {}
    action_receipts = {}
    candidate_alias_seen = False
    for entry in observations:
        obs = entry["observation"]
        matches = _matches_identity(target, obs)
        age_at_record = _time(entry["recorded_at"]) - _time(obs["observed_at"])
        can_resolve = matches and timedelta(0) <= age_at_record <= MAX_AGE
        target_alias = obs["serving"].get("web") == _deployment(target, "web")
        candidate_alias_seen |= target_alias

        observed_holds = {(hold["id"], hold["owner"]): hold for hold in obs["holds"]}
        if can_resolve:
            for resolution in obs.get("hold_resolutions", []):
                if resolution["verified_by"] == resolution["owner"]:
                    key = resolution["id"], resolution["owner"]
                    new_receipt = _record_receipt(hold_receipts, key, resolution["evidence_id"])
                    # Retain reported holds even when the same snapshot claims resolution.
                    if new_receipt and key not in observed_holds:
                        holds.pop(key, None)
        holds.update(observed_holds)

        action = obs.get("action")
        if action is None:
            continue
        key = action["id"], action["kind"]
        if action["state"] != "resolved":
            actions[key] = action
            continue
        resolution = action.get("resolution")
        if not can_resolve or not resolution or resolution["verified_by"] != target["owner"]:
            if key not in terminal:
                actions.setdefault(key, {**action, "state": "unknown"})
            continue

        evidence_id = resolution["evidence_id"]
        new_receipt = _record_receipt(action_receipts, key, evidence_id)
        route_matches = _resolution_matches_route(target, obs, action, target_alias)
        if route_matches and key not in actions and key not in terminal:
            # A report of an unrecorded attempt still leaves an effect to reconcile.
            actions[key] = {**action, "state": "unknown"}
            continue

        previous = terminal.get(key)
        outstanding = conflicts.get(key, set())
        if outstanding and route_matches and new_receipt:
            cited = set(resolution.get("reconciles", []))
            if outstanding <= cited:
                conflicts.pop(key)
                actions.pop(key)
                terminal[key] = resolution
                continue
        if not route_matches or (previous and resolution["outcome"] != previous["outcome"]):
            terminal.setdefault(key, resolution)
            conflicts.setdefault(key, {terminal[key]["evidence_id"]}).add(evidence_id)
            actions[key] = {**action, "state": "unknown"}
        elif key in actions and not outstanding and new_receipt:
            # A later pending or unknown report must be resolved with unused evidence.
            actions.pop(key)
            terminal[key] = resolution
    return list(holds.values()), next(iter(actions.values()), None), candidate_alias_seen


def _evaluate(target, observations, now):
    holds, unresolved, candidate_alias_seen = _remember(target, observations)
    obs = observations[-1]["observation"] if observations else None
    evidence = "missing"
    if obs is not None:
        age = now - _time(obs["observed_at"])
        if not _matches_identity(target, obs):
            evidence = "conflicting"
        elif now < _time(observations[-1]["recorded_at"]):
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

    if candidate_alias_seen:
        if not _handoff_ready(target, obs):
            return report("HELD", "verify_routing", "Recheck the live candidate and service readiness.")
        if holds or not _has(obs, "policy_restored"):
            return report(
                "LIVE_HOLD_RETAINED", "review_retained_hold",
                "Confirm restoration of temporary controls and account for retained holds.",
            )
        return report("COMPLETE", "none", "Current route, services and policy restoration are verified.")

    if not _previous_route(target, obs) or _has(obs, "routing_verified"):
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
    previous_recorded_at = None
    for entry in ledger["observations"]:
        _fields(entry, ("recorded_at", "observation"))
        obs = entry["observation"]
        _validate_observation(obs)
        recorded_at = _time(entry["recorded_at"])
        if previous_recorded_at is not None and recorded_at < previous_recorded_at:
            raise ValueError("out-of-order recording timestamp in ledger")
        previous_recorded_at = recorded_at
        if _time(obs["observed_at"]) > recorded_at:
            raise ValueError("future-dated observation in ledger")
        _require_scope(ledger["target"], obs)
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
            _require_scope(ledger["target"], obs)
            recorded_at = _clock(args.now)
            observed_at = _time(obs["observed_at"])
            if observed_at > recorded_at:
                raise ValueError("future-dated observation")
            history = ledger["observations"]
            if history and recorded_at < _time(history[-1]["recorded_at"]):
                raise ValueError("out-of-order recording timestamp")
            if history and observed_at <= _time(history[-1]["observation"]["observed_at"]):
                raise ValueError("out-of-order observation timestamp")
            if any(
                previous["source"] == obs["source"] and previous["sequence"] >= obs["sequence"]
                for previous in (entry["observation"] for entry in history)
            ):
                raise ValueError("out-of-order observation sequence")
            history.append({"recorded_at": recorded_at.isoformat(), "observation": obs})
            ledger["revision"] += 1
        _write_ledger(path, ledger)
        return {"advisory": True, "revision": ledger["revision"], "effects": []}
    finally:
        os.close(fd)


def _clock(override):
    return _time(override) if override is not None else datetime.now(timezone.utc)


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
        if command != "start":
            subparser.add_argument("--now", help="Override the clock with an ISO-8601 timestamp")
    args = parser.parse_args(argv)
    try:
        if args.command in ("start", "observe"):
            result = _mutate(args)
        else:
            now = _clock(args.now)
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
