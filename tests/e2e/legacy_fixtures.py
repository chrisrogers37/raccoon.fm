"""Local fixtures for persisted configurations that current setup refuses to create."""

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from config import HarnessConfig
from raccoon.models.db import Schedule, UpstreamSource, Workspace


def seed_unavailable_legacy_source(client, target, schedule_id, source_id, *, legacy_ids):
    """Give an owned paused routine a previously saved source that is now unavailable."""
    HarnessConfig.assert_safe()
    workspace_id = client.ok("get", "/session")["workspace"]["id"]
    engine = create_engine(HarnessConfig.SQLALCHEMY_DATABASE_URI, poolclass=NullPool)
    try:
        with Session(engine) as storage, storage.begin():
            workspace = storage.get(Workspace, workspace_id)
            assert workspace is not None and workspace.spotify_connection.spotify_id == "alice"
            routine = storage.get(Schedule, schedule_id)
            assert routine is not None and routine.workspace_id == workspace.id
            assert routine.target_playlist_id == target and not routine.is_enabled
            storage.add(UpstreamSource(
                workspace_id=workspace.id, target_playlist_id=target, source_playlist_id=source_id,
                source_name="Unavailable source", source_type="external",
            ))
            routine.source_playlist_ids = list(legacy_ids)
    finally:
        engine.dispose()
