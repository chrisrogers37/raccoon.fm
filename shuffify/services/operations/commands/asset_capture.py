"""Local-only capture of owned playlist asset configuration through an explicit session."""

from pydantic import ValidationError
from sqlalchemy import select

from shuffify.models.db import PlaylistPair, RaidPlaylistLink, Workspace
from shuffify.models.routine_graph import RoutineGraphMember
from shuffify.services.playlist_setup_service import ALREADY, DESCRIPTIONS, configuration_revision, read_state

from .asset_schemas import AssetCommand


class AssetCaptureRejected(ValueError):
    """An authored rejection that does not disclose private storage details."""

    def __init__(self, code, message, http_status=409, **details):
        self.code, self.message, self.http_status = code, message, http_status
        self.details = details
        super().__init__(message)


def _association(storage, workspace_id, target_id, purpose, *, lock=False):
    model, target, asset = (
        (PlaylistPair, PlaylistPair.production_playlist_id, "archive_playlist_id")
        if purpose == "archive"
        else (RaidPlaylistLink, RaidPlaylistLink.target_playlist_id, "raid_playlist_id")
    )
    query = select(model.__table__).where(model.workspace_id == workspace_id, target == target_id).order_by(model.id)
    if lock:
        query = query.with_for_update()
    row = storage.execute(query).mappings().one_or_none()
    return ({"id": row["id"], "playlist_id": row[asset]} if row else None), row


def _owner(storage, workspace_id):
    if (type(workspace_id) is not int or workspace_id < 1
            or storage.scalar(select(Workspace.id).where(Workspace.id == workspace_id)) is None):
        raise AssetCaptureRejected("user_not_found", "The authenticated user is unavailable.", 404)


def _changed():
    return AssetCaptureRejected("association_changed", "The linked playlist changed. Review its settings again.")


def reviewed_asset_state(storage, workspace_id, playlist_id, purpose, kind, revision):
    """Fence the exact setup visible at confirmation. Creating an unlinked asset does not change graph inputs."""
    state = read_state(workspace_id, playlist_id, storage=storage)
    if revision is not None and configuration_revision(state) != revision:
        raise _changed()
    if (state.link if purpose == "collection" else state.pair) is not None:
        raise AssetCaptureRejected("already_linked", ALREADY[purpose][1])
    if kind != "setup_playlist_create" and state.schedules and storage.scalar(
        select(RoutineGraphMember.schedule_id).where(
            RoutineGraphMember.schedule_id.in_([row.id for row in state.schedules])
        ).limit(1)
    ) is not None:
        raise AssetCaptureRejected("routine_graph_linked", "Review dependent routines before changing this link.")
    return state


def capture_asset(
    storage,
    workspace_id,
    playlist_id,
    *,
    kind,
    purpose=None,
    create_new=True,
    name=None,
    target_playlist_name=None,
    asset_playlist_id=None,
    asset_playlist_name=None,
    drip_count=3,
    drip_enabled=False,
    reviewed_revision=None,
    archive_name=None,
):
    """Freeze the requested asset and the exact owned existing-link identity without autoflush."""
    with storage.no_autoflush:
        _owner(storage, workspace_id)
        purpose = purpose or ("collection" if kind == "raid_link_create" else "archive")
        if purpose not in {"archive", "collection"}:
            raise AssetCaptureRejected("invalid_request", "Choose an archive or collection.", 400)
        if reviewed_revision is not None:
            reviewed_asset_state(storage, workspace_id, playlist_id, purpose, kind, reviewed_revision)
        binding, row = _association(storage, workspace_id, playlist_id, purpose)
        if binding is not None and reviewed_revision is not None:
            raise _changed()
        if binding is not None and kind != "raid_link_create":
            raise AssetCaptureRejected(
                "already_paired" if purpose == "archive" else "already_linked",
                ALREADY[purpose][1],
                playlist={
                    "id": binding["playlist_id"],
                    "name": row["archive_playlist_name" if purpose == "archive" else "raid_playlist_name"]
                    or binding["playlist_id"],
                },
            )
        if binding is not None:
            create_new, asset_playlist_id = False, binding["playlist_id"]
            asset_playlist_name = row["raid_playlist_name"]
        if kind == "pair_create":
            authored_name = archive_name or f"{target_playlist_name or 'Playlist'} [Archive]"
            description = "Archive playlist for removed tracks"
        elif kind == "raid_link_create":
            authored_name = f"{target_playlist_name or playlist_id} [Raids]"
            description = "Raid staging playlist for incoming tracks"
        else:
            authored_name, description = name, DESCRIPTIONS[purpose]
        if not create_new:
            authored_name = asset_playlist_name or asset_playlist_id
        try:
            return AssetCommand(
                kind=kind,
                playlist_id=playlist_id,
                purpose=purpose,
                create_new=create_new,
                name=authored_name,
                description=description,
                target_playlist_name=target_playlist_name,
                asset_playlist_id=asset_playlist_id,
                asset_playlist_name=asset_playlist_name,
                existing_binding=binding,
                drip_count=drip_count,
                drip_enabled=drip_enabled,
                reviewed_revision=reviewed_revision,
            )
        except ValidationError:
            raise AssetCaptureRejected("invalid_request", "Review the playlist creation settings.", 400) from None


def recapture_asset(storage, workspace_id, command, *, lock=False):
    """Refuse association identity drift before provider work or the fenced local receipt."""
    with storage.no_autoflush:
        _owner(storage, workspace_id)
        if command.reviewed_revision is not None:
            reviewed_asset_state(storage, workspace_id, command.playlist_id, command.purpose,
                                 command.kind, command.reviewed_revision)
        current, _row = _association(storage, workspace_id, command.playlist_id, command.purpose, lock=lock)
        expected = command.existing_binding.model_dump(mode="json") if command.existing_binding else None
        if current != expected:
            raise _changed()
    return command
