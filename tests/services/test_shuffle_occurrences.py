"""Occurrence-specific pins: duplicates of one URI are distinct rows."""

import pytest

from raccoon.services.shuffle_service import ShuffleService
from raccoon.shuffle_algorithms.utils import assign_occurrence_sources

DUP = "spotify:track:dup"


def _track(name, uri, added_at):
    return {"name": name, "uri": uri, "added_at": added_at}


# Synthetic baseline [K, O, H, I, N]: O (older) and N (newer) share one URI.
BASELINE = [
    _track("K", "spotify:track:k", "2024-05-01T00:00:00Z"),
    _track("O", DUP, "2020-01-01T00:00:00Z"),
    _track("H", "spotify:track:h", "2024-04-01T00:00:00Z"),
    _track("I", "spotify:track:i", "2024-03-01T00:00:00Z"),
    _track("N", DUP, "2024-06-01T00:00:00Z"),
]


def _names(tracks, sources):
    return [tracks[i]["name"] for i in sources]


def test_pinned_original_duplicate_stays_and_new_copy_goes_first():
    result = ShuffleService.execute_occurrences(
        "NewestFirstShuffle", BASELINE, {"jitter": 1}, locked_positions={1: DUP},
    )
    assert _names(BASELINE, result.sources) == ["N", "O", "K", "H", "I"]
    assert result.uris == [DUP, DUP, "spotify:track:k", "spotify:track:h", "spotify:track:i"]


def test_pin_on_the_newer_copy_keeps_that_copy_in_its_slot():
    result = ShuffleService.execute_occurrences(
        "NewestFirstShuffle", BASELINE, {"jitter": 1}, locked_positions={4: DUP},
    )
    assert result.sources[4] == 4
    assert sorted(result.sources) == [0, 1, 2, 3, 4]


def test_unpinned_duplicates_follow_the_algorithms_own_occurrence_order():
    result = ShuffleService.execute_occurrences("NewestFirstShuffle", BASELINE, {"jitter": 1})
    assert _names(BASELINE, result.sources) == ["N", "K", "H", "I", "O"]


def test_execute_still_returns_plain_uris():
    uris = ShuffleService.execute(
        "NewestFirstShuffle", BASELINE, {"jitter": 1}, locked_positions={1: DUP},
    )
    assert uris == [DUP, DUP, "spotify:track:k", "spotify:track:h", "spotify:track:i"]


def test_stale_pin_uri_is_not_honoured_on_another_copy():
    # Slot 2 holds H, so a pin saying "dup at 2" is dropped, not moved to a copy.
    result = ShuffleService.execute_occurrences(
        "NewestFirstShuffle", BASELINE, {"jitter": 1}, locked_positions={2: DUP},
    )
    assert _names(BASELINE, result.sources) == ["N", "K", "H", "I", "O"]


def test_assignment_is_stable_for_algorithms_without_occurrence_order():
    tracks = [_track("a", DUP, None), _track("b", "spotify:track:x", None), _track("c", DUP, None)]
    assert assign_occurrence_sources(tracks, [DUP, "spotify:track:x", DUP]) == [0, 1, 2]
    assert assign_occurrence_sources(tracks, ["spotify:track:x", DUP, DUP]) == [1, 0, 2]


def test_assignment_rejects_a_result_that_is_not_a_permutation():
    tracks = [_track("a", DUP, None), _track("b", "spotify:track:x", None)]
    with pytest.raises(ValueError):
        assign_occurrence_sources(tracks, [DUP, DUP])


@pytest.mark.parametrize("algorithm", ["BasicShuffle", "NewestFirstShuffle"])
@pytest.mark.parametrize("with_pin", [False, True])
def test_uri_less_rows_preserve_supported_tracks_and_original_source_indices(algorithm, with_pin):
    tracks = [BASELINE[0], {"name": "Unavailable"}, BASELINE[1], BASELINE[4]]
    result = ShuffleService.execute_occurrences(
        algorithm, tracks, locked_positions={2: DUP} if with_pin else {},
    )
    assert sorted(result.sources) == [0, 2, 3]
    assert result.uris == [tracks[i]["uri"] for i in result.sources]
    if with_pin:
        assert result.sources[2] == 2
