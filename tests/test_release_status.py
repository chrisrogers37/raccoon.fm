"""Exercise the offline release ledger with synthetic operator observations."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release_status.py"
FIXTURE = ROOT / "tests" / "fixtures" / "releases" / "390.json"
DRIFTS = [
    {"candidate_sha": "3" * 40},
    {"owner": "other-operator"},
    {"database_id": "other-database"},
]


def _without(snapshot, *keys):
    return {key: value for key, value in snapshot.items() if key not in keys}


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

    def observe(observation, revision, *, now=None, succeeds=True):
        return run(
            "observe", "--expect-revision", str(revision), "--now", now or scenario["now"],
            data=observation, succeeds=succeeds,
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
        {"previous_web_deployment_id": ""},
        {"previous_web_deployment_id": "web-candidate"},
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


@pytest.mark.parametrize("drift", DRIFTS)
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


@pytest.mark.parametrize("web, prior_verified", [(None, True), ("web-unrelated", True), ("web-old", False)])
def test_unverified_prior_web_cannot_clear_promotion(handoff, scenario, web, prior_verified):
    run, observe, status = handoff
    run("start", data=scenario["target"])
    ready = scenario["timeline"][9]["observation"]
    observe({
        **ready,
        "serving": {**ready["serving"], "web": web},
        "checks": {**ready["checks"], "previous_route_verified": prior_verified},
    }, 0)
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
    observe(_without(snapshot, "action"), 11)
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


def test_future_observation_does_not_wedge_ledger(handoff, scenario):
    run, observe, status = handoff
    run("start", data=scenario["target"])
    first, second = [entry["observation"] for entry in scenario["timeline"][:2]]
    observe(first, 0)
    observe({**second, "observed_at": "2099-01-01T00:00:00Z"}, 1, succeeds=False)
    assert status()["latest_observation"] == first
    observe(second, 1)
    assert status()["revision"] == 2
    before_recording = status(now="2026-12-15T14:25:03Z")
    assert before_recording["evidence"] == "future"
    assert before_recording["next_action"] == "collect_evidence"


@pytest.mark.parametrize("drift", DRIFTS)
@pytest.mark.parametrize("adverse", ["hold", "action"])
def test_adverse_drift_survives_return_to_matching_identity(handoff, scenario, drift, adverse):
    run, observe, status = handoff
    run("start", data=scenario["target"])
    prior, final = [entry["observation"] for entry in scenario["timeline"][-2:]]
    drifted = {**prior, **drift, "holds": []}
    if adverse == "hold":
        hold = {**prior["holds"][0], "id": "unexpected-hold"}
        drifted["holds"] = [hold]
    else:
        drifted["action"] = {"id": "drift-migration", "kind": "migration", "state": "pending"}
    observe(drifted, 0)
    observe(final, 1)
    report = status("resume")
    assert report["state"] != "COMPLETE"
    if adverse == "hold":
        assert report["retained_holds"] == [hold]
    else:
        assert report["next_action"] == "reconcile_action"
        assert "drift-migration" in report["reasons"][0]


@pytest.mark.parametrize(
    "case",
    ["verified", "missing", "wrong-owner", "wrong-id", "unknown-route", "unverified-route", "stale", "drift"],
)
def test_lost_promotion_needs_verified_no_effect(handoff, scenario, case):
    run, observe, status = handoff
    run("start", data=scenario["target"])
    lost = scenario["timeline"][10]["observation"]
    observe(lost, 0)
    prior = {
        **lost,
        "sequence": lost["sequence"] + 1,
        "observed_at": "2026-12-15T14:25:12Z",
        "action": {
            **lost["action"],
            "state": "resolved",
            "resolution": {
                "outcome": "no_effect",
                "verified_by": scenario["target"]["owner"],
                "evidence_id": "fixture-terminal-provider-receipt",
            },
        },
    }
    if case == "missing":
        del prior["action"]["resolution"]
    elif case == "wrong-owner":
        prior["action"]["resolution"]["verified_by"] = "other-operator"
    elif case == "wrong-id":
        prior["action"]["id"] = "unrelated-promotion"
    elif case == "unknown-route":
        prior["serving"] = {**prior["serving"], "web": "web-unrelated"}
    elif case == "unverified-route":
        prior["checks"] = {**prior["checks"], "previous_route_verified": False}
    elif case == "drift":
        prior["database_id"] = "other-db"
    recorded_at = "2026-12-15T14:40:00Z" if case == "stale" else scenario["now"]
    observe(prior, 1, now=recorded_at)
    fresh = _without(lost, "action")
    observe({**fresh, "sequence": 13, "observed_at": recorded_at}, 2, now=recorded_at)
    report = status("resume", now=recorded_at)
    expected = "review_promotion" if case == "verified" else "reconcile_action"
    assert report["next_action"] == expected


@pytest.mark.parametrize("attempt", ["omitted", "wrong-owner", "wrong-verifier", "stale"])
def test_hold_resolution_is_explicit_and_owner_specific(handoff, scenario, attempt):
    run, observe, status = handoff
    run("start", data=scenario["target"])
    prior, final = [entry["observation"] for entry in scenario["timeline"][-2:]]
    extra_hold = {**prior["holds"][0], "owner": "other-operator"}
    observe({**prior, "holds": [*prior["holds"], extra_hold]}, 0)
    other_resolution = {
        "id": extra_hold["id"],
        "owner": extra_hold["owner"],
        "verified_by": extra_hold["owner"],
        "evidence_id": final["hold_resolutions"][0]["evidence_id"],
    }
    failed_resolution = dict(other_resolution)
    if attempt == "wrong-owner":
        failed_resolution["owner"] = scenario["target"]["owner"]
        failed_resolution["verified_by"] = scenario["target"]["owner"]
    elif attempt == "wrong-verifier":
        failed_resolution["verified_by"] = scenario["target"]["owner"]
    attempted = final["hold_resolutions"] + ([] if attempt == "omitted" else [failed_resolution])
    recorded_at = "2026-12-15T14:40:00Z" if attempt == "stale" else scenario["now"]
    observe({**final, "hold_resolutions": attempted}, 1, now=recorded_at)
    report = status("resume", now=recorded_at)
    expected = [*prior["holds"], extra_hold] if attempt == "stale" else [extra_hold]
    assert report["retained_holds"] == expected
    observe({
        **final, "sequence": 15, "observed_at": recorded_at,
        "hold_resolutions": [*final["hold_resolutions"], other_resolution],
    }, 2, now=recorded_at)
    assert status("resume", now=recorded_at)["state"] == "COMPLETE"


@pytest.mark.parametrize("first_claim", ["released", "still-held", "unrecorded"])
def test_later_hold_requires_unused_owner_evidence(handoff, scenario, first_claim):
    run, observe, status = handoff
    run("start", data=scenario["target"])
    prior, final = [entry["observation"] for entry in scenario["timeline"][-2:]]
    receipt, = final["hold_resolutions"]
    renewed = {
        **prior["holds"][0], "reason": "renewed-promotion-hold", "review_at": "2026-12-15T15:00:00Z",
    }

    def submit(revision, *, holds=(), receipts=()):
        observe({
            **final,
            "sequence": 13 + revision,
            "observed_at": f"2026-12-15T14:25:{13 + revision:02d}Z",
            "holds": list(holds),
            "hold_resolutions": list(receipts),
        }, revision)

    submit(0, holds=[] if first_claim == "unrecorded" else prior["holds"])
    simultaneous = prior["holds"] if first_claim == "still-held" else []
    submit(1, holds=simultaneous, receipts=[receipt])
    expected = "LIVE_HOLD_RETAINED" if simultaneous else "COMPLETE"
    assert status()["state"] == expected
    submit(2, holds=simultaneous, receipts=[receipt])
    assert status("resume")["state"] == expected

    submit(3, holds=[renewed])
    assert status()["retained_holds"] == [renewed]
    submit(4, receipts=[receipt])
    after_replay = status("resume")
    assert after_replay["state"] == "LIVE_HOLD_RETAINED"
    assert after_replay["retained_holds"] == [renewed]

    second_receipt = {**receipt, "evidence_id": "second-hold-receipt"}
    submit(5, receipts=[second_receipt])
    assert status()["state"] == "COMPLETE"
    submit(6, holds=[renewed])
    submit(7, receipts=[second_receipt, receipt])
    assert status("resume")["retained_holds"] == [renewed]
    submit(8, receipts=[{**receipt, "evidence_id": "third-hold-receipt"}])
    assert status()["state"] == "COMPLETE"


@pytest.mark.parametrize("resolved", [True, False])
def test_obligations_survive_time_and_unrelated_append_consistently(handoff, scenario, resolved):
    run, observe, status = handoff
    run("start", data=scenario["target"])
    for index, entry in enumerate(scenario["timeline"]):
        snapshot = entry["observation"]
        if not resolved and index in (11, 13):
            snapshot = _without(snapshot, "action", "hold_resolutions")
        observe(snapshot, index)
    before = status()
    assert before["next_action"] == ("none" if resolved else "reconcile_action")
    assert bool(before["retained_holds"]) is not resolved

    later = "2026-12-15T14:40:00Z"
    assert status("resume", now=later)["retained_holds"] == before["retained_holds"]
    final = scenario["timeline"][-1]["observation"]
    unrelated = _without(final, "hold_resolutions")
    observe({**unrelated, "sequence": 15, "observed_at": "2026-12-15T14:25:15Z"}, 14, now=later)
    assert status(now=later)["evidence"] == "stale"
    assert status("resume", now=later)["retained_holds"] == before["retained_holds"]

    observe({**unrelated, "sequence": 16, "observed_at": later}, 15, now=later)
    assert status("resume", now=later)["next_action"] == before["next_action"]


def test_unrecorded_unsigned_promotion_requires_reconciliation(handoff, scenario):
    run, observe, status = handoff
    target = scenario["target"]
    run("start", data=target)
    lost = scenario["timeline"][10]["observation"]
    unsigned = {**lost, "action": {**lost["action"], "state": "resolved"}}
    observe(unsigned, 0)
    assert status()["next_action"] == "reconcile_action"

    attested = {
        **unsigned,
        "sequence": 12,
        "observed_at": "2026-12-15T14:25:12Z",
        "action": {
            **unsigned["action"],
            "resolution": {
                "outcome": "no_effect",
                "verified_by": target["owner"],
                "evidence_id": "fixture-terminal-no-effect",
            },
        },
    }
    observe(attested, 1)
    assert status()["next_action"] == "review_promotion"
    observe({**unsigned, "sequence": 13, "observed_at": "2026-12-15T14:25:13Z"}, 2)
    assert status("resume")["next_action"] == "review_promotion"


def test_candidate_alias_seen_during_drift_blocks_promotion_review(handoff, scenario):
    run, observe, status = handoff
    run("start", data=scenario["target"])
    live = scenario["timeline"][-2]["observation"]
    observe({**live, "owner": "other-operator"}, 0)
    ready = scenario["timeline"][9]["observation"]
    observe({**ready, "sequence": 14, "observed_at": "2026-12-15T14:25:14Z"}, 1)
    assert status()["next_action"] == "verify_routing"


@pytest.mark.parametrize("kind", ["promotion", "migration", "worker", "restore"])
@pytest.mark.parametrize("first", ["no_effect", "applied"])
def test_conflicting_terminal_evidence_requires_explicit_reconciliation(handoff, scenario, kind, first):
    run, observe, status = handoff
    target = scenario["target"]
    run("start", data=target)
    lost = scenario["timeline"][10]["observation"]
    observe({**lost, "action": {**lost["action"], "kind": kind}}, 0)
    second = "applied" if first == "no_effect" else "no_effect"

    def submit(revision, outcome, evidence_id, *, candidate_route=False, reconciles=None):
        route = {**lost["serving"], "web": target["artifacts"]["web"]["deployment_id"]}
        resolution = {"outcome": outcome, "evidence_id": evidence_id, "verified_by": target["owner"]}
        if reconciles is not None:
            resolution["reconciles"] = reconciles
        observe({
            **lost,
            "serving": route if candidate_route else lost["serving"],
            "sequence": 11 + revision,
            "observed_at": f"2026-12-15T14:25:{11 + revision:02d}Z",
            "action": {**lost["action"], "kind": kind, "state": "resolved", "resolution": resolution},
        }, revision)

    first_is_candidate = kind == "promotion" and first == "applied"
    submit(1, first, "first-receipt", candidate_route=first_is_candidate)
    assert status()["next_action"] != "reconcile_action"
    submit(2, first, "first-receipt", candidate_route=first_is_candidate)
    assert status()["next_action"] != "reconcile_action"
    submit(3, second, "contradictory-receipt")
    assert status()["next_action"] == "reconcile_action"

    submit(4, first, "first-receipt", candidate_route=first_is_candidate)
    assert status("resume", now="2026-12-15T14:40:00Z")["next_action"] == "reconcile_action"
    submit(5, first, "incomplete-review", candidate_route=first_is_candidate,
           reconciles=["first-receipt"])
    assert status()["next_action"] == "reconcile_action"
    submit(6, first, "superseding-review", candidate_route=first_is_candidate,
           reconciles=["first-receipt", "contradictory-receipt"])
    assert status()["next_action"] != "reconcile_action"


def test_same_terminal_outcome_on_unverified_route_retains_an_obligation(handoff, scenario):
    run, observe, status = handoff
    target = scenario["target"]
    run("start", data=target)
    lost = scenario["timeline"][10]["observation"]
    observe(lost, 0)
    attested = {
        **lost["action"],
        "state": "resolved",
        "resolution": {
            "outcome": "no_effect",
            "evidence_id": "route-receipt",
            "verified_by": target["owner"],
        },
    }
    observe({**lost, "sequence": 12, "observed_at": "2026-12-15T14:25:12Z", "action": attested}, 1)
    assert status()["next_action"] == "review_promotion"
    observe({
        **lost, "sequence": 13, "observed_at": "2026-12-15T14:25:13Z", "action": attested,
        "checks": {**lost["checks"], "previous_route_verified": False},
    }, 2)
    assert status()["next_action"] == "reconcile_action"
    observe({**lost, "sequence": 14, "observed_at": "2026-12-15T14:25:14Z", "action": attested}, 3)
    assert status()["next_action"] == "reconcile_action"
    observe({
        **_without(lost, "action"), "sequence": 15, "observed_at": "2026-12-15T14:25:15Z",
    }, 4)
    assert status("resume")["next_action"] == "reconcile_action"


@pytest.mark.parametrize("intent_recorded", [True, False])
def test_invalid_route_claim_followed_by_other_outcome_stays_held(handoff, scenario, intent_recorded):
    run, observe, status = handoff
    target = scenario["target"]
    run("start", data=target)
    lost = scenario["timeline"][10]["observation"]
    if intent_recorded:
        observe(lost, 0)

    for revision, outcome in enumerate(("applied", "no_effect"), start=1):
        observe({
            **lost,
            "sequence": 11 + revision,
            "observed_at": f"2026-12-15T14:25:{11 + revision:02d}Z",
            "action": {
                **lost["action"],
                "state": "resolved",
                "resolution": {
                    "outcome": outcome, "verified_by": target["owner"], "evidence_id": outcome,
                },
            },
        }, revision if intent_recorded else revision - 1)
        assert status()["next_action"] == "reconcile_action"


@pytest.mark.parametrize("reopened_state", ["pending", "unknown"])
def test_reopened_promotion_requires_an_unused_verified_receipt(handoff, scenario, reopened_state):
    run, observe, status = handoff
    target = scenario["target"]
    run("start", data=target)
    lost = scenario["timeline"][10]["observation"]
    observe(lost, 0)

    def submit(revision, evidence_id=None, *, outcome="no_effect", reconciles=None):
        action = {**lost["action"], "state": reopened_state}
        if evidence_id is not None:
            resolution = {"outcome": outcome, "verified_by": target["owner"], "evidence_id": evidence_id}
            if reconciles is not None:
                resolution["reconciles"] = reconciles
            action.update(state="resolved", resolution=resolution)
        observe({
            **lost, "sequence": 11 + revision, "observed_at": f"2026-12-15T14:25:{11 + revision:02d}Z",
            "action": action,
        }, revision)

    submit(1, "original")
    submit(2, "original")
    assert status()["next_action"] == "review_promotion"
    submit(3)
    submit(4, "original")
    assert status("resume")["next_action"] == "reconcile_action"
    submit(5, "second")
    assert status()["next_action"] == "review_promotion"

    submit(6)
    for revision, evidence_id in enumerate(("original", "second", "original"), start=7):
        submit(revision, evidence_id)
        assert status("resume")["next_action"] == "reconcile_action"

    submit(10, "conflict", outcome="applied")
    submit(11, "second")
    assert status()["next_action"] == "reconcile_action"
    submit(12, "incomplete-review", reconciles=["original", "conflict"])
    assert status()["next_action"] == "reconcile_action"
    submit(13, "superseding-review", reconciles=["second", "conflict"])
    assert status()["next_action"] == "review_promotion"
