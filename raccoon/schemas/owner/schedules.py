"""Owner inputs for reviewed routine definitions and lifecycle changes."""

from typing import Annotated, Literal

from pydantic import ConfigDict, Field, model_validator

from raccoon.enums import IntervalValue, JobType
from raccoon.schemas.owner.library import PlaylistRef
from raccoon.schemas.owner.routines import PublicModel, Ref, Revision, Weekday
from raccoon.schemas.owner.settings import Algorithm
from raccoon.schemas.routine_requests import JSONObject


class _SavedRoutine(PublicModel):
    routine_ref: Ref
    expected_revision: Revision


class RoutineDeleteRequest(_SavedRoutine):
    linked_routines: Literal["continue", "delete_all"] = Field(default="continue", description=(
        "Only for a linked routine. The others go on without it, at the same time and in the same order, "
        "or all of them are deleted."
    ))


class RoutineStateRequest(_SavedRoutine):
    desired_enabled: bool


class RoutineTiming(PublicModel):
    model_config = ConfigDict(json_schema_extra={
        "description": "An advanced expression has five cron fields. Write weekdays as names, such as mon-fri.",
    })

    kind: Literal["interval", "daily", "weekly", "advanced"]
    timezone: Annotated[str, Field(min_length=1, max_length=64)] = "UTC"
    interval: Literal[*IntervalValue] = None
    time: Annotated[str, Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")] = None
    weekday: Weekday = None
    expression: Annotated[str, Field(min_length=1, max_length=100)] = None


class RoutineCreateRequest(PublicModel):
    playlist_ref: PlaylistRef
    job_type: Literal[*JobType]
    timing: RoutineTiming
    algorithm_name: Algorithm | None = None
    algorithm_params: JSONObject = None
    create_another: bool = False
    starter_policy_version: int = Field(
        default=None, ge=1, le=1, description="Choose 1 only for the guided daily or weekly Basic Shuffle starter.",
    )


class RoutineEditRequest(RoutineDeleteRequest):
    playlist_ref: PlaylistRef = Field(default=None, description="Repair a missing target only. Keeps it paused.")
    job_type: Literal[*JobType] = None
    timing: RoutineTiming = None
    algorithm_name: Algorithm | None = Field(default=None, description="Use null to clear when changing operation.")
    algorithm_params: JSONObject = Field(default=None, description="Replace all options. Omit to keep saved values.")
    desired_enabled: bool = Field(default=None, description="Omit to keep the current state.")

    @model_validator(mode="after")
    def require_change(self):
        changes = self.model_fields_set - {"routine_ref", "expected_revision"}
        if not changes - {"desired_enabled"}:
            raise ValueError("Supply a definition change or use the state operation.")
        if "playlist_ref" in changes and changes != {"playlist_ref"}:
            raise ValueError("Repair the target separately from other changes.")
        return self
