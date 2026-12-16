"""One bounded maintenance page. Keep durable identities and the evidence still used by readers."""

from collections import Counter
from datetime import datetime, timedelta, timezone

from sqlalchemy import LargeBinary, String, cast, func, or_, select
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from shuffify.models.db import JobExecution, PlaylistSnapshot, Schedule
from shuffify.models.journal_storage import retention_reader
from shuffify.services.live_review_bindings import fingerprint
from shuffify.services.operations.history import HistoryStore
from shuffify.services.operations.repository import try_lock_history_owner
from shuffify.services.operations.snapshot_evidence import independent_move

RETENTION_DAYS = 90
MAX_PAGE = 100
SETTLED = ("succeeded", "failed", "rolled_back")
LEGACY_TERMINAL = ("success", "failed", "failed_rolled_back", "skipped")


_SUMMARY_KEYS = {"result", "progress", "recovery", "verified_target_v1"}
# These readers use detailed provider checkpoints that the retention sweep removes.
_CHECKPOINT_KINDS = {
    "workshop_finalize_raids", "workshop_finalize_restore", "workshop_archive_append",
    "unarchive", "setup_playlist_create", "raid_link_create", "pair_create", "pending_dismiss",
}


def _target_digest(row):
    return fingerprint([row.workspace_id, row.id, row.kind, row.targets, row.journal["result"]])


def retained_target_verified(row):
    """Match only a compacted result for this exact execution and its original targets."""
    return (row.state == "succeeded" and row.kind in _CHECKPOINT_KINDS
            and isinstance(row.journal, dict) and row.journal.keys() <= _SUMMARY_KEYS
            and isinstance(row.journal.get("result"), dict) and "verified_target_v1" in row.journal
            and row.journal["verified_target_v1"] == _target_digest(row))


def _journal_holds(row):
    document = row.journal
    if (not isinstance(document, dict) or type(document.get("version", 1)) is not int
            or document.get("version", 1) != 1):
        yield "unsupported_journal"
        return
    if document.get("status") == "needs_attention":
        yield "needs_attention"
    runtime = document.get("runtime", {})
    if not isinstance(runtime, dict):
        yield "unsupported_journal"
        return
    if "restoration" in runtime:
        yield "restoration_marker"
    recovery = document.get("recovery", {})
    if not isinstance(recovery, dict):
        yield "unsupported_journal"
    elif recovery.get("available"):
        yield "open_recovery"
    marker = runtime.get("terminal_finalization")
    # Without a final worker decision, a journal with private execution evidence stays intact.
    if marker is None and document.keys() - _SUMMARY_KEYS:
        yield "incomplete_finalization"
    if marker is not None and (
        not isinstance(marker, dict) or marker.get("done") is not True or marker.get("state") != row.state
    ):
        yield "incomplete_finalization"
    # Even a terminal marker cannot settle a batch whose dispatch remains ambiguous.
    for key in ("plans", "compensation"):
        plans = document.get(key, [])
        if not isinstance(plans, list):
            yield "unsupported_journal"
            continue
        for plan in plans:
            if not isinstance(plan, dict) or not isinstance(plan.get("batches"), list):
                yield "unsupported_journal"
                continue
            if any(not isinstance(batch, dict) or batch.get("state") not in ("prepared", "acknowledged", "rejected")
                   for batch in plan["batches"]):
                yield "ambiguous_dispatch"


def _captured_parent():
    return cast(JobExecution.payload["command"]["capture"]["operation_id"].as_string(), String)


def _links(storage, ids):
    """Read at most one snapshot reference and one parent reference per source execution."""
    parent = PlaylistSnapshot.job_execution_id
    groups = (select(parent.label("parent"), func.min(PlaylistSnapshot.id).label("first"), func.count().label("n"))
              .where(parent.in_(ids)).group_by(parent).subquery())
    # A second link rules out the single-snapshot exception. Keep one row per execution even then.
    snapshots = (select(groups.c.parent, PlaylistSnapshot).select_from(groups)
                 .join(JobExecution, JobExecution.id == groups.c.parent)
                 .outerjoin(PlaylistSnapshot, (groups.c.n == 1) & (JobExecution.kind == "workshop_commit")
                            & (groups.c.first == PlaylistSnapshot.id)))
    # A restoration's immutable capture references the parent within the same workspace.
    captured_id = _captured_parent()
    parents = select(JobExecution.workspace_id, captured_id).where(
        JobExecution.kind == "operation_restore", captured_id.in_([str(key) for key in ids]),
    ).distinct()
    return dict(storage.execute(snapshots).all()), set(storage.execute(parents))


def _snapshot_protects(storage, row):
    # The execution lock fences new FK links. Discover existing links before SKIP LOCKED so a
    # concurrent snapshot edit or deletion cannot be mistaken for the absence of a link.
    ids = storage.scalars(select(PlaylistSnapshot.id).where(
        PlaylistSnapshot.job_execution_id == row.id,
    ).limit(2)).all()
    if not ids:
        return False
    if len(ids) != 1 or row.kind != "workshop_commit":
        return True
    snapshot = storage.scalar(select(PlaylistSnapshot).where(
        PlaylistSnapshot.id == ids[0], PlaylistSnapshot.job_execution_id == row.id,
    ).with_for_update(skip_locked=True))
    return not independent_move(row, snapshot)


def _holds(storage, row, cutoff, *, report_links):
    """Writers stop at the first hold. Reporting counts every visible reason once per row."""
    writing = report_links is None
    if row.completed_at is None:
        yield "unfinished"
    elif row.completed_at >= cutoff:
        yield "within_retention"
    if row.lease_owner is not None or row.lease_expires_at is not None:
        yield "leased"
    if row.kind is None:
        if row.state is not None or row.status not in LEGACY_TERMINAL:
            yield "unsettled"
        if row.journal:
            yield "legacy_journal"
        if row.request_key is not None or row.scheduled_for is not None:
            yield "replay"
        if row.starter_outcome_version is not None:
            yield "starter_proof"
    else:
        if row.kind == "operation_restore":
            yield "restoration_child"
        if row.state not in SETTLED:
            yield "needs_attention" if row.state == "needs_attention" else "unsettled"
        yield from _journal_holds(row)
    if (
        row.kind is None and row.schedule_id is not None and row.status == "skipped"
        and isinstance(row.result_json, dict) and row.result_json.get("schedule_skip_code")
        and storage.scalar(select(Schedule.id).where(
            Schedule.id == row.schedule_id,
            Schedule.workspace_id == row.workspace_id,
            Schedule.starter_policy_version.is_not(None),
            Schedule.starter_first_due_at == row.started_at,
        )) is not None
    ):
        yield "starter_proof"
    # Only the read-only report can reuse page-wide references. Writers must read after locking.
    if writing:
        if _snapshot_protects(storage, row):
            yield "snapshot"
        if storage.scalar(select(JobExecution.id).where(
            JobExecution.workspace_id == row.workspace_id, JobExecution.kind == "operation_restore",
            _captured_parent() == str(row.id),
        ).limit(1)):
            yield "restoration_parent"
    else:
        snapshots, parents = report_links
        if row.id in snapshots and not independent_move(row, snapshots[row.id]):
            yield "snapshot"
        if (row.workspace_id, str(row.id)) in parents:
            yield "restoration_parent"
    if isinstance(row.journal, dict) and "history" in row.journal:
        if writing and not try_lock_history_owner(storage, row.workspace_id):
            yield "history_busy"
        elif not HistoryStore.can_expire_receipt(storage, row):
            yield "current_or_pending_undo"


def _summary(row):
    return {key: row.journal[key] for key in _SUMMARY_KEYS if key in row.journal}


def _compact_journal(row):
    from shuffify.services.agent_read import _effect

    summary = _summary(row)
    if (row.kind in _CHECKPOINT_KINDS and row.state == "succeeded" and "runtime" in row.journal
            and isinstance(summary.get("result"), dict)
            and _effect(row.state, summary["result"], row.journal, kind=row.kind, targets=row.targets)
            == "target_verified"):
        summary["verified_target_v1"] = _target_digest(row)
    return summary


def _preserve_payload(row):
    return row.request_key is not None or row.scheduled_for is not None


def _action(row):
    """Apply only after excluding holds for the selected policy."""
    if row.kind is None:
        return "delete_legacy"
    if row.journal != _summary(row) or (not _preserve_payload(row) and row.payload):
        return "compact"
    return "already_compacted"


def _page_ids(storage, after_id, limit):
    if not 1 <= limit <= MAX_PAGE or after_id < 0:
        raise ValueError("Invalid cleanup page.")
    return storage.scalars(select(JobExecution.id).where(JobExecution.id > after_id)
                           .order_by(JobExecution.id).limit(limit)).all()


def report_page(bind, *, after_id=0, limit=MAX_PAGE, as_of=None):
    """Aggregate one snapshot of visible holds. Never acquire the writer's row or advisory locks."""
    as_of = as_of or datetime.now(timezone.utc)
    if as_of.utcoffset() is None:
        raise ValueError("An offset is required for --as-of.")
    as_of = as_of.astimezone(timezone.utc)
    cutoff = as_of - timedelta(days=RETENTION_DAYS)
    current = dict.fromkeys(("delete_legacy", "compact", "already_compacted", "protected"), 0)
    reasons = Counter()
    linked = dict.fromkeys(("would_compact", "other_holds", "already_compacted"), 0)
    legacy = text_bytes = stored_bytes = 0
    moves = move_text = move_stored = 0
    postgres = bind.dialect.name == "postgresql"
    # A second checkout on in-memory SQLite can roll back the caller's transaction on close.
    if not postgres and (not isinstance(bind, Connection) or not bind.in_transaction()):
        raise ValueError("Pass the owning session's SQLite connection.")
    # A savepoint provides a consistent SQLite snapshot and releases only our own read scope.
    with Session(bind, autoflush=False, join_transaction_mode="create_savepoint") as storage, storage.begin():
        if postgres:
            storage.connection(execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True})
            sizes = func.octet_length(cast(JobExecution.journal, String)), func.pg_column_size(JobExecution.journal)
        else:
            sizes = func.length(cast(JobExecution.journal, LargeBinary)), None
        ids = _page_ids(storage, after_id, limit)
        links = _links(storage, ids)
        rows = (select(JobExecution, *sizes).options(retention_reader(JobExecution.journal))
                .where(JobExecution.id.in_(ids)).order_by(JobExecution.id))
        for row, length, size in storage.execute(rows.execution_options(yield_per=1)):
            legacy += row.kind is None
            text_bytes += length or 0
            stored_bytes += size or 0
            holds = set(_holds(storage, row, cutoff, report_links=links))
            reasons.update(holds)
            current["protected" if holds else _action(row)] += 1
            if row.id in links[0] and not holds and _action(row) == "compact":
                moves += 1
                move_text += length or 0
                move_stored += size or 0
            if row.kind is not None and "snapshot" in holds:
                if holds != {"snapshot"}:
                    linked["other_holds"] += 1
                elif _action(row) == "compact":
                    linked["would_compact"] += 1
                else:
                    linked["already_compacted"] += 1
    return {
        "as_of": as_of.isoformat(), "cutoff": cutoff.isoformat(),
        "examined": len(ids), "next_after_id": ids[-1] if len(ids) == limit else None,
        "legacy": legacy, "current": current, "protected_by": dict(sorted(reasons.items())),
        "snapshot_linked_durable": linked,
        "snapshot_move_candidates": {
            "count": moves, "journal_text_bytes": move_text, "journal_stored_bytes": move_stored if postgres else None,
        },
        "journal_text_bytes": text_bytes, "journal_stored_bytes": stored_bytes if postgres else None,
        "locks_checked": False, "date_transfer_checked": False,
    }


def cleanup_page(engine, *, after_id=0, limit=MAX_PAGE, now=None):
    """Inspect up to limit consecutive IDs. Resume at next_after_id; restart at zero on a later sweep."""
    now = now or datetime.now(timezone.utc)
    cutoff = (now if now.utcoffset() is not None else now.replace(tzinfo=timezone.utc)) - timedelta(days=RETENTION_DAYS)
    deleted = compacted = 0
    with Session(engine) as storage, storage.begin():
        if engine.dialect.name == "sqlite":
            storage.connection().exec_driver_sql("BEGIN IMMEDIATE")
        ids = _page_ids(storage, after_id, limit)
        eligible = select(JobExecution).options(retention_reader(JobExecution.journal)).where(
            JobExecution.id.in_(ids), JobExecution.completed_at < cutoff,
            JobExecution.lease_owner.is_(None), JobExecution.lease_expires_at.is_(None),
            or_(
                JobExecution.kind.is_(None) & JobExecution.state.is_(None) & JobExecution.status.in_(LEGACY_TERMINAL),
                (JobExecution.kind != "operation_restore") & JobExecution.state.in_(SETTLED),
            ),
        ).order_by(JobExecution.id).with_for_update(skip_locked=True)
        for row in storage.scalars(eligible.execution_options(yield_per=1)):
            if any(_holds(storage, row, cutoff, report_links=None)):
                continue
            action = _action(row)
            if action == "delete_legacy":
                storage.delete(row)
                deleted += 1
            elif action == "compact":
                row.journal = _compact_journal(row)
                # Keep exact-command and intent comparisons on keyed and scheduled admissions.
                if not _preserve_payload(row):
                    row.payload = {}
                compacted += 1
    return {"examined": len(ids), "deleted": deleted, "compacted": compacted,
            "next_after_id": ids[-1] if len(ids) == limit else None}
