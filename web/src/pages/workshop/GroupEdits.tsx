import { useLayoutEffect, useRef, useState } from "react";
import { Button } from "../../components/ui/controls";
import { useAnnouncer } from "../../a11y/Announcer";
import type { WorkshopController } from "./core/controller";
import { artistLine } from "./core/occurrences";
import type { GroupRemovalChoice, RemovalAnswer } from "./core/source-types";
import { getToolsController } from "./tools/controller";

type Review = {
  rows: { key: string; text: string }[];
  playlist: string;
} & (
  | { kind: "remove"; choice: GroupRemovalChoice; resolve: (answer: RemovalAnswer) => void; empty: boolean }
  | { kind: "lock"; confirm: () => Promise<void> }
);

export function GroupEdits({ controller: c, copies, focusRow, inspected }: {
  controller: WorkshopController;
  focusRow: (key: string | null) => void;
} & (
  | { copies: readonly string[]; inspected?: never }
  | { inspected: { key: string; positions: number[]; index: number }; copies?: never }
)) {
  const [review, setReview] = useState<Review | null>(null);
  const [error, setError] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const pending = useRef<AbortController | null>(null);
  const announce = useAnnouncer();
  const count = inspected ? 1 : c.getSnapshot().selection?.keys.length ?? 0;
  const disabled = !count || !c.canSelectTracks();

  useLayoutEffect(() => () => { pending.current?.abort(); }, [c]);
  useLayoutEffect(() => {
    if (!review) return;
    dialog.current?.showModal();
    dialog.current?.querySelector("button")?.focus();
    return () => { if (review.kind === "remove") review.resolve(null); };
  }, [review]);

  function fail(e: unknown) {
    setError(e instanceof Error ? e.message : "Review the selection again.");
  }
  async function open(kind: Review["kind"]) {
    const view = c.getSnapshot(), keys = new Set(inspected ? [inspected.key] : view.selection?.keys);
    if (!keys.size || pending.current) return;
    setError("");
    const request = new AbortController();
    pending.current = request;
    try {
      const lock = kind === "lock" ? getToolsController(c).reviewLocks() : null;
      const rows: Review["rows"] = [];
      const first = view.working.findIndex(row => keys.has(row.key));
      const kept = inspected?.positions.filter((_, index) => index !== inspected.index);
      const survivor = kept?.[0] && view.working[kept[0] - 1];
      if (inspected && (inspected.positions[inspected.index] !== first + 1 || !survivor))
        throw Error("The draft changed. Check these copies again.");
      view.working.forEach((row, i) => {
        if (!keys.has(row.key)) return;
        const position = lock ? lock.positionFor(row.key) : i;
        const saved = position === i ? "" : ` (draft #${i + 1})`;
        const copy = inspected ? `copy ${inspected.index + 1} of ${inspected.positions.length}` : copies[i];
        rows.push({ key: row.key, text: `#${position + 1}${saved} · ${row.track.name} ${copy} · ${artistLine(row.track)}` });
      });
      const playlist = view.context!.playlist.name;
      if (lock) {
        setReview({ kind: "lock", rows, playlist, confirm: lock.confirm });
        return;
      }
      const removed = await c.removeSelection(choice => new Promise(resolve => {
        setReview({ kind: "remove", rows, playlist, choice, resolve, empty: rows.length === view.working.length });
      }), request.signal, inspected?.key);
      if (removed) {
        const after = c.getSnapshot();
        focusRow(survivor ? survivor.key : (after.working[first] ?? after.working.at(-1))?.key ?? null);
        announce(`Removed ${rows.length} from the draft. ${after.working.length} remaining.`, `remove-${after.revision}`);
      }
    } catch (e) {
      if (!request.signal.aborted) fail(e);
    } finally {
      pending.current = null;
    }
  }
  function close(answer: RemovalAnswer = null) {
    dialog.current?.close();
    setReview(null);
    if (review?.kind === "remove") review.resolve(answer);
  }
  const choice = review?.kind === "remove" ? review.choice : null;
  const archived = new Set(choice?.archiveKeys);
  return (
    <>
      <Button variant={inspected ? "primary" : "secondary"} disabled={disabled} onClick={() => void open("remove")}>
        {inspected ? "Preview removal" : "Remove…"}
      </Button>
      {!inspected && <Button variant="secondary" disabled={disabled} onClick={() => void open("lock")}>Lock…</Button>}
      {error && <span role="alert">{error}</span>}
      <dialog ref={dialog} className="sh-task-panel sh-panel-modal sh-confirm-dialog sh-archive-removal"
        aria-labelledby="group-title" aria-describedby="group-effects"
        onKeyDown={e => e.stopPropagation()} onCancel={e => { e.preventDefault(); close(); }}>
        {review && <>
          <div className="sh-panel-header">
            <h2 id="group-title">{choice ? "Remove" : "Lock"} {review.rows.length} {review.rows.length === 1 ? "track" : "tracks"}?</h2>
          </div>
          <div className="sh-panel-body" id="group-effects" tabIndex={0}>
            <strong>{review.playlist}</strong>
            {choice ? <>
              <p>Remove the listed tracks from this draft. Spotify changes only after review and save.</p>
              {inspected && <p>
                Keep {inspected.positions.length - 1} other {inspected.positions.length === 2 ? "copy" : "copies"}.
                {" "}Return to the copy now at #{inspected.positions[inspected.index === 0 ? 1 : 0]}.
                {" "}Other selections stay untouched.
              </p>}
              {choice.resetDates !== undefined && <p className="sh-removal-impact">
                Saving will replace the playlist and reset added dates for all {choice.resetDates} remaining tracks.
              </p>}
              {review.kind === "remove" && review.empty && <p>Saving will empty this playlist.</p>}
              {archived.size > 0 && <p>{choice.automatic ? "Add" : "You can also add"} {archived.size} to <strong>{choice.archiveName}</strong> on save.</p>}
              {!!choice.released.length && <p>Release staged Inbox links for finds #{choice.released.join(", #")}. This does not dismiss them.</p>}
              {!!choice.noLongerAdded.length && <p>
                Other copies remain. Inbox {choice.noLongerAdded.length === 1 ? "find" : "finds"} #{choice.noLongerAdded.join(", #")} will stay staged but no longer count as additions.
              </p>}
              {!!choice.canceledReturns && <p>Cancel {choice.canceledReturns} staged Archive returns.</p>}
            </> : <p>Lock all listed saved positions for 30 days in raccoon.fm now. This clears draft Undo and Redo. Your draft order and Spotify stay unchanged.</p>}
            <ul className="sh-selected-list">
              {review.rows.map(row => <li key={row.key}>{row.text}{archived.has(row.key) && <strong> · Archive</strong>}</li>)}
            </ul>
          </div>
          <div className="sh-panel-footer">
            <Button variant="secondary" onClick={() => close()}>Cancel</Button>
            {review.kind === "lock" ? (
              <Button onClick={() => {
                close();
                void review.confirm().then(() => announce("Track lock request completed. Check Track locks for details.", "group-lock")).catch(fail);
              }}>Lock for 30 days now</Button>
            ) : <>
              {(!archived.size || !review.choice.automatic) &&
                <Button variant="secondary" onClick={() => close("remove")}>Remove from draft</Button>}
              {!!archived.size && <Button variant="danger" onClick={() => close("archive")}>Remove and archive</Button>}
            </>}
          </div>
        </>}
      </dialog>
    </>
  );
}
