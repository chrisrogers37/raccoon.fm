"""Correlate declared journeys to completed pytest cases and independent owner sign-off."""

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

CLIENTS = {"claude-desktop", "claude-code", "codex-desktop", "codex-cli", "raccoon-cli"}
SURFACES = ("web", "cli", "mcp")
ROOT = Path(__file__).resolve().parents[1]
# Same selection and order as the Harness job. Mail uses its own setup and loopback SMTP.
SUITES = {
    "journeys": ["tests/e2e/test_owner_*.py"],
    "results": ["-m", "not starter_acceptance", "--ignore-glob=*test_owner_*.py"],
    "starter": ["-m", "starter_acceptance"],
    "mail": ["tests/e2e/activity_mail_gate.py"],
}
REPORTS = {f"owner-{name}.xml" for name in SUITES}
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


def _passing_cases(content, revision):
    try:
        xml = ElementTree.fromstring(content)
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


def suite_selection(name):
    if name != "journeys":
        return SUITES[name]
    paths = sorted(str(p.relative_to(ROOT)) for p in ROOT.glob(SUITES[name][0]))
    if not paths:
        raise ValueError("No owner journey tests")
    return paths


def _collected_cases(name):
    """Collect the revision's selected cases independently of the supplied JUnit report."""
    # conftest excludes harness cases unless all three loopback endpoints are set.
    # Collect only, in a fresh interpreter so the caller's pytest state cannot filter the suite.
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.update(RACCOON_E2E_APP_URL="http://127.0.0.1:8000", RACCOON_E2E_FAKE_URL="http://127.0.0.1:8901",
               RACCOON_E2E_FAKE_GOOGLE_URL="http://127.0.0.1:8902", FLASK_SKIP_DOTENV="1")
    output = subprocess.check_output(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "--color=no", "-p", "no:cacheprovider",
         "-o", "addopts=", "-o", "testpaths=tests/e2e", *suite_selection(name)],
        cwd=ROOT, env=env, text=True,
    )
    nodes = set()
    for line in output.splitlines():
        if line.startswith("tests/e2e/") and ".py::" in line:
            path, case = line.split(".py::", 1)
            # JUnit includes class names in classname. Parameter IDs may themselves contain "::".
            address, bracket, parameters = case.partition("[")
            *classes, function = address.split("::")
            module = ".".join([path.replace("/", "."), *classes])
            nodes.add((module, function + bracket + parameters))
    count = re.search(r"^(\d+)(?:/\d+)? tests? collected\b", output, re.MULTILINE)
    if not nodes or not count or len(nodes) != int(count[1]):
        raise ValueError(f"Could not identify the complete {name} harness collection")
    return nodes


def check_harness(rows, reports, revision, *, review=None):
    """Correlate every declared assertion and hash the same bytes that passed validation."""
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
    observed = {}
    hashes = {}
    for report in reports:
        observed[report.name] = set()
        required = set(DEDICATED_CASES.get(report.name, ()))
        content = report.read_bytes()
        hashes[report.name] = hashlib.sha256(content).hexdigest()
        for case in _passing_cases(content, revision):
            node = case.get("classname"), case.get("name")
            observed[report.name].add(node)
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
    for name in SUITES:
        actual = observed[f"owner-{name}.xml"]
        collected = _collected_cases(name)
        if actual != collected:
            raise ValueError(f"{name} harness cases differ from collection: {len(collected - actual)} missing, "
                             f"{len(actual - collected)} unexpected")
    if review is not None:
        _check_release_reports(review, reports, hashes)
    return hashes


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


def _check_release_reports(review, reports, hashes):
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
