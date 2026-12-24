"""Prove a run's access to its playlists before it takes their locks and its turn.

Everyone who edits a playlist shares its locks and waits for the run that has its turn, whatever their
workspace. So a run first asks Spotify whether its account can edit the playlist, while others go on. Its
handler still authorizes every read under the locks.
"""

from copy import deepcopy
from datetime import datetime, timedelta, timezone

from raccoon.services.operations.control import error_chain, read_retry_delay
from raccoon.services.operations.journal import (
    READ_DEFERRAL_LIMIT,
    READ_DEFERRAL_WINDOW_SECONDS,
    OperationDeferred,
    read_retry_exhausted,
)
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked, SpotifyDispatchBusy
from raccoon.spotify.exceptions import SpotifyError, spotify_failure_of

FIRST_CHECK_SECONDS = 20  # For each playlist, as one request may spend.
DETAIL_READS = frozenset(("get_playlist", "get_playlist_summary"))
ITEM_READS = frozenset(("get_playlist_items_raw", "get_playlist_tracks"))
# What each kind reads of its playlists, so that the check refuses only what the run itself would be refused.
# pending_dismiss is left out on purpose: it empties the account's own inbox and never reads the playlist.
FIRST_READS = {
    **dict.fromkeys(("pair_create", "raid_link_create", "setup_playlist_create", "visibility"), "details"),
    **dict.fromkeys((
        "drip_now", "operation_restore", "raid_and_drip", "raid_now", "schedule_run", "shuffle", "snapshot_restore",
        "unarchive", "undo", "workshop_archive_append", "workshop_commit", "workshop_finalize_raids",
        "workshop_finalize_restore",
    ), "items"),
}


class AccessWaits:
    """Bound how long a run stays in the queue because Spotify cannot check its access.

    The budget is the one a started run has for a read. It is kept in memory, because a queued run has no
    journal: a worker that starts again counts from zero.
    """

    def __init__(self):
        self._waits = {}

    def wait(self, operation_id, error):
        """Raise OperationDeferred while the run can still wait, then return the error that ends it.

        A spent budget stays spent for the run's other playlists, until settle.
        """
        now, window = datetime.now(timezone.utc), timedelta(seconds=READ_DEFERRAL_WINDOW_SECONDS)
        busy = next((item for item in error_chain(error) if isinstance(item, SpotifyDispatchBusy)), None)
        if busy is not None:
            # A busy workspace delays a run and never fails it.
            raise OperationDeferred(now + timedelta(seconds=busy.retry_after)) from error
        self._waits = {key: value for key, value in self._waits.items() if now - value[1] < 2 * window}
        attempts, since = self._waits.get(operation_id, (0, now))
        remaining = (since + window - now).total_seconds()
        if attempts + 1 >= READ_DEFERRAL_LIMIT or remaining <= 0:
            return read_retry_exhausted()
        self._waits[operation_id] = attempts + 1, since
        raise OperationDeferred(now + timedelta(seconds=min(read_retry_delay(error), remaining))) from error

    def settle(self, operation_id):
        self._waits.pop(operation_id, None)


class CheckedSpotify:
    """A run's client that repeats what the first check read of a playlist it found refused.

    The handler still decides what a refusal means and words it. It only no longer waits for Spotify to refuse
    again while the run has the playlist's turn. Every other call goes to Spotify.

    ``ended`` is a refusal of the account or its app. It broke the connection, so no call may be sent any more
    and each one repeats that refusal, which says why.
    """

    def __init__(self, api, refused, ended=None):
        self._api, self._refused, self._ended = api, refused, ended

    def __getattr__(self, name):
        value = getattr(self._api, name)
        if self._ended is not None and name != "close" and callable(value):
            return self._repeat
        if name not in DETAIL_READS and name not in ITEM_READS:
            return value

        def read(playlist_id, *args, **kwargs):
            details, error = self._refused.get(playlist_id, (None, None))
            if details is not None and name in DETAIL_READS:
                return deepcopy(details)
            if error is not None:
                raise error
            return value(playlist_id, *args, **kwargs)

        return read

    def _repeat(self, *_args, **_kwargs):
        raise self._ended


def check_access(api, account, kind, playlist_ids, unavailable):
    """Ask whether ``account`` can edit each playlist, and return the client that the run goes on with.

    ``unavailable(error)`` decides about a playlist that Spotify could not answer for: it raises to try again
    later, or returns the error that the run ends with. An unexpected failure is raised.
    """
    refused = {}
    for playlist_id in playlist_ids:
        details = error = None
        try:
            details = api.get_playlist_summary(playlist_id, include_revision=True)
            if (details.get("owner") or {}).get("id") == account:
                continue
            if details.get("collaborative"):
                if FIRST_READS[kind] == "details":
                    continue
                # That mark says nothing about this account. Spotify shows the items only to editors.
                api.get_playlist_items_raw(playlist_id, fields="total", limit=1)
                continue
        except Exception as failure:
            if spotify_failure_of(failure) is not None:
                return CheckedSpotify(api, refused, ended=failure)
            if read_retry_delay(failure) is not None:
                details, error = None, unavailable(failure)
            elif isinstance(failure, SpotifyError) and not isinstance(failure, SpotifyDispatchBlocked):
                error = failure
            else:
                raise
        refused[playlist_id] = details, error
    return CheckedSpotify(api, refused) if refused else api
