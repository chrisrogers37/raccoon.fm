"""
Flask CLI commands for operational tasks.

Registered by create_app; run via `flask <command>` with the app's
context (config, database) already loaded.
"""

import json
import os
import re

import click
from flask import Flask

# Set on the api only while a new database is being built, to that database's
# Neon endpoint id; scripts/pre-deploy.sh runs create-schema only while it is set.
PREDEPLOY_CREATE_SCHEMA_VAR = "RACCOON_PREDEPLOY_CREATE_SCHEMA"
_PREVIOUS_PREDEPLOY_CREATE_SCHEMA_VAR = "SHUFFIFY_PREDEPLOY_CREATE_SCHEMA"
_NEON_ENDPOINT_ID = re.compile(r"ep-[a-z0-9]+(?:-[a-z0-9]+)*")


def _endpoint_refusal(expected, endpoint):
    """Why create-schema must not build, or None when ``expected`` names the database's endpoint.

    A value that isn't an endpoint id is never echoed: it could be a pasted URL.
    """
    where = f"the database is on Neon endpoint {endpoint}" if endpoint else "the database isn't on Neon"
    if not _NEON_ENDPOINT_ID.fullmatch(expected):
        return f"{PREDEPLOY_CREATE_SCHEMA_VAR} isn't a Neon endpoint id, and {where}"
    if expected != endpoint:
        return f"{PREDEPLOY_CREATE_SCHEMA_VAR} names Neon endpoint {expected}, but {where}"
    return None


def _table_names(connection):
    """Every table in the database, named ``schema.table`` outside the default schema.

    On PostgreSQL that is every schema but the system ones (the inspector
    already leaves out the ``pg_`` schemas); elsewhere, the default schema.
    """
    from sqlalchemy import inspect

    inspector = inspect(connection)
    if connection.dialect.name != "postgresql":
        return sorted(inspector.get_table_names())
    default = inspector.default_schema_name
    return sorted(
        table if schema == default else f"{schema}.{table}"
        for schema in inspector.get_schema_names()
        if schema != "information_schema"
        for table in inspector.get_table_names(schema=schema)
    )


_workspace_option = click.option("--workspace", "workspace_id", type=click.IntRange(min=1), required=True)


def _require_workspace(workspace_id):
    from raccoon.models.db import Workspace, db

    workspace = db.session.get(Workspace, workspace_id)
    if workspace is None:
        raise click.ClickException("Workspace unavailable.")
    return workspace


def register_cli(app: Flask) -> None:
    """Attach operational CLI commands to the app."""

    from raccoon.waitlist_cli import register_waitlist_cli

    register_waitlist_cli(app)

    @app.cli.command("audit-activity")
    @_workspace_option
    @click.option("--page-size", type=click.IntRange(1, 100), default=100, show_default=True)
    def audit_activity(workspace_id, page_size):
        """Dry-run source reconciliation and show owner email outcomes without personal content."""
        from raccoon.models.db import db
        from raccoon.services.activity_audit import activity_audit

        _require_workspace(workspace_id)
        click.echo(json.dumps(activity_audit(db.session, workspace_id, page_size=page_size)))

    @app.cli.command("pause-activity-email")
    @_workspace_option
    @click.option("--cancel-backlog", is_flag=True, help="Cancel unsubmitted work after stopping owner mail.")
    def pause_activity_email(workspace_id, cancel_backlog):
        """Inspect the queue or cancel unsubmitted mail for a paused workspace."""
        from raccoon.models.activity_email import ActivityEmailPreference as Preference
        from raccoon.models.activity_email import activity_email_available
        from raccoon.models.db import db
        from raccoon.services.account_closure import lock_account
        from raccoon.services.activity_audit import activity_audit, cancel_activity_backlog

        workspace = _require_workspace(workspace_id)
        if not cancel_backlog:
            click.echo(json.dumps(activity_audit(db.session, workspace_id)))
            return
        lock_account(db.session, workspace.user_id)
        enrolled = db.select(Preference.workspace_id).where(Preference.workspace_id == workspace_id, Preference.enabled)
        if activity_email_available(app.config) and db.session.scalar(enrolled.limit(1)) is not None:
            raise click.ClickException("Turn off this workspace's Activity email preferences before canceling backlog.")
        result = cancel_activity_backlog(db.session, workspace_id)
        db.session.commit()
        click.echo(json.dumps(result))

    @app.cli.command("inspect-activity-delivery")
    @_workspace_option
    @click.option("--delivery", "delivery_id", type=click.IntRange(min=1), required=True)
    def inspect_activity_delivery(workspace_id, delivery_id):
        """Read an intent's submission key and receipt for provider-side reconciliation."""
        from sqlalchemy import select

        from raccoon.models.activity_email import ActivityEmailDelivery as Delivery
        from raccoon.models.db import db

        row = db.session.scalar(select(Delivery).where(
            Delivery.workspace_id == workspace_id, Delivery.id == delivery_id))
        if row is None:
            raise click.ClickException("Delivery unavailable.")
        click.echo(json.dumps({"event": row.event_id, "type": row.activity_type, "state": row.state,
                               "attempts": row.attempts, "key": row.delivery_key, "provider": row.provider,
                               "receipt": row.provider_receipt,
                               "submitted_at": row.submitted_at.isoformat() if row.submitted_at else None,
                               "accepted_at": row.accepted_at.isoformat() if row.accepted_at else None}))

    @app.cli.command("reconcile-activity-delivery")
    @_workspace_option
    @click.option("--delivery", "delivery_id", type=click.IntRange(min=1), required=True)
    @click.option("--submission-key", required=True)
    @click.option("--provider", type=click.Choice(["smtp", "resend"]), required=True)
    @click.option("--outcome", type=click.Choice(["accepted", "refused"]), required=True)
    @click.option("--receipt", required=True, help="Confirmed provider receipt or relay log reference.")
    def reconcile_owner_delivery(workspace_id, delivery_id, submission_key, provider, outcome, receipt):
        """Record an externally verified outcome for one unknown submission without sending mail."""
        from datetime import datetime, timezone

        from sqlalchemy import update

        from raccoon.models.activity_email import ActivityEmailDelivery as Delivery
        from raccoon.models.db import db

        if not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", receipt):
            raise click.ClickException("Supply a provider receipt or relay log identifier.")
        changed = db.session.execute(update(Delivery).where(
            Delivery.id == delivery_id, Delivery.workspace_id == workspace_id,
            Delivery.delivery_key == submission_key, Delivery.state == "unknown",
        ).values(state=outcome, provider=provider, provider_receipt=receipt,
                 accepted_at=datetime.now(timezone.utc) if outcome == "accepted" else None))
        if changed.rowcount != 1:
            raise click.ClickException("No matching unknown submission.")
        db.session.commit()
        click.echo(json.dumps({"state": outcome, "attempts_dispatched": 0}))

    @app.cli.command("export-activity")
    @_workspace_option
    def export_owner_activity(workspace_id):
        """Stream Activity and email records for an authenticated owner's access request."""
        from raccoon.models.db import db
        from raccoon.services.activity_audit import export_activity

        workspace = _require_workspace(workspace_id)
        for item in export_activity(db.session, workspace):
            click.echo(json.dumps(item))

    @app.cli.command("backfill-activity")
    @_workspace_option
    @click.option("--page-size", type=click.IntRange(1, 100), default=100, show_default=True)
    def backfill_activity(workspace_id, page_size):
        """Index an owner's existing Activity sources in bounded, replayable transactions."""
        from raccoon.models.db import db
        from raccoon.services.activity_feed import backfill_page, backfill_watermarks

        _require_workspace(workspace_id)
        bounds = backfill_watermarks(db.session, workspace_id)
        db.session.commit()
        for source_kind, watermark in bounds.items():
            after = 0
            examined = inserted = 0
            while after is not None and after < watermark:
                page = backfill_page(
                    db.session, workspace_id, source_kind, after=after, watermark=watermark, limit=page_size,
                )
                db.session.commit()
                examined += page["examined"]
                inserted += page["inserted"]
                after = page["next_after"]
            click.echo(json.dumps({"source": source_kind, "watermark": watermark,
                                   "examined": examined, "inserted": inserted}))

    @app.cli.command("drain-incident-alerts")
    @click.option("--limit", type=click.IntRange(1, 100), default=25, show_default=True)
    def drain_incident_alerts(limit) -> None:
        """Deliver pending operator alerts using the configured email adapter."""
        from sqlalchemy.exc import SQLAlchemyError

        from raccoon.services.email_delivery import EmailTransportError
        from raccoon.services.incident_email import drain_incident_alerts

        try:
            counts = drain_incident_alerts(limit)
        except EmailTransportError:
            raise click.ClickException("Incident email transport configuration is unusable") from None
        except SQLAlchemyError:
            raise click.ClickException("Incident alert database operation failed") from None
        click.echo(json.dumps(counts))

    @app.cli.command("report-starter-cohort")
    @click.option("--as-of", type=click.DateTime(formats=["%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"]))
    def report_starter_cohort(as_of):
        """Print aggregate starter activation for matured 14-day cohorts."""
        from sqlalchemy.exc import SQLAlchemyError

        from raccoon.models.db import db
        from raccoon.services.routine_starter_report import StarterCohortChanged, starter_cohort_report

        try:
            result = starter_cohort_report(db.engine, as_of=as_of)
        except StarterCohortChanged as error:
            raise click.ClickException(str(error)) from None
        except SQLAlchemyError:
            raise click.ClickException("Starter cohort database read failed") from None
        click.echo(json.dumps(result))

    @app.cli.command("create-schema")
    def create_schema() -> None:
        """Build a new database from the models and stamp it at head.

        Run ahead of `flask db upgrade` wherever the database may be new. A
        database that already has a revision is left as it is, for the
        upgrade to bring forward. One that has any table but no revision is
        refused, naming the tables: this command did not build it. An empty
        version table on its own doesn't count, since a refused upgrade can
        leave one behind. The tables and the stamp are written in one
        transaction.

        While RACCOON_PREDEPLOY_CREATE_SCHEMA is set, it must be the Neon
        endpoint id of the database's host; any other value, or a host that
        isn't Neon's, is refused before the database is read. The output
        names the stamped revision and the endpoint, never the URL.
        """
        from alembic.runtime.migration import MigrationContext
        from alembic.script import ScriptDirectory
        from flask import current_app

        from raccoon.models.db import db
        from raccoon.services.operations.wake import neon_endpoint_id

        endpoint = neon_endpoint_id(db.engine.url)
        expected = os.getenv(PREDEPLOY_CREATE_SCHEMA_VAR, os.getenv(_PREVIOUS_PREDEPLOY_CREATE_SCHEMA_VAR))
        refusal = _endpoint_refusal(expected, endpoint) if expected else None
        if refusal:
            raise click.ClickException(f"{refusal}; refusing to build.")
        config = current_app.extensions["migrate"].migrate.get_config()
        script = ScriptDirectory.from_config(config)
        head = script.get_current_head()
        with db.engine.begin() as connection:
            context = MigrationContext.configure(connection)
            revision = context.get_current_revision()
            if revision is not None:
                click.echo(
                    f"Database already at revision {revision}; nothing to build."
                )
                return
            existing = [name for name in _table_names(connection) if name != context.version_table]
            if existing:
                raise click.ClickException(
                    "the database has tables but no revision ("
                    + ", ".join(existing)
                    + "); refusing to stamp a schema this command did not build."
                )
            db.metadata.create_all(connection)
            context.stamp(script, head)
        on = f" on Neon endpoint {endpoint}." if endpoint else "; the database isn't on Neon."
        click.echo(f"Built the schema from the models and stamped it at head ({head}){on}")

    from raccoon.services.operations.retention import MAX_PAGE, cleanup_page, report_page

    @app.cli.command("prune-executions")
    @click.option("--after-id", type=click.IntRange(min=0, max=2**63 - 1), default=0, show_default=True)
    @click.option("--limit", type=click.IntRange(1, MAX_PAGE), default=MAX_PAGE, show_default=True)
    @click.option("--report", is_flag=True, help="Only count actions and overlapping holds. No data is changed.")
    @click.option("--as-of", type=click.DateTime(formats=["%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"]),
                  help="Reuse the report's UTC age reference across pages. Requires --report.")
    def prune_executions(after_id, limit, report, as_of):
        """Clean one page of expired execution history or estimate its eligibility without taking write locks."""
        from sqlalchemy.exc import SQLAlchemyError

        from raccoon.models.db import db

        if as_of is not None and not report:
            raise click.UsageError("--as-of requires --report.")
        if report:
            try:
                bind = db.session.connection() if db.engine.dialect.name == "sqlite" else db.engine
                page = report_page(bind, after_id=after_id, limit=limit, as_of=as_of)
            except OverflowError:
                raise click.UsageError("--as-of must support the full retention window in UTC.") from None
            except SQLAlchemyError:
                raise click.ClickException("Execution retention report failed.") from None
        else:
            page = cleanup_page(db.engine, after_id=after_id, limit=limit)
        click.echo(json.dumps(page))

    from raccoon.services import account_closure

    @app.cli.command("maintain-accounts")
    @click.option("--after-id", type=click.IntRange(min=0), default=0, show_default=True)
    @click.option("--limit", type=click.IntRange(1, account_closure.MAX_PAGE), default=account_closure.MAX_PAGE)
    @click.option("--grant-after-id", type=click.IntRange(min=0), default=0, show_default=True)
    def maintain_accounts(after_id, grant_after_id, limit):
        """Settle local closures and erase accounts at their UTC deadline."""
        from raccoon.models.db import db

        click.echo(json.dumps(account_closure.maintain_page(
            db.session, after_id=after_id, grant_after_id=grant_after_id, limit=limit,
        )))
