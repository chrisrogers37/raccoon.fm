"""
Request validation schemas using Pydantic.

Provides type-safe validation for all API request parameters.
"""

import json
import re
from typing import Annotated, Any, Dict, List, Literal, Optional

from pydantic import AfterValidator, BaseModel, Field, StrictInt, field_validator, model_validator

from raccoon.services.workshop_save_plan import WorkshopSaveMode
from raccoon.shuffle_algorithms.registry import ShuffleRegistry
from raccoon.spotify.api import MAX_PLAYLIST_TRACKS

TRACK_URI_RE = re.compile(r"^spotify:track:[a-zA-Z0-9]{22}$")
# A row's added_at as Spotify sends it, such as 2026-01-31T09:30:00Z. A fraction
# of a second and a numeric offset pass too: workshop_save_plan reads both.
ADDED_AT_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})$"
)

# Measure each value as compact UTF-8 JSON, independent of request whitespace or escapes.
MAX_JSON_BYTES = 16 * 1024


def _within_json_limit(value):
    compact = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    if len(compact.encode("utf-8")) > MAX_JSON_BYTES:
        raise ValueError(f"must be at most {MAX_JSON_BYTES:,} bytes as JSON")
    return value


# Annotated metadata that refuses a JSON value larger than MAX_JSON_BYTES.
JSONSizeLimit = AfterValidator(_within_json_limit)


class ShuffleRequest(BaseModel):
    """
    Complete shuffle request schema.

    Validates both algorithm selection and algorithm-specific parameters.
    """

    algorithm: str = Field(
        default="BasicShuffle", description="Name of the shuffle algorithm to use"
    )

    # Common parameters (used by multiple algorithms)
    keep_first: Annotated[int, Field(ge=0)] = 0
    # Range and default come from the selected algorithm's `parameters`;
    # None means the request left it out.
    section_count: Optional[int] = None

    # PercentageShuffle specific
    shuffle_percentage: Annotated[float, Field(ge=0.0, le=100.0)] = 50.0
    shuffle_location: Literal["front", "back"] = "front"

    # ArtistSpacingShuffle specific
    min_spacing: Annotated[int, Field(ge=1, le=10)] = 1

    # AlbumSequenceShuffle specific
    shuffle_within_albums: Literal["no", "yes"] = "no"

    # NewestFirstShuffle specific
    jitter: Annotated[int, Field(ge=1, le=50)] = 5

    # Track locks: {position: track_uri} for locked tracks
    locked_positions: Optional[Dict[str, str]] = Field(
        default=None,
        max_length=MAX_PLAYLIST_TRACKS,
        description=(
            "Map of position (as string key) to track URI "
            "for tracks that should stay in place"
        ),
    )

    class Config:
        extra = "ignore"

    @field_validator("algorithm")
    @classmethod
    def validate_algorithm_name(cls, v: str) -> str:
        """Ensure algorithm name is valid."""
        if not v or not v.strip():
            raise ValueError("Algorithm name cannot be empty")
        v = v.strip()
        valid_algorithms = set(ShuffleRegistry.get_available_algorithms().keys())
        if v not in valid_algorithms:
            raise ValueError(
                f"Invalid algorithm '{v}'. "
                f"Valid options: {', '.join(sorted(valid_algorithms))}"
            )
        return v

    @field_validator("section_count")
    @classmethod
    def validate_section_count(cls, v: Optional[int], info) -> Optional[int]:
        """Hold section_count to the range the selected algorithm declares."""
        algorithm = info.data.get("algorithm")
        if algorithm is None:  # the algorithm itself was refused
            return v
        declared = ShuffleRegistry.get_algorithm(algorithm)().parameters
        rule = declared.get("section_count")
        if rule is None:  # an algorithm without sections ignores the option
            return v
        # Only a sent value reaches this check, so None here is an explicit null.
        if v is None or not rule["min"] <= v <= rule["max"]:
            raise ValueError(
                f"{algorithm} takes {rule['min']} to {rule['max']} sections"
            )
        return v

    def get_algorithm_params(self) -> Dict[str, Any]:
        """
        Extract only the parameters the selected algorithm declares.

        A field left as None takes the algorithm's declared default.

        Returns:
            Dictionary of algorithm-specific parameters.
        """
        params = {}
        declared = ShuffleRegistry.get_algorithm(self.algorithm)().parameters
        for name, rule in declared.items():
            value = getattr(self, name)
            params[name] = rule["default"] if value is None else value
        return params


def parse_shuffle_request(form_data: Dict[str, Any]) -> ShuffleRequest:
    """
    Parse and validate shuffle request from form data.

    Handles type conversion from string form values.

    Args:
        form_data: Dictionary of form values (typically strings).

    Returns:
        Validated ShuffleRequest instance.

    Raises:
        ValidationError: If validation fails.
    """
    # Convert string values to appropriate types
    parsed = {}

    # Algorithm name
    if "algorithm" in form_data:
        parsed["algorithm"] = str(form_data["algorithm"])

    # Integer parameters
    for key in ["keep_first", "section_count", "min_spacing", "jitter"]:
        if key in form_data:
            try:
                parsed[key] = int(form_data[key])
            except (ValueError, TypeError):
                parsed[key] = form_data[key]  # Let Pydantic handle the error

    # Float parameters
    if "shuffle_percentage" in form_data:
        try:
            parsed["shuffle_percentage"] = float(form_data["shuffle_percentage"])
        except (ValueError, TypeError):
            parsed["shuffle_percentage"] = form_data["shuffle_percentage"]

    # String parameters
    for key in ["shuffle_location", "shuffle_within_albums"]:
        if key in form_data:
            parsed[key] = str(form_data[key])

    # Track locks: {position: track_uri}. Forwarded as-is so locked tracks
    # survive a preview shuffle; Pydantic validates the dict shape.
    if "locked_positions" in form_data:
        parsed["locked_positions"] = form_data["locked_positions"]

    return ShuffleRequest(**parsed)


def check_row_sources(baseline, desired, sources):
    """Require ``sources`` to say, per saved slot, which baseline row it is.

    Each entry is a baseline index holding the same URI (used once) or None
    for a row added in the draft. Returns the list unchanged.
    """
    if sources is None:
        return None
    if len(sources) != len(desired):
        raise ValueError("sources must name one row per saved slot")
    seen = set()
    for slot, source in enumerate(sources):
        if source is None:
            continue
        if (
            type(source) is not int
            or not 0 <= source < len(baseline)
            or source in seen
            or baseline[source] != desired[slot]
        ):
            raise ValueError("sources do not match the baseline order")
        seen.add(source)
    return sources


def check_row_provenance(baseline, desired, sources, baseline_added_at):
    """``check_row_sources`` plus the one-date-per-baseline-row length rule."""
    check_row_sources(baseline, desired, sources)
    if baseline_added_at is not None and len(baseline_added_at) != len(baseline):
        raise ValueError("baseline_added_at must name one date per baseline row")


WorkshopBaselineSnapshot = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]


class WorkshopCommitRequest(BaseModel):
    """Schema for committing workshop changes to Spotify."""

    baseline_track_uris: List[str] = Field(
        ...,
        min_length=0,
        max_length=MAX_PLAYLIST_TRACKS,
        description="Ordered track URIs when the draft was loaded",
    )
    track_uris: List[str] = Field(
        ...,
        min_length=0,
        max_length=MAX_PLAYLIST_TRACKS,
        description="Ordered list of track URIs to save",
    )
    sources: Optional[List[Optional[StrictInt]]] = Field(
        default=None,
        max_length=MAX_PLAYLIST_TRACKS,
        description=(
            "Per saved slot, the baseline index of the row placed there "
            "(null for an added row); lets track pins follow their own row"
        ),
    )
    baseline_added_at: Optional[List[Optional[str]]] = Field(
        default=None,
        max_length=MAX_PLAYLIST_TRACKS,
        description="Ordered added_at of the baseline rows (null when unknown)",
    )

    baseline_snapshot_id: WorkshopBaselineSnapshot | None = None
    reviewed_mode: WorkshopSaveMode | None = None

    @model_validator(mode="after")
    def validate_sources(self):
        check_row_provenance(self.baseline_track_uris, self.track_uris, self.sources, self.baseline_added_at)
        return self

    @field_validator("baseline_track_uris", "track_uris")
    @classmethod
    def validate_track_uris(cls, v: List[str]) -> List[str]:
        """Ensure all URIs are valid Spotify track URIs."""
        for uri in v:
            if not TRACK_URI_RE.fullmatch(uri):
                raise ValueError(f"Invalid track URI format: {uri}")
        return v

    @field_validator("baseline_added_at")
    @classmethod
    def validate_baseline_added_at(cls, v: Optional[List[Optional[str]]]) -> Optional[List[Optional[str]]]:
        """Ensure each known date has the form Spotify sends."""
        for date in v or ():
            if date is not None and not ADDED_AT_RE.fullmatch(date):
                raise ValueError("Invalid date format, use one such as 2026-01-31T09:30:00Z or null")
        return v


# Spotify's search reference gives offset the range 0 to 1000. A requested
# page ends inside that range: offset plus limit is at most this value.
SEARCH_RESULT_WINDOW = 1000


def search_page_fits(offset: int, limit: int) -> bool:
    """Whether a search page of limit results from offset ends inside the window."""
    return offset + limit <= SEARCH_RESULT_WINDOW


class WorkshopSearchRequest(BaseModel):
    """Schema for searching Spotify's catalog from the workshop."""

    query: str = Field(
        ..., min_length=1, max_length=200, description="Search query string"
    )
    limit: Annotated[int, Field(ge=1, le=10)] = 10
    offset: Annotated[int, Field(ge=0)] = 0

    @field_validator("query")
    @classmethod
    def validate_query(cls, v: str) -> str:
        """Ensure query is not just whitespace."""
        stripped = v.strip()
        if not stripped:
            raise ValueError("Search query cannot be empty or whitespace")
        return stripped

    @field_validator("offset")
    @classmethod
    def validate_offset(cls, v: int, info) -> int:
        """Keep the requested page inside the results Spotify's search serves."""
        limit = info.data.get("limit")
        if limit is None:  # the limit itself was refused
            return v
        if not search_page_fits(v, limit):
            raise ValueError(
                f"offset plus limit must be at most {SEARCH_RESULT_WINDOW:,}"
            )
        return v

    class Config:
        extra = "ignore"


class ExternalPlaylistRequest(BaseModel):
    """Schema for loading an external playlist by URL or search query."""

    source_position: int | None = Field(default=None, strict=True, ge=1, le=MAX_PLAYLIST_TRACKS)
    source_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    url: Optional[str] = Field(
        default=None,
        description="Spotify playlist URL, URI, or ID",
    )
    query: Optional[str] = Field(
        default=None,
        max_length=200,
        description="Search query for finding playlists by name",
    )

    @field_validator("url")
    @classmethod
    def validate_url_not_empty(cls, v: Optional[str]) -> Optional[str]:
        """Strip whitespace from URL if provided."""
        if v is not None:
            v = v.strip()
            if not v:
                return None
        return v

    @field_validator("query")
    @classmethod
    def validate_query_not_empty(cls, v: Optional[str]) -> Optional[str]:
        """Strip whitespace from query if provided."""
        if v is not None:
            v = v.strip()
            if not v:
                return None
        return v

    def model_post_init(self, __context) -> None:
        """Ensure exactly one of url or query is provided."""
        if self.source_position is not None or self.source_revision is not None:
            if not self.url or not self.source_position or not self.source_revision:
                raise ValueError("Recheck a source position with its playlist and revision.")
        if not self.url and not self.query:
            raise ValueError("Either 'url' or 'query' must be provided")
        if self.url and self.query:
            raise ValueError("Provide 'url' or 'query', not both")
