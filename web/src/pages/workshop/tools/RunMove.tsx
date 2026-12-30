import { useLayoutEffect, useRef, useState } from "react";
import { Button } from "../../../components/ui/controls";
import type { WorkshopController } from "../core/controller";

export function RunMove({ controller, rowKey, position, destination, onApplied }: {
  controller: WorkshopController;
  rowKey: string;
  position: number;
  destination: number | null;
  onApplied: () => void;
}) {
  const [candidate, setCandidate] = useState<ReturnType<WorkshopController["previewMove"]> | null>(null);
  const proposal = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    if (!proposal.current) return;
    proposal.current.focus({ preventScroll: true });
    proposal.current.scrollIntoView({ block: "nearest", behavior: "instant" });
  }, [candidate]);
  if (destination === null) return <p>There’s no clear break with a different artist beside this run.</p>;
  const stale = "The draft changed. Preview the move again.";
  const error = candidate && ("error" in candidate ? candidate.error
    : !controller.isMoveCurrent(candidate) ? stale : null);
  if (!candidate || "error" in candidate || error) return <>
    <Button ref={trigger} onClick={() => setCandidate(controller.previewMove(destination, rowKey))}>Preview move</Button>
    {error && <p role="alert">{error}</p>}
  </>;
  return (
    <div className="sh-overview-proposal" ref={proposal} tabIndex={-1} role="group" aria-label="Move preview">
      <div role="status">
        <strong>Move {candidate.moved[0]!.track.name} from #{position} to #{candidate.start}</strong>
        <p>
          {candidate.before ? `After ${candidate.before.track.name}` : "Start of draft"}
          {" · "}
          {candidate.after ? `Before ${candidate.after.track.name}` : "End of draft"}
        </p>
        <p>Other tracks keep their order. Nothing changes on Spotify until you review and save.</p>
        {"mode" in candidate.preflight && candidate.preflight.mode === "replace" &&
          <p>Saving will replace the playlist and reset added dates for all {candidate.rows.length} tracks.</p>}
      </div>
      <Button onClick={() => {
        if (controller.moveSelection(candidate)) onApplied();
        else setCandidate({ error: stale });
      }}>Apply to draft</Button>
      <Button variant="secondary" onClick={() => {
        setCandidate(null);
        requestAnimationFrame(() => trigger.current?.focus());
      }}>Cancel</Button>
    </div>
  );
}
