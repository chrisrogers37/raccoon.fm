import random
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from . import ShuffleAlgorithm

# Timezone-aware minimum datetime used as fallback for missing/bad added_at
_DATETIME_MIN = datetime.min.replace(tzinfo=timezone.utc)


def exact_newest_first(job_type, algorithm_name, params):
    """Only a standalone shuffle with jitter one has an exact dated permutation."""
    return (job_type == "shuffle" and algorithm_name == "NewestFirstShuffle"
            and isinstance(params, dict) and type(params.get("jitter")) is int and params["jitter"] == 1)


class NewestFirstShuffle(ShuffleAlgorithm):
    """Reorder tracks by date added, newest first, with optional jitter."""

    @property
    def name(self) -> str:
        return "Newest First"

    @property
    def description(self) -> str:
        return (
            "Reorders tracks so the most recently added appear "
            "at the top, with adjustable jitter to keep things "
            "feeling natural."
        )

    @property
    def parameters(self) -> dict:
        return {
            "jitter": {
                "type": "integer",
                "description": (
                    "Window size for local shuffling "
                    "(1 = exact date sort, higher = more variation)"
                ),
                "default": 5,
                "min": 1,
                "max": 50,
            }
        }

    def _parse_added_at(self, value: Optional[str]) -> datetime:
        """Parse ISO 8601 added_at timestamp.

        Returns datetime.min for missing or malformed values so they
        sort to the end (oldest) in descending order.
        """
        if not value:
            return _DATETIME_MIN
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return _DATETIME_MIN

    def shuffle(
        self,
        tracks: List[Dict[str, Any]],
        **kwargs,
    ) -> List[str]:
        """
        Sort tracks by added_at descending, then shuffle within windows.

        Tracks with missing or malformed added_at are treated as oldest
        and placed at the end.

        Args:
            tracks: List of track dictionaries from Spotify API.
            **kwargs: Additional parameters.
                - jitter: Window size for local shuffling (default 5).

        Returns:
            List of track URIs in newest-first order with jitter.
        """
        tracks = list(tracks)
        return [tracks[i]["uri"] for i in self.shuffle_indices(tracks, **kwargs)]

    def shuffle_indices(
        self,
        tracks: List[Dict[str, Any]],
        **kwargs,
    ) -> List[int]:
        """Order rows, not URI keys, so each duplicate keeps its own date."""
        jitter = kwargs.get("jitter", 5)

        indices = [i for i, track in enumerate(tracks) if track.get("uri")]
        if len(indices) <= 1:
            return indices

        ordered = sorted(
            indices,
            key=lambda i: self._parse_added_at(tracks[i].get("added_at")),
            reverse=True,
        )

        # Apply jitter: shuffle within windows
        if jitter <= 1:
            return ordered

        result = []
        for i in range(0, len(ordered), jitter):
            window = ordered[i: i + jitter]
            random.shuffle(window)
            result.extend(window)

        return result
