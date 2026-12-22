"""A failed read, checkpoint and local acceptance can lead to the same public hold."""

import logging
import re
from datetime import datetime, timezone

import pytest
from sqlalchemy.exc import OperationalError

from raccoon.services.operations import diagnostics as worker_diagnostics
from raccoon.services.operations.commands import routines
from raccoon.services.operations.executors import rotate
from raccoon.services.operations.journal import (
    READ_DEADLINE_LIMIT,
    NeedsAttention,
    OperationAborted,
    OperationDeferred,
)
from raccoon.services.operations.repository import Lease, LeaseLost
from raccoon.spotify.deadline import SpotifyDeadlineError
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked, SpotifyDispatchBusy
from raccoon.spotify.exceptions import SpotifyQuotaExceededError, SpotifyRateLimitError, SpotifyReadTransientError
from tests.services.operations.recovery_faults import after_batches, crash_after_checkpoint, fail_journal_read
from tests.services.operations.test_read_deferral_budget import make_due
from tests.services.operations.test_routine_commands import (
    defer_until_verification_limit,
    timeout_verification,
)
from tests.services.operations.test_routine_commands import (
    routine as rotation,  # noqa: F401
)
from tests.services.operations.test_starter_worker_proof import (  # noqa: F401
    fake_spotify,
    fake_spotify_server,
    make_postgres_app,
    postgres_app,
    postgres_repository,
    started,
)

LOGGER = "raccoon.services.operations.diagnostics"
WORDS = {"initial", "recovery", "succeeded", "failed", "rolled_back", "needs_attention", "deferred", "interrupted"}


@pytest.fixture
def swap(rotation, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger=LOGGER)
    row, _ = rotation.enqueue("rotate", origin="scheduler", params={"target_size": 3, "rotation_count": 1})
    yield rotation, row
    assert [method for method, _, _ in rotation.world.writes] == ["POST", "POST", "DELETE", "DELETE"]


def logged(caplog):
    records = [record for record in caplog.records if record.name == LOGGER]
    assert all(record.levelno == logging.INFO and record.exc_info is None for record in records)
    return [record.getMessage() for record in records]


def diagnostics(caplog):
    return [message for message in logged(caplog) if " stage=" in message]


def attempts(caplog):
    """The line that ends each attempt, as fields. A value is a number or a fixed word, so never a name or an ID."""
    lines = [dict(field.split("=") for field in message.split(" "))
             for message in logged(caplog) if " outcome=" in message]
    assert all(value in WORDS or re.fullmatch(r"\d+(\.\d)?", value) for line in lines for value in line.values())
    return lines


def expected(row, stage, cause, *, recovering=False, proof=False):
    return (f"operation_id={row.id} attempt={'recovery' if recovering else 'initial'} "
            f"stage={stage} cause={cause} proof_retained={proof}")


def test_uninterrupted_swap_is_quiet(swap, caplog):
    routine, row = swap
    assert routine.run(row).state == "succeeded"
    assert not diagnostics(caplog)


@pytest.mark.integration
def test_each_attempt_ends_with_one_line_that_agrees_with_what_spotify_saw(started, monkeypatch, caplog):  # noqa: F811
    """One attempt that Spotify cuts short, and the next one, which finishes the work."""
    caplog.set_level(logging.INFO, logger=LOGGER)
    fake, worker, seen = started.app, started.build(), []
    answer = fake.wsgi_app

    def watched(environ, start_response):
        seen.append((environ["REQUEST_METHOD"], environ["PATH_INFO"].rsplit("/", 1)[1]))
        return answer(environ, start_response)

    monkeypatch.setattr(fake, "wsgi_app", watched)
    operation_id = started.accept()
    faults = fake.config["FAULTS"]
    faults.arm({"operation": "GET /playlists/{playlist_id}", "kind": "slow", "delay": 0.3})
    faults.arm({"operation": "GET /playlists/{playlist_id}/items", "kind": "rate_limit", "retry_after": 3600,
                "skip": 4})
    assert not worker.run_once(operation_id)
    sent = len(seen)
    make_due(worker, operation_id)
    assert worker.run_once(operation_id)

    cut_short, finished = attempts(caplog)
    assert (cut_short["attempt"], cut_short["outcome"], cut_short["steps_done"]) == ("initial", "deferred", "0")
    assert (finished["attempt"], finished["outcome"], finished["steps_done"]) == ("recovery", "succeeded", "1")
    assert cut_short["operation_id"] == finished["operation_id"] == str(operation_id)
    assert (int(cut_short["requests"]), int(finished["requests"])) == (sent, len(seen) - sent)
    pages = seen[sent:].count(("GET", "items"))
    assert (cut_short["pages_read"], cut_short["playlist_reads"]) == ("4", "1")
    assert (int(finished["pages_read"]), int(finished["playlist_reads"])) == (pages, pages // 3)  # 105 tracks.
    assert 0.3 <= float(cut_short["slowest_request_seconds"]) <= float(cut_short["spotify_seconds"])
    for line in (cut_short, finished):
        spent = sum(float(line[name]) for name in ("spotify_seconds", "workspace_row_seconds", "pause_seconds"))
        assert spent <= float(line["seconds"]) + 0.2  # Four figures, each rounded to a tenth.


def test_an_attempt_that_neither_settles_nor_defers_was_interrupted(swap, monkeypatch, caplog):
    routine, row = swap
    crash_after_checkpoint(routine, row, monkeypatch, after_batches(4))
    (line,) = attempts(caplog)
    assert (line["attempt"], line["outcome"], line["steps_done"]) == ("initial", "interrupted", "0")


def test_old_snapshot_during_reconciliation_is_distinct_from_final_verification(swap, monkeypatch, caplog):
    routine, row = swap
    read = routine.world.read
    before = read("target")

    def lagged(resource):
        if len(routine.world.writes) == 4 and resource == "target":
            return before
        return read(resource)

    with monkeypatch.context() as patch:
        patch.setattr(routine.world, "read", lagged)
        assert routine.run(row, finished=False).state == "running"
    assert diagnostics(caplog) == [expected(row, "spotify_read", "stale")]
    make_due(routine, row.id)
    assert routine.run(row).state == "succeeded"


def test_external_edit_during_verification_reports_a_conflict(swap, monkeypatch, caplog):
    routine, row = swap
    verify = rotate.verify_resources

    def edited(runtime, desired, label):
        routine.world.playlists["target"].update(track_uris=[], snapshot_id="external")
        return verify(runtime, desired, label)

    monkeypatch.setattr(rotate, "verify_resources", edited)
    assert routine.run(row).state == "needs_attention"
    assert diagnostics(caplog) == [expected(row, "spotify_verification", "needs_attention")]


@pytest.mark.parametrize("cause", ["deadline", "needs_attention"])
def test_ledger_verification_after_the_executor_read_is_distinct(swap, monkeypatch, caplog, cause):
    routine, row = swap
    verify = rotate.verify_resources

    def unavailable(resource):
        raise SpotifyDeadlineError("private deadline")

    def after_read(runtime, desired, label):
        result = verify(runtime, desired, label)
        if cause == "deadline":
            monkeypatch.setattr(routine.world, "read", unavailable)
        else:
            routine.world.playlists["target"].update(track_uris=[], snapshot_id="external")
        return result

    monkeypatch.setattr(rotate, "verify_resources", after_read)
    outcome = routine.run(row, finished=cause == "needs_attention")
    assert outcome.state == ("running" if cause == "deadline" else "needs_attention")
    assert diagnostics(caplog) == [expected(row, "spotify_verification", cause, proof=True)]


def test_exhaustion_is_visible_even_when_the_hold_checkpoint_fails(swap, monkeypatch, caplog):
    routine, row = swap
    defer_until_verification_limit(routine, row, monkeypatch, elapsed=True)
    caplog.clear()
    checkpoint = routine.repository.checkpoint

    def unavailable(lease, document, **options):
        if document.get("abort"):
            raise OperationalError("Saving hold", {}, Exception())
        return checkpoint(lease, document, **options)

    monkeypatch.setattr(routine.repository, "checkpoint", unavailable)
    assert routine.run(row, finished=False).state == "running"
    assert diagnostics(caplog) == [
        expected(row, "read_retry", "exhausted", recovering=True),
        expected(row, "journal_checkpoint", "database", recovering=True),
    ]


def test_missing_accepted_boundary_is_a_publication_error(swap, monkeypatch, caplog):
    routine, row = swap
    local = routine.repository.local_step

    def missing(lease, name, callback, **kwargs):
        if name == "accept.rotate":
            return {}
        return local(lease, name, callback, **kwargs)

    monkeypatch.setattr(routine.repository, "local_step", missing)
    assert routine.run(row).state == "needs_attention"
    assert diagnostics(caplog) == [expected(row, "local_publication", "other", proof=True)]


def test_verification_deadline_is_distinct_from_publication_even_after_proof(swap, monkeypatch, caplog):
    routine, row = swap
    timeout_verification(monkeypatch)
    for attempt in range(READ_DEADLINE_LIMIT):
        last = attempt == READ_DEADLINE_LIMIT - 1
        outcome = routine.run(row, finished=last)
        messages = [expected(row, "spotify_verification", "deadline", recovering=bool(attempt), proof=bool(attempt))]
        if last:
            messages.append(expected(row, "read_retry", "exhausted", recovering=True, proof=True))
        assert diagnostics(caplog) == messages
        caplog.clear()
        if not last:
            make_due(routine, row.id)
    assert outcome.state == "needs_attention"
    assert outcome.journal["recovery"]["reason"] == "read_retry_exhausted"


@pytest.mark.parametrize("recovering", [False, True])
def test_journal_read_before_publication_is_identified_even_with_proof(swap, monkeypatch, caplog, recovering):
    routine, row = swap
    if recovering:
        crash_after_checkpoint(routine, row, monkeypatch, after_batches(4))
    verify = rotate.verify_resources

    def verify_during_outage(runtime, desired, label):
        with monkeypatch.context() as patch:
            fail_journal_read(routine, patch, 2)
            return verify(runtime, desired, label)

    monkeypatch.setattr(rotate, "verify_resources", verify_during_outage)
    outcome = routine.run(row, finished=recovering)
    if recovering:
        assert outcome.journal["result"]["error_code"] == "verified_step_publication_failed"
    else:
        assert outcome.state == "running" and outcome.lease_owner is None
    assert diagnostics(caplog) == [expected(row, "journal_read", "database", recovering=recovering, proof=recovering)]


@pytest.mark.parametrize("fail_at,stage", [(2, "runtime_load"), (3, "journal_read")])
def test_startup_failure_retains_recovery_direction(swap, monkeypatch, caplog, fail_at, stage):
    routine, row = swap
    crash_after_checkpoint(routine, row, monkeypatch, after_batches(4))
    fail_journal_read(routine, monkeypatch, fail_at)
    outcome = routine.run(row, finished=False)
    assert outcome.state == "running" and outcome.lease_owner is None
    assert diagnostics(caplog) == [expected(row, stage, "database", recovering=True)]


def test_retry_checkpoint_failure_preserves_both_causes(swap, monkeypatch, caplog):
    routine, row = swap
    checkpoint = routine.repository.checkpoint

    def fail(lease, document, **kwargs):
        if document.get("read_retry"):
            raise OperationalError("UPDATE private_table", {"key": "private-key"}, Exception("private detail"))
        return checkpoint(lease, document, **kwargs)

    timeout_verification(monkeypatch, retry_after=120)
    monkeypatch.setattr(routine.repository, "checkpoint", fail)
    assert routine.run(row, finished=False).state == "running"
    assert diagnostics(caplog) == [
        expected(row, "spotify_verification", "rate_limit"),
        expected(row, "journal_checkpoint", "database"),
    ]


def test_verified_checkpoint_failure_precedes_local_acceptance(swap, monkeypatch, caplog):
    routine, row = swap
    checkpoint = routine.repository.checkpoint

    def fail(lease, document, **kwargs):
        current = document.get("boundaries", {}).get("current") or {}
        if current.get("verified"):
            raise OperationalError("UPDATE private_table", {}, Exception("private proof"))
        return checkpoint(lease, document, **kwargs)

    monkeypatch.setattr(routine.repository, "checkpoint", fail)
    outcome = routine.run(row)
    assert outcome.state == "needs_attention"
    assert "accept.rotate" not in outcome.journal["runtime"]["local_steps"]
    assert diagnostics(caplog) == [expected(row, "journal_checkpoint", "database", proof=True)]


@pytest.mark.parametrize("lost_reply", [False, True])
def test_acceptance_error_does_not_claim_the_transaction_rolled_back(swap, monkeypatch, caplog, lost_reply):
    routine, row = swap
    local_step = routine.repository.local_step

    def fail(lease, name, callback, **kwargs):
        if name == "accept.rotate":
            if lost_reply:
                local_step(lease, name, callback, **kwargs)
            raise OperationalError("INSERT private_table", {"track": "private-uri"}, Exception("private detail"))
        return local_step(lease, name, callback, **kwargs)

    monkeypatch.setattr(routine.repository, "local_step", fail)
    outcome = routine.run(row)
    assert outcome.state == ("succeeded" if lost_reply else "needs_attention")
    assert ("accept.rotate" in outcome.journal["runtime"]["local_steps"]) is lost_reply
    assert diagnostics(caplog) == [expected(row, "local_publication", "database", proof=True)]
    assert "private" not in str(outcome.journal["result"])


def test_failed_commit_callback_exposes_only_the_wrapped_error_category(swap, monkeypatch, caplog):
    routine, row = swap

    def broken(*args, **kwargs):
        raise OperationalError("UPDATE private_table", {"token": "private-token"}, Exception("private SQL"))

    monkeypatch.setattr(routines.OperationBookkeeping, "prepared_lock_rows", broken)
    assert routine.run(row).state == "needs_attention"
    assert diagnostics(caplog) == [expected(row, "local_publication", "database", proof=True)]


def test_after_verification_callback_failure_is_separate_from_acceptance(swap, monkeypatch, caplog):
    routine, row = swap

    def broken(*args):
        raise ValueError("private playlist and track")

    monkeypatch.setattr(routines, "_record_history", broken)
    assert routine.run(row).state == "needs_attention"
    assert diagnostics(caplog) == [expected(row, "verified_history", "other", proof=True)]


def test_broken_log_handler_cannot_change_verification_recovery(swap, monkeypatch):
    routine, row = swap
    calls = []

    def broken(*args, **kwargs):
        calls.append(True)
        raise RuntimeError("unavailable log handler")

    with monkeypatch.context() as patch:
        patch.setattr(worker_diagnostics.logger, "info", broken)
        timeout_verification(patch)
        assert routine.run(row, finished=False).state == "running"
    assert calls == [True, True]  # The failed read, then the end of the attempt.
    make_due(routine, row.id)
    assert routine.run(row).state == "succeeded"


@pytest.mark.parametrize("error,cause", [
    (SpotifyQuotaExceededError("private"), "quota"),
    (SpotifyRateLimitError("private"), "rate_limit"),
    (SpotifyReadTransientError("private"), "transient_read"),
    (NeedsAttention("private"), "needs_attention"),
])
def test_read_failure_categories_omit_private_context(error, cause, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    lease = Lease(1, "private", ("target",), False)
    worker_diagnostics.log_failure(lease, "spotify_read", error)
    assert diagnostics(caplog) == [
        f"operation_id=1 attempt=initial stage=spotify_read cause={cause} proof_retained=False"
    ]


@pytest.mark.parametrize("signal", [
    LeaseLost(), SpotifyDispatchBlocked(), OperationAborted("stop"),
    SpotifyDispatchBusy(retry_after=1), OperationDeferred(datetime.now(timezone.utc)),
])
def test_worker_control_is_not_a_publication_failure(signal, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    error = RuntimeError("private wrapper")
    error.__cause__ = signal
    worker_diagnostics.log_failure(Lease(1, "private", ("target",), False), "local_publication", error)
    assert not diagnostics(caplog)
