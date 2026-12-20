"""A Spotify connection is marked broken where a client raises Spotify's refusal, and only a connect marks it ok.

Each client is built with a hook that keeps the connection's credential
generation as it was then: a service that catches the refusal can't hide it,
and a refusal from a client built before a reconnect can't undo the reconnect.
Spotify is the in-process fake, refusing through its faults.
"""

import time

import pytest
from sqlalchemy import select

from config import HARNESS_FAKE_CLIENT_ID as FAKE_CLIENT_ID
from raccoon.enums import ActivityType, ConnectionStatus
from raccoon.models.db import ActivityLog, Schedule, SpotifyConnection, Workspace, db
from raccoon.services.auth_service import AuthenticationError, AuthService
from raccoon.services.credential_refresher import LOCK_TIMEOUT_SECONDS
from raccoon.services.executors.base_executor import JobExecutionError, JobExecutorService
from raccoon.services.playlist_service import PlaylistAccessError, PlaylistService
from raccoon.services.playlist_setup_service import PlaylistSetupService
from raccoon.services.spotify_connection_health import SpotifyConnectionHealth
from raccoon.services.token_service import TokenService
from raccoon.services.user_service import UserService
from raccoon.services.workspace_control import read_control
from raccoon.spotify.credentials import credentials_for
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked
from raccoon.spotify.exceptions import SpotifyGrantRevoked, SpotifyUserNotAllowed
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_credential_refresher import add_workspace, fake_refresh_token, refresher
from tests.services.test_credential_refresher import fake_spotify as fake_spotify
from tests.services.test_credential_refresher import fake_spotify_server as fake_spotify_server
from tests.services.test_credential_refresher import make_postgres_app as make_postgres_app
from tests.services.test_credential_refresher import postgres_app as postgres_app
from tests.workspaces import break_connection, make_workspace

# The fault that makes the fake refuse for each broken reason: the token endpoint for the app and the
# grant, a Web API read for the account.
REFUSALS = {
    "app_rejected": {"operation": "POST /api/token", "kind": "app_rejected"},
    "access_revoked": {"operation": "POST /api/token", "kind": "grant_revoked"},
    "user_not_allowed": {"operation": "GET /playlists/{playlist_id}", "kind": "user_not_allowed"},
}


def worker_client(workspace):
    return JobExecutorService._get_spotify_api(workspace)


def web_client(workspace):
    connection = workspace.spotify_connection
    return AuthService.get_authenticated_api(credentials_for(connection), None, connection=connection)


# Each builder, and what it raises for a refresh Spotify refuses.
BUILDERS = {"worker": (worker_client, JobExecutionError), "web": (web_client, AuthenticationError)}


@pytest.fixture
def owner(app_ctx, fake_spotify):
    """alice's workspace, connected through the fake's app, and bob's; each with an enabled and a disabled schedule."""
    alice = make_workspace(
        "alice", client_id=FAKE_CLIENT_ID, encrypted_refresh_token=TokenService.encrypt_token(fake_refresh_token())
    )
    bob = make_workspace("bob")
    for workspace in (alice, bob):
        for enabled in (True, False):
            db.session.add(Schedule(
                workspace_id=workspace.id, job_type="shuffle", target_playlist_id=f"target-{enabled}",
                algorithm_name="BasicShuffle", schedule_type="interval", schedule_value="daily", is_enabled=enabled,
            ))
    db.session.commit()
    return alice.id, bob.id


def workspace_of(workspace_id):
    db.session.expire_all()
    return db.session.get(Workspace, workspace_id)


def connection_of(workspace_id):
    return workspace_of(workspace_id).spotify_connection


def schedules_of(workspace_id):
    """Each of the workspace's schedule rows as stored now, its write time included."""
    db.session.expire_all()
    return db.session.execute(
        select(Schedule.id, Schedule.is_enabled, Schedule.definition_changed_at, Schedule.updated_at)
        .where(Schedule.workspace_id == workspace_id).order_by(Schedule.id)
    ).all()


def broken_activity(workspace_id):
    return [
        (row.description, row.metadata_json)
        for row in ActivityLog.query.filter_by(workspace_id=workspace_id, activity_type=ActivityType.SPOTIFY_APP_BROKEN)
    ]


@pytest.mark.parametrize("builder", list(BUILDERS))
@pytest.mark.parametrize("reason", ["app_rejected", "user_not_allowed"])
def test_a_refusal_through_a_built_client_marks_the_connection_broken_with_its_reason(
    owner, fake_spotify, builder, reason
):
    alice, bob = owner
    untouched = schedules_of(alice), schedules_of(bob), connection_of(bob).status
    build, refused = BUILDERS[builder]
    fake_spotify.config["FAULTS"].arm(REFUSALS[reason])

    with pytest.raises((refused, SpotifyUserNotAllowed)):
        build(workspace_of(alice)).get_playlist("alicemix")

    connection = connection_of(alice)
    assert (connection.status, connection.broken_reason) == ("broken", reason)
    [(description, metadata)] = broken_activity(alice)
    assert metadata == {"reason": reason}
    assert "alice" not in description and FAKE_CLIENT_ID not in description
    assert (schedules_of(alice), schedules_of(bob), connection_of(bob).status) == untouched


@pytest.mark.parametrize(
    "call",
    [
        lambda api, workspace: pytest.raises(PlaylistAccessError, PlaylistService(api).get_playlist, "alicemix"),
        lambda api, workspace: PlaylistSetupService.context_reply(api, workspace, "alicemix"),
    ],
    ids=["re-mapped-to-playlist-access", "caught-as-any-spotify-error"],
)
def test_a_refusal_a_service_catches_still_marks_the_connection_broken(owner, fake_spotify, call):
    alice, _ = owner
    api = web_client(workspace_of(alice))
    fake_spotify.config["FAULTS"].arm(REFUSALS["user_not_allowed"])

    call(api, workspace_of(alice))

    connection = connection_of(alice)
    assert (connection.status, connection.broken_reason) == ("broken", "user_not_allowed")


def test_a_refusal_from_a_client_built_before_a_reconnect_leaves_the_connection_ok(
    owner, fake_spotify
):
    alice, _ = owner
    before_reconnect = web_client(workspace_of(alice))
    generation = connection_of(alice).credential_generation
    UserService.connect_spotify(
        workspace_of(alice), {"id": "alice"}, None,
        client_id=FAKE_CLIENT_ID, expected_version=(FAKE_CLIENT_ID, generation)
    )
    after_reconnect = web_client(workspace_of(alice))

    fake_spotify.config["FAULTS"].arm(REFUSALS["user_not_allowed"])
    with pytest.raises(SpotifyDispatchBlocked):
        before_reconnect.get_playlist("alicemix")
    assert connection_of(alice).status == ConnectionStatus.OK

    with pytest.raises(SpotifyUserNotAllowed):
        after_reconnect.get_playlist("alicemix")
    assert connection_of(alice).broken_reason == "user_not_allowed"


def test_a_connection_already_broken_takes_the_new_reason_alone(owner):
    alice, _ = owner
    connection = connection_of(alice)
    break_connection(connection, "access_revoked")
    since = connection_of(alice).status_changed_at

    assert SpotifyConnectionHealth.mark_broken(connection, "user_not_allowed", connection.credential_generation)

    after = connection_of(alice)
    assert (after.status, after.broken_reason, after.status_changed_at) == ("broken", "user_not_allowed", since)
    assert [metadata for _, metadata in broken_activity(alice)] == [{"reason": "access_revoked"}]


def test_a_connect_resumes_only_the_workspaces_enabled_schedules(owner):
    alice, bob = owner
    break_connection(connection_of(alice), "access_revoked")
    (enabled, disabled), neighbour = schedules_of(alice), schedules_of(bob)

    connection = connection_of(alice)
    SpotifyConnectionHealth.mark_ok(connection)
    db.session.commit()

    after = connection_of(alice)
    assert (after.status, after.broken_reason) == ("ok", None)
    resumed, still_disabled = schedules_of(alice)
    assert resumed.is_enabled and resumed.definition_changed_at == after.status_changed_at
    assert resumed.definition_changed_at > enabled.definition_changed_at
    assert still_disabled == disabled
    assert schedules_of(bob) == neighbour


def test_a_connect_while_ok_moves_no_schedule(owner):
    alice, _ = owner
    before = schedules_of(alice)

    SpotifyConnectionHealth.mark_ok(connection_of(alice))
    db.session.commit()

    assert schedules_of(alice) == before


@pytest.mark.integration
def test_a_revoked_refresh_withdraws_the_grant_without_waiting_for_its_own_row_lock(
    postgres_app, fake_spotify
):
    ids = add_workspace()
    hook = SpotifyConnectionHealth.failure_hook(db.session.get(SpotifyConnection, ids.connection))
    fake_spotify.config["FAULTS"].arm(REFUSALS["access_revoked"])

    started = time.monotonic()
    with pytest.raises(SpotifyGrantRevoked):
        refresher(ids.connection, on_typed_failure=hook).refresh_token()

    assert time.monotonic() - started < LOCK_TIMEOUT_SECONDS
    db.session.expire_all()
    connection = db.session.get(SpotifyConnection, ids.connection)
    assert (connection.status, connection.broken_reason) == ("unchecked", None)
    assert connection.client_id is None and connection.encrypted_refresh_token is None
    assert read_control(db.session, ids.workspace).state == "withdrawn"


@pytest.mark.parametrize("builder", list(BUILDERS))
def test_revocation_from_built_client_removes_grant_and_disables_only_its_routines(owner, fake_spotify, builder):
    alice, bob = owner
    untouched = schedules_of(bob), connection_of(bob).status
    build, refused = BUILDERS[builder]
    fake_spotify.config["FAULTS"].arm(REFUSALS["access_revoked"])
    with pytest.raises(refused):
        build(workspace_of(alice))
    assert read_control(db.session, alice).state == "withdrawn"
    connection = connection_of(alice)
    assert connection.client_id is None and connection.encrypted_refresh_token is None
    assert all(not row.is_enabled for row in schedules_of(alice))
    assert (schedules_of(bob), connection_of(bob).status) == untouched
