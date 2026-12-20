"""Exercise the actual starter read statements against the Forge PostgreSQL distribution."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session

from raccoon.services.routine_starter_proof_queries import _starter_executions_statement, select_starter_executions
from raccoon.services.routine_starter_report import (
    _cohort_page_statement,
    _fresh_membership,
    _membership_statement,
    _scan_cohorts,
)
from tests.services.operations.test_repository import postgres_repository as postgres_repository

ELIGIBLE = datetime(2026, 2, 28, 23, 59, 59, 999999, tzinfo=timezone.utc)
AS_OF = ELIGIBLE + timedelta(days=14)


def _seed(connection):
    connection.exec_driver_sql(
        "INSERT INTO users (id, google_sub, is_active, login_count, created_at, updated_at) "
        "SELECT i, 'fixture-' || i, true, 0, now(), now() FROM generate_series(1, 10001) AS i"
    )
    connection.exec_driver_sql(
        "INSERT INTO workspaces (id, user_id, name, created_at, updated_at) "
        "SELECT id, id, 'Fixture workspace', now(), now() FROM users"
    )
    connection.exec_driver_sql(
        "INSERT INTO spotify_connections (workspace_id, status, status_changed_at, created_at, updated_at) "
        "SELECT id, 'ok', now(), now(), now() FROM workspaces"
    )
    connection.exec_driver_sql(
        "INSERT INTO routine_starter_visits (id, workspace_id, surface, eligible_at, "
        "credential_generation, control_generation) "
        "SELECT id, id, 'library', %s, 0, 0 FROM workspaces WHERE id <= 10000",
        (ELIGIBLE,),
    )
    connection.exec_driver_sql(
        "INSERT INTO job_executions (workspace_id, status, started_at, completed_at) "
        "SELECT mod(i, 10000) + 2, 'success', %s, %s FROM generate_series(1, 100000) AS i",
        (ELIGIBLE, ELIGIBLE),
    )
    connection.exec_driver_sql(
        "INSERT INTO job_executions (workspace_id, status, started_at, completed_at, scheduled_for, "
        "starter_incarnation, starter_outcome_version, starter_outcome) "
        "SELECT 1, 'success', %s, %s, %s, 'starter-' || mod(i, 18), 1, 'unchanged' "
        "FROM generate_series(1, 19999) AS i",
        (ELIGIBLE, ELIGIBLE, ELIGIBLE),
    )
    # Histories deliberately have no live schedule and are already compacted.
    connection.exec_driver_sql(
        "INSERT INTO job_executions (workspace_id, status, started_at, completed_at, scheduled_for, "
        "starter_incarnation, starter_outcome_version, starter_outcome, starter_changed_positions, journal) "
        "SELECT id, 'success', %s, %s + CASE WHEN id = 999 THEN interval '336 hours' - interval '1 microsecond' "
        "ELSE interval '1 hour' END, %s, 'starter-0', 1, 'verified', 3, '{}'::json "
        "FROM workspaces WHERE id <= 999",
        (ELIGIBLE, ELIGIBLE, ELIGIBLE),
    )
    connection.exec_driver_sql(
        "INSERT INTO job_executions (workspace_id, status, started_at, completed_at, scheduled_for, "
        "starter_incarnation, starter_outcome_version, starter_outcome, starter_changed_positions, journal) "
        "VALUES (1, 'success', %s, %s + interval '1 hour', %s, 'starter-0', 1, 'verified', 3, '{}'::json), "
        "(2, 'success', %s, %s - interval '1 microsecond', %s, 'earlier', 1, 'verified', 3, '{}'::json), "
        "(1000, 'success', %s, %s, %s, 'starter-0', 1, 'verified', 3, '{}'::json), "
        "(1, 'skipped', %s + interval '2 hours', %s + interval '2 hours', NULL, 'starter-0', 1, 'skipped', NULL, NULL)",
        (ELIGIBLE, ELIGIBLE, ELIGIBLE, ELIGIBLE, ELIGIBLE, ELIGIBLE, ELIGIBLE, AS_OF, ELIGIBLE, ELIGIBLE, ELIGIBLE),
    )
    for table in ("users", "workspaces", "spotify_connections", "routine_starter_visits", "job_executions"):
        connection.exec_driver_sql(f"ANALYZE {table}")


def _explain(connection, label, statement):
    sql = statement.compile(dialect=connection.dialect, compile_kwargs={"render_postcompile": True})
    plan, = connection.exec_driver_sql(
        "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + str(sql), sql.params,
    ).scalar_one()
    print(json.dumps({"sample": label, **plan}))
    return plan["Plan"]


def _walk(node):
    yield node
    for child in node.get("Plans", ()):
        yield from _walk(child)


def _check_ordered_probe(plan, index, *, loops, exact_incarnation=False):
    probe, = [
        (node, child) for node in _walk(plan) if node["Node Type"] == "Limit"
        for child in node.get("Plans", ()) if child.get("Index Name") == index
    ]
    limit, scan = probe
    assert limit["Actual Loops"] == scan["Actual Loops"] == loops
    assert limit["Actual Rows"] <= 1 and scan["Actual Rows"] <= 1
    assert scan.get("Rows Removed by Filter", 0) == 0
    assert "Filter" not in scan
    assert "workspace_id" in scan["Index Cond"]
    if exact_incarnation:
        assert "starter_incarnation" in scan["Index Cond"]
    for node in _walk(plan):
        if node.get("Relation Name") == "job_executions":
            assert node["Node Type"] in {"Index Scan", "Index Only Scan"}
            assert "Index Cond" in node


def _check_card_batch(connection, label, keys):
    card = _explain(connection, label, _starter_executions_statement(1, keys))
    assert card["Actual Rows"] == len(keys)
    _check_ordered_probe(card, "ix_job_executions_starter_first", loops=len(keys), exact_incarnation=True)
    _check_ordered_probe(card, "ix_job_executions_starter_latest", loops=len(keys), exact_incarnation=True)


@pytest.mark.integration
def test_forge_starter_proof_index_plans(postgres_repository):
    with postgres_repository.engine.begin() as connection:
        schema = connection.get_execution_options()["schema_translate_map"][None]
        quoted = connection.dialect.identifier_preparer.quote(schema)
        connection.exec_driver_sql(f"SET LOCAL search_path TO {quoted}")
        connection.exec_driver_sql("SET LOCAL TIME ZONE 'America/New_York'")
        _seed(connection)
        assert connection.exec_driver_sql(
            "SELECT count(*) FILTER (WHERE workspace_id <> 1), count(*) FILTER (WHERE workspace_id = 1) "
            "FROM job_executions"
        ).one() == (101000, 20002)

        with Session(connection) as storage:
            keys = (*tuple(f"starter-{index}" for index in range(9)), "starter-19")
            matches = select_starter_executions(storage, 1, keys)
            first, latest = matches["starter-0"]
            assert first.id == 120000 and first.schedule_id is None and first.journal == {}
            assert latest.starter_outcome == "skipped" and latest.scheduled_for is None
            assert matches["starter-19"] == (None, None)
            assert all(first is None for first, _ in list(matches.values())[1:])

        report, expected_membership = _scan_cohorts(connection, as_of=AS_OF)
        assert _fresh_membership(connection, AS_OF) == expected_membership
        assert report["eligible_workspaces"] == 10000
        assert report["verified_workspaces"] == 999
        assert report["mean_elapsed_seconds"] == pytest.approx((998 * 3600 + 1209600 - 0.000001) / 999)

        _check_card_batch(connection, "10 card keys with sparse verified history", keys)
        # These earlier qualifying rows force a workspace-only index to walk
        # unrelated incarnations before a hit and exhaust them on a miss.
        connection.exec_driver_sql(
            "INSERT INTO job_executions (workspace_id, status, started_at, completed_at, scheduled_for, "
            "starter_incarnation, starter_outcome_version, starter_outcome, starter_changed_positions) "
            "SELECT 1, 'success', %s - interval '1 day', %s - interval '1 day', %s - interval '1 day', "
            "'other-starter-' || mod(i, 32), 1, 'verified', 3 FROM generate_series(1, 25000) AS i",
            (ELIGIBLE, ELIGIBLE, ELIGIBLE),
        )
        connection.exec_driver_sql("ANALYZE job_executions")
        _check_card_batch(connection, "10 card keys with 25000 earlier verified runs on other incarnations", keys)
        _check_card_batch(connection, "single missing incarnation in the busy workspace", ("starter-19",))

        for after in (None, (ELIGIBLE, 9500)):
            page = _explain(connection, "first cohort page" if after is None else "all-miss last cohort page",
                            _cohort_page_statement("postgresql", AS_OF, after=after, limit=500))
            assert page["Actual Rows"] == 500
            _check_ordered_probe(page, "ix_job_executions_starter_cohort", loops=500)
            visit_scan, = [
                node for node in _walk(page) if node.get("Index Name") == "ix_routine_starter_visits_eligible"
            ]
            assert (visit_scan["Actual Loops"], visit_scan["Actual Rows"]) == (1, 500)
        connection.exec_driver_sql(
            "INSERT INTO workspace_controls (workspace_id, state, generation, changed_at) "
            "VALUES (1, 'withdrawn', 1, now())"
        )
        page = _explain(connection, "first page before the withdrawn workspace is scrubbed",
                        _cohort_page_statement("postgresql", AS_OF, after=None, limit=500))
        _check_ordered_probe(page, "ix_job_executions_starter_cohort", loops=499)

        validation = _explain(connection, "final scalar membership", _membership_statement("postgresql", AS_OF))
        assert validation["Node Type"] == "Aggregate" and validation["Actual Rows"] == 1
        assert all(
            node.get("Relation Name") != "job_executions" and node["Node Type"] not in {"Sort", "Incremental Sort"}
            for node in _walk(validation)
        )
        assert _fresh_membership(connection, AS_OF)[0] == 9999
        connection.exec_driver_sql(
            "INSERT INTO routine_starter_visits (id, workspace_id, surface, eligible_at, "
            "credential_generation, control_generation) VALUES (10001, 10001, 'library', %s, 0, 0)",
            (ELIGIBLE,),
        )
        count, fingerprint = _fresh_membership(connection, AS_OF)
        assert count == expected_membership[0]
        assert fingerprint != expected_membership[1]
