"""Historical import is available through the operational CLI without enrolling an owner in email."""

import json

from sqlalchemy import delete, select

from raccoon.models.activity_feed import WorkspaceFeedEvent
from raccoon.models.db import ActivityLog, db
from tests.workspaces import make_workspace


def test_backfill_imports_one_workspace_to_a_fixed_watermark_and_can_repeat(db_app):
    with db_app.app_context():
        owner = make_workspace("import-owner")
        other = make_workspace("unselected")
        for workspace in [owner, other, owner]:
            db.session.add(ActivityLog(workspace_id=workspace.id, activity_type="shuffle", description="Saved"))
        db.session.flush()
        db.session.execute(delete(WorkspaceFeedEvent))
        db.session.commit()
        args = ["backfill-activity", "--workspace", str(owner.id), "--page-size", "1"]
        runner = db_app.test_cli_runner()
        result = runner.invoke(args=args)
        assert result.exit_code == 0, result.output
        records = [json.loads(line) for line in result.output.splitlines()]
        activity = next(row for row in records if row["source"] == "activity")
        assert (activity["examined"], activity["inserted"]) == (2, 2)
        rows = db.session.scalars(select(WorkspaceFeedEvent)).all()
        assert len(rows) == 2 and all(row.workspace_id == owner.id and row.historical for row in rows)
        result = runner.invoke(args=args)
        assert result.exit_code == 0
        assert all(json.loads(line)["inserted"] == 0 for line in result.output.splitlines())
