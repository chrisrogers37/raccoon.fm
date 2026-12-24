import { useId, useLayoutEffect, useRef, useState } from "react";
import { useTasks } from "../../../components/tasks/TaskPanel";
import { Button } from "../../../components/ui/controls";
import type { Occurrence } from "../core/types";
import type { WorkshopToolContext } from "../workspace";
import type { SourcesController } from "./controller";
import { SourceActor, SourceFeedback } from "./hooks";
import type {
  DismissalReview,
  PendingIdentity,
  PendingTrack,
  SelectionReview,
} from "./types";
import { useWorkshop } from "../workspace";

export function PendingFindChoices({
  pending,
  checked,
  disabled,
  onToggle,
}: {
  pending: readonly PendingTrack[];
  checked: readonly PendingIdentity[];
  disabled: boolean;
  onToggle: (id: number) => void;
}) {
  const rowLabel = useId();
  const checkedById = new Map(checked.map((row) => [row.id, row.track_uri]));
  return (
    <>
      <p role="status">{checked.length} selected</p>
      <ul
        className="sh-sources-list sh-selected-list"
        role="list"
        aria-label="Pending tracks"
      >
        {pending.map((track, index) => {
          const rowId = `${rowLabel}-${index}`;
          return (
            <li key={track.id} data-pending-id={track.id}>
              <label className="sh-check sh-selected-find">
                <input
                  type="checkbox"
                  disabled={disabled}
                  checked={checkedById.get(track.id) === track.track_uri}
                  aria-labelledby={`${rowId}-name ${rowId}-artist`}
                  aria-describedby={`${rowId}-source`}
                  onChange={() => onToggle(track.id)}
                />
                <span>
                  <strong id={`${rowId}-name`}>{track.track_name}</strong>
                  <span id={`${rowId}-artist`}>
                    {track.track_artists?.trim() || "Artist unavailable"}
                  </span>
                  <span id={`${rowId}-source`} className="sh-sources-muted">
                    From {track.source_name?.trim() || "Unknown source"} ·
                    Pending #{track.id}
                  </span>
                </span>
              </label>
            </li>
          );
        })}
      </ul>
    </>
  );
}

export function dismissalConfirmation({ rows, destination, collection }: DismissalReview) {
  const one = rows.length === 1,
    finds = one ? "1 find" : `${rows.length} finds`;
  return {
    title: `Dismiss ${finds}?`,
    message: [
      `Destination: ${destination.name}. ${one ? "This find leaves" : "These finds leave"} the Inbox now. This does not wait for Save. This cannot be undone, and ${one ? "this song" : "these songs"} will not be collected for this playlist again.`,
      collection
        ? `Workshop then removes ${one ? "it" : "them"} from the linked collection, ${collection}. If that fails, ${one ? "the find stays" : "the finds stay"} dismissed.`
        : "No collection is linked, so only the Inbox changes.",
      "Finds you did not select and finds already in the draft stay as they are. Your draft does not change.",
    ].join("\n\n"),
    details: (
      <ul
        className="sh-sources-list sh-selected-list sh-dismiss-finds"
        role="list"
        aria-label="Finds to dismiss"
        tabIndex={0}
      >
        {rows.map((row) => (
          <li key={row.id}>
            <strong>{row.track_name}</strong>
            <p>{row.track_artists?.trim() || "Artist unavailable"}</p>
            <p className="sh-sources-muted">
              From {row.source_name?.trim() || "Unknown source"} · Pending #
              {row.id}
            </p>
          </li>
        ))}
      </ul>
    ),
    confirmLabel: `Dismiss ${finds}`,
    danger: true,
  };
}

export function useSelectedFindsReview(
  c: WorkshopToolContext["controller"],
  t: SourcesController,
) {
  const tasks = useTasks();
  return async (trigger: HTMLElement, fallback: HTMLElement | null) => {
    const review = t.reviewSelection();
    if (!review) return;
    const draft = c.getSnapshot().working;
    const lifetime = {
      open: true,
      cancel() {
        if (!lifetime.open) return;
        lifetime.open = false;
        t.cancelSelectionReview(review);
      },
    };
    const opened = await tasks.openTask(
      {
        id: `${c.identityKey}:review-selected-finds`,
        title: "Review selected finds",
        content: (
          <SourceActor controller={c}>
            <SelectedFinds
              controller={c}
              sources={t}
              review={review}
              tail={draft.slice(-2)}
              draftLength={draft.length}
              lifetime={lifetime}
            />
          </SourceActor>
        ),
        trigger,
        fallback,
        beforeClose(reason) {
          if (reason === "suspend") return false;
          lifetime.cancel();
          return true;
        },
      },
      "push",
    );
    if (!opened) lifetime.cancel();
  };
}

function SelectedFinds({
  controller: c,
  sources: t,
  review,
  tail,
  draftLength,
  lifetime,
}: Pick<WorkshopToolContext, "controller"> & {
  sources: SourcesController;
  review: SelectionReview;
  tail: readonly Occurrence[];
  draftLength: number;
  lifetime: { open: boolean; cancel: () => void };
}) {
  const { narrow, closeTask } = useTasks();
  const workshop = useWorkshop(c);
  const [busy, setBusy] = useState(false);
  const confirming = useRef(false);
  useLayoutEffect(
    () => () => {
      if (confirming.current) lifetime.cancel();
    },
    [lifetime],
  );

  const apply = async () => {
    if (confirming.current || !lifetime.open) return;
    confirming.current = true;
    setBusy(true);
    try {
      await t.confirmSelection(review);
      if (lifetime.open) await closeTask();
    } finally {
      confirming.current = false;
      if (lifetime.open) setBusy(false);
    }
  };

  if (workshop.phase !== "ready" || !c.accessConfirmed())
    return <p>Confirm playlist access to review these finds.</p>;
  const newIds = new Set(review.additions.map((row) => row.id));
  const first = review.additions[0];
  const count = review.rows.length;

  return (
    <div className="sh-sources-stack sh-selected-finds">
      <SourceFeedback controller={c} />
      <dl className="sh-sources-facts">
        <div>
          <dt>Destination</dt>
          <dd>{review.destination.name}</dd>
        </div>
        <div>
          <dt>Collection cleanup after save</dt>
          <dd>{review.collection?.name ?? "No linked collection"}</dd>
        </div>
        <div>
          <dt>Selected finds</dt>
          <dd>{count}</dd>
        </div>
        <div>
          <dt>New tracks</dt>
          <dd>{newIds.size}</dd>
        </div>
        <div>
          <dt>Already here</dt>
          <dd>{count - newIds.size}</dd>
        </div>
      </dl>
      <p>This stages the whole group locally until Review &amp; save.</p>
      {narrow && (
        <section className="sh-selected-join" aria-label="End of draft">
          <h3>End of draft</h3>
          {!tail.length && <p>The draft is empty.</p>}
          <ol start={draftLength - tail.length + 1}>
            {tail.map((row) => (
              <li key={row.key}>
                <strong>{row.track.name}</strong>
                <p>
                  {row.track.artists.filter(Boolean).join(", ") ||
                    "Artist unavailable"}
                </p>
              </li>
            ))}
            {first && (
              <li className="sh-selected-join-new">
                <strong>{first.track_name}</strong>
                <p>
                  {first.track_artists?.trim() || "Artist unavailable"} · First
                  new track
                </p>
              </li>
            )}
          </ol>
          {!first && <p>No tracks will be appended.</p>}
        </section>
      )}
      <ul
        className="sh-sources-list sh-selected-list"
        role="list"
        aria-label="Checked tracks"
      >
        {review.rows.map((row) => (
          <li key={row.id}>
            <h4>{row.track_name}</h4>
            <p>{row.track_artists?.trim() || "Artist unavailable"}</p>
            <p className="sh-sources-muted">
              From {row.source_name?.trim() || "Unknown source"} · Pending #
              {row.id} · {newIds.has(row.id) ? "New track" : "Already here"}
            </p>
          </li>
        ))}
      </ul>
      <div className="sh-sources-actions">
        <Button
          busy={busy}
          aria-disabled={!lifetime.open}
          onClick={() => void apply()}
        >
          {newIds.size
            ? `Stage ${count} ${count === 1 ? "find" : "finds"}`
            : `Stage ${count} with no new tracks`}
        </Button>
        <Button variant="secondary" onClick={() => void closeTask()}>
          Cancel
        </Button>
      </div>
    </div>
  );
}
