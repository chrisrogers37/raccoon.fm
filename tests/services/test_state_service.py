"""
Tests for StateService.

Tests cover playlist state history management, undo/redo functionality.
"""


import pytest

from raccoon.services import (
    PLAYLIST_STATES_KEY,
    AlreadyAtOriginalError,
    NoHistoryError,
    PlaylistState,
    StateError,
    StateService,
)
from tests.mutable_spotify import uri


class TestPlaylistStateDataclass:
    """Tests for PlaylistState dataclass."""

    def test_to_dict(self):
        """Should convert to dictionary."""
        state = PlaylistState(
            states=[['uri1', 'uri2'], ['uri2', 'uri1']],
            current_index=1
        )

        result = state.to_dict()

        assert result == {
            'states': [['uri1', 'uri2'], ['uri2', 'uri1']],
            'current_index': 1
        }

    def test_from_dict(self):
        """Should create from dictionary."""
        data = {
            'states': [['uri1', 'uri2'], ['uri2', 'uri1']],
            'current_index': 1
        }

        state = PlaylistState.from_dict(data)

        assert state.states == [['uri1', 'uri2'], ['uri2', 'uri1']]
        assert state.current_index == 1

    def test_from_dict_with_missing_keys(self):
        """Should handle missing keys with defaults."""
        data = {}

        state = PlaylistState.from_dict(data)

        assert state.states == []
        assert state.current_index == 0


class TestStateServiceInitializeSession:
    """Tests for initialize_session method."""

    def test_initialize_session_creates_key(self, mock_session):
        """Should create playlist_states key if missing."""
        assert PLAYLIST_STATES_KEY not in mock_session

        StateService.initialize_session(mock_session)

        assert PLAYLIST_STATES_KEY in mock_session
        assert mock_session[PLAYLIST_STATES_KEY] == {}

    def test_initialize_session_preserves_existing(self, mock_session):
        """Should not overwrite existing playlist_states."""
        mock_session[PLAYLIST_STATES_KEY] = {'existing': 'data'}

        StateService.initialize_session(mock_session)

        assert mock_session[PLAYLIST_STATES_KEY] == {'existing': 'data'}


class TestStateServiceGetPlaylistState:
    """Tests for get_playlist_state method."""

    def test_get_playlist_state_exists(self, session_with_state):
        """Should return PlaylistState when it exists."""
        state = StateService.get_playlist_state(session_with_state, 'playlist123')

        assert isinstance(state, PlaylistState)
        assert state.current_index == 1
        assert len(state.states) == 2

    def test_get_playlist_state_not_exists(self, mock_session):
        """Should return None when playlist not in session."""
        StateService.initialize_session(mock_session)

        state = StateService.get_playlist_state(mock_session, 'nonexistent')

        assert state is None

    def test_get_playlist_state_initializes_session(self, mock_session):
        """Should initialize session if needed."""
        state = StateService.get_playlist_state(mock_session, 'playlist123')

        assert PLAYLIST_STATES_KEY in mock_session
        assert state is None


class TestStateServiceGetCurrentUris:
    """Tests for get_current_uris method."""

    def test_get_current_uris_returns_current_state(self, session_with_state, sample_track_uris):
        """Should return URIs at current index."""
        # Current index is 1, which is reversed
        result = StateService.get_current_uris(session_with_state, 'playlist123')

        assert result == sample_track_uris[::-1]

    def test_get_current_uris_no_state(self, mock_session):
        """Should return None when no state exists."""
        result = StateService.get_current_uris(mock_session, 'nonexistent')

        assert result is None


class TestStateServiceInitializePlaylistState:
    """Tests for initialize_playlist_state method."""

    def test_initialize_playlist_state_creates_state(self, mock_session, sample_track_uris):
        """Should create new state with initial URIs."""
        state = StateService.initialize_playlist_state(
            mock_session, 'new_playlist', sample_track_uris
        )

        assert isinstance(state, PlaylistState)
        assert state.states == [sample_track_uris]
        assert state.current_index == 0

    def test_initialize_playlist_state_saves_to_session(self, mock_session, sample_track_uris):
        """Should save state to session."""
        StateService.initialize_playlist_state(mock_session, 'new_playlist', sample_track_uris)

        assert 'new_playlist' in mock_session[PLAYLIST_STATES_KEY]
        assert mock_session.modified is True

    def test_initialize_playlist_state_empty_uris(self, mock_session):
        """Should handle empty URI list."""
        state = StateService.initialize_playlist_state(mock_session, 'empty_playlist', [])

        assert state.states == [[]]
        assert state.current_index == 0


class TestStateServiceRecordNewState:
    """Tests for record_new_state method."""

    def test_record_new_state_appends_state(self, session_with_state):
        """Should append new state and increment index."""
        new_uris = ['new1', 'new2', 'new3']

        state = StateService.record_new_state(session_with_state, 'playlist123', new_uris)

        assert len(state.states) == 3
        assert state.states[-1] == new_uris
        assert state.current_index == 2

    def test_record_new_state_truncates_future(self, mock_session, sample_track_uris):
        """Should truncate future states when recording after undo."""
        # Set up state with 3 states, current at index 1 (after undo)
        mock_session[PLAYLIST_STATES_KEY] = {
            'playlist123': {
                'states': [
                    sample_track_uris,
                    sample_track_uris[::-1],
                    ['future', 'state']  # This should be truncated
                ],
                'current_index': 1
            }
        }

        new_uris = ['brand', 'new']
        state = StateService.record_new_state(mock_session, 'playlist123', new_uris)

        assert len(state.states) == 3  # Original, reversed, new (future truncated)
        assert state.states[-1] == new_uris
        assert state.current_index == 2

    def test_record_new_state_sets_modified_flag(self, session_with_state):
        """Should set session.modified to True."""
        StateService.record_new_state(session_with_state, 'playlist123', ['new'])

        assert session_with_state.modified is True

    def test_record_new_state_no_existing_state(self, mock_session):
        """Should raise StateError when no existing state."""
        StateService.initialize_session(mock_session)

        with pytest.raises(StateError) as exc_info:
            StateService.record_new_state(mock_session, 'nonexistent', ['uri'])
        assert "No existing state" in str(exc_info.value)


class TestStateServiceCanUndo:
    """Tests for can_undo method."""

    def test_can_undo_true_when_not_at_original(self, session_with_state):
        """Should return True when current_index > 0."""
        result = StateService.can_undo(session_with_state, 'playlist123')

        assert result is True

    def test_can_undo_false_when_at_original(self, mock_session, sample_track_uris):
        """Should return False when at original state (index 0)."""
        StateService.initialize_playlist_state(mock_session, 'playlist123', sample_track_uris)

        result = StateService.can_undo(mock_session, 'playlist123')

        assert result is False

    def test_can_undo_false_when_no_state(self, mock_session):
        """Should return False when no state exists."""
        result = StateService.can_undo(mock_session, 'nonexistent')

        assert result is False


class TestStateServiceUndo:
    """Tests for undo method."""

    def test_undo_returns_previous_uris(self, session_with_state, sample_track_uris):
        """Should return URIs from previous state."""
        result = StateService.undo(session_with_state, 'playlist123')

        # Previous state is the original (index 0)
        assert result == sample_track_uris

    def test_undo_decrements_index(self, session_with_state):
        """Should decrement current_index."""
        StateService.undo(session_with_state, 'playlist123')

        state = StateService.get_playlist_state(session_with_state, 'playlist123')
        assert state.current_index == 0

    def test_undo_sets_modified_flag(self, session_with_state):
        """Should set session.modified to True."""
        StateService.undo(session_with_state, 'playlist123')

        assert session_with_state.modified is True

    def test_undo_raises_no_history_error(self, mock_session):
        """Should raise NoHistoryError when no state exists."""
        StateService.initialize_session(mock_session)

        with pytest.raises(NoHistoryError) as exc_info:
            StateService.undo(mock_session, 'nonexistent')
        assert "No state history" in str(exc_info.value)

    def test_undo_raises_already_at_original(self, mock_session, sample_track_uris):
        """Should raise AlreadyAtOriginalError when at index 0."""
        StateService.initialize_playlist_state(mock_session, 'playlist123', sample_track_uris)

        with pytest.raises(AlreadyAtOriginalError) as exc_info:
            StateService.undo(mock_session, 'playlist123')
        assert "Already at original state" in str(exc_info.value)


class TestStateServiceEnsurePlaylistInitialized:
    """Tests for ensure_playlist_initialized method."""

    def test_ensure_initialized_creates_new(self, mock_session, sample_track_uris):
        """Should create new state if not exists."""
        state = StateService.ensure_playlist_initialized(
            mock_session, 'new_playlist', sample_track_uris
        )

        assert isinstance(state, PlaylistState)
        assert state.states == [sample_track_uris]
        assert state.current_index == 0

    def test_ensure_initialized_returns_existing(self, session_with_state, sample_track_uris):
        """Should return existing state if exists."""
        state = StateService.ensure_playlist_initialized(
            session_with_state, 'playlist123', ['should', 'be', 'ignored']
        )

        # Should have existing 2 states, not new ones
        assert len(state.states) == 2
        assert state.current_index == 1


class TestStateServiceIntegration:
    """Integration tests for complete undo/redo workflows."""

    def test_full_shuffle_undo_workflow(self, mock_session):
        """Test complete workflow: init -> shuffle -> shuffle -> undo -> undo."""
        playlist_id = 'test_playlist'
        original = ['a', 'b', 'c']
        shuffle1 = ['c', 'a', 'b']
        shuffle2 = ['b', 'c', 'a']

        # Initialize
        StateService.ensure_playlist_initialized(mock_session, playlist_id, original)
        assert StateService.can_undo(mock_session, playlist_id) is False

        # First shuffle
        StateService.record_new_state(mock_session, playlist_id, shuffle1)
        assert StateService.can_undo(mock_session, playlist_id) is True
        assert StateService.get_current_uris(mock_session, playlist_id) == shuffle1

        # Second shuffle
        StateService.record_new_state(mock_session, playlist_id, shuffle2)
        assert StateService.get_current_uris(mock_session, playlist_id) == shuffle2

        # Undo first time (back to shuffle1)
        result = StateService.undo(mock_session, playlist_id)
        assert result == shuffle1
        assert StateService.get_current_uris(mock_session, playlist_id) == shuffle1

        # Undo second time (back to original)
        result = StateService.undo(mock_session, playlist_id)
        assert result == original
        assert StateService.can_undo(mock_session, playlist_id) is False

    def test_shuffle_after_undo_truncates_future(self, mock_session):
        """Test that shuffling after undo removes future states."""
        playlist_id = 'test_playlist'
        original = ['a', 'b', 'c']
        shuffle1 = ['c', 'a', 'b']
        shuffle2 = ['b', 'c', 'a']
        new_shuffle = ['a', 'c', 'b']

        # Init -> shuffle -> shuffle
        StateService.ensure_playlist_initialized(mock_session, playlist_id, original)
        StateService.record_new_state(mock_session, playlist_id, shuffle1)
        StateService.record_new_state(mock_session, playlist_id, shuffle2)

        # Undo once
        StateService.undo(mock_session, playlist_id)

        # New shuffle (should truncate shuffle2)
        StateService.record_new_state(mock_session, playlist_id, new_shuffle)

        state = StateService.get_playlist_state(mock_session, playlist_id)
        assert len(state.states) == 3  # original, shuffle1, new_shuffle
        assert state.states[-1] == new_shuffle
        assert shuffle2 not in state.states


class TestVerifiedHistory:
    def test_peek_missing_does_not_initialize_session(self):
        from flask.sessions import SecureCookieSession

        session = SecureCookieSession()
        with pytest.raises(NoHistoryError):
            StateService.peek_undo(session, "target")
        assert session == {}
        assert session.modified is False

    def test_selection_copies_lists_and_confirmation_advances_once(self):
        from flask.sessions import SecureCookieSession

        from raccoon.services.state_service import StaleHistoryError

        session = SecureCookieSession({"playlist_states": {"target": {
            "states": [["a", "a"], ["b"], ["c"]], "current_index": 2,
        }}})
        selection = StateService.peek_undo(session, "target")
        assert selection.desired_uris == ("b",)
        assert session.modified is False
        confirmed = StateService.confirm_undo(session, "target", selection)
        assert confirmed.current_index == 1
        with pytest.raises(StaleHistoryError):
            StateService.confirm_undo(session, "target", selection)
        assert session["playlist_states"]["target"]["current_index"] == 1
        confirmed.states[0].append("outside")
        assert session["playlist_states"]["target"]["states"][0] == ["a", "a"]

    def test_selection_change_rejected_even_when_index_is_unchanged(self):
        from flask.sessions import SecureCookieSession

        from raccoon.services.state_service import StaleHistoryError

        session = SecureCookieSession({"playlist_states": {"target": {
            "states": [["a"], ["b"]], "current_index": 1,
        }}})
        selection = StateService.peek_undo(session, "target")
        session["playlist_states"]["target"]["states"][0] = ["changed"]
        assert selection.desired_uris == ("a",)
        with pytest.raises(StaleHistoryError):
            StateService.assert_undo_selection(session, "target", selection)

    def test_actual_before_and_after_replace_redo_without_aliasing(self):
        from flask.sessions import SecureCookieSession

        session = SecureCookieSession({"playlist_states": {"target": {
            "states": [["a"], ["b"], ["redo"]], "current_index": 1,
        }, "other": {"states": [["unrelated"]], "current_index": 0}}})
        actual, desired = ["external"], ["new"]
        state = StateService.record_verified_change(session, "target", before_uris=actual, after_uris=desired)
        actual.append("mutated")
        desired.append("mutated")
        assert state.to_dict() == {"states": [["a"], ["b"], ["external"], ["new"]], "current_index": 3}
        assert session["playlist_states"]["other"]["states"] == [["unrelated"]]

    def test_no_duplicate_verified_history(self):
        from flask.sessions import SecureCookieSession

        session = SecureCookieSession()
        StateService.record_verified_change(session, "target", before_uris=["a"], after_uris=["b"])
        state = StateService.record_verified_change(session, "target", before_uris=["b"], after_uris=["b"])
        assert state.to_dict() == {"states": [["a"], ["b"]], "current_index": 1}


class TestHistoryDepth:
    """A playlist's history keeps its 100 most recent states."""

    @staticmethod
    def _state(number):
        return [uri(number)]

    def _history(self, count):
        from flask.sessions import SecureCookieSession

        return SecureCookieSession({PLAYLIST_STATES_KEY: {"target": {
            "states": [self._state(number) for number in range(count)], "current_index": count - 1,
        }}})

    def test_a_new_state_at_the_limit_drops_the_oldest(self):
        session = self._history(100)
        state = StateService.record_new_state(session, "target", self._state(100))
        assert state.states == [self._state(number) for number in range(1, 101)]
        assert state.current_index == 99
        assert session[PLAYLIST_STATES_KEY]["target"] == state.to_dict()

    def test_a_new_state_below_the_limit_keeps_every_state(self):
        session = self._history(99)
        state = StateService.record_new_state(session, "target", self._state(99))
        assert state.states == [self._state(number) for number in range(100)]
        assert state.current_index == 99

    def test_a_verified_change_at_the_limit_drops_the_oldest(self):
        session = self._history(99)
        state = StateService.record_verified_change(
            session, "target", before_uris=self._state(500), after_uris=self._state(501),
        )
        assert state.states == [self._state(number) for number in range(1, 99)] + [
            self._state(500), self._state(501),
        ]
        assert state.current_index == 99
        assert session[PLAYLIST_STATES_KEY]["target"] == state.to_dict()

    def test_a_verified_change_below_the_limit_keeps_every_state(self):
        session = self._history(98)
        state = StateService.record_verified_change(
            session, "target", before_uris=self._state(500), after_uris=self._state(501),
        )
        assert len(state.states) == 100
        assert state.states[0] == self._state(0)
        assert state.current_index == 99

    def test_undo_still_walks_back_over_a_full_history(self):
        session = self._history(100)
        StateService.record_new_state(session, "target", self._state(100))
        selection = StateService.peek_undo(session, "target")
        assert list(selection.desired_uris) == self._state(99)
        assert StateService.confirm_undo(session, "target", selection).current_index == 98


class TestHistoryUriBudget:
    """One playlist's history holds at most a fixed number of track URIs."""

    BUDGET = 25_000

    @staticmethod
    def _state(number, size):
        return [uri(number)] * size

    def _entry(self, *sizes):
        return {"states": [self._state(n, size) for n, size in enumerate(sizes)], "current_index": len(sizes) - 1}

    @staticmethod
    def _session(**entries):
        from flask.sessions import SecureCookieSession

        return SecureCookieSession({PLAYLIST_STATES_KEY: entries})

    def test_a_new_state_past_the_budget_drops_the_oldest(self):
        fifth = self.BUDGET // 5
        session = self._session(current=self._entry(fifth, fifth, fifth, fifth, fifth))
        state = StateService.record_new_state(session, "current", self._state(9, fifth))
        assert [uris[0] for uris in state.states] == [self._state(n, 1)[0] for n in (1, 2, 3, 4, 9)]
        assert state.current_index == 4
        assert session[PLAYLIST_STATES_KEY]["current"] == state.to_dict()

    def test_a_new_state_at_the_budget_keeps_every_state(self):
        fifth = self.BUDGET // 5
        session = self._session(current=self._entry(fifth, fifth, fifth, fifth))
        state = StateService.record_new_state(session, "current", self._state(9, fifth))
        assert len(state.states) == 5
        assert state.current_index == 4

    def test_a_verified_change_past_the_budget_drops_the_oldest(self):
        fifth = self.BUDGET // 5
        session = self._session(current=self._entry(fifth, fifth, fifth, fifth))
        state = StateService.record_verified_change(
            session, "current", before_uris=self._state(8, fifth), after_uris=self._state(9, fifth),
        )
        assert [uris[0] for uris in state.states] == [self._state(n, 1)[0] for n in (1, 2, 3, 8, 9)]
        assert state.current_index == 4

    def test_a_change_never_drops_another_playlists_history(self):
        # Two playlists changed by one operation: each within the budget, together past it.
        half = self.BUDGET // 2
        session = self._session(archive=self._entry(half, half))
        StateService.record_verified_change(
            session, "target", before_uris=self._state(7, half // 2), after_uris=self._state(8, half // 2),
        )
        assert session[PLAYLIST_STATES_KEY]["archive"] == self._entry(half, half)
        assert len(session[PLAYLIST_STATES_KEY]["target"]["states"]) == 2

    def test_the_current_state_stays_even_past_the_budget(self):
        session = self._session(current=self._entry(10))
        state = StateService.record_new_state(session, "current", self._state(9, self.BUDGET + 1))
        assert [len(uris) for uris in state.states] == [self.BUDGET + 1]
        assert state.current_index == 0

    @pytest.mark.parametrize("method", ["undo", "confirm_undo"])
    @pytest.mark.parametrize(
        "current_index,state_size,expected_slice",
        [
            (1, 251, (0, 99)),
            (58, 251, (0, 99)),
            (119, 251, (20, 119)),
            (119, 1, (19, 119)),
        ],
    )
    def test_undo_bounds_legacy_history_and_preserves_the_selected_revision(
        self, method, current_index, state_size, expected_slice,
    ):
        legacy_states = [self._state(n, state_size) for n in range(120)]
        session = self._session(current={"states": legacy_states, "current_index": current_index})
        previous_index = current_index - 1
        if method == "undo":
            assert StateService.undo(session, "current") == legacy_states[previous_index]
        else:
            selection = StateService.peek_undo(session, "current")
            assert list(selection.desired_uris) == legacy_states[previous_index]
            StateService.confirm_undo(session, "current", selection)

        start, end = expected_slice
        assert session[PLAYLIST_STATES_KEY]["current"] == {
            "states": legacy_states[start:end], "current_index": previous_index - start,
        }
        assert StateService.get_current_uris(session, "current") == legacy_states[previous_index]
        if previous_index > start:
            next_undo = StateService.peek_undo(session, "current")
            assert list(next_undo.desired_uris) == legacy_states[previous_index - 1]
        else:
            assert not StateService.can_undo(session, "current")

    def test_verified_no_change_still_bounds_legacy_history(self):
        legacy_states = [self._state(n, 251) for n in range(120)]
        session = self._session(current={"states": legacy_states, "current_index": 60})
        current = legacy_states[60]

        state = StateService.record_verified_change(session, "current", before_uris=current, after_uris=current)

        assert state.states == legacy_states[:99]
        assert state.current_index == 60
        assert session[PLAYLIST_STATES_KEY]["current"] == state.to_dict()

    def test_new_state_branches_from_legacy_undo_position_and_bounds_history(self):
        legacy_states = [self._state(n, 251) for n in range(120)]
        session = self._session(current={"states": legacy_states, "current_index": 110})
        replacement = self._state(120, 251)

        state = StateService.record_new_state(session, "current", replacement)

        assert state.states == legacy_states[13:111] + [replacement]
        assert state.current_index == 98
        assert session[PLAYLIST_STATES_KEY]["current"] == state.to_dict()
