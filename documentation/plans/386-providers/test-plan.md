# Test plan: Apple Music and SoundCloud beside Spotify

Issues: #386, #387 · Status: proposed · Written 2026-12-24 against `f1d009c` ·
Design: [`adr.md`](adr.md) · Provider facts: [`capability-matrix.md`](capability-matrix.md)

This plan says how each part of the design gets proven, in what order, and what
stops the work. Nothing here has been run yet. Decision numbers (D1, E3) refer
to the ADR.

## What each layer can prove

| Layer | What it proves | What it cannot prove |
|---|---|---|
| Unit and service tests | Matching, planning, identity and erasure rules | Anything about a real provider |
| Local harness with fake providers | The API, worker, queue, database and three interfaces work together, including restarts and refusals | That a fake behaves like the real service |
| Live probes with an authorized test account | How the real provider treats order, repeats, limits, delays and revoked access | How it behaves for other regions, account tiers or later versions |
| Outcome comparison | How often each tool picks the wrong version or drops a song on the test playlist | A general error rate |

A result is only as strong as its layer. Every fake behaviour starts as
`docs-only` and becomes `checked-live` when a probe confirms it, the same
labels as [`harness/fake_spotify/behaviours.json`](../../../harness/fake_spotify/behaviours.json).
No unsupported or unverified capability is offered to a user on the strength of
a fake.

## Stage 0: live probes, before any provider code

These answer the cells marked **unknown** in the capability matrix. Each needs
the owner's go-ahead, because it uses a real account. Use a disposable account
with playlists made for the purpose. Never use the production database, the
production app or anyone else's playlist. Keep raw responses private and commit
only the conclusion, with the date and the account tier.

### Apple Music

| # | Probe | Decides |
|---|---|---|
| A1 | Create a playlist with `[A, B, A, C]` in the create request, then read it back | Whether repeats and order survive a create |
| A2 | Append `[A, A]` twice, then read back | Whether repeats survive an append, and whether a retry doubles songs |
| A3 | Create with 1, 100, 101, 300 and 1,000 songs in one request, asking for a private playlist | The real request limit, and whether the visibility setting is honoured |
| A4 | Time from a 201 or 204 until every item is readable, over 30 runs | The readback wait budget |
| A5 | Read the same list twice while the first write is still settling | Whether an old list can appear after a new one |
| A6 | Read a playlist holding two copies of one song and compare the item ids | Whether an item id can tell copies apart |
| A7 | Append a song with no rights in the account's storefront, then read it back | Whether the write is refused, dropped or accepted, and whether reads show it |
| A8 | Append with Sync Library off and with no subscription | The refusal each produces |
| A9 | Use one Music User Token from a server, daily, until it fails. Repeat after a password change and after removing access | Lifetime and revocation (D12) |
| A10 | Edit the test playlist in the Apple Music app, then read through the API | Whether outside edits are visible, and how fast |
| A11 | Send a short burst with a separate test key, stopping at the first 429 | Shape of a 429 and whether it carries a wait time |
| A12 | Look up 25 codes at once, including some that return several songs | Whether the maximum of 25 counts codes or songs |
| A13 | Compare the account's library before and after a copy, with the setting that adds playlist songs to the library on and off | What the review must say about side effects |

### SoundCloud

| # | Probe | Decides |
|---|---|---|
| S1 | Create with `[A, B, A, C]`, then read every page | Whether repeats and order survive (D8) |
| S2 | Update with the same songs in a new order, then with fewer songs | Whether the list is replaced or added to, and the order kept (D6) |
| S3 | Update sending only a title | Whether leaving out `tracks` keeps or clears the list |
| S4 | Create and update with 499, 500 and 501 tracks | The real limit and how it is reported |
| S5 | Put a blocked, a preview-only and a since-deleted track in a list, then read with and without the full `access` filter | Which rows a read can hide, and so what an update could erase |
| S6 | Send the same create twice, and cut one connection before the response | Whether a lost create can be found again |
| S7 | Update from two clients at once | Whether the last write silently wins |
| S8 | Reuse a spent refresh token, and refresh twice at once | How a lost refresh response is recovered |
| S9 | Disconnect, then call with the old token | Whether revocation takes effect at once |
| S10 | Compare `last_modified` and `track_count` before and after each write | Whether either can serve as a change check |

### Spotify, for the second provider's sake

| # | Probe | Decides |
|---|---|---|
| P1 | Read a playlist through a development-mode app and check each item for a recording code (ISRC) | Whether matching can start from ISRC |
| P2 | Search `isrc:` for ten known codes in development mode | Whether the reverse direction can use ISRC |

**Gate:** a probe that contradicts the design changes the ADR before code is
written. A probe that cannot be run leaves its operation unavailable.

## Stage 1: matching

### Test playlist

Fifty to a hundred positions, hand-checked by a person against each provider's
own app, with the expected answer written down before any tool runs. Store
provider ids and the expected verdict. Titles, artists and covers stay out of
the repository unless the provider's terms allow it.

| Group | Cases | Expected result |
|---|---|---|
| Same recording | Album and single release, reissue with the same code | Match |
| Remaster | Original asked for, only a remaster found | Ask |
| Clean and explicit | One exists, the other was asked for | Ask |
| Live and studio | Same title and artist, different performance | Ask |
| Cover, karaoke, tribute | Same title, different artist | Never offered as a match |
| Remix, edit, bootleg, slowed | Same song name, different work | Ask, labelled |
| DJ set | A long upload holding the song | Never auto-matched |
| Reupload | A fan's copy of the official recording | Ask, uploader shown |
| Code problems | No ISRC, wrong ISRC, one ISRC for several songs | Ask, never pick the first |
| Region | Song exists but not in this storefront or country | Reported as unavailable here |
| Repeats | The same song at three positions | Three positions, one decision offered for all |
| Not transferable | Local file, podcast episode, removed track | Kept as an unresolved position with its reason |
| Scripts and spelling | Non-Latin titles, "feat." forms, punctuation | Match or ask, never dropped |

### Rules to check

- [ ] A failed or rate-limited lookup shows as **not checked**, can be retried,
      and never counts as missing.
- [ ] A wrong automatic match fails the build. A question that could have been
      automatic does not.
- [ ] The same inputs give the same proposals and the same plan hash.
- [ ] Choosing a substitute affects this transfer only. A saved preference needs
      its own action and can be removed.
- [ ] No provider text reaches a model, a log or an error report.

Report four numbers separately: wrong versions, missing songs, questions asked
and order changes. One combined success rate hides the first.

## Stage 2: the one-time copy

Each fake provider runs beside fake Spotify and fake Google in the
[local harness](../../guides/testing-harness.md), with its own loopback port, a
base-URL setting that only accepts this machine, an entry in the network guard,
and a refusal in `HarnessConfig` if the setting is missing. Each logs any call
that departs from the provider's documentation as a violation, and `setup` fails
on one.

### Faults every fake must produce

Rate limit with and without a wait time, server error, slow response, response
lost after the write landed, response lost before it landed, revoked access,
expired token, refused refresh, new item not visible yet, old list served after a
write, item hidden from a read, limit exceeded, and an edit by someone else.

### Cases

| # | Case | Expected |
|---|---|---|
| T1 | `[A, B, A, C]`, B skipped | Destination reads `[A, A, C]`. Receipt explains B. |
| T2 | Same, with the fake set to drop repeats | Affected positions shown before confirmation. No write until accepted. |
| T3 | Confirm pressed twice, in one tab and in two | One playlist, one receipt |
| T4 | Worker killed before the create, after it is sent, and after it is acknowledged | Zero, unknown or one playlist. Never two. |
| T5 | Create response lost | Looks for the playlist and adopts it only on proof (D9). Otherwise the receipt says **unknown** and nothing is sent again. |
| T6 | Append response lost | Reads back. Continues only when the full batch is seen at the expected place. |
| T7 | Rate limited halfway | Waits, resumes the same run, no repeated songs |
| T8 | New playlist not visible for the whole wait budget | **Unknown**, with the link when the id is known. Not reported as failed. |
| T9 | One under, at and over the destination's limit. For SoundCloud, if it goes ahead, 499, 500 and 501. | Up to the limit creates one playlist. Over it stops before writing and, on SoundCloud, offers named parts (D8). |
| T10 | Source playlist edited between review and confirmation | Refused as out of date. Decisions kept for the new review. |
| T11 | Apple authorization missing, expired or withdrawn, before and during the copy | Before: refused with no write. During: waits up to 24 hours for a new sign-in, then settles as partial or unknown (D12). |
| T12 | Source or destination in another workspace | Refused, and the reply does not reveal that it exists |
| T13 | Read-only assistant connection tries to start, skip or cancel. Any assistant or CLI tries to confirm. | The first is refused as `scope_denied`. The second gets a link to the website. |
| T14 | Destination edited by hand during verification | Reported as changed. Raccoon does not overwrite it. |
| T15 | Spotify source during all of the above | Zero writes recorded by fake Spotify |
| T16 | Spotify disconnected before, during and after a copy | The copy stops. The Apple authorization is gone in the same transaction. The record and song details are gone within the deadline. The Apple playlist stays. |
| T17 | Copy finishes, and 7 days pass without opening a review | Song details and authorization are gone. The receipt still explains each position by number and reason. |
| T18 | Each way an authorization must end: verified, partial, failed, unknown, cancelled, refused by Apple, 24 hours passed, workspace paused, account closed. Also a review abandoned before confirming. | No stored authorization remains, checked by query. The abandoned review never stored one. |
| T19 | Listener deletes one copy's record, then removes Apple Music, with a copy running | The copy stops, its authorization and records are gone, and Spotify's connection, schedules and history are untouched. |
| T20 | A copy confirmed with a request key passes 90 days | The scheduled cleanup removes its rows. A search of every table, the queue's targets, payload, journal and result included, finds no Apple id, no source song id and no title from that copy. |

For each, record the number of create and append calls the fake received, not
only the final screen.

## Stage 3: a second connection

Only if the owner decides to go past one-time copies. Nothing visible changes in
this stage. Its purpose is to make a second connection safe, so the tests are
mostly proofs that Spotify behaves as before.

### Migration and backfill (E1, E3, E6)

Run each on SQLite and PostgreSQL, and against a database seeded with every
table in `_SPOTIFY_HISTORY`, each schedule kind, a queued run, a run stopped
halfway through its journal, and a run waiting for review.

- [ ] Backfill assigns every existing row to the workspace's one Spotify
      connection. Row counts before and after match in each table.
- [ ] A row that cannot be assigned stops the migration with its table and
      count. It is never guessed.
- [ ] Backfill stopped halfway and restarted reaches the same final state.
- [ ] An old worker finishes a run admitted before the migration. A new worker
      finishes the same run from the same journal, with identical requests to
      fake Spotify.
- [ ] Old and new code admit commands for the same Spotify playlist at the same
      time, and only one is accepted. This guards the queue's target key.
- [ ] Downgrade restores the previous schema with no row lost while every
      connection is Spotify.
- [ ] Downgrade refuses, and changes nothing, once a non-Spotify row exists.
      Disconnecting that provider is not enough. Erasing its data and deleting
      its row is, and the downgrade then succeeds.
- [ ] The whole existing suite and the owner inventory pass unchanged.

### Disconnect and erasure per connection (E1, D11)

Seed one workspace with two connections. The second is a fake provider used only
in tests, so this can be proven before either real one exists.

- [ ] Disconnecting one leaves the other's playlists, schedules, snapshots,
      pins, Inbox, queued runs and history untouched and still running.
- [ ] Everything belonging to the disconnected provider is gone within the
      deadline the ADR sets for it. Check every table by query, not only the
      screen.
- [ ] A copy between the two is erased when either side disconnects. Both
      playlists stay as they were.
- [ ] Revoking access at the provider has the same effect as disconnecting, for
      that provider only.
- [ ] Pausing or closing the workspace still stops both.
- [ ] A late response from the disconnected provider cannot write anything back.
- [ ] End-to-end coverage exists for the erased rows. Today only the unit suite
      checks them; the harness test `test_account_lifecycle.py` stops at the
      connection.

**Gate:** no second provider's connection screen ships until this section
passes.

## Stage 4: whole-list writes on SoundCloud

Only if SoundCloud has agreed in writing to stored playlist data, D6 is accepted,
and probes S1, S2 and S5 pass.

- [ ] A read that returns fewer items than `track_count` blocks every write.
- [ ] A blocked or preview-only track keeps its place through a shuffle.
- [ ] The list is read again immediately before the write. A difference stops
      it.
- [ ] After a lost response, a list equal to the plan counts as done, a list
      equal to the original may be sent again, and anything else needs review.
- [ ] Pins hold through Raccoon's own writes. After an outside edit, a pin on
      one of two identical copies waits for review.
- [ ] Undo and snapshot restore return the recorded order.
- [ ] Newest First is unavailable with a reason, since no added date exists.

## Stage 5: provider and interface parity

The owner inventory in
[`tests/contracts/owner/coverage.json`](../../../tests/contracts/owner/coverage.json)
has 113 journeys, all proven for Spotify alone.

- [ ] Each journey gains one entry per provider: `verified`, `unsupported` with
      its reason and decision, or `unverified`. A blank fails the check.
- [ ] A checked table maps each operation and option to its web control, CLI flag
      and MCP field, with provider and direction. It extends the inventory that
      #385 and #121 left behind.
- [ ] Web, CLI and MCP give the same answer for each unsupported operation
      before the owner can confirm it.
- [ ] Each step that needs the listener in a browser is documented for the CLI
      and MCP: Apple sign-in, choosing versions, confirming.
- [ ] One transfer started in the CLI is reviewed on the web and its status read
      through MCP, under the same permissions.
- [ ] Defaults, permissions, errors, receipts and side effects match across the
      three interfaces.
- [ ] No MCP reply contains a provider id, title, artist, playlist name or
      candidate detail (D10). Search every reply in the suite for the fakes'
      seeded names.
- [ ] A workspace with only Apple Music, only SoundCloud, only Spotify and each
      pair can sign in, set up and use everything offered to it.
- [ ] The same journeys pass with an authorized test account, the released CLI
      and a real MCP client. Support is not claimed on simulated providers alone.

Harness runs follow the repository's rule for playlist writes:

```sh
scripts/harness.sh setup --quick
scripts/harness.sh e2e -k '<affected test name>' --fail-on-skip
scripts/harness.sh down
```

## Outcome comparison

This is a manual study, and the first thing to run. Round one scores the tools
that exist today and needs no Raccoon code. Round two adds Raccoon's matcher,
scored on the same answer sheet, once Stage 1 has produced one.

It scores the copying tools, not Spotify or its catalog. Spotify bars analysing
its content, so the expected answers are written by hand and no Spotify data is
kept beyond the study.

1. Put the Stage 1 test playlist in a disposable Spotify account.
2. Copy it with each tool: Apple's own importer, SongShift, TuneMyMusic and
   Soundiiz to Apple Music. Add Move Your Music, TuneMyMusic and Soundiiz to
   SoundCloud only if SoundCloud is still being considered.
3. Interrupt one run of each tool halfway and let it recover.
4. Score each position against the expected answers. A second person scores a
   random fifth without seeing the first result.
5. Record wrong versions, missing songs, questions asked, order changes, repeats
   lost, minutes of the owner's time, price and state after the interruption.

The rules below are recommendations. The owner decides after seeing the scores.

**After round one, stop** if a free tool keeps order and repeats, never swaps a
version without asking, and recovers from an interruption. Point listeners to it.
**Otherwise build the matcher** and run round two. **Ship** only if Raccoon makes
fewer wrong choices than the best free tool, or handles order, repeats or
interruption that none of them does. Convenience alone is a reason to defer.

## What stops a release

- A playlist created twice, or a song written twice, in any case above.
- Any write to a source playlist.
- A wrong version chosen without asking.
- One provider's disconnect touching the other's data.
- Provider data kept past its limit, shown in another workspace or sent to a
  model.
- An action the owner could confirm that the provider cannot do.

## Out of scope

Continuous sync, merging playlists across providers, moving audio, and importing
likes, albums or followed artists. Each needs its own design.
