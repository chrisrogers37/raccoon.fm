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
batches. Count actions and batches separately when checking acknowledgements.
Test links open the source file. Each link title gives the pytest function name.

| Evidence | Recovery decision | Implementation and test |
| --- | --- | --- |
| No effect, no uncertain dispatch | Exhausted reads can end the run as `failed` and free the target. An empty batch list cannot trigger the hold for exhausted reads after acknowledged writes. | [`_verifying`][journal] · [empty rotation][empty] |
| Only a prefix completed | On abort, reconcile all resources first. Compensate only the reversible effects in the active step if safe. Preserve external edits and hold conflicts for review. | [`compensate`][journal] · [partial swap][prefix] · [external edit][edit] |
| A batch is `dispatched` without an acknowledgement | Reconcile before sending anything. A baseline read may lag. Replay requires positive settlement and compatible pre-dispatch evidence. A move also needs the exact revision, occurrence order and an effectful move. Leave unresolved ambiguity for review. | [`reconcile_resource`][recovery] · [unsettled baseline][uncertain] · [settled move][settled] |
| All planned writes acknowledged | In forward execution, the current step must reach `verification_end` with nonempty batches, all acknowledged. Retry fresh reads. On exhaustion save the abort and `needs_attention` together. Keep the changes. | [`_exhaust_read_retry`][journal] · [last acknowledgement and restart][exhausted] |
| Fresh verification succeeded | The rotation executor retains proof in memory as soon as the expected orders match. The journal then reconciles the ledger before saving `current.verified`. A proof checkpoint failure can leave verified effects without a durable receipt. Preserve them for review. | [`verify_resources`][resources] · [`verify_step`][journal] · [second read][ledger] · [checkpoint failure][checkpoint] |
| Local acceptance committed | The accepted boundary and `runtime.local_steps["accept.<step>"]` commit together. If the reply was lost, reload and reuse matching results. Never infer rollback from an exception alone. | [`composite_step`][runtime] · [both commit outcomes][receipt] |
| Worker restarted | Resume frozen choices and reconcile before continuing. Skip accepted steps. For a saved rotation terminal candidate, revalidate and finish local work without another forward write or rollback. A fresh conflict still requires review. | [`_protect_recovery` and `_recover_terminal`][worker] · [terminal crash][terminal] · [changed playlist][changed] |

For older jobs missing `verification_end`, [runtime initialization][runtime]
calls [`recover_verification_boundary`][resources] before recovery reads.
It compares the frozen actions to the active step's plans in order. A
[partial prefix][prefix] cannot establish the end. The journal still checks
every acknowledgement. The protection above applies to **read exhaustion**.
A [separate domain abort][abort] can still require compensation.

## When is a playlist read completely?

Every command checks its playlists before its first change, before and after
the writes of each plan, and before it publishes a result. Most commands read
the whole list at each of these checks. A [routine][kinds] asks only for the
[revision, the number of tracks and the details][revision] where a complete
read has already found the expected list. If one of them differs, it reads
the list completely and judges it as described above.

Right before a batch, every command makes do with the same small request,
except before a move of single tracks. There it reads the whole list once,
because the request does not return the dates. If that look does not show
exactly the expected list, with its dates, its details and its revision, the
command reads it completely: two reads that have to agree. It also does so if
an earlier write to the playlist is still unconfirmed. For a change of name or
details it reads what the run works on: the whole playlist, or the details
alone.

Four of a routine's checks are [always complete reads][known].

- **The last look before a write**, as long as anything is left to write. It
  covers every playlist in the journal, not only the one being written. For a
  moment after a change Spotify can return the old list under the new
  revision, and the small request cannot show that. So this look begins at
  least [`SPOTIFY_READ_LAG_SECONDS`][lag] after the step's preparation first
  read each playlist completely. If it did not read one, the time counts from
  the start of the preparation, or of the attempt that takes a saved one up.
- **The [dates][dates] of an exact newest-first shuffle** that replaces the
  whole list. They are compared again right before its first write, and when
  an attempt takes up a saved plan that has not written yet. The small request
  does not return them.
- **The proof after the last write.** The answer to a write names a revision.
  It does not prove the list.
- **The final check of collect, add and archive** at the end of their step. It
  keeps [its own retry limit][parked]. A shuffle that replaces the list uses the
  proof after its last write for this, where it has one.

`complete_reads` in the journal holds the revision of each proof and a
fingerprint of its list. The checkpoint that marks a batch as `dispatched`
also [removes the proof][sent]. A playlist without one is read completely,
except right before a batch. Compensation reads completely at its checks, as
most commands do. So does a run that moves single tracks.

## Follow the failed read

- [`defer_read`][journal] persists the active key, attempts, deadline
  expiries, first deferral and next attempt. If another read fails, the
  displaced budget moves into `read_retry.parked`. A successful keyed read
  [releases its own budget][separate] and any generic operation budget.
  An unkeyed legacy budget clears on the first successful read.
  Successful reconciliation cannot clear a [pending final verification][parked].
- **When retries stop.** The worker stops deferring at the first
  [limit][journal] it reaches. These are [eight failures or three deadline
  expiries per key][counts],
  [15 minutes from first deferral][window] or [24 failures in one direction][phase].
  Compensation starts a [separate bounded budget][compensation].
- **When the next attempt runs.** For stale reads,
  [`defer_read`][journal] sets delay floors of 5, 10, 20, 40 and then
  60 seconds until [exhaustion][stale]. A retry hint cannot push the next
  attempt past the active read's cutoff or any earlier
  [parked verification cutoff][parked] (see [`_retry_cutoff`][journal]). [Confirmed workspace waits][busy] pause the clocks across restarts.
- A [startup database outage][startup] defers recovery. During verification
  the journal can defer a failed [acknowledgement checkpoint][ack]
  or [retry checkpoint][retry].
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

Each attempt that starts its command, or first checks its access, also ends
with [one record of where its time went][attempt].

```text
operation_id=42 attempt=recovery outcome=succeeded seconds=12.4 requests=31 spotify_seconds=9.8 slowest_request_seconds=0.9 workspace_row_seconds=0.6 pause_seconds=0.0 playlist_reads=4 pages_read=16 steps_done=2
```

The outcome is the state the attempt saved. It is `deferred` when the
operation waits for another attempt and `interrupted` when the attempt
ended without saving either. The seconds for Spotify, the workspace row
and pauses never overlap. A pause is a wait before a request is repeated or
before a routine's last look. The rest of `seconds` is the worker's own work
and its database. `playlist_reads` counts complete reads, so a playlist
read twice counts twice. `steps_done` includes steps that earlier attempts
finished. A worker that is killed outright leaves no record, and neither does
a claim that asks Spotify nothing, as when another run has the playlist's turn.

Before a new command starts, the worker [checks the account's access][access] to
its playlists. The record above counts that check too. When Spotify cannot
answer it, the log has a line with `stage=access_check`, the attempt is
`deferred` with `steps_done=None`, and the command is `queued` again with an
empty journal. It ends with `read_retry_exhausted` after
eight such attempts or 15 minutes. The worker keeps this count in memory, so a
restart begins it again.

[`_record_failure`][worker] can report `verified_step_publication_failed`
when local acceptance cannot be confirmed after verification. Use the
stage to locate the failure. A [`journal_read` outage][journalread] after
recovery retained proof can produce that public result before publication
even starts. Distinguish [`journal_checkpoint`][checkpoint] and
[`verified_history`][history] from [`local_publication`][receipt]. Check
both receipt and boundary before concluding that publication failed.

## Worked example with four writes

In the [rotation][rotate] example, A, B, C and D stand for the fixture
tracks. The [interruption test][prefix] reads the outgoing choice from
the first write. Suppose it chose B. With one batch per action, the
`prefix` case stops after two writes and `last_ack` after four.
The `legacy_*` cases repeat those interruptions without an explicit boundary.

| Write | Target | Archive |
| --- | --- | --- |
| POST B to archive | A B C | D B |
| POST D to target | A B C D | D B |
| DELETE B from target | A C D | D B |
| DELETE D from archive | A C D | B |

The completed swap preserves both counts. Compare full order and revisions.

- **After two adds**, exhausted recovery reads followed by safe reconciliation
  can produce two compensating PUTs, archive then target, and `rolled_back`.
- **After the first removal**, the archive's PUT would take B out of the only
  playlist it is in. So the rollback first adds B back to the target. Then the
  same two PUTs follow.
- **After all four acknowledgements, while still running**, a timeout can
  defer [verification][resume]. If the playlists still match on retry, expect
  four writes total and one acceptance. A conflicting edit instead leaves
  the playlist held and the edit intact.
- **Once the final read budget is exhausted after four acknowledgements**,
  expect terminal `needs_attention`, both playlists held, no compensation
  and no `accept.rotate` receipt. The worker will not retry automatically.
  Any PUTs restoring the old lists solely because verification ran out of
  retries would be an unintended rollback.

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
the in-process examples with fake Spotify. The test fixture creates a
fresh in-memory SQLite database for each case.

```sh
python -m pytest --fail-on-skip \
  tests/services/operations/test_routine_commands.py::test_interrupted_swap_only_compensates_a_partial_swap_on_read_exhaustion \
  tests/services/operations/test_routine_commands.py::test_parked_swap_verification_survives_reconciliation_outage \
  tests/services/operations/test_worker_diagnostics.py::test_acceptance_error_does_not_claim_the_transaction_rolled_back
```

For the browser and scheduler journey, follow the [Linux harness setup](testing-harness.md)
and [Activity prerequisites](activity-email.md#qualify-email-separately).
Reserve a disposable database for the harness. These tests empty its
application tables.

```sh
unset HARNESS_ACTIVITY_MAIL_PORT
scripts/harness.sh setup --quick
scripts/harness.sh e2e --fail-on-skip -k test_verified_partial_hold_survives_review_and_tuesday_restart
scripts/harness.sh down
```

[journal]: ../../raccoon/services/operations/journal.py
[recovery]: ../../raccoon/services/operations/recovery.py
[resources]: ../../raccoon/services/operations/executors/resources.py
[runtime]: ../../raccoon/services/operations/runtime.py
[worker]: ../../raccoon/worker.py
[kinds]: ../../raccoon/services/operations/runtime.py "ROUTINE_KINDS"
[revision]: ../../raccoon/services/operations/runtime.py "read_snapshot"
[lag]: ../../config.py "SPOTIFY_READ_LAG_SECONDS"
[known]: ../../tests/services/operations/test_known_lists.py "test_a_routine_reads_completely_only_before_its_first_write_and_after_its_last"
[dates]: ../../tests/services/operations/test_routine_complete_reads.py "test_an_exact_newest_first_shuffle_also_reads_its_dates_again_before_its_first_write"
[sent]: ../../tests/services/operations/test_known_lists.py "test_a_retry_after_a_send_reads_completely_while_spotify_shows_the_old_revision"
[logs]: ../../raccoon/services/operations/diagnostics.py
[rotate]: ../../raccoon/services/operations/executors/rotate.py
[hold]: ../../raccoon/routes/operations.py "playlist_operation_review"
[restore]: ../../raccoon/routes/operations.py "operation_restore_context"
[schedule]: ../../raccoon/services/scheduled_admission.py "ineligible_fire"
[empty]: ../../tests/services/operations/test_routine_commands.py "test_exhausted_verification_without_writes_does_not_hold_playlists"
[prefix]: ../../tests/services/operations/test_routine_commands.py "test_interrupted_swap_only_compensates_a_partial_swap_on_read_exhaustion"
[edit]: ../../tests/services/operations/test_crash_recovery.py "test_compensation_never_restores_over_an_external_edit"
[uncertain]: ../../tests/services/operations/test_crash_recovery.py "test_unsettled_ambiguous_dispatch_at_baseline_is_never_replayed"
[settled]: ../../tests/services/operations/test_move_recovery.py "test_exact_settled_pre_dispatch_occurrences_and_revision_permit_replay"
[exhausted]: ../../tests/services/operations/test_routine_commands.py "test_exhausted_swap_verification_keeps_acknowledged_writes"
[checkpoint]: ../../tests/services/operations/test_worker_diagnostics.py "test_verified_checkpoint_failure_precedes_local_acceptance"
[receipt]: ../../tests/services/operations/test_worker_diagnostics.py "test_acceptance_error_does_not_claim_the_transaction_rolled_back"
[terminal]: ../../tests/services/operations/test_worker_finalization.py "test_terminal_crashes_resume_database_only_without_repeated_activity"
[changed]: ../../tests/services/operations/test_worker_finalization.py "test_recovered_terminal_candidate_freshly_detects_external_edit_without_writes"
[abort]: ../../tests/services/operations/test_read_deferral_budget.py "test_crash_after_abort_preserves_verified_read_exhaustion_but_keeps_domain_rollback"
[separate]: ../../tests/services/operations/test_read_deferral_budget.py "test_unrelated_successful_reads_cannot_reset_a_failing_reads_budget"
[parked]: ../../tests/services/operations/test_routine_commands.py "test_parked_swap_verification_survives_reconciliation_outage"
[phase]: ../../tests/services/operations/test_read_deferral_budget.py "test_reads_that_fail_in_turn_stop_deferring_at_the_phase_cap"
[busy]: ../../tests/services/operations/test_read_deferral_budget.py "test_workspace_wait_preserves_active_and_parked_read_windows_across_restarts"
[compensation]: ../../tests/services/operations/test_read_deferral_budget.py "test_permanent_compensation_read_outage_releases_without_unproved_rollback"
[startup]: ../../tests/services/operations/test_routine_commands.py "test_swap_recovery_startup_read_outage_keeps_acknowledged_writes"
[retry]: ../../tests/services/operations/test_routine_commands.py "test_swap_retry_checkpoint_outage_preserves_writes_until_acceptance"
[proof]: ../../tests/services/operations/test_routine_commands.py "test_interrupted_swap_batch_retry_cannot_mask_proof_publication_failure"
[deadline]: ../../tests/services/operations/test_worker_diagnostics.py "test_verification_deadline_is_distinct_from_publication_even_after_proof"
[attempt]: ../../tests/services/operations/test_worker_diagnostics.py "test_each_attempt_ends_with_one_line_that_agrees_with_what_spotify_saw"
[access]: ../../tests/services/operations/test_first_access_check.py "test_a_check_that_spotify_cannot_answer_goes_back_to_the_queue_without_a_turn"
[journalread]: ../../tests/services/operations/test_worker_diagnostics.py "test_journal_read_before_publication_is_identified_even_with_proof"
[history]: ../../tests/services/operations/test_worker_diagnostics.py "test_after_verification_callback_failure_is_separate_from_acceptance"
[resume]: ../../tests/services/operations/test_routine_commands.py "test_resumed_swap_defers_final_read_without_repeating_writes"
[review]: ../../tests/test_fake_spotify_client_contract.py "test_hold_review_compares_only_the_editors_playlist_without_writing"
[restoretest]: ../../tests/routes/test_operation_restore_routes.py "test_owned_review_then_local_only_acceptance_replay_and_worker_completion"
[journey]: ../../tests/e2e/test_activity_incident_journey.py "test_verified_partial_hold_survives_review_and_tuesday_restart"
[ack]: ../../tests/services/operations/test_routine_commands.py "test_swap_post_write_checkpoint_outage_defers_without_compensation"
[counts]: ../../tests/services/operations/test_read_deferral_budget.py "test_repeated_safe_failures_eventually_finish_and_release_the_busy_target"
[window]: ../../tests/services/operations/test_read_deferral_budget.py "test_elapsed_first_deferral_window_is_not_reset_by_a_restart"
[stale]: ../../tests/services/operations/test_routine_commands.py "test_stale_final_verification_is_bounded_despite_fresh_reconciliation"
[ledger]: ../../tests/services/operations/test_worker_diagnostics.py "test_ledger_verification_after_the_executor_read_is_distinct"
