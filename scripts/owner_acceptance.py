"""Correlate declared journeys to completed pytest cases and independent owner sign-off."""

import hashlib
import json
import subprocess
from pathlib import Path
from xml.etree import ElementTree

CLIENTS = {"claude-desktop", "claude-code", "codex-desktop", "codex-cli", "raccoon-cli"}
SURFACES = ("web", "cli", "mcp")
REPORTS = {"owner-journeys.xml", "owner-results.xml", "owner-starter.xml", "owner-mail.xml"}
# The isolated suites prove worker behavior that carries no owner.* marker.
DEDICATED_CASES = {
    "owner-starter.xml": {
        ("tests.e2e.test_starter_acceptance", "test_verified_due_shuffle_survives_browser_exit_and_matches_the_cohort"),
    },
    "owner-mail.xml": {
        ("tests.e2e.activity_mail_gate", "test_activity_opt_in_mail_gate"),
        ("tests.e2e.activity_mail_gate", "test_activity_opt_in_mail_gate_alternate_uses_worker_transport"),
    },
}


def _check_report_names(reports):
    if not reports or len(reports) != len(REPORTS) or {report.name for report in reports} != REPORTS:
        raise ValueError("Owner release requires all four harness reports")


def candidate_revision(root):
    """Evidence belongs to the tested checkout, including its inventory and assertion code."""
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, text=True).strip()

    if git("status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("Owner acceptance requires a clean candidate checkout")
    return git("rev-parse", "HEAD")


def _passing_cases(report, revision):
    try:
        xml = ElementTree.parse(report)
    except ElementTree.ParseError as exc:
        raise ValueError("Invalid owner harness results") from exc
    suites = xml.findall("./testsuite")
    if len(suites) != 1 or suites[0].get("name") != f"owner-{revision}":
        raise ValueError("Wrong owner harness revision")
    suite = suites[0]
    cases = suite.findall("testcase")
    if (not cases or suite.get("tests") != str(len(cases))
            or any(suite.get(field) != "0" for field in ("failures", "errors", "skipped"))):
        raise ValueError("Owner harness report must be complete and green")
    for case in cases:
        if any(case.find(tag) is not None for tag in ("skipped", "failure", "error")):
            raise ValueError("Owner harness contains a non-passing case")
        yield case


def check_harness(rows, reports, revision):
    """Correlate exactly one executed assertion per declared journey and surface."""
    _check_report_names(reports)
    expected = {}
    for journey, row in rows.items():
        if not row.get("case"):
            raise ValueError(f"{journey} missing acceptance test")
        path, function = row["case"].split("::")
        module = ".".join(Path(path).with_suffix("").parts)
        proof = {"Q": "verified_effect", "H": "owner_handoff"}.get(row["grant"], "verified_result")
        for surface in (("cli",) if not row.get("bindings") else SURFACES):
            expected[module, f"{function}[{surface}]", f"owner.{journey}"] = proof
    if not expected:
        raise ValueError("Owner harness has no declared cases")
    seen = set()
    for report in reports:
        required = set(DEDICATED_CASES.get(report.name, ()))
        for case in _passing_cases(report, revision):
            node = case.get("classname"), case.get("name")
            required.discard(node)
            if node in seen:
                raise ValueError(f"Duplicate owner harness result {node}")
            seen.add(node)
            for prop in case.findall("properties/property"):
                name = prop.get("name", "")
                if not name.startswith("owner."):
                    continue
                if report.name != "owner-journeys.xml":
                    raise ValueError(f"Owner assertion outside owner-journeys.xml: {name}")
                key = (*node, name)
                if key not in expected or expected.pop(key) != prop.get("value"):
                    raise ValueError(f"Unexpected owner assertion {key}")
        if required:
            raise ValueError(f"Missing dedicated acceptance case in {report.name}: {sorted(required)}")
    if expected:
        raise ValueError(f"Missing passing owner assertion {next(iter(expected))}")


def check_review(rows, review, revision):
    """Review references stay private. The operator must inspect the referenced evidence."""
    if not isinstance(review, dict) or review.get("revision") != revision:
        raise ValueError("Missing or stale private owner review")
    for field, keys in (("clients", CLIENTS), ("journeys", set(rows))):
        refs = review.get(field)
        if not isinstance(refs, dict) or set(refs) != keys or not all(
            isinstance(value, str) and value.strip() for value in refs.values()
        ):
            raise ValueError(f"Incomplete private review for {field}")


def report_hashes(reports):
    """Bind the private review to the exact four reports, regardless of their argument order."""
    _check_report_names(reports)
    return {report.name: hashlib.sha256(report.read_bytes()).hexdigest() for report in reports}


def check_release_reports(review, reports):
    hashes = report_hashes(reports)
    if review.get("harness") != hashes:
        raise ValueError("Harness reports differ from the private review")
    folders = {report.resolve().parent for report in reports}
    if len(folders) != 1:
        raise ValueError("Use a single private harness run")
    receipt = folders.pop() / "harness.json"
    if not receipt.is_file() or receipt.is_symlink():
        raise ValueError("Missing successful owner harness receipt")
    if json.loads(receipt.read_text()) != {"revision": review["revision"], "harness": hashes}:
        raise ValueError("Owner harness receipt differs from the private review")
