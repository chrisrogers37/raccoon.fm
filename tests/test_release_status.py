"""Exercise the offline release ledger with synthetic operator observations."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release_status.py"
FIXTURE = ROOT / "tests" / "fixtures" / "releases" / "390.json"


@pytest.fixture
def scenario():
    return json.loads(FIXTURE.read_text())


@pytest.fixture
def handoff(tmp_path, scenario):
    ledger = tmp_path / "ledger.json"
    supplied = tmp_path / "input.json"

    def run(command, *options, data=None, succeeds=True):
        arguments = [sys.executable, str(SCRIPT), command, str(ledger)]
        if data is not None:
            supplied.write_text(json.dumps(data))
            arguments.append(str(supplied))
        result = subprocess.run(
            [*arguments, *options], capture_output=True, text=True, check=False
        )
        if succeeds:
            assert result.returncode == 0, result.stderr
            return json.loads(result.stdout)
        assert result.returncode != 0, result.stdout
        return result

    def observe(observation, revision, *, succeeds=True):
        return run(
            "observe", "--expect-revision", str(revision), data=observation, succeeds=succeeds
        )

    def status(command="status", *, now=None):
        before = ledger.read_bytes()
        report = run(command, "--now", now or scenario["now"])
        assert ledger.read_bytes() == before
        assert report["advisory"] is True
        assert report["effects"] == []
        return report

    return run, observe, status


def test_every_synthetic_prefix_has_one_advisory_next_action(handoff, scenario):
    run, observe, status = handoff
    target = scenario["target"]
    assert target["tested_pr_head_sha"] != target["candidate_sha"]
    run("start", data=target)
    assert status()["next_action"] == "collect_evidence"
    for index, entry in enumerate(scenario["timeline"]):
        observe(entry["observation"], index)
        current = status()
        assert current["revision"] == index + 1
        assert current["candidate_sha"] == target["candidate_sha"]
        assert current["expected_schema_revision"] == target["schema_path"][-1]
        assert current["evidence"] == "current"
        assert current["latest_observation"] == entry["observation"]
        assert current["next_action"] == entry["next_action"], entry["label"]
        assert current["reasons"] or current["next_action"] == "none"
        assert status("resume") == current
        if entry["next_action"] == "review_retained_hold":
            assert current["retained_holds"] == entry["observation"]["holds"]
            after_deadline = status("resume", now="2026-12-15T14:40:00Z")
            assert after_deadline["retained_holds"] == current["retained_holds"]
    final = status()
    assert final["state"] == "COMPLETE"
    assert final["retained_holds"] == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"schema_version": 99},
        {"candidate_sha": "short"},
        {"schema_path": []},
    ],
)
def test_invalid_target_creates_no_readable_ledger(handoff, scenario, overrides):
    run, _, _ = handoff
    run("start", data={**scenario["target"], **overrides}, succeeds=False)
    run("status", "--now", scenario["now"], succeeds=False)


@pytest.mark.parametrize(
    "overrides",
    [
        {"schema_version": 99},
        {"observed_at": "not-a-time"},
        {"release_id": "another-release"},
        {"environment": "another-environment"},
    ],
)
def test_invalid_or_unrelated_observations_do_not_advance(
    handoff, scenario, overrides
):
    run, observe, status = handoff
    run("start", data=scenario["target"])
    snapshot = scenario["timeline"][0]["observation"]
    observe({**snapshot, **overrides}, 0, succeeds=False)
    report = status()
    assert report["revision"] == 0
    assert report["next_action"] == "collect_evidence"


@pytest.mark.parametrize(
    "drift",
    [
        {"candidate_sha": "3" * 40},
        {"owner": "other-operator"},
        {"database_id": "other-database"},
    ],
)
def test_release_drift_invalidates_previous_readiness(handoff, scenario, drift):
    run, observe, status = handoff
    run("start", data=scenario["target"])
    ready = scenario["timeline"][9]["observation"]
    observe(ready, 0)
    assert status()["next_action"] == "review_promotion"
    observe(
        {**ready, **drift, "sequence": ready["sequence"] + 1, "observed_at": "2026-12-15T14:25:30Z"},
        1,
    )
    report = status("resume")
    assert report["revision"] == 2
    assert report["state"] == "HELD"
    assert report["evidence"] == "conflicting"
    assert report["next_action"] == "collect_evidence"
    assert report["retained_holds"] == ready["holds"]


def test_rejects_conflicting_writers_and_out_of_order_observations(handoff, scenario):
    run, observe, status = handoff
    run("start", data=scenario["target"])
    first, second = [entry["observation"] for entry in scenario["timeline"][:2]]
    observe(first, 0)
    observe(second, 0, succeeds=False)
    observe(first, 1, succeeds=False)
    observe({**second, "observed_at": "2026-12-15T14:25:00Z"}, 1, succeeds=False)
    assert status()["revision"] == 1
    observe(second, 1)
    assert status()["revision"] == 2


def test_stale_evidence_cannot_clear_promotion(handoff, scenario):
    run, observe, status = handoff
    run("start", data=scenario["target"])
    for index, entry in enumerate(scenario["timeline"][:10]):
        observe(entry["observation"], index)
    assert status()["next_action"] == "review_promotion"
    stale = status("resume", now="2026-12-15T14:40:00Z")
    assert stale["next_action"] == "collect_evidence"
    assert stale["evidence"] == "stale"
    assert stale["latest_observation"]["observed_at"] == scenario["timeline"][9]["observation"]["observed_at"]
    assert stale["retained_holds"]


def test_unknown_web_identity_cannot_clear_promotion(handoff, scenario):
    run, observe, status = handoff
    run("start", data=scenario["target"])
    ready = scenario["timeline"][9]["observation"]
    observe({**ready, "serving": {**ready["serving"], "web": None}}, 0)
    report = status()
    assert report["state"] == "HELD"
    assert report["next_action"] == "verify_routing"


@pytest.mark.parametrize("old_consumer", [False, None])
def test_proof_of_drain_is_required_even_without_schema_delta(
    handoff, scenario, old_consumer
):
    run, observe, status = handoff
    target = {**scenario["target"], "schema_path": scenario["target"]["schema_path"][-1:]}
    run("start", data=target)
    observation = scenario["timeline"][9]["observation"]
    checks = {**observation["checks"], "old_consumers_exited": old_consumer}
    if old_consumer is None:
        del checks["old_consumers_exited"]
    observe({**observation, "checks": checks}, 0)
    assert status()["next_action"] == "confirm_drain"
    observe(
        {
            **observation,
            "sequence": observation["sequence"] + 1,
            "observed_at": "2026-12-15T14:25:30Z",
        },
        1,
    )
    assert status()["next_action"] == "review_promotion"


def test_unknown_effect_survives_an_observation_that_omits_action(handoff, scenario):
    run, observe, status = handoff
    run("start", data=scenario["target"])
    for index, entry in enumerate(scenario["timeline"][:11]):
        observe(entry["observation"], index)
    snapshot = scenario["timeline"][11]["observation"]
    without_reconciliation = {key: value for key, value in snapshot.items() if key != "action"}
    observe(without_reconciliation, 11)
    assert status("resume")["next_action"] == "reconcile_action"
    observe(
        {**snapshot, "sequence": snapshot["sequence"] + 1, "observed_at": "2026-12-15T14:25:30Z"},
        12,
    )
    assert status("resume")["next_action"] == "verify_routing"


def test_already_promoted_candidate_does_not_offer_repeat_promotion(handoff, scenario):
    run, observe, status = handoff
    run("start", data=scenario["target"])
    for index, entry in enumerate(scenario["timeline"][:13]):
        observe(entry["observation"], index)
    completed_routing = scenario["timeline"][12]["observation"]
    regressed = {
        **completed_routing,
        "sequence": 14,
        "observed_at": "2026-12-15T14:25:30Z",
        "serving": {**completed_routing["serving"], "web": "web-old"},
        "checks": {**completed_routing["checks"], "routing_verified": False},
    }
    observe(regressed, 13)
    report = status("resume")
    assert report["next_action"] != "review_promotion"
    assert report["next_action"] != "none"
    assert report["retained_holds"]


def test_live_candidate_with_old_consumer_cannot_complete(handoff, scenario):
    run, observe, status = handoff
    run("start", data=scenario["target"])
    last = scenario["timeline"][-1]["observation"]
    observe({**last, "checks": {**last["checks"], "old_consumers_exited": False}}, 0)
    report = status()
    assert report["state"] == "HELD"
    assert report["next_action"] == "verify_routing"
