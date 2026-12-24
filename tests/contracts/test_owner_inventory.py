"""Negative checks for the owner inventory. Transport fixtures exercise actual decisions separately."""

import pytest

from scripts import check_owner_contract as contract


def test_current_inventory_is_complete():
    rows = contract.inventory()
    assert sum(contract.check(rows).values()) == len(contract.JOURNEYS)


@pytest.mark.parametrize("fault, message", [
    ("missing", "missing owner journeys"),
    ("swap", "unexpected binding"),
    ("typo", "invalid fixture"),
    ("grant", "write registered on a read"),
    ("unclassified", "Unclassified commands"),
    ("no_review", "missing review"),
    ("claim", "missing acceptance test"),
    ("unmapped", "missing acceptance test"),
    ("empty", "missing acceptance test"),
    ("durable", "wrong admission class"),
    ("local_write", "wrong admission class"),
    ("partial", "wrong admission class"),
    ("old_setup", "wrong admission class"),
    ("local", "workspace selection must stay local"),
    ("incomplete", "release blocked"),
])
def test_inventory_rejects_drift(fault, message):
    rows = contract.inventory()
    if fault == "missing":
        del rows["R03"]
    elif fault == "swap":
        rows["R01"]["bindings"]["routine list"] = "get_routine"
    elif fault == "typo":
        rows["R02"]["fixtures"] = ["tests/test_missing_proof.py"]
    elif fault == "grant":
        rows["R03"]["grant"] = "R"
    elif fault == "unclassified":
        rows["R01"]["bindings"] = rows["R02"]["bindings"]
    elif fault == "no_review":
        del rows["R03"]["bindings"]["routine run"]
    elif fault == "unmapped":
        del rows["S25"]["case"]
    elif fault == "claim":
        rows["R03"]["state"] = "verified"
        rows["R03"]["fixtures"] = ["tests/routes/test_owner_routines.py"]
    elif fault == "empty":
        rows["R03"]["state"] = "verified"
        rows["R03"]["fixtures"] = ["tests/e2e/__init__.py"]
    elif fault == "durable":
        rows["R03"]["grant"] = "W"
    elif fault == "local_write":
        rows["R10"]["grant"] = "Q"
    elif fault in ("partial", "old_setup"):
        rows["S09"].update(state="candidate" if fault == "partial" else "partial",
                           bindings={"setup save": "preview_setup"})
    elif fault == "local":
        rows["C03"]["bindings"] = rows["R01"]["bindings"]
    elif fault == "incomplete":
        rows["R01"]["state"] = "partial"
    with pytest.raises(ValueError, match=message):
        contract.check(rows, release=fault == "incomplete")


def test_duplicate_inventory_keys_never_hide_prior_entries():
    with pytest.raises(ValueError, match="Duplicate key"):
        contract._unique([("R03", {}), ("R03", {})])


def test_one_unrelated_fixture_cannot_verify_every_journey():
    rows = contract.inventory()
    for row in rows.values():
        row.update(state="verified", fixtures=["tests/e2e/test_owner_run_now.py"])
    with pytest.raises(ValueError, match="missing acceptance test"):
        contract.check(rows, release=True)


@pytest.fixture
def suite_cases(monkeypatch):
    from scripts.owner_acceptance import DEDICATED_CASES, SURFACES

    nodes = {
        "journeys": {("tests.e2e.test_owner_run_now", f"test_saved_friday_run_keeps_registration[{surface}]")
                     for surface in SURFACES},
        "results": {("tests.e2e.test_behavior", "test_general")},
        "starter": DEDICATED_CASES["owner-starter.xml"].copy(),
        "mail": DEDICATED_CASES["owner-mail.xml"].copy(),
    }
    monkeypatch.setattr("scripts.owner_acceptance._collected_cases", nodes.__getitem__)
    return nodes


@pytest.mark.parametrize("fault", [
    "absent", "wrong_sha", "skipped", "unrelated", "duplicate", "failed", "queued", "red_suite", "orphan", None,
])
def test_release_requires_effect_for_each_exact_case(tmp_path, fault, suite_cases):
    from scripts.owner_acceptance import check_harness

    reports = _write_reports(tmp_path, fault)
    rows = {"R03": contract.inventory()["R03"]}
    if fault:
        with pytest.raises(ValueError):
            check_harness(rows, reports, "head")
    else:
        check_harness(rows, reports, "head")


def _write_reports(tmp_path, fault=None):
    from xml.etree.ElementTree import Element, ElementTree, SubElement

    suite = Element("testsuites")
    run = SubElement(suite, "testsuite", name="owner-" + ("old" if fault == "wrong_sha" else "head"))
    for surface in ("web", "cli", "mcp"):
        issue = fault if surface == "cli" else None
        if issue == "absent":
            continue
        for _ in range(2 if issue == "duplicate" else 1):
            case = SubElement(run, "testcase", classname="tests.e2e.test_owner_run_now",
                              name=f"test_saved_friday_run_keeps_registration[{surface}]")
            SubElement(SubElement(case, "properties"), "property",
                       name="owner.R01" if issue == "unrelated" else "owner.R03",
                       value="accepted" if issue == "queued" else "verified_effect")
            if issue in ("skipped", "failed"):
                SubElement(case, "failure" if issue == "failed" else "skipped")
    run.attrib.update(tests=str(len(run)), skipped="0", errors="0", failures="1" if fault == "red_suite" else "0")
    if fault == "orphan":
        SubElement(run[0].find("properties"), "property", name="owner.W13", value="verified_effect")
    report = tmp_path / "owner-journeys.xml"
    ElementTree(suite).write(report)
    return [report, *_supporting_reports(tmp_path)]


def _supporting_reports(tmp_path):
    from xml.etree.ElementTree import Element, ElementTree, SubElement

    for name, module, names in [
        ("results", "test_behavior", ["test_general"]),
        ("starter", "test_starter_acceptance",
         ["test_verified_due_shuffle_survives_browser_exit_and_matches_the_cohort"]),
        ("mail", "activity_mail_gate", ["test_activity_opt_in_mail_gate",
                                        "test_activity_opt_in_mail_gate_alternate_uses_worker_transport"]),
    ]:
        root = Element("testsuites")
        suite = SubElement(root, "testsuite", name="owner-head", tests=str(len(names)),
                           errors="0", failures="0", skipped="0")
        for case in names:
            SubElement(suite, "testcase", classname="tests.e2e." + module, name=case)
        report = tmp_path / f"owner-{name}.xml"
        ElementTree(root).write(report)
        yield report


@pytest.mark.parametrize("fault", ["mail", "alternate", "starter", "swapped", "journeys", "missing"])
def test_dedicated_acceptance_cases_must_run_in_their_own_suites(tmp_path, fault, suite_cases):
    from xml.etree.ElementTree import parse

    from scripts.owner_acceptance import check_harness

    reports = _write_reports(tmp_path)
    mail, starter = tmp_path / "owner-mail.xml", tmp_path / "owner-starter.xml"
    if fault == "missing":
        reports.remove(mail)
    elif fault == "journeys":
        journeys, results = reports[:2]
        one, two = journeys.read_bytes(), results.read_bytes()
        journeys.write_bytes(two)
        results.write_bytes(one)
    elif fault == "swapped":
        one, two = mail.read_bytes(), starter.read_bytes()
        mail.write_bytes(two)
        starter.write_bytes(one)
    else:
        target = starter if fault == "starter" else mail
        xml = parse(target)
        xml.findall("./testsuite/testcase")[int(fault == "alternate")].set("name", "test_unrelated")
        xml.write(target)
    with pytest.raises(ValueError, match="four harness reports|Missing dedicated|outside owner-journeys"):
        check_harness({"R03": contract.inventory()["R03"]}, reports, "head")


@pytest.mark.parametrize("substitute", [True, False])
def test_general_report_requires_all_collected_cases_even_if_green(tmp_path, suite_cases, substitute):
    from scripts.owner_acceptance import check_harness

    if substitute:
        suite_cases["results"].clear()
    suite_cases["results"].add(("tests.e2e.test_behavior", "test_general[phone]"))
    with pytest.raises(ValueError, match="results harness cases differ"):
        check_harness({"R03": contract.inventory()["R03"]}, _write_reports(tmp_path), "head")


def test_journey_report_requires_negative_cases_without_inventory_markers(tmp_path, suite_cases):
    from scripts.owner_acceptance import check_harness

    suite_cases["journeys"].add(("tests.e2e.test_owner_sources", "test_changed_archive_is_not_a_new_cleanup_approval"))
    with pytest.raises(ValueError, match="journeys harness cases differ"):
        check_harness({"R03": contract.inventory()["R03"]}, _write_reports(tmp_path), "head")


def test_checker_rejects_a_clean_revision_change_during_verification(monkeypatch, tmp_path):
    import sys

    head = "before"

    def move_checkout(*args, **kwargs):
        nonlocal head
        head = "after"

    monkeypatch.setattr(sys, "argv", ["check_owner_contract", "--harness-results", str(tmp_path / "results.xml")])
    monkeypatch.setattr(contract, "candidate_revision", lambda root: head)
    monkeypatch.setattr(contract, "check_harness", move_checkout)
    with pytest.raises(SystemExit, match="Candidate changed"):
        contract.main()


def test_checker_refuses_a_review_inside_the_checkout_unread(monkeypatch):
    import sys

    # There is no such file, so reading it would end with another message.
    monkeypatch.setattr(sys, "argv", ["check_owner_contract", "--review", str(contract.ROOT / "owner-review.json")])
    with pytest.raises(SystemExit, match="Keep private owner evidence outside the checkout"):
        contract.main()


def test_harness_refuses_a_results_folder_inside_the_checkout_before_it_starts(monkeypatch):
    from scripts import owner_harness

    def forbidden(*args, **kwargs):
        pytest.fail("The harness created a folder or started a command")

    monkeypatch.setattr(owner_harness.tempfile, "mkdtemp", forbidden)
    monkeypatch.setattr(owner_harness.subprocess, "run", forbidden)
    with pytest.raises(ValueError, match="Choose a private directory outside the checkout"):
        owner_harness.collect(contract.ROOT / "tests")


def test_general_collection_retains_parameters_and_rejects_truncation(monkeypatch):
    from scripts import owner_acceptance

    output = ("tests/e2e/test_behavior.py::test_general[phone]\n"
              "tests/e2e/test_behavior.py::TestView::test_resize[phone::narrow]\n"
              "2/3 tests collected (1 deselected)")

    def collect(command, *, cwd, env, text):
        assert "--collect-only" in command and "PYTEST_ADDOPTS" not in env
        assert command[-len(owner_acceptance.SUITES["results"]):] == owner_acceptance.SUITES["results"]
        return output

    monkeypatch.setenv("PYTEST_ADDOPTS", "-k phone")
    monkeypatch.setattr(owner_acceptance.subprocess, "check_output", collect)
    assert owner_acceptance._collected_cases("results") == {
        ("tests.e2e.test_behavior", "test_general[phone]"),
        ("tests.e2e.test_behavior.TestView", "test_resize[phone::narrow]"),
    }
    output = output.replace("2/3", "3/4")
    with pytest.raises(ValueError, match="complete results"):
        owner_acceptance._collected_cases("results")


def test_private_review_requires_current_revision_and_each_client_and_journey():
    from scripts.owner_acceptance import CLIENTS, check_review

    records = {"revision": "head", "clients": {c: f"receipt-{c}" for c in CLIENTS}, "journeys": {"R03": "case-3"}}
    check_review({"R03"}, records, "head")
    for bad in (None, {**records, "revision": "other"}, {**records, "clients": {}},
                {**records, "journeys": {"R03": ""}}):
        with pytest.raises(ValueError):
            check_review({"R03"}, bad, "head")


def test_every_review_binding_projects_public_lifecycle_and_retains_field_help():
    from raccoon.schemas.owner import outcomes
    from raccoon.services import agent_writes
    from raccoon.services.owner.bindings import CONFIGURATION, QUEUED, manifest

    for op in (*CONFIGURATION, *QUEUED):
        assert op.result == agent_writes.RESULTS[op.tool] == outcomes.PREVIEW
    setting = manifest()["settings update"]["input"]["properties"]["notifications_enabled"]
    assert "Legacy preference only" in setting["description"]
    assert "preview_activity_email" in setting["description"]
    assert "email update" in setting["description"]


def test_release_review_is_bound_to_all_four_actual_reports(tmp_path, monkeypatch, suite_cases):
    import hashlib
    import json
    from pathlib import Path

    from scripts.owner_acceptance import check_harness

    reports = _write_reports(tmp_path)
    rows = {"R03": contract.inventory()["R03"]}
    hashes = {report.name: hashlib.sha256(report.read_bytes()).hexdigest() for report in reports}
    review = {"revision": "head", "harness": hashes}
    receipt = tmp_path / "harness.json"
    with pytest.raises(ValueError, match="Missing successful"):
        check_harness(rows, reports, "head", review=review)
    for other in ({"revision": "previous"}, {"harness": {**hashes, reports[0].name: "0" * 64}}):
        receipt.write_text(json.dumps({**review, **other}))
        with pytest.raises(ValueError, match="receipt differs"):
            check_harness(rows, reports, "head", review=review)
    receipt.write_text(json.dumps(review))
    read = Path.read_bytes
    reads = []

    def once(path):
        reads.append(path)
        return read(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", once)
        assert check_harness(rows, reports[::-1], "head", review=review) == hashes
        assert sorted(reads) == sorted(reports)
    with pytest.raises(ValueError, match="four harness reports"):
        check_harness(rows, reports[:1], "head", review=review)
    with pytest.raises(ValueError, match="four harness reports"):
        check_harness(rows, [*reports[:-1], reports[0]], "head", review=review)
    reports[-1].write_bytes(reports[-1].read_bytes() + b"\n")
    with pytest.raises(ValueError, match="differ"):
        check_harness(rows, reports, "head", review=review)


@pytest.mark.parametrize("failure", ["post_pytest", "final_down", "both", "changed_head", "invalid_reports", None])
def test_private_receipt_requires_all_wrappers_and_stable_revision(tmp_path, monkeypatch, failure, suite_cases):
    import hashlib
    import json
    import subprocess
    from pathlib import Path

    from scripts import owner_harness

    revisions = iter(["head", "other" if failure == "changed_head" else "head"])
    monkeypatch.setattr(owner_harness, "candidate_revision", lambda root: next(revisions))
    rows = {"R03": contract.inventory()["R03"]}
    monkeypatch.setattr(owner_harness, "inventory", lambda: rows)
    monkeypatch.setattr(owner_harness, "check", lambda loaded: loaded is rows or pytest.fail("Wrong inventory"))
    monkeypatch.setenv("HARNESS_ACTIVITY_MAIL_PORT", "8123")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k nothing")
    calls = []

    def run(command, *, cwd, check, env=None):
        assert check and cwd == contract.ROOT
        assert command[0] == "scripts/harness.sh"
        assert env["HARNESS_SERVICES"] == "local" and "PYTEST_ADDOPTS" not in env
        calls.append((command[1], env.get("HARNESS_ACTIVITY_MAIL_PORT")))
        if failure in ("final_down", "both") and calls[-1] == ("down", "8925"):
            raise subprocess.CalledProcessError(1, command)
        if command[1] == "e2e":
            report, = [Path(arg.split("=", 1)[1]) for arg in command if arg.startswith("--junitxml=")]
            assert "--fail-on-skip" in command and "junit_suite_name=owner-head" in command
            if report.name == "owner-mail.xml":
                _write_reports(report.parent, fault="queued" if failure == "invalid_reports" else None)
            if failure in ("post_pytest", "both") and report.name == "owner-mail.xml":
                raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(owner_harness.subprocess, "run", run)
    if failure:
        validation_failed = failure in ("changed_head", "both", "invalid_reports")
        expected = ValueError if validation_failed else subprocess.CalledProcessError
        with pytest.raises(expected) as exc:
            owner_harness.collect(tmp_path)
        if failure == "both":
            assert "owner-mail.xml" in str(exc.value) and "teardown also failed" in str(exc.value)
        assert not list(tmp_path.glob("*/harness.json"))
    else:
        folder = owner_harness.collect(tmp_path)
        receipt = json.loads((folder / "harness.json").read_text())
        assert receipt["revision"] == "head"
        assert receipt["harness"] == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.glob("*.xml")}
    assert calls == [
        ("setup", None), ("e2e", None), ("e2e", None), ("setup", None), ("e2e", None),
        ("down", None), ("setup", "8925"), ("e2e", "8925"), ("down", "8925"),
    ]
