"""Inject one worker fault at a durable boundary while keeping the real command and repository."""

import pytest
from sqlalchemy.exc import OperationalError

from shuffify.services.operations.journal import READ_DEADLINE_LIMIT
from shuffify.services.operations.repository import PlaylistNeedsReview
from shuffify.spotify.deadline import SpotifyDeadlineError
from tests.services.operations.test_crash_recovery import Crash, expire_lease
from tests.services.operations.test_read_deferral_budget import make_due


def after_batches(count):
    return lambda document: document.get("progress", {}).get("batches_done") == count


def proof_saved(document):
    return bool((document.get("boundaries", {}).get("current") or {}).get("verified"))


def recovery_deadline():
    return SpotifyDeadlineError("Recovery read deadline")


def fail_reads(case, monkeypatch, failures, error, *, then_read=True):
    """Fail the next Spotify reads with fresh errors, then read normally or fail the test."""
    read = case.world.read

    def unavailable(resource):
        nonlocal failures
        if failures:
            failures -= 1
            raise error()
        if not then_read:
            pytest.fail("An expired verification must stop before another Spotify read")
        return read(resource)

    monkeypatch.setattr(case.world, "read", unavailable)


def crash_after_checkpoint(case, row, monkeypatch, stop, *, run=None):
    """Crash after the first committed checkpoint that `stop` selects, then expire the lease."""
    checkpoint = case.repository.checkpoint

    def interrupt(lease, document, **options):
        result = checkpoint(lease, document, **options)
        if stop(document):
            raise Crash()
        return result

    with monkeypatch.context() as patch, pytest.raises(Crash):
        patch.setattr(case.repository, "checkpoint", interrupt)
        (run or case.run)(row)
    expire_lease(case.repository, row.id)
    saved = case.repository.get(row.id).journal
    assert stop(saved)
    return saved


def fail_journal_read(case, patch, fail_at):
    get = case.repository.get
    reads = 0

    def fail_once(*args, **kwargs):
        nonlocal reads
        reads += 1
        if reads == fail_at:
            raise OperationalError("Reading the verification journal", {}, Exception())
        return get(*args, **kwargs)

    patch.setattr(case.repository, "get", fail_once)


def lose_commit_reply(case, patch, step, error):
    """Run the named transaction, then lose its first successful reply."""
    local = case.repository.local_step
    lost = []

    def commit(lease, name, callback, **options):
        result = local(lease, name, callback, **options)
        if name == step and not lost:
            lost.append(name)
            raise error
        return result

    patch.setattr(case.repository, "local_step", commit)
    return lost


def crash_after_commit(case, row, monkeypatch, step, run):
    with monkeypatch.context() as patch, pytest.raises(Crash):
        lost = lose_commit_reply(case, patch, step, Crash())
        run(row)
    assert lost == [step]
    assert step in case.repository.get(row.id).journal["runtime"]["local_steps"]
    expire_lease(case.repository, row.id)


def exhaust_recovery_reads(case, row, patch, run):
    """Spend exactly one budget across attempts, leaving the provider healthy for rollback."""
    fail_reads(case, patch, READ_DEADLINE_LIMIT, recovery_deadline)
    for attempt in range(1, READ_DEADLINE_LIMIT):
        waiting = run(row, finished=False)
        assert waiting.id == row.id
        assert waiting.journal["read_retry"]["deadline_expiries"] == attempt
        make_due(case, row.id)
    completed = run(row)
    assert completed.id == row.id
    assert completed.journal["abort"]["reason"] == "read_retry_exhausted"
    return completed


def assert_both_held(case, row):
    for playlist in ("target", "archive"):
        with pytest.raises(PlaylistNeedsReview) as blocked:
            case.repository.enqueue(kind="shuffle", workspace_id=case.workspace.id, targets=[playlist], payload={})
        assert blocked.value.operation_id == row.id
