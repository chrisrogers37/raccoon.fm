import { useEffect, useState, type ComponentProps } from "react";
import { record } from "../../api/guards";
import { Button } from "../../components/ui/controls";
import { operationLabel } from "./model";
import { formatNextRun } from "./timingDisplay";

const intervals: Record<string, string> = {
  every_6h: "Every 6 hours",
  every_12h: "Every 12 hours",
  daily: "Every day",
  every_3d: "Every 3 days",
  weekly: "Every week",
};

function clock(timing: Record<string, unknown>) {
  const zone = typeof timing.timezone === "string" ? timing.timezone : "";
  const time = typeof timing.time === "string" ? timing.time : "";
  const weekday = typeof timing.weekday === "string" ? timing.weekday : "";
  const label = timing.kind === "interval"
    ? intervals[String(timing.interval)]
    : timing.kind === "advanced"
      ? String(timing.expression ?? "Advanced schedule")
      : [weekday ? weekday[0]!.toUpperCase() + weekday.slice(1) : "Daily", time].join(" ");
  return [label, zone].filter(Boolean).join(" · ");
}

/** Only a new decision expires. Recovery reuses the original request without a new review. */
export function RunConfirmation({ review, onClick, ...props }: ComponentProps<typeof Button> & {
  review: Record<string, unknown> | null | undefined;
}) {
  const deadline = typeof review?.localDeadline === "number" ? review.localDeadline : null;
  const [expiredAt, setExpiredAt] = useState<number | null>(null);
  const expired = deadline !== null && deadline === expiredAt;
  useEffect(() => {
    if (deadline === null) return;
    const timer = window.setTimeout(() => setExpiredAt(deadline), Math.max(0, deadline - Date.now()));
    return () => window.clearTimeout(timer);
  }, [deadline]);
  return (
    <>
      <span role="status" className={expired ? undefined : "sr-only"}>
        {expired && "This review expired. Open a new review to run this routine."}
      </span>
      <Button
        {...props}
        aria-disabled={expired || props["aria-disabled"]}
        onClick={(event) => {
          // In a suspended tab, the click can arrive before the timeout.
          if (deadline !== null && Date.now() >= deadline) {
            setExpiredAt(deadline);
            return;
          }
          onClick?.(event);
        }}
      />
    </>
  );
}

/** A single saved run, including a graph anchor, leaves the registered timer alone. */
export function RunPreview({ review }: { review: Record<string, unknown> }) {
  const proof = review.run_once;
  // An older server can still supply the original resource review during the rollout.
  if (!record(proof) || !record(proof.timing)) return null;
  const action = record(review.action) ? review.action : {};
  const algorithm = record(action.algorithm) ? action.algorithm.name : null;
  const schedule = record(review.schedule) ? review.schedule : {};
  const steps = Array.isArray(review.steps) ? review.steps.filter((step) => typeof step === "string") : [];
  const positions = Array.isArray(proof.pinned_positions) ? proof.pinned_positions : [];
  const exact = typeof proof.move_count === "number";
  const summary = steps.map((step) => step === "shuffle" && typeof algorithm === "string"
    ? algorithm : operationLabel(step)).join(" → ");
  const next = proof.next_run_at;
  return (
    <section className="sh-run-preview" aria-label="One-time run">
      <strong>{summary || operationLabel(String(schedule.job_type))} · Run once</strong>
      <p>
        {proof.enabled ? "Schedule stays enabled" : "Schedule stays paused"}
        {" · "}{clock(proof.timing)}
      </p>
      {proof.enabled === true && typeof next === "string" && Number.isFinite(Date.parse(next)) && (
        <p>Next scheduled run {formatNextRun(next, typeof proof.timing.timezone === "string"
          ? proof.timing.timezone : undefined)}</p>
      )}
      {proof.graph_role === "anchor" && <p>Only this routine will run. Dependent routines keep their schedule.</p>}
      {proof.order_method === "replace" && typeof proof.date_warning === "string" && (
        <p><strong>Rebuild {String(proof.track_count)} tracks.</strong> {proof.date_warning}</p>
      )}
      {exact && (
        <p>{proof.move_count === 0
          ? "Already in order. Running still checks the playlist and records the result."
          : `${proof.move_count} ${proof.move_count === 1 ? "move" : "moves"} across ${proof.track_count} tracks. A move can include adjacent tracks. raccoon.fm checks the original add dates after the run.`}</p>
      )}
      {Array.isArray(proof.position_mapping) && proof.position_mapping.length > 0 && (
        <details>
          <summary>Proposed order by original position</summary>
          <p>{proof.position_mapping.join(", ")}</p>
        </details>
      )}
      {proof.occurrence_only === true && (
        <p>Undo and snapshots can’t restore the original add dates of identical copies.</p>
      )}
      {positions.length > 0 && <p>Keep pinned {positions.length === 1 ? "position" : "positions"} {positions.join(", ")}.</p>}
      {typeof proof.expires_at === "string" && Number.isFinite(Date.parse(proof.expires_at)) && (
        <small>Review expires {formatNextRun(proof.expires_at)}.</small>
      )}
    </section>
  );
}
