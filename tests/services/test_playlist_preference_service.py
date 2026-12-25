"""
Tests for PlaylistPreferenceService.

Covers get_workspace_preferences, save_order, toggle_hidden,
toggle_pinned, reset_preferences, the shuffle methods, and
apply_preferences.
"""

import pytest

from raccoon.models.db import (
    PlaylistPreference,
    PlaylistShuffleMethod,
    db,
)
from raccoon.services.playlist_preference_service import (
    PlaylistPreferenceService,
)
from tests.workspaces import new_workspace


@pytest.fixture
def workspace(app_ctx):
    """Create a test user."""
    workspace = new_workspace(
        spotify_id="pref_svc_user",
        display_name="Pref Svc User",
    )
    db.session.add(workspace)
    db.session.commit()
    return workspace


@pytest.fixture
def other_user(app_ctx):
    """Create another test user for isolation tests."""
    workspace = new_workspace(
        spotify_id="other_pref_user",
        display_name="Other User",
    )
    db.session.add(workspace)
    db.session.commit()
    return workspace


class TestGetUserPreferences:
    """Tests for get_workspace_preferences."""

    def test_empty_dict_when_no_prefs(
        self, app_ctx, workspace
    ):
        """Should return empty dict for new user."""
        prefs = (
            PlaylistPreferenceService
            .get_workspace_preferences(workspace.id)
        )
        assert prefs == {}

    def test_keyed_by_spotify_id(
        self, app_ctx, workspace
    ):
        """Should return dict keyed by spotify_playlist_id."""
        pref = PlaylistPreference(
            workspace_id=workspace.id,
            spotify_playlist_id="pl1",
            sort_order=0,
        )
        db.session.add(pref)
        db.session.commit()

        prefs = (
            PlaylistPreferenceService
            .get_workspace_preferences(workspace.id)
        )
        assert "pl1" in prefs
        assert prefs["pl1"].sort_order == 0

    def test_doesnt_leak_across_users(
        self, app_ctx, workspace, other_user
    ):
        """Prefs from user A should not appear for user B."""
        pref = PlaylistPreference(
            workspace_id=workspace.id,
            spotify_playlist_id="pl1",
        )
        db.session.add(pref)
        db.session.commit()

        prefs = (
            PlaylistPreferenceService
            .get_workspace_preferences(other_user.id)
        )
        assert prefs == {}


class TestSaveOrder:
    """Tests for save_order."""

    def test_creates_new_prefs(
        self, app_ctx, workspace
    ):
        """Should create prefs for playlists."""
        count = PlaylistPreferenceService.save_order(
            workspace.id, ["pl1", "pl2", "pl3"]
        )
        assert count == 3

        prefs = (
            PlaylistPreferenceService
            .get_workspace_preferences(workspace.id)
        )
        assert prefs["pl1"].sort_order == 0
        assert prefs["pl2"].sort_order == 1
        assert prefs["pl3"].sort_order == 2

    def test_updates_existing_prefs(
        self, app_ctx, workspace
    ):
        """Should update sort_order for existing."""
        PlaylistPreferenceService.save_order(
            workspace.id, ["pl1", "pl2"]
        )
        PlaylistPreferenceService.save_order(
            workspace.id, ["pl2", "pl1"]
        )

        prefs = (
            PlaylistPreferenceService
            .get_workspace_preferences(workspace.id)
        )
        assert prefs["pl2"].sort_order == 0
        assert prefs["pl1"].sort_order == 1

    def test_preserves_hidden_pinned(
        self, app_ctx, workspace
    ):
        """Should not reset hidden/pinned on reorder."""
        pref = PlaylistPreference(
            workspace_id=workspace.id,
            spotify_playlist_id="pl1",
            sort_order=0,
            is_hidden=True,
            is_pinned=True,
        )
        db.session.add(pref)
        db.session.commit()

        PlaylistPreferenceService.save_order(
            workspace.id, ["pl1"]
        )

        prefs = (
            PlaylistPreferenceService
            .get_workspace_preferences(workspace.id)
        )
        assert prefs["pl1"].is_hidden is True
        assert prefs["pl1"].is_pinned is True

    def test_returns_count(self, app_ctx, workspace):
        """Should return number of updated/created."""
        count = PlaylistPreferenceService.save_order(
            workspace.id, ["a", "b", "c", "d"]
        )
        assert count == 4

    def test_sequential_ordering(
        self, app_ctx, workspace
    ):
        """Sort orders should be sequential 0..N-1."""
        PlaylistPreferenceService.save_order(
            workspace.id,
            ["z", "y", "x", "w", "v"],
        )
        prefs = (
            PlaylistPreferenceService
            .get_workspace_preferences(workspace.id)
        )
        orders = sorted(
            p.sort_order for p in prefs.values()
        )
        assert orders == [0, 1, 2, 3, 4]


class TestToggleHidden:
    """Tests for toggle_hidden."""

    def test_creates_on_first_toggle(
        self, app_ctx, workspace
    ):
        """Should create pref and set hidden=True."""
        result = (
            PlaylistPreferenceService.toggle_hidden(
                workspace.id, "pl1"
            )
        )
        assert result is True

        pref = (
            PlaylistPreferenceService.get_workspace_preferences(
                workspace.id
            ).get("pl1")
        )
        assert pref is not None
        assert pref.is_hidden is True

    def test_toggles_both_directions(
        self, app_ctx, workspace
    ):
        """Should toggle True -> False."""
        PlaylistPreferenceService.toggle_hidden(
            workspace.id, "pl1"
        )
        result = (
            PlaylistPreferenceService.toggle_hidden(
                workspace.id, "pl1"
            )
        )
        assert result is False

    def test_returns_new_value(
        self, app_ctx, workspace
    ):
        """Return value should be the new is_hidden."""
        r1 = PlaylistPreferenceService.toggle_hidden(
            workspace.id, "pl1"
        )
        assert r1 is True
        r2 = PlaylistPreferenceService.toggle_hidden(
            workspace.id, "pl1"
        )
        assert r2 is False

    def test_isolated_per_user(
        self, app_ctx, workspace, other_user
    ):
        """Hiding for user A should not affect user B."""
        PlaylistPreferenceService.toggle_hidden(
            workspace.id, "pl1"
        )
        pref = (
            PlaylistPreferenceService.get_workspace_preferences(
                other_user.id
            ).get("pl1")
        )
        assert pref is None


class TestTogglePinned:
    """Tests for toggle_pinned."""

    def test_creates_on_first_toggle(
        self, app_ctx, workspace
    ):
        """Should create pref and set pinned=True."""
        result = (
            PlaylistPreferenceService.toggle_pinned(
                workspace.id, "pl1"
            )
        )
        assert result is True

    def test_toggles_both_directions(
        self, app_ctx, workspace
    ):
        """Should toggle True -> False."""
        PlaylistPreferenceService.toggle_pinned(
            workspace.id, "pl1"
        )
        result = (
            PlaylistPreferenceService.toggle_pinned(
                workspace.id, "pl1"
            )
        )
        assert result is False

    def test_returns_new_value(
        self, app_ctx, workspace
    ):
        """Return value should be the new is_pinned."""
        r1 = PlaylistPreferenceService.toggle_pinned(
            workspace.id, "pl1"
        )
        assert r1 is True


class TestResetPreferences:
    """Tests for reset_preferences."""

    def test_deletes_all(self, app_ctx, workspace):
        """Should delete all prefs for user."""
        PlaylistPreferenceService.save_order(
            workspace.id, ["pl1", "pl2", "pl3"]
        )
        count = (
            PlaylistPreferenceService
            .reset_preferences(workspace.id)
        )
        assert count == 3

        prefs = (
            PlaylistPreferenceService
            .get_workspace_preferences(workspace.id)
        )
        assert prefs == {}

    def test_returns_count(self, app_ctx, workspace):
        """Should return number deleted."""
        PlaylistPreferenceService.save_order(
            workspace.id, ["a", "b"]
        )
        count = (
            PlaylistPreferenceService
            .reset_preferences(workspace.id)
        )
        assert count == 2

    def test_doesnt_affect_other_users(
        self, app_ctx, workspace, other_user
    ):
        """Reset for user A should not affect user B."""
        PlaylistPreferenceService.save_order(
            workspace.id, ["pl1"]
        )
        PlaylistPreferenceService.save_order(
            other_user.id, ["pl2"]
        )

        PlaylistPreferenceService.reset_preferences(
            workspace.id
        )

        prefs = (
            PlaylistPreferenceService
            .get_workspace_preferences(other_user.id)
        )
        assert "pl2" in prefs

    def test_returns_zero_when_empty(
        self, app_ctx, workspace
    ):
        """Should return 0 when no prefs exist."""
        count = (
            PlaylistPreferenceService
            .reset_preferences(workspace.id)
        )
        assert count == 0


class TestShuffleMethods:
    """A playlist can remember its own shuffle method."""

    def test_each_playlist_saves_replaces_and_clears_its_own(self, workspace, other_user):
        service = PlaylistPreferenceService
        spacing = {"algorithm": "ArtistSpacingShuffle", "params": {"min_spacing": 4}}
        basic = {"algorithm": "BasicShuffle", "params": {"keep_first": 2}}
        service.save_shuffle_method(workspace.id, "workout", **basic)
        service.save_shuffle_method(workspace.id, "workout", **spacing)
        service.save_shuffle_method(workspace.id, "quiet", **basic)
        service.save_shuffle_method(other_user.id, "workout", **basic)
        assert service.get_shuffle_methods(workspace.id) == {"workout": spacing, "quiet": basic}

        for _ in range(2):
            service.clear_shuffle_method(workspace.id, "workout")
        assert service.get_shuffle_methods(workspace.id) == {"quiet": basic}
        assert service.get_shuffle_methods(other_user.id) == {"workout": basic}

    def test_the_order_of_the_library_and_its_reset_leave_methods_alone(self, workspace):
        service = PlaylistPreferenceService
        service.save_order(workspace.id, ["b", "a"])
        service.save_shuffle_method(workspace.id, "c", "BasicShuffle", {"keep_first": 1})
        assert set(service.get_workspace_preferences(workspace.id)) == {"a", "b"}
        assert service.reset_preferences(workspace.id) == 2
        assert set(service.get_shuffle_methods(workspace.id)) == {"c"}

    @pytest.mark.parametrize("algorithm, params, read", [
        ("RetiredShuffle", {"keep_first": 3}, {}),
        ("BalancedShuffle", {"keep_first": 3, "section_count": 99, "retired": 1},
         {"mix": {"algorithm": "BalancedShuffle", "params": {"keep_first": 3}}}),
    ])
    def test_what_no_longer_exists_is_not_read_but_stays_stored(self, workspace, algorithm, params, read):
        db.session.add(PlaylistShuffleMethod(
            workspace_id=workspace.id, spotify_playlist_id="mix", algorithm=algorithm, params=params,
        ))
        db.session.commit()
        assert PlaylistPreferenceService.get_shuffle_methods(workspace.id) == read
        assert PlaylistShuffleMethod.query.one().params == params


class TestApplyPreferences:
    """Tests for apply_preferences (3-tuple return)."""

    def test_favorites_separated(
        self, app_ctx, workspace
    ):
        """Pinned playlists should appear in favorites."""
        playlists = [
            {"id": "pl1", "name": "A"},
            {"id": "pl2", "name": "B"},
            {"id": "pl3", "name": "C"},
        ]

        PlaylistPreferenceService.toggle_pinned(
            workspace.id, "pl3"
        )
        PlaylistPreferenceService.save_order(
            workspace.id, ["pl1", "pl2", "pl3"]
        )

        prefs = (
            PlaylistPreferenceService
            .get_workspace_preferences(workspace.id)
        )
        favorites, regular, hidden = (
            PlaylistPreferenceService
            .apply_preferences(playlists, prefs)
        )

        assert len(favorites) == 1
        assert favorites[0]["id"] == "pl3"
        assert len(regular) == 2
        assert "pl3" not in [p["id"] for p in regular]

    def test_hidden_excluded(self, app_ctx, workspace):
        """Hidden playlists not in visible lists."""
        playlists = [
            {"id": "pl1", "name": "A"},
            {"id": "pl2", "name": "B"},
        ]

        PlaylistPreferenceService.toggle_hidden(
            workspace.id, "pl2"
        )
        prefs = (
            PlaylistPreferenceService
            .get_workspace_preferences(workspace.id)
        )
        favorites, regular, hidden = (
            PlaylistPreferenceService
            .apply_preferences(playlists, prefs)
        )

        assert len(favorites) == 0
        assert len(regular) == 1
        assert regular[0]["id"] == "pl1"
        assert len(hidden) == 1
        assert hidden[0]["id"] == "pl2"

    def test_unknown_at_end(self, app_ctx, workspace):
        """Playlists without prefs appear after known."""
        playlists = [
            {"id": "pl1", "name": "A"},
            {"id": "pl2", "name": "B"},
            {"id": "pl3", "name": "C"},
        ]

        PlaylistPreferenceService.save_order(
            workspace.id, ["pl1"]
        )
        prefs = (
            PlaylistPreferenceService
            .get_workspace_preferences(workspace.id)
        )
        favorites, regular, hidden = (
            PlaylistPreferenceService
            .apply_preferences(playlists, prefs)
        )

        assert regular[0]["id"] == "pl1"
        assert regular[1]["id"] == "pl2"
        assert regular[2]["id"] == "pl3"

    def test_sort_order_respected(
        self, app_ctx, workspace
    ):
        """Sort order should determine position."""
        playlists = [
            {"id": "pl1", "name": "A"},
            {"id": "pl2", "name": "B"},
            {"id": "pl3", "name": "C"},
        ]

        PlaylistPreferenceService.save_order(
            workspace.id, ["pl3", "pl1", "pl2"]
        )
        prefs = (
            PlaylistPreferenceService
            .get_workspace_preferences(workspace.id)
        )
        favorites, regular, hidden = (
            PlaylistPreferenceService
            .apply_preferences(playlists, prefs)
        )

        ids = [p["id"] for p in regular]
        assert ids == ["pl3", "pl1", "pl2"]

    def test_empty_prefs_returns_original(self):
        """Empty prefs returns empty favorites."""
        playlists = [
            {"id": "pl1"},
            {"id": "pl2"},
        ]
        favorites, regular, hidden = (
            PlaylistPreferenceService
            .apply_preferences(playlists, {})
        )
        assert len(favorites) == 0
        assert len(regular) == 2
        assert len(hidden) == 0

    def test_hidden_pinned_goes_to_hidden(
        self, app_ctx, workspace
    ):
        """A playlist that is both pinned and hidden
        should go to hidden, not favorites."""
        playlists = [
            {"id": "pl1", "name": "A"},
        ]

        PlaylistPreferenceService.toggle_pinned(
            workspace.id, "pl1"
        )
        PlaylistPreferenceService.toggle_hidden(
            workspace.id, "pl1"
        )
        prefs = (
            PlaylistPreferenceService
            .get_workspace_preferences(workspace.id)
        )
        favorites, regular, hidden = (
            PlaylistPreferenceService
            .apply_preferences(playlists, prefs)
        )

        assert len(favorites) == 0
        assert len(regular) == 0
        assert len(hidden) == 1
        assert hidden[0]["id"] == "pl1"

    def test_multiple_favorites_sorted(
        self, app_ctx, workspace
    ):
        """Multiple favorites should be sorted by
        sort_order."""
        playlists = [
            {"id": "pl1", "name": "A"},
            {"id": "pl2", "name": "B"},
            {"id": "pl3", "name": "C"},
        ]

        PlaylistPreferenceService.toggle_pinned(
            workspace.id, "pl1"
        )
        PlaylistPreferenceService.toggle_pinned(
            workspace.id, "pl3"
        )
        PlaylistPreferenceService.save_order(
            workspace.id, ["pl3", "pl1", "pl2"]
        )

        prefs = (
            PlaylistPreferenceService
            .get_workspace_preferences(workspace.id)
        )
        favorites, regular, hidden = (
            PlaylistPreferenceService
            .apply_preferences(playlists, prefs)
        )

        assert len(favorites) == 2
        assert favorites[0]["id"] == "pl3"
        assert favorites[1]["id"] == "pl1"
        assert len(regular) == 1
        assert regular[0]["id"] == "pl2"
