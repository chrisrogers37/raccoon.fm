import type { ReactNode } from "react";
import { useMemo, useEffect, useRef, useState } from "react";
import { Link } from "react-router";
import { useSession } from "../../auth/SessionProvider";
import { Button, Select } from "../../components/ui/controls";
import { State } from "../../components/ui/States";
import { useConfirm } from "../../components/tasks/ConfirmDialog";
import { useWorkshop } from "./workspace";
import type { WorkshopController } from "./core/controller";
import type { Occurrence } from "./core/types";
import { useTasks } from "../../components/tasks/TaskPanel";
import type { WorkshopToolContext } from "./workspace";
import type { RowEdit } from "./core/review-diff";
import { describeEdits } from "./core/review-diff";
import type { ReviewedAction, Receipt } from "./core/types";
import { receiptNeedsAttention } from "./core/permissions";
import { refusedBeforePlaylistWrite } from "../../operations/admissions";
import { record } from "../../api/guards";
import { hasIndistinguishableCopies } from "./core/draft-identity";
import { remap, sameObservedRows } from "./core/occurrences";
import { OperationRestoration } from "../../components/results/OperationRestoration";
import { useClock } from "../library/hooks";
import { PlaylistHold } from "./PlaylistHold";
import { describePendingDraft } from "./sources/model";
export function ActorTask({
  actor,
  children,
}: {
  actor: string;
  children: ReactNode;
}) {
  const s = useSession();
  return s.status === "ready" &&
    s.session.signed_in &&
    s.session.user.id === actor ? (
    <>{children}</>
  ) : (
    <State kind="error" title="Confirm the original account">
      The retained task is hidden until its original signed-in account is
      confirmed.
    </State>
  );
}
export function OrderView({
  title,
  rows,
}: {
  title: string;
  rows: readonly Occurrence[];
}) {
  return (
    <section className="sh-workshop-order">
      <h3>
        {title} · {rows.length}
      </h3>
      {rows.length ? (
        <ol>
          {rows.map((r, i) => (
            <li key={r.key}>
              <span>
                {i + 1}. {r.track.name === "Saved track" ? r.uri : r.track.name}
              </span>
              <small>
                {r.track.artists.filter(Boolean).join(", ") ||
                  "Artist unavailable"}
                {r.track.added_at ? ` · Added ${r.track.added_at}` : ""}
              </small>
            </li>
          ))}
        </ol>
      ) : (
        <p>No tracks.</p>
      )}
    </section>
  );
}

export type PlaylistDestination = { id: string; name: string };

export type ReviewIntent = (
  | { mode: "compare" }
  | { mode: "review"; reviewId: number }
  | { mode: "result"; reviewId: number | null }
  | { mode: "error"; message: string }
) & { destination?: PlaylistDestination | undefined };

function Orders({
  before,
  after,
  labels = ["Confirmed baseline", "Reviewed desired order"],
  title = "View full orders",
}: {
  before: readonly Occurrence[];
  after: readonly Occurrence[];
  labels?: [string, string];
  title?: string;
}) {
  const [open, setOpen] = useState(false),
    [desired, setDesired] = useState(true);
  return (
    <details
      className="sh-workshop-details"
      onToggle={(e) => setOpen(e.currentTarget.open)}
    >
      <summary>{title}</summary>
      {open && (
        <>
          <label>
            Order to show
            <Select
              value={desired ? "after" : "before"}
              onChange={(e) => setDesired(e.currentTarget.value === "after")}
            >
              <option value="after">{labels[1]}</option>
              <option value="before">{labels[0]}</option>
            </Select>
          </label>
          <OrderView
            title={labels[desired ? 1 : 0]}
            rows={desired ? after : before}
          />
        </>
      )}
    </details>
  );
}

function Edit({ edit: { row, from, to } }: { edit: RowEdit }) {
  const artists = row.track.artists.filter(Boolean).join(", ");
  return (
    <li>
      <strong>{row.track.name}</strong>
      {artists && " by " + artists} ·{" "}
      {from === null
        ? `Added at #${to}`
        : to === null
          ? `Removed from #${from}`
          : `#${from} → #${to}`}
    </li>
  );
}

function Summary({ r }: { r: ReviewedAction }) {
  const changes = useMemo(
    () => (r.kind === "commit" ? describeEdits(r.baseline, r.desired) : null),
    [r],
  );
  const [all, setAll] = useState(false);
  if (r.kind === "privacy")
    return (
      <p>
        {r.target.name} · {r.context.current.public ? "Public" : "Private"} →{" "}
        {r.public ? "Public" : "Private"}. Only playlist visibility will change.
      </p>
    );
  if (r.kind === "snapshot_restore")
    return (
      <>
        <p>
          Restore snapshot {r.snapshotId} to {r.target.name}. This changes
          Spotify when you confirm.
        </p>
        <p>
          {r.context.current.track_count} → {r.desired.length} tracks ·{" "}
          {r.summary.added_count} added · {r.summary.removed_count} removed
          {r.summary.order_changed && " · Order changes"}
        </p>
        <Orders
          before={remap(r.baseline, r.context.current.track_uris)}
          after={r.desired}
          labels={["Current at review", "Reviewed desired order"]}
        />
      </>
    );
  if (!changes) return null;
  const { added, removed, reordered, kind } = changes;
  const edits = [...added, ...removed, ...reordered];
  return (
    <>
      <p>
        <strong>{r.target.name}</strong> · {r.baseline.length} →{" "}
        {r.desired.length} tracks
      </p>
      {!r.desired.length && !!removed.length && (
        <strong>
          Saving removes all {removed.length} tracks from this playlist.
        </strong>
      )}
      {!edits.length ? (
        <p>Playlist order unchanged.</p>
      ) : (
        <>
          <p>
            {[
              added.length && `${added.length} added`,
              removed.length && `${removed.length} removed`,
              kind === "move"
                ? "1 song moved"
                : kind === "swap"
                  ? "2 songs swapped"
                  : reordered.length &&
                    `${reordered.length} tracks changed relative order`,
            ]
              .filter(Boolean)
              .join(" · ")}
          </p>
          <ul className="sh-workshop-edits">
            {edits.slice(0, 3).map((edit) => (
              <Edit key={edit.row.key} edit={edit} />
            ))}
          </ul>
          {edits.length > 3 && (
            <details
              className="sh-workshop-details"
              onToggle={(e) => setAll(e.currentTarget.open)}
            >
              <summary>View all {edits.length} edits</summary>
              {all && (
                <ol>
                  {edits.map((edit) => (
                    <Edit key={edit.row.key} edit={edit} />
                  ))}
                </ol>
              )}
            </details>
          )}
        </>
      )}
      {"error" in r.preflight ? (
        <p role="alert">{r.preflight.message}</p>
      ) : r.preflight.mode === "replace" ? (
        <p role="status">
          Saving will replace every entry in this playlist. Spotify assigns new
          added dates to all {r.desired.length} entries, including songs kept in
          the draft. The dates below are from before this save.
        </p>
      ) : r.preflight.mode === "move" ? (
        <p role="status">Move tracks in place to keep their Spotify add dates. If the moves cannot be verified, the save will stop.</p>
      ) : null}
      <Orders before={r.baseline} after={r.desired} />
    </>
  );
}

function canReviewPartialHold(receipt: Receipt | null, playlistId: string) {
  return (
    receipt?.result?.target_status === "partial" &&
    receipt.operation?.state === "needs_attention" &&
    receipt.operation.targets.includes(playlistId) &&
    !receipt.operation.recovery.available &&
    !receipt.operation.recovery.resolved_operation_id &&
    !receipt.operation.recovery.restoration_operation_id &&
    receiptNeedsAttention(receipt)
  );
}

function Comparison({ controller: c }: { controller: WorkshopController }) {
  const s = useWorkshop(c),
    now = useClock(s.retryUntil),
    started = useRef(false),
    previous = useRef(s.observation?.id),
    { confirm } = useConfirm(),
    [error, setError] = useState("");
  useEffect(() => {
    if (started.current) return;
    started.current = true;
    void c.checkCurrent();
  }, [c]);
  const current = s.observation?.id !== previous.current ? s.observation : null;
  const firstDifferentUri =
    current?.track_uris.findIndex((uri, i) => s.working[i]?.uri !== uri) ?? -1;
  const matches =
    firstDifferentUri === -1 && current?.track_uris.length === s.working.length;
  const index =
    firstDifferentUri < 0 ? (current?.track_uris.length ?? 0) : firstDifferentUri;
  const currentRows =
    current?.tracks.map((track, i) => ({
      key: String(i),
      uri: track.uri,
      track,
    })) ?? [];
  // Separate changes seen on Spotify from the user's local edits. The first
  // draft mismatch alone can hide a later edit in the remote playlist.
  const remoteChanges: number[] = [];
  if (current) {
    for (let i = 0; i < Math.max(current.tracks.length, s.baseline.length); i++) {
      const entry = current.tracks[i], original = s.baseline[i];
      if (entry?.uri !== original?.uri ||
          (entry?.added_at ?? null) !== (original?.track.added_at ?? null))
        remoteChanges.push(i + 1);
    }
  }
  const reload = c.permission("history");
  return (
    <section className="sh-workshop-panel-stack">
      <p>
        Check the latest track order without saving. A match cannot confirm a
        pending save or its history.
      </p>
      {s.checking && <p role="status">Reading Spotify…</p>}
      {!current && !s.checking && (
        <p role="status">
          {now < s.retryUntil
            ? `Try again in ${Math.ceil((s.retryUntil - now) / 1000)}s.`
            : s.notice || "Check Spotify again to see the latest order."}
        </p>
      )}
      {current && (
        <>
          <strong>Spotify since you started</strong>
          {remoteChanges.length ? (
            <p role="status">
              {remoteChanges.length} {remoteChanges.length === 1 ? "position differs" : "positions differ"} from the original playlist.
              {" "}{remoteChanges.slice(0, 5).map(n => "#" + n).join(", ")}{remoteChanges.length > 5 ? "…" : ""}
              {" "}Check the changes before saving.
            </p>
          ) : (
            <p>No differences in song order or added dates since this draft started.</p>
          )}
          <strong>
            {matches
              ? "Current order matches this draft."
              : "Current order differs from this draft."}
          </strong>
          {matches && !sameObservedRows(current.tracks, s.working) && (
            <p>Added dates differ between Spotify and this draft.</p>
          )}
          {matches &&
            (hasIndistinguishableCopies(s.working) ||
              hasIndistinguishableCopies(currentRows)) && (
              <p>Spotify cannot distinguish identical copies.</p>
            )}
          <p>
            Current Spotify · {current.tracks.length} tracks
            <br />
            Local draft · {s.working.length} tracks
          </p>
          {!matches && (
            <p>
              First difference at #{index + 1}
              <br />
              Current Spotify · {current.tracks[index]?.name ?? "No track"}{" "}
              {current.tracks[index]?.added_at}
              <br />
              Local draft · {s.working[index]?.track.name ?? "No track"}{" "}
              {s.working[index]?.track.added_at}
            </p>
          )}
          <p className="sh-caption">Checked {current.loaded_at}</p>
          <Orders
            before={currentRows}
            after={s.working}
            labels={["Current Spotify", "Local draft"]}
          />
        </>
      )}
      <Button
        variant="secondary"
        busy={s.checking}
        disabled={now < s.retryUntil}
        onClick={() => {
          setError("");
          void c.checkCurrent();
        }}
      >
        Check current Spotify
      </Button>
      {current && (
        <>
          {!reload.allowed && (
            <p>
              {canReviewPartialHold(s.receipt, c.playlistId)
                ? "This playlist is on hold after the partial save. Review the hold in Save result before reloading."
                : reload.reason}
            </p>
          )}
          <Button
            variant="secondary"
            disabled={!reload.allowed || !!error}
            onClick={async () => {
              if (
                !(await confirm({
                  title: "Reload from Spotify?",
                  message:
                    "Discard unsaved edits and staged source changes and load the Spotify order shown here? This only changes your local draft.",
                  confirmLabel: "Discard edits and reload",
                  danger: true,
                }))
              )
                return;
              const latest = c.getSnapshot();
              if (
                latest.observation?.id !== current.id ||
                s.revision !== latest.revision ||
                s.sourceRevision !== latest.sourceRevision ||
                !c.adoptCurrent(current.id)
              )
                setError(
                  "The draft or comparison changed. Check Spotify again before reloading.",
                );
            }}
          >
            Reload from Spotify
          </Button>
        </>
      )}
      {error && <p role="alert">{error}</p>}
    </section>
  );
}

function outcome(r: Receipt) {
  if (r.restoredBy)
    return "An earlier order was restored. Check Spotify before editing.";
  if (r.holdAcknowledged)
    return "Playlist hold released. Check Spotify before editing.";
  if (r.status === "submitting") return "Saving…";
  if (r.status === "accepted") return "Save in progress";
  if (r.status === "unknown")
    return "We couldn’t confirm whether saving started.";
  if (r.status === "refused")
    return "Request refused. Your draft is still here.";
  if (
    r.result?.target_status === "not_written" ||
    refusedBeforePlaylistWrite(r.operation)
  )
    return "No playlist change was made. Check Spotify before trying again.";
  if (r.result?.target_status === "partial")
    return "Only part of the playlist was saved. Check Spotify before taking another action.";
  if (receiptNeedsAttention(r)) {
    const history = r.result?.facts.bookkeeping;
    if (
      r.result?.target_status === "saved" &&
      record(history) &&
      history.history === "failed"
    )
      return "Spotify saved the playlist, but history could not be confirmed.";
    return "The outcome needs attention. Check Spotify and inspect the operation before trying again.";
  }
  return r.review.kind === "privacy"
    ? "Visibility updated"
    : r.review.kind === "snapshot_restore"
      ? "Snapshot restored"
      : "Saved to Spotify";
}

export function ReviewPanel({
  controller: c,
  intent,
  taskId,
  openCompare,
  openResults,
  review,
  retryLabel,
  openTool,
}: {
  controller: WorkshopController;
  intent: ReviewIntent;
  taskId: string;
  openCompare: (trigger: HTMLElement) => void;
  openResults: () => void;
  review: () => Promise<void>;
  retryLabel: string;
  openTool: WorkshopToolContext["openTool"];
}) {
  const s = useWorkshop(c),
    tasks = useTasks(),
    transitioned = useRef(false),
    { confirm } = useConfirm(),
    [error, setError] = useState("");
  const now = useClock(Math.max(s.retryUntil, s.receipt?.retryUntil ?? 0));
  const r =
    intent.mode === "review" && intent.reviewId === s.review?.id
      ? s.review
      : null;
  const relevant =
    "reviewId" in intent && s.receipt?.review.id === intent.reviewId
      ? s.receipt
      : null;
  useEffect(() => {
    if (
      intent.mode === "review" &&
      relevant &&
      !transitioned.current &&
      tasks.stack.at(-1)?.id === taskId
    ) {
      transitioned.current = true;
      openResults();
    }
  }, [relevant, intent, taskId, tasks.stack, openResults]);
  if (!c.accessConfirmed()) return null;
  const valid = r && c.reviewIsCurrent();
  const staleResult =
    intent.mode === "result" &&
    intent.reviewId !== (s.receipt?.review.id ?? null);
  const destination =
    relevant?.review.kind === "commit" &&
    relevant.status === "settled" &&
    relevant.operation?.state === "succeeded" &&
    (relevant.result?.target_status === "saved" ||
      relevant.result?.target_status === "already_applied") &&
    !relevant.restoredBy &&
    !relevant.holdAcknowledged &&
    !c.hasRetainedWork()
      ? intent.destination
      : undefined;
  return (
    <ActorTask actor={c.actor}>
      <div className="sh-workshop-panel-stack">
        {intent.mode === "compare" ? (
          <Comparison controller={c} />
        ) : staleResult ? (
          <Button onClick={openResults}>View latest result</Button>
        ) : intent.mode === "error" ||
          (intent.mode === "review" && !relevant && !valid) ? (
          <>
            <p role="alert">
              {intent.mode === "error"
                ? intent.message
                : "The draft or configuration changed. This review cannot be sent."}
            </p>
            <Button
              disabled={s.reviewing || now < s.retryUntil}
              onClick={() => void review()}
            >
              {retryLabel}
            </Button>
          </>
        ) : (
          <>
            {r && !relevant && (
              <>
                <h3>
                  {r.kind === "privacy"
                    ? "Review visibility"
                    : r.kind === "snapshot_restore"
                      ? "Review snapshot restore"
                      : "Reviewed order"}
                </h3>
                <Summary r={r} />
                {r.kind === "snapshot_restore" && c.hasDraft() && (
                  <p role="status">Restoring replaces your unsaved draft and staged Inbox or Archive changes. Closing this review keeps them.</p>
                )}
                {r.kind === "commit" && r.sourceReview.tasks.length > 0 && (
                  <section aria-labelledby="workshop-source-review-heading">
                    <h3 id="workshop-source-review-heading">
                      Source changes after target save
                    </h3>
                    <p>
                      Saving authorizes these exact source changes after this
                      target order is verified. A failed or uncertain step
                      remains available for review.
                    </p>
                    <ol>
                      {r.sourceReview.tasks.map((task) => {
                        const removed =
                          task.kind === "archive_append"
                            ? []
                            : task.body.source_review?.track_uris ?? [];
                        const inbox = task.kind === "raid_promotion"
                          ? r.staging.find(
                              (entry) =>
                                entry.kind === "raid_promotion" &&
                                entry.pending_rows.length === task.body.track_ids.length &&
                                entry.pending_rows.every((row, i) => row.id === task.body.track_ids[i]),
                            )
                          : undefined;
                        return (
                          <li key={task.id}>
                            <strong>{task.label}</strong>
                            {inbox?.kind === "raid_promotion" ? (
                              <>
                                <p>{describePendingDraft(inbox.pending_rows, r.desired)}</p>
                                <p>
                                  {task.selectedCount === 1
                                    ? "This find stays"
                                    : `All ${task.selectedCount} stay`}{" "}
                                  pending until {removed.length
                                    ? "the save and collection cleanup both succeed."
                                    : "the save succeeds."}
                                  {!task.source && " No linked collection."}
                                </p>
                              </>
                            ) : (
                              <p>
                                {task.selectedCount} selected{" "}
                                {task.selectedCount === 1 ? "track" : "tracks"} ·{" "}
                                {task.source?.name ?? "Pending inbox only"}
                              </p>
                            )}
                            {task.kind !== "archive_append" && task.source && (
                              <p>
                                {removed.length
                                  ? `${removed.length} ${removed.length === 1 ? "track" : "tracks"} will be removed from ${task.source.name}.`
                                  : `No tracks will be removed from ${task.source.name}.`}
                              </p>
                            )}
                            {task.dependsOn.length > 0 && (
                              <p>
                                After{" "}
                                {task.dependsOn
                                  .map(
                                    (id) =>
                                      r.sourceReview.tasks.find(
                                        (t) => t.id === id,
                                      )!.label,
                                  )
                                  .join(", ")}
                              </p>
                            )}
                            {removed.length > 0 && (
                              <details className="sh-workshop-details">
                                <summary>Tracks leaving this source</summary>
                                <ul>
                                  {removed.map((uri) => {
                                    const track = r.desired.find((row) => row.uri === uri)?.track;
                                    return (
                                      <li key={uri}>
                                        {track && track.name !== "Saved track" ? track.name : uri}
                                        {track?.artists.filter(Boolean).length
                                          ? ` · ${track.artists.filter(Boolean).join(", ")}`
                                          : ""}
                                      </li>
                                    );
                                  })}
                                </ul>
                              </details>
                            )}
                          </li>
                        );
                      })}
                    </ol>
                  </section>
                )}

                {r.kind === "commit" && (
                  <p>Spotify changes only when you save.</p>
                )}
                <Button
                  disabled={
                    !c.permission(r.kind === "privacy" ? "metadata" : "save")
                      .allowed || s.reviewing ||
                    (r.kind === "commit" && "error" in r.preflight)
                  }
                  onClick={async () => {
                    try {
                      if (r.kind === "snapshot_restore" && c.hasDraft() && !(await confirm({
                        title: "Replace your unsaved draft?",
                        message: "A successful restore replaces the playlist on Spotify and discards this draft and its staged changes.",
                        confirmLabel: "Restore and replace draft",
                        danger: true,
                      }))) return;
                      await c.submitReviewed(r.id);
                    } catch (e) {
                      setError(
                        e instanceof Error
                          ? e.message
                          : "This request could not be submitted.",
                      );
                    }
                  }}
                >
                  {r.kind === "privacy"
                    ? "Change visibility"
                    : r.kind === "snapshot_restore"
                      ? "Restore snapshot now"
                      : "Save to Spotify"}
                </Button>
              </>
            )}
            {relevant && (
              <section
                aria-label="Retained operation"
                onClickCapture={(e) => {
                  // The second click on Save can land on a newly mounted recovery action.
                  if (e.detail > 1) {
                    e.preventDefault();
                    e.stopPropagation();
                  }
                }}
              >
                <h3>{relevant.review.target.name}</h3>
                <strong>{outcome(relevant)}</strong>
                <p role="status">{relevant.message}</p>
                {destination && (
                  <Link
                    className="sh-button-secondary"
                    to={`/workshop/${encodeURIComponent(destination.id)}`}
                  >
                    Continue to {destination.name}
                  </Link>
                )}
                <details className="sh-workshop-details">
                  <summary>Operation details</summary>
                  <dl>
                    <div>
                      <dt>Request status</dt>
                      <dd>{relevant.status}</dd>
                    </div>
                    {relevant.operationId && (
                      <div>
                        <dt>Operation</dt>
                        <dd>
                          {relevant.operationId} ·{" "}
                          {relevant.operation?.state.replaceAll("_", " ") ??
                            "Status unavailable"}
                        </dd>
                      </div>
                    )}
                    {relevant.busyId && (
                      <div>
                        <dt>Blocking operation</dt>
                        <dd>{relevant.busyId}</dd>
                      </div>
                    )}
                    {relevant.result && (
                      <>
                        <div>
                          <dt>Target</dt>
                          <dd>
                            {relevant.result.target_status.replaceAll("_", " ")}
                          </dd>
                        </div>
                        <div>
                          <dt>Confirmed batches</dt>
                          <dd>
                            {relevant.result.confirmed_batches} /{" "}
                            {relevant.result.total_batches}
                          </dd>
                        </div>
                      </>
                    )}
                  </dl>
                </details>
                {relevant.review.kind !== "privacy" && (
                  <Orders
                    title="Reviewed request orders"
                    before={relevant.review.baseline}
                    after={relevant.review.desired}
                  />
                )}
                <Button
                  variant="secondary"
                  onClick={(event) => openCompare(event.currentTarget)}
                >
                  Check current Spotify
                </Button>
                {canReviewPartialHold(relevant, c.playlistId) && (
                  <>
                    <p>
                      This playlist is on hold after the partial save. Review
                      the current playlist before deciding whether to release it.
                    </p>
                    <PlaylistHold
                      playlistId={c.playlistId}
                      refreshHolds={c.refreshPlaylistHolds}
                    />
                  </>
                )}
                {now < relevant.retryUntil && (
                  <p>
                    Try again in {Math.ceil((relevant.retryUntil - now) / 1000)}
                    s.
                  </p>
                )}
                {relevant.status === "unknown" && (
                  <>
                    <p>
                      No new target save is safe until this receipt is
                      reconciled. Retrying this exact request checks or reuses
                      its accepted operation. It never selects a fresh action.
                    </p>
                    <Button
                      variant="secondary"
                      disabled={
                        now < relevant.retryUntil ||
                        !c.permission("pause").allowed
                      }
                      onClick={async () => {
                        if (
                          await confirm({
                            title: "Retry this exact request?",
                            message:
                              "Send the identical frozen request with its original key to check or reuse its accepted operation. No new shuffle or draft is selected.",
                            confirmLabel: "Retry exact request",
                          })
                        )
                          void c.retryExactRequest();
                      }}
                    >
                      Retry this exact request
                    </Button>
                  </>
                )}
                {relevant.status === "refused" &&
                  (relevant.review.kind === "commit" ? (
                    <Button
                      variant="secondary"
                      disabled={
                        now < Math.max(s.retryUntil, relevant.retryUntil) ||
                        s.reviewing
                      }
                      onClick={() => void review()}
                    >
                      Review current draft again
                    </Button>
                  ) : (
                    <Button
                      variant="secondary"
                      onClick={(e) =>
                        openTool(
                          relevant.review.kind === "privacy"
                            ? "details"
                            : "snapshots",
                          e.currentTarget,
                          "push",
                        )
                      }
                    >
                      {relevant.review.kind === "privacy"
                        ? "Playlist details"
                        : "Snapshots"}
                    </Button>
                  ))}
                {relevant.operationId && (
                  <Button
                    variant="secondary"
                    onClick={() => c.observeReceipt()}
                  >
                    Refresh operation status
                  </Button>
                )}
                {relevant.operation && (
                  <>
                    <details className="sh-workshop-details">
                      <summary>Operation result details</summary>
                      <pre>
                        {JSON.stringify(relevant.operation.result, null, 2)}
                      </pre>
                    </details>
                    <OperationRestoration
                      operation={relevant.operation}
                      requestKey={relevant.review.key}
                      actor={c.actor}
                    />
                  </>
                )}
              </section>
            )}
            {(s.sourceError ||
              s.retainedSourceWork.some((x) => x.status !== "complete")) && (
              <section aria-labelledby="workshop-retained-sources-heading">
                <h3 id="workshop-retained-sources-heading">
                  Retained source work
                </h3>
                {s.sourceError && <p role="status">{s.sourceError}</p>}
                <ul aria-live="polite" aria-atomic="true">
                  {s.retainedSourceWork
                    .filter((x) => x.status !== "complete")
                    .map((x) => (
                      <li key={x.id}>
                        <span>
                          {x.label} · {x.source?.name ?? "This playlist"} ·{" "}
                          {x.status.replaceAll("_", " ")}
                          {x.operationId ? ` · Operation ${x.operationId}` : ""}
                        </span>
                        {x.kind === "raid_promotion" && (
                          <Button
                            variant="secondary"
                            onClick={(e) =>
                              openTool("sources", e.currentTarget, "push")
                            }
                          >
                            Open Inbox
                          </Button>
                        )}
                        {(x.kind === "archive_restore" ||
                          x.kind === "archive_append") && (
                          <Button
                            variant="secondary"
                            onClick={(e) =>
                              openTool("archive", e.currentTarget, "push")
                            }
                          >
                            Open Archive
                          </Button>
                        )}
                      </li>
                    ))}
                </ul>
                <p>
                  Open the original source tools to inspect or finish this work.
                  Discarding a local draft does not cancel saved or uncertain
                  changes.
                </p>
                {s.sourceHandoff && (
                  <Button
                    variant="secondary"
                    disabled={!c.permission("pause").allowed}
                    onClick={() => c.retrySourceHandoff()}
                  >
                    Finish reviewed source changes
                  </Button>
                )}
              </section>
            )}
            {error && <p role="alert">{error}</p>}
          </>
        )}
      </div>
    </ActorTask>
  );
}
