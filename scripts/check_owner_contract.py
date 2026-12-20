"""Check the owner journey inventory against actual CLI and MCP registrations."""

import argparse
import ast
import json
import subprocess
from collections import Counter
from pathlib import Path

from cli.src.raccoon_cli.arguments import LOCAL
from raccoon.services import agent_read, agent_writes
from raccoon.services.owner.bindings import BINDINGS
from scripts.owner_acceptance import candidate_revision, check_harness, check_review
from scripts.owner_contracts import ROOT, generated

INVENTORY = ROOT / "tests/contracts/owner/coverage.json"
FAMILIES = {"R": 22, "L": 10, "W": 17, "S": 25, "A": 14, "C": 25}
JOURNEYS = {f"{family}{i:02d}" for family, size in FAMILIES.items() for i in range(1, size + 1)}
GRANTS = {"R", "R*", "D", "E", "W", "Q", "C", "H", "L"}


def _unique(items):
    if len(dict(items)) != len(items):
        raise ValueError("Duplicate key in owner inventory")
    return dict(items)


def inventory():
    return json.loads(INVENTORY.read_text(), object_pairs_hook=_unique)


def _has_harness_test(case, fixtures):
    if not isinstance(case, str) or case.count("::") != 1:
        return False
    fixture, name = case.split("::")
    if fixture not in fixtures or not name.startswith("test_"):
        return False
    # Harness discovery includes module-level test functions in test_*.py files.
    path = Path(fixture)
    if path.parent != Path("tests/e2e") or not (path.match("test_*.py") or path.name == "activity_mail_gate.py"):
        return False
    module = ast.parse((ROOT / path).read_text())
    return any(isinstance(node, ast.FunctionDef) and node.name == name for node in module.body)


def check(rows, *, release=False, report=None, review=None):
    if set(rows) != JOURNEYS:
        raise ValueError(f"Unexpected or missing owner journeys {sorted(set(rows) ^ JOURNEYS)}")
    expected = {b.command: b.tool for b in BINDINGS}
    covered, local = set(), set()
    for key, row in rows.items():
        state = row.get("state")
        grant = row.get("grant")
        if grant not in GRANTS or state not in ("open", "partial", "candidate", "verified"):
            raise ValueError(f"{key} invalid state or grant")
        if row.keys() - {"state", "grant", "bindings", "fixtures", "local", "case"}:
            raise ValueError(f"{key} unknown inventory field")
        if state == "open":
            if row.keys() != {"state", "grant"}:
                raise ValueError(f"{key} open row cannot claim coverage")
            continue
        pairs, commands, fixtures = row.get("bindings", {}), row.get("local", []), row.get("fixtures")
        if not isinstance(pairs, dict) or not isinstance(commands, list) or not (pairs or commands):
            raise ValueError(f"{key} missing operation")
        if not isinstance(fixtures, list) or not fixtures:
            raise ValueError(f"{key} missing fixture")
        for fixture in fixtures:
            path = Path(fixture)
            if (not fixture.startswith(("tests/", "cli/tests/", "web/tests/")) or ".." in path.parts
                    or not ((ROOT / path).is_file() and fixture.endswith((".py", ".spec.ts", ".test.mjs")))):
                raise ValueError(f"{key} invalid fixture {fixture}")
        if not _has_harness_test(row.get("case"), fixtures):
            raise ValueError(f"{key} missing acceptance test")
        if grant == "E" and set(pairs.values()) != {agent_writes.VISIT}:
            raise ValueError(f"{key} expected explicit starter visit")
        if grant == "L" and (pairs or not commands):
            raise ValueError(f"{key} workspace selection must stay local")
        if grant in ("W", "Q"):
            previews = set(pairs.values()).intersection(agent_writes.PREVIEWS)
            if not previews:
                raise ValueError(f"{key} missing review")
            durable = previews.intersection(agent_writes.ADMISSIONS)
            if (grant == "W" and durable) or (grant == "Q" and durable != previews):
                raise ValueError(f"{key} wrong admission class")
        for command, tool in pairs.items():
            if command not in expected or expected[command] != tool:
                raise ValueError(f"{key} unexpected binding for {command}")
            if grant in ("R", "H", "L", "D") and tool not in agent_read.ALL_TOOLS:
                raise ValueError(f"{key} write registered on a read or owner-only journey")
            if grant == "C" and tool not in (agent_writes.APPLY, agent_writes.CANCEL):
                raise ValueError(f"{key} expected a preview decision")
            if grant == "R*" and tool not in (agent_writes.GET, "get_draft", "get_activation_receipt"):
                raise ValueError(f"{key} expected a reviewed preview")
            covered.add(command)
        local.update(commands)
    if covered != set(expected) or local != set(LOCAL):
        raise ValueError(f"Unclassified commands {sorted((covered ^ set(expected)) | (local ^ set(LOCAL)))}")
    counts = Counter(row["state"] for row in rows.values())
    if release and counts["verified"] != len(rows):
        raise ValueError(f"Owner release blocked by {len(rows) - counts['verified']} unverified journeys")
    if report or release:
        revision = candidate_revision(ROOT)
        if release:
            check_review(rows, review, revision)
        check_harness(rows, report, revision, review=review if release else None)
    return dict(sorted(counts.items()))


def check_generated():
    for name, data in generated():
        if (ROOT / name).read_bytes() != data.encode():
            raise ValueError(f"Stale owner binding {name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", action="store_true", help="Reject every pending journey")
    parser.add_argument("--harness-results", type=Path, nargs="+", help="Current candidate JUnit reports")
    parser.add_argument("--review", type=Path, help="Private native client and journey review for release")
    args = parser.parse_args()
    try:
        private = [*(args.harness_results or []), args.review] if args.release else [args.review]
        if any(path and path.resolve().is_relative_to(ROOT) for path in private):
            raise ValueError("Keep private owner evidence outside the checkout")
        revision = candidate_revision(ROOT) if args.release or args.harness_results else None
        review = json.loads(args.review.read_text(), object_pairs_hook=_unique) if args.review else None
        counts = check(inventory(), release=args.release, report=args.harness_results, review=review)
        check_generated()
        if revision and candidate_revision(ROOT) != revision:
            raise ValueError("Candidate changed during owner contract verification")
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from None
    print(f"Checked {len(JOURNEYS)} owner journeys, {len(BINDINGS)} hosted and {len(LOCAL)} local commands", counts)


if __name__ == "__main__":
    main()
