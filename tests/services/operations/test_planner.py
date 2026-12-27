"""A frozen plan fits one Spotify playlist and keeps each batch's body and the hashes of the states around it."""

import hashlib
import json

import pytest

from raccoon.services.operations.planner import PlanTooLarge, plan, replay
from tests.services.operations.test_crash_recovery import uri

METADATA = {"name": "Target", "public": False}
FULL = 10_000  # Spotify's maximum number of tracks in one playlist.


def tracks(count):
    return [uri(index) for index in range(count)]


@pytest.mark.parametrize("kind,baseline,uris,resulting,batches", [
    ("replace", 0, FULL, FULL, 100),
    ("add", FULL - 50, 50, FULL, 1),
    ("remove", FULL, FULL, 0, 100),
])
def test_a_plan_may_fill_a_playlist_to_spotifys_maximum(kind, baseline, uris, resulting, batches):
    before = {"track_uris": tracks(baseline), "metadata": METADATA}
    desired, frozen = plan(kind, "target", before, uris=tracks(uris))
    assert (len(desired["track_uris"]), len(frozen)) == (resulting, batches)


@pytest.mark.parametrize("kind,baseline,uris", [
    ("replace", 0, FULL + 1),
    ("add", FULL - 50, 51),
    ("add", FULL, 1),
    ("remove", FULL, FULL + 1),
])
def test_a_plan_beyond_spotifys_maximum_is_refused(kind, baseline, uris):
    before = {"track_uris": tracks(baseline), "metadata": METADATA}
    with pytest.raises(PlanTooLarge):
        plan(kind, "target", before, uris=tracks(uris))


def digest(track_uris, metadata=METADATA):
    state = {"track_uris": track_uris, "metadata": metadata}
    return hashlib.sha256(json.dumps(state, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_each_batch_records_its_body_and_the_hashes_of_the_states_around_it():
    desired = [uri(index) for index in range(250)]
    _, batches = plan("replace", "target", {"track_uris": [uri(999)], "metadata": METADATA}, uris=desired)
    assert [(item["method"], item["body"], item["before_hash"], item["after_hash"]) for item in batches] == [
        ("PUT", {"uris": desired[150:]}, digest([uri(999)]), digest(desired[150:])),
        ("POST", {"uris": desired[50:150], "position": 0}, digest(desired[150:]), digest(desired[50:])),
        ("POST", {"uris": desired[:50], "position": 0}, digest(desired[50:]), digest(desired)),
    ]


@pytest.mark.parametrize("repeated", [False, True])
@pytest.mark.parametrize("size,requests", [(0, 1), (1, 1), (100, 1), (101, 2), (200, 2), (201, 3), (555, 6)])
def test_a_replacement_is_written_from_the_end(size, requests, repeated):
    desired = [uri(index % 7 if repeated else index) for index in range(size)]
    baseline = {"track_uris": [uri(999)], "metadata": METADATA}
    _, batches = plan("replace", "target", baseline, uris=desired)
    # After each request the playlist has its last rows: up to 100 for each request sent.
    assert [state["track_uris"] for state in replay(baseline, batches)] == [
        desired[max(0, size - 100 * sent):] for sent in range(1, requests + 1)
    ]


@pytest.mark.parametrize("kind,options,expected", [
    ("replace", {"uris": [uri(3), uri(1)]}, [[uri(3), uri(1)]]),
    ("add", {"uris": [uri(3)], "position": 1}, [[uri(1), uri(3), uri(2), uri(1)]]),
    ("add", {"uris": [uri(3)]}, [[uri(1), uri(2), uri(1), uri(3)]]),
    ("remove", {"uris": [uri(1)]}, [[uri(2)]]),
])
def test_replaying_a_plan_gives_the_tracks_after_each_batch(kind, options, expected):
    baseline = {"track_uris": [uri(1), uri(2), uri(1)], "metadata": METADATA}
    _, batches = plan(kind, "target", baseline, **options)
    assert [state["track_uris"] for state in replay(baseline, batches)] == expected


def test_replaying_a_multi_batch_insert_places_each_batch_after_the_one_before():
    baseline = {"track_uris": [uri(1), uri(2)], "metadata": METADATA}
    added = [uri(100 + index) for index in range(150)]
    _, batches = plan("add", "target", baseline, uris=added, position=1)
    assert [state["track_uris"] for state in replay(baseline, batches)] == [
        [uri(1), *added[:100], uri(2)],
        [uri(1), *added, uri(2)],
    ]


def test_replaying_a_details_plan_changes_only_the_written_fields():
    baseline = {"track_uris": [uri(1)], "metadata": METADATA}
    _, batches = plan("details", "target", baseline, details={"name": "Target", "public": True})
    assert replay(baseline, batches) == [{"track_uris": [uri(1)], "metadata": {"name": "Target", "public": True}}]
