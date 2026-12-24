# Capability matrix: Spotify, Apple Music and SoundCloud

Issues: #386, #387 · Status: evidence for the [ADR](adr.md) · Read 2026-12-24
from each provider's own pages, listed under [Sources](#sources)

This records what each provider's documentation and terms say today. It is a
reading of published text, not legal advice and not permission. No provider was
contacted and no live account was used.

## In short

1. **Apple's web API can create a playlist and add songs to the end.** It
   documents no way to reorder, remove, replace, rename or delete. Raccoon's
   shuffles, undo and restore cannot work on an existing Apple playlist from the
   website or the worker.
2. **SoundCloud's API can do almost everything, but its terms forbid storing the
   result.** They allow caching only within a session. Raccoon's snapshots,
   history, pins and routines all depend on stored playlist contents.
3. **Spotify allows copying a listener's own playlists out.** It also bars
   products "integrated with streams or any other content from another service",
   which bears on importing to Spotify and on any combined library.
4. **As published, none of the three allows charging for access to its content or
   features.** A paid Raccoon plan could not rest on any of them.

So neither epic can reach full parity on today's documented APIs and terms. The
limit is technical for Apple and contractual for SoundCloud.

## How to read the tables

| Mark | Meaning |
|---|---|
| **Yes** | Documented by the provider |
| **No** | The documentation lists the full set and this is not in it |
| **Unknown** | Not stated. The probe that would settle it is in brackets and described in the [test plan](test-plan.md#stage-0-live-probes-before-any-provider-code). |
| **Terms** | The API can do it, but the terms restrict it |

Spotify entries marked *used today* are operations Raccoon already runs in
production code.

## What the terms say

| Topic | Spotify | Apple Music | SoundCloud |
|---|---|---|---|
| Version read | Terms updated 8 December 2026. Policy page marked "Effective as of 7 January, 2027". | Developer Program License Agreement, 29 October 2026 | API Terms effective 30 March 2024 |
| Moving playlists between services | Barred, "except for the purpose of enabling a user to transfer their personal data, or the metadata of the user's own playlists" (Policy III) | Not named. MusicKit may not be called "for purposes unrelated to facilitating access to Your end users' Apple Music subscriptions". Playlist data may be used only for a clearly disclosed function "directly relevant to the use of Your Application" (3.3.6 D). | Not addressed |
| Sending its data to another company | "Except as otherwise set out in these Developer Terms, do not transfer Spotify Content to third parties" (Terms IV). The Terms win where they and the Policy cannot be reconciled. | Not checked beyond the clauses above | No selling or leasing access to content |
| Analysing its content | "Do not analyze the Spotify Content or the Spotify Service for any purpose", with benchmarking and functionality named as examples (Policy III) | No scraping, mining or analysing software, data or services provided by Apple, outside what it expressly provides (3.3.3 D) | No clause found |
| Mixing with another service | "Do not create any product or service which is integrated with streams or any other content from another service" (Policy III) | Content "cannot be synchronized with any other content, unless otherwise permitted" (3.3.6 D) | Bars aggregating and streaming alongside other services. Raccoon plays nothing. |
| Storing | No persistent copies or databases. Temporary storage only while "essential for the immediate operation" (Terms IV.3) | No scraping, mining or caching "except the data that Apple expressly provides" for the service (3.3.3 D) | No persistent storage of User Content. "Session-based caching" only. User Content covers all "data or information associated with user accounts". |
| After disconnect | Delete personal data within 5 days (Terms V.8, Appendix 5) | Stop using it promptly when consent is withdrawn (3.3.3 C). No number of days given. | Personal data within 7 days. User Content "as soon as reasonably possible". |
| AI and agents | No ingesting content into an AI model. No "agent or assistant (including any AI agent or AI assistant)" (Policy III). | No clause on MusicKit data. Every mention of MusicKit in the agreement was checked. | User Content may not be used "as input to any artificial intelligence technology" |
| Charging money | Personal tier is non-commercial. Never for a feature where Spotify content is "a material component" (Policy IV). | No payment for, or indirect monetisation of, access to Apple Music, "e.g. in-app purchase, advertising, requesting user info" (3.3.6 D) | Four listed uses only, none of which fits. Others need approval. |
| Acting on a listener's behalf | Within the permissions the user granted (Terms V) | Allowed with the listener's authorization | Uploading content on a user's behalf must be "specifically and deliberately initiated by the user" |
| Whose app | Each app has its own code, not to be disclosed to others (Terms VI.1). Applying this to bring-your-own apps is already an open item in the [pilot gate](../120-build/123_pilot-and-release.md). | A paid developer membership holds the key | No using "another person's client ID" unless working on the same app. Registering needs Artist Pro. |
| Showing content | Logo, and a link back to the item | Apple Music Identity Guidelines. Art and text only alongside playback or playlist management. | Credit the uploader and SoundCloud, and link to the track |

Two Apple clauses need a careful reader before any build:

- Section 2.8 allows Apple Services "only for use on Apple-branded products".
  Apple's own MusicKit pages describe web and Android use, so the two pull in
  different directions.
- "Requesting user info" is given as an example of indirect monetisation.
  Raccoon requires a Google sign-in.

### What that means for each direction

| Direction | Reading | Status |
|---|---|---|
| Spotify → Apple Music | Spotify's exception covers a listener's own playlists. Apple documents creating playlists. | Possible, once the owner accepts the reading (D1) |
| Spotify → SoundCloud | Same exception. SoundCloud documents creating playlists but bars keeping the contents. | Ask SoundCloud first |
| Apple Music → Spotify | Spotify's exception covers data leaving Spotify. Nothing covers content arriving. Apple's "facilitating access" clause is a second obstacle. | Hold. Ask both. |
| SoundCloud → Spotify | As above, with SoundCloud's storage rule too | Hold. Ask both. |
| Apple Music ↔ SoundCloud | No Spotify rule applies. SoundCloud's storage rule does. | Hold |
| One library, collection or sync across providers | Runs into Spotify's integration rule directly | Do not build without written approval |

Playlists the listener only follows are outside Spotify's exception.

Even the first row rests on a reading. Matching means sending a song's title,
artist or recording code to Apple's search and comparing the answers. That is
allowed only if the playlist exception covers it, despite the Terms clause on
third parties and the Policy clause on analysis. Neither page says so directly.

## Operations

| Operation | Spotify | Apple Music, web API | Apple Music, native app | SoundCloud |
|---|---|---|---|---|
| List the listener's playlists | Yes, *used today* | Yes | Yes | Yes |
| Read songs in order | Yes, *used today* | Yes, in pages | Yes | Yes, in pages |
| Read every row, including unavailable songs | Yes, *used today* | Unknown [A7] | Unknown | Only if asked for. Blocked tracks are hidden by default. [S5] |
| Create a playlist | Yes, *used today* | Yes, with songs in the same request | Yes | Yes, with tracks in the same request |
| Create it private or public | Yes, *used today* | Unknown [A3]. Apple's example sends `isPublic`, but the field reference lists only name and description. | Unknown | Yes |
| Add to the end | Yes, *used today* | Yes | Yes | By sending the list again |
| Add at a position | Yes, *used today* | **No** | Only by rebuilding a playlist the app created | By sending the list again |
| Reorder | Yes, *used today* | **No** | Same | By sending the list again [S2] |
| Remove a song | Yes, all copies, *used today* | **No** | Same | By sending the list again |
| Replace the list | Yes, *used today* | **No** | Same | Shown by example. The specification calls the field "List of tracks to add to playlist", so whether it replaces or adds is unclear. [S2, S3] |
| Rename or change visibility | Yes, *used today* | **No** | Name only, for a playlist the app created | Yes |
| Delete a playlist | Not used | **No** | **No** | Yes |
| Leave the rest of the listener's library alone | Yes, *used today* | Unknown [A13]. Adding a song to a playlist may also add it to the library. | Unknown | Yes |
| Hold the same song twice | Yes, *used today* | Unknown [A1, A2] | Unknown | Unknown [S1]. One transfer service reports that repeats are dropped. |
| Tell two copies apart | By date added, *used today* | Unknown [A6] | Unknown | No field for it |
| Detect a change | Version marker on every read and write, *used today* | **No** marker | Not checked | `last_modified` and `track_count` only [S10] |
| Refuse a write if the list has changed | Moves can carry the version marker, *used today* | **No** | Not checked | Not documented |
| Repeat a create safely | **No** | **No** | **No** | **No** |
| Longest playlist | 10,000 in Raccoon's code | Not published [A3] | Not published | 500, from a help page read through search [S4] |

A native app can only edit playlists that same app created. The pages do not say
whether a playlist made through the web API counts.

## Raccoon features

**Works** means the documented API is enough. It does not mean built. Every
SoundCloud entry that edits a playlist also depends on probe S2.

| Feature | Apple Music, web API | SoundCloud API | SoundCloud terms |
|---|---|---|---|
| Library | Works | Works | Shown live, not stored |
| One-time copy into it | Works | Works | Only if finished and forgotten in one session |
| Workshop save, shuffles, Undo | **Cannot.** Only an explicit new playlist. | Works by sending the whole list | Undo needs stored history |
| Newest First | **Cannot.** No added dates. | **Cannot.** No added dates. | Not reached |
| Pins | No effect without reordering | Works, with Raccoon tracking copies itself | Needs storage |
| Sources and Inbox | Works, adding to the end | Works | Inbox stores song details |
| Collection runs | Works, adding to the end | Works | Needs storage |
| Archive and unarchive | **Cannot.** Songs cannot be removed from the original. | Works | Needs storage |
| Drip, rotation and source cleanup | **Cannot.** Each removes songs. | Works | Needs storage |
| Snapshots | Can be taken, **cannot be restored** in place | Works | Needs storage |
| Schedules and routines | Only those that add to the end, and only if authorization lasts in the background [A9] | Works | Storage, and unattended writes are unclear |
| Playlist details | **Cannot** | Works | Works |
| Activity | Works | Works | Playlist details cannot be kept |
| Disconnect | Delete locally. No documented call to end access. | Documented call ends access | Works |

"Cannot" stays visible in the product with its reason. Raccoon must not work
around it by replacing a playlist without asking.

## Authorization and limits

| | Spotify | Apple Music | SoundCloud |
|---|---|---|---|
| Who registers the app | Each listener, today | Raccoon, with a paid membership | One app per person, Artist Pro needed |
| Secret needed | No, by design | Private signing key, kept on the server | Yes. "All clients are currently treated as confidential." |
| What the listener needs | Premium for the app owner | A subscription, and Sync Library | Not stated |
| Listener sign-in | Browser redirect | MusicKit JS in the browser, loaded from Apple and not rehosted | Browser redirect |
| Access lasts | Refreshable | Not published. No refresh described. [A9] | About an hour. Each refresh token works once. [S8] |
| Use from a server | Yes, *used today* | Not addressed either way | Yes |
| Account identifier | Yes | **None documented.** Only the storefront. | Yes |
| Region | Country | Storefront, required for every catalog lookup | Per-track access: playable, preview or blocked |
| Limits | Unpublished quota shared by a developer's Personal apps | Unpublished, per developer token, so shared by every Raccoon user | About 100 requests a minute per app, plus 3,000 searches an hour |
| When limited | 429 with a wait time | 429. No wait time documented. [A11] | 429, sometimes with a wait time |

**The shared limits matter for matching.** At one search per song, a 1,400-song
playlist would use SoundCloud's whole general budget for about 14 minutes, for
every listener at once. Apple accepts recording codes in groups, with a maximum
of 25. It is not stated whether that counts codes or songs returned [A12].

## Evidence for matching

| Evidence | Spotify | Apple Music | SoundCloud |
|---|---|---|---|
| Recording code (ISRC) on a track | Present, but the field is marked deprecated [P1] | On catalog songs, optional. Not on library songs. | Present when the uploader supplied it |
| Look up by ISRC | Search filter [P2] | Yes. One code can return several songs. | **No.** Text search only. |
| Clean or explicit | Yes | Yes, when rated | Not checked |
| Length | Yes | Yes | Yes |
| Artist | Yes | Yes | Uploader, plus a free-text artist name. Either may be wrong. |
| Stable id | Yes | Catalog id yes. Library id changes if the song is removed and added back. | Yes, as a URN. Number ids are deprecated. |

Spotify removed the ISRC field in February 2026, restored it in March, and now
marks it deprecated. The design must still work if it disappears.

## Fields a copy would touch

The last column is the ADR's recommendation (D11), not a provider's rule.

| Field | Why it is needed | Recommended handling |
|---|---|---|
| Track and playlist ids | To write, verify and explain the result | Keep with the receipt for up to 90 days, or until the listener deletes it, removes Apple Music or disconnects Spotify |
| Title, artist, album | To let the listener judge a match | Delete when the copy ends or is cancelled, or 7 days after the review was last opened |
| ISRC, length, clean/explicit | To propose matches | Same |
| Cover art | To recognise a song | Never stored. Loaded from the provider, uncropped, with its link. |
| Source playlist name | To label the review | Same as titles |
| New playlist name | Typed by the listener | Keep with the receipt |
| Apple authorization | To write to the listener's library | Encrypted, from confirmation until the copy ends in any way, and never more than 24 hours per sign-in (D12) |
| Anything from SoundCloud | Copying to SoundCloud | Nothing past the session, until SoundCloud agrees otherwise |

| Interface | What it may show |
|---|---|
| Website | Titles, artists and covers, with each provider's attribution |
| CLI and MCP | Counts, positions, reasons, opaque choices and a link to the review on the website. No titles, names or provider ids. |
| Logs, email and error reports | Counts and outcomes only |

## What was not verified

- **Help pages at help.soundcloud.com** refuse automated reading. The 500-track
  limit and the statement that public APIs "cannot be used for commercial use
  cases" come from search summaries of those pages, not the pages themselves.
  Move Your Music could not be checked at all.
- **Spotify's policy page** shows the version that takes effect on 7 January
  2027. The version in force until then was not available for comparison.
- **Apple's agreement** was searched in full for MusicKit and Apple Music, and
  read for services, data and termination. More than half of it, mostly
  schedules on other subjects, was not read.
- **Apple Music Identity Guidelines** were not read.
- **Editing an Apple playlist from a worker** has no probe, because Apple documents
  no request to try. Undocumented ones are ruled out in the ADR.
- **SoundCloud's own pages disagree** about play limits (1,500 and 15,000 a day).
  Raccoon plays nothing, so it does not matter here.
- **Apple's own importer** already copies playlists from other services, offers
  alternates for review and keeps that review open for 30 days. It is a direct
  alternative to the flagship journey in #386, and it is free with the
  subscription.

## Sources

Spotify: [Developer Policy](https://developer.spotify.com/policy) ·
[Developer Terms](https://developer.spotify.com/terms) ·
[Access tiers](https://developer.spotify.com/personal/documentation/web-api/concepts/access-tiers) ·
[Quotas and rate limits](https://developer.spotify.com/documentation/web-api/concepts/quota-modes) ·
[December 2026 changes](https://developer.spotify.com/personal/documentation/web-api/references/changes/december-2026) ·
[March 2026 changes](https://developer.spotify.com/documentation/web-api/references/changes/march-2026) ·
[Get Track](https://developer.spotify.com/documentation/web-api/reference/get-track) ·
[Search](https://developer.spotify.com/documentation/web-api/reference/search)

Apple: [License Agreement](https://developer.apple.com/support/terms/apple-developer-program-license-agreement/) ·
[Playlists API](https://developer.apple.com/documentation/applemusicapi/playlists-api) ·
[Create a playlist](https://developer.apple.com/documentation/applemusicapi/create-a-new-library-playlist) ·
[Add tracks](https://developer.apple.com/documentation/applemusicapi/add-tracks-to-a-library-playlist) ·
[Songs by ISRC](https://developer.apple.com/documentation/applemusicapi/get-multiple-catalog-songs-by-isrc) ·
[User authentication](https://developer.apple.com/documentation/applemusicapi/user-authentication-for-musickit) ·
[Developer tokens](https://developer.apple.com/documentation/applemusicapi/generating-developer-tokens) ·
[Requests and responses](https://developer.apple.com/documentation/applemusicapi/handling-requests-and-responses) ·
[Native MusicLibrary](https://developer.apple.com/documentation/musickit/musiclibrary) ·
[App Review Guidelines 4.5.2](https://developer.apple.com/app-store/review/guidelines/) ·
[Transfer to Apple Music](https://support.apple.com/en-us/118249)

SoundCloud: [API Terms of Use](https://developers.soundcloud.com/docs/api/terms-of-use) ·
[API guide](https://developers.soundcloud.com/docs/api/guide) ·
[Rate limits](https://developers.soundcloud.com/docs/api/rate-limits) ·
[Registering an app](https://developers.soundcloud.com/docs/api/register-app) ·
[API specification at 539e3c6](https://github.com/soundcloud/api/blob/539e3c65553cc037bc8da007a3062d0082b13ee2/openapi/api.yaml) ·
[Track access levels](https://developers.soundcloud.com/blog/high-tier-content-in-the-soundcloud-api/) ·
[URNs](https://developers.soundcloud.com/blog/urn-num-to-string/)

Help pages read only through search:
[Playlist limits](https://help.soundcloud.com/hc/en-us/articles/360005673974-Playlist-Limits) ·
[Public APIs](https://help.soundcloud.com/hc/en-us/articles/115003446727-SoundCloud-Public-APIs)
