"""Deleting a workspace removes every row it owns; the person and their login history stay."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from raccoon.enums import ConnectionStatus
from raccoon.models.activity_email import ActivityEmailDelivery, ActivityEmailPreference, ActivityEmailRecipient
from raccoon.models.agent_grant import AgentCredential, AgentGrant, AgentHistory, AgentWorkspaceAccess
from raccoon.models.agent_oauth import AgentOAuthArtifact
from raccoon.models.agent_preview import AgentPreview
from raccoon.models.db import (
    ActivityLog,
    JobExecution,
    LoginHistory,
    PendingRaidTrack,
    PlaylistPair,
    PlaylistPreference,
    PlaylistShuffleMethod,
    PlaylistSnapshot,
    RaidPlaylistLink,
    RoutineActivationReceipt,
    RoutineStarterVisit,
    Schedule,
    SpotifyConnection,
    SpotifyGrantErasure,
    TrackLock,
    UpstreamSource,
    User,
    WorkshopDraftWrite,
    WorkshopSession,
    Workspace,
    WorkspaceSettings,
    db,
)
from raccoon.models.routine_graph import RoutineGraph, RoutineGraphMember, RoutineGraphNodeRun, RoutineGraphRun
from raccoon.models.workspace_control import WorkspaceControl
from tests.isolation.test_scoping_columns import WORKSPACE_TABLES
from tests.postgres_server import LOCAL_HOSTS

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


def owned_rows(workspace_id):
    """One row of each kind a workspace owns."""
    routine = Schedule(workspace_id=workspace_id, job_type="shuffle", target_playlist_id="p1")
    return [
        WorkspaceSettings(workspace_id=workspace_id),
        ActivityEmailRecipient(workspace_id=workspace_id, version=1, effective_at=NOW, issuance_count=0),
        ActivityEmailPreference(workspace_id=workspace_id, activity_type="routine_partial", version=1,
                                effective_at=NOW, enabled=True),
        WorkspaceControl(workspace_id=workspace_id, generation=1, state="disconnected", changed_at=NOW),
        SpotifyGrantErasure(workspace_id=workspace_id, generation=1, observed_at=NOW),
        WorkshopDraftWrite(workspace_id=workspace_id, write_id="same-write", playlist_id="p1", request_hash="0" * 64),
        WorkshopSession(workspace_id=workspace_id, playlist_id="p1", session_name="Saved", track_uris_json="[]"),
        UpstreamSource(workspace_id=workspace_id, target_playlist_id="p1", source_type="own"),
        routine,
        RoutineActivationReceipt(workspace_id=workspace_id, request_key="key", payload_hash="hash", schedule_id=1,
                                 schedule_created_at=NOW),
        RoutineStarterVisit(workspace_id=workspace_id, eligible_at=NOW, surface="library",
                            credential_generation=1, control_generation=1),
        PlaylistSnapshot(workspace_id=workspace_id, playlist_id="p1", playlist_name="Mix", track_uris_json="[]",
                         snapshot_type="manual"),
        ActivityLog(workspace_id=workspace_id, activity_type="shuffle", description="Shuffled"),
        PlaylistPair(workspace_id=workspace_id, production_playlist_id="p1", archive_playlist_id="archive"),
        RaidPlaylistLink(workspace_id=workspace_id, target_playlist_id="p1", raid_playlist_id="raid"),
        PlaylistPreference(workspace_id=workspace_id, spotify_playlist_id="p1"),
        PlaylistShuffleMethod(workspace_id=workspace_id, spotify_playlist_id="p1", algorithm="BasicShuffle", params={}),
        TrackLock(workspace_id=workspace_id, spotify_playlist_id="p1", track_uri="spotify:track:1", position=0),
        PendingRaidTrack(workspace_id=workspace_id, target_playlist_id="p1", track_uri="spotify:track:1",
                         track_name="Track"),
        JobExecution(workspace_id=workspace_id, schedule=routine, scheduled_for=NOW,
                     kind="schedule_run", state="queued", status="queued"),
        AgentWorkspaceAccess(workspace_id=workspace_id, enabled=True, changed_at=NOW),
        AgentGrant(
            ref=f"{workspace_id:022d}", workspace_id=workspace_id, label="Agent", scope="workspace:read",
            token_class="manual", state="active", generation=1, created_at=NOW, expires_at=NOW,
        ),
        AgentHistory(workspace_id=workspace_id, occurred_at=NOW, kind="grant_created"),
        AgentOAuthArtifact(
            workspace_id=workspace_id, kind="code", digest=uuid4().hex, client_id="test-client",
            created_at=NOW, expires_at=NOW,
        ),
    ]


def exercise_cascade(connection):
    db.metadata.create_all(connection)
    with Session(bind=connection) as storage:
        person = User(google_sub="google-alice", display_name="Alice")
        kept, deleted = Workspace(user=person, name="Kept"), Workspace(user=person, name="Deleted")
        storage.add_all([kept, deleted])
        storage.flush()
        deleted.spotify_connection = SpotifyConnection(
            client_id="test-client-id",
            spotify_id="alice",
            status=ConnectionStatus.OK,
            encrypted_refresh_token="stored-refresh-token",
        )
        storage.add_all([*owned_rows(kept.id), *owned_rows(deleted.id),
                         LoginHistory(user_id=person.id, login_type="oauth_initial")])
        storage.flush()
        grants = {g.workspace_id: g.id for g in storage.scalars(sa.select(AgentGrant))}
        storage.add_all([
            AgentCredential(
                grant_id=grants[workspace], generation=1, token_class="manual", digest=f"{workspace:064d}",
                created_at=NOW, expires_at=NOW,
            ) for workspace in (kept.id, deleted.id)
        ])
        kept_id, deleted_id = kept.id, deleted.id
        schedules = {row.workspace_id: row for row in storage.scalars(sa.select(Schedule))}
        kept_graph = kept_run = None
        for workspace_id in (kept_id, deleted_id):
            schedule = schedules[workspace_id]
            graph = RoutineGraph(
                workspace_id=workspace_id, request_key="graph", digest="0" * 64, plan={},
                anchor_id=schedule.id, accepted_at=NOW,
            )
            storage.add(graph)
            storage.flush()
            run = RoutineGraphRun(graph_id=graph.id, scheduled_for=NOW, state="running")
            storage.add_all([
                RoutineGraphMember(
                    graph_id=graph.id, node_id=1, schedule_id=schedule.id,
                    schedule_created_at=schedule.created_at, revision="1" * 64,
                ),
                run,
                AgentPreview(
                    digest=f"{workspace_id:064d}", grant_id=grants[workspace_id], generation=1,
                    write_version=1, tool="preview_playlist_setup", expires_at=NOW, plan=b"synthetic preview",
                ),
            ])
            storage.flush()
            storage.add(RoutineGraphNodeRun(run_id=run.id, node_id=1))
            if workspace_id == kept_id:
                kept_graph, kept_run = graph.id, run.id

        events = db.metadata.tables["workspace_feed_events"]
        for workspace_id in (kept_id, deleted_id):
            event_id = storage.scalar(sa.select(events.c.id).where(events.c.workspace_id == workspace_id).limit(1))
            storage.add(ActivityEmailDelivery(workspace_id=workspace_id, event_id=event_id,
                        activity_type="shuffle", recipient_version=1, preference_version=1, delivery_key=uuid4().hex,
                        request_hash="0" * 64, state="pending", attempts=0, created_at=NOW, available_at=NOW))
        storage.flush()
        before = {}
        for name in sorted(WORKSPACE_TABLES):
            owners = db.metadata.tables[name].c.workspace_id
            counts = dict(storage.execute(sa.select(owners, sa.func.count()).group_by(owners)).all())
            assert set(counts) == {kept_id, deleted_id}, name
            before[name] = counts[kept_id]

        storage.execute(sa.delete(Workspace).where(Workspace.id == deleted_id))
        storage.expire_all()

        for name in sorted(WORKSPACE_TABLES):
            table = db.metadata.tables[name]
            owners = storage.scalars(sa.select(table.c.workspace_id)).all()
            assert owners == [kept_id] * before[name], name
        assert storage.scalar(sa.select(sa.func.count()).select_from(SpotifyConnection)) == 0
        # Grants own credential digests and pending previews.
        assert storage.scalars(sa.select(AgentCredential.grant_id)).all() == [grants[kept_id]]
        assert storage.scalars(sa.select(AgentPreview.grant_id)).all() == [grants[kept_id]]
        assert storage.scalars(sa.select(RoutineGraphMember.graph_id)).all() == [kept_graph]
        assert storage.scalars(sa.select(RoutineGraphRun.graph_id)).all() == [kept_graph]
        assert storage.scalars(sa.select(RoutineGraphNodeRun.run_id)).all() == [kept_run]
        assert storage.scalars(sa.select(LoginHistory.user_id)).all() == [person.id]
        assert storage.scalars(sa.select(User.id)).all() == [person.id]


@pytest.mark.parametrize("backend", ["sqlite", pytest.param("postgres", marks=pytest.mark.integration)])
def test_deleting_a_workspace_removes_its_rows_and_keeps_the_persons_login_history(backend, request):
    url = request.getfixturevalue("postgres_url") if backend == "postgres" else "sqlite://"
    assert backend == "sqlite" or sa.make_url(url).host in LOCAL_HOSTS
    engine = sa.create_engine(url)
    try:
        with engine.connect() as connection, connection.begin() as transaction:
            if backend == "postgres":
                schema = "workspace_cascade_" + uuid4().hex
                connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
                connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
            else:
                # SQLite enforces foreign keys only once this pragma is on, per connection.
                connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            exercise_cascade(connection)
            transaction.rollback()
    finally:
        engine.dispose()
