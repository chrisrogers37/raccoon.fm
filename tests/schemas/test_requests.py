"""
Tests for request validation schemas.

Tests Pydantic models for shuffle requests.
"""

import pytest
from pydantic import ValidationError

from raccoon.schemas import (
    ExternalPlaylistRequest,
    ShuffleRequest,
    WorkshopCommitRequest,
    parse_shuffle_request,
)
from raccoon.shuffle_algorithms.registry import ShuffleRegistry


class TestShuffleRequest:
    """Tests for ShuffleRequest schema."""

    def test_default_values(self):
        """Test that defaults are applied correctly."""
        request = ShuffleRequest()

        assert request.algorithm == "BasicShuffle"
        assert request.keep_first == 0
        assert request.section_count is None
        assert request.shuffle_percentage == 50.0
        assert request.shuffle_location == "front"

    def test_valid_basic_shuffle(self):
        """Test valid BasicShuffle request."""
        request = ShuffleRequest(algorithm="BasicShuffle", keep_first=5)

        assert request.algorithm == "BasicShuffle"
        assert request.keep_first == 5
        params = request.get_algorithm_params()
        assert params == {"keep_first": 5}

    def test_valid_balanced_shuffle(self):
        """Test valid BalancedShuffle request."""
        request = ShuffleRequest(
            algorithm="BalancedShuffle", keep_first=2, section_count=8
        )

        assert request.algorithm == "BalancedShuffle"
        params = request.get_algorithm_params()
        assert params == {"keep_first": 2, "section_count": 8}

    def test_valid_stratified_shuffle(self):
        """Test valid StratifiedShuffle request."""
        request = ShuffleRequest(
            algorithm="StratifiedShuffle", keep_first=1, section_count=10
        )

        assert request.algorithm == "StratifiedShuffle"
        params = request.get_algorithm_params()
        assert params == {"keep_first": 1, "section_count": 10}

    def test_valid_percentage_shuffle(self):
        """Test valid PercentageShuffle request."""
        request = ShuffleRequest(
            algorithm="PercentageShuffle",
            shuffle_percentage=75.5,
            shuffle_location="back",
        )

        assert request.algorithm == "PercentageShuffle"
        params = request.get_algorithm_params()
        assert params == {"shuffle_percentage": 75.5, "shuffle_location": "back"}

    def test_invalid_algorithm_empty(self):
        """Test that empty algorithm raises ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            ShuffleRequest(algorithm="")

        assert "Algorithm name cannot be empty" in str(exc_info.value)

    def test_invalid_algorithm_whitespace(self):
        """Test that whitespace-only algorithm raises ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            ShuffleRequest(algorithm="   ")

        assert "Algorithm name cannot be empty" in str(exc_info.value)

    def test_invalid_algorithm_unknown(self):
        """Test that unknown algorithm raises ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            ShuffleRequest(algorithm="UnknownShuffle")

        assert "Invalid algorithm" in str(exc_info.value)
        assert "UnknownShuffle" in str(exc_info.value)

    def test_negative_keep_first(self):
        """Test that negative keep_first raises ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            ShuffleRequest(keep_first=-1)

        assert "greater than or equal to 0" in str(exc_info.value).lower()

    @pytest.mark.parametrize("algorithm", ["BalancedShuffle", "StratifiedShuffle"])
    def test_section_count_follows_the_algorithm_range(self, algorithm):
        """Only the selected algorithm's declared section_count range is accepted."""
        declared = ShuffleRegistry.get_algorithm(algorithm)().parameters["section_count"]
        low, high = declared["min"], declared["max"]
        for value in (low - 1, high + 1, None):
            with pytest.raises(ValidationError, match=f"{algorithm} takes {low} to {high} sections"):
                ShuffleRequest(algorithm=algorithm, section_count=value)
        for value in (low, high):
            params = ShuffleRequest(algorithm=algorithm, section_count=value).get_algorithm_params()
            assert params["section_count"] == value

    @pytest.mark.parametrize("algorithm, sections", [("BalancedShuffle", 4), ("StratifiedShuffle", 5)])
    def test_left_out_section_count_takes_the_algorithm_default(self, algorithm, sections):
        """A request without section_count runs with the algorithm's declared default."""
        params = ShuffleRequest(algorithm=algorithm).get_algorithm_params()
        assert params["section_count"] == sections

    def test_section_count_is_checked_only_against_a_declared_range(self):
        """Without a valid algorithm that declares section_count, the value is not checked."""
        request = ShuffleRequest(algorithm="BasicShuffle", section_count=0)
        assert request.get_algorithm_params() == {"keep_first": 0}
        with pytest.raises(ValidationError) as exc_info:
            ShuffleRequest(algorithm="UnknownShuffle", section_count=0)
        assert [error["loc"] for error in exc_info.value.errors()] == [("algorithm",)]

    @pytest.mark.parametrize(
        "algorithm, option",
        [
            (name, option)
            for name, algorithm_class in ShuffleRegistry.get_available_algorithms().items()
            for option in algorithm_class().parameters
        ],
    )
    def test_every_declared_option_is_a_form_field(self, algorithm, option):
        """Each option an algorithm declares is a ShuffleRequest field that form parsing passes on."""
        rule = ShuffleRegistry.get_algorithm(algorithm)().parameters[option]
        assert option in ShuffleRequest.model_fields
        # A valid value other than the default, so an option the form drops cannot pass.
        if rule["type"] == "string":
            value = next(choice for choice in rule["options"] if choice != rule["default"])
        else:
            value = rule.get("max", rule["default"] + 1)
        params = parse_shuffle_request({"algorithm": algorithm, option: str(value)}).get_algorithm_params()
        assert params[option] == value

    def test_negative_shuffle_percentage(self):
        """Test that negative shuffle_percentage raises ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            ShuffleRequest(shuffle_percentage=-10.0)

        assert "greater than or equal to 0" in str(exc_info.value).lower()

    def test_shuffle_percentage_over_100(self):
        """Test that shuffle_percentage over 100 raises ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            ShuffleRequest(shuffle_percentage=150.0)

        assert "less than or equal to 100" in str(exc_info.value).lower()

    def test_invalid_shuffle_location(self):
        """Test that invalid shuffle_location raises ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            ShuffleRequest(shuffle_location="middle")

        # Pydantic should complain about invalid literal
        error_str = str(exc_info.value).lower()
        assert "front" in error_str or "back" in error_str

    def test_inclusive_range_limits_accepted(self):
        """Test that the limits of each ranged field are accepted."""
        low = ShuffleRequest(shuffle_percentage=0.0, shuffle_location="front")
        assert low.shuffle_percentage == 0.0
        assert low.shuffle_location == "front"

        high = ShuffleRequest(shuffle_percentage=100.0, shuffle_location="back")
        assert high.shuffle_percentage == 100.0
        assert high.shuffle_location == "back"

    def test_algorithm_name_stripped(self):
        """Test that algorithm name is stripped of whitespace."""
        request = ShuffleRequest(algorithm="  BasicShuffle  ")
        assert request.algorithm == "BasicShuffle"

    def test_valid_newest_first_shuffle(self):
        """Test valid NewestFirstShuffle request."""
        request = ShuffleRequest(algorithm="NewestFirstShuffle", jitter=10)

        assert request.algorithm == "NewestFirstShuffle"
        params = request.get_algorithm_params()
        assert params == {"jitter": 10}

    def test_newest_first_default_jitter(self):
        """Test NewestFirstShuffle with default jitter."""
        request = ShuffleRequest(algorithm="NewestFirstShuffle")
        assert request.jitter == 5
        params = request.get_algorithm_params()
        assert params == {"jitter": 5}

    def test_jitter_below_minimum(self):
        """Test that jitter below 1 raises ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            ShuffleRequest(jitter=0)

        assert "greater than or equal to 1" in str(exc_info.value).lower()

    def test_jitter_above_maximum(self):
        """Test that jitter above 50 raises ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            ShuffleRequest(jitter=51)

        assert "less than or equal to 50" in str(exc_info.value).lower()

    def test_extra_fields_ignored(self):
        """Test that extra fields are ignored."""
        request = ShuffleRequest(
            algorithm="BasicShuffle", unknown_field="should be ignored"
        )
        assert request.algorithm == "BasicShuffle"
        assert not hasattr(request, "unknown_field")


class TestParseShuffleRequest:
    """Tests for parse_shuffle_request utility function."""

    def test_parse_string_form_data(self):
        """Test parsing string form data (as received from Flask)."""
        form_data = {
            "algorithm": "BasicShuffle",
            "keep_first": "5",  # String from form
        }

        request = parse_shuffle_request(form_data)
        assert request.algorithm == "BasicShuffle"
        assert request.keep_first == 5
        assert isinstance(request.keep_first, int)

    def test_parse_float_parameter(self):
        """Test parsing float parameter from string."""
        form_data = {"algorithm": "PercentageShuffle", "shuffle_percentage": "75.5"}

        request = parse_shuffle_request(form_data)
        assert request.shuffle_percentage == 75.5
        assert isinstance(request.shuffle_percentage, float)

    def test_parse_with_defaults(self):
        """Test parsing with minimal data uses defaults."""
        form_data = {}

        request = parse_shuffle_request(form_data)
        assert request.algorithm == "BasicShuffle"
        assert request.keep_first == 0

    def test_parse_jitter_from_string(self):
        """Test parsing jitter integer parameter from string."""
        form_data = {"algorithm": "NewestFirstShuffle", "jitter": "10"}

        request = parse_shuffle_request(form_data)
        assert request.jitter == 10
        assert isinstance(request.jitter, int)

    def test_parse_invalid_integer(self):
        """Test parsing invalid integer raises ValidationError."""
        form_data = {"keep_first": "not_a_number"}

        with pytest.raises(ValidationError):
            parse_shuffle_request(form_data)

    def test_parse_invalid_float(self):
        """Test parsing invalid float raises ValidationError."""
        form_data = {"shuffle_percentage": "invalid"}

        with pytest.raises(ValidationError):
            parse_shuffle_request(form_data)

    def test_parse_forwards_locked_positions(self):
        """locked_positions must survive parsing so track locks are honored
        on a preview shuffle (the workshop sends them in the JSON body)."""
        form_data = {
            "algorithm": "BasicShuffle",
            "locked_positions": {
                "0": "spotify:track:abc",
                "3": "spotify:track:xyz",
            },
        }

        request = parse_shuffle_request(form_data)
        assert request.locked_positions == {
            "0": "spotify:track:abc",
            "3": "spotify:track:xyz",
        }


class TestWorkshopCommitRequest:
    """Tests for WorkshopCommitRequest track URI validation."""

    def test_valid_track_uris(self):
        req = WorkshopCommitRequest(
            baseline_track_uris=[],
            track_uris=[
                "spotify:track:4uLU6hMCjMI75M1A2tKUQC",
                "spotify:track:7GhIk7Il098yCjg4BQjzvb",
            ],
        )
        assert len(req.track_uris) == 2

    def test_empty_list_accepted(self):
        req = WorkshopCommitRequest(baseline_track_uris=[], track_uris=[])
        assert req.track_uris == []

    def test_baseline_is_required(self):
        with pytest.raises(ValidationError, match="baseline_track_uris"):
            WorkshopCommitRequest(track_uris=[])

    def test_duplicate_occurrences_preserved(self):
        uri = "spotify:track:" + "a" * 22
        req = WorkshopCommitRequest(
            baseline_track_uris=[uri, uri], track_uris=[uri, uri, uri]
        )
        assert req.baseline_track_uris == [uri, uri]
        assert req.track_uris == [uri, uri, uri]

    @pytest.mark.parametrize("field", ["baseline_track_uris", "track_uris"])
    def test_rejects_final_newline_before_dispatch(self, field):
        data = {"baseline_track_uris": [], "track_uris": []}
        data[field] = ["spotify:track:" + "a" * 22 + "\n"]
        with pytest.raises(ValidationError, match="Invalid track URI"):
            WorkshopCommitRequest(**data)

    def test_rejects_prefix_only(self):
        with pytest.raises(ValidationError, match="Invalid track URI"):
            WorkshopCommitRequest(baseline_track_uris=[], track_uris=["spotify:track:"])

    def test_rejects_non_track_uri(self):
        with pytest.raises(ValidationError, match="Invalid track URI"):
            WorkshopCommitRequest(
                baseline_track_uris=[],
                track_uris=["spotify:album:4uLU6hMCjMI75M1A2tKUQC"],
            )

    def test_rejects_plain_string(self):
        with pytest.raises(ValidationError, match="Invalid track URI"):
            WorkshopCommitRequest(baseline_track_uris=[], track_uris=["not-a-uri"])

    @pytest.mark.parametrize("field", ["baseline_track_uris", "track_uris"])
    def test_holds_a_full_playlist_but_not_one_track_more(self, field):
        # Spotify's limit for one playlist is 10,000 tracks.
        uris = ["spotify:track:" + "a" * 22] * 10_001
        data = {"baseline_track_uris": [], "track_uris": []}
        full = WorkshopCommitRequest(**{**data, field: uris[:10_000]})
        assert len(getattr(full, field)) == 10_000
        with pytest.raises(ValidationError) as refused:
            WorkshopCommitRequest(**{**data, field: uris})
        errors = [(error["loc"], error["type"]) for error in refused.value.errors()]
        assert errors == [((field,), "too_long")]


class TestExternalPlaylistRequest:
    """Tests for ExternalPlaylistRequest mutual exclusion."""

    def test_url_only(self):
        req = ExternalPlaylistRequest(url="https://open.spotify.com/playlist/abc123")
        assert req.url is not None
        assert req.query is None

    def test_query_only(self):
        req = ExternalPlaylistRequest(query="chill vibes")
        assert req.query == "chill vibes"
        assert req.url is None

    def test_neither_raises(self):
        with pytest.raises(ValidationError, match="url.*query"):
            ExternalPlaylistRequest()

    def test_both_raises(self):
        with pytest.raises(ValidationError, match="not both"):
            ExternalPlaylistRequest(
                url="https://open.spotify.com/playlist/abc",
                query="chill vibes",
            )

    def test_whitespace_url_treated_as_none(self):
        req = ExternalPlaylistRequest(url="  ", query="fallback")
        assert req.url is None
        assert req.query == "fallback"

    def test_whitespace_query_treated_as_none(self):
        req = ExternalPlaylistRequest(
            url="https://open.spotify.com/playlist/abc",
            query="   ",
        )
        assert req.url is not None
        assert req.query is None


class TestShuffleRequestLockedPositionsBound:
    """Locks name at most one playlist's positions."""

    def test_locks_a_full_playlist_but_not_one_position_more(self):
        # Spotify's limit for one playlist is 10,000 tracks.
        uri = "spotify:track:" + "a" * 22
        locks = {str(position): uri for position in range(10_001)}
        full = ShuffleRequest(locked_positions={str(position): uri for position in range(10_000)})
        assert len(full.locked_positions) == 10_000
        with pytest.raises(ValidationError) as refused:
            ShuffleRequest(locked_positions=locks)
        assert [(error["loc"], error["type"]) for error in refused.value.errors()] == [
            (("locked_positions",), "too_long")
        ]


class TestCommitRowSources:
    """A commit may say which baseline row each saved slot holds."""

    A = "spotify:track:" + "a" * 22
    B = "spotify:track:" + "b" * 22

    def _request(self, baseline, desired, sources):
        from raccoon.schemas.requests import WorkshopCommitRequest

        return WorkshopCommitRequest(
            baseline_track_uris=baseline, track_uris=desired, sources=sources
        )

    def test_duplicates_are_told_apart_by_source(self):
        request = self._request(
            [self.B, self.A, self.A], [self.A, self.A, self.B], [2, 1, 0]
        )
        assert request.sources == [2, 1, 0]

    def test_sources_may_be_omitted_or_mark_added_rows(self):
        assert self._request([self.A], [self.A], None).sources is None
        assert self._request([self.A], [self.A, self.B], [0, None]).sources == [0, None]

    @pytest.mark.parametrize("sources", [[0], [0, 0], [1, 0], [5, 0]])
    def test_sources_that_do_not_match_the_baseline_are_refused(self, sources):
        with pytest.raises(Exception):
            self._request([self.A, self.B], [self.A, self.B], sources)


class TestCommitRowDates:
    """A commit may say when each baseline row was added."""

    def _request(self, date):
        uri = "spotify:track:" + "a" * 22
        return WorkshopCommitRequest(baseline_track_uris=[uri], track_uris=[uri], baseline_added_at=[date])

    @pytest.mark.parametrize("date", [
        "2026-01-31T09:30:00Z", "2026-01-31T09:30:00.123Z", "2026-01-31T04:30:00-05:00", None,
    ])
    def test_a_date_has_the_form_spotify_sends_or_is_null(self, date):
        assert self._request(date).baseline_added_at == [date]

    @pytest.mark.parametrize("date", [
        "", "yesterday", "2026-01-31", "2026-01-31 09:30:00Z", "2026-01-31T09:30Z", "2026-01-31T09:30:00",
        "2026-01-31T09:30:00.Z", "2026-01-31T09:30:00.1234567891Z", "2026-01-31T09:30:00Z\n",
    ])
    def test_a_date_in_another_form_is_refused(self, date):
        with pytest.raises(ValidationError, match="Invalid date format"):
            self._request(date)
