import { useEffect, useId, useMemo, useRef, useState } from "react";
import { Button } from "../../../components/ui/controls";
import { summarizeDraft } from "../core/composition";
import { artistLine } from "../core/occurrences";
import { useWorkshop, type WorkshopToolContext } from "../workspace";
import type { OverviewSection, OverviewView } from "./overview-view";
import "./overview.css";

const pageSize = 3;
const initialView: OverviewView = {
  section: null,
  group: null,
  cursor: null,
  runMembers: null,
  groupPage: 0,
  minimumRun: 3,
};
const sections = [
  { id: "artists", label: "First-listed artists", empty: "No first artist names are known." },
  { id: "repeats", label: "Repeated songs", empty: "No repeated songs in this draft." },
  { id: "runs", label: "Consecutive tracks", empty: "No runs at this minimum length." },
] as const;

function positionLabel(count: number) {
  return `${count} ${count === 1 ? "track" : "tracks"}`;
}

function addedDay(value: string | null): string | null {
  const day = value?.match(/^(\d{4}-\d{2}-\d{2})(?:T(?:[01]\d|2[0-3]):|$)/u)?.[1];
  if (!value || !day || !Number.isFinite(Date.parse(value))) return null;
  const midnight = Date.parse(day);
  return Number.isFinite(midnight) && new Date(midnight).toISOString().slice(0, 10) === day
    ? day
    : null;
}

export function OverviewTool({ controller, overview }: WorkshopToolContext) {
  const { working, locks } = useWorkshop(controller);
  const summary = useMemo(() => summarizeDraft(working), [working]);
  const [view, setView] = useState(overview?.resume ?? initialView);
  const previewId = useId();
  const resumeButton = useRef<HTMLButtonElement>(null);
  const sectionButton = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!overview?.resume) return;
    const frame = requestAnimationFrame(() => {
      const button = resumeButton.current ?? sectionButton.current;
      const panel = button?.closest(".sh-task-panel");
      if (!button || !panel || panel.matches("[hidden],[inert]")) return;
      if (document.activeElement !== panel.querySelector("h2")) return;
      button.focus({ preventScroll: true });
      button.scrollIntoView({ block: "nearest", behavior: "instant" });
    });
    return () => cancelAnimationFrame(frame);
  }, [overview]);

  const groups = useMemo(() => ({
    artists: summary.artists.map(({ id, name, positions }) => ({
      id, name, positions, count: positions.length,
      label: positionLabel(positions.length),
      preview: positionLabel(positions.length),
    })),
    repeats: summary.repeats.map((positions) => {
      const { uri, track } = working[positions[0]! - 1]!;
      return {
        id: uri, name: track.name, positions, count: positions.length,
        label: `${positions.length} copies · First at #${positions[0]}`,
        preview: `${positions.length} copies · #${positions[0]}, #${positions[1]}${positions.length > 2 ? "…" : ""}`,
      };
    }),
    runs: summary.runs.flatMap(({ artist, start, end }) => {
      const count = end - start + 1;
      return count < view.minimumRun ? [] : [{
        id: working[start - 1]!.key, name: artist, start, count,
        label: `Tracks ${start}–${end}`,
        preview: `${count} in a row · #${start}–${end}`,
      }];
    }),
  }), [summary, working, view.minimumRun]);

  function openSection(section: OverviewSection) {
    setView({
      ...view,
      section: view.section === section ? null : section,
      group: null,
      cursor: null,
      groupPage: 0,
    });
  }

  if (!working.length) return <p>This draft is empty.</p>;

  const cursorPosition = view.cursor
    ? working.findIndex((row) => row.key === view.cursor) + 1
    : 0;
  // A move can change the run's first row while the inspected track stays in it.
  const openGroup = view.section === "runs" && view.cursor
    ? groups.runs.find(({ start, count }) =>
        cursorPosition >= start && cursorPosition < start + count && (
          !view.runMembers || working.slice(start - 1, start + count - 1).some(
            ({ key }) => key !== view.cursor && view.runMembers?.has(key),
          )
        ),
      )?.id
    : view.group;

  return (
    <div className="sh-overview">
      <div>
        <p>
          First artist on <strong>{summary.known} of {positionLabel(working.length)}</strong>
          {" · "}{working.length - summary.known} unknown
        </p>
        <p className="sh-text-muted">Availability wasn’t checked.</p>
      </div>
      {sections.map(({ id, label, empty }) => {
        const entries = groups[id];
        const first = entries[0];
        const sectionOpen = view.section === id;
        const description = `${previewId}-${id}`;
        const openIndex = sectionOpen
          ? entries.findIndex((group) => group.id === openGroup && (
              !view.cursor || !("positions" in group) || group.positions.includes(cursorPosition)
            ))
          : -1;
        const cursorUnavailable = sectionOpen && !!view.cursor && openIndex < 0;
        const missingCursor = `${description}-missing`;
        const page = openIndex < 0
          ? Math.min(view.groupPage, Math.max(0, Math.ceil(entries.length / pageSize) - 1))
          : Math.floor(openIndex / pageSize);
        return (
          <section key={id} aria-label={label}>
            <h3>
              <Button
                ref={sectionOpen ? sectionButton : undefined}
                variant="secondary"
                className="sh-overview-section-toggle"
                aria-expanded={sectionOpen}
                aria-label={`${label} · ${entries.length}`}
                aria-describedby={cursorUnavailable ? `${description} ${missingCursor}` : description}
                onClick={() => openSection(id)}
              >
                <span>{label}</span>
                <span className="sh-overview-count">{entries.length}</span>
                <span className="sh-overview-chevron" aria-hidden="true" />
                <span className="sh-overview-preview" id={description}>
                  {first ? (
                    <>
                      <span className="sh-overview-name" title={first.name}>{first.name}</span>
                      <span>{first.preview}</span>
                    </>
                  ) : empty}
                </span>
              </Button>
            </h3>
            {sectionOpen && (
              <div className="sh-overview-section">
                {cursorUnavailable && (
                  <p className="sh-text-muted" id={missingCursor}>
                    The inspected track is no longer in this group.
                  </p>
                )}
                {id === "artists" && (
                  <p className="sh-text-muted">Counts use the first listed artist name. Different artists can share a name.</p>
                )}
                {id === "repeats" && (
                  <p className="sh-text-muted">Copies share the same Spotify track and can be intentional.</p>
                )}
                {id === "runs" && (
                  <label className="sh-overview-filter">
                    Minimum tracks in a row
                    <select
                      value={view.minimumRun}
                      onChange={(event) => setView({
                        ...view, minimumRun: Number(event.currentTarget.value),
                        group: null, cursor: null, groupPage: 0,
                      })}
                    >
                      <option>2</option>
                      <option>3</option>
                      <option>4</option>
                    </select>
                  </label>
                )}
                {entries.slice(page * pageSize, (page + 1) * pageSize).map((group) => {
                  const expanded = entries[openIndex] === group;
                  const positionAt = (index: number) => "positions" in group
                    ? group.positions[index]!
                    : group.start + index;
                  let cursor = 0;
                  if (expanded && cursorPosition) {
                    const index = "positions" in group
                      ? group.positions.indexOf(cursorPosition)
                      : cursorPosition - group.start;
                    if (index >= 0 && index < group.count) cursor = index;
                  }
                  const position = positionAt(cursor);
                  const row = working[position - 1]!;
                  const { track } = row;
                  const added = expanded ? addedDay(track.added_at) : null;
                  const moveCursor = (index: number) => setView({
                    ...view, cursor: working[positionAt(index) - 1]!.key, runMembers: null,
                  });
                  return (
                    <div className="sh-overview-group" key={group.id}>
                      <Button
                        variant="secondary"
                        className="sh-overview-toggle"
                        aria-expanded={expanded}
                        onClick={() => setView({
                          ...view, group: expanded ? null : group.id, cursor: null, groupPage: page,
                        })}
                      >
                        {group.name} · {group.label}
                      </Button>
                      {expanded && (
                        <div className="sh-overview-detail">
                          <p aria-live="polite">
                            <strong>#{position} · {track.name}</strong>
                            <br />
                            {artistLine(track)}
                            <br />
                            {added ? `Added ${added}` : "Date added unknown"}
                            {locks[row.key] && " · Held"}
                            <br />
                            {working[position - 2] ? `After ${working[position - 2]!.track.name}` : "Start of draft"}
                            {" · "}
                            {working[position] ? `Before ${working[position]!.track.name}` : "End of draft"}
                          </p>
                          <Button
                            ref={resumeButton}
                            variant="secondary"
                            onClick={() => void overview?.showOccurrence(row.key, {
                              ...view,
                              group: group.id,
                              cursor: row.key,
                              groupPage: page,
                              runMembers: "start" in group
                                ? new Set(working.slice(group.start - 1, group.start + group.count - 1).map(({ key }) => key))
                                : null,
                            })}
                          >
                            Show track #{position} in draft
                          </Button>
                          {group.count > 1 && (
                            <div className="sh-overview-controls">
                              <Button variant="secondary" disabled={cursor === 0} onClick={() => moveCursor(cursor - 1)}>
                                Previous track
                              </Button>
                              <span>{cursor + 1} of {group.count}</span>
                              <Button variant="secondary" disabled={cursor + 1 === group.count} onClick={() => moveCursor(cursor + 1)}>
                                Next track
                              </Button>
                            </div>
                          )}
                        </div>
                      )}
                    </div>
                  );
                })}
                {entries.length > pageSize && (
                  <div className="sh-overview-controls">
                    <Button variant="secondary" disabled={page === 0} onClick={() => setView({
                      ...view, groupPage: page - 1, group: null, cursor: null,
                    })}>
                      Previous groups
                    </Button>
                    <span aria-live="polite">{page * pageSize + 1}–{Math.min((page + 1) * pageSize, entries.length)} of {entries.length}</span>
                    <Button variant="secondary" disabled={(page + 1) * pageSize >= entries.length} onClick={() => setView({
                      ...view, groupPage: page + 1, group: null, cursor: null,
                    })}>
                      Next groups
                    </Button>
                  </div>
                )}
              </div>
            )}
          </section>
        );
      })}
    </div>
  );
}
