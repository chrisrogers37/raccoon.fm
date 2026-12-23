"""The last look before a routine's write begins long enough after its first complete read of each playlist."""

from types import SimpleNamespace

import pytest

from raccoon.services.operations import read_lag
from raccoon.services.operations.read_lag import ReadLag
from raccoon.spotify import deadline
from raccoon.spotify.deadline import SpotifyDeadlineError, spotify_deadline


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=1000.0, slept=[])

    def sleep(seconds):
        clock.slept.append(seconds)
        clock.now += seconds

    time = SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep)
    monkeypatch.setattr(read_lag, "time", time)
    monkeypatch.setattr(deadline, "time", time)
    return clock


def test_one_wait_covers_every_playlist_from_its_first_complete_read(clock):
    lag = ReadLag(10)
    clock.now += 100
    lag.note("target")
    clock.now += 4
    lag.note("target")
    lag.note("archive")
    clock.now += 1
    lag.wait(["archive", "target"])
    assert clock.slept == [9]
    lag.wait(["archive", "target"])
    assert clock.slept == [9]


def test_without_a_complete_read_the_time_counts_from_the_start_and_only_once(clock):
    lag = ReadLag(10)
    clock.now += 3
    lag.wait(["target"])
    lag.note("target")
    lag.wait(["target"])
    assert clock.slept == [7]
    clock.now += 60
    lag.restart()
    clock.now += 2
    lag.wait(["target"])
    assert clock.slept == [7, 8]


def test_only_the_paired_read_after_a_shuffles_rows_waits_between_its_halves(clock):
    lag = ReadLag(10)
    lag.between_halves("target")
    lag.between_halves("target")
    assert clock.slept == []
    lag.restart()
    lag.rows_read("target")
    clock.now += 1
    lag.between_halves("target")
    assert clock.slept == [9]
    lag.between_halves("target")
    assert clock.slept == [9]


def test_a_wait_that_does_not_fit_into_the_attempt_never_begins(clock):
    lag = ReadLag(10)
    with spotify_deadline(8), pytest.raises(SpotifyDeadlineError):
        lag.wait(["target"])
    assert clock.slept == []
