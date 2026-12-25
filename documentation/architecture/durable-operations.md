# Durable direct operations

Shuffle, Undo, visibility changes, snapshot restoration and Workshop target
commits are admitted by the API and executed by `python -m raccoon.worker`.
Their HTTP handlers validate the session, database, CSRF token and local input
without constructing a Spotify client. Read endpoints can contact Spotify.

## Admission and status

A valid write returns HTTP `202`, `operation_id`, a sanitized `operation`, and
`Location: /api/operations/<id>`. Acceptance means the command is saved; it does
not mean Spotify has changed. The owning browser polls that location for the
terminal result. Status requests require the session and database, and do not
authenticate with Spotify. Another user receives `404`.

Clients send `Idempotency-Key` with each distinct submitted intent. Keys contain
1–128 characters. A matching retry returns the original operation before
reading current history or a selected snapshot again. Changing that intent
with the same key returns `409 request_key_conflict`. An active operation reserves
all its targets against new commands from its owner. For another account, a
target becomes busy once Spotify has returned a successful write response for that playlist in the
operation's journal. A collaborative flag alone gives no account-specific proof.
A `409 playlist_busy` names the blocking operation only to its owner. Commands
without a key follow the same conflict rules but cannot identify a retry after
completion.

The command records the validated input, selected snapshot contents and relevant
browser history binding. Snapshot retries therefore preserve the accepted order
even if the snapshot is subsequently deleted. Commands contain neither the full
Flask session nor credentials. Public response schemas are generated from
`web/src/api/contracts.ts`; command schemas remain private worker input.

## Execution and recovery

The worker owns a renewable lease and sorted playlist locks, plus a credential
lock for the user. Everyone who edits a playlist shares its locks, whatever their
workspace. Before the worker takes them for a new command, it makes the reads
that Spotify could refuse the account. If Spotify cannot answer, the command
goes back to the queue without a turn. If Spotify refuses, the command still
takes its turn to record its own result, and gets the same refusal without
another read. The command authorizes its reads again under the locks.

With the locks, the worker opens the operation's journal. An open journal
reserves the worker's turn across retries and crashes. Other accounts can still
submit before proof, and queued work holds no execution turn. A waiting worker
checks for unresolved attention before starting.

Requests that change or read a playlist's settings under these locks follow the
same order: check access, take the locks, check again.
Randomized algorithm choices and original observations are checkpointed before
any mutation. Each HTTP batch has a durable intent and
acknowledgment. Command steps retain their plan ranges, results and working
history so recovery does not select another shuffle or treat a completed write
as its original baseline.

Visibility plans authorize and reconcile metadata without reading playlist
items. Even a visibility no-op has a frozen metadata observation and fresh
verification on recovery. Unsupported playlist items therefore do not prevent
a metadata-only change.

Confirmed prefixes can continue from the journal. A dispatched request observed
at its baseline is ambiguous without a settlement guarantee and requires review.
An external edit produces `needs_attention`; the worker does not overwrite it.
Failures that require restoration persist their abort direction before separate
journaled compensation starts. Rate-limit rejections persist their retry
deadline, release the lease, and resume the same operation when due. Other ready
targets continue while one operation is deferred.

The worker drains at startup and after PostgreSQL notifications. A dedicated
`LISTEN` connection also wakes the worker after registration or reconnect, which
covers commits whose notification was missed. Known lease and retry deadlines
arrange their own wake; there is no idle database polling loop. SIGTERM stops
new claims and allows the active command to settle.

Before another prepared track batch, one small uncached request compares the
playlist's snapshot, number of tracks and frozen metadata. Before a move of
single tracks, one read of the list and its dates takes its place. A mismatch
requires a full read, which means two reads that agree.
Initial, recovered and final reconciliation read complete
contents, with one exception: when nothing is left to write and a routine's
journal holds the proof of a complete read, the same small request is enough
([when a playlist is read completely](../guides/playlist-worker-recovery.md#when-is-a-playlist-read-completely)).
Unacknowledged dispatched writes cannot use this shortcut. Transient read
failures and exhausted budgets persist a retry deadline and retain the current
forward or compensation direction. No provider request runs before that deadline.
Compensation receives an independent bounded budget instead of inheriting a
spent forward budget.

Recovered protection requires a verified nonempty current boundary. A fresh
complete reconciliation also retains its own proof before checkpointing it,
so a database publication failure cannot reverse freshly verified effects.
An empty next boundary cannot inherit protection from an accepted predecessor.

A saved terminal candidate never replays forward work. Lost access, missing
playlists or unsupported items settle it as `needs_attention`, invalidating
current-state claims and releasing its active reservations. Three unclassified
verification failures also require attention. Lease loss and explicit deferral
remain worker controls and do not consume that failure allowance.

The scheduler recovers the most recent eligible due instant within its one-hour
grace window after restart or leadership transfer. Durable scheduled-fire
identity prevents duplicate admission. Definition and enabled-state changes
stamp a nullable `Schedule.definition_changed_at` in the same transaction;
execution bookkeeping leaves it unchanged. Existing rows without that stamp
use their last update conservatively. Interval eligibility starts one interval
after creation, retaining the original cadence phase. Pause and Resume cannot
backfill a slot that predates the current eligible definition.

The worker's public `GET /health` reports a running, non-stopping serving loop.
A replacement may be healthy while the incumbent holds scheduler leadership.
Authenticated private health and registration reads report actual leadership
independently; only the scheduler lock holder installs and fires schedules.
After an activation, pause or resume commits, the API asks the worker to
refresh and waits up to two seconds for that refresh to be applied before it
reads the registration its reply reports.

Starter routines use a versioned local calendar. A repeated wall time uses its
first occurrence, and a nonexistent wall time is skipped. Activation records
the reviewed UTC slot and acceptance time together. The original request key
also recovers a definitive refusal at the reviewed cutoff. The worker can recover that
exact slot for one hour, then records a history-only skip if it was never
admitted. Registration distinguishes pending, future, due and missed timing.
The execution record carries the worker’s verified playlist outcome.

Starter routines are available whenever workspace controls, Spotify access and
the scheduler permit them. Workspace owners can pause individual routines or
use their workspace controls. Turning off scheduling still leaves the setup
link visible with an explanation.

For standalone #373 on schema `302000000005`, the rollback release is
`590e2bf` (#374).

For the combined occurrence-pin release on `121000000002`, keep both pin
migrations applied. In a private clone at the deployed pin revision, apply
the server-side inverse of the #373 merge to restore the starter gate and
drain command.

```sh
git fetch origin refs/pull/372/head
git diff 24d4f28 bf6a644 -- config.py shuffify | git apply --3way
```

If `routine_capture.py` conflicts, keep the current pin import and capture
logic alongside the restored `starter_enabled` import and manual admission
guard. Stage the resolution in the clone. Restore a dump of the migrated
database to a private PostgreSQL database. Verify normal startup at
`121000000002` and rehearse the drain on that copy.

Stop the ungated API and worker processes. Run the candidate API and workers
with `ROUTINE_STARTER_ENABLED=false`. Run
`flask check-starter-rollback --disable` to pause saved starters and clear
unadmitted starter slots. Let these workers settle accepted executions.
Repeat `flask check-starter-rollback` until it exits zero with `ready` true.
Keep the gate closed for the duration of the rollback. Verify that any
replacement worker supports the migrated schema and retained operations
before it consumes the shared queue.

## History and local effects

Undo history is isolated by user and an opaque server-generated browser scope.
The latest confirmed operation receipt is authoritative; old Flask-session
history is imported only when no receipt exists. Clear receipts are tombstones.
A library loads its requested histories in one scoped query that projects only
receipts, rather than repeatedly fetching complete command journals.

History becomes visible only when its operation has a matching confirmed
terminal state. Polling never mirrors it into the browser session. Undo freezes
the selected revision and refuses a newer revision before dispatch. A rollback
retains the original history. Failed history confirmation preserves verified
Spotify facts and produces `needs_attention` without compensating a verified
save solely because history failed.

Snapshot creation and retention, activity logging, and track-lock reconciliation
use short fenced local transactions. Each effect and its receipt commit
together. Optional bookkeeping failures have durable receipts and do not repeat
on recovery. No database transaction spans Spotify I/O. Schedule deletion
detaches durable operations instead of deleting their history receipts, and
legacy stale-execution cleanup excludes durable operations.

## Saved playlist storage

| Inventory per account | Inclusive limit | How a save uses capacity |
| --- | ---: | --- |
| Snapshots, manual and automatic combined | 200 | One row. An insertion that rotates a full playlist's oldest snapshot consumes no additional row. |
| Saved Workshop sessions | 50 | One row per named save. Editing the same session consumes no slot. |
| Playlists across both stores | 50 | The union of Spotify playlist IDs owned by this account. A playlist in both stores counts once. |

These budgets allow ten snapshots on each of twenty working playlists, or up to fifty playlists with shorter histories. Fifty Workshop slots accommodate a draft for each of those playlists or several drafts for a smaller collection. The settings default of ten snapshots per playlist, the maximum and fallback of fifty, and the ten saved sessions per playlist still apply.

Existing rows remain readable, and existing snapshots can be restored. An owner can edit saved sessions and delete records at any count. A create can proceed if each inventory it grows has room. For example, an owner over the snapshot cap can rotate a full playlist, or add a Workshop session on an existing playlist if session capacity permits. Lowering the per-playlist snapshot setting takes effect on the next snapshot for that playlist. A multi-destination step accounts for all rotations before it checks its net growth. Other playlists keep their history. Once a deletion commits, its row stops counting. The playlist slot opens only after the last record in **both** stores is gone. An owner above a limit must drop below it before growing that inventory again.

Manual snapshot and Workshop session routes return HTTP 409 with the exhausted account limit. The existing per-playlist Workshop limit retains its HTTP 400 response. Stores serialize additions on the same PostgreSQL user row before checking capacity. A snapshot insert and its playlist rotation commit together. Direct Workshop saves use this same snapshot writer. Queued Workshop commits, direct shuffle and snapshot restore, and changing routine steps use it with the worker's fenced session and `commit=False`. Automatic snapshots are optional. A Workshop save, a shuffle or a snapshot restore whose snapshot is refused or fails says so in its message, and names the limit when that was the reason. A routine step saves all its destination snapshots in one savepoint. A refusal rolls back every insert and rotation in that set, and the worker publishes the optional-step failure receipt. A recovered composite operation can use that receipt after an earlier Spotify write.

## Execution retention

Keep full execution records for **90 days after completion (UTC)** to allow recent runs to be investigated. The exact cutoff is inclusive for retention. A maintenance invocation visits at most 100 IDs in primary-key order in one transaction. For example, run this from the configured application environment:

Inspect one page without changing any records using the operator CLI.

```sh
flask --app run:app prune-executions --report --limit 100
```

For later report pages, pass the first response’s `as_of` to `--as-of` and its cursor to `--after-id`. Keep `--report` on every page. This fixes the age cutoff across pages. Concurrent changes can still affect what each page sees. The report counts each protected row once in `current` and lists all applicable reasons in `protected_by`. The `snapshot_linked_durable` breakdown covers rows still protected by a snapshot. Its `would_compact` count is hypothetical. The separate `snapshot_move_candidates` group counts only eligible linked moves already included in `current.compact`. Its byte totals measure the entire candidate journals before compaction. PostgreSQL reports stored journal bytes separately from text bytes. Neither measures reclaimable table space. The report checks existing move evidence without transferring dates or reserving any locks.

The writer checks eligibility again under its locks. Run it separately only when cleanup is intended.

```sh
flask --app run:app prune-executions --limit 100
```

The JSON output gives the number examined, deleted and compacted. Pass a non-null `next_after_id` back with `--after-id` for the next page. A null cursor ends the sweep. Start the next sweep at zero to revisit records that aged out, lost a reference, or were locked during an earlier sweep. A repeated page is safe. This is an operator-invoked command.

- Delete completed legacy execution rows with recognized terminal status when no snapshot, journal, request key or scheduled fire needs them. Preserve unknown or incomplete records.
- Compact settled queue operations in place. Drop private plans, compensation, resources, local checkpoints and obsolete Undo history. Preserve the original ID, public result, progress, recovery summary and execution-history columns. For source finalization, archive returns, creation and Inbox dismissal, verify the full checkpoints before discarding them. Keep a versioned digest only for a verified success. It binds the workspace, execution, kind, targets and result so an altered summary cannot stand in for the verified outcome. Clear the unkeyed command payload. Retain the original payload on keyed and scheduled rows for exact-command and intent comparisons, including a changed request's conflict. The stored UTC fire continues to deduplicate callbacks and supply the scheduler's recovery floor.
- Preserve every saved snapshot and its execution link. An old, successful, keyed Workshop commit may compact its journal while retaining a single pre-commit snapshot. The snapshot must independently preserve the exact original order, including duplicates. The original command must retain every occurrence date and the permutation, and a single accepted in-place move plan must match the verified dated readback in the retained result. This exception never transfers dates or modifies a snapshot. Replacements, routine runs, legacy records and incomplete or mismatched evidence remain protected while linked. A busy snapshot or active Undo also prevents compaction. The writer checks the link again with the execution and snapshot locked.
- Preserve every restoration child and parents identified by the child's capture or by a resolution marker. A queued snapshot restore owns its captured order even if its source snapshot is deleted. Reviewed operation restoration still needs the original journal and the child's proof of dispatch or resolution.
- Keep queued, leased, compensating and attention rows. Preserve ambiguous dispatches, unfinished finalization and private journals without a recognized final decision. Keep each scope's latest confirmed history per playlist, including an explicit clear. An older receipt expires only after a later confirmed receipt covers **every** playlist and pending work has released both its captured revision and staged parent revision. Cleanup takes the same owner lock as admission before checking those references. If an admission is still capturing its command, cleanup skips the receipt for this sweep.

## Verification

Tests exercise the real Spotify API batching and HTTP observer against local
providers, including lost responses, crash boundaries, duplicate occurrences,
partial batches, durable deferral, history publication and bookkeeping receipts.
Admission and polling tests forbid Spotify authentication and transport calls.
PostgreSQL tests cover keyed admission races, claim fencing, lock ownership and
notification reconnects. The isolated live harness runs the API and idle worker
as separate processes and checks the provider's actual playlist contents.
