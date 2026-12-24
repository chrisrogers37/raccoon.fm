# ADR: Apple Music and SoundCloud beside Spotify

Issues: #386, #387 · Status: **proposed, every decision open** · Ratifier: the
owner · Written 2026-12-24 against `f1d009c` ·
Evidence: [`capability-matrix.md`](capability-matrix.md) ·
Proof: [`test-plan.md`](test-plan.md)

## The decision in brief

**Do not build either epic as written.** Full parity is out of reach on today's
documented APIs and terms: Apple's web API cannot edit a playlist, and
SoundCloud's terms forbid keeping playlist contents. Instead:

1. **Find out first, without product code.** Score the tools that already do this,
   run the live probes, and decide whether to put the
   [questions below](#questions-for-the-providers) to the providers.
2. **If that shows a real gap, build one thing:** a one-time copy of the
   listener's own Spotify playlist to Apple Music. It needs three new tables and
   leaves the existing ones alone.
3. **Make Apple Music a full second provider only if copies get used,** and then
   only for features that read or add songs.
4. **Hold SoundCloud** until it agrees in writing to stored playlist data and
   scheduled changes. If it does, it can come closer to parity than Apple.

Both providers would use the song model, playlist records, queue and adapter
described [below](#the-shared-design). Nothing here locks a product choice.

## What the listener gets

The task: *"Make an Apple Music copy of my Spotify playlist. Keep the order,
including both copies of the opener. Let me choose if you can only find a live
version."*

Apple already offers a free importer that proposes alternates. A Raccoon copy is
worth building only if it is better at something listeners notice: exact order,
repeats, never swapping a version silently, or surviving an interruption. The
[outcome comparison](test-plan.md#outcome-comparison) tests exactly that.

## Decisions at a glance

| # | Question | Recommendation |
|---|---|---|
| [D1](#d1-which-directions-are-allowed) | Which directions are allowed? | Spotify → Apple Music only. Hold the rest. |
| [D2](#d2-what-comes-first) | What comes first? | Comparison and probes, then one-time copy |
| [D3](#d3-how-far-to-take-apple-music) | How far to take Apple Music? | Copy, then read and add. No native app yet. |
| [D4](#d4-who-holds-the-apple-key-and-what-it-does-to-pricing) | Who holds the Apple key? | Raccoon. Apple features stay free. |
| [D5](#d5-whose-soundcloud-app) | Whose SoundCloud app? | One Raccoon app, never the listener's |
| [D6](#d6-editing-a-soundcloud-playlist) | May Raccoon edit SoundCloud lists by rewriting them? | Yes, with guards, once probed |
| [D7](#d7-when-to-match-without-asking) | When to match without asking? | Only on four agreeing facts |
| [D8](#d8-repeats-and-long-playlists) | Repeats and long playlists? | Show the loss first. Stop by default. |
| [D9](#d9-finding-a-playlist-after-a-lost-response) | How to find a playlist after a lost response? | A short code in its description |
| [D10](#d10-what-assistants-may-see) | What may assistants see? | Counts and positions. Choices happen on the website. |
| [D11](#d11-how-long-to-keep-things) | How long to keep things? | Song details until the copy ends, ids up to 90 days |
| [D12](#d12-keeping-the-apple-authorization) | How long to keep the Apple authorization? | From confirmation until that copy ends, 24 hours per sign-in at most |
| [D13](#d13-name-and-visibility-of-the-new-playlist) | Name and visibility of the new playlist? | Same name, private, both editable in the review |
| [E1–E6](#the-shared-design) | How is it stored and migrated? | See the shared design |

## Product decisions

### D1. Which directions are allowed?

| Option | Consequence |
|---|---|
| **Spotify → Apple Music, own playlists only (recommended)** | Rests on Spotify's written exception for "the metadata of the user's own playlists" and on Apple's documented playlist creation |
| Every direction | Copying into Spotify has no such exception, and Spotify bars integration with "any other content from another service" |
| None until every provider confirms | Safest. May mean never, since there is no promise of an answer. |

Showing Apple candidates beside Spotify songs during review is part of the
transfer, on this reading. A combined library, a collection fed by both services
and ongoing sync are not, and stay out.

Two other Spotify clauses pull the other way. One bars sending its content to
third parties except where its Terms allow. The other bars analysing its content
"for any purpose". Matching does send titles or recording codes to Apple's search
and compares the results. The recommended option assumes the playlist exception
covers that, since no copy can happen without it. Spotify has not said so.

**The owner decides** whether that reading is good enough to build on, or whether
to wait for Spotify's answer. The policy text read here takes effect on
7 January 2027.

### D2. What comes first?

| Option | Consequence |
|---|---|
| **Comparison and probes, then the copy (recommended)** | Needs no product code, and may show there is nothing to build |
| Shared foundation first | Touches 17 tables and the erasure path for a provider that may never ship |
| SoundCloud first | Technically the better fit, but its terms block what makes Raccoon useful |
| Both copies together | Doubles the unknowns in the first release |

### D3. How far to take Apple Music?

| Option | Consequence |
|---|---|
| **Copy, then reading and adding (recommended)** | Library, sources, Inbox, snapshots and additions could work. Shuffle, Undo, restore, archive and drip stay visibly unavailable. |
| Copy only | Smallest. Fails the epic's wish to manage the playlist afterwards. |
| Native Apple app | Can rebuild playlists that app created, and only those. A second product to build and support. |
| Apple's private web endpoints | Rejected. The agreement permits use "only as permitted by Apple in writing, including in the Documentation". |

"Shuffle into a new playlist" could be offered as a separate, plainly named
action. It must never run on a schedule, because Raccoon cannot delete what it
creates.

### D4. Who holds the Apple key, and what it does to pricing

Apple requires a paid developer membership and a private signing key.

| Option | Consequence |
|---|---|
| **Raccoon holds one key (recommended)** | No setup for the listener. All listeners share one unpublished rate limit. The owner signs Apple's agreement and pays the yearly fee. |
| Each listener brings a key | Each would need a paid membership and would hand Raccoon a private key |

**This constrains the business.** Apple bars charging for, or indirectly
monetising, access to Apple Music. Spotify and SoundCloud have comparable rules.
Accepting this decision means accepting that provider features stay outside any
paid plan.

Apple also names "requesting user info" as an example of indirect monetisation,
and Raccoon requires a Google sign-in. Ask Apple before building.

### D5. Whose SoundCloud app?

| Option | Consequence |
|---|---|
| **One Raccoon app (recommended, if SoundCloud goes ahead)** | One secret, held like any other server secret. Needs Artist Pro and SoundCloud's approval. All listeners share about 100 requests a minute. |
| Each listener brings an app, as with Spotify | Each needs Artist Pro and hands over a client secret, which Raccoon has promised never to ask for. SoundCloud also bars using "another person's client ID". |

### D6. Editing a SoundCloud playlist

SoundCloud documents one way to change a list: send the whole list again. Issue
#387 says never to silently replace a playlist to simulate an edit.

| Option | Consequence |
|---|---|
| **Allow it on the same playlist, with guards (recommended)** | The playlist keeps its link and followers. Raccoon says before confirmation that the whole list will be rewritten. |
| Create a new playlist for each change | Clutters the account and loses followers |
| Refuse all edits | Copy only |

The guards, all required:

- Read with blocked and preview tracks included. The default read hides blocked
  ones, and sending that list back would delete them.
- Stop if the number read differs from the playlist's own count.
- Read again immediately before writing, and verify after. SoundCloud documents
  no way to refuse a write when someone else has just edited, so a small window
  remains. Say so in the confirmation.

### D7. When to match without asking?

| Option | Consequence |
|---|---|
| **Four facts must agree (recommended)** | More questions, few wrong versions |
| Best score wins | Fast, and wrong in exactly the cases listeners notice |
| Ask about every song | Exact, and unusable at 200 songs |

A match is proposed as settled only when **all** hold: the same recording code;
exactly one candidate left after filtering; lengths within two seconds; and no
conflict in the clean/explicit mark or in version words such as *live*, *remix*,
*acoustic* or *remaster*. Everything else is a question.

- On SoundCloud the code is supplied by the uploader, so the uploader or artist
  name must agree too.
- The two-second limit is a starting value. The comparison sets the real one.
- Matching is plain rules. No AI model sees provider data.
- Settled matches still appear in the final list. Nothing is written until the
  listener confirms that exact list.
- The Spotify code field is deprecated. If it disappears, every match becomes a
  question, and the feature should be reconsidered.

### D8. Repeats and long playlists

| Situation | Recommendation |
|---|---|
| The destination drops repeats | List the affected positions and require a choice before any write |
| More than 500 approved songs for SoundCloud | Stop by default. Offer named parts ("Friday Drive, part 1 of 2") as an explicit choice, listing every part. |
| Apple's length limit, which is unpublished | Set Raccoon's own limit from probe A3. Refuse above it. |
| Songs that cannot be copied | Keep the position and reason in the receipt. Never shorten silently. |

### D9. Finding a playlist after a lost response

If the connection drops after a create is sent, Raccoon cannot know whether the
playlist exists. No provider offers a way to repeat a create safely.

| Option | Consequence |
|---|---|
| **A short code in the description (recommended)** | "Copied with raccoon.fm · K7QF2M". Raccoon can look for it and adopt the playlist only when exactly one matches. |
| Match by name and time | Two playlists called "Friday Drive" are ordinary |
| Never look | Every lost response becomes a manual check |

Finding nothing proves nothing, because Apple says new items can take time to
appear. The result is then **unknown** and nothing is sent again. The code is
visible to anyone who opens the playlist, so the review shows it first.

### D10. What assistants may see

Spotify and SoundCloud bar feeding their content to AI models, and Spotify also
bars building "an agent or assistant". The CLI shares its replies with MCP today.

| Option | Consequence |
|---|---|
| **Counts, positions, reasons and a link (recommended)** | An assistant can start a copy, skip positions, cancel, check status and send the listener to the website to choose. Matches how Raccoon's assistant tools work now. |
| Show titles through MCP | Puts provider content into a model |
| No assistant access to copies | Clearest. Breaks the epic's three-interface goal. |

Confirming a copy to Apple happens only on the website, from the CLI as well as
from an assistant, because Apple's sign-in runs in a browser (D12).

Whether Raccoon's existing assistant tools fit Spotify's "agent or assistant"
rule is a wider question than this ADR. It belongs with the
[pilot gate](../120-build/123_pilot-and-release.md).

### D11. How long to keep things

| Data | Recommendation |
|---|---|
| Song details used for matching | Delete when the copy ends or is cancelled, or 7 days after the review was last opened |
| Ids, positions, choices and outcome | 90 days, then deleted by a scheduled job |
| Matches reused for later copies | Not in the first release. That would be a lasting database of provider data. |
| Listener deletes a copy's record, removes Apple Music or disconnects Spotify | Delete the whole copy record. The playlist stays in the listener's account. |
| Raccoon account deleted | Nothing about a copy survives. All three tables carry the workspace id that account deletion works from. |
| Anything from SoundCloud | Nothing past the session, until SoundCloud agrees otherwise |

Deleting the whole record is simpler and safer than keeping half. Spotify allows
5 days for personal data. SoundCloud allows 7, and wants other content gone "as
soon as reasonably possible". Apple gives no number. The recommendation is to
start at once and finish within 5 days.

**The 90 days is a judgement, not a cleared rule.** Spotify permits only temporary
storage "essential for the immediate operation", and a receipt keeps Spotify and
Apple ids side by side. A stricter owner could keep only counts, positions and
reasons once the copy ends.

**Nothing in Raccoon enforces 90 days by itself today.** The existing cleanup is a
command an operator runs. It keeps the row of every queued operation, and the
full payload of any command sent with a request key
([`retention.py`](../../../raccoon/services/operations/retention.py),
`_preserve_payload`). So:

- The copy's queue row carries only the transfer's own id and the approved plan's
  hash. No provider id or song detail goes in its targets, payload, journal or
  result, or in an Activity entry.
- The three new tables get their own scheduled cleanup, with an alert if it stops
  running.

### D12. Keeping the Apple authorization

Apple does not publish how long the authorization lasts, how to refresh it, or
whether a server may use it later.

| Option | Consequence |
|---|---|
| **Keep it for one copy, then delete it (recommended)** | The worker can finish after the tab closes. Nothing long-lived is stored. The listener approves again for the next copy. |
| Keep it until it stops working | Needed for schedules. Wait for probe A9. |
| Use it only in the browser | Nothing stored, but closing the tab leaves a half-made playlist |

How the recommended option works:

- **Before matching,** the listener signs in to Apple Music on the website. The
  browser sends Raccoon only their storefront. No authorization is stored, so an
  abandoned review leaves none behind.
- **At confirmation,** the browser sends the authorization and Raccoon encrypts
  it on that transfer. The worker checks the storefront again before writing.
- **It is deleted** when the copy ends with any outcome, *unknown* included, and
  24 hours after it was handed over at the latest. It is deleted at once if Apple
  refuses it, or if the listener cancels, removes Apple Music, disconnects
  Spotify, pauses the workspace or closes the account.

If it expires or Apple refuses it before the copy is done, the copy waits up to 24
hours for the listener to sign in again. If they do not, it settles as partial, or
as unknown if the last write was never confirmed. Apple returns no account
identifier, so the listener must confirm it is the same account. Raccoon also
checks that the new playlist is readable before adding to it.

The listener needs a way out that does not touch Spotify. The website offers two:
**delete this copy's record**, and **remove Apple Music**, which clears any
authorization and deletes every copy's record. Both say that playlists already
made stay in Apple Music. Raccoon cannot end the access on Apple's side, so it
explains how to do that too.

### D13. Name and visibility of the new playlist

| Option | Consequence |
|---|---|
| **Same name as the source, private, both editable in the review (recommended)** | Nothing becomes public by surprise |
| Copy the source's visibility | Closer to a true copy, but can publish a playlist nobody meant to publish on a second service |
| Always ask | One more question on every copy |

Apple's documentation does not settle whether a web app can choose visibility.
Probe A3 does. If it cannot, the review says that Apple decides, and offers no
control that does nothing.

## The first release

One-time copy, Spotify → Apple Music.

1. **Choose.** Pick a playlist the listener owns. Raccoon reads it completely and
   records its version marker.
2. **Sign in to Apple Music.** On the website. Raccoon learns the storefront and
   stores no authorization yet.
3. **Match.** Look up candidates in that storefront. Each position becomes
   *settled*, *needs a choice*, *not available here*, *cannot be copied* or *not
   checked*. A failed lookup is always *not checked*.
4. **Review.** Correct, skip or cancel. Shows the new playlist's name, visibility
   and description code, and any effect on the Apple library that probe A13
   finds.
5. **Confirm.** Approves one exact list and hands over the Apple authorization.
   Refused if the source or storefront changed, a grant was revoked, or the
   reviewer lacks write access.
6. **Copy.** The worker creates one playlist with the first songs, adds the rest
   in order, then reads back every page.
7. **Receipt.** One outcome, with a link when the playlist is known.

| Outcome | Meaning |
|---|---|
| Queued | Confirmed and waiting. Nothing has been sent, and it can still be cancelled. |
| Verified | A complete read matches the approved list |
| Partial | The playlist exists and some approved songs are known to be missing |
| Failed | Known: nothing was created |
| Unknown | A create or addition could not be confirmed. Nothing is resent. |

It adds three tables from the shared design, each with a workspace id:

- `transfers`: the approved plan, state, outcome and short-lived Apple
  authorization. It also holds the write-ahead record: which request is about to
  be sent, saved before sending. The existing journal is built around Spotify's
  version marker (E5) and is left alone.
- `transfer_items`: one row per source position.
- `track_refs`: a provider, resource type, scope and id, with song details until
  they expire.

It adds one queue command and one adapter. **No existing table changes**, and the
new tables join the list erased when Spotify is disconnected. That is enough
because disconnecting Spotify already erases all of a workspace's Spotify work,
and every copy in this release contains some.

It cannot run on a schedule, undo itself or delete the new playlist. The review
says so.

## How this answers the two issues

| Asked for in #386 and #387 | Where it stands |
|---|---|
| Document what each provider permits | Done from published text, in the matrix. Provider answers are outstanding. |
| Capability matrix | Done from documentation. Cells marked *unknown* wait for the probes. |
| Compare actual outcomes | Planned, not run |
| Shared data and services | E1 to E6 |
| Preview and decide | Designed for Spotify → Apple Music |
| Create once and verify | Designed for Apple Music. **Held** for SoundCloud, with its 499, 500 and 501 cases ready in the test plan. |
| Provider parity | **Not reachable today.** The matrix lists each gap and its reason. |
| Interface parity | Partly. Start, skip, cancel and status can match everywhere. Choosing versions and confirming stay on the website (D10, D12). |
| New playlist becomes a normal Raccoon playlist | **Held** until D3's second step, and then only for reading and adding |
| The reverse directions, cross-provider collection and sync | **Held** by D1. Conflicts and deletions need no design until a direction is allowed. |

## The shared design

One model serves all three providers. The first release uses the parts marked
*first release*. The rest waits until a second provider becomes a full
connection, because that is when existing Spotify data has to move.

| Record | Holds | Needed for |
|---|---|---|
| Connection | One linked account, its authorization, lifecycle, region and capabilities | Second connection |
| Track reference | One provider's id for a track, with its type and scope | *First release* |
| Song | Nothing but the link between references accepted as the same recording | Second connection |
| Playlist | One provider's playlist, tied to a connection | Second connection |
| Revision and occurrence | One observed list, and one row per ordered appearance | Second connection |
| Transfer | Source, destination, reviewed version, approved list, state and outcome | *First release* |
| Transfer item | One source position: candidates, how it was matched, the choice and the reason | *First release* |

These six choices are engineering, not product, but they are hard to undo once
real data depends on them. Each has a recommendation for the owner to ratify
with the rest.

### E1. Connections get their own lifecycle

Today a workspace has one Spotify connection, and disconnecting it withdraws the
whole workspace: every schedule is disabled, every queued run is cancelled, and
17 tables are emptied by workspace
([`account_closure.py`](../../../raccoon/services/account_closure.py),
`_SPOTIFY_HISTORY`). With a second provider, disconnecting Spotify would erase
SoundCloud's playlists too.

| Option | Result |
|---|---|
| **Extend `spotify_connections` in place (recommended)** | Add `provider`, defaulting to `spotify`. One connection per workspace and provider. Row ids stay, which matters because credential locks and activation receipts refer to them. Rename the table later. |
| New generic table, copy rows across | Cleaner name, but every lock, receipt and generation check changes at once |
| One table per provider | Three lifecycles to keep correct |

Pause and account closure stay on the workspace. Connected, disconnected and
withdrawn move to the connection, each with its own generation. Every row that
holds provider data records which connection it came from, and erasure selects by
connection.

- A schedule stops if its target **or any source** belongs to the disconnected
  provider. Others keep running.
- A run or transfer that touched both providers is erased when either side
  disconnects (D11). The playlists themselves are untouched.
- Apple's documented API returns a storefront but no account identifier. Raccoon
  therefore cannot tell that a reconnecting listener used the same Apple Account,
  or that two workspaces share one. On reconnect it checks that known playlists
  still open, and asks if they do not.

The first release does not need this. Any second connection does, before its
first screen ships. It should follow #353, which decides what reconnecting and
disconnecting mean for Spotify alone.

### E2. Songs belong to a workspace and are linked only when confirmed

| Option | Result |
|---|---|
| **Workspace-scoped, linked on demand (recommended)** | Each provider's track is a *reference*. Two references share a *song* only once an accepted match says they are the same recording. Undoing a match clears the link. |
| A song for every track from the start | Every correction becomes a merge or split of records that pins and history already use |
| One global catalogue | Better matches over time, but it pools provider data across people, which all three providers' terms restrict, and it survives a disconnect |

- A reference is identified by provider, resource type, scope and id. Scope is
  the storefront for an Apple catalog song and the account for an Apple library
  song.
- An Apple library id is a location, never an identity: it changes when a song is
  removed and added back.
- A recording code (ISRC) is evidence. Apple documents that one code can return
  several songs, and SoundCloud's comes from the uploader.
- **Substitution is not sameness.** Accepting a live version in place of a studio
  one is recorded on that transfer. It never links the two songs.
- A song record holds no provider text. Titles and artists live with the
  reference, under that provider's retention limit.
- A stored link is itself a lasting pairing of two providers' data. The first
  release stores none beyond each copy's own expiring record (D11). Adding them
  depends on Spotify's answer to question 4.

### E3. Playlists get a record, and Spotify's ids keep their current form

Fourteen tables, some of them in JSON lists, hold a bare Spotify playlist id
with no provider beside it. Some validators accept only letters and digits, which would
reject both an Apple id (`p.…`) and a SoundCloud one (`soundcloud:playlists:…`).

| Option | Result |
|---|---|
| **A playlist record, plus a text key for the queue (recommended)** | Tables refer to `playlists.id`. Queue targets, locks and journals use a text key: the bare id for Spotify, `apple_music:…` or `soundcloud:…` for the others. |
| A provider column beside every bare id | Smallest step, but JSON lists and locks still need a combined key |
| Prefix every key, including Spotify's | Uniform, but unsafe during rollout. A queued run holding the old form and a new run holding the prefixed form would not be seen as the same playlist, and both could write. |

### E4. An ordered row for each appearance, where it is needed

| Option | Result |
|---|---|
| **Rows for the current revision and for transfers, arrays for older revisions (recommended)** | Pins, unresolved positions and transfer decisions point at a row. History stays compact. |
| Rows for everything | One playlist at today's limits (50 snapshots of 10,000 songs) would need 500,000 rows |
| Arrays for everything, as now | A pin or skipped position has nothing stable to refer to |

Spotify tells copies of a song apart by the date each was added. Neither other
provider documents an equivalent for playlist entries. So Raccoon keeps its own
id per appearance:

- Its own writes carry the ids through, because it knows exactly what moved.
- After an outside edit it aligns the old and new lists. If two identical copies
  cannot be told apart, the pin is held for review, as uncertain pins are today.
- Newest First needs added dates, so it is unavailable without them.

A revision records the provider's own version marker when there is one, and
otherwise a hash of the ordered list. A hash shows the content is the same. It
cannot show that nobody edited it and changed it back.

### E5. Providers sit behind an adapter that reports evidence

The planner and journal are written around Spotify: 100-item batches, moves by
position, removal by song, and a version marker returned by every write. The
journal treats an item write without that marker as unverified
([`journal.py`](../../../raccoon/services/operations/journal.py), `_ack`), so an
Apple or SoundCloud write could never complete there.

Each adapter provides:

- **Capabilities:** what this connection can do now, and the reason it cannot do
  the rest. Web, CLI and MCP all read this one answer.
- **Observe:** a complete ordered read, or a statement that it is incomplete.
- **Plan and send:** provider-shaped requests, their size limits and retry
  rules.
- **Acknowledge:** what a response proves, and what a readback can prove when the
  response is lost.
- **Limits:** Apple's and SoundCloud's rate limits are shared by every Raccoon
  listener, so lookups are rationed per workspace. One long playlist must not
  stall everyone else.

The queue, permissions, confirmation, scheduling, journal and Activity stay
shared. A journal records its provider and adapter version. One without them is
Spotify's, so saved runs keep working and Spotify's recovery logic is not
touched.

| After a lost response | Spotify | Apple Music | SoundCloud |
|---|---|---|---|
| Create | Never sent again | Never sent again | Never sent again |
| Add songs | Decided by version marker | Decided by reading back. If the songs are not visible, stop for review. | Not a separate request |
| Rewrite the list | Decided by version marker | Not possible | Safe to send again only if the list still equals the original |

None of the three documents a way to make a create safe to repeat.

### E6. Migrate in steps that can each be undone

This covers the move to a second connection, not the first release. The first
release only adds tables, which can be dropped.

| Step | Change | To undo |
|---|---|---|
| 1 | Add the new tables and empty `connection_id` and `playlist_id` columns | Drop them |
| 2 | Backfill in batches. Every row belongs to the workspace's Spotify connection. | Clear the columns |
| 3 | Write both forms, read the old one, and compare | Stop writing the new form |
| 4 | Read the new form. Read, erase and withdraw by connection, never by workspace alone. | Switch reads back. The old columns are still written. |
| 5 | Workers that understand a provider in a job, then the API that sends one | Stop the API first, drain, then the workers |
| 6 | Replace the one-connection rule with one per provider | Restore it. Refused while any non-Spotify connection row exists. |
| 7 | Allow the first non-Spotify connection, by workspace | Turn it off, erase that provider's data, then delete its connection rows |

**Step 7 is the point of no return for a plain rollback.** Disconnecting is not
enough to go back. Today it clears the connection row but keeps it
([`account_closure.py`](../../../raccoon/services/account_closure.py),
`_scrub_connection`), and older code expects one row per workspace. Going back
therefore means erasing the new provider's data and deleting its rows, for every
workspace that has one.

## Questions for the providers

Drafted for the owner. Nothing has been sent.

**Spotify**

1. Does the exception for a user's own playlists cover a tool that shows the
   other service's candidate songs beside the playlist while the user reviews the
   copy?
2. Does it also cover sending each song's title, artist or recording code to the
   other service's search and comparing the results, given the clauses on third
   parties and on analysing content?
3. May the same product copy a user's own playlist from another service *into*
   Spotify?
4. May a user connect both services to one account if their contents are never
   combined?

**SoundCloud**

1. May an app store the order and track URNs of a user's own playlists, to offer
   undo and snapshots, and delete them on disconnect?
2. May a user schedule changes to their own playlist in advance?
3. May tracks be added by matching a playlist the user made on another service?

**Apple**

1. May a server use a Music User Token to finish a playlist the user has just
   confirmed on the website?
2. Does "only for use on Apple-branded products" in section 2.8 limit a website
   used on other devices?
3. Does requiring a Raccoon sign-in count as "requesting user info" in section
   3.3.6 D?
4. Does copying a user's own playlist *out* of Apple Music count as "facilitating
   access" to their subscription?

## If approved: slices to file

Each needs the owner's selection first. None is filed.

| Slice | For whom, and what improves | Proof | Not included |
|---|---|---|---|
| 1. Compare copying tools | Owner decides on evidence whether to build | Scored results from the hand-checked playlist | Product code |
| 2. Live probes | Owner knows what Apple's API really does | Matrix cells moved from unknown to observed | Production accounts |
| 3. Matching service and test set | Listener is asked instead of given a wrong version | Zero wrong settled matches in the test set | Any write |
| 4. Fake Apple Music in the harness | Maintainers can prove restarts and refusals safely | Violations fail `setup` | Real network calls |
| 5. One-time copy on the website | Listener gets the flagship journey | Cases T1 to T20, except T13 | Schedules, editing afterwards |
| 6. Copy through CLI and MCP | Listener can start and check a copy elsewhere | T13 and the same outcomes across all three interfaces | Titles in replies, confirming outside the website |
| 7. Connection scoping and erasure | Listener can disconnect one service without losing the other | Stage 3 of the test plan | A second provider's screens |

Slices 1 and 2 can start together. Slices 3 to 6 wait for the first two and for
D1. Slice 7 waits for a decision to go past copies.

## Alternatives rejected for the whole effort

| Alternative | Why not |
|---|---|
| Pass everything through a third-party transfer service | Hands listeners' data to another company and gives up the receipt. Reconsider if the comparison favours it. |
| Scrape or use undocumented endpoints | Barred by all three providers |
| Separate tables and services for each provider | Three copies of the queue, recovery and permissions to keep correct |
| Wait for the providers to add missing features | Costs nothing. It is the outcome if the comparison shows no gap. |

## What would change this ADR

- Apple documents removing or reordering playlist songs.
- SoundCloud agrees in writing to stored playlists and scheduled changes.
- Spotify answers any of its four questions either way, or drops its recording
  code field.
- The comparison shows an existing free tool does the job.
