import { GroupEdits } from "./GroupEdits";
import { useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { Button, Input } from "../../components/ui/controls";
import { useAnnouncer } from "../../a11y/Announcer";
import { artistLine } from "./core/occurrences";
import { selectTrack } from "./core/selection";
import type { WorkshopController } from "./core/controller";
import type { TrackSelection } from "./core/types";

export type GroupView = "choose" | "through" | "place" | "list" |
  { selection: TrackSelection; end: string };
type Preview = ReturnType<WorkshopController["previewMove"]>;
type Move = Exclude<Preview, { error: string }>;

// The shared controls follow the entire list in DOM order.
export const tabsBackOut = (event: KeyboardEvent<HTMLElement>) =>
  event.key === "Tab" && event.shiftKey &&
  event.target === event.currentTarget.querySelector("button:enabled, input:enabled");

export function GroupActions({
  controller: c, selection, view, setView, copies, clear, focusCheck, reveal, returnToFind, focus, focusRow,
}: {
  controller: WorkshopController;
  selection: TrackSelection;
  view: GroupView;
  setView: (view: GroupView) => void;
  copies: readonly string[];
  clear: () => void;
  focusCheck: (key: string | null) => void;
  reveal: (key: string | null) => void;
  returnToFind: (() => void) | undefined;
  focusRow: (key: string | null) => void;
  focus: (target?: HTMLElement | null) => void;
}) {
  const state = c.getSnapshot();
  const [movement, setMovement] = useState<{
    keys: readonly string[]; text: string;
  } | null>(null);
  const bar = useRef<HTMLDivElement>(null);
  const lastFocused = useRef<HTMLElement>(null);
  const announce = useAnnouncer();
  const keys = new Set(selection.keys);
  const count = keys.size;
  const anchor = state.working.findIndex((row) => row.key === selection.anchor) + 1;
  const disabled = !c.canSelectTracks();
  // The removal hangs on this bar. Whatever would take its button away waits until it has ended.
  const removing = state.removing > 0;
  const range = typeof view === "object"
    ? view.selection === selection
      ? selectTrack(state, selection, view.end, true)
      : { error: "The selection changed. Choose the range again." }
    : null;
  const moved = movement?.keys === selection.keys ? movement : null;
  const showEnd = selection.active !== selection.keys.at(-1);
  function choose() {
    setView("choose");
    requestAnimationFrame(() => focus(
      bar.current?.querySelector("[data-group-move]:enabled") ??
      bar.current?.querySelector("button:enabled"),
    ));
  }
  function applied(plan: Move) {
    const text = `Moved ${count} to ${plan.start}${count > 1 ? "–" + plan.end : ""} of ${plan.rows.length}.`;
    const { revision, selection: after } = c.getSnapshot();
    if (after) setMovement({ keys: after.keys, text });
    announce(`${text} ${count} selected.`, `group-move-${revision}`);
    choose();
    if (after) requestAnimationFrame(() => reveal(after.active));
  }
  function confirmRange() {
    if (typeof view === "object" && view.selection === c.getSnapshot().selection &&
        c.toggleTrack(view.end, true)) {
      setView("choose");
      focusCheck(view.end);
    }
  }
  useLayoutEffect(() => {
    if (view !== "list" && view !== "through") return;
    const frame = requestAnimationFrame(() => focus(bar.current?.querySelector("button:enabled")));
    return () => cancelAnimationFrame(frame);
  }, [view, focus]);
  useLayoutEffect(() => {
    const previous = lastFocused.current;
    const active = document.activeElement;
    if (!previous || (active !== document.body && active !== previous) ||
        (previous.isConnected && !previous.matches(":disabled")))
      return;
    const frame = requestAnimationFrame(() => {
      const current = document.activeElement;
      if ((current === document.body || current === previous) &&
          !document.querySelector("section.sh-task-panel:not([hidden]), dialog:modal")) {
        lastFocused.current = null;
        focus(bar.current?.querySelector("button:enabled, input:enabled"));
      }
    });
    return () => cancelAnimationFrame(frame);
  });
  useLayoutEffect(() => {
    if (!removing) return;
    // Every button was off meanwhile, so the focus had no place here.
    return () => {
      requestAnimationFrame(() => {
        if (document.activeElement === document.body) focus(bar.current?.querySelector("button:enabled"));
      });
    };
  }, [removing, focus]);
  return (
    <div
      ref={bar}
      id="workshop-selection"
      className="sh-workshop-selection sh-group-actions"
      role="region"
      aria-label="Selected tracks"
      onFocusCapture={(event) => { lastFocused.current = event.target; }}
      onBlurCapture={(event) => {
        const next = event.relatedTarget;
        if (next && next !== document.body && !event.currentTarget.contains(next))
          lastFocused.current = null;
      }}
      onKeyDown={(event) => {
        if (selection.active && tabsBackOut(event)) {
          event.preventDefault();
          focusCheck(selection.active);
        }
      }}
    >
      {view === "place" ? (
        <Placement controller={c} count={count} applied={applied} cancel={choose} />
      ) : view === "list" ? (
        <>
          <Button variant="secondary" onClick={choose}>Back to selection</Button>
          <ol className="sh-group-list">
            {state.working.map((row, i) => keys.has(row.key) && (
              <li key={row.key}>
                <Button variant="secondary" onClick={() => {
                  c.focusTrack(row.key);
                  setView("choose");
                  focusCheck(row.key);
                }}>
                  #{i + 1} · {row.track.name} {copies[i]} · {artistLine(row.track)}
                </Button>
              </li>
            ))}
          </ol>
        </>
      ) : view === "through" || range ? (
        <>
          <span role="status">
            {range && "error" in range ? range.error : range
              ? `${range.keys.length} tracks would be selected.`
              : `From #${anchor} · Choose the last track in the range.`}
          </span>
          {range && !("error" in range) && (
            <Button disabled={disabled} onClick={confirmRange}>
              Select {range.keys.length}
            </Button>
          )}
          <Button variant="secondary" onClick={choose}>Cancel</Button>
        </>
      ) : (
        <>
          <Button
            variant="secondary"
            aria-label={`Show ${count} selected tracks`}
            disabled={!count || removing}
            onClick={() => setView("list")}
          >
            <span role="status">{count} selected</span>
          </Button>
          <Button variant="secondary" disabled={!anchor || disabled} onClick={() => setView("through")}>
            Select through
          </Button>
          <Button data-group-move disabled={!count || disabled} onClick={() => setView("place")}>
            Move
          </Button>
          <GroupEdits controller={c} copies={copies} focusRow={focusRow} />
          <Button variant="secondary" aria-label="Clear selection" disabled={removing} onClick={clear}>Clear</Button>
          {removing && <span>{c.permission("draft").reason}</span>}
          {moved && (
            <>
              <span>{moved.text}</span>
              {count > 1 && (
                <Button variant="secondary" onClick={() => {
                  const edge = (showEnd ? selection.keys.at(-1) : selection.keys[0])!;
                  c.focusTrack(edge);
                  requestAnimationFrame(() => reveal(edge));
                }}>
                  {showEnd ? "Show end" : "Show start"}
                </Button>
              )}
            </>
          )}
          {returnToFind && <Button variant="secondary" onClick={returnToFind}>Return to matches</Button>}
        </>
      )}
    </div>
  );
}

function Placement({ controller: c, count, applied, cancel }: {
  controller: WorkshopController;
  count: number;
  applied: (plan: Move) => void;
  cancel: () => void;
}) {
  const [candidate, setPreview] = useState<Preview | null>(null);
  const input = useRef<HTMLInputElement>(null);
  const max = c.getSnapshot().working.length - count + 1;
  useLayoutEffect(() => { input.current?.focus({ preventScroll: true }); }, []);
  const stale = { error: "The draft or selection changed. Enter the position again." };
  const preview = candidate && !("error" in candidate) && !c.isMoveCurrent(candidate)
    ? stale : candidate;
  const plan = preview && !("error" in preview) ? preview : null;
  return (
    <form className="sh-group-placement" noValidate onSubmit={(event) => {
      event.preventDefault();
      if (!plan?.changed) return;
      if (c.moveSelection(plan)) applied(plan);
      else {
        setPreview(stale);
        input.current?.focus();
      }
    }}>
      <label>
        Move {count} to #
        <Input
          ref={input}
          aria-label="First final position"
          aria-describedby="group-preview"
          aria-invalid={!!preview && "error" in preview}
          inputMode="numeric"
          placeholder={`1–${max}`}
          onChange={(event) => {
            const value = event.currentTarget.value.trim();
            setPreview(value ? c.previewMove(/^\d+$/.test(value) ? Number(value) : NaN) : null);
          }}
        />
      </label>
      <Button type="submit" disabled={!plan?.changed || !c.canSelectTracks()}>Apply move</Button>
      <Button variant="secondary" onClick={cancel}>Cancel</Button>
      <div id="group-preview" role="status">
        {!preview ? `First position in the finished playlist, 1–${max}.`
          : "error" in preview ? preview.error
          : !preview.changed ? "These tracks are already in place."
          : <>
              <span>{preview.before ? `#${preview.start - 1} ${preview.before.track.name}` : "Start of playlist"}</span>
              <strong> → #{preview.start}{count > 1 && `–${preview.end}`} → </strong>
              <span>{preview.after ? `#${preview.end + 1} ${preview.after.track.name}` : "End of playlist"}</span>
              {!!preview.shiftedHolds && (
                <p>{preview.shiftedHolds} held {preview.shiftedHolds === 1 ? "song changes" : "songs change"} position.</p>
              )}
              {"error" in preview.preflight ? (
                <p>
                  <strong>This order can’t be saved.</strong>{" "}
                  {preview.preflight.error === "indistinguishable_occurrences"
                    ? "Spotify can’t tell these copies apart. Try a position that keeps them in their original order."
                    : preview.preflight.error === "positional_save_too_large"
                      ? "Too many Spotify requests. Try moving fewer tracks or cancel to keep your draft."
                      : preview.preflight.message}
                </p>
              ) : preview.preflight.mode === "replace" ? (
                <p>Saving this order will replace the playlist and reset added dates for all {preview.rows.length} tracks.</p>
              ) : null}
            </>}
      </div>
    </form>
  );
}
