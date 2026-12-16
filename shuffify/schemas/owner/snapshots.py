"""Metadata for stored playlist snapshots. Track identities never cross this boundary."""

from typing import Annotated

from pydantic import ConfigDict, Field, model_validator

from shuffify.enums import SnapshotType
from shuffify.schemas.owner.routines import Cursor, Limit, PublicModel, Ref, Revision


class SnapshotList(PublicModel):
    playlist_ref: Cursor
    limit: Limit = 20
    cursor: Cursor = None


class SnapshotGet(PublicModel):
    snapshot_ref: Cursor


class SnapshotDelete(SnapshotGet):
    expected_revision: Revision


class SnapshotRestore(SnapshotGet):
    expected_revision: Revision


class SnapshotCreate(PublicModel):
    playlist_ref: Cursor
    draft_ref: Ref = None
    expected_revision: Revision = None
    description: Annotated[str, Field(max_length=500)] = None
    model_config = ConfigDict(json_schema_extra={"dependentRequired": {"draft_ref": ["expected_revision"]}})

    @model_validator(mode="after")
    def version_draft(self):
        if self.draft_ref is not None and self.expected_revision is None:
            raise ValueError("Select the exact draft revision.")
        return self


class SnapshotView(PublicModel):
    snapshot_ref: Cursor
    revision: Revision
    created_at: str
    snapshot_type: SnapshotType
    track_count: int
    linked_to_run: bool


class SnapshotPage(PublicModel):
    items: list[SnapshotView]
    next_cursor: Cursor | None
