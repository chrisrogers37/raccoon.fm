"""Parity vectors for the browser preflight and authoritative Worker plan."""

import json
from pathlib import Path

import pytest

from shuffify.services.workshop_save_plan import plan_workshop_save

VECTORS = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "workshop_save_preflight.json").read_text()
)


@pytest.mark.parametrize("case", VECTORS, ids=[case["label"] for case in VECTORS])
def test_shared_preflight(case):
    plan = plan_workshop_save(case["baseline"], case["desired"], case["sources"], case["dates"], case.get("snapshot"))
    assert (plan.error or plan.mode) == case["result"]


@pytest.mark.parametrize("duplicate", [False, True])
@pytest.mark.parametrize("moves", [1, 19, 20, 554])
def test_555_track_preflight_keeps_the_worker_request_budget(duplicate, moves):
    uris = [str(i) for i in range(555)]
    if duplicate:
        uris[-1] = uris[0]
    if moves == 554:
        sources = list(reversed(range(555)))
    else:
        sources = [*range(moves, 555), *range(moves)]
    plan = plan_workshop_save(uris, [uris[i] for i in sources], sources, [str(i) for i in range(555)], "one")
    assert (plan.error or plan.mode) == (
        "move" if moves <= 19 else "positional_save_too_large" if duplicate else "replace"
    )
