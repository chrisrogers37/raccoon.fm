"""A queued run whose token refresh the database refuses is deferred, never recorded failed.

The asset, restore and dismissal commands settle their own read failures. A
refused refresh still reaches the worker, which defers the run, and the next
run completes the command. While a write's outcome is unknown, the command
settles the failure as it always has.
"""

import json
from unittest.mock import create_autospec

import pytest
import requests
from sqlalchemy.exc import OperationalError

from raccoon.models.db import PendingRaidTrack
from raccoon.services import credential_refresher
from raccoon.services.credential_refresher import CredentialRefresher
from raccoon.services.operations.commands.assets import HANDLERS as ASSET_HANDLERS
from raccoon.services.operations.commands.dismissal import pending_dismiss
from raccoon.spotify.auth import SpotifyAuthManager
from raccoon.spotify.exceptions import SpotifyRefreshUnavailable
from raccoon.worker import OperationWorker
from tests.services.operations.test_asset_commands import asset_operation as asset_operation
from tests.services.operations.test_dismiss_commands import inbox as inbox
from tests.services.operations.test_read_deferral_budget import make_due
from tests.services.operations.test_restore_command import restoration as restoration
from tests.services.operations.test_routine_commands import routine as routine


def refused_refresh(_workspace):
    """The worker's client, whose first refresh the database refuses as the refresher does at a lock timeout."""
    try:
        raise OperationalError("SELECT ... FOR NO KEY UPDATE", {}, Exception("lock timeout"))
    except OperationalError as error:
        raise SpotifyRefreshUnavailable("The stored refresh token could not be read.", retry_after=10) from error


def assert_deferred(repository, operation_id):
    pending = repository.get(operation_id)
    assert pending.state == "running" and pending.completed_at is None
    assert pending.journal["read_retry"]["next_attempt_at"]


def refused_after_the_check(factory):
    """A client that passes the access check before the run's turn and whose next read needs a new token."""
    def build(workspace):
        api = factory(workspace)
        api.get_playlist = lambda *args, **kwargs: refused_refresh(workspace)
        return api

    return build


def dismissal_worker(inbox, api_factory):
    return OperationWorker(
        inbox.app, repository=inbox.repository, handlers={"pending_dismiss": pending_dismiss},
        api_factory=api_factory, heartbeat_interval=0,
    )


@pytest.mark.parametrize("kind", ["pair_create", "raid_link_create", "setup_playlist_create"])
def test_an_asset_run_whose_refresh_is_refused_is_deferred_then_completes(db_app, asset_operation, kind):
    case = asset_operation
    row = case.enqueue(kind)

    def worker(api_factory):
        return OperationWorker(
            db_app, repository=case.repository, handlers=ASSET_HANDLERS, api_factory=api_factory,
            heartbeat_interval=0,
        )

    assert worker(refused_after_the_check(case.api_factory)).run_once(row.id) is False
    assert_deferred(case.repository, row.id)
    assert case.world.writes == []

    make_due(case, row.id)
    assert worker(case.api_factory).run_once(row.id) is True
    assert case.repository.get(row.id).state == "succeeded"


def test_a_dismissal_whose_refresh_is_refused_is_deferred_then_cleans_up(inbox):
    row = inbox.enqueue_dismiss()

    assert dismissal_worker(inbox, refused_refresh).run_once(row.id) is False
    assert_deferred(inbox.repository, row.id)
    assert PendingRaidTrack.query.filter_by(status="dismissed").count() == 2
    assert inbox.world.writes == []

    make_due(inbox, row.id)
    assert dismissal_worker(inbox, inbox.factory).run_once(row.id) is True
    completed = inbox.repository.get(row.id)
    assert completed.state == "succeeded"
    assert completed.journal["result"]["source_status"] == "complete"


def test_a_refresh_refused_inside_a_writes_401_retry_defers_the_run_with_no_further_write(inbox, monkeypatch):
    """The cleanup's DELETE is answered 401, and the refresh its retry makes is refused."""
    sent = []

    def answered_401(workspace):
        api = inbox.factory(workspace)
        world = api._http._session.request

        def expired_access_token(method, url, **kwargs):
            sent.append(method)
            if sent == ["DELETE"]:
                reply = requests.Response()
                reply.status_code = 401
                reply._content = json.dumps({"error": {"status": 401, "message": "The access token expired"}}).encode()
                return reply
            return world(method, url, **kwargs)

        api._http._session.request = expired_access_token
        # The worker's client refreshes from the connection row on a 401.
        connection = workspace.spotify_connection
        api._auth_manager = CredentialRefresher(
            create_autospec(SpotifyAuthManager, instance=True), connection.id,
            client_id=connection.client_id, credential_generation=connection.credential_generation,
        )
        api._http._on_token_refresh = api._handle_token_refresh
        return api

    def row_lock_held(storage, connection_id, version):
        raise OperationalError("SELECT ... FOR NO KEY UPDATE", {}, Exception("lock timeout"))

    monkeypatch.setattr(credential_refresher, "_locked_stored_token", row_lock_held)
    row = inbox.enqueue_dismiss()

    assert dismissal_worker(inbox, answered_401).run_once(row.id) is False
    assert_deferred(inbox.repository, row.id)
    assert sent == ["DELETE"] and inbox.world.writes == []

    make_due(inbox, row.id)
    assert dismissal_worker(inbox, inbox.factory).run_once(row.id) is True
    assert inbox.repository.get(row.id).state == "succeeded"
    assert [method for method, _, _ in inbox.world.writes] == ["DELETE"]


def test_a_refusal_while_a_write_is_dispatched_is_settled_by_the_command_not_deferred(inbox):
    """The journal marks the DELETE dispatched before sending it, and the refusal is raised before it is sent."""

    def refused_at_dispatch(workspace):
        api = inbox.factory(workspace)

        def dispatch(method, path, body):
            refused_refresh(workspace)

        api.dispatch_journaled_batch = dispatch
        return api

    row = inbox.enqueue_dismiss()

    assert dismissal_worker(inbox, refused_at_dispatch).run_once(row.id) is True
    completed = inbox.repository.get(row.id)
    assert "read_retry" not in completed.journal
    # The failure recorded is the command's own; the write it can't confirm is left for review.
    assert completed.journal["runtime"]["failure"]["result"]["error_code"] == "collection_cleanup_failed"
    assert completed.state == "needs_attention"
    assert completed.journal["result"]["database_status"] == "complete"
    assert inbox.world.writes == []


def test_a_restore_whose_refresh_is_refused_is_deferred_then_restores(restoration):
    row = restoration.enqueue_restore()

    finished, _ = restoration.run_restore(row, refused_after_the_check(restoration.factory))
    assert finished is False
    assert_deferred(restoration.repository, row.id)
    assert restoration.world.writes == []

    make_due(restoration, row.id)
    finished, completed = restoration.run_restore(row)
    assert finished and completed.state == "succeeded"
