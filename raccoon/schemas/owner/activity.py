"""Activity inputs and the limited facts safe to display outside the owner's browser."""

from typing import Annotated, Literal

from pydantic import ConfigDict, WithJsonSchema, model_validator

from raccoon.schemas.owner.routines import Cursor, Limit, PublicModel, Ref, Revision, RunState, ScheduledSkip
from raccoon.services.activity_feed import FEED_TYPES, OFFERED_TYPES

Kind = Literal[*FEED_TYPES]
# The published choices are the recorded types. A saved filter that names another one still gets an answer.
KindFilter = Annotated[Kind, WithJsonSchema({"enum": list(OFFERED_TYPES), "type": "string"})]
Attention = Literal["open", "reviewed", "resolved"]
Origin = Literal["manual", "scheduler", "unknown"]


class ActivityList(PublicModel):
    type: KindFilter = None
    state: Attention = None
    origin: Origin = None
    cursor: Cursor = None
    limit: Limit = 25


class ActivityGet(PublicModel):
    entry_ref: Ref = None
    run_ref: Ref = None
    model_config = ConfigDict(json_schema_extra={"oneOf": [
        {"required": ["entry_ref"]}, {"required": ["run_ref"]},
    ]})

    @model_validator(mode="after")
    def one(self):
        if len(self.model_fields_set) != 1:
            raise ValueError("Select one entry or run")
        return self


class ActivityReview(PublicModel):
    entry_ref: Ref
    expected_revision: Revision


class ActivityEntry(PublicModel):
    rollback_scope: Literal["track_order_only"] | None = None
    run_state: RunState | None = None
    outcome: RunState | None = None
    scheduled_skip: ScheduledSkip | None = None
    entry_ref: Ref
    type: Kind
    occurred_at: str
    state: Attention | None
    origin: Origin
    run_ref: Ref | None
    reviewable: bool
    revision: Revision


class ActivityPage(PublicModel):
    items: list[ActivityEntry]
    next_cursor: Cursor | None
    history_visible: bool


class SummaryRequest(PublicModel):
    pass


class ActivitySummary(PublicModel):
    history_visible: bool
    total_shuffles: int | None
    total_scheduled_runs: int | None
    total_snapshots: int | None
    active_schedule_count: int | None
