"""Compare fresh Workshop baselines and report verified target-save outcomes.

The target lock coordinates participating raccoon.fm writers only. Spotify does
not provide a conditional replacement, so external edits can still race us.
"""

import logging
import re
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse

from raccoon.enums import ActivityType, SnapshotType
from raccoon.services.activity_log_service import ActivityLogService
from raccoon.services.occurrence_moves import fingerprints, positional_save_fits_budget, verify_occurrences
from raccoon.services.operations.control import propagate_control
from raccoon.services.playlist_lock import playlist_lock
from raccoon.services.playlist_service import PlaylistAccessError, PlaylistService
from raccoon.services.playlist_snapshot_service import PlaylistSnapshotService
from raccoon.services.state_service import StateService
from raccoon.services.storage_limits import StorageLimitReached
from raccoon.services.track_lock_service import TrackLockService
from raccoon.services.workshop_save_plan import (
    READ_PAGE_SIZE,
    SAVE_PLAN_ERRORS,
    ambiguous_groups,
    crosses_identical_rows,
    plan_workshop_save,
)
from raccoon.spotify.api import playlist_item_count
from raccoon.spotify.exceptions import (
    SpotifyAuthError,
    SpotifyForbiddenError,
    SpotifyNotFoundError,
    SpotifyPartialBatchError,
    SpotifyRateLimitError,
    SpotifyWriteRejectedError,
)
from raccoon.spotify.meter import current_meter

logger = logging.getLogger(__name__)
_TRACK_URI = re.compile(r"spotify:track:[A-Za-z0-9]{22}")
_LOCK_WAIT_SECONDS = 2.0
_BATCH_SIZE = 100
_READ_PAGE_SIZE = READ_PAGE_SIZE
# What a complete read uses of each page: the paging keys that prove it whole, and what _represent_track takes from
# a row. Spotify calls a row's track "item" or "track". A filter that names one strips the other, so this names both.
_TRACK_FIELDS = "id,uri,type,name,is_local,duration_ms,external_urls(spotify),artists(name),album(name,images(url))"
_PAGE_FIELDS = f"total,offset,next,items(added_at,is_local,item({_TRACK_FIELDS}),track({_TRACK_FIELDS}))"


def _owner_id(playlist):
    owner = playlist.get("owner")
    return owner.get("id") if isinstance(owner, dict) else None


def require_library_access(api, playlist_id, metadata, owner):
    """Readable collaborative metadata alone does not establish membership."""
    if _owner_id(metadata) == owner:
        return
    from raccoon.services.agent_read import ToolError
    from raccoon.services.owner.library import require_collaboration

    try:
        require_collaboration(api, owner, playlist_id)
    except ToolError as error:
        if error.code == "not_found":
            raise PlaylistAccessError("This playlist is no longer editable.") from None
        raise IncompletePlaylistRead("Could not verify Library access.") from None


class IncompletePlaylistRead(Exception):
    """The response cannot establish one complete, consistent track order."""


class PlaylistChangedDuringRead(IncompletePlaylistRead):
    """The read lacked a stable revision or item count."""


class UnsupportedPlaylistItems(Exception):
    """The playlist contains items Workshop cannot safely represent."""


@dataclass(frozen=True)
class ObservedPlaylist:
    name: str
    track_uris: tuple[str, ...]
    tracks: tuple[dict, ...]
    loaded_at: str
    snapshot_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    # Transport cost only. Exclude from playlist identity, journal and review evidence.
    read_pages: int = field(default=0, compare=False, repr=False)

    @property
    def track_added_at(self) -> list[str | None]:
        return [track.get("added_at") for track in self.tracks]

    def journal_observation(self) -> dict:
        return {
            "track_uris": list(self.track_uris), "track_added_at": self.track_added_at,
            "snapshot_id": self.snapshot_id, "metadata": self.metadata,
        }

    def response_fields(self) -> dict:
        return {
            "current_track_uris": list(self.track_uris),
            "current_tracks": list(self.tracks),
            "loaded_at": self.loaded_at,
            "representable": True,
            "snapshot_id": self.snapshot_id,
        }


@dataclass(frozen=True)
class WorkshopTargetResult:
    """Public target outcome, independent of source-finalization workflows."""

    target_status: str
    message: str
    http_status: int = 200
    error_code: str | None = None
    requires_refresh: bool = False
    confirmed_batches: int = 0
    total_batches: int = 0
    retryable: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "success": self.http_status == 200,
            "message": self.message,
            "target_status": self.target_status,
            "error_code": self.error_code,
            "requires_refresh": self.requires_refresh,
            "confirmed_batches": self.confirmed_batches,
            "total_batches": self.total_batches,
            "retryable": self.retryable,
            **self.extra,
        }


class WorkshopCommitService:
    def __init__(self, api):
        self.api = api
        self.playlists = PlaylistService(api)

    def check_access(self, playlist_id: str, user_spotify_id: str) -> None:
        """Fail as a complete read would for an account that cannot edit the playlist, without reading its rows.

        Everyone who edits a playlist shares its locks, whatever their workspace. Work that reads Spotify under
        a lock runs this first, so an account without access never keeps the others waiting. It proves nothing
        about later: the work under the lock checks again.
        """
        metadata = self.playlists.validate_user_can_edit(playlist_id, user_spotify_id, revision=True)
        if _owner_id(metadata) != user_spotify_id:
            # The collaborative mark says nothing about this account, so read the item count too.
            self.api.get_playlist_items_raw(playlist_id, fields="total", limit=1)

    def read_current(self, playlist_id: str, workspace) -> WorkshopTargetResult:
        """Read without resetting session state or mutating any playlist."""
        try:
            self.check_access(playlist_id, workspace.spotify_connection.spotify_id)
            with playlist_lock(playlist_id, timeout_s=_LOCK_WAIT_SECONDS) as acquired:
                if not acquired:
                    return self._busy()
                observed, failure = self._fresh_read(playlist_id, workspace)
                return failure or WorkshopTargetResult(
                    "not_written",
                    "Current Spotify playlist loaded.",
                    extra=observed.response_fields(),
                )
        except SpotifyForbiddenError as error:
            raise PlaylistAccessError(
                "Spotify refused access to this playlist."
            ) from error
        except (SpotifyAuthError, PlaylistAccessError):
            raise
        except Exception as error:
            propagate_control(error)
            self._log_failure("read", playlist_id, error)
            return self._read_failed()

    def commit(
        self,
        playlist_id: str,
        workspace,
        session,
        baseline_track_uris: list[str],
        track_uris: list[str],
        sources: list | None = None,
        baseline_added_at: list | None = None,
    ) -> WorkshopTargetResult:
        try:
            with playlist_lock(playlist_id, timeout_s=_LOCK_WAIT_SECONDS) as acquired:
                if not acquired:
                    return self._busy()
                prepared = self.prepare_commit(
                    playlist_id, workspace, baseline_track_uris, track_uris, sources=sources,
                    baseline_added_at=baseline_added_at,
                )
                return self.apply_prepared(prepared, workspace, session)
        except SpotifyForbiddenError as error:
            raise PlaylistAccessError(
                "Spotify refused access to this playlist."
            ) from error
        except (SpotifyAuthError, PlaylistAccessError):
            raise
        except Exception as error:
            propagate_control(error)
            # This boundary covers failure to acquire the coordination resource.
            # Every dispatched write is classified inside _write_and_verify.
            self._log_failure("coordination", playlist_id, error)
            return WorkshopTargetResult(
                "not_written",
                "Could not prepare this save. Your draft is still here.",
                502,
                "prewrite_failed",
                retryable=True,
            )

    def prepare_commit(self, playlist_id, workspace, baseline_track_uris, track_uris, sources=None, *,
                       positional=False, baseline_added_at=None, preserve_occurrences=False,
                       baseline_snapshot_id=None, reviewed_mode=None):
        """Read and calculate a complete JSON action without performing any effects.

        The lock is owned by the caller. Each occurrence's track representation
        is frozen separately, including added_at; URI-indexed reconstruction
        would lose the provenance of duplicates. ``baseline_added_at`` is the
        ordered added_at of the rows the draft was loaded from. A replacement
        with this evidence must still match its source rows, even if a swap
        left the URI order unchanged. Absent means a legacy draft.
        Confirmed reorders set preserve_occurrences for a complete permutation,
        including when every track URI is unique.
        """
        baseline, desired = tuple(baseline_track_uris), tuple(track_uris)
        try:
            observed, failure = self._fresh_read(playlist_id, workspace)
        except SpotifyForbiddenError as error:
            raise PlaylistAccessError("Spotify refused access to this playlist.") from error
        prepared = {
            "version": 1, "kind": "workshop_commit", "target_id": playlist_id,
            "before": None, "desired_track_uris": list(desired), "changed": False,
            "sources": None if sources is None else list(sources),
            "mode": "replace", "initial_outcome": None, "initial_result": None, "desired_added_at": None,
        }
        if failure:
            prepared["initial_result"] = asdict(failure)
            return prepared
        prepared["before"] = {
            "name": observed.name, "track_uris": list(observed.track_uris),
            "tracks": deepcopy(list(observed.tracks)), "loaded_at": observed.loaded_at,
            "snapshot_id": observed.snapshot_id, "metadata": deepcopy(observed.metadata),
        }
        if baseline_snapshot_id is not None:
            if observed.snapshot_id != baseline_snapshot_id:
                prepared["initial_result"] = self._stale_draft(observed)
                return prepared
            prepared["reviewed_snapshot_id"] = baseline_snapshot_id
        if reviewed_mode is not None:
            return self._prepare_reviewed(
                prepared, observed, baseline, desired, sources, baseline_added_at, baseline_snapshot_id, reviewed_mode,
            )
        if preserve_occurrences or (positional and self._needs_positional_move(baseline, desired, sources)):
            return self._prepare_positional(
                prepared, observed, baseline, desired, sources, baseline_added_at, baseline_snapshot_id,
            )
        if baseline_added_at is not None and (
            observed.track_uris != baseline or observed.track_added_at != list(baseline_added_at)
        ):
            prepared["initial_result"] = self._stale_draft(observed)
        elif observed.track_uris == desired == baseline and sources is not None and None in sources:
            # A URI-only no-op cannot prove a requested removal and re-addition.
            prepared["initial_result"] = asdict(WorkshopTargetResult(
                "not_written", SAVE_PLAN_ERRORS["same_uri_replacement"],
                409, "same_uri_replacement", extra=observed.response_fields(),
            ))
        elif observed.track_uris == desired:
            prepared["initial_outcome"] = "already_applied"
        elif observed.track_uris != baseline:
            prepared["initial_result"] = self._stale_draft(observed)
        else:
            prepared["initial_outcome"] = "saved"
            prepared["changed"] = True
        return prepared

    def _prepare_reviewed(self, prepared, observed, baseline, desired, sources, added_at, snapshot_id, reviewed_mode):
        plan = plan_workshop_save(
            baseline, desired, sources, added_at, snapshot_id,
            reviewed_mode=reviewed_mode, observed_pages=observed.read_pages,
        )
        if plan.error or plan.mode != reviewed_mode:
            prepared["initial_result"] = asdict(self.save_plan_failure(plan.error or "review_mode_changed"))
        elif observed.track_uris != baseline or observed.track_added_at != list(added_at):
            prepared["initial_result"] = self._stale_draft(observed)
        elif plan.mode == "unchanged":
            prepared.update(initial_outcome="already_applied", desired_added_at=list(added_at),
                            baseline_snapshot_id=observed.snapshot_id)
        else:
            prepared.update(mode=plan.mode, initial_outcome="saved", changed=True)
            if plan.mode in {"add", "remove"}:
                prepared.update(membership_uris=list(plan.uris), insertion_position=plan.position)
        return prepared

    @staticmethod
    def save_plan_failure(error):
        return WorkshopTargetResult(
            "not_written", SAVE_PLAN_ERRORS[error],
            422 if error == "positional_save_too_large" else 409, error,
            requires_refresh=error in {"occurrence_snapshot_required", "review_mode_changed"},
        )

    @staticmethod
    def _stale_draft(observed):
        return asdict(WorkshopTargetResult(
            "not_written",
            "Spotify changed since this draft was loaded. Your draft is "
            "still here. Review the current playlist before saving.",
            409, "stale_draft", True, extra=observed.response_fields(),
        ))

    @staticmethod
    def _needs_positional_move(baseline, desired, sources):
        """A pure rearrangement of a playlist that repeats a URI: a URI list cannot say which copy goes where."""
        return (
            sources is not None and len(sources) == len(baseline) == len(desired)
            and len(set(baseline)) < len(baseline)
            and all(type(source) is int for source in sources)
            and sorted(sources) == list(range(len(sources)))
        )

    def _prepare_positional(self, prepared, observed, baseline, desired, sources, baseline_added_at, snapshot_id):
        """Decide, from the fresh rows' own (uri, added_at), whether positional moves are needed.

        Equal URI lists do not mean equal rows: a swap of two copies leaves the URIs unchanged.
        """
        fresh = fingerprints(observed.tracks)
        stale = self._stale_draft(observed)
        if baseline_added_at is None:
            if observed.track_uris != baseline:
                # A legacy draft has no evidence of which copies belonged in the desired order.
                prepared["initial_result"] = stale
                return prepared
            loaded = fresh
        else:
            if len(baseline_added_at) != len(baseline):
                prepared["initial_result"] = stale
                return prepared
            loaded = list(zip(baseline, baseline_added_at))
        target = [loaded[source] for source in sources]
        if [uri for uri, _ in target] != list(desired) or (fresh != loaded and fresh != target):
            prepared["initial_result"] = stale
        elif crosses_identical_rows(baseline, [stamp for _, stamp in loaded], sources):
            prepared["initial_result"] = asdict(self.save_plan_failure("indistinguishable_occurrences"))
        elif sources != list(range(len(sources))) and not snapshot_id and ambiguous_groups(
            baseline, [stamp for _, stamp in loaded],
        ):
            prepared["initial_result"] = asdict(self.save_plan_failure("occurrence_snapshot_required"))
        elif fresh == target:
            prepared["initial_outcome"] = "already_applied"
        elif positional_save_fits_budget(sources, read_page_size=_READ_PAGE_SIZE, observed_pages=observed.read_pages):
            prepared.update(mode="move", initial_outcome="saved", changed=True)
        else:
            prepared["initial_result"] = asdict(self.save_plan_failure("positional_save_too_large"))
        prepared["desired_added_at"] = [stamp for _, stamp in target]
        return prepared

    def apply_prepared(self, prepared, workspace, session, *, execution=None):
        """Apply an immutable action, retaining its original before on recovery."""
        if prepared["initial_result"] is not None:
            return WorkshopTargetResult(**deepcopy(prepared["initial_result"]))
        frozen = prepared["before"]
        before = ObservedPlaylist(
            name=frozen["name"], track_uris=tuple(frozen["track_uris"]),
            tracks=tuple(deepcopy(frozen["tracks"])), loaded_at=frozen["loaded_at"],
            snapshot_id=frozen["snapshot_id"], metadata=deepcopy(frozen["metadata"]),
        )
        playlist_id, desired = prepared["target_id"], tuple(prepared["desired_track_uris"])
        if not prepared["changed"]:
            observed = before
            if execution is not None:
                execution.check_pending_control()
                verified = self._verified_result("already_applied", desired, 0)
                observed, failure = self._fresh_read(playlist_id, workspace)
                if failure:
                    return failure
                if observed.track_uris != desired:
                    return self._unknown(0, 0, observed.response_fields())
                snapshot = prepared.get("baseline_snapshot_id")
                if snapshot and observed.snapshot_id != snapshot:
                    return WorkshopTargetResult(**self._stale_draft(observed))
                desired_added_at = prepared.get("desired_added_at")
                sources = prepared.get("sources")
                if ("desired_added_at" not in prepared
                        and self._needs_positional_move(before.track_uris, desired, sources)):
                    # A prepared action from the old format can prove a no-op
                    # only if its frozen rows already satisfy the permutation.
                    frozen_rows = fingerprints(before.tracks)
                    if not verify_occurrences(frozen_rows, sources, frozen_rows):
                        return self._unknown(0, 0, observed.response_fields())
                    desired_added_at = before.track_added_at
                if (self._needs_positional_move(before.track_uris, desired, sources)
                        and crosses_identical_rows(before.track_uris, before.track_added_at, sources)):
                    return self.save_plan_failure("indistinguishable_occurrences")
                if desired_added_at is not None:
                    if observed.track_added_at != desired_added_at:
                        return self._unknown(0, 0, observed.response_fields())
                    execution.journal.observe_resource(
                        playlist_id, occurrences=True, expected_baseline=observed.journal_observation(),
                    )
                execution.protect_verified("direct.publication.v1", verified)
            return self._confirmed(
                "already_applied", playlist_id, workspace, session, before, observed, 0, execution=execution,
            )
        plan_id, snapshot = None, None
        mode = prepared.get("mode", "replace")
        moving = mode == "move"
        if moving:
            # Also protect actions frozen before the reviewed snapshot was carried into execution.
            if crosses_identical_rows(before.track_uris, before.track_added_at, prepared["sources"]):
                return self.save_plan_failure("indistinguishable_occurrences")
            if not prepared.get("reviewed_snapshot_id") and ambiguous_groups(before.track_uris, before.track_added_at):
                return self.save_plan_failure("occurrence_snapshot_required")
        if mode != "replace" and execution is None:
            return WorkshopTargetResult(
                "not_written", "This edit could not be saved safely. Your draft is still here.",
                502, "prewrite_failed", retryable=True,
            )
        if execution is None:
            self._snapshot(workspace.id, playlist_id, before)
        else:
            execution.check_pending_control()
            expected = {
                "track_uris": list(before.track_uris), "snapshot_id": before.snapshot_id,
                "metadata": deepcopy(before.metadata),
            }
            if moving:
                expected["track_added_at"] = before.track_added_at
                plan_id = execution.journal.ensure_move(
                    playlist_id, desired, prepared["sources"], expected_baseline=expected,
                )
            elif mode == "add":
                plan_id = execution.journal.ensure_add(
                    playlist_id, prepared["membership_uris"], prepared["insertion_position"],
                    expected_baseline=expected,
                )
            elif mode == "remove":
                plan_id = execution.journal.ensure_remove(
                    playlist_id, prepared["membership_uris"], expected_baseline=expected,
                )
            else:
                plan_id = execution.journal.ensure_replace(playlist_id, desired, expected_baseline=expected)
            snapshot = self._optional_local_step(execution, "snapshot", lambda bookkeeping: bookkeeping.snapshot(
                playlist_id, before.name, list(before.track_uris), SnapshotType.AUTO_PRE_COMMIT,
                "Before workshop commit", auto=True,
            ))
        result = self._write_and_verify(
            playlist_id, workspace, session, before, desired, execution=execution, plan_id=plan_id,
            sources=prepared.get("sources"), mode=mode,
            membership_uris=prepared.get("membership_uris"), position=prepared.get("insertion_position"),
        )
        if snapshot is not None:
            result = replace(result, extra={**result.extra, "bookkeeping": {
                **result.extra.get("bookkeeping", {}), "snapshot": snapshot["status"],
            }})
            if snapshot["status"] == "failed" and result.target_status == "saved":
                message = f"{result.message} No snapshot of the previous order was stored. {snapshot.get('reason', '')}"
                result = replace(result, message=message.rstrip())
        return result

    def _fresh_read(self, playlist_id, workspace):
        """Return (observed, None), or (None, a not-written result) on failure."""
        try:
            return self._read_current(playlist_id, workspace.spotify_connection.spotify_id), None
        except UnsupportedPlaylistItems:
            return None, self._unsupported()
        except (SpotifyAuthError, PlaylistAccessError, SpotifyForbiddenError):
            raise
        except Exception as error:
            propagate_control(error)
            self._log_failure("read", playlist_id, error)
            return None, self._read_failed()

    def read_complete(self, playlist_id: str, user_spotify_id: str, *, require_owner=False,
                      require_membership=False) -> ObservedPlaylist:
        """Read and authorize a complete fresh order, without acquiring a lock.

        Source finalizers need this reader without nesting the nonreentrant
        target lock. This method does not promise coordination with writers.
        Exceptions preserve whether observation or authorization failed.
        """
        return self._read_current(playlist_id, user_spotify_id, require_owner=require_owner,
                                  require_membership=require_membership)

    def read_track_at(self, playlist_id: str, user_spotify_id: str, position: int, snapshot_id: str) -> dict:
        """Authorize and read one Spotify row within the supplied stable revision."""
        before = self.playlists.validate_user_can_edit(playlist_id, user_spotify_id, skip_cache=True)
        if before.get("snapshot_id") != snapshot_id:
            raise PlaylistChangedDuringRead()
        page = self.api.get_playlist_items_raw(playlist_id, limit=1, offset=position)
        if not isinstance(page, dict):
            raise IncompletePlaylistRead()
        items, total, offset = page.get("items"), page.get("total"), page.get("offset")
        if (
            type(offset) is not int or offset != position
            or type(total) is not int or total <= position
            or not isinstance(items, list) or len(items) != 1
        ):
            raise IncompletePlaylistRead()
        after = self.api.get_playlist(playlist_id, skip_cache=True)
        if not isinstance(after, dict) or after.get("snapshot_id") != snapshot_id:
            raise PlaylistChangedDuringRead()
        for metadata in (before, after):
            count = playlist_item_count(metadata, default=None)
            if count is not None and count != total:
                raise PlaylistChangedDuringRead()
        return self._represent_track(items[0])

    def _read_current(self, playlist_id: str, user_spotify_id: str, *, require_owner=False,
                      require_membership=False) -> ObservedPlaylist:
        before = self.playlists.validate_user_can_edit(playlist_id, user_spotify_id, revision=True)
        if require_owner and _owner_id(before) != user_spotify_id:
            raise PlaylistAccessError("Choose a playlist you own.")
        if require_membership:
            require_library_access(self.api, playlist_id, before, user_spotify_id)
        tracks, total, offset, read_pages = [], None, 0, 0
        while True:
            read_pages += 1
            page = self.api.get_playlist_items_raw(
                playlist_id,
                fields=_PAGE_FIELDS,
                limit=_READ_PAGE_SIZE,
                offset=offset,
            )
            current_meter().pages += 1
            if not isinstance(page, dict):
                raise IncompletePlaylistRead()
            items, page_total = page.get("items"), page.get("total")
            if (
                not isinstance(items, list)
                or type(page_total) is not int
                or page_total < 0
                or type(page.get("offset")) is not int
                or page["offset"] != offset
                or len(items) > _READ_PAGE_SIZE
            ):
                raise IncompletePlaylistRead()
            if total is not None and page_total != total:
                raise PlaylistChangedDuringRead()
            total = page_total
            end = offset + len(items)
            if end > total:
                raise PlaylistChangedDuringRead()
            if end < total and not items:
                raise IncompletePlaylistRead()
            for entry in items:
                tracks.append(self._represent_track(entry))
            next_page = page.get("next")
            if end == total:
                if next_page:
                    raise IncompletePlaylistRead()
                break
            if not isinstance(next_page, str):
                raise IncompletePlaylistRead()
            next_offsets = parse_qs(urlparse(next_page).query).get("offset")
            if next_offsets != [str(end)]:
                raise IncompletePlaylistRead()
            offset = end

        # A collaborator can lose edit access without the playlist snapshot changing.
        after = self.playlists.validate_user_can_edit(playlist_id, user_spotify_id, revision=True)
        if not isinstance(after, dict):
            raise IncompletePlaylistRead()
        if require_owner and _owner_id(after) != user_spotify_id:
            raise PlaylistAccessError("Choose a playlist you own.")
        if require_membership and _owner_id(after) != _owner_id(before):
            raise PlaylistChangedDuringRead()
        # A stable count alone misses order-only changes between pages. Fail
        # closed when Spotify omits the revision needed to bracket this read.
        snapshot_id = before.get("snapshot_id")
        if not isinstance(snapshot_id, str) or not snapshot_id or snapshot_id != after.get("snapshot_id"):
            raise PlaylistChangedDuringRead()
        for metadata in (before, after):
            count = playlist_item_count(metadata, default=None)
            if count is not None and count != total:
                raise PlaylistChangedDuringRead()
        current_meter().playlist_reads += 1
        return ObservedPlaylist(
            name=before.get("name", "Playlist"),
            track_uris=tuple(track["uri"] for track in tracks),
            tracks=tuple(tracks),
            loaded_at=datetime.now(timezone.utc).isoformat(),
            snapshot_id=snapshot_id,
            read_pages=read_pages,
            metadata={name: deepcopy(before.get(name)) for name in ("name", "public", "description")},
        )

    @staticmethod
    def _represent_track(entry: Any) -> dict:
        if not isinstance(entry, dict) or entry.get("is_local"):
            raise UnsupportedPlaylistItems()
        track = entry.get("item") or entry.get("track")
        if (
            not isinstance(track, dict)
            or track.get("is_local")
            or track.get("type", "track") != "track"
            or not isinstance(track.get("uri"), str)
            or not _TRACK_URI.fullmatch(track["uri"])
        ):
            raise UnsupportedPlaylistItems()
        album = track.get("album") or {}
        images = album.get("images") or []
        return {
            "id": track.get("id") or track["uri"].rsplit(":", 1)[1],
            "uri": track["uri"],
            "name": track.get("name", "Track"),
            "artists": [
                artist.get("name", "Unknown") for artist in track.get("artists", [])
            ],
            "duration_ms": track.get("duration_ms", 0),
            "added_at": entry.get("added_at"),
            "is_local": False,
            "album_name": album.get("name", ""),
            "album_image_url": images[0].get("url", "") if images else "",
            "track_url": (track.get("external_urls") or {}).get("spotify", ""),
        }

    def _write_and_verify(self, playlist_id, workspace, session, before, desired, *, execution=None, plan_id=None,
                          sources=None, mode="replace", membership_uris=None, position=None):
        moving = mode == "move"
        total = max(1, (len(desired) + _BATCH_SIZE - 1) // _BATCH_SIZE)
        if execution is not None:
            total = len(execution.journal.doc["plans"][plan_id]["batches"])
        verified = self._verified_result("saved", desired, total)
        try:
            if moving:
                self.api.reorder_playlist_tracks(playlist_id, list(desired), list(sources))
            elif mode == "add":
                self.api.playlist_add_items(playlist_id, membership_uris, position)
            elif mode == "remove":
                self.api.playlist_remove_items(playlist_id, membership_uris)
            else:
                self.playlists.update_playlist_tracks(playlist_id, list(desired))
            if execution is not None:
                execution.check_pending_control()
        except SpotifyPartialBatchError as error:
            propagate_control(error)
            self._log_failure("write", playlist_id, error)
            if execution is not None:
                return self._journal_partial(execution, plan_id) or self._first_write_failure(error.cause, total)
            if error.completed_batches:
                return WorkshopTargetResult(
                    "partial",
                    "Spotify received part of this save. Check the playlist before trying again.",
                    502,
                    "partial_write",
                    True,
                    error.completed_batches,
                    error.total_batches,
                )
            return self._first_write_failure(error.cause, total)
        except (SpotifyAuthError, SpotifyForbiddenError):
            partial = self._journal_partial(execution, plan_id)
            if partial is not None:
                return partial
            raise
        except Exception as error:
            propagate_control(error)
            self._log_failure("write", playlist_id, error)
            return self._journal_partial(execution, plan_id) or self._first_write_failure(error, total)

        try:
            observed = self._read_current(playlist_id, workspace.spotify_connection.spotify_id)
        except Exception as error:
            if moving and isinstance(error, PlaylistChangedDuringRead):
                execution.journal.settle_move_readback(playlist_id, None)
            propagate_control(error)
            self._log_failure("verification", playlist_id, error)
            return self._unknown(total, total)
        if moving:
            execution.journal.settle_move_readback(playlist_id, observed.journal_observation())
            final_batch = execution.journal.doc["plans"][plan_id]["batches"][-1]
            if observed.snapshot_id != final_batch["snapshot_id"] or not verify_occurrences(
                fingerprints(before.tracks), sources, fingerprints(observed.tracks),
            ):
                return self._unknown(total, total, observed.response_fields())
        if observed.track_uris != desired:
            return self._unknown(total, total, observed.response_fields())
        if mode in {"add", "remove"}:
            final_batch = execution.journal.doc["plans"][plan_id]["batches"][-1]
            if observed.snapshot_id != final_batch["snapshot_id"] or any(
                observed.tracks[slot].get("added_at") != before.tracks[source].get("added_at")
                for slot, source in enumerate(sources) if source is not None
            ):
                return self._unknown(total, total, observed.response_fields())
        if execution is not None:
            execution.protect_verified("direct.publication.v1", verified)
        return self._confirmed(
            "saved", playlist_id, workspace, session, before, observed, total, execution=execution,
            sources=sources, moving=moving,
        )

    @staticmethod
    def _verified_result(status, desired, batches):
        """Prepare a public fallback before the provider's verification boundary."""
        return WorkshopTargetResult(
            status, "Playlist contents were verified on Spotify.",
            confirmed_batches=batches, total_batches=batches,
            extra={"saved_track_uris": list(desired), "current_track_uris": list(desired),
                   "representable": True, "bookkeeping": {"history": "unknown"}},
        ).to_dict()

    @staticmethod
    def _journal_partial(execution, plan_id):
        if execution is None:
            return None
        batches = execution.journal.doc["plans"][plan_id]["batches"]
        confirmed = sum(item["state"] == "acknowledged" for item in batches)
        if not confirmed:
            return None
        return WorkshopTargetResult(
            "partial", "Spotify received part of this save. Check the playlist before trying again.",
            502, "partial_write", True, confirmed, len(batches),
        )

    def _first_write_failure(self, error, total):
        if isinstance(error, (SpotifyAuthError, SpotifyForbiddenError)):
            raise error
        if isinstance(
            error,
            (SpotifyWriteRejectedError, SpotifyRateLimitError, SpotifyNotFoundError),
        ):
            return WorkshopTargetResult(
                "not_written",
                "Spotify did not accept this save. Your draft is still here.",
                502,
                "prewrite_failed",
                total_batches=total,
                retryable=True,
            )
        return self._unknown(0, total)

    @staticmethod
    def _confirmed(status, playlist_id, workspace, session, before, observed, batches, *, execution=None, sources=None,
                   moving=False):
        before_uris, saved_uris = list(before.track_uris), list(observed.track_uris)
        # An already-applied draft has no write to map. Match its pins
        # against the current rows directly.
        pin_baseline = before if status == "saved" else observed
        row_identity = {
            "sources": sources if status == "saved" else None,
            "before_uris": list(pin_baseline.track_uris),
            "before_added_at": pin_baseline.track_added_at,
            "after_added_at": observed.track_added_at,
            "before_snapshot_id": pin_baseline.snapshot_id,
            "after_snapshot_id": observed.snapshot_id,
        }
        extra = {**observed.response_fields(), "saved_track_uris": saved_uris}
        if execution is not None:
            execution.protect_verified("direct.publication.v1", WorkshopTargetResult(
                status, "Playlist contents were verified on Spotify.",
                confirmed_batches=batches, total_batches=batches,
                extra={**extra, "bookkeeping": {"history": "unknown"}},
            ).to_dict())
            execution.check_pending_control()
            facts = {}
            try:
                # One assignment keeps a failed history calculation from
                # publishing a partially advanced pointer.
                state = StateService.record_verified_change(
                    session, playlist_id, before_uris=before_uris, after_uris=saved_uris,
                )
                extra["playlist_state"] = state.to_dict()
                facts["history"] = "confirmed"
            except Exception as error:
                propagate_control(error)
                execution.mark_history_unconfirmed()
                facts["history"] = "failed"
                WorkshopCommitService._log_failure("history", playlist_id, error)
            locks = WorkshopCommitService._optional_local_step(
                execution, "locks", lambda bookkeeping: bookkeeping.reconcile_locks(
                    playlist_id, saved_uris, **row_identity,
                ),
            )
            facts["locks"] = locks["status"]
            if status == "saved":
                from raccoon.models.activity_feed import operation_activity_type

                kind = operation_activity_type(execution.operation)
                activity = WorkshopCommitService._optional_local_step(
                    execution, "activity", lambda bookkeeping: bookkeeping.activity(
                        kind,
                        f"Shuffle completed for '{observed.name}'" if kind == ActivityType.SHUFFLE
                        else f"Committed workshop changes to '{observed.name}'",
                        playlist_id=playlist_id, playlist_name=observed.name,
                        metadata={"track_count": len(observed.track_uris)},
                    ),
                )
                facts["activity"] = activity["status"]
            extra["bookkeeping"] = facts
            saved = ("Playlist saved to Spotify! Tracks were moved in place, so each keeps its added date."
                     if moving else "Playlist saved to Spotify!")
            return WorkshopTargetResult(
                status, saved if status == "saved" else "This order is already on Spotify.",
                confirmed_batches=batches, total_batches=batches, extra=extra,
            )
        # Bookkeeping cannot turn a verified Spotify save into a retry prompt.
        try:
            state = StateService.ensure_playlist_initialized(
                session, playlist_id, before_uris
            )
            # Undo must restore the actual pre-save order, including edits
            # outside this draft, rather than an older session state.
            pending = [before_uris, saved_uris] if status == "saved" else [saved_uris]
            for uris in pending:
                if StateService.get_current_uris(session, playlist_id) != uris:
                    state = StateService.record_new_state(
                        session, playlist_id, list(uris)
                    )
            extra["playlist_state"] = state.to_dict()
            TrackLockService.safe_reconcile_positions(
                workspace.id, playlist_id, list(saved_uris), **row_identity
            )
            if status == "saved":
                ActivityLogService.log(
                    workspace_id=workspace.id,
                    activity_type=ActivityType.WORKSHOP_COMMIT,
                    description=f"Committed workshop changes to '{observed.name}'",
                    playlist_id=playlist_id,
                    playlist_name=observed.name,
                    metadata={"track_count": len(observed.track_uris)},
                )
        except Exception as error:
            propagate_control(error)
            WorkshopCommitService._log_failure("bookkeeping", playlist_id, error)
        return WorkshopTargetResult(
            status,
            (
                "Playlist saved to Spotify!"
                if status == "saved"
                else "This order is already on Spotify."
            ),
            confirmed_batches=batches,
            total_batches=batches,
            extra=extra,
        )

    @staticmethod
    def _optional_local_step(execution, name, callback):
        from raccoon.services.operations.bookkeeping import OperationBookkeeping

        def record(session):
            bookkeeping = OperationBookkeeping(session, execution.workspace.id, execution.lease.operation_id)
            failure = {"status": "failed", "value": None}

            def effect():
                try:
                    value = callback(bookkeeping)
                except StorageLimitReached as error:
                    # Written for the account's owner. Any other error stays in the log.
                    failure["reason"] = str(error)
                    raise
                return {"status": "skipped" if value is None else "completed", "value": value}

            return bookkeeping.optional(effect, fallback=failure)

        return execution.local_step(f"workshop.{name}.v1", record)

    @staticmethod
    def _snapshot(workspace_id, playlist_id, observed):
        try:
            if PlaylistSnapshotService.is_auto_snapshot_enabled(workspace_id):
                PlaylistSnapshotService.create_snapshot(
                    workspace_id=workspace_id,
                    playlist_id=playlist_id,
                    playlist_name=observed.name,
                    track_uris=list(observed.track_uris),
                    snapshot_type=SnapshotType.AUTO_PRE_COMMIT,
                    trigger_description="Before workshop commit",
                )
        except Exception as error:
            propagate_control(error)
            WorkshopCommitService._log_failure("snapshot", playlist_id, error)

    @staticmethod
    def _log_failure(stage, playlist_id, error):
        # Exception strings may contain upstream response bodies or credentials.
        logger.warning(
            "Workshop %s failed for %s (%s)", stage, playlist_id, type(error).__name__
        )

    @staticmethod
    def _busy():
        return WorkshopTargetResult(
            "not_written",
            "Another operation is updating this playlist. Your draft is still here.",
            409,
            "operation_in_progress",
            True,
            retryable=True,
        )

    @staticmethod
    def _unsupported():
        return WorkshopTargetResult(
            "not_written",
            "This playlist contains items Workshop cannot safely save. Your draft is still here.",
            409,
            "unsupported_playlist_items",
            True,
            extra={"representable": False},
        )

    @staticmethod
    def _read_failed():
        return WorkshopTargetResult(
            "not_written",
            "Could not read the complete Spotify playlist. Your draft is still here.",
            502,
            "upstream_read_failed",
            True,
            retryable=True,
        )

    @staticmethod
    def _unknown(confirmed, total, extra=None):
        return WorkshopTargetResult(
            "unknown",
            "Spotify may have changed. Check the playlist before trying again.",
            502,
            "write_unverified",
            True,
            confirmed,
            total,
            extra=extra or {},
        )
