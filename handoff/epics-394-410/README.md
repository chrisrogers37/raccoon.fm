# raccoon.fm: what is left on epics 394 to 410

Compared with `main` at f1d009c on 24 December 2026. S, M and L are rough relative sizes. Since then `main` has gained eight commits, up to 3600507. PR 500 changed how many reads a reordering save needs, so the figures under 396 need measuring again. PR 472, on date parsing, has merged.

The findings behind 403 and 405 are in [library-and-activity-findings.md](library-and-activity-findings.md). The designs for 399 and 402 are in [design](design). Screenshots are in [screenshots](screenshots). All playlists, songs and artists shown are invented.

This branch holds notes only. It isn't meant to be merged.

## At a glance

| Epic | State on main | What is left | Recommendation |
| --- | --- | --- | --- |
| [394 Select and edit several tracks](https://github.com/chrisrogers37/raccoon.fm/issues/394) | Select, count, clear and group move work | Remove, archive and lock as a group | Build group remove next, after 395 lands. Decide archive and lock first |
| [395 Undo and redo a sequence](https://github.com/chrisrogers37/raccoon.fm/issues/395) | Undo covered moves, shuffles and Inbox finds | Nothing in the issue once [PR 476](https://github.com/chrisrogers37/raccoon.fm/pull/476) lands | Review [PR 476](https://github.com/chrisrogers37/raccoon.fm/pull/476), then close |
| [396 Large saves](https://github.com/chrisrogers37/raccoon.fm/issues/396) | Safe, but slow | Fewer reads per save, earlier warnings, clearer messages | Build the early warning. Design the faster check separately |
| [397 Resume drafts](https://github.com/chrisrogers37/raccoon.fm/issues/397) | Works only after choosing Keep drafts here | On by default, staged Inbox and Archive work, edits made while an offer is open | Decide the default first |
| [398 Cleanup](https://github.com/chrisrogers37/raccoon.fm/issues/398) | Repeats and artist runs are shown | Unavailable songs, ignoring a suggestion, previewing a fix | Design it. Fix the silently dropped songs first |
| [399 Workshop picker](https://github.com/chrisrogers37/raccoon.fm/issues/399) | Search and an ID cue for duplicate names | Everything else | Design done, five questions below |
| [400 Plain language](https://github.com/chrisrogers37/raccoon.fm/issues/400) | Review and result are separate | About a dozen screens still use internal terms | Approve a word list, then build in one PR |
| [401 Playlist shape](https://github.com/chrisrogers37/raccoon.fm/issues/401) | Done | No notice when local or empty rows are left out | Close. Carry the notice into 398 |
| [402 Playlist tools](https://github.com/chrisrogers37/raccoon.fm/issues/402) | One list in three loose groups | Everything in the issue | Design done, four questions below |
| [403 Library](https://github.com/chrisrogers37/raccoon.fm/issues/403) | No search on the page | See the findings below | Name filter and ID cue first |
| [404 Routines](https://github.com/chrisrogers37/raccoon.fm/issues/404) | Next run and safe cancel work | Before and after comparison when editing, editing by outcome | Build the comparison. Design the rest |
| [405 Activity](https://github.com/chrisrogers37/raccoon.fm/issues/405) | Results and restore work | See the findings below | Name the playlist, reason and next step on failures first |
| [406 Inbox selection](https://github.com/chrisrogers37/raccoon.fm/issues/406) | Adding a checked group works | Where each find stands, a message naming what changed, refresh on returning to the tab | Review [PR 478](https://github.com/chrisrogers37/raccoon.fm/pull/478), then build the "where each find stands" list |
| [407 Phone sessions](https://github.com/chrisrogers37/raccoon.fm/issues/407) | Emulated checks pass | A long session on a real phone, with the keyboard open | Needs a person with a phone or a device lab. Not buildable here |
| [408 Fast feedback](https://github.com/chrisrogers37/raccoon.fm/issues/408) | One journey runs in about 8 seconds | Show the fake Spotify calls on failure, label a focused pass as focused | Build it: about 30 lines, no decision |
| [409 Shared test gestures](https://github.com/chrisrogers37/raccoon.fm/issues/409) | Open, close and remove are shared | Review, save, leave, discard, confirm and select are still copied between tests | Build it as each test file is next touched |
| [410 Save decisions](https://github.com/chrisrogers37/raccoon.fm/issues/410) | Both sides share most rules | One server-only check. Recheck date parsing now that PR 472 has merged | Review [PR 479](https://github.com/chrisrogers37/raccoon.fm/pull/479) |

## Detail per epic

### 394 Select and edit several tracks together
- **Done:** select, count, clear, separate copies of one song, group move with its effect shown first.
- **Left:** group remove (M), group archive, group lock. Only move shows its effect before applying.
- **Decisions:** what group archive does when some songs can't be archived. Whether a group lock is all or nothing, since locks apply right away and there is no bulk request today.

### 395 Undo and redo a sequence
- **Built:** [PR 476](https://github.com/chrisrogers37/raccoon.fm/pull/476). History of 20 edits across moves, removals, additions, shuffles and the Inbox or Archive staging each one changed.
- **Limits kept:** a save, a lock change, loading another order or leaving the playlist starts a new history. It doesn't survive a page reload, which is 397.

### 396 Large saves
- **Done:** a save that can't be confirmed never repeats itself.
- **Left:** one move in a 2,550-song playlist took 748 reads and 1 write before PR 500 (L, needs a safety design). Lists over 100 unique, unlocked songs are replaced whole, which resets every "date added". The early warning only appears on shuffle (S). Failure messages are generic.
- **Decision:** is resetting "date added" acceptable on large playlists?

### 397 Resume drafts
- **Done:** resume after a reload once Keep drafts here is on.
- **Left:** staged Inbox and Archive work is never kept. Edits made while a resume offer is waiting are not kept and there is no warning (S for the warning).
- **Decision:** should drafts be kept by default? They stay on the browser, so shared computers matter.

### 398 Cleanup opportunities
- **Done:** repeats and runs of one artist, in Playlist overview.
- **Left:** unavailable songs are dropped before the app sees them (`raccoon/spotify/api.py:502,538`, `raccoon/models/playlist.py:49-50`), so the counts can be short with no notice. No split between suggestions and blockers, no way to ignore one, no preview of a fix.
- **Decisions:** where it lives, how long "ignore" lasts, what to do with unavailable songs, what fixing a run means.

### 399 Workshop picker (designed, not built)
- **Screens:** `Main`, `PickerPhone`, `PickerSearchPhone`, `PickerStalePhone` and `SwitchPlaylist` in [design/screens](design/screens).
- **Proposal:** search first, then Continue (save needs attention, unfinished draft, songs in the Inbox), Favorites, Recently saved here and All playlists. The same cues appear in Switch playlist. A failed check says so and offers Check again. Each Continue row opens at the work and never sends a save again.
- **Needs:** one new read-only request that returns last save, Inbox count and saves needing attention without calling Spotify.
- **Decisions:**
  1. A Continue section, or cues on the rows only? I recommend the section plus cues.
  2. Does "recent" mean last saved in raccoon.fm, or last opened? I recommend last saved, because it needs no new tracking.
  3. Do named Saved drafts count as unfinished? I recommend no.
  4. The draft cue only works when Keep drafts here is on. Wait for the 397 decision, or ship without it?
  5. Should a row open at the work, or at the top of the playlist? I recommend the work.

### 400 Plain language
- **Done:** review and result are separate steps.
- **Left:** no single sentence such as "Your playlist is saved. Two songs still need to be added to Archive." Internal terms remain in the review, permission, draft, Inbox, linked update, hold and recovery screens (M).
- **Decision:** approve the word list before the change.

### 401 Playlist shape
- **Done:** length, artists, repeats, runs and jump to a song.
- **Left:** no notice when local or empty rows were left out.

### 402 Playlist tools (designed, not built)
- **Screens:** `ToolsDesktop`, `ToolsPhone`, `ToolOpenPhone` and `ToolClosedPhone` in [design/screens](design/screens).
- **Proposal:** four groups: Add music, Arrange, Go back or compare, Manage this playlist. Every tool has a one-line description and a tag: Draft only, Look only, Asks first or Applies right away. An open tool has All tools and Close. Close returns to the same song in the draft.
- **Decisions:**
  1. Are the four group names right?
  2. Rename Import playlist to Copy from a playlist? I recommend yes, because it copies songs.
  3. Show the effect tag on every tool, or only where a change applies right away? I recommend every tool.
  4. List Add tracks in the tools as well as the header? I recommend yes, so the group is complete.

### 403 Library (investigated only)
Measured with 200 stand-in playlists.
- Three full rows fit on a desktop screen and two on a phone. There is no search. Playlist 80 is 16 screens down on desktop and 24 on a phone.
- Playlists with the same name look and read the same. Workshop's picker already solves this with an ID cue.
- Going back restores the scroll position, but keyboard focus jumps to the top.
- Four buttons ending in "now" only open a review. Organize does save at once.
- At 200% zoom on a phone no full row fits and the page scrolls sideways.
- **Recommended order:** name filter (M, needs the owner's yes), ID cue (S), return focus to the opened row (S to M), sideways scroll fix (S), "Review" wording on the four buttons (S, wording), then denser rows (M, needs the owner's yes).

### 404 Routines
- **Done:** next run shown, and cancelling an edit changes nothing.
- **Left:** no comparison of before and after when saving an edit, though the component exists (S to M). The effect on each playlist only appears in a run review. Editing by outcome needs a design.

### 405 Activity (investigated only)
- A failed or unconfirmed action names no playlist, reason or next step and shows "Origin unavailable".
- A routine that failed or partly ran never says why. The server sends an empty reason (`activity_feed.py`).
- "View operation" is offered on most rows but usually only refuses a restore.
- Unfinished Inbox or Archive work is hidden behind "Completed".
- The Needs attention filter leaves out unconfirmed manual actions. This comes from reading the code, not from a run.
- **Recommended order:** playlist, reason and next step on failures (M), fix the filter (S), show unfinished work on the row (S), then reword or hide View operation (S).

### 406 Inbox selection
- **Built:** [PR 478](https://github.com/chrisrogers37/raccoon.fm/pull/478). Dismiss a checked group after a confirmation that names every find and what happens to it.
- **Left:** no list showing which finds are in the draft and which are saved. When the Inbox changes underneath, the message gives numbers rather than names. The list doesn't refresh when you return to the tab.

### 407 Phone sessions
- **Done:** all emulated phone checks.
- **Left:** controls with the on-screen keyboard open, and a long session on a real phone.

### 408 Fast feedback
- **Done:** a single journey runs against the real API and worker.
- **Left:** print the fake Spotify calls on failure, and say a focused pass is narrower than the full run.
- **Decision:** whether to keep a named "affected" set of tests.

### 409 Shared test gestures
- **Done:** opening and closing a tool, and removing a song.
- **Left:** review, save, leave with changes, discard, confirm a restore and select are still repeated.

### 410 Save decisions
- **Built:** [PR 479](https://github.com/chrisrogers37/raccoon.fm/pull/479). The editor and the API now decide locked copies the same way.
- **Left:** the page-count check runs only on the server. PR 472, on date parsing, has merged, so recheck that both sides now agree on dates.

## Landing order
PRs 476 and 478 merge cleanly with `main` at 3600507. PR 479 conflicts with it in `tests/fixtures/workshop_save_preflight.json` only. A trial merge of all three with that `main`, with the fixture resolved as described in the comment on PR 479, passed the unit tests, the type check and the shared Python examples. The browser and end-to-end checks on the combined code ran before those eight commits.

## Limits of this comparison
- No real phone, screen reader or live Spotify account was used.
- Library and Activity were measured with stand-in data. Activity wording came from the real server code fed with sample records.
