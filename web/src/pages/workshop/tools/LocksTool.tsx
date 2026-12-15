import { useRef } from "react";
import { Button } from "../../../components/ui/controls";
import type { WorkshopToolContext } from "../workspace";
import type { Occurrence } from "../core/types";
import { ToolFeedback, useRetry, useTools } from "./hooks";
import {
  lockAction,
  lockLabel,
  pinCompleteDatesRequiredMessage,
  pinSnapshotRequiredMessage,
  pinTierChangeNeedsCompleteDates,
  requiresPinSnapshot,
} from "./model";
export function LockRowAction({
  context,
  occurrence,
}: {
  context: WorkshopToolContext;
  occurrence: Occurrence;
}) {
  const { t, state, workshop } = useTools(context.controller),
    s = state.locks,
    resolution = t.getLockResolution(),
    lock = resolution.byKey[occurrence.key],
    unresolved = s.items.some((pin) =>
      pin.track_uri === occurrence.uri && resolution.conflicts[pin.id]),
    p = context.controller.permission("locks"),
    baselineRow = workshop.baseline.find((row) => row.key === occurrence.key),
    needsCompleteDates = lock && pinTierChangeNeedsCompleteDates(workshop.baseline, lock),
    needsReload =
      baselineRow &&
      !workshop.baselineSnapshotId &&
      requiresPinSnapshot(workshop.baseline, occurrence.key),
    reason = !baselineRow
      ? "Save this track to the playlist first."
      : p.reason || resolution.overlappingRows[occurrence.key] || (needsCompleteDates
        ? pinCompleteDatesRequiredMessage
        : needsReload ? pinSnapshotRequiredMessage : ""),
    wait = useRetry(s.retryUntil);
  return (
    <div className="sh-tools-row-lock">
      <p className="sh-workshop-hidden" id="workshop-lock-help">
        {lock ? lockLabel(lock) : s.phase === "ready" && !unresolved ? "Not held" : "Lock status unconfirmed"}.
        {" "}A lock holds only the selected row. Lock changes take effect immediately in raccoon.fm.
      </p>
      <Button
        variant="secondary"
        title={lockAction(lock) + " in raccoon.fm immediately"}
        busy={s.busy}
        aria-disabled={
          !!reason || s.phase !== "ready" || s.unknown || wait > 0
        }
        aria-describedby={
          reason ? `workshop-lock-help lock-rights-${occurrence.key}` : "workshop-lock-help"
        }
        onClick={() => {
          void t.toggleLock(occurrence.key);
        }}
      >
        {lockAction(lock)}
      </Button>
      <span className="sh-workshop-lock-hint">Applies now</span>
      {reason && (
        <p id={`lock-rights-${occurrence.key}`} className="sh-tools-muted">
          {reason}
        </p>
      )}
      {(needsReload || needsCompleteDates) && p.allowed && s.phase === "ready" && (
        <Button variant="secondary" onClick={() => context.openCompare()}>
          Open Spotify comparison
        </Button>
      )}
      {s.conflict && s.conflict !== reason && (
        <p role="alert" className="sh-tools-error">
          {s.conflict}
        </p>
      )}
      {(s.unknown || s.error) && (
        <ToolFeedback value={s} id={`row-lock-${occurrence.key}`} />
      )}
      {s.unknown && (
        <Button
          variant="secondary"
          onClick={() => {
            void t.loadLocks();
          }}
        >
          Refresh locks
        </Button>
      )}
    </div>
  );
}
export function LocksTool({ controller: c, openCompare }: WorkshopToolContext) {
  const { t, state, workshop } = useTools(c),
    s = state.locks,
    p = c.permission("locks"),
    wait = useRetry(s.retryUntil),
    resolution = t.getLockResolution(),
    heading = useRef<HTMLHeadingElement>(null);
  const unlock = async () => {
    await t.unlockAll();
    if (!t.getSnapshot().locks.items.length) heading.current?.focus();
  };
  return (
    <div className="sh-tools-stack">
      <h3 ref={heading} tabIndex={-1}>
        Active track locks
      </h3>
      <p>
        Lock a row for 30 days, then permanently, then release it. During
        preview, each locked row stays in its slot and other copies can move.
      </p>
      <p>
        {s.items.length} active {s.items.length === 1 ? "lock" : "locks"} ·{" "}
        {s.items.filter((l) => l.lock_tier === "super").length} permanent
      </p>
      {s.conflict && (
        <p role="alert" className="sh-tools-error">
          {s.conflict}
        </p>
      )}
      <ToolFeedback value={s} id="tools-locks" />
      <div className="sh-tools-actions">
        <Button
          variant="secondary"
          busy={s.busy}
          aria-disabled={wait > 0 || s.phase === "installing"}
          onClick={() => {
            void t.loadLocks();
          }}
        >
          Refresh locks
        </Button>
        {s.items.length > 0 && (
          <Button
            variant="secondary"
            busy={s.busy}
            aria-disabled={!p.allowed || s.unknown || wait > 0}
            onClick={() => {
              void unlock();
            }}
          >
            Unlock all tracks now
          </Button>
        )}
      </div>
      {!p.allowed && <p className="sh-tools-muted">{p.reason}</p>}
      {s.phase === "loading" && <p>Loading active locks…</p>}
      {s.phase === "ready" && !s.items.length && (
        <p>No tracks are held. Use a track’s Actions to set its lock.</p>
      )}
      <ul className="sh-tools-list">
        {s.items.map((lock) => {
          const keys = resolution.keysByLock[lock.id] ?? [],
            rows = workshop.working.filter((o) => keys.includes(o.key)),
            row = rows[0],
            unresolved = !!resolution.conflicts[lock.id],
            track = t.knownTrack(lock.track_uri),
            needsCompleteDates = pinTierChangeNeedsCompleteDates(workshop.baseline, lock),
            needsReload =
              row &&
              !workshop.baselineSnapshotId &&
              requiresPinSnapshot(workshop.baseline, row.key),
            reloadHint = needsReload || needsCompleteDates ? `lock-reload-${lock.id}` : undefined;
          return (
            <li key={lock.id} className="sh-tools-card">
              <h4>{track?.name ?? lock.track_uri}</h4>
              <p>{lockLabel(lock)}</p>
              {unresolved ? (
                <p className="sh-tools-muted">Pinned copy unconfirmed. Saved position {lock.position + 1}.</p>
              ) : (
                <p className="sh-tools-muted">
                  {rows.length} matching{" "}
                  {rows.length === 1 ? "occurrence" : "occurrences"} in this draft
                  {rows.length
                    ? ` · positions ${workshop.working.flatMap((o, i) => (keys.includes(o.key) ? [i + 1] : [])).join(", ")}`
                    : ""}
                </p>
              )}
              {row && (
                <Button
                  variant="secondary"
                  busy={s.busy}
                  aria-disabled={
                    !p.allowed || s.unknown || wait > 0 || needsReload || needsCompleteDates
                  }
                  aria-describedby={reloadHint}
                  onClick={() => {
                    void t.toggleLock(row.key);
                  }}
                >
                  {lockAction(lock)}
                </Button>
              )}
              {(unresolved || needsCompleteDates) && (
                <Button
                  variant="danger"
                  busy={s.busy}
                  aria-disabled={
                    !p.allowed || s.phase !== "ready" || s.unknown || wait > 0
                  }
                  onClick={async () => {
                    if (await t.removeLock(lock.id)) heading.current?.focus();
                  }}
                >
                  Remove this lock
                </Button>
              )}
              {(needsReload || needsCompleteDates) && (
                <>
                  <p id={reloadHint} className="sh-tools-muted">
                    {needsCompleteDates ? pinCompleteDatesRequiredMessage : pinSnapshotRequiredMessage}
                  </p>
                  <Button variant="secondary" onClick={() => openCompare()}>
                    Open Spotify comparison
                  </Button>
                </>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}
