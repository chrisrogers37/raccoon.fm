import { useEffect, useState } from "react";
import { Button } from "../../../components/ui/controls";
import type { WorkshopController } from "../core/controller";
import { useSources } from "./hooks";

/** A live return has its own confirmation and never adds or saves a draft. */
export function DirectArchiveReturn({ controller: c }: { controller: WorkshopController }) {
  const { t, state } = useSources(c);
  const [chosen, select] = useState<number[]>([]);
  const [saved, setSaved] = useState<Awaited<ReturnType<typeof t.reviewReturn>>>();
  const pair = state.pair.value;
  const tracks = t.visibleArchive();
  const listed = t.archiveVersion();
  const permission = c.permission("review");
  const blocked = c.hasDraft()
    ? "Save or discard your draft before returning tracks directly."
    : !permission.allowed
      ? permission.reason
      : "";
  useEffect(() => {
    select([]);
    setSaved(undefined);
  }, [listed, pair?.archive_playlist_id]);
  if (!pair || state.archive.phase !== "ready" || !tracks.length ||
      tracks.some((track) => !Number.isInteger(track.archive_position))) return null;
  const review = saved && saved.listed === listed ? saved.review : undefined;
  return (
    <details className="sh-sources-stack sh-archive-return">
      <summary>Return tracks now</summary>
      <p>
        Choose tracks in the order to append them to this playlist. Spotify removes
        every matching copy from the archive, including older copies.
      </p>
      {!!blocked && <p>{blocked}</p>}
      {review && saved ? (
        <div className="sh-sources-stack">
          <h4>Review this return</h4>
          <ol>
            {review.positions.map((pos) => (
              <li key={pos}>
                {tracks.find((track) => track.archive_position === pos)?.name} · archive row {pos}
              </li>
            ))}
          </ol>
          <p>
            Append {review.tracksAdded} to this playlist ({review.totalAfter} after).
            Remove {review.removed} from {pair.archive_playlist_name ?? "the archive"} ({review.archiveAfter} left).
          </p>
          {review.removed > review.tracksAdded && (
            <p role="alert">
              This also removes {review.removed - review.tracksAdded} unselected duplicate
              {review.removed - review.tracksAdded === 1 ? "" : "s"} from the archive.
            </p>
          )}
          {review.pins > 0 && <p role="alert">Archive pins affected · {review.pins}</p>}
          <Button
            disabled={!!blocked || state.busy}
            onClick={() => {
              setSaved(undefined);
              select([]);
              void t.returnReviewed(saved);
            }}
          >
            Confirm return now
          </Button>
          <Button variant="secondary" onClick={() => setSaved(undefined)}>
            Edit selection
          </Button>
        </div>
      ) : (
        <fieldset disabled={!!blocked || state.busy} className="sh-sources-stack">
          <legend>Tracks to return</legend>
          {tracks.map((track) => {
            const pos = track.archive_position!;
            const order = chosen.indexOf(pos);
            return (
              <label key={pos}>
                <input
                  type="checkbox"
                  checked={order !== -1}
                  onChange={() => select(order === -1 ? [...chosen, pos] : chosen.filter((n) => n !== pos))}
                />{" "}
                {track.name} · row {pos}{order !== -1 && ` · return #${order + 1}`}
              </label>
            );
          })}
          <Button
            variant="secondary"
            disabled={!chosen.length}
            onClick={async () => setSaved(await t.reviewReturn(chosen))}
          >
            Review return
          </Button>
        </fieldset>
      )}
    </details>
  );
}
