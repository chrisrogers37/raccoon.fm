# Owner operations

The website, the standalone [raccoon.fm CLI](../../cli/README.md) and hosted MCP all use the hosted workspace. An operation has one server implementation. The operator commands in `raccoon/cli.py` are separate. The CLI never opens the application database and MCP never invokes the CLI.

See [Using the owner interfaces](../guides/owner-interfaces.md) for a saved run, Workshop and connection migration.

## Reviewed results and request limits

History pages follow admission time, or the original due time of a skipped run. A continuation issued before this change keeps its original ID ordering and the same grant and query checks. A recorded rollback says nothing about verified provider state on its own.

The latest-results read includes every saved routine, including workspaces above today's creation limits. The original projection retains its 32 KiB response budget. Only the encoded additions get a separate allowance, capped at 192 bytes for `scheduled_skip` and 32 bytes for `outcome` per result and 32 KiB in total. The queue state describes the receipt. The recorded outcome also distinguishes a skipped execution when a disabled Drip closes the receipt as failed.

The weekday filter of `routine list` selects every routine that can run on that day, in the routine's own time zone, whether it is on or off. Daily ones match every day, and a linked routine goes by the timing of the first one of its chain. If the timing alone doesn't tell, as with every 3 days, a day of the month or an unreadable expression, the routine is listed and `weekday_unclear` has its `schedule_id`. `routine_days` decides this. `advanced_count` counts the custom timings whatever the weekday.

CLI and hosted MCP share a compact UTF-8 argument limit of 4,096 bytes. Draft staging and Inbox dismissal allow 8,192 bytes. Both HTTP routes bound the complete wire document separately at 25,600 bytes for escaping and framing. The local edits file may use up to 24,576 bytes before normalization. Check the full payload before asking for confirmation.

The write-family output schema describes lifecycle fields. Each domain keeps its public detail projection and must test that projection. A returned `accepted` status requires a run reference and stays pending until a separate read proves the outcome. The CLI refreshes before fresh discovery and before reviewing a durable saved routine. Continuing a selection, cursor or pending preview preserves the current valid grant. After normal OAuth refresh, a settled decision remains readable for 24 hours from confirmation on the same active grant with unchanged write permission. Pending reviews remain tied to the original credential. Read-only MCP discovery omits write tools. A call to a known unavailable tool returns `scope_denied` through both transports. Unknown MCP names still return JSON-RPC invalid params.

Both web deletion controls require a reviewed schedule version, graph membership and a ten-minute confirmation intent. An old screen may receive HTTP 409. Reload, check the current consequences and confirm again. A replay of an accepted decision can recover the original result.

Deleting one of several linked routines asks for one of two effects. By default the others go on: their links close up over the gap as a new graph revision, with the same time and order, and the last one left becomes an ordinary routine. The other choice deletes all of them. `preview_routine_delete` says the effect in `linked_note`. Closing up waits while a run of these routines is open (HTTP 409 `linked_run_under_way`, or `playlist_busy` for an agent), for 24 hours at most, because the steps left in that run would be lost. Take the workspace lock before any routine row, as every start of a run does. A deletion approves nothing else: a linked routine that was changed since its approval keeps the others stopped, and the review says so. Removing the last source is no such change, so the routines that matched their approval right before get a new one.

"Let them go on" in Routines approves linked routines as they are now, after one of them was deleted or changed, or a change of the setup stopped them. Its review lists what each of them does. Its signature covers the current settings of every one of them, and exactly those are stored, so a change between the question and the press is refused with HTTP 409. Agents and the CLI can't approve links.

A change of the sources, the collection or the archive in Workshop, on the playlist setup page or by an agent takes linked routines along. `routine_graph_following` renews, in the transaction of the change and under the workspace lock, the approvals that matched right before it. The graph revision stays, so an open run continues and its next steps use the new settings. A routine that differed before keeps its old approval. If the change leaves one of them unable to run, nothing in its graph is renewed: with adding switched off they stop, and match again once it is on. Such a change is refused with `linked_run_under_way` during a run. An added source is not written into a linked routine's own list, because that would edit the routine, and its runs read the saved sources anyway. The same module has the sentence for each kind of change, which Workshop, the review on the setup page and an agent's preview show before saving. Unless the linked routines simply go on, only that sentence speaks for them there, and lines about saved runs leave them out.

## Add an operation

1. Give the operation a strict public request and a minimal response in `raccoon/schemas/owner/`. Keep an omitted field distinct from false, zero and explicit null. Reject client-supplied workspace identities, worker payloads and undeclared options. Use the existing domain service for validation and effects.
2. Register the command, relative path and tool in `raccoon/services/owner/bindings.py`. Read definitions select an approved projection. A delegated write first returns a scoped review. Bind the exact decision to the acting session, revision, expiry and target. Check permissions again on confirmation. Persist a receipt atomically with admission. A replay returns the original outcome. Leave plan capture to the server.
3. Connect the web control to the same decision. Use an existing web route and tested mapping where its response differs. For example, a saved Run now review pairs `routine run` and `preview_routine_run` with the schedule run context. The action never changes the timer. Check the admitted run through status, history and Activity. A successful request or a completed step alone cannot establish a verified playlist effect.
4. Run `python -m scripts.owner_contracts`. Review the CLI grammar, TypeScript and schema diff. Keep legacy tool names and receipts readable. Add new optional fields compatibly. For a breaking change, version the public operation and deploy compatible readers and workers before new producers. A writer rollback must preserve the ability to finish admitted work.
5. Update the appropriate stable ID in [coverage.json](../../tests/contracts/owner/coverage.json) with the exact command and tool names and relevant fixtures. Cover allowed and denied reads, omitted and explicit false options, scope changes, stale review, replay, verified effects and uncertain results where applicable. Assert the original and resulting provider state independently using fake data.

## What the checks establish

`python -m scripts.check_owner_contract` compares the inventory with hosted bindings, local commands and regenerated artifacts. The test suite separately exercises the actual requests and decision paths. Each row uses one of the following grant classes.

| Class | Meaning |
|---|---|
| R | Workspace read or safe draft |
| R* | Reopen a review with its original authority |
| D | Private staging |
| E | Explicit product interaction |
| W | Reviewed change |
| Q | Reviewed durable operation |
| C | Decision on a bound preview |
| H | Private owner interaction or consent |
| L | Local profile selection |

Open rows lack an implementation. Partial rows cover part of a journey. A candidate links to local implementations and fixtures. All three states block `python -m scripts.check_owner_contract --release`. Each implemented journey, including every candidate, requires an explicit `case` such as `tests/e2e/test_owner_run_now.py::test_saved_friday_run_keeps_registration`. Declare it among the row's fixtures. Run it with the surface parameter web, cli and mcp (cli alone for local-only rows). After checking the final effect, call `record_property("owner.R03", "verified_effect")` with the matching journey ID. Durable actions require `verified_effect`, private continuations require `owner_handoff` and other cases require `verified_result`. Queue admission cannot satisfy an effect assertion.

### Private release review

CI checks four JUnit reports in the runner's temporary directory. It does not retain a release packet. To reproduce those reports privately, use a fresh, clean Linux checkout with the [harness prerequisites](../guides/testing-harness.md), the locked development dependencies and Playwright Chromium installed in the active Python environment. Use a disposable machine with the local harness ports free. The collector starts and stops its own local services and resets their application data. Keep the output outside Git.

```sh
umask 077
private=$(mktemp -d)
python -m scripts.owner_harness "$private"
```

The command prints the new directory. Set `packet` to that directory. It contains `owner-journeys.xml`, `owner-results.xml`, `owner-starter.xml` and `owner-mail.xml`. Use a packet only when the command succeeds. The collector writes `harness.json` after the four wrapper invocations (including network and provider checks), teardown, assertion correlation and a final clean revision check. A green pytest report alone can precede a failed wrapper check.

The checker requires the journey assertions in `owner-journeys.xml`, the dedicated starter execution in `owner-starter.xml` and both recipient paths in `owner-mail.xml`. It independently collects each of the four suites, including the general tests in `owner-results.xml`. Every test name and parameter must match its report, including negative cases without a journey marker. The checker verifies the clean revision again before reporting success. Use the locked development dependencies when checking the reports. Review the wrapper logs and collection as well. A passing packet establishes fixture results only.

1. Inspect the shared cases and each recorded assertion. Review the supporting fixtures for related bindings, negative cases and alternate paths. Keep a row at candidate until its evidence has been reviewed. Commit any reviewed state changes separately. A commit changes the revision, so collect a fresh packet and review the resulting revision before release.
2. A human reviewer checks the provenance of the reports, actual client behavior and separately authorized live effects against that revision. Reconcile the installed CLI and serving builds with the reviewed source. Record the actual limitations of any narrower check. A browser handoff shows where the owner can act. It does not prove that the owner completed the action.
3. In a private `review.json`, retain the receipt's `revision` and `harness` (filenames mapped to SHA-256 digests). Add `journeys` mapping every ID to a reviewed evidence reference and `clients` mapping each of `claude-desktop`, `claude-code`, `codex-desktop`, `codex-cli` and `raccoon-cli` to its own reviewed reference. Leave out credentials, personal playlist data and private provider identifiers. Hashes bind the reviewed files. They cannot authenticate who ran or reviewed them.

```sh
python -m scripts.check_owner_contract --release \
  --harness-results "$packet"/owner-*.xml --review "$packet/review.json"
```

The collector never marks inventory rows verified or writes a review. CI can still check fixture coverage using `--harness-results` without a release decision.

Run the [Linux harness](../guides/testing-harness.md) for changes affecting sign-in, playlist writes, scheduling, Activity or email. The Friday test uses the real harness API and worker with fake providers. It exercises CLI sign-in against the harness, with a temporary profile, an isolated credential store and a loopback HTTP transport. Check the installed wheel and real browser consent separately.


## Library shuffles

The Library requests an exact order from the same planner as the standalone CLI and hosted MCP. The review samples once, identifies pins by dated occurrence and shows the original positions in their proposed order. An unchanged sample issues no confirmation. An ambiguous copy, unresolved pin or move plan outside the worker budget requires a different review.

The server stores up to five short-lived commands separately from the browser login. An editable collaborator retains web access. Delegated direct shuffles still require ownership. A confirmation requires the same grant, playlist, review reference and request key. Replay recovery precedes expiry checks. After a lost response, only a matching expired decision with no stored operation releases the browser to start again. The existing positional Workshop worker checks the baseline and pins before moving tracks, verifies the dated order and records history within the originating session. Undo selects that session’s previous URI order. It cannot restore the original add dates of identical copies. A changed live baseline may advance history even when only dated copies move. The server reserves the review key for JSON confirmation and rejects its use with legacy forms.

## Scheduled Newest First

A standalone shuffle with jitter 1 uses the same dated order planner for a timer and for Run now. Setup and graph reviews explain that a playlist can grow beyond 100 tracks. The server binds the notice to the review. A timer needs no second confirmation. It freezes the method and dated row mapping on the worker when it reads the playlist. Only manual reviews supply a precomputed order digest at admission.

Through 100 tracks the worker uses in-place moves or verifies that nothing needs moving. If preserving dates would exceed the request budget, review or execution stops before writing. A larger playlist can still use a single range move. A larger rebuild resets Spotify Date Added, so the worker refuses a rebuild with pins or duplicate tracks. It never substitutes replacement when an in-place plan exceeds the request budget. A rebuild writes the playlist from its end, so its new dates follow its order and the next run finds it sorted. Dates that don't follow the order, for example after a rebuild that began at the front, decide the next run: it sorts by them, and the playlist keeps that order, even a wrong one. After that run, restoring a snapshot with the right order once puts it right. A previously frozen replacement finishes under its original plan. Recover or drain pending operations with a compatible worker before rolling back.

## Workshop, receipts and source recovery

Catalog and external playlist results identify individual occurrences. **Add to draft** and **Add missing tracks to draft** skip tracks already present. **Add another copy** explicitly stages one more occurrence, matching a selected `add` edit in a CLI or MCP draft. An imported occurrence carries its source date for draft sorting even when its URI matches a live track. A single import rechecks the selected slot against the source revision. Bulk imports recheck the listing. Resuming an order-only copy cannot recover all source details. The browser asks the owner to add those tracks again before sorting by date or album. Artist Spacing can use the primary artist if a named draft retained it exactly. A shortened label or a secondary artist cannot stand in for the primary artist. Earlier saved drafts have display labels only. The delegated shuffles use private group identifiers for artists and albums, including imported, Inbox and Archive tracks. Saving a membership change still requires a separate review.

An external playlist page counts provider slots. Missing, restricted, relinked or unplayable tracks, local files and episodes leave gaps in the returned positions. Follow `next_cursor` even if a page contains no selectable tracks. Staging rechecks the chosen position, track and date. Live playlist orders and archive returns still require a complete supported window.

The browser keeps its interactive draft locally. The other clients use encrypted, expiring draft rows bound to a connection, workspace, provider and permission generation. The Workshop view issues a revision for the observed order, add dates and pins. Each edit replaces that revision. Selected catalog and archive entries must resolve against their source. Named sessions share the browser’s versioned occurrence map, including the source positions and a fingerprint over the original order and add dates. Loading a changed baseline requires fresh review. Legacy sessions with only URIs reject ambiguous copies.

All transports enqueue `workshop_commit`. The hosted review freezes the occurrence mapping, membership warning and requested source tasks. A retained task stores its source binding, selected rows and any required archive baseline in the command. The target order stays on the parent. A pending, failed or unverified parent cannot authorize a source operation.

Removed songs of the owner's own playlist become an archive task if the request asks for it, or if it says nothing and the automatic setting of the linked archive is on. The review reads only the size of the archive. The save reads its complete order once and stores it as the baseline, so that a repeated step can tell its own finished append from another change. A song added to the archive between review and save needs no new review. A draft that also returns songs from the archive reads it completely both times, for that return, and its return task comes first.

Both review paths preserve dated permutations through 100 tracks. For larger permutations, replacement is limited to unique rows without pins and disclosed before approval. The worker rejects the replacement if a pin has appeared. A contiguous addition or removal of every instance of selected URIs uses the same incremental method on all three surfaces. Pinned copies must stay in their original slots. The worker rechecks the reviewed pins before writing. Mixed edits disclose any replacement that can reset add dates. An active pin blocks every reviewed replacement, including one that would keep the pinned track at the same position. The request budget uses 50 rows per read page and counts contiguous range writes up to 100 rows, including extra pages seen during the current read.

After a verified save, use `list_cleanup`, `inspect_cleanup` and `preview_cleanup_retry` or open the source section in Activity. One additional confirmation authorizes just that source task. A known pre-dispatch cancellation or fully verified rollback requires fresh review. The worker validates the source and target snapshots before cleanup. Current playlist contents alone cannot settle a failed publication. Archive return can remove all matching copies. Immediate unarchive uses the separate two-resource command.

The new command fields default to absent for older queued work. The API checks leader capabilities before admitting new command forms. Roll workers forward before enabling their producers. During rollback stop new admissions first, then drain or reconcile outstanding work with a compatible worker. The CLI wheel contains the request grammar and transport, with no provider adapter or worker code.
