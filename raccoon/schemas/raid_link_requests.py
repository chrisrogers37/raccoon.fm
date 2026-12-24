"""
Pydantic schemas for raid playlist link API endpoints.
"""

from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from raccoon.schemas.playlist_setup_requests import DRIP_COUNT_RANGE, RAID_COUNT_RANGE


def _in_range(name, value, bounds):
    low, high = bounds
    if value < low:
        raise ValueError(f"{name} must be at least {low}")
    if value > high:
        raise ValueError(f"{name} must be {high} or fewer")
    return value


class CreateRaidLinkRequest(BaseModel):
    """Request to create a raid playlist link."""

    model_config = {"extra": "ignore"}

    target_playlist_name: Optional[str] = Field(default=None, max_length=255)
    raid_playlist_id: Optional[str] = None
    raid_playlist_name: Optional[str] = Field(default=None, max_length=255)
    create_new: bool = True
    drip_count: int = 3
    drip_enabled: bool = False

    @field_validator("raid_playlist_id")
    @classmethod
    def validate_raid_playlist_id(cls, v):
        if v is not None:
            v = v.strip()
            if not v:
                return None
        return v

    @field_validator("drip_count")
    @classmethod
    def validate_drip_count(cls, v):
        return _in_range("drip_count", v, DRIP_COUNT_RANGE)

    @model_validator(mode="after")
    def require_id_or_create(self):
        if not self.create_new and not self.raid_playlist_id:
            raise ValueError(
                "raid_playlist_id is required when "
                "create_new is false"
            )
        return self


class UpdateRaidLinkRequest(BaseModel):
    """Request to update a raid playlist link."""

    model_config = {"extra": "ignore"}

    drip_count: Optional[int] = None
    drip_enabled: Optional[bool] = None

    @field_validator("drip_count")
    @classmethod
    def validate_drip_count(cls, v):
        return v if v is None else _in_range("drip_count", v, DRIP_COUNT_RANGE)

    @model_validator(mode="after")
    def at_least_one_field(self):
        if (
            self.drip_count is None
            and self.drip_enabled is None
        ):
            raise ValueError(
                "At least one field must be provided"
            )
        return self


class UpdateSourceRaidCountRequest(BaseModel):
    """Request to update a source's raid_count."""

    model_config = {"extra": "ignore"}

    source_id: int
    raid_count: int

    @field_validator("raid_count")
    @classmethod
    def validate_raid_count(cls, v):
        return _in_range("raid_count", v, RAID_COUNT_RANGE)
