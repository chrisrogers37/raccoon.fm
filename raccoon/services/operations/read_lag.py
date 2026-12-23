"""Keep a routine's last look at its playlists clear of Spotify's read lag."""

import time

from raccoon.spotify.deadline import bounded_sleep


class ReadLag:
    """Know when a step's preparation first read each playlist completely, and wait until that lies long enough back.

    For a moment after a change Spotify can still return the old track list, already under the new revision. A step
    whose complete reads all fall into that moment would write the old list over the change, and each check of the
    revision would agree.
    """

    def __init__(self, seconds):
        self.seconds = seconds
        self.restart()

    def restart(self):
        """Begin a preparation. The time counts from here for a playlist that is not read completely before the wait."""
        self._started, self._first, self._wait_between = time.monotonic(), {}, set()

    def note(self, playlist_id):
        """Note the end of a complete read. Only a playlist's first one counts."""
        self._first.setdefault(playlist_id, time.monotonic())

    def wait(self, playlist_ids):
        """Wait, within the attempt's time limit, until the lag has passed for all of them."""
        # A read that follows a wait must not start the time again.
        began = max(self._first.setdefault(playlist_id, self._started) for playlist_id in playlist_ids)
        left = began + self.seconds - time.monotonic()
        if left > 0:
            bounded_sleep(left)

    def rows_read(self, playlist_id):
        """Note the read whose rows a shuffle orders, and have the paired read after it wait between its halves.

        A change that shows up there starts the run over. In the last look before the write it would hold the playlist.
        """
        self.note(playlist_id)
        self._wait_between.add(playlist_id)

    def between_halves(self, playlist_id):
        self.note(playlist_id)
        if playlist_id in self._wait_between:
            self._wait_between.remove(playlist_id)
            self.wait([playlist_id])
