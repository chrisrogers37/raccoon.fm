"""Each value list written out beside an enum lists exactly that enum's values.

A CHECK constraint stays literal SQL: a database keeps the constraint it was
created with, so a changed list also takes a migration that replaces the
constraint. ``JobKind`` stays a ``Literal`` for type checkers, and a web union
is read through the schemas generated from ``web/src/api/contracts.ts``.

The copies of the snapshot cap, in the settings request, its CHECK constraint
and the web schemas, are checked against ``MAX_SNAPSHOTS_LIMIT`` the same way,
the raid and drip count CHECK constraints against ``RAID_COUNT_RANGE`` and
``DRIP_COUNT_RANGE``, and the two totals that Settings names against
``storage_limits``.
"""

import json
import re
from pathlib import Path
from typing import get_args

import pytest
import sqlalchemy as sa

from raccoon.enums import BrokenReason, ConnectionStatus, JobType, PendingRaidStatus, ScheduleType, SnapshotType
from raccoon.models.db import db
from raccoon.services.operations.commands.routine_schemas import JobKind
from raccoon.services.playlist_snapshot_service import FALLBACK_SNAPSHOTS_LIMIT
from raccoon.services.storage_limits import MAX_STORED_PLAYLISTS, MAX_WORKSPACE_SNAPSHOTS
from raccoon.services.user_settings_service import MAX_SNAPSHOTS_LIMIT

WEB = Path(__file__).resolve().parents[2] / "web"
SCHEMAS = WEB / "schemas"
# Each CHECK constraint that lists an enum's values, by constraint name.
CHECKS = {
    "ck_schedules_job_type": JobType,
    "ck_schedules_schedule_type": ScheduleType,
    "ck_snapshot_type": SnapshotType,
    "ck_pending_raid_status": PendingRaidStatus,
    "ck_spotify_connections_status": ConnectionStatus,
    "ck_spotify_connections_broken_reason": BrokenReason,
}
# Each web union that lists an enum's values, by its definition name in web/schemas.
UNIONS = {"JobType": JobType}


def check_texts():
    return {
        constraint.name: str(constraint.sqltext)
        for table in db.metadata.tables.values()
        for constraint in table.constraints
        if isinstance(constraint, sa.CheckConstraint)
    }


@pytest.mark.parametrize(("name", "enum"), CHECKS.items())
def test_check_constraint_lists_its_enum(name, enum):
    values = re.findall(r"'([^']*)'", check_texts()[name])
    assert set(values) == set(enum), f"Change {name}'s text and add a migration that replaces the constraint"


def test_job_kind_lists_job_type():
    assert set(get_args(JobKind)) == set(JobType)


@pytest.mark.parametrize(("name", "enum"), UNIONS.items())
def test_web_union_lists_its_enum(name, enum):
    copies = {}
    for path in sorted(SCHEMAS.glob("*.schema.json")):
        definition = json.loads(path.read_text()).get("definitions", {}).get(name)
        if definition is not None:
            copies[path.name] = set(definition["enum"])
    assert copies, f"No schema under web/schemas defines {name}"
    for path, values in copies.items():
        assert values == set(enum), path


def test_each_copy_of_the_snapshot_cap_is_the_cap():
    # Imported here: importing raccoon.schemas ahead of raccoon.services meets an import cycle.
    from raccoon.schemas.settings_requests import UserSettingsUpdateRequest

    field = UserSettingsUpdateRequest.model_fields["max_snapshots_per_playlist"]
    assert [rule.le for rule in field.metadata if hasattr(rule, "le")] == [MAX_SNAPSHOTS_LIMIT]
    check = next(
        str(constraint.sqltext)
        for constraint in db.metadata.tables["workspace_settings"].constraints
        if constraint.name == "ck_workspace_settings_max_snapshots"
    )
    assert re.findall(r"<=\s*(\d+)", check) == [str(MAX_SNAPSHOTS_LIMIT)], (
        "Change ck_workspace_settings_max_snapshots's text and add a migration that replaces the constraint"
    )
    maxima = {}
    for path in sorted(SCHEMAS.glob("*.schema.json")):
        definition = json.loads(path.read_text()).get("definitions", {}).get("SnapshotLimit")
        if definition is not None:
            maxima[path.name] = definition["maximum"]
    assert maxima, "No schema under web/schemas defines SnapshotLimit"
    for path, maximum in maxima.items():
        assert maximum == MAX_SNAPSHOTS_LIMIT, path
    assert FALLBACK_SNAPSHOTS_LIMIT >= MAX_SNAPSHOTS_LIMIT, (
        "Keep the fallback at or above the cap: snapshots are pruned to it when a user's limit can't be read"
    )


def test_settings_names_the_totals_that_the_server_enforces():
    source = (WEB / "src" / "pages" / "settings" / "model.ts").read_text()
    assert dict(re.findall(r"^const (maxStored\w+) = (\d+);$", source, re.MULTILINE)) == {
        "maxStoredSnapshots": str(MAX_WORKSPACE_SNAPSHOTS), "maxStoredPlaylists": str(MAX_STORED_PLAYLISTS),
    }


def test_each_count_check_is_its_range():
    # Imported here for the same reason as the settings request.
    from raccoon.schemas.playlist_setup_requests import DRIP_COUNT_RANGE, RAID_COUNT_RANGE

    texts = check_texts()
    for name, column, (low, high) in (
        ("ck_upstream_raid_count_range", "raid_count", RAID_COUNT_RANGE),
        ("ck_raid_link_drip_count", "drip_count", DRIP_COUNT_RANGE),
    ):
        assert texts[name] == f"{column} >= {low} AND {column} <= {high}", (
            f"Change {name}'s text and add a migration that replaces the constraint"
        )
