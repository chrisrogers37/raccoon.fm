"""Owner-editable settings, excluding generic JSON, addresses and verification challenges."""

from typing import Annotated, Literal

from pydantic import Field, create_model, field_validator, model_validator

from raccoon.schemas.owner.routines import PublicModel, Revision
from raccoon.schemas.requests import ShuffleRequest
from raccoon.schemas.settings_requests import UserSettingsUpdateRequest
from raccoon.services.activity_feed import EMAIL_CHOICES
from raccoon.services.user_settings_service import MAX_SNAPSHOTS_LIMIT, MIN_SNAPSHOTS_LIMIT
from raccoon.shuffle_algorithms.registry import ShuffleRegistry

SnapshotLimit = Annotated[int, Field(ge=MIN_SNAPSHOTS_LIMIT, le=MAX_SNAPSHOTS_LIMIT)]
Algorithm = Literal[*ShuffleRegistry.get_available_algorithms()]
ActivityKind = Literal[*EMAIL_CHOICES]


# Keep the web request's field types and bounds. Only algorithm-declared parameters are public.
_PARAMETERS = sorted({key for algorithm in ShuffleRegistry.list_algorithms() for key in algorithm["parameters"]})
ShuffleOptions = create_model(
    "ShuffleOptions", __base__=PublicModel,
    # The web model uses None internally when section_count is omitted. An explicit null is invalid.
    **{key: (int if key == "section_count" else ShuffleRequest.model_fields[key].rebuild_annotation(), None)
       for key in _PARAMETERS},
)


Theme = Literal["light", "dark", "system"]


class SettingsGet(PublicModel):
    pass


class SettingsPatch(PublicModel):
    expected_revision: Revision
    default_algorithm: Algorithm | Literal[""] | None = Field(
        default=None, description="Saved algorithm class. Use an empty string or null to clear the default.",
    )
    default_algorithm_params: ShuffleOptions = Field(
        default=None, description="Replace the selected algorithm's saved options. Use {} to clear. Omit to preserve.",
    )
    theme: Theme = Field(default=None, description="Save a theme preference. The current interface stays unchanged.")
    notifications_enabled: bool = Field(
        default=None, description="Legacy preference only. It does not control delivery. "
                                  "Use email update (preview_activity_email) for each Activity type.",
    )
    auto_snapshot_enabled: bool = None
    max_snapshots_per_playlist: SnapshotLimit = None
    dashboard_show_recent_activity: bool = None

    @field_validator("default_algorithm")
    @classmethod
    def normalize_algorithm(cls, value):
        return UserSettingsUpdateRequest.validate_algorithm(value)

    @model_validator(mode="after")
    def require_change(self):
        if not self.model_fields_set - {"expected_revision"}:
            raise ValueError("Supply at least one preference")
        return self


class SettingsView(PublicModel):
    revision: Revision
    default_algorithm: Algorithm | None
    default_algorithm_params: ShuffleOptions
    theme: Theme
    notifications_enabled: bool
    default_unavailable: bool
    algorithm_options: list[Algorithm]
    auto_snapshot_enabled: bool
    max_snapshots_per_playlist: SnapshotLimit
    dashboard_show_recent_activity: bool


class EmailGet(PublicModel):
    pass


class EmailPatch(PublicModel):
    expected_revision: Revision
    type: ActivityKind
    enabled: bool


class EmailOption(PublicModel):
    value: ActivityKind
    label: str
    enabled: bool


class EmailView(PublicModel):
    revision: Revision
    manual_routine_failures: Literal["activity_only"]
    scheduled_routine_alerts: Literal["per_type"]
    available: bool
    delivery: Literal["unavailable", "verification_pending", "recipient_required", "off", "enabled"]
    next_action: Literal["none", "review_recipient", "verify_in_settings", "check_delivery"]
    types: list[EmailOption]
    web_url: str | None
