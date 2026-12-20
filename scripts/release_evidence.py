"""Match supplied runtime proof to a private release ledger without changing it."""

import argparse
import json
from pathlib import Path

from scripts import release_status as status

_OBSERVATION_KEYS = (*status.IDENTITY, "source", "sequence")
_ARTIFACT_KEYS = ("deployment_id", "digest", "build_id")
_BOOT_KEYS = (*_ARTIFACT_KEYS, "boot_id")
_WEB_KEYS = ("api_origin_id", "asset_digest")
_DIGEST = r"sha256:[0-9a-fA-F]{64}"
_FINGERPRINTS = {"candidate_sha", "candidate_tree", "digest", "asset_digest"}
_MISSING_IDS = {"unknown", "none", "null", "n/a"}
_MUTABLE_ARTIFACT_IDS = {"main", "latest"}


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _same_fields(left, right, keys):
    for key in keys:
        first, second = left[key], right[key]
        if key in _FINGERPRINTS and isinstance(first, str) and isinstance(second, str):
            first, second = first.lower(), second.lower()
        if first != second:
            return False
    return True


def _identifier(value, *, artifact=False):
    status._string(value)
    label = value.strip().casefold()
    _require(label not in _MISSING_IDS, "an identifier is an explicit placeholder")
    if artifact:
        _require(label not in _MUTABLE_ARTIFACT_IDS, "an artifact identifier is a mutable label")


def _timestamp(value):
    try:
        return status._time(value)
    except (ValueError, OverflowError):
        raise ValueError("expected an explicit, valid timestamp") from None


def _snapshot_fields(proof, keys, observed_at):
    status._fields(proof, (*keys, "verified_at"))
    _require(
        _timestamp(proof["verified_at"]) == observed_at,
        "the runtime proof was not verified at the current observation",
    )


def _bound_observation(binding, observation):
    status._fields(binding, (*_OBSERVATION_KEYS, "observed_at"))
    status._number(binding["sequence"])
    for key in (*status.IDENTITY, "source"):
        _identifier(binding[key])
    _require(
        _same_fields(binding, observation, _OBSERVATION_KEYS)
        and _timestamp(binding["observed_at"]) == _timestamp(observation["observed_at"]),
        "the proof identifies a different ledger observation",
    )


def _tested_candidate(checks, target):
    status._fields(checks, (
        "tested_sha", "tested_tree", "check_run_ids", "full_suite_passed", "skipped_count",
    ))
    status._items(checks["check_run_ids"])
    for check_run_id in checks["check_run_ids"]:
        _identifier(check_run_id)
    status._number(checks["skipped_count"])
    tested = {"candidate_sha": checks["tested_sha"], "candidate_tree": checks["tested_tree"]}
    _require("0" * 40 not in tested.values(), "a null Git object ID cannot identify tested code")
    _require(
        _same_fields(tested, target, tested)
        and target["candidate_sha"].lower() == target["tested_merge_sha"].lower(),
        "the tested commit and tree must match the planned release candidate",
    )
    _require(
        set(checks["check_run_ids"]) == set(target["check_run_ids"])
        and checks["full_suite_passed"] is True and checks["skipped_count"] == 0,
        "the exact planned check runs must pass the full suite with zero skips",
    )


def _artifact_identity(value):
    _identifier(value["deployment_id"], artifact=True)
    status._pattern(value["digest"], _DIGEST)
    _identifier(value["build_id"], artifact=True)


def _distinct_deployments(roles):
    _require(
        len({row["deployment_id"] for row in roles.values()}) == len(status.ROLES),
        "deployment IDs must identify distinct roles",
    )


def _build_provenance(artifacts, target):
    status._fields(artifacts, status.ROLES)
    for role, artifact in artifacts.items():
        web_fields = _WEB_KEYS if role == "web" else ()
        status._fields(artifact, (*_ARTIFACT_KEYS, "candidate_sha", "candidate_tree", *web_fields))
        _artifact_identity(artifact)
        _require(
            _same_fields(artifact, target, ("candidate_sha", "candidate_tree"))
            and _same_fields(artifact, target["artifacts"][role], ("deployment_id", "digest")),
            f"the {role} build does not match the planned candidate artifact",
        )
    _distinct_deployments(artifacts)
    _identifier(artifacts["web"]["api_origin_id"])
    status._pattern(artifacts["web"]["asset_digest"], _DIGEST)


def _serving_inventory(inventory, artifacts, observation, before_promotion, observed_at):
    _snapshot_fields(inventory, (
        "complete", "old_consumers_terminated", "old_consumers_restart_prevented", "serving",
    ), observed_at)
    _require(inventory["complete"] is True, "serving inventory is incomplete")
    _require(
        inventory["old_consumers_terminated"] is True
        and inventory["old_consumers_restart_prevented"] is True,
        "termination and restart prevention for old consumers are unverified",
    )
    rows = inventory["serving"]
    _require(
        isinstance(rows, list) and len(rows) == len(status.ROLES),
        "serving inventory needs exactly one API, worker and web route",
    )
    by_role = {}
    for row in rows:
        status._fields(row, ("role", *_ARTIFACT_KEYS), ("boot_id",))
        role = row["role"]
        _require(role in status.ROLES and role not in by_role, "unknown or duplicate serving role")
        fields = _ARTIFACT_KEYS if role == "web" else _BOOT_KEYS
        status._fields(row, ("role", *fields))
        _artifact_identity(row)
        if role != "web":
            _identifier(row["boot_id"])
        _require(
            row["deployment_id"] == observation["serving"][role],
            f"the serving {role} does not match the ledger observation",
        )
        if role != "web" or not before_promotion:
            _require(
                _same_fields(row, artifacts[role], _ARTIFACT_KEYS),
                f"the serving {role} does not match the built artifact",
            )
        by_role[role] = row
    _distinct_deployments(by_role)
    return by_role


def _consistent_build_ids(artifacts, serving):
    digests = {}
    for record in (*artifacts.values(), *serving.values()):
        digest = record["digest"].lower()
        previous = digests.setdefault(record["build_id"], digest)
        _require(previous == digest, "a build ID identifies more than one artifact digest")


def _database_ready(database, target, observation, observed_at):
    _snapshot_fields(database, ("database_id", "committed_revision", "objects_match", "evidence_id"), observed_at)
    _identifier(database["committed_revision"])
    _identifier(database["evidence_id"])
    _require(
        database["database_id"] == target["database_id"]
        and database["committed_revision"] == observation["schema_revision"] == target["schema_path"][-1]
        and database["objects_match"] is True,
        "the database, committed revision or expected schema objects are unverified",
    )


def _api_ready(api, serving, database, web_artifact, observed_at):
    _snapshot_fields(api, (
        *_BOOT_KEYS, "database_id", "origin_id", "booted", "started", "schema_revision", "route_healthy",
    ), observed_at)
    _require(_same_fields(api, serving, _BOOT_KEYS), "API proof is for a different serving boot")
    _require(api["database_id"] == database["database_id"], "API boot is connected to a different database")
    _require(
        api["origin_id"] == web_artifact["api_origin_id"]
        and api["schema_revision"] == database["committed_revision"]
        and api["booted"] is True and api["started"] is True and api["route_healthy"] is True,
        "API boot, startup, schema or route health is unverified for the expected origin",
    )


def _worker_ready(worker, serving, database_id, observed_at, now):
    _snapshot_fields(worker, (
        *_BOOT_KEYS, "database_id", "booted", "commands_compatible", "backlog_compatible", "queue_healthy",
        "boot_started_at", "last_queue_success_at", "last_queue_success_boot_id", "scheduler",
    ), observed_at)
    _require(_same_fields(worker, serving, _BOOT_KEYS), "worker proof is for a different serving boot")
    _require(worker["database_id"] == database_id, "worker queue is connected to a different database")
    _require(
        all(worker[key] is True for key in (
            "booted", "commands_compatible", "backlog_compatible", "queue_healthy",
        )),
        "worker startup, command and backlog compatibility or queue health is unverified",
    )
    boot_started = _timestamp(worker["boot_started_at"])
    queue_success = _timestamp(worker["last_queue_success_at"])
    _require(
        worker["last_queue_success_boot_id"] == serving["boot_id"]
        and boot_started <= queue_success <= observed_at
        and now - queue_success <= status.MAX_AGE,
        "the queue success must be recent and occur during the current serving boot",
    )
    scheduler = worker["scheduler"]
    _snapshot_fields(scheduler, (
        "database_id", "leader_deployment_id", "leader_boot_id", "connected", "connected_generation",
        "registered_generation", "registration_refreshed", "scheduler_running",
    ), observed_at)
    _require(scheduler["database_id"] == database_id, "scheduler is connected to a different database")
    _identifier(scheduler["connected_generation"])
    _require(
        scheduler["leader_deployment_id"] == serving["deployment_id"]
        and scheduler["leader_boot_id"] == serving["boot_id"]
        and scheduler["connected"] is True
        and scheduler["registered_generation"] == scheduler["connected_generation"]
        and scheduler["registration_refreshed"] is True
        and scheduler["scheduler_running"] is True,
        "the serving worker's leadership, connection, generation registration or scheduler is unverified",
    )


def _web_ready(web, web_artifact, live_web, observed_at):
    _snapshot_fields(web, (*_ARTIFACT_KEYS, *_WEB_KEYS, "live_deployment_id", "route_verified"), observed_at)
    _require(
        _same_fields(web, web_artifact, (*_ARTIFACT_KEYS, *_WEB_KEYS))
        and web["live_deployment_id"] == live_web["deployment_id"]
        and web["route_verified"] is True,
        "the web candidate, API origin, asset digest or observed live route does not match",
    )


def _report(reason=None, p1=None):
    return {
        "state": "MATCHED" if reason is None else "HELD",
        "reasons": [] if reason is None else [reason],
        "advisory": True,
        "effects": [],
        "ledger_revision": p1["revision"] if p1 else None,
        "ledger_state": p1["state"] if p1 else None,
        "retained_hold_count": len(p1["retained_holds"]) if p1 else None,
    }


def evaluate(ledger, evidence, now):
    """Match an independent proof bundle against a validated ledger and aware clock."""
    now = _timestamp(now)
    target = ledger["target"]
    p1 = status._evaluate(target, ledger["observations"], now)
    p1["revision"] = ledger["revision"]
    before_promotion = p1["next_action"] == "review_promotion"
    if p1["evidence"] != "current":
        return _report("The latest matching ledger observation must be current.", p1)
    if not before_promotion and p1["state"] not in ("LIVE_HOLD_RETAINED", "COMPLETE"):
        return _report("The ledger has not reached an eligible handoff.", p1)

    observation = p1["latest_observation"]
    if not before_promotion and status._has(observation, "previous_route_verified"):
        return _report("The ledger claims both web routes are live.", p1)
    section = "Evidence bundle"
    try:
        status._fields(evidence, (
            "schema_version", "observation", "checks", "artifacts", "inventory",
            "database", "api", "worker", "web",
        ))
        status._version(evidence["schema_version"])
        section = "Observation"
        _bound_observation(evidence["observation"], observation)
        observed_at = _timestamp(observation["observed_at"])
        section = "Candidate checks"
        _tested_candidate(evidence["checks"], target)
        section = "Build provenance"
        _build_provenance(evidence["artifacts"], target)
        section = "Serving inventory"
        serving = _serving_inventory(
            evidence["inventory"], evidence["artifacts"], observation, before_promotion, observed_at,
        )
        _consistent_build_ids(evidence["artifacts"], serving)
        section = "Database"
        _database_ready(evidence["database"], target, observation, observed_at)
        section = "API"
        _api_ready(
            evidence["api"], serving["api"], evidence["database"], evidence["artifacts"]["web"], observed_at,
        )
        section = "Worker"
        _worker_ready(
            evidence["worker"], serving["worker"], evidence["database"]["database_id"],
            observed_at, now,
        )
        section = "Web"
        _web_ready(evidence["web"], evidence["artifacts"]["web"], serving["web"], observed_at)
    except ValueError as error:
        return _report(f"{section}: {error}.", p1)
    return _report(p1=p1)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("--now", help="Override the clock with an explicit timestamp for replay.")
    args = parser.parse_args(argv)
    try:
        now = status._clock(args.now)
        ledger = status._read_ledger(args.ledger)
    except (OSError, ValueError, OverflowError, RecursionError):
        report = _report("The ledger or evaluation clock could not be read or validated.")
    else:
        try:
            evidence = status._read_json(args.evidence)
        except (OSError, ValueError, RecursionError):
            evidence = None
        report = evaluate(ledger, evidence, now)
    print(json.dumps(report))
    return int(report["state"] == "HELD")


if __name__ == "__main__":
    raise SystemExit(main())
