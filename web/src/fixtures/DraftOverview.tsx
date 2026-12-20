import { useMemo } from "react";
import { useTasks } from "../components/tasks/TaskPanel";
import { Button } from "../components/ui/controls";
import type { WorkshopController } from "../pages/workshop/core/controller";
import { useWorkshop } from "../pages/workshop/workspace";
import { summarizeDraft } from "./workshop-overview";

export function DraftOverview({
  controller,
}: {
  controller: WorkshopController;
}) {
  const { working, locks } = useWorkshop(controller);
  const { known, runs, repeats } = useMemo(
    () => summarizeDraft(working),
    [working],
  );
  const { stack, closeTask } = useTasks();

  async function show(position: number) {
    const key = working[position - 1]!.key;
    const trigger = stack[0]?.trigger;
    // Only unwind this fixture's chooser and its child. Let the task host
    // restore the page and its trigger before revealing the exact occurrence.
    if (stack.length !== 2 || !trigger?.matches("[data-workshop-tools]")) return;
    if (!(await closeTask()) || !(await closeTask())) return;
    requestAnimationFrame(() => {
      if (
        controller.getSnapshot().working !== working ||
        document.activeElement !== trigger ||
        trigger.closest("[hidden],[inert]")
      )
        return;
      const row = trigger.closest(".sh-workshop-content")?.querySelector(
        `[data-occurrence="${CSS.escape(key)}"]`,
      );
      row
        ?.querySelector<HTMLElement>("[data-row-actions]")
        ?.focus({ preventScroll: true });
      row?.scrollIntoView({ block: "center", behavior: "instant" });
    });
  }

  if (!working.length) return <p>This draft is empty.</p>;
  return (
    <div className="sh-tools-stack">
      <div>
        <p>
          First artist on <strong>{known} of {working.length}</strong>
          {" "}{working.length === 1 ? "track" : "tracks"} · {working.length - known} missing
        </p>
        <p className="sh-tools-muted">Availability wasn’t checked.</p>
      </div>
      <section className="sh-tools-stack" aria-label="Artist runs">
        <div>
          <h3><strong>Artist runs · {runs.length}</strong></h3>
          <p className="sh-tools-muted">
            Three or more tracks in a row with the same first artist name.
          </p>
        </div>
        {runs.map(({ artist, start, end }) => (
          <Button key={start} variant="secondary" onClick={() => show(start)}>
            {artist} · Show tracks {start}–{end}
          </Button>
        ))}
      </section>
      <section className="sh-tools-stack" aria-label="Repeated songs">
        <div>
          <h3><strong>Repeated songs · {repeats.length}</strong></h3>
          <p className="sh-tools-muted">
            Copies of the same track can be intentional.
          </p>
        </div>
        {repeats.map((positions) => {
          const first = working[positions[0]! - 1]!;
          return (
            <div key={first.uri} className="sh-tools-stack">
              <p>
                <strong>{first.track.name}</strong>
                {" · "}
                {first.track.artists.filter(Boolean).join(", ") || "Artist unavailable"}
                {" · "}{positions.length} copies
              </p>
              {positions.map((position) => {
                const { key, track } = working[position - 1]!;
                const before = working[position - 2]?.track.name;
                const after = working[position]?.track.name;
                return (
                  <div key={key} className="sh-tools-actions">
                    <Button
                      variant="secondary"
                      aria-label={`Show track #${position}`}
                      onClick={() => show(position)}
                    >
                      #{position}
                    </Button>
                    <p className="sh-tools-muted">
                      {before ? `After ${before}` : "Start of draft"}
                      {" · "}{after ? `Before ${after}` : "End of draft"}
                      <br />
                      {track.added_at
                        ? `Added ${track.added_at.slice(0, 10)}`
                        : "Date added unknown"}
                      {locks[key] && " · Held"}
                    </p>
                  </div>
                );
              })}
            </div>
          );
        })}
      </section>
    </div>
  );
}
