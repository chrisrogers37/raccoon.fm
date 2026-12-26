"""Parity vectors for the browser preflight and authoritative Worker plan."""

import hashlib
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from raccoon.services.workshop_commit_service import ObservedPlaylist
from raccoon.services.workshop_save_plan import (
    SAVE_PLAN_ERRORS,
    pinned_save_error,
    plan_workshop_save,
    rows_to_move,
)

VECTORS = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "workshop_save_preflight.json").read_text()
)


_DATE_SCOPE_BY_OUTCOME = {
    ("unchanged", None): "keep",
    ("move", None): "keep",
    ("replace", None): "reset_all",
    (None, "positional_save_too_large"): "blocked",
}
_MODES = {"unchanged", "move", "replace", "add", "remove"}


def _expand_recipe(case):
    recipe = case["recipe"]
    size = recipe["size"]
    assert type(size) is int and size == 555
    assert type(recipe["duplicate"]) is bool
    baseline = [f"spotify:track:{i:022d}" for i in range(size)]
    if recipe["duplicate"]:
        baseline[-1] = baseline[0]
    dates = [f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}Z" for i in range(size)]
    if recipe["order"] == "reverse":
        assert set(recipe) - {"prefix"} == {"size", "duplicate", "order"}
        prefix = recipe.get("prefix", size)
        if "prefix" in recipe:
            assert type(prefix) is int and prefix in {39, 40}
        # Reversing 39 or 40 rows takes 38 or 39 range moves, respectively.
        # That puts the estimates at 743 and 758 requests around the 750 limit.
        sources = [*reversed(range(prefix)), *range(prefix, size)]
    else:
        assert recipe["order"] == "rotate"
        assert set(recipe) == {"size", "duplicate", "order", "left"}
        left = recipe["left"]
        assert type(left) is int and left in {0, 1, 19, 20}
        sources = [*range(left, size), *range(left)]
    desired = [baseline[i] for i in sources]
    snapshot = case["snapshot"]
    encoded = json.dumps(
        [baseline, dates, snapshot, desired, sources],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    assert hashlib.sha256(encoded).hexdigest() == case["input_sha256"]
    changed_slots = [
        slot for slot, source in enumerate(sources, start=1) if source != slot - 1
    ]
    expected_slots = [
        slot for start, end in case["changed_slots"] for slot in range(start, end + 1)
    ]
    assert changed_slots == expected_slots
    return baseline, desired, sources, dates, snapshot


def _swapped_rows(size):
    baseline = [f"t{i}" for i in range(size)]
    dates = [f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}Z" for i in range(size)]
    sources = [1, 0, *range(2, size)]
    return baseline, [baseline[i] for i in sources], sources, dates


def _pin(row):
    """A stored lock as the commit route reads it."""
    def instant(value):
        return datetime.fromisoformat(value) if value else None

    return SimpleNamespace(
        position=row["position"], track_uri=row["uri"], occurrence_added_at=instant(row.get("added_at")),
        occurrence_snapshot_id=row.get("snapshot"), created_at=instant(row.get("created_at")),
    )


@pytest.mark.parametrize("case", VECTORS, ids=[case["label"] for case in VECTORS])
def test_shared_preflight(case):
    is_recipe = "recipe" in case
    if is_recipe:
        baseline, desired, sources, dates, snapshot = _expand_recipe(case)
    elif "swap_first_two" in case:
        baseline, desired, sources, dates = _swapped_rows(case["swap_first_two"])
        snapshot = case["snapshot"]
    else:
        baseline = case["baseline"]
        desired = case["desired"]
        sources = case["sources"]
        dates = case["dates"]
        snapshot = case.get("snapshot")

    # A legacy save has no reviewed method. The browser explicitly reviews
    # replacement for long unique orders, including inexpensive rotations.
    if "legacy_mode" in case:
        legacy = plan_workshop_save(baseline, desired, sources, dates, snapshot)
        assert legacy.mode == case["legacy_mode"] and legacy.error is None
    plan = plan_workshop_save(baseline, desired, sources, dates, snapshot, reviewed_mode=case.get("reviewed_mode"))
    expected = case["result"]
    outcome = (plan.mode, plan.error)
    if plan.error is None:
        pins = [_pin(row) for row in case.get("pins", [])]
        refused = pinned_save_error(plan.mode, baseline, dates, snapshot, sources, pins)
        if refused:
            outcome = (None, refused)
    if outcome[1]:
        assert SAVE_PLAN_ERRORS[outcome[1]] == case["message"]
    if expected in _MODES:
        assert outcome == (expected, None)
    else:
        assert outcome == (None, expected)

    if is_recipe:
        # Interpret the decision only. This planner does not perform any writes.
        assert _DATE_SCOPE_BY_OUTCOME[outcome] == case["date_scope"]


def _observed(uris):
    rows = tuple({"uri": uri, "added_at": f"date of row {row}"} for row, uri in enumerate(uris))
    return ObservedPlaylist("Target", tuple(uris), rows, "now", "revision")


@pytest.mark.parametrize("current,desired,rows", [
    ("abc", "cab", [2, 0, 1]),
    ("abab", "aabb", [0, 2, 1, 3]),  # Copies of one song keep the order they have now.
    ("abc", "abc", None),
    ("abc", "ab", None),
    ("abc", "abd", None),
    ("ab", "aab", None),
])
def test_an_order_is_moved_only_when_it_has_the_very_same_songs(current, desired, rows):
    assert rows_to_move(_observed(current), list(desired)) == rows


def test_an_order_above_the_request_limit_is_not_moved():
    songs = [str(row) for row in range(1000)]
    assert rows_to_move(_observed(songs), songs[::-1]) is None
    assert rows_to_move(_observed(songs), songs[1:] + songs[:1]) == [*range(1, 1000), 0]
