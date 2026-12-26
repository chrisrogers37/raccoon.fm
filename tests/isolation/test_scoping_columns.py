"""Every product table is owned by a workspace; only the person's tables keep a user_id column."""

import pytest

from raccoon.models.db import db

# The tables whose rows a workspace owns.
WORKSPACE_TABLES = {
    "workspace_settings",
    "workspace_controls",
    "workspace_feed_events",
    "routine_slot_facts",
    "activity_email_recipients",
    "activity_email_preferences",
    "activity_email_deliveries",
    "spotify_grant_erasures",
    "workshop_sessions",
    "workshop_draft_writes",
    "upstream_sources",
    "schedules",
    "routine_activation_receipts",
    "routine_starter_visits",
    "routine_graphs",
    "playlist_snapshots",
    "activity_log",
    "playlist_pairs",
    "raid_playlist_links",
    "playlist_preferences",
    "playlist_shuffle_methods",
    "track_locks",
    "pending_raid_tracks",
    "job_executions",
    "agent_workspace_access",
    "agent_grants",
    "agent_history",
    "agent_oauth_artifacts",
}


def tables_with(column):
    return {name for name, table in db.metadata.tables.items() if column in table.columns}


def test_only_account_scoped_tables_have_a_user_id_column():
    assert tables_with("user_id") == {"workspaces", "login_history", "account_closures"}


def test_the_product_tables_and_the_spotify_connection_have_a_workspace_id_column():
    assert tables_with("workspace_id") == WORKSPACE_TABLES | {"spotify_connections", "chat_spend"}


def test_the_cost_of_conversations_outlives_the_workspace_without_its_name():
    column = db.metadata.tables["chat_spend"].columns["workspace_id"]
    assert column.nullable and [key.ondelete for key in column.foreign_keys] == ["SET NULL"]


@pytest.mark.parametrize("name", sorted(WORKSPACE_TABLES))
def test_each_product_table_requires_its_workspace_and_goes_with_it(name):
    column = db.metadata.tables[name].columns["workspace_id"]

    assert column.nullable is False
    expected = {"workspaces.id"}
    if name in {"workspace_feed_events", "activity_email_deliveries"}:
        expected.add("workspace_feed_events.workspace_id")  # A child transition also belongs to its root
    assert {key.target_fullname for key in column.foreign_keys} == expected
    assert all(key.ondelete == "CASCADE" for key in column.foreign_keys)
