"""Harness environments must exclude dotenv files as well as shell exports.

Exercise the shipped shell functions in a temporary checkout containing only
harmless sentinels. The probes use Flask's real CLI and app.run() dotenv paths;
only Werkzeug's server is replaced, so no app or service starts listening.
"""

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SENTINELS = {
    "RACCOON_DOTENV_SENTINEL": "from-env",
    "RACCOON_FLASKENV_SENTINEL": "from-flaskenv",
    "RACCOON_SHELL_SENTINEL": None,
}
PROBE = """
import json
import os
from unittest.mock import patch

from flask import Flask

NAMES = %r


def snapshot():
    return {name: os.environ.get(name) for name in NAMES}


at_import = snapshot()
app = Flask(__name__)


def report():
    print("DOTENV_PROBE=" + json.dumps({"imported": at_import, "running": snapshot()}))


app.cli.command("snapshot")(report)


if __name__ == "__main__":
    with patch("werkzeug.serving.run_simple") as server:
        app.run(use_reloader=False)
        server.assert_called_once()
    report()
""" % (tuple(SENTINELS),)


@pytest.fixture(scope="module")
def bash():
    """The harness requires Bash 4.4+, including on macOS."""
    for candidate in ("/opt/homebrew/bin/bash", shutil.which("bash")):
        if candidate and Path(candidate).is_file():
            version = subprocess.run(
                [candidate, "-c", "(( BASH_VERSINFO[0] > 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] >= 4) ))"],
                capture_output=True,
                timeout=10,
            )
            if version.returncode == 0:
                return candidate
    pytest.skip("the harness requires Bash 4.4+")


def harness_environment(tmp_path, bash, launcher):
    """Capture env -i arguments from the actual functions without dispatching setup."""
    checkout = tmp_path / "checkout"
    scripts = checkout / "scripts"
    scripts.mkdir(parents=True)
    source = (REPO_ROOT / "scripts" / "harness.sh").read_text()
    definitions, separator, _ = source.partition('\ncase "${1:-}" in\n')
    assert separator, "locate the harness command dispatcher before sourcing its functions"
    script = scripts / "harness.sh"
    script.write_text(definitions)
    state = checkout / ".harness"
    state.mkdir()
    (state / "secrets.env").write_text("SECRET_KEY=harmless-test-secret\nWORKER_CONTROL_TOKEN=harmless-control-token\n")
    shutil.copytree(REPO_ROOT / "harness" / "netguard", checkout / "harness" / "netguard")

    # run_checks() performs unrelated lint and migration checks before its env -i.
    # Stub only those commands; the environment construction stays unchanged.
    bin_dir = checkout / "bin"
    bin_dir.mkdir()
    python = bin_dir / "python"
    python.write_text('#!/bin/sh\ncase "$1" in scripts/*) exit 0 ;; esac\nexec "$HARNESS_TEST_PYTHON" "$@"\n')
    python.chmod(0o755)
    ruff = bin_dir / "ruff"
    ruff.write_text("#!/bin/sh\nexit 0\n")
    ruff.chmod(0o755)

    capture = tmp_path / "command.args"
    result = subprocess.run(
        [
            bash,
            "-c",
            textwrap.dedent("""
                source "$1"
                capture="$4"
                env() { printf '%s\\0' env "$@" > "$capture"; echo "$*" >> "$capture.all"; }
                stop_proc() { :; }
                launch_proc() { "${HARNESS_CMD[@]}"; }
                case "$2" in
                    harness) run_harness "$3" -- "$3" ;;
                    fake) start_fake_spotify "$3" ;;
                    api) start_app "$3" ;;
                    worker) start_worker "$3" ;;
                    frontend) start_frontend "$3" ;;
                    checks) run_checks "$3" ;;
                esac
            """),
            "harness-environment-test",
            str(script),
            launcher,
            str(python),
            str(capture),
        ],
        cwd=checkout,
        env={
            "PATH": os.defpath,
            "HOME": str(tmp_path),
            "HARNESS_TEST_PYTHON": sys.executable,
            "RACCOON_SHELL_SENTINEL": "from-shell",
            "FLASK_SKIP_DOTENV": "0",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    command = capture.read_text().rstrip("\0").split("\0")
    assert command[:2] == ["env", "-i"]
    return checkout, command[: command.index(str(python))]


def run_probe(checkout, environment, entrypoint):
    args = ["-m", "flask", "--app", "probe", "snapshot"] if entrypoint == "cli" else ["probe.py"]
    result = subprocess.run(
        [*environment, sys.executable, *args],
        cwd=checkout,
        env={**os.environ, "RACCOON_SHELL_SENTINEL": "from-shell"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    reports = [
        line.removeprefix("DOTENV_PROBE=") for line in result.stdout.splitlines() if line.startswith("DOTENV_PROBE=")
    ]
    assert len(reports) == 1, result.stdout
    return json.loads(reports[0])


@pytest.mark.parametrize("launcher", ["harness", "fake", "checks", "api", "worker", "frontend"])
@pytest.mark.parametrize("location", ["checkout", "ancestor"])
@pytest.mark.parametrize("entrypoint", ["cli", "app_run"])
def test_harness_excludes_dotenv_and_shell_variables(tmp_path, bash, launcher, location, entrypoint):
    checkout, environment = harness_environment(tmp_path, bash, launcher)
    dotenv_dir = checkout if location == "checkout" else tmp_path
    (dotenv_dir / ".env").write_text("RACCOON_DOTENV_SENTINEL=from-env\n")
    (dotenv_dir / ".flaskenv").write_text("RACCOON_FLASKENV_SENTINEL=from-flaskenv\n")
    (checkout / "probe.py").write_text(PROBE)

    # Positive control proves both files are discoverable by the installed
    # Flask/python-dotenv, before checking the harness actually suppresses them.
    load_dotenv = [arg for arg in environment if not arg.startswith("FLASK_SKIP_DOTENV=")]
    control = run_probe(checkout, load_dotenv, entrypoint)
    empty = dict.fromkeys(SENTINELS)
    assert control == {
        "imported": SENTINELS if entrypoint == "cli" else empty,
        "running": SENTINELS,
    }
    assert run_probe(checkout, environment, entrypoint) == {"imported": empty, "running": empty}


def test_the_full_setup_runs_the_checks_that_ci_runs(tmp_path, bash):
    harness_environment(tmp_path, bash, "checks")
    ran = [line.split("/bin/python ", 1)[1] for line in (tmp_path / "command.args.all").read_text().splitlines()]
    assert ran == [
        "-m scripts.check_owner_contract", "-m pytest cli/tests -q -p no:cacheprovider",
        "-m pytest tests/ -m not integration -q -p no:cacheprovider",
    ]


def test_harness_api_and_worker_share_local_private_control(tmp_path, bash):
    _checkout, arguments = harness_environment(tmp_path, bash, "harness")
    environment = dict(argument.split("=", 1) for argument in arguments if "=" in argument)
    assert environment["WORKER_CONTROL_URL"] == "http://127.0.0.1:8001"
    assert environment["WORKER_CONTROL_HOST"] == "127.0.0.1"
    assert environment["WORKER_CONTROL_PORT"] == "8001"
    assert environment["WORKER_CONTROL_TOKEN"] == "harmless-control-token"
    assert environment["SCHEDULER_ENABLED"] == "true"
    assert environment["SCHEDULER_TIMEZONE"] == "UTC"
    assert "8001" in environment["RACCOON_NETGUARD_ALLOW_PORTS"].split(",")


@pytest.mark.parametrize("mode", ["stopped", "failure", "still_owned", "unrelated"])
def test_harness_down_checks_owned_redis_and_still_stops_postgres(tmp_path, bash, mode):
    source = (REPO_ROOT / "scripts/harness.sh").read_text()
    definitions, separator, _ = source.partition('\ncase "${1:-}" in\n')
    assert separator
    script = tmp_path / "scripts" / "harness.sh"
    script.parent.mkdir()
    script.write_text(definitions)
    result = subprocess.run(
        [bash, "-c", textwrap.dedent("""
            source "$1"
            SERVICES=local
            mkdir -p "$STATE/redis"
            echo 123 > "$STATE/redis/redis.pid"
            stop_proc() { :; }
            stop_postgres() { echo postgres; }
            redis-cli() {
                case "$*" in
                    *"info server")
                        if [[ "$MODE" == unrelated ]]; then echo process_id:456; else echo process_id:123; fi ;;
                    *"shutdown nosave")
                        touch "$STATE/requested"
                        if [[ "$MODE" == failure ]]; then return 1; fi
                        if [[ "$MODE" == stopped ]]; then rm "$STATE/redis/redis.pid"; fi ;;
                esac
            }
            cmd_down
        """), "harness-redis-test", str(script)],
        env={**os.environ, "MODE": mode}, capture_output=True, text=True, timeout=10,
    )
    assert (tmp_path / ".harness/requested").exists() == (mode != "unrelated")
    assert "postgres" in result.stdout
    assert (result.returncode == 0) == (mode in {"stopped", "unrelated"})


def test_harness_worker_shutdown_allows_a_slow_drain_without_forcing_kill(tmp_path, bash):
    source = (REPO_ROOT / "scripts/harness.sh").read_text()
    definitions, separator, _ = source.partition('\ncase "${1:-}" in\n')
    assert separator
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "harness.sh"
    script.write_text(definitions)
    result = subprocess.run(
        [
            bash,
            "-c",
            textwrap.dedent("""
            source "$1"
            proc_pid() { printf '999999'; }
            sleep() { :; }
            probes=0
            kill() {
                case "$1" in
                    -0) probes=$((probes + 1)); (( probes < 30 )) ;;
                    -9) printf 'FORCED-KILL'; return 0 ;;
                    *) return 0 ;;
                esac
            }
            stop_proc worker
            (( probes >= 30 ))
        """),
            "harness-drain-test",
            str(script),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "FORCED-KILL" not in result.stdout
