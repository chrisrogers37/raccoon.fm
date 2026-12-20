"""Aggregate retained starter visits and their first qualifying scheduled completion."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256

from sqlalchemy import Text, and_, case, cast, func, literal_column, select, tuple_
from sqlalchemy.dialects.postgresql import BIT

from raccoon.enums import ConnectionStatus
from raccoon.models.db import (
    STARTER_VERIFIED_EXECUTION,
    JobExecution,
    RoutineStarterVisit,
    SpotifyConnection,
    User,
    Workspace,
)
from raccoon.models.workspace_control import WorkspaceControl

WINDOW_DAYS = 14
MAX_COHORT_PAGE = 500


class StarterCohortChanged(RuntimeError):
    """The report could not validate a stable set of retained visits."""


class _MembershipFingerprint:
    """Count distinct visit rows and combine their SHA-256 hashes without sorting."""

    def __init__(self):
        self.count = 0
        self.bits = 0

    def step(self, visit_id, eligible_at, workspace_id, control_generation, user_id, connection_id):
        if isinstance(eligible_at, str):
            # The connection-local SQLite aggregate receives raw UTC timestamps.
            eligible_at = datetime.fromisoformat(eligible_at)
        timestamp = eligible_at.replace(tzinfo=None).isoformat(timespec="microseconds")
        identity = f"{visit_id}|{timestamp}|{workspace_id}|{control_generation}|{user_id}|{connection_id}"
        self.count += 1
        self.bits ^= int.from_bytes(sha256(identity.encode("ascii")).digest(), "big")

    def finalize(self):
        return format(self.bits, "0256b") if self.count else None

    def signature(self):
        return self.count, self.finalize()


def _cohort_authority(cohort):
    retained = and_(
        User.is_active.is_(True),
        SpotifyConnection.status.in_((ConnectionStatus.OK, ConnectionStatus.BROKEN)),
        # Credential replacement can preserve consent. Withdrawal advances the
        # workspace generation before erasure starts; no retired cohort qualifies.
        cohort.c.control_generation == SpotifyConnection.control_generation,
        cohort.c.control_generation == func.coalesce(WorkspaceControl.generation, 0),
        (WorkspaceControl.state.is_(None) | WorkspaceControl.state.in_(("active", "paused"))),
    )
    return select(
        cohort.c.id, cohort.c.eligible_at, cohort.c.workspace_id, cohort.c.control_generation,
        User.id.label("user_id"), SpotifyConnection.id.label("connection_id"), retained.label("retained"),
    ).select_from(cohort).outerjoin(
        Workspace, Workspace.id == cohort.c.workspace_id,
    ).outerjoin(User, User.id == Workspace.user_id).outerjoin(
        SpotifyConnection, SpotifyConnection.workspace_id == cohort.c.workspace_id,
    ).outerjoin(WorkspaceControl, WorkspaceControl.workspace_id == cohort.c.workspace_id)


def _cohort_page_statement(dialect, as_of, *, after, limit):
    visit = RoutineStarterVisit
    page = select(visit.id, visit.eligible_at, visit.workspace_id, visit.control_generation).where(
        visit.eligible_at <= as_of - timedelta(days=WINDOW_DAYS),
    )
    if after is not None:
        page = page.where(tuple_(visit.eligible_at, visit.id) > after)
    page = page.order_by(visit.eligible_at, visit.id).limit(limit).subquery("cohort_page")
    eligible_at = page.c.eligible_at
    statement = _cohort_authority(page).order_by(eligible_at, page.c.id)
    if dialect == "sqlite":
        # Advance the UTC date and keep the complete stored time, including microseconds.
        deadline = func.date(func.substr(eligible_at, 1, 10), f"+{WINDOW_DAYS} days").concat(
            func.substr(eligible_at, 11),
        )
    else:
        # Absolute hours keep the window in UTC even under a non-UTC PostgreSQL session.
        deadline = eligible_at + literal_column(f"INTERVAL '{WINDOW_DAYS * 24} hours'")
    completed = select(JobExecution.completed_at).where(
        JobExecution.workspace_id == page.c.workspace_id,
        STARTER_VERIFIED_EXECUTION,
        JobExecution.completed_at >= eligible_at,
        JobExecution.completed_at < deadline,
    ).order_by(JobExecution.completed_at, JobExecution.id).limit(1).correlate(page).scalar_subquery()
    # Keep a cursor even for a fully withdrawn page. CASE prevents a proof
    # lookup for those rows, including while their executions still exist.
    retained = statement.selected_columns.retained
    return statement.add_columns(case((retained, completed)).label("completed_at"))


def _membership_statement(dialect, as_of):
    visit = RoutineStarterVisit.__table__
    cohort = _cohort_authority(visit).where(
        visit.c.eligible_at <= as_of - timedelta(days=WINDOW_DAYS),
    ).subquery("cohort_authority")
    row = cohort.c
    if dialect == "postgresql":
        # Match the paged UTC timestamp and numeric identifiers without using
        # the server's display timezone or requiring a database extension.
        timestamp = func.to_char(func.timezone("UTC", row.eligible_at), 'YYYY-MM-DD"T"HH24:MI:SS.US')
        identity = func.concat_ws("|", row.id, timestamp, row.workspace_id, row.control_generation,
                                  row.user_id, row.connection_id)
        digest = func.encode(func.sha256(func.convert_to(identity, "UTF8")), "hex")
        fingerprint = cast(func.bit_xor(cast(func.concat("x", digest), BIT(256))), Text)
    else:
        fingerprint = func.starter_membership_fingerprint(
            row.id, row.eligible_at, row.workspace_id, row.control_generation, row.user_id, row.connection_id,
        )
    return select(func.count(), fingerprint).select_from(cohort).where(row.retained)


def _fresh_membership(connection, as_of):
    dialect = connection.dialect.name
    statement = _membership_statement(dialect, as_of)
    if dialect == "postgresql":
        return tuple(connection.execute(statement).one())

    driver = connection.connection.driver_connection
    driver.create_aggregate("starter_membership_fingerprint", 6, _MembershipFingerprint)
    try:
        return tuple(connection.execute(statement).one())
    finally:
        driver.create_aggregate("starter_membership_fingerprint", 6, None)


@contextmanager
def _report_snapshot(engine):
    with engine.connect() as connection:
        if connection.dialect.name == "postgresql":
            connection.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
        elif connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
            # SQLite's legacy transaction mode does not begin a transaction on SELECT.
            connection.exec_driver_sql("BEGIN")
        yield connection


def starter_cohort_report(engine, *, as_of=None, page_size=MAX_COHORT_PAGE):
    """Return snapshot aggregates after checking membership in a fresh snapshot."""
    if not 1 <= page_size <= MAX_COHORT_PAGE:
        raise ValueError("The starter report page size must be between 1 and 500")
    as_of = as_of if as_of is not None else datetime.now(timezone.utc)
    if as_of.utcoffset() is None:
        raise ValueError("The starter report as-of timestamp must include a timezone")
    as_of = as_of.astimezone(timezone.utc)
    for _ in range(2):
        with _report_snapshot(engine) as connection:
            report, expected_membership = _scan_cohorts(connection, as_of=as_of, page_size=page_size)

        # The final aggregate runs as the first and only read in a new snapshot.
        # Its snapshot is the publication boundary.
        with _report_snapshot(engine) as connection:
            if _fresh_membership(connection, as_of) == expected_membership:
                return report
    raise StarterCohortChanged("Starter cohort membership changed while the report was running.")


def _scan_cohorts(connection, *, as_of, page_size=MAX_COHORT_PAGE):
    dialect = connection.dialect.name
    membership = _MembershipFingerprint()
    verified = 0
    elapsed = timedelta()
    after = None
    while True:
        rows = connection.execute(_cohort_page_statement(dialect, as_of, after=after, limit=page_size)).all()
        for row in rows:
            if not row.retained:
                continue
            membership.step(
                row.id, row.eligible_at, row.workspace_id, row.control_generation, row.user_id, row.connection_id,
            )
            if row.completed_at is not None:
                verified += 1
                elapsed += row.completed_at - row.eligible_at
        if len(rows) < page_size:
            break
        after = rows[-1].eligible_at, rows[-1].id
    return {
        "as_of": as_of.isoformat(),
        "window_days": WINDOW_DAYS,
        "eligible_workspaces": membership.count,
        "verified_workspaces": verified,
        "mean_elapsed_seconds": elapsed.total_seconds() / verified if verified else None,
    }, membership.signature()
