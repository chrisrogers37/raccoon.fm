"""Search pathway — resolves tracks via Spotify search API."""

import logging

from raccoon.services.operations.control import propagate_control
from raccoon.spotify.deadline import SpotifyDeadlineError, check_deadline, remaining_seconds
from raccoon.spotify.exceptions import SpotifyRateLimitError

from .base import ResolveResult, song_details

logger = logging.getLogger(__name__)

MAX_PAGES = 2
PAGE_SIZE = 10


class SearchPathway:
    """Pathway 2: Discover tracks via Spotify search.

    Uses the search_query field on UpstreamSource to find tracks.
    Results are inherently a subset (partial=True) since search
    returns relevance-ranked results, not a complete playlist.
    """

    @property
    def name(self) -> str:
        return "search"

    def can_handle(self, source) -> bool:
        return source.source_type == "search_query"

    def resolve(self, source, api=None) -> ResolveResult:
        if api is None:
            # Search needs the API client. Without it the pathway
            # is not applicable — fall through silently.
            return ResolveResult(
                track_uris=[],
                pathway_name=self.name,
                success=False,
                applicable=False,
                error_message="No API client provided",
            )

        query = getattr(source, "search_query", None)
        if not query:
            # Misconfigured source: no query to search for. Not
            # applicable — let the resolver try the next pathway.
            return ResolveResult(
                track_uris=[],
                pathway_name=self.name,
                success=False,
                applicable=False,
                error_message="No search query configured",
            )

        all_uris = []
        seen = set()
        details = {}

        try:
            for page in range(MAX_PAGES):
                check_deadline()
                tracks = api.search_tracks(
                    query=query,
                    limit=PAGE_SIZE,
                    offset=page * PAGE_SIZE,
                )
                check_deadline()

                if not tracks:
                    break

                details.update(song_details(tracks))
                for t in tracks:
                    uri = t.get("uri")
                    if uri and uri not in seen:
                        seen.add(uri)
                        all_uris.append(uri)
        except SpotifyDeadlineError:
            raise
        except Exception as e:
            propagate_control(e)
            if isinstance(e, SpotifyRateLimitError) and remaining_seconds() is not None:
                raise
            logger.warning("Track search failed (%s)", type(e).__name__)
            if all_uris:
                return ResolveResult(
                    track_uris=all_uris,
                    pathway_name=self.name,
                    success=False,
                    partial=True,
                    error_message=str(e),
                    details=details,
                )
            return ResolveResult(
                track_uris=[],
                pathway_name=self.name,
                success=False,
                error_message=str(e),
            )

        # A search with no hits is an empty result, not a failure.
        return ResolveResult(
            track_uris=all_uris,
            pathway_name=self.name,
            success=True,
            partial=True,
            details=details,
        )
