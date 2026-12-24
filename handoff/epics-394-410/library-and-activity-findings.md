# Investigation: #403 (Library) and #405 (Activity)

Measured on `main` at f1d009c on 24 December 2026. No product code was changed.

## How this was measured

- Vite fixture mode, Playwright Chromium. Desktop 1440x1000, phone 390x844 (touch emulation), deviceScaleFactor 2.
- **200 playlists and duplicate names** do not exist in the fixtures. My scripts swapped the served `library/initial.json` module. These playlists have no cover images.
- **Fixture Activity does not match the real server wording.** The fixture feed (`web/src/fixtures/activity-feed.ts`) builds its own titles and descriptions: no attention states, no manual-operation rows, no skips. So I generated 16 entries by calling the real `_entry` in `raccoon/services/activity_feed.py` with stand-in records and rendered them in the real UI. The wording is the server's code. The records are mine, so which combinations really occur is inferred from code, not observed on a database.
- Operation, restore-check and source-work replies were stand-ins too. The fixture Activity scenario does not serve them ("The server could not be reached"). Refusal messages were copied from the server code.
- Screenshots are in [screenshots/403](screenshots/403) and [screenshots/405](screenshots/405).
- A few Spotify image requests (i.scdn.co) from Workshop fixtures were refused by the sandbox proxy. No hosted app, API or database was contacted.

# Part 1: Library (#403)

## Measurements

| Measure                                          | Desktop               | Phone                 |
| ------------------------------------------------ | --------------------- | --------------------- |
| Full rows on first screen (200 playlists)        | 3 (4th partly)        | 2 (3rd partly)        |
| Row height / row to row                          | 190 / 202 px          | 240 / 252 px          |
| First row starts at                              | y=286                 | y=334                 |
| Row with "Playlist actions" open (small fixture) | 330 px                | 482 px                |
| Page height, 200 playlists                       | 40,794 px             | 50,996 px             |
| Scroll position of playlist #80                  | about 16 screens down | about 24 screens down |
| Search or filter fields on Library               | 0                     | 0                     |

**Open the editor on playlist #80**

- Pointer or touch: long scroll plus 1 click or tap.
- Keyboard: **243 Tab presses** plus Enter, counted from page load. 3 stops per row (Spotify link, Open playlist, Playlist actions).
- Existing other route (Workshop hub, which has "Find a playlist"): phone Menu, Workshop, search box, typing, result = 4 taps plus typing. Desktop 3 clicks plus typing. Library does not point to it.

**Reviewed shuffle on playlist #80**

- Scroll, then Playlist actions, Shuffle now, then Run shuffle in the review = 3 taps.
- Keyboard: about 250 key presses (243 measured to "Open playlist"; the rest inferred).
- Focus moves into the review. Escape returns it to "Shuffle now" with the disclosure still open. This works.

**Two playlists with the same name** (#40 and #80, both "Road trip", 42 tracks, Private)

- Visible text and every accessible name are identical ("Open playlist Road trip", "Shuffle now Road trip"). Only cover art (if different) or position could separate them.
- The Workshop picker already adds "ID ending xxxx" to duplicates (`web/src/pages/workshop/PlaylistPicker.tsx:14-34`, code read).

**Coming back**

| Path                             | Scroll                                                                                                                  | Focus                     | Open disclosure / Hidden expanded / Organize |
| -------------------------------- | ----------------------------------------------------------------------------------------------------------------------- | ------------------------- | -------------------------------------------- |
| Browser Back                     | **Restored exactly** (#10, #80 and a 30-playlist list, both widths). It starts at the top and glides down for about 1 s | Page heading, not the row | All reset                                    |
| App's own way (Library nav link) | Reset to top (y=0)                                                                                                      | Page heading              | All reset                                    |

- After Back, **one Tab jumps the page to y=0** ("New finds"), throwing away the restored place for keyboard users.
- The glide comes from `html { scroll-behavior: smooth }` (`assets/design/core.css:13`). That link is my inference. Reduced motion turns it off in CSS; I did not measure that case.
- Workshop has no "back to where I was" link. It has the nav link and "Switch playlist".

**Large text and zoom**

- 200% zoom on a phone (195 px wide): 0 full rows, first row at y=531, rows 364 px, sideways scroll to 209 px (the "Menu" label overflows).
- Doubling the root font size changes nothing: type sizes are fixed px (`--sh-type-body: 14px`). So a browser's text-size preference does not enlarge text. Real iOS/Android text settings were not tested.

**Button labels**

- Sound immediate, but open a review first (4): "Shuffle now", "Restore previous saved version now", "Make private now", "Make public now" (`PlaylistRow.tsx:168, 283, 291`). The review says "Nothing changes until you choose Run."
- Save at once, with no hint on the button: "Add favorite", "Hide playlist", "Move up", "Move down", "Move", drag. A note above the list does say "Changes save immediately in raccoon.fm" (`LibraryPage.tsx:231`). "Reset preferences" asks first.
- "Open playlist" opens the editor without saying so. On arrival the editor is fairly clear ("Add tracks", "Changes this draft only", "No unsaved changes", "Review changes").
- Each row has two "Open" links ("Open playlist", "Open X on Spotify").

## Desired behaviour against evidence

| Desired                                    | Observed                                                                                                                             | Status  |
| ------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------ | ------- |
| Distinguish by cover, name, useful context | Cover, name, "N tracks · Public/Private" (`PlaylistRow.tsx:134`). Duplicates identical without covers                                | Partial |
| Keep neighbouring playlists in view        | 3 desktop / 2 phone; the Spotify attribution line and a separate "Open playlist" line make up much of each row (seen in screenshots) | Partial |
| Clear which action edits                   | "Open playlist" never says edit                                                                                                      | Partial |
| Clear which opens Spotify                  | "Open X on Spotify" with logo                                                                                                        | Done    |
| Clear which needs review before changing   | Labels say "now"; the review is only learned after pressing                                                                          | Partial |
| Keep search and filters on return          | There is no search or filter to keep                                                                                                 | Missing |
| Keep place on return                       | Back restores scroll; nav link does not; focus goes to heading                                                                       | Partial |
| Keep place when closing actions            | Escape returns to the button, disclosure open                                                                                        | Done    |

## Ranked findings (cost to a listener)

| #   | Finding                                                       | Smallest fix                                                                                      | Size  | Product decision                                                                                                                                         |
| --- | ------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- | ----- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| L1  | No way to find a playlist on Library: 16-24 screens, 243 Tabs | Name filter above the sections, kept in memory across navigation                                  | M     | Yes. (a) name filter on Library; (b) just a "Find in Workshop" link; (c) both. **Recommend (a)**; (b) is an S stopgap but cannot shuffle from the result |
| L2  | Same-name playlists cannot be told apart                      | Reuse the picker's cue in the row and in accessible names                                         | S     | Small: the picker's "ID ending" (consistent, meaningless to people) or owner/date (not in the data today). **Recommend the picker's cue**                |
| L3  | Focus goes to the heading on return; next Tab loses the place | Remember the opened playlist id; on return, focus its "Open playlist" link                        | S-M   | No                                                                                                                                                       |
| L4  | Rows are tall                                                 | Tighten the layout: attribution and Open on one line. Spotify attribution rules must still be met | M     | Yes. (a) compact current rows; (b) a compact view toggle. **Recommend (a)**                                                                              |
| L5  | "now" promises an immediate change                            | Rename to "Review shuffle", "Review restore", "Review making private"                             | S     | Yes, wording. **Recommend "Review ..."** (tests that match the labels need updating)                                                                     |
| L6  | "Open playlist" does not say edit                             | "Edit playlist", or "Open in Workshop"                                                            | S     | Yes, wording. **Recommend "Edit playlist"**                                                                                                              |
| L7  | Library nav link resets place; Hidden/Organize reset          | Keep that view state in the Library controller                                                    | S     | Yes: should the nav link restore place? **Recommend restoring filter and view state, and scroll only on Back**                                           |
| L8  | Back glides from the top                                      | Use instant scroll for history restores                                                           | S     | No. Low cost                                                                                                                                             |
| L9  | 209 px overflow at 200% zoom; px type sizes                   | Fix the header overflow; rem type sizes are a separate design change                              | S / L | Yes for rem sizes                                                                                                                                        |

# Part 2: Activity (#405)

## Rows as heard (server wording, collapsed)

Every entry also has date, "Link to run/activity" and usually a "View operation #N" button. The heading (h3) is only the type, so a screen reader's heading list reads "Routine run, ..., Shuffle, Shuffle, Undo playlist changes, ..." with **no playlist names** (`FeedRow.tsx:59`).

Columns: **W** what happened, **C** whether the playlist changed, **Y** why, **N** what next.

| Case                               | Exact words on the collapsed row (after the title)                                                                                                                        | Playlist named? | W                           | C                         | Y             | N                                                            |
| ---------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------- | --------------------------- | ------------------------- | ------------- | ------------------------------------------------------------ |
| Routine success, scheduled         | "Routine run / The run completed." "Scheduled run" "Collect then add to playlist — Completed"                                                                             | Yes             | Yes                         | No (1 click: Run details) | Cause only    | Not needed                                                   |
| Routine success, run now           | Same, "Manual action"                                                                                                                                                     | Yes             | Yes                         | No (1 click)              | Cause only    | Not needed                                                   |
| Routine partial                    | "Routine partly completed / Needs attention / Some changes were verified before this run stopped. Review its recorded results." "Collect then reorder — Partly completed" | Yes             | Yes                         | Partly                    | **Never**     | "Review its recorded results", "Review playlist in Workshop" |
| Routine unverified                 | "Routine changes unverified / Needs attention / Some dispatched playlist changes could not be verified. Review this operation." "Run needs attention"                     | Yes             | Yes                         | "could not be verified"   | **Never**     | "Review this operation", "Review playlist in Workshop"       |
| Routine failed                     | "Routine run / The run failed." "Run failed" "Step details unavailable"                                                                                                   | Yes             | Yes                         | **No**                    | **Never**     | **None**                                                     |
| Skipped, busy                      | "Run skipped / Another operation was using this playlist until the retry window ended."                                                                                   | Yes             | Yes                         | Implied only              | Yes, 0 clicks | None                                                         |
| Blocked by earlier work            | "Run skipped / An earlier operation on this playlist needs review."                                                                                                       | Yes             | Yes                         | Implied only              | Yes, 0 clicks | **No link to that earlier operation**                        |
| Manual shuffle success             | "Shuffle / Shuffle completed on 'Evening rotation' · Completed." **"Origin unavailable"**                                                                                 | Yes             | Yes                         | Yes                       | n/a           | Not needed                                                   |
| Manual shuffle failed              | "Shuffle / The operation failed." "Origin unavailable"                                                                                                                    | **No**          | Partly                      | **No**                    | **No**        | **None**                                                     |
| Manual undo unverified             | "Undo playlist changes / This operation needs review." "Origin unavailable"                                                                                               | **No**          | Partly                      | **No**                    | **No**        | **None stated**                                              |
| Manual undo success                | "Undo playlist changes / Completed."                                                                                                                                      | **No**          | Yes                         | Implied                   | n/a           | n/a                                                          |
| Workshop save, source work pending | "Workshop commit / Committed workshop changes to 'Evening rotation' · Completed." button "Review source work"                                                             | Yes             | Yes                         | Yes                       | n/a           | **Says Completed; does not say work is pending**             |
| Workshop save unverified           | "Workshop commit / This operation needs review."                                                                                                                          | **No**          | Partly                      | **No**                    | **No**        | **None stated**                                              |
| Visibility change success          | "Playlist visibility / Completed."                                                                                                                                        | **No**          | Partly (public or private?) | Implied                   | n/a           | n/a                                                          |
| Restoration success                | "Restored operation 10 · Completed." link "View details" (from code: the real record has a playlist id but no name, `commands/restore.py:184`; my render passed a name)   | **No**          | Partly                      | Yes                       | n/a           | n/a                                                          |
| Rolled back snapshot restore       | "Snapshot restore / A rollback was recorded."                                                                                                                             | **No**          | Partly                      | **No**                    | **No**        | None                                                         |

"Origin unavailable" on manual actions follows from `_recorded_origin()` (`activity_feed.py:101`): only routine-type runs and logs that carry `triggered_by` get an origin, and direct shuffle/undo/save records do not. It also means the "Manual actions" filter would miss them (inferred from the same function).

## Clicks to "why" and "what next"

| Case                                   | Why                                                                                                                                          | What next / restore                                                                                                                                                                                                                               |
| -------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Partial                                | Not available. 1 click (Run details) shows which step failed ("Reorder — Failed", "Target playlist: Changes could not be verified"), not why | Workshop link 0 clicks. View operation (1 click) then says "There are no confirmed operation changes to restore." beside a row saying changes were verified (this is the reply when the operation is not `needs_attention`, `restoration.py:146`) |
| Unverified                             | Not available. 1 click shows contradictory-sounding facts: "Rotate — Restoration verified" under a "could not be verified" row               | Restore review: 1 click; restore: 3 (open, tick box, Restore). The preview lists raw `spotify:track:` IDs, not song names                                                                                                                         |
| Failed routine                         | Not available. The server always sends `error_message: None` (`activity_feed.py:198`)                                                        | 1 click to a panel that only refuses restore                                                                                                                                                                                                      |
| Manual failed                          | Not available                                                                                                                                | 1 click: refusal. The panel does not name the playlist either                                                                                                                                                                                     |
| Manual unverified, restore unavailable | 1 click (View operation): "A Spotify write may still be completing. Its result must be confirmed before restoration."                        | Offers "Load a fresh review" only                                                                                                                                                                                                                 |
| Success / visibility                   | n/a                                                                                                                                          | "View operation" opens "Operation restoration" with a red "no confirmed changes to restore", "Load a fresh review", and "unresolved resource claims remain in this document"                                                                      |
| Pending source work                    | n/a                                                                                                                                          | "Review source work" (1), "Promote Inbox tracks (4) · Review" (2), "Confirm source changes" (3). Related playlists are never named                                                                                                                |

Restore availability is never visible on the row. "View operation #N" is on every operation-backed row whether or not anything can be done.

The linked page (`Link to run #2`) adds "Mark this result reviewed once you have checked the changes. Playlist holds have their own review." and "Mark reviewed". It adds no reason.

**Attention filter gap (code read, not exercised):** manual operations get no attention state (`models/activity_feed.py:128`; only routine and connection incidents set `state="open"`). So filtering "Needs attention" hides an unverified manual shuffle, undo or save.

## Other measurements

- 16 entries: desktop rows 157-297 px, first row at y=593 (below four totals and three filters). Phone rows 214-387 px, first row at y=735 of 844: **no full entry on the first phone screen**.
- Fixture feed (11 entries): 2 full rows desktop, 0 phone.
- Opening Activity, expanding details, opening operations and reviewing source work sent no non-GET request in the fixture transport's browser traffic. This is weak evidence: the fixture transport never uses the network. In code the feed rejects non-GET and the only writes are behind confirm buttons.

## Desired behaviour against evidence

| Desired                                                        | Observed                                                                                                                  | Status                  |
| -------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------- | ----------------------- |
| Connect each change to the right playlist                      | Routine rows yes; many manual rows name none                                                                              | Partial                 |
| Connect to its cause                                           | Routines yes; manual actions "Origin unavailable"                                                                         | Partial                 |
| Concise summary before detail                                  | Present everywhere (`activity_feed.py:210-270`)                                                                           | Done                    |
| Completed / partial / skipped / unverified easy to distinguish | Routines yes. Manual: partial or unverified is only "needs review" / "failed"                                             | Partial                 |
| Identify pending work on related playlists                     | Behind "Review source work" or Run details links; "Completed." on the row (`activity_feed.py:264`, `SourceTasks.tsx:103`) | Partial                 |
| Offer the next action when available                           | Workshop link on partial/unverified routines (`FeedRow.tsx:26`); restore behind "View operation"                          | Partial                 |
| Explain why reversal is unavailable                            | Only after "View operation", with a generic message for most cases                                                        | Partial                 |
| Opening Activity never repeats a write                         | No write seen                                                                                                             | Done (see caveat above) |

## Ranked findings (cost to a listener)

| #   | Finding                                                                                                       | Smallest fix                                                                                                                                          | Size                                 | Product decision                                                                                                            |
| --- | ------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------ | --------------------------------------------------------------------------------------------------------------------------- |
| A1  | Failed or unverified manual actions do not name the playlist, do not say if it changed, and give no next step | Server: take playlist id/name from the operation's targets; write per-state sentences; add the Workshop link                                          | M                                    | Partly (wording). **Recommend** "We could not confirm this undo on X. Check its order before changing it again."            |
| A2  | No reason for failed or partial runs                                                                          | Map the known error codes to a short fixed list of safe sentences (as skip reasons already are)                                                       | M                                    | Yes: which reasons to show. **Recommend a small allow-list plus "reason not recorded"**                                     |
| A3  | "View operation" is a dead end on most rows, with alarming restore wording                                    | Show a restore button only when recovery is available; otherwise one neutral line saying why not; remove "Load a fresh review" for permanent refusals | M (needs recovery facts in the feed) | Yes. (a) hide when unavailable; (b) keep it and reword. **Recommend (a) with a visible reason on rows needing attention**   |
| A4  | Pending source work hidden behind "Completed."                                                                | Add "Inbox/Archive cleanup still pending" to the row                                                                                                  | S-M                                  | No. Note `source_tasks` is set for any save that planned cleanup, so the server must first know whether it is still pending |
| A5  | "Needs attention" filter leaves out manual operations                                                         | Include `needs_attention` operations in the filter                                                                                                    | M                                    | Yes: do manual ones enter the same reviewed/resolved cycle? **Recommend filter only, no new lifecycle**                     |
| A6  | Manual actions show "Origin unavailable"                                                                      | Treat direct command kinds as manual (keep agent-made ones separate)                                                                                  | S                                    | No, but check agent origin                                                                                                  |
| A7  | Blocked run does not link to what blocks it                                                                   | Link to the blocking operation or the playlist's Workshop                                                                                             | S-M                                  | No                                                                                                                          |
| A8  | Headings carry no playlist name                                                                               | Put the playlist name in the h3 or its accessible name                                                                                                | S                                    | No                                                                                                                          |
| A9  | "Restoration verified" next to "unverified"; "Run needs attention"; raw track IDs in restore preview          | Reword step status; show song names                                                                                                                   | S / M                                | Wording                                                                                                                     |
| A10 | Fixture Activity differs from the server, so these states are never seen in fixture mode                      | Add the 16 shapes and operation replies to fixtures                                                                                                   | M                                    | No. Do this with A1-A3 so they can be verified                                                                              |

A1, A2, A3 and A5 touch the API, so AGENTS.md calls for the local harness when they are built.

## What could not be checked

- Real phones, iOS/Android text size, VoiceOver or TalkBack. Accessible names and headings were read from the DOM.
- Real cover art (fixtures have none), so how much covers help tell duplicates apart.
- A real database: how often each Activity case occurs, and exactly which state a real partial run ends in. A partial run that ends `needs_attention` may offer a restore.
- Real Spotify latency, and Library loading time with 200 covers.
- The Routines history page that routine rows link to; it may say more about failures.
