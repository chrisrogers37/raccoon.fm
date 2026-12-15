"""Owner-visible asset requests. A separate action selects a playlist created through setup."""

from typing import Literal

from pydantic import ConfigDict, model_validator

from shuffify.schemas.owner.library import PlaylistRef
from shuffify.schemas.owner.routines import PublicModel, Ref, Revision
from shuffify.schemas.playlist_setup_requests import DripCount, PlaylistName

Purpose = Literal["collection", "archive"]


class AssetCreate(PublicModel):
    playlist_ref: PlaylistRef
    purpose: Purpose
    name: PlaylistName


class _Link(PublicModel):
    playlist_ref: PlaylistRef
    expected_revision: Revision
    asset_ref: PlaylistRef = None
    create_new: bool = False

    model_config = ConfigDict(json_schema_extra={"oneOf": [
        {"required": ["asset_ref"], "properties": {"create_new": {"const": False}}},
        {"required": ["create_new"], "properties": {"create_new": {"const": True}}, "not": {"required": ["asset_ref"]}},
    ]})

    @model_validator(mode="after")
    def check_selection(self):
        if self.create_new == (self.asset_ref is not None):
            raise ValueError("Choose an existing playlist or explicitly request a new one.")
        return self


class CollectionLink(_Link):
    drip_enabled: bool = False
    drip_count: DripCount = 3


class ArchiveLink(_Link):
    name: PlaylistName = None

    @model_validator(mode="after")
    def name_for_new_playlist(self):
        if self.name is not None and not self.create_new:
            raise ValueError("Only a new archive can be named.")
        return self


class AssetResultRequest(PublicModel):
    run_ref: Ref


class AssetResult(AssetResultRequest):
    state: str
    effect: Literal["target_verified", "unknown"]
    outcome: Literal["created", "existing", "unknown", "not_started", "refused", "pending"]
    asset_ref: PlaylistRef | None
    linked: bool | None
    privacy_confirmed: bool | None
    next_action: Literal["wait", "review_activity", "review_selection", "none"]


def registrations(operation):
    return (
        operation("asset create", "/assets/create/preview", "preview_asset_create", "creation", AssetCreate,
                  "Create a private playlist only. Linking it requires a separate decision. "
                  "On an uncertain outcome, inspect the original run. Never create again automatically.",
                  provider_read=True),
        operation("collection link", "/collections/link/preview", "preview_collection_link", "creation", CollectionLink,
                  "Review linking a collection with the get_setup revision. Supply asset_ref or explicitly "
                  "set create_new to true. Automatic additions default to off and count defaults to three.",
                  provider_read=True),
        operation("archive link", "/archives/link/preview", "preview_archive_link", "creation", ArchiveLink,
                  "Review pairing an archive with the get_setup revision. Supply asset_ref or explicitly set "
                  "create_new to true. Archive on removal defaults to on.", provider_read=True),
    )


def reads(operation):
    return (
        operation("asset result", "/assets/result", "get_asset_result", "creation", AssetResultRequest,
                  "Inspect a creation or link receipt. Returns a selection only for a verified, still-owned asset.",
                  AssetResult, provider_read=True),
    )
