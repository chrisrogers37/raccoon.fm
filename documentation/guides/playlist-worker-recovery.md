# Investigating playlist worker recovery

Start with one operation ID. Check the active step, the batches Spotify
acknowledged and the last local receipt. **A read timeout alone cannot tell
you whether a write landed.** Use [Activity](activity-email.md) for the
owner's timeline and the [test harness](testing-harness.md) to reproduce a
case with fake providers. Keep private journals and playlist contents out
of tickets.

## What should the worker do?

Read this table for the current composite step. Previously accepted steps
stay accepted. A plan describes one action and can contain several HTTP
batches. Count both.

| Evidence | Recovery decision | Implementation and test |
| --- | --- | --- |
| No effect, no uncertain dispatch | Exhausted reads can end the run as `failed` and free the target. An empty batch list cannot establish completion. | [`_verifying`][journal] · [empty rotation][empty] |
| Only a prefix completed | On abort, reconcile all resources first. Compensate only the reversible effects in the active step if safe. Preserve external edits and hold conflicts for review. | [`compensate`][journal] · [partial swap][prefix] · [external edit][edit] |
| A batch is `dispatched` without an acknowledgement | Reconcile before sending anything. A baseline read may lag. Replay requires positive settlement and compatible pre-dispatch evidence. A move also needs the exact revision, occurrence order and an effectful move. Leave unresolved ambiguity for review. | [`reconcile_resource`][recovery] · [unsettled baseline][uncertain] · [settled move][settled] |
| All planned writes acknowledged | In forward execution, the current step must reach `verification_end` with nonempty batches, all acknowledged. Retry fresh reads. On exhaustion save the abort and `needs_attention` together. Keep the changes. | [`_exhaust_read_retry`][journal] · [last acknowledgement and restart][exhausted] |
| Fresh verification succeeded | The executor checks the expected order. The journal then reconciles the ledger and retains proof before saving `current.verified`. A proof checkpoint failure can leave verified effects without a durable receipt. Preserve them for review. | [`verify_resources`][resources] · [`verify_step`][journal] · [checkpoint failure][checkpoint] |
| Local acceptance committed | The accepted boundary and `runtime.local_steps["accept.<step>"]` commit together. If the reply was lost, reload and reuse matching results. Never infer rollback from an exception alone. | [`composite_step`][runtime] · [both commit outcomes][receipt] |
| Worker restarted | Resume frozen choices and reconcile before continuing. Skip accepted steps. For a saved rotation terminal candidate, revalidate and finish local work without another forward write or rollback. A fresh conflict still requires review. | [`_protect_recovery` and `_recover_terminal`][worker] · [terminal crash][terminal] · [changed playlist][changed] |

For older jobs missing `verification_end`, [runtime initialization][runtime]
calls [`recover_verification_boundary`][resources] before recovery reads.
It compares the frozen actions to the active step's plans in order. A
[partial prefix][prefix] cannot establish the end. The journal still checks
every acknowledgement. The protection above applies to **read exhaustion**.
A [separate domain abort][abort] can still require compensation.

## Follow the failed read

- [`defer_read`][journal] persists the active key, attempts, deadline
  expiries, first deferral and next attempt. If another read fails, the
  displaced budget moves into `read_retry.parked`. A successful keyed read
  [releases its own budget][separate] and any generic operation budget.
  An unkeyed legacy budget clears on the first successful read.
  Successful reconciliation cannot clear a [pending final verification][parked].
- The [limits][journal] trigger on the [eighth failure for that key or third
  deadline expiry][counts], [15 minutes from first deferral][window] or
  the [24th failure in that direction][phase], whichever comes first. [Stale reads][stale] have delay
  floors of 5, 10, 20, 40 and then 60 seconds. A retry hint cannot push the
  next attempt past the active read's cutoff or
  any earlier parked verification cutoff.
  [Confirmed workspace waits][busy] pause the clocks across restarts.
  Compensation starts a [separate bounded budget][compensation].
- A [startup database outage][startup] defers recovery. During verification
  the journal can defer a failed [acknowledgement][ack] or [retry checkpoint][retry].
  A pending retry does not excuse a [failed proof checkpoint][proof].

## Read the diagnostics

Filter the [worker's INFO records][logs] by operation ID. A synthetic
example from the [deadline test][deadline] looks like this.

```text
operation_id=42 attempt=recovery stage=spotify_verification cause=deadline proof_retained=True
operation_id=42 attempt=recovery stage=read_retry cause=exhausted proof_retained=True
```

Here recovery had already reconciled the ledger in this attempt. A later
verification read timed out. `proof_retained=True` describes the worker's
in-memory evidence at that call. It does not establish that the proof was
saved, the local transaction committed or the playlist still matches.
Check `recovery.reason` for `read_retry_exhausted` even when the public
result only says `needs_attention`.

[`_record_failure`][worker] can report `verified_step_publication_failed`
when local acceptance cannot be confirmed after verification. Use the
stage to locate the failure. A [`journal_read` outage][journalread] after
recovery retained proof can produce that public result before publication
even starts. Distinguish [`journal_checkpoint`][checkpoint] and
[`verified_history`][history] from [`local_publication`][receipt]. Check
both receipt and boundary before concluding that publication failed.

## Worked example with four writes

In this [rotation][rotate], the target starts with A, B, C and the archive
with D. Suppose the saved choice moves B out and D in. For one batch per
action the [interruption test][prefix] expects this order.

| Write | Target | Archive |
| --- | --- | --- |
| POST B to archive | A B C | D B |
| POST D to target | A B C D | D B |
| DELETE B from target | A C D | D B |
| DELETE D from archive | A C D | B |

After two adds, exhausted recovery reads followed by safe reconciliation
can produce two compensating PUTs, archive then target, and `rolled_back`.
After **all four acknowledgements**, PUTs restoring the old lists solely
because verification timed out would be an unintended rollback. Expect
four writes total, both playlists held, no compensation and no
`accept.rotate` receipt. If a [retry succeeds][resume], expect the same
four writes and one acceptance. Compare full order and revisions. Both
playlists end with their original counts.

In Workshop, open **Playlist tools → Review playlist hold**. Compare the
last verified or acknowledged change with the current Spotify playlist.
Missing evidence means uncertainty. [Keeping the current playlist][hold]
requires fresh editor access and [confirmation of the reviewed version][review].
It releases one hold without writing to Spotify. Check the other playlist
separately. [Restoration][restore] requires its own [review and operation][restoretest]
and can change Spotify. Marking an Activity incident reviewed does neither.
A [recorded skip][schedule] stays final after release and [restart][journey].
Future slots remain eligible subject to the usual checks.

## Reproduce locally

From a development checkout with the test dependencies installed, run
the in-process examples with fake Spotify and a disposable test database.

```sh
python -m pytest --fail-on-skip \
  tests/services/operations/test_routine_commands.py::test_interrupted_swap_only_compensates_a_partial_swap_on_read_exhaustion \
  tests/services/operations/test_routine_commands.py::test_parked_swap_verification_survives_reconciliation_outage \
  tests/services/operations/test_worker_diagnostics.py::test_acceptance_error_does_not_claim_the_transaction_rolled_back
```

For the browser and scheduler journey on Linux, use the
[Activity harness commands](activity-email.md#qualify-email-separately)
and select `test_verified_partial_hold_survives_review_and_tuesday_restart`.

[journal]: ../../shuffify/services/operations/journal.py
[recovery]: ../../shuffify/services/operations/recovery.py
[resources]: ../../shuffify/services/operations/executors/resources.py
[runtime]: ../../shuffify/services/operations/runtime.py
[worker]: ../../shuffify/worker.py
[logs]: ../../shuffify/services/operations/diagnostics.py
[rotate]: ../../shuffify/services/operations/executors/rotate.py
[hold]: ../../shuffify/routes/operations.py#L258
[restore]: ../../shuffify/routes/operations.py#L111
[schedule]: ../../shuffify/services/scheduled_admission.py#L314
[empty]: ../../tests/services/operations/test_routine_commands.py#L602
[prefix]: ../../tests/services/operations/test_routine_commands.py#L468
[edit]: ../../tests/services/operations/test_crash_recovery.py#L248
[uncertain]: ../../tests/services/operations/test_crash_recovery.py#L185
[settled]: ../../tests/services/operations/test_move_recovery.py#L131
[exhausted]: ../../tests/services/operations/test_routine_commands.py#L323
[checkpoint]: ../../tests/services/operations/test_worker_diagnostics.py#L212
[receipt]: ../../tests/services/operations/test_worker_diagnostics.py#L230
[terminal]: ../../tests/services/operations/test_worker_finalization.py#L181
[changed]: ../../tests/services/operations/test_worker_finalization.py#L221
[abort]: ../../tests/services/operations/test_read_deferral_budget.py#L459
[separate]: ../../tests/services/operations/test_read_deferral_budget.py#L220
[parked]: ../../tests/services/operations/test_routine_commands.py#L360
[phase]: ../../tests/services/operations/test_read_deferral_budget.py#L239
[busy]: ../../tests/services/operations/test_read_deferral_budget.py#L100
[compensation]: ../../tests/services/operations/test_read_deferral_budget.py#L365
[startup]: ../../tests/services/operations/test_routine_commands.py#L509
[retry]: ../../tests/services/operations/test_routine_commands.py#L457
[proof]: ../../tests/services/operations/test_routine_commands.py#L523
[deadline]: ../../tests/services/operations/test_worker_diagnostics.py#L146
[journalread]: ../../tests/services/operations/test_worker_diagnostics.py#L164
[history]: ../../tests/services/operations/test_worker_diagnostics.py#L260
[resume]: ../../tests/services/operations/test_routine_commands.py#L284
[review]: ../../tests/test_fake_spotify_client_contract.py#L535
[restoretest]: ../../tests/routes/test_operation_restore_routes.py#L32
[journey]: ../../tests/e2e/test_activity_incident_journey.py#L238
[ack]: ../../tests/services/operations/test_routine_commands.py#L557
[counts]: ../../tests/services/operations/test_read_deferral_budget.py#L266
[window]: ../../tests/services/operations/test_read_deferral_budget.py#L287
[stale]: ../../tests/services/operations/test_routine_commands.py#L338
