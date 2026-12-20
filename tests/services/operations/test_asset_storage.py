"""Asset association receipts use the caller's fenced transaction."""

import pytest
from sqlalchemy.orm import Session

from raccoon.models.db import ActivityLog, PlaylistPair, RaidPlaylistLink, db
from raccoon.services.operations.commands.asset_capture import AssetCaptureRejected, capture_asset
from raccoon.services.operations.commands.asset_storage import commit_asset
from tests.workspaces import new_workspace


@pytest.fixture
def storage_context(db_app):
    workspace = new_workspace(spotify_id="example-owner")
    db.session.add(workspace)
    db.session.commit()
    with Session(db.engine) as storage:
        yield storage, workspace.id


@pytest.mark.parametrize(
    "kind,model,key",
    [
        ("pair_create", PlaylistPair, "pair"),
        ("raid_link_create", RaidPlaylistLink, "raid_link"),
    ],
)
def test_association_receipt_flushes_without_committing(storage_context, kind, model, key):
    storage, workspace_id = storage_context
    command = capture_asset(storage, workspace_id, "target", kind=kind, target_playlist_name="Example")
    applied = {
        "result": {
            "success": True,
            "outcome": "created",
            "privacy_confirmed": True,
            "playlist": {"id": "created", "name": command.name},
            "creation_unknown": False,
        }
    }
    result = commit_asset(storage, workspace_id, None, command, applied)
    assert result["result"][key]["id"]
    row = storage.scalar(db.select(model))
    assert (row.id, row.workspace_id) == (result["result"][key]["id"], workspace_id)
    storage.rollback()
    assert storage.scalar(db.select(model)) is None
    assert storage.scalar(db.select(ActivityLog)) is None


def test_setup_creation_records_activity_without_an_association(storage_context):
    storage, workspace_id = storage_context
    command = capture_asset(
        storage, workspace_id, "target", kind="setup_playlist_create", purpose="archive", name="New",
    )
    applied = {
        "result": {
            "success": True,
            "outcome": "created",
            "privacy_confirmed": True,
            "playlist": {"id": "created", "name": "New"},
            "creation_unknown": False,
        }
    }
    result = commit_asset(storage, workspace_id, None, command, applied)
    assert result["result"]["playlist"]["id"] == "created"
    assert storage.scalar(db.select(PlaylistPair)) is None
    assert storage.scalar(db.select(RaidPlaylistLink)) is None
    assert storage.scalar(db.select(ActivityLog)).activity_type == "playlist_setup_create"
    storage.rollback()


def test_privacy_uncertainty_cannot_create_an_association(storage_context):
    storage, workspace_id = storage_context
    command = capture_asset(storage, workspace_id, "target", kind="pair_create")
    with pytest.raises(ValueError):
        commit_asset(
            storage,
            workspace_id,
            None,
            command,
            {
                "result": {
                    "success": True,
                    "outcome": "created",
                    "privacy_confirmed": False,
                    "playlist": {"id": "created", "name": "Example"},
                    "creation_unknown": False,
                }
            },
        )
    assert storage.scalar(db.select(PlaylistPair)) is None


def test_concurrent_association_is_not_replaced(storage_context):
    storage, workspace_id = storage_context
    command = capture_asset(storage, workspace_id, "target", kind="pair_create")
    storage.add(PlaylistPair(workspace_id=workspace_id, production_playlist_id="target", archive_playlist_id="other"))
    storage.commit()
    with pytest.raises(AssetCaptureRejected):
        commit_asset(
            storage,
            workspace_id,
            None,
            command,
            {
                "result": {
                    "success": True,
                    "outcome": "created",
                    "privacy_confirmed": True,
                    "playlist": {"id": "created", "name": "Example"},
                    "creation_unknown": False,
                }
            },
        )
    assert storage.scalar(db.select(PlaylistPair)).archive_playlist_id == "other"
