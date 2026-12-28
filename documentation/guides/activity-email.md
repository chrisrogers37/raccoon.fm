# Owner Activity and optional email

Activity belongs to the signed-in workspace. Its stable links open through sign-in and recheck the current owner and Spotify access. An incident's opening, review, correction and recovery share a timeline. Marking a partial reviewed records the owner's decision. A playlist hold has its own guarded review in the workshop. Once a held slot records its skip, releasing the hold leaves that slot final and restores eligibility for the next scheduled run.

For a held playlist, use the [worker recovery decision table](playlist-worker-recovery.md) to distinguish an unverified write, a local recording failure and a skipped slot.

## Reconcile the Activity feed

1. Apply the database migrations before running the new web/API and worker versions.
2. For each workspace run `flask audit-activity --workspace ID`. The read-only JSON report compares retained activity logs, execution history and withdrawal receipts to owner feed references. Its scheduled section reclassifies recorded commands and final skips, checks their slot facts, and looks for the opening, repeat or supporting evidence required by each qualifying outcome. It reports fixed upper source IDs and up to ten missing or mismatched execution IDs for each check. Private commands outside the Activity catalog are excluded. When the schedule has changed and its recorded interval is also missing, `cadence_unavailable` identifies slots whose adjacency can no longer be established. A deleted source has no remaining evidence to reconcile.
3. Run `flask backfill-activity --workspace ID --page-size 100` and repeat the audit. Source high-water marks bound each pass. Concurrent current sources publish their own feed references. Historical imports carry a feed-only marker. Let the worker drain pending slot projections, then sample the reported source IDs and corresponding owner-visible entries.
4. Use the mail-disabled harness below to check an older link through sign-in, a second workspace, routine filters, withheld Spotify data, independent playlist writes, and a real worker restart in the held-slot case.

## Qualify email separately

Use the same disposable local harness database for both gates. The fixtures empty the application tables between cases, refresh the worker's schedules and reset fake Google and Spotify. Keep the database through the harness restart so both gates exercise the same migrated schema.

Run Activity with mail disabled first. The five cases cover the held and unheld routines and opening an older Activity link through sign-in at three screen sizes.

```sh
unset HARNESS_ACTIVITY_MAIL_PORT
scripts/harness.sh setup --quick
scripts/harness.sh e2e --fail-on-skip -k 'verified_partial_hold or verified_partial_without_hold or link_to_an_older_activity'
scripts/harness.sh down
```

Restart with mail enabled and pass the mail test file explicitly. These two cases exercise delivery to the owner's default address and a verified alternate. The test hosts its TLS mail receiver on 127.0.0.1 and the harness pins its certificate. Choose an unused local port for the receiver and keep it set through the test.

```sh
export HARNESS_ACTIVITY_MAIL_PORT=8925
scripts/harness.sh setup --quick
scripts/harness.sh e2e tests/e2e/activity_mail_gate.py --fail-on-skip -k test_activity_opt_in_mail_gate
scripts/harness.sh down
unset HARNESS_ACTIVITY_MAIL_PORT
```

Set the same `EMAIL_TRANSPORT_BACKEND` on the API and worker so the API can advertise the worker’s mail service. An absent setting defaults to `disabled`. Configure the sender and provider credentials on the worker. A workspace owner selects each activity type in Settings. The choice "Only when something goes wrong" (`routine_problem`) covers several types. It mails a scheduled run that fails, is rolled back or stops partway, and a run that cannot start until somebody acts (its saved settings do not work, or an earlier operation on the playlist needs review), each only the first time since a good run. Once an email says that an operation needs review, the other runs on the same playlist that wait for that review send none. A run that is missed for a reason that passes by itself (a missed time window, a playlist in use, a time that another operation took, too many unfinished operations) is mailed the second time in a row, whatever the reasons. Every run that needs review and every paused connection is mailed. A good run by hand and a change to the routine end a streak, and runs from before the choice was turned on do not count. An email that was canceled, refused or unconfirmed does not count either, so the next problem is mailed. After an outage only the latest missed time of a routine is recorded, so several missed runs can count as one and send nothing. Pausing, changing or deleting a routine, disconnecting Spotify and a closed Drip gate send nothing by themselves. Linked routines that do not start because of one another send one email together. It is about the routine that caused it, or about the first one if a later one was changed, paused or deleted, and it says that the others did not start. A first routine that is paused or deleted has no set time any more, so nothing is sent then. Delivery rows keep the type of their event. If that type is selected too, it decides, so one event never sends two mails. A run that never started belongs to this choice alone, except that a playlist that is busy twice in a row also has a choice of its own, "Repeated busy playlist". A new verified alternative pauses delivery until confirmed or canceled. Existing accounts obtain a current default recipient through a verified Google sign-in. Re-enrollment and address changes apply prospectively.

## Investigate delivery

When an Activity or verification email ends as unknown or refused, the worker logs a warning with the kind of error and the provider's status, and reports the incident `email_unavailable`. The warning never contains the address or the provider's text. The worker does not repeat the attempt. A temporary refusal is tried up to three times before it counts as refused.

`flask audit-activity --workspace ID` reports pending projections, roots with multiple persisted openings, outstanding queue age, counts by activity type and delivery state, and up to ten unknown delivery IDs for inspection. Count worker or API log events named `activity_duplicate_opening_attempt` by activity type to see duplicate attempts rejected by the source identity constraint. The partial opening and the email intent have separate source keys. Check the original scheduled command or connection cause against the opening before inspecting the intent. The accepted count records provider submissions. Confirm arrival separately in the controlled mailbox during an authorized provider rollout.

Use `flask inspect-activity-delivery --workspace ID --delivery ID` to obtain the stored submission key, last attempt and any acceptance receipt. An unknown submission may already have been accepted. Compare it with the provider's submission records or the SMTP relay logs. When provider records confirm an outcome for that exact key and recipient, record it with `flask reconcile-activity-delivery --workspace ID --delivery ID --submission-key KEY --provider smtp --outcome accepted --receipt RECEIPT`. Use `resend` for an HTTP submission and `refused` for documented non-acceptance. This records the time of confirmation and performs zero sends. Keep it unknown when the provider cannot establish an outcome. The worker does not replay an unknown request. A definitive temporary refusal can retry up to three total attempts with unchanged recipient, sender, content and consent. SMTP Message-ID identifies the request and supplies no duplicate-prevention guarantee. Provider references for this boundary are [SMTP reply semantics](https://datatracker.ietf.org/doc/html/rfc5321#section-4.2.5) and [Resend's error catalog](https://resend.com/docs/api-reference/errors).

The submission boundary begins when the worker contacts the provider. A later opt-out or closure can cancel pending work. A provider may still deliver mail it already accepted. Notification retries and owner review perform no Spotify operations.

## Rollback and data requests

An owner can turn off a type in Settings to cancel its unsubmitted deliveries. To clear all outstanding mail for one workspace, turn off every type. Disabling the deployment’s email transport on both the API and worker also allows this, and pauses every email audience. Preview the queue with `flask pause-activity-email --workspace ID`, then run the command with `--cancel-backlog`. It clears pending and retryable intents and outstanding feed and slot markers under the account lock. Unknown and accepted submissions keep their history. Activity and its incident links continue to work.

For a verified owner data request, use `flask export-activity --workspace ID` to stream the owner-visible Activity, incident transitions, current enrollment and delivery outcomes as JSON Lines. Treat this output as personal data. Workspace access and grant erasure govern what can be exported. Account erasure removes the workspace's feed, alternate recipient, pending verification and delivery rows. Waitlist invitations and operator alerts retain their separate recipients, commands and queues.
