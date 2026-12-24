"""In-place moves keep each row's added_at; verification sees duplicate swaps."""

import itertools

import pytest

from raccoon.services.occurrence_moves import (
    fingerprints,
    plan_moves,
    plan_ranges,
    positional_save_fits_budget,
    range_move_count,
    verify_occurrences,
)

ROWS = [("K", "2024-05"), ("O", "2020-01"), ("H", "2024-04"), ("I", "2024-03"), ("N", "2024-06")]


def apply_moves(rows, moves):
    """Apply ``plan_moves`` output the way Spotify does, for checking."""
    rows = list(rows)
    for start, before in moves:
        row = rows.pop(start)
        rows.insert(before - 1 if before > start else before, row)
    return rows


def test_fixture_moves_the_new_copy_first_and_keeps_the_pinned_original():
    sources = [4, 1, 0, 2, 3]  # [N, O, K, H, I]
    moves = plan_moves(sources)
    assert [ROWS[i][0] for i in sources] == ["N", "O", "K", "H", "I"]
    assert apply_moves(ROWS, moves) == [ROWS[i] for i in sources]
    assert moves == [(4, 0), (2, 1)]  # N to the front, then O back to slot 1


@pytest.mark.parametrize("sources", list(itertools.permutations(range(5))))
def test_every_permutation_is_reached_by_moves(sources):
    moves = plan_moves(sources)
    longest_increasing = max(
        len(subsequence)
        for size in range(len(sources) + 1)
        for subsequence in itertools.combinations(sources, size)
        if subsequence == tuple(sorted(subsequence))
    )
    assert len(moves) == len(sources) - longest_increasing
    assert apply_moves(ROWS, moves) == [ROWS[i] for i in sources]


def test_identity_needs_no_moves():
    assert plan_moves([0, 1, 2]) == []


def test_one_move_can_relocate_the_first_row_to_the_end():
    size = 3_000
    sources = [*range(1, size), 0]
    assert plan_moves(sources) == [(0, size)]
    assert apply_moves(range(size), plan_moves(sources)) == sources


def test_swapping_the_ends_of_a_large_order_takes_two_moves():
    size = 3_000
    sources = [size - 1, *range(1, size - 1), 0]
    moves = plan_moves(sources)
    assert len(moves) == 2
    assert apply_moves(range(size), moves) == sources


def test_save_budget_counts_playlist_pages_and_minimum_moves():
    assert positional_save_fits_budget([*range(1, 2_750), 0], read_page_size=50)
    assert not positional_save_fits_budget([*range(1, 2_751), 0], read_page_size=50)
    # Adjacent rows move together. Two isolated moves need a shorter playlist.
    assert positional_save_fits_budget([*range(2, 2_750), 0, 1], read_page_size=50)
    assert positional_save_fits_budget([*range(2, 2_550), 1, 0], read_page_size=50)
    assert not positional_save_fits_budget([*range(2, 2_551), 1, 0], read_page_size=50)


def test_every_order_of_100_rows_fits_the_budget():
    # No order takes more moves than the reversed one: every row but one.
    assert range_move_count([*reversed(range(100))]) == 99
    assert positional_save_fits_budget([*reversed(range(100))], read_page_size=50)
    assert positional_save_fits_budget([*reversed(range(115))], read_page_size=50)
    assert not positional_save_fits_budget([*reversed(range(116))], read_page_size=50)


@pytest.mark.parametrize("rows", [2, 50, 51, 100, 101, 150, 300, 555, 1_000, 2_550])
def test_whatever_fitted_with_two_reads_before_each_move_still_fits(rows):
    scan = (rows + 49) // 50 + 2
    pair = 2 * scan + 1
    moves = min((750 - 2 * scan - 5 * pair) // (pair + 1), rows - 1)
    sources = [*reversed(range(moves + 1)), *range(moves + 1, rows)]
    assert range_move_count(sources) == moves
    assert positional_save_fits_budget(sources, read_page_size=50)


@pytest.mark.parametrize("sources", [[0, None], [0, 0], [1, 2]])
def test_adds_removals_and_repeats_are_not_movable(sources):
    with pytest.raises(ValueError):
        plan_moves(sources)


def test_verification_tells_swapped_duplicates_apart_by_added_at():
    baseline = [("d", "old"), ("d", "new")]
    assert verify_occurrences(baseline, [0, 1], [("d", "old"), ("d", "new")])
    assert not verify_occurrences(baseline, [0, 1], [("d", "new"), ("d", "old")])


def test_copies_with_one_fingerprint_are_interchangeable():
    baseline = [("d", "same"), ("d", "same")]
    assert verify_occurrences(baseline, [1, 0], [("d", "same"), ("d", "same")])


def test_a_replace_write_that_reset_added_at_does_not_verify():
    baseline = fingerprints([{"uri": "d", "added_at": "2020"}, {"uri": "x", "added_at": "2021"}])
    assert not verify_occurrences(baseline, [0, 1], [("d", "2026"), ("x", "2026")])


def test_range_plan_replays_every_small_permutation_and_preserves_exact_duplicate_occurrences():
    for sources in itertools.permutations(range(7)):
        baseline = [("same-uri", day) for day in range(7)]
        rows = baseline[:]
        moves = plan_ranges(sources)
        assert len(moves) == range_move_count(sources) <= len(plan_moves(sources))
        for start, before, length in moves:
            assert 0 <= start <= len(rows) - length and 0 < length <= 100
            assert 0 <= before <= len(rows) and not start <= before <= start + length
            # Interpret insert_before against the original list independently of the worker.
            if before < start:
                rows = rows[:before] + rows[start:start + length] + rows[before:start] + rows[start + length:]
            else:
                rows = rows[:start] + rows[start + length:before] + rows[start:start + length] + rows[before:]
        assert verify_occurrences(baseline, sources, rows)


@pytest.mark.parametrize("sources", [[0, None], [1, 1], [0, True], [-1, 1], [0, 2]])
def test_range_planner_rejects_partial_or_ambiguous_permutations(sources):
    for function in (plan_ranges, range_move_count):
        with pytest.raises(ValueError):
            function(sources)


def test_one_hundred_row_reads_budget_actual_ranges_without_raising_the_request_cap():
    assert positional_save_fits_budget([*range(50, 5_500), *range(50)], read_page_size=100)
    assert not positional_save_fits_budget([*range(50, 5_501), *range(50)], read_page_size=100)
    assert not positional_save_fits_budget([*range(100, 5_100), *reversed(range(100))], read_page_size=100)
