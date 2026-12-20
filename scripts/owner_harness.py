"""Run the four CI harness suites locally and retain private, revision-bound reports."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from scripts.check_owner_contract import ROOT
from scripts.owner_acceptance import candidate_revision, report_hashes

# Keep the same selection, restarts and mail isolation as the Harness job.
SUITES = {
    "journeys": ["tests/e2e/test_owner_*.py"],
    "results": ["-m", "not starter_acceptance", "--ignore-glob=*test_owner_*.py"],
    "starter": ["-m", "starter_acceptance"],
    "mail": ["tests/e2e/activity_mail_gate.py"],
}


def collect(parent):
    if parent.resolve().is_relative_to(ROOT):
        raise ValueError("Choose a private directory outside the checkout")
    revision = candidate_revision(ROOT)
    folder = Path(tempfile.mkdtemp(dir=parent.resolve(), prefix="owner-"))
    print(f"Writing private harness results under {folder}", flush=True)
    env = {**os.environ, "HARNESS_SERVICES": "local", "HARNESS_PYTHON": sys.executable}
    for key in ("HARNESS_ACTIVITY_MAIL_PORT", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
        env.pop(key, None)

    def harness(*args):
        subprocess.run(["scripts/harness.sh", *args], cwd=ROOT, env=env, check=True)

    reports = []
    try:
        for name, selection in SUITES.items():
            if name == "mail":
                harness("down")
                env["HARNESS_ACTIVITY_MAIL_PORT"] = "8925"
            if name != "results":
                harness("setup", "--quick")
            if name == "journeys":
                selection = sorted(str(p.relative_to(ROOT)) for p in ROOT.glob(selection[0]))
                if not selection:
                    raise ValueError("No owner journey tests")
            report = folder / f"owner-{name}.xml"
            harness("e2e", *selection, "--fail-on-skip", f"--junitxml={report}",
                    "-o", "junit_family=xunit1", "-o", f"junit_suite_name=owner-{revision}")
            reports.append(report)
    finally:
        failure = sys.exception()
        try:
            harness("down")
        except (OSError, subprocess.CalledProcessError) as cleanup:
            if failure is not None:
                raise ValueError(f"{failure}\nHarness teardown also failed: {cleanup}") from cleanup
            raise

    subprocess.run([sys.executable, "-m", "scripts.check_owner_contract", "--harness-results", *reports],
                   cwd=ROOT, check=True)
    if candidate_revision(ROOT) != revision:
        raise ValueError("Candidate changed during the owner harness run")
    # Only after every wrapper (including its post-pytest checks) and verification succeeded.
    receipt = {"revision": revision, "harness": report_hashes(reports)}
    (folder / "harness.json").write_text(json.dumps(receipt, indent=2) + "\n")
    return folder


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parent", type=Path, help="Existing private folder outside the disposable Linux checkout")
    try:
        collect(parser.parse_args().parent)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from None
