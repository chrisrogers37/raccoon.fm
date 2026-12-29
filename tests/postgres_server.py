"""The test PostgreSQL for the tests that need the real server: locks, LISTEN and transactional DDL.

``tests/conftest.py`` registers this module (``pytest_plugins``), so ``postgres_url`` needs no
import. The tests that use it carry the ``integration`` marker, which the unit run deselects; CI
runs them in its PostgreSQL integration step, where the runner's PostgreSQL binaries are on PATH.

The fixture yields the URL of a server on this machine, from one of two places:

* ``RACCOON_TEST_POSTGRES_URL``, an isolated local database that the caller already runs; or
* a throwaway cluster that PostgreSQL's binaries on PATH start on a free loopback port for one test
  module. It stops after the module, and on Linux also when the run ends before that, even killed.

With neither, the tests skip. A ``--fail-on-skip`` run (tests/fail_on_skip.py) fails on that skip
instead of passing without having tested PostgreSQL.
"""

import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
import sqlalchemy as sa

# The only hosts a test PostgreSQL may be on. A test that creates schemas or runs DDL asserts it too.
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


@pytest.fixture(scope="module")
def postgres_url(tmp_path_factory):
    supplied = os.getenv("RACCOON_TEST_POSTGRES_URL") or os.getenv("SHUFFIFY_TEST_POSTGRES_URL")
    if supplied:
        assert sa.make_url(supplied).host in LOCAL_HOSTS, "Use a local PostgreSQL test server."
        yield supplied
        return
    initdb = shutil.which("initdb")
    pg_bin = Path(initdb).parent if initdb else None
    if pg_bin is None or not (pg_bin / "postgres").is_file():
        pytest.skip("Local PostgreSQL binaries or RACCOON_TEST_POSTGRES_URL are required.")
    # Inside pytest's own temporary directory: what a killed run leaves there, pytest removes in a later run.
    with tempfile.TemporaryDirectory(prefix="raccoon-queue-pg-", dir=tmp_path_factory.getbasetemp()) as directory:
        data = Path(directory) / "data"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        subprocess.run([str(pg_bin / "initdb"), "-D", str(data), "--auth=trust", "--no-locale", "-E", "UTF8"],
                       check=True, capture_output=True)
        # The kernel sends the server SIGQUIT, an immediate shutdown, when this process ends, even by SIGKILL.
        # Only a direct child gets that, so pg_ctl, which starts the server and exits, is no help here.
        # Without setpriv, as on macOS, the server starts all the same, but a killed run leaves it running.
        ends_with_us = ["setpriv", "--pdeathsig", "QUIT"] if shutil.which("setpriv") else []
        log = Path(directory) / "postgres.log"
        with log.open("wb") as output:
            # Loopback TCP only, no Unix socket. In a session of its own, so Ctrl-C reaches the tests first.
            server = subprocess.Popen(
                [*ends_with_us, str(pg_bin / "postgres"), "-D", str(data),
                 "-h", "127.0.0.1", "-p", str(port), "-k", ""],
                stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True)
        try:
            deadline = time.monotonic() + 60
            while not _is_ready(data):
                assert server.poll() is None and time.monotonic() < deadline, log.read_text()
                time.sleep(0.1)
            yield f"postgresql+psycopg2://{os.environ.get('USER', 'postgres')}@127.0.0.1:{port}/postgres"
        finally:
            server.send_signal(signal.SIGQUIT)
            server.wait(timeout=60)


def _is_ready(data):
    """Whether the server of this data directory answers. It says so in its pid file, where pg_ctl looks too.

    Asking the port would not do: another server may have taken it, and this one is then about to exit.
    """
    try:
        return (data / "postmaster.pid").read_text().split("\n")[7].strip() == "ready"
    except (OSError, IndexError):  # not written yet
        return False
