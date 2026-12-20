"""Compare independent, invented release proof with the existing #390 ledger."""

import json
import subprocess
import sys
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from scripts.release_evidence import evaluate

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "releases"
PROOF = FIXTURES / "390-evidence.json"
RUNTIME_SECTIONS = ("inventory", "database", "api", "worker", "web", "scheduler")


@pytest.fixture
def evidence():
    return json.loads(PROOF.read_text())


@pytest.fixture
def scenario():
    return json.loads((FIXTURES / "390.json").read_text())


def _ledger(scenario, length=10):
    return {
        "schema_version": 1,
        "target": scenario["target"],
        "revision": length,
        "observations": [
            {"observation": item["observation"], "recorded_at": scenario["now"]}
            for item in scenario["timeline"][:length]
        ],
    }


def _check(scenario, evidence, *, length=10, now=None, expected="HELD"):
    ledger = _ledger(scenario, length)
    before = deepcopy((ledger, evidence))
    report = evaluate(ledger, evidence, now or datetime.fromisoformat(scenario["now"]))
    assert (ledger, evidence) == before
    assert report["advisory"] is True
    assert report["effects"] == []
    assert report["state"] == expected, report
    if expected == "HELD":
        assert report["reasons"]
    return report


def _serving(evidence, role):
    return next(row for row in evidence["inventory"]["serving"] if row["role"] == role)


def _runtime_section(evidence, name):
    return evidence["worker"]["scheduler"] if name == "scheduler" else evidence[name]


def _bind_snapshot(scenario, evidence, length):
    latest = scenario["timeline"][length - 1]["observation"]
    evidence["observation"] = {key: latest[key] for key in evidence["observation"]}
    for name in RUNTIME_SECTIONS:
        _runtime_section(evidence, name)["verified_at"] = latest["observed_at"]


def test_staged_build_matches_without_releasing_the_live_hold(scenario, evidence):
    target = scenario["target"]
    assert target["tested_pr_head_sha"] != target["candidate_sha"]
    report = _check(scenario, evidence, expected="MATCHED")
    assert report["retained_hold_count"] == 1
    assert report["ledger_revision"] == 10


@pytest.mark.parametrize("length, holds", [(13, 1), (14, 0)])
def test_live_alias_needs_fresh_candidate_inventory(scenario, evidence, length, holds):
    _bind_snapshot(scenario, evidence, length)
    _check(scenario, evidence, length=length)
    serving = _serving(evidence, "web")
    for key in ("deployment_id", "digest", "build_id"):
        serving[key] = evidence["artifacts"]["web"][key]
    _check(scenario, evidence, length=length)
    evidence["web"]["live_deployment_id"] = serving["deployment_id"]
    report = _check(scenario, evidence, length=length, expected="MATCHED")
    assert report["retained_hold_count"] == holds

    # A snapshot cannot verify two different live routes at once.
    scenario["timeline"][length - 1]["observation"]["checks"]["previous_route_verified"] = True
    _check(scenario, evidence, length=length)


@pytest.mark.parametrize("section", RUNTIME_SECTIONS)
def test_fresh_wrapper_cannot_reuse_earlier_runtime_evidence(scenario, evidence, section):
    stale_at = evidence["observation"]["observed_at"]
    latest = scenario["timeline"][9]["observation"]
    latest["observed_at"] = "2026-12-15T14:25:30Z"
    _bind_snapshot(scenario, evidence, 10)
    evidence["worker"]["last_queue_success_at"] = "2026-12-15T14:25:29Z"
    _check(scenario, evidence, expected="MATCHED")

    old = _runtime_section(evidence, section)
    old["verified_at"] = stale_at
    _check(scenario, evidence)
    del old["verified_at"]
    _check(scenario, evidence)


def test_matching_artifacts_cannot_override_an_unknown_promotion(scenario, evidence):
    observation = scenario["timeline"][10]["observation"]
    candidate = evidence["artifacts"]["web"]
    observation["serving"]["web"] = candidate["deployment_id"]
    del observation["checks"]["previous_route_verified"]
    observation["checks"]["routing_verified"] = True
    _serving(evidence, "web").update({key: candidate[key] for key in ("deployment_id", "digest", "build_id")})
    evidence["web"]["live_deployment_id"] = candidate["deployment_id"]
    _bind_snapshot(scenario, evidence, 11)

    report = _check(scenario, evidence, length=11)
    assert report["ledger_state"] == "PROMOTION_UNKNOWN"
    assert report["reasons"] == ["The ledger has not reached an eligible handoff."]

    del observation["action"]
    _check(scenario, evidence, length=11, expected="MATCHED")


@pytest.mark.parametrize("record, field", [("checks", "tested_sha"), ("target", "tested_merge_sha")])
def test_a_different_commit_with_the_same_tree_is_not_the_candidate(scenario, evidence, record, field):
    receipt = evidence["checks"] if record == "checks" else scenario["target"]
    receipt[field] = scenario["target"]["tested_pr_head_sha"]
    _check(scenario, evidence)


@pytest.mark.parametrize("target_field, tested_field", [
    ("candidate_sha", "tested_sha"), ("candidate_tree", "tested_tree"),
])
def test_null_git_object_ids_are_not_tested_code(scenario, evidence, target_field, tested_field):
    null = "0" * 40
    scenario["target"][target_field] = evidence["checks"][tested_field] = null
    for artifact in evidence["artifacts"].values():
        artifact[target_field] = null
    if target_field == "candidate_sha":
        scenario["target"]["tested_merge_sha"] = evidence["observation"]["candidate_sha"] = null
        for entry in scenario["timeline"]:
            entry["observation"]["candidate_sha"] = null
    _check(scenario, evidence)


@pytest.mark.parametrize("role", ["api", "worker", "web"])
@pytest.mark.parametrize("field", ["candidate_sha", "candidate_tree", "deployment_id", "digest", "build_id"])
def test_each_role_needs_matching_build_provenance(scenario, evidence, role, field):
    replacements = {
        "candidate_sha": "a" * 40,
        "candidate_tree": "b" * 40,
        "deployment_id": "other-deployment",
        "digest": "sha256:" + "d" * 64,
        "build_id": "other-build",
    }
    evidence["artifacts"][role][field] = replacements[field]
    _check(scenario, evidence)


@pytest.mark.parametrize("role", ["api", "worker", "web"])
@pytest.mark.parametrize("change", ["missing", "duplicate", "unexpected_deployment"])
def test_complete_inventory_excludes_extra_consumers_and_drift(scenario, evidence, role, change):
    rows = evidence["inventory"]["serving"]
    row = _serving(evidence, role)
    if change == "missing":
        rows.remove(row)
    elif change == "duplicate":
        rows.append(row.copy())
    else:
        row["deployment_id"] = "unexpected-deployment"
    _check(scenario, evidence)


@pytest.mark.parametrize("path, wrong", [
    ("observation.environment", "elsewhere"),
    ("observation.database_id", "other-db"),
    ("observation.sequence", 9),
    ("observation.observed_at", "2026-12-15T14:25:09Z"),
    ("checks.tested_tree", "b" * 40),
    ("checks.check_run_ids", ["different-run"]),
    ("checks.check_run_ids", ["fixture-check-1", "fixture-check-1"]),
    ("checks.full_suite_passed", False),
    ("checks.skipped_count", 1),
    ("checks.skipped_count", False),
    ("inventory.complete", 1),
    ("inventory.old_consumers_terminated", False),
    ("inventory.old_consumers_restart_prevented", False),
    ("database.committed_revision", "ae35f178db91"),
    ("database.objects_match", False),
    ("database.evidence_id", " Unknown "),
    ("api.database_id", "other-db-at-same-schema"),
    ("api.boot_id", "old-boot"),
    ("api.booted", False),
    ("api.started", False),
    ("api.route_healthy", False),
    ("api.schema_revision", "ae35f178db91"),
    ("worker.database_id", "other-db-at-same-schema"),
    ("worker.boot_id", "old-boot"),
    ("worker.booted", False),
    ("worker.commands_compatible", False),
    ("worker.backlog_compatible", False),
    ("worker.queue_healthy", False),
    ("worker.last_queue_success_at", "2026-12-15T14:25:04Z"),
    ("worker.last_queue_success_boot_id", "previous-boot"),
    ("worker.boot_started_at", "2026-12-15T14:25:10Z"),
    ("worker.last_queue_success_at", "2026-12-15T14:25:11Z"),
    ("worker.scheduler.leader_deployment_id", "old-leader"),
    ("worker.scheduler.leader_boot_id", "other-boot"),
    ("worker.scheduler.database_id", "other-direct-db"),
    ("worker.scheduler.connected", False),
    ("worker.scheduler.registered_generation", "stale-generation"),
    ("worker.scheduler.registration_refreshed", False),
    ("worker.scheduler.scheduler_running", False),
    ("web.api_origin_id", "other-origin"),
    ("web.asset_digest", "sha256:" + "e" * 64),
    ("web.live_deployment_id", "web-candidate"),
    ("web.route_verified", False),
])
def test_missing_or_contradictory_evidence_holds(scenario, evidence, path, wrong):
    *parents, field = path.split(".")
    record = evidence
    for key in parents:
        record = record[key]
    record[field] = wrong
    _check(scenario, evidence)
    del record[field]
    _check(scenario, evidence)


def test_rebuild_for_different_api_origin_fails_even_when_web_records_agree(scenario, evidence):
    evidence["web"]["api_origin_id"] = evidence["artifacts"]["web"]["api_origin_id"] = "wrong-origin"
    _check(scenario, evidence)


def test_old_worker_alongside_current_leader_is_still_a_consumer(scenario, evidence):
    rows = evidence["inventory"]["serving"]
    rows.append({**_serving(evidence, "worker"), "deployment_id": "old-worker", "boot_id": "standby"})
    _check(scenario, evidence)


def test_fingerprint_hex_case_does_not_change_identity(scenario, evidence):
    sha = "abcde" * 8
    target = scenario["target"]
    target["candidate_sha"] = sha
    target["tested_merge_sha"] = sha.upper()
    for item in scenario["timeline"]:
        item["observation"]["candidate_sha"] = sha
    evidence["observation"]["candidate_sha"] = sha.upper()
    evidence["checks"]["tested_sha"] = sha.upper()
    for artifact in evidence["artifacts"].values():
        artifact["candidate_sha"] = sha.upper()
    evidence["artifacts"]["api"]["digest"] = "sha256:" + "A" * 64
    evidence["web"]["asset_digest"] = "sha256:" + "D" * 64
    _check(scenario, evidence, expected="MATCHED")


def test_serving_and_build_records_cannot_retarget_the_planned_digest(scenario, evidence):
    worker = _serving(evidence, "worker")
    for record in (worker, evidence["artifacts"]["worker"], evidence["worker"]):
        record["digest"] = "sha256:" + "f" * 64
    _check(scenario, evidence)


@pytest.mark.parametrize("role", ["worker", "previous_web"])
def test_one_build_id_cannot_name_different_artifacts(scenario, evidence, role):
    source = evidence["artifacts"]["api"]
    if role == "worker":
        for record in (evidence["artifacts"]["worker"], _serving(evidence, "worker"), evidence["worker"]):
            record["build_id"] = source["build_id"]
    else:
        _serving(evidence, "web")["build_id"] = source["build_id"]
    _check(scenario, evidence)


def test_shared_image_still_requires_distinct_role_deployments(scenario, evidence):
    api = _serving(evidence, "api")
    target = scenario["target"]["artifacts"]
    api_records = (target["api"], evidence["artifacts"]["api"], api, evidence["api"])
    for record in api_records:
        record["digest"] = target["worker"]["digest"]
    for record in api_records[1:]:
        record["build_id"] = evidence["artifacts"]["worker"]["build_id"]
    _check(scenario, evidence, expected="MATCHED")
    for record in api_records:
        record["deployment_id"] = target["worker"]["deployment_id"]
    scenario["timeline"][9]["observation"]["serving"]["api"] = target["worker"]["deployment_id"]
    _check(scenario, evidence)


@pytest.mark.parametrize("placeholder", ["unknown", "main", "latest"])
def test_matching_placeholder_build_ids_are_not_provenance(scenario, evidence, placeholder):
    api = _serving(evidence, "api")
    api["build_id"] = evidence["api"]["build_id"] = evidence["artifacts"]["api"]["build_id"] = placeholder
    _check(scenario, evidence)


def test_placeholder_generations_cannot_prove_registration(scenario, evidence):
    scheduler = evidence["worker"]["scheduler"]
    scheduler["connected_generation"] = scheduler["registered_generation"] = "unknown"
    _check(scenario, evidence)


@pytest.mark.parametrize(("age", "state", "reasons"), [
    (300, "MATCHED", []),
    (301, "HELD", ["Worker: the queue success must be recent and occur during the current serving boot."]),
])
def test_queue_success_age_is_measured_at_evaluation(scenario, evidence, age, state, reasons):
    now = datetime.fromisoformat(scenario["now"])
    worker = evidence["worker"]
    worker["boot_started_at"] = (now - timedelta(seconds=302)).isoformat()
    worker["last_queue_success_at"] = (now - timedelta(seconds=age)).isoformat()

    report = _check(scenario, evidence, now=now, expected=state)
    assert report["reasons"] == reasons


def test_stale_or_future_snapshot_holds(scenario, evidence):
    now = datetime.fromisoformat(scenario["now"])
    _check(scenario, evidence, now=now + timedelta(minutes=5))
    _check(scenario, evidence, now=now - timedelta(minutes=1))


def test_read_only_command_rejects_duplicate_keys_without_echoing_input(scenario, tmp_path):
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps(_ledger(scenario)))
    ledger.chmod(0o600)
    original = ledger.read_bytes()
    broken = tmp_path / "ambiguous.json"
    # A last-key-wins reader would accept this apparently successful test run.
    broken.write_text(PROOF.read_text().replace(
        '"full_suite_passed": true', '"full_suite_passed": "private-value", "full_suite_passed": true'
    ))
    for path, state, code in [(PROOF, "MATCHED", 0), (broken, "HELD", 1)]:
        result = subprocess.run(
            [sys.executable, "-m", "scripts.release_evidence", str(ledger), str(path), "--now", scenario["now"]],
            capture_output=True, text=True, cwd=ROOT, check=False,
        )
        assert result.returncode == code, result
        assert json.loads(result.stdout)["state"] == state
        assert "private-value" not in result.stdout + result.stderr
        assert ledger.read_bytes() == original
    assert set(tmp_path.iterdir()) == {ledger, broken}
