"""Tests for SourceResolver."""

from unittest.mock import Mock

import pytest

from raccoon.services.source_resolver.base import (
    ResolveResult,
)
from raccoon.services.source_resolver.resolver import SourceResolver
from raccoon.spotify.api import SpotifyAPI


@pytest.fixture
def mock_api():
    return Mock(spec=SpotifyAPI)


def _make_source(source_type="external", playlist_id="pl_1"):
    source = Mock()
    source.source_type = source_type
    source.source_playlist_id = playlist_id
    return source


def _make_pathway(
    name="test", can_handle=True, result=None
):
    pathway = Mock()
    pathway.name = name
    pathway.can_handle.return_value = can_handle
    if result is None:
        result = ResolveResult(
            track_uris=["spotify:track:a"],
            pathway_name=name,
            success=True,
        )
    pathway.resolve.return_value = result
    return pathway


class TestResolve:
    """Tests for SourceResolver.resolve()."""

    def test_uses_first_successful_pathway(self, mock_api):
        p1 = _make_pathway(name="p1", result=ResolveResult(
            track_uris=["spotify:track:a"],
            pathway_name="p1",
            success=True,
        ))
        p2 = _make_pathway(name="p2")
        resolver = SourceResolver(pathways=[p1, p2])
        source = _make_source()

        result = resolver.resolve(source, api=mock_api)
        assert result.pathway_name == "p1"
        p2.resolve.assert_not_called()

    def test_falls_through_on_failure(self, mock_api):
        p1 = _make_pathway(name="p1", result=ResolveResult(
            track_uris=[],
            pathway_name="p1",
            success=False,
        ))
        p2 = _make_pathway(name="p2", result=ResolveResult(
            track_uris=["spotify:track:b"],
            pathway_name="p2",
            success=True,
        ))
        resolver = SourceResolver(pathways=[p1, p2])
        source = _make_source()

        result = resolver.resolve(source, api=mock_api)
        assert result.pathway_name == "p2"
        assert result.success is True

    def test_accepts_partial_results(self, mock_api):
        p1 = _make_pathway(name="p1", result=ResolveResult(
            track_uris=["spotify:track:x"],
            pathway_name="p1",
            success=False,
            partial=True,
        ))
        resolver = SourceResolver(pathways=[p1])
        source = _make_source()

        result = resolver.resolve(source, api=mock_api)
        assert result.partial is True
        assert len(result.track_uris) == 1

    def test_skips_pathways_that_cant_handle(self, mock_api):
        p1 = _make_pathway(name="p1", can_handle=False)
        p2 = _make_pathway(name="p2")
        resolver = SourceResolver(pathways=[p1, p2])
        source = _make_source()

        result = resolver.resolve(source, api=mock_api)
        assert result.pathway_name == "p2"
        p1.resolve.assert_not_called()

    def test_all_pathways_exhausted(self, mock_api):
        p1 = _make_pathway(name="p1", result=ResolveResult(
            track_uris=[],
            pathway_name="p1",
            success=False,
        ))
        resolver = SourceResolver(pathways=[p1])
        source = _make_source()

        result = resolver.resolve(source, api=mock_api)
        assert result.success is False
        assert result.pathway_name == "none"
        assert "exhausted" in result.error_message

    def test_no_pathways(self, mock_api):
        resolver = SourceResolver(pathways=[])
        source = _make_source()
        result = resolver.resolve(source, api=mock_api)
        assert result.success is False


class TestApplicableFallthrough:
    """Tests for ResolveResult.applicable as a fallthrough signal.

    ``can_handle()`` is the primary gate, but a pathway may discover
    mid-call that the input isn't workable (e.g. a missing API client
    or empty search query). In that case the pathway returns
    ``ResolveResult(applicable=False)`` and the resolver should move
    on silently, not log a hard failure or count it against the
    "all pathways exhausted" tally.
    """

    def test_applicable_false_falls_through_to_next(self, mock_api):
        p1 = _make_pathway(name="p1", result=ResolveResult(
            track_uris=[],
            pathway_name="p1",
            success=False,
            applicable=False,
        ))
        p2 = _make_pathway(name="p2", result=ResolveResult(
            track_uris=["spotify:track:b"],
            pathway_name="p2",
            success=True,
        ))
        resolver = SourceResolver(pathways=[p1, p2])
        source = _make_source()

        result = resolver.resolve(source, api=mock_api)
        assert result.pathway_name == "p2"
        assert result.success is True

    def test_all_pathways_not_applicable(self, mock_api):
        p1 = _make_pathway(name="p1", result=ResolveResult(
            track_uris=[],
            pathway_name="p1",
            success=False,
            applicable=False,
        ))
        p2 = _make_pathway(name="p2", result=ResolveResult(
            track_uris=[],
            pathway_name="p2",
            success=False,
            applicable=False,
        ))
        resolver = SourceResolver(pathways=[p1, p2])
        source = _make_source()

        result = resolver.resolve(source, api=mock_api)
        assert result.success is False
        assert result.pathway_name == "none"


class TestDefaultPathways:
    """Tests for default pathway configuration."""

    def test_includes_direct_api(self):
        resolver = SourceResolver()
        names = [p.name for p in resolver._pathways]
        assert "direct_api" in names
