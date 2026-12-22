"""An attempt's seconds go to what they were spent on, and to one thing only."""

from contextlib import contextmanager

import pytest

from raccoon.spotify import meter
from raccoon.spotify.deadline import bounded_sleep
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked, authorize_spotify_wire, guard_spotify_wire


@pytest.fixture
def clock(monkeypatch):
    now = [0]
    monkeypatch.setattr(meter, "monotonic", lambda: now[0])
    return now


def test_waiting_for_the_workspace_row_is_not_spotifys_time(clock):
    @contextmanager
    def reserve():
        clock[0] += 3  # Another transaction kept the row locked.
        yield

    def answer(seconds):
        with meter.current_meter().request(), authorize_spotify_wire():
            clock[0] += seconds

    with meter.meter_attempt() as spent, guard_spotify_wire(reserve):
        answer(5)
        answer(2)
    assert (spent.requests, spent.workspace_seconds) == (2, 6)
    assert (spent.answer_seconds, spent.slowest_seconds) == (7, 5)


def test_a_request_stopped_before_it_is_sent_counts_its_wait_and_not_a_request(clock):
    @contextmanager
    def reserve():
        clock[0] += 10
        raise SpotifyDispatchBlocked()
        yield

    with meter.meter_attempt() as spent, guard_spotify_wire(reserve), pytest.raises(SpotifyDispatchBlocked):
        with meter.current_meter().request(), authorize_spotify_wire():
            pytest.fail("the request was sent")
    assert (spent.requests, spent.workspace_seconds, spent.answer_seconds) == (0, 10, 0)


def test_only_the_running_attempt_is_charged_for_a_pause(clock):
    def pause(seconds):
        clock[0] += seconds

    bounded_sleep(1, sleep=pause)
    with meter.meter_attempt() as spent:
        bounded_sleep(4, sleep=pause)
    bounded_sleep(1, sleep=pause)
    assert spent.pause_seconds == 4
