# raccoon.fm CLI

Use `raccoon` to inspect your raccoon.fm workspace and confirm a change from a terminal. The hosted service validates requests, manages schedules, performs playlist work and verifies results. The client needs Python 3.12 or later, a browser for sign-in and a working macOS Keychain, Windows Credential Manager or Linux Secret Service.

## Install from a checkout

Clone the repository and install the CLI in its own environment with uv. If you already have the source, start from the repository root and run the install command.

```sh
git clone https://github.com/chrisrogers37/raccoon.fm.git
cd raccoon.fm
uv tool install ./cli
raccoon --help
```

This build requires a checkout containing `cli/` and the matching hosted owner API. To install a local wheel instead, run `uv build --wheel cli --out-dir cli/dist` and `pipx install cli/dist/raccoon_fm-0.1.0-py3-none-any.whl`. Keep the previous wheel to roll back with `pipx install --force <previous-wheel>`.

## Connect a workspace

```sh
raccoon auth login --workspace home
raccoon workspace list
raccoon workspace use --workspace home
raccoon auth status
```

Sign in through the browser and approve the intended workspace within 10 minutes. The browser returns to a local callback. Before you approve, press Ctrl+C in the terminal to cancel. If the request expires, close that tab and repeat the login command.

If sign-in stops after approval, check [CLI sessions](https://raccoon.fm/settings#cli-sessions). Match the new session by its `grant_ref` if the CLI returned one. If the reply was lost, check **Signed in** and **Last used** for recent sessions. Select **Sign out** only for a session you recognize as unused.

Other workspaces stay usable while you sign in. A second login returns `sign_in_in_progress` until the first finishes. If an older CLI claims the same alias during sign-in, the first saved workspace keeps it. raccoon.fm tries to revoke the unused session. If you see `revocation_unknown`, use the returned grant reference to revoke that session in Settings.

Each sign-in starts a separate read-only session. To allow confirmed changes, match the `grant_ref` from `raccoon auth status --json` to the session in [Settings](https://raccoon.fm/settings#cli-sessions) and enable that permission. Every change still needs its own review and confirmation. Never paste a token into a command.

Choose a local alias at login (default `home`). Use a different alias for another workspace. An explicit `--workspace` wins, followed by your saved choice, then the sole local workspace. With multiple workspaces and no default, select one before continuing. A local index stores the aliases and opaque workspace and session references. Credentials stay in the OS keychain.

A session expires after 30 days. Access tokens last up to 15 minutes. Refresh rotates the credential and invalidates pending previews. You can still retrieve a completed decision for 24 hours on the same active connection if write permission has stayed unchanged. If a refresh reply gets lost, revoke the session in Settings, forget the alias and sign in again.

Use `raccoon auth logout --workspace home` to revoke that session and clear local credentials. If revocation cannot be confirmed, check Settings. `raccoon auth forget --workspace home` only clears local access. The session may remain authorized on the server.

## Run the existing Friday routine once

List candidates and inspect the intended one. The shell variables below stand for references and a revision returned by the previous calls. If multiple routines match, check timing, the algorithm and the schedule ID before selecting one.

```sh
raccoon routine list --weekday fri --job-type shuffle
raccoon routine get --routine-ref "$R"
raccoon routine run --routine-ref "$R" --expected-revision "$V"
raccoon preview get --preview-ref "$P"
raccoon preview apply --preview-ref "$P"
raccoon operation get --run-ref "$U" --wait --timeout-s 60
```

`routine run` only previews a single manual run. The saved timer stays in place. `preview apply` reloads that exact preview and shows it with the selected workspace and session. Enter `y` or `yes` at the terminal to approve. A pipe, EOF or blank response cannot grant approval. To discard a preview, use `raccoon preview cancel --preview-ref "$P"`. After a lost submit response, use `preview get` with the same reference to recover the receipt. An accepted run still needs verification. Waiting reads status at most once every two seconds. Interrupting the wait leaves hosted work running.

For a settled saved routine, `operation get` lists steps in order, any observed counts and record updates. Use `routine history --routine-ref "$R"` or `activity get --run-ref "$U"` to find the same run again. In JSON, `routine_detail` is null while the operation is pending or detail is unavailable. Unknown counts stay absent. Use the top-level `effect` to determine what was verified. A partial result, a completed step or a recorded history entry alone cannot establish that the whole playlist changed.

A saved exact Newest First review shows the proposed order by original position. The first number in `position_mapping` identifies which current track will come first. The three possible methods are listed below.

| Method | What happens |
|---|---|
| `no_change` | The worker checks the playlist and records a run without changing tracks. |
| `move` | raccoon.fm preserves Date Added and checks the final order and dates. One range move can shift many positions. |
| `replace` | raccoon.fm rebuilds the playlist in batches. Spotify resets Date Added. Undo and snapshots cannot restore those dates. |

Through 100 tracks, an over-budget move plan is refused. Larger lists can still use one safe range move. A replacement requires a reviewed warning and is refused if any pin or duplicate would lose its identity. In JSON a replacement has `move_count: null`. If compensation restored only the track order, `rollback_scope` is `track_order_only`. Check the latest run before retrying. This manual review does not authorize any future scheduled change.

### Activity and email

The legacy `--notifications-enabled` preference only stores its value. It has no effect on delivery. Run now failures stay in Activity. Use `raccoon email get` to inspect scheduled alerts, other event types and delivery availability. Use the returned revision as `$V` and a listed type to preview a change, for example `raccoon email update --type routine_partial --enabled false --expected-revision "$V"`. Review and confirm the exact preview as above. Disabling one type cancels its unsubmitted emails and keeps Activity history. Verify recipient addresses privately in Settings.

## Choose a playlist and pin one copy

Find an exact name, then use the returned playlist reference as `$T`. A search may return several matches. Use the count, sharing state and saved preferences to identify your playlist. If those details cannot distinguish it, check in the web app before continuing. Results omit provider titles and track data.

```sh
raccoon library list --name "Morning Mix" --section all
raccoon playlist get --playlist-ref "$T"
raccoon pin get --playlist-ref "$T" --position 4
raccoon pin update --playlist-ref "$T" --position 4 --action pin --expected-revision "$PIN_REVISION"
raccoon preview apply --preview-ref "$P"
raccoon pin list --playlist-ref "$T"
```

Use the revision from `pin get` for `$PIN_REVISION`. Positions start at 1. A new pin lasts 30 days. Use the saved `--pin-ref` instead of a position with `--action make_permanent` or `--action unpin`. An unresolved copy can still be removed by its saved reference. Each change needs a fresh revision and its own confirmation.

`library update --pinned true` adds a playlist to your favorites. This local preference is also available for visible collaborative playlists. Track pins and playlist setup require ownership. Use `library list --refresh true` to refresh the web Library cache.

## Inspect choices and run a collection action

Use the playlist reference from your current workspace. Read the source revision with `setup get`. Selection commands return bounded positions and opaque references. Inspect titles privately in Workshop. No command below commits a draft or creates a timer.

```sh
raccoon workshop get --playlist-ref "$P" --limit 20
raccoon track search --query "$QUERY" --limit 5
raccoon playlist external --url "$URL"
raccoon archive list --playlist-ref "$P"
raccoon snapshot tracks --snapshot-ref "$SNAPSHOT"
raccoon setup get --playlist-ref "$P"
raccoon collection run --playlist-ref "$P" --expected-revision "$V" --action collect
```

Choose `collect`, `add` or `collect_and_add` to preview exactly one action. Direct Add can run with automatic additions off. It leaves that setting alone. Check the source counts, collection and target, then confirm the returned preview separately. Follow the receipt using `operation get`. An `inbox_verified` effect confirms items staged in the Inbox without a playlist write. If Add fails after Collect, check the retained Collect result before trying again.

To release particular saved pins in one review, pass a JSON array with `raccoon pin clear --playlist-ref "$P" --expected-revision "$V" --pin-refs "$PIN_REFS_JSON"`. Use the pins revision for this command. Omitting `--pin-refs` previews releasing every active pin. Empty selections are rejected.

## Stage a Workshop change

Use a playlist reference from the picker and the revision returned by each read or edit. Positions start at one. A move preserves the identity of that occurrence even if other copies of the same track are present.

```sh
raccoon playlist list --refresh true
raccoon workshop get --playlist-ref "$T"
raccoon draft stage --playlist-ref "$T" --expected-revision "$V" \
  --edits '[{"op":"move","position":3,"to":1}]'
raccoon draft get --draft-ref "$D"
raccoon workshop commit --draft-ref "$D" --expected-revision "$DV"
```

Pass `--edits '[]'` to start from the current order. For larger edits, use `--edits-file edits.json` with the same UTF-8 array. Review every page and the new revision after each edit. The hosted service holds the private draft for up to ten minutes. A new sign-in or a permission change can require reopening it. Discard with `raccoon draft discard --draft-ref "$D" --expected-revision "$DV"`.

To keep an order without writing to Spotify, use `raccoon session save --name "Weekend" --draft-ref "$D" --expected-revision "$DV"` and confirm the resulting preview. Named sessions store an order. Reopening a legacy order can fail when identical copies cannot be matched safely.

For a playlist save, check the additions, removals, pin positions and date warning, then run `raccoon preview apply --preview-ref "$P"`. A replacement can change Spotify add dates. If a source selection is staged, the playlist save and the source cleanup each have their own confirmation. Select `--archive-removed true` at review to request a later archive append for removed live rows.

## Finish source work

Wait for the target save to be verified. Use the same workspace in Activity, CLI or the connector. An unknown outcome is safe to inspect. Wait for it to settle before retrying.

```sh
raccoon operation get --run-ref "$U" --wait
raccoon cleanup list --run-ref "$U"
raccoon cleanup inspect --task-ref "$K"
raccoon cleanup retry --task-ref "$K" --expected-revision "$KV"
```

When retry is available, check the count of matching source copies. Spotify removal affects every matching copy in the source. Approve the new preview separately, poll its own run, then inspect the task again. This does not resubmit the target playlist.

To return selected archive tracks immediately, use `raccoon archive unarchive`. To edit them first, use `raccoon archive stage` with a Workshop draft. Use `--help` on either command for the exact reference and revision arguments.

## Continue a private action in Settings

Opening a Settings link never performs the requested action. Use the signed-in owner view to manage tokens, grant access, confirm the email recipient or complete provider consent. If a connection was revoked or the account was closed, return directly to the website to check its status. A disconnected client cannot read the outcome.

## Review an Inbox dismissal

```sh
raccoon inbox list
raccoon inbox get --inbox-ref "$I" --limit 50
raccoon inbox dismiss --inbox-ref "$I" --pending-refs "$PENDING_REFS_JSON" --expected-revision "$INBOX_REVISION"
```

Set `$PENDING_REFS_JSON` to a JSON array containing only the reviewed references. Use the destination’s current revision. Each confirmation covers up to 200 items. Recheck the remaining items before reviewing another batch. The worker dismisses the selected Inbox entries first. If the preview includes collection cleanup, it then removes all matching copies from that linked collection. The target playlist stays unchanged. A failed cleanup leaves the entries dismissed. Check the run after confirmation.

## Review a routine edit

```sh
raccoon routine edit --routine-ref "$R" --expected-revision "$V" \
  --timing '{"kind":"weekly","weekday":"fri","time":"18:00","timezone":"America/New_York"}' \
  --desired-enabled false
```

This previews a schedule change that also pauses the routine. Omit `--desired-enabled` to preserve its current state. When switching to an operation that has no shuffle algorithm, use `--algorithm-name null` to clear the saved algorithm. Review the returned preview before confirming.

## Read results and automate checks

Run `raccoon <resource> <verb> --help` for the installed schema. Use one quoted JSON argument for each array or object. Supply booleans as `true` or `false`. Omitted flags remain absent, so the server controls defaults. Output is plain text by default. `--json` prints one versioned result on stdout and keeps prompts on stderr. A successful response includes `v`, `ok` and `data`. A refusal includes `v`, `ok` and `error.code`.

| Exit | Meaning |
| --- | --- |
| 0 | Read, preview, configuration action or verified run |
| 2 | Invalid command or input |
| 3 | Sign-in, secure storage, workspace selection or permission issue |
| 4 | Confirmation or private owner review needed, expired preview or other refusal |
| 5 | Retryable service or rate limit error |
| 6 | Accepted or pending run, including a wait deadline |
| 7 | Run needs attention, failed, rolled back or lacks proof |
| 8 | Outcome or response uncertain. Inspect the same receipt before proceeding |
| 130 | Interrupted |

When a restore needs private metadata or covers too many resources for a complete terminal review, the server may return `data.status=owner_review_required`. Exit 4 preserves the run reference and web link. The review must continue in raccoon.fm and no restore has been queued. An `ok` response only confirms that the server handled the request.

## Local checks

Run `.venv/bin/python -m pytest cli/tests` from the repository root. Tests use a local callback and fake browser, credentials and API. The packaged `operations.json` comes from the hosted service's command bindings. Update those bindings and regenerate the manifest when adding an operation.
