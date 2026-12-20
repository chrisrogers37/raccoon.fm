import { useEffect, useId, useRef, useState } from "react";
import { Link, useLocation } from "react-router";
import type { ActivityContext, ActivityExecution, QuickStats } from "../../api/contracts";
import { ApiRequestError, retryDeadline } from "../../api/errors";
import { useServices } from "../../auth/SessionProvider";
import type { useProofReadAuthority } from "../../auth/useProofReadAuthority";
import {
  HistoricalOperationRestoration,
  RetainedRestorationTasks,
} from "../../components/results/OperationRestoration";
import { useAnnouncer } from "../../a11y/Announcer";
import { Button, Select } from "../../components/ui/controls";
import { State } from "../../components/ui/States";
import { ExecutionDetails } from "../../components/results/ExecutionDetails";
import { canOpenOperation } from "../../operations/domain-evidence";
import {
  activityRunSelection,
  dateText,
  displayType,
  eventDescription,
  eventTypes,
  exactDetail,
  filterEvents,
  filterRuns,
  hasStarterProof,
  loadActivity,
  loadActivityRun,
  operations,
  originLabel,
  playlistHref,
  routineHref,
  runOperation,
  runTitle,
} from "./model";
const categories = [
  ["all", "All loaded runs"],
  ["complete", "Completed"],
  ["partial", "Partly completed"],
  ["unknown", "Needs review"],
  ["running", "In progress"],
  ["unavailable", "Step details unavailable"],
] as const;

export function ActivityStats({ stats }: { stats: QuickStats }) {
  return (
    <div
      className="sh-container sh-activity-stats"
      role="group"
      aria-label="Activity totals"
    >
      {[
        [stats.total_shuffles, "Shuffles"],
        [stats.active_schedule_count, "Enabled routines"],
        [stats.total_scheduled_runs, "Routine runs"],
        [stats.total_snapshots, "Snapshots saved"],
      ].map(([value, label]) => (
        <div key={label} className="sh-activity-stat">
          <p className="sh-activity-stat-value">{value}</p>
          <p>{label}</p>
        </div>
      ))}
    </div>
  );
}

function focusRun(id: number) {
  const row = document.getElementById(`run-${id}`);
  row?.focus({ preventScroll: true });
  row?.scrollIntoView({ behavior: "instant", block: "start" });
}

function ActivityRun({
  run,
  actor,
  expanded,
  onExpanded,
  hidden = false,
  selected = false,
}: {
  run: ActivityExecution;
  actor: string;
  expanded: boolean;
  onExpanded: (open: boolean) => void;
  hidden?: boolean;
  selected?: boolean;
}) {
  const detail = exactDetail(run),
    op = runOperation(run),
    href = routineHref(run.schedule_id),
    name =
      run.schedule_name ||
      (run.schedule_id ? `Routine #${run.schedule_id}` : "Routine unavailable");
  return (
    <article
      id={selected ? `selected-run-${run.id}` : `run-${run.id}`}
      tabIndex={-1}
      className={selected ? "sh-activity-row" : "sh-activity-row sh-activity-run"}
      hidden={hidden}
    >
      <div>
        <div className="sh-activity-row-title">
          <span className="sh-badge">{op === "unknown" ? "Routine" : operations[op]}</span>
          {href ? (
            <Link className="sh-activity-description sh-activity-link" to={href}>
              {name}
            </Link>
          ) : (
            <span className="sh-activity-description">{name}</span>
          )}
        </div>
        <p className="sh-activity-origin">{originLabel(run.triggered_by)}</p>
        {!selected && (
          <Link
            className="sh-activity-link sh-caption"
            to={`#run-${run.id}`}
            onClick={(event) => {
              if (event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey)
                return;
              onExpanded(true);
              focusRun(run.id);
            }}
          >
            Link to run #{run.id}
          </Link>
        )}
      </div>
      <div className="sh-activity-result">
        <p className="sh-result-heading">{runTitle(run)}</p>
        <time className="sh-result-time" dateTime={run.started_at ?? undefined}>
          {dateText(run.started_at, run.starter_timezone)}
        </time>
        {run.scheduled_skip ? (
          <p>{run.scheduled_skip.reason}</p>
        ) : detail ? (
          <details open={expanded} onToggle={(event) => onExpanded(event.currentTarget.open)}>
            <summary>
              Run details <span className="sr-only">#{run.id}</span>
            </summary>
            <ExecutionDetails detail={detail} />
          </details>
        ) : (
          <p className="sh-result-unavailable">Step details unavailable</p>
        )}
        {canOpenOperation(run) && <HistoricalOperationRestoration operationId={run.id} actor={actor} />}
      </div>
    </article>
  );
}

export function SelectedActivityRun({ selection, actor, signal, grant }: {
  selection: string; actor: string; signal: AbortSignal | null;
  grant: string;
}) {
  const { api } = useServices();
  const heading = useRef<HTMLHeadingElement>(null);
  const [read, setRead] = useState<{
      scope: AbortSignal; attempt: number; result: ActivityExecution | "error" | null;
    }>(),
    [attempt, setAttempt] = useState(0),
    [expanded, setExpanded] = useState(true);
  const result = signal && read?.scope === signal && read.attempt === attempt ? read.result : undefined;
  useEffect(() => {
    if (!signal) return;
    let active = true;
    void loadActivityRun(api, selection, signal, grant).then(
      (run) => {
        if (active && !signal.aborted) setRead({ scope: signal, attempt, result: run });
      },
      () => {
        if (active && !signal.aborted) setRead({ scope: signal, attempt, result: "error" });
      },
    );
    return () => { active = false; };
  }, [api, attempt, grant, selection, signal]);
  useEffect(() => {
    heading.current?.focus({ preventScroll: true });
  }, []);
  return (
    <section className="sh-container sh-activity-section sh-activity-selected" aria-labelledby="selected-run-heading">
      <div className="sh-activity-panel">
        <div className="sh-activity-panel-heading">
          <h2 className="sh-routine-title" id="selected-run-heading" ref={heading} tabIndex={-1}>
            {result && result !== "error" ? `Selected run #${result.id}` : "Selected run"}
          </h2>
        </div>
        {result === undefined ? (
          <p className="sh-activity-empty" role="status">Loading selected run…</p>
        ) : result === "error" ? (
          <div className="sh-activity-empty">
            <p role="alert">The selected run could not be loaded.</p>
            <Button variant="secondary" onClick={() => {
              setAttempt((previous) => previous + 1);
              heading.current?.focus({ preventScroll: true });
            }}>Try loading the selected run again</Button>
          </div>
        ) : result ? (
          <ActivityRun run={result} actor={actor} expanded={expanded} onExpanded={setExpanded} selected />
        ) : (
          <p className="sh-activity-empty" role="status">This run is unavailable.</p>
        )}
      </div>
    </section>
  );
}

export function ActivityPage({ authority, actor }: {
  authority: ReturnType<typeof useProofReadAuthority>;
  actor: string;
}) {
  const { api } = useServices(),
    announce = useAnnouncer(),
    identity = useId(),
    location = useLocation();
  const selection = activityRunSelection(location.search);
  const { signal, reject } = authority;
  const grant = authority.owner?.grant;
  const [feed, setFeed] = useState<{
      scope: AbortSignal; attempt: number; context?: ActivityContext; error?: string;
    }>(),
    [attempt, setAttempt] = useState(0),
    [operation, setOperation] = useState("all"),
    [category, setCategory] = useState("all"),
    [eventFilter, setEventFilter] = useState("all"),
    [expanded, setExpanded] = useState(new Set<number>()),
    [retryUntil, setRetryUntil] = useState(0),
    [now, setNow] = useState(Date.now);
  const heading = useRef<HTMLHeadingElement>(null),
    errorRef = useRef<HTMLDivElement>(null),
    focusedHash = useRef(""),
    sequence = useRef(0);
  const currentFeed = signal && feed?.scope === signal && feed.attempt === attempt ? feed : null;
  const context = currentFeed?.context ?? null;
  const error = currentFeed?.error ?? "";
  useEffect(() => {
    if (selection === null) heading.current?.focus({ preventScroll: true });
  }, []); // Exact runs focus their own heading.
  const seconds = Math.max(0, Math.ceil((retryUntil - now) / 1000));
  useEffect(() => {
    if (!signal) return;
    let active = true;
    void loadActivity(api, signal, grant).then(
      (value) => {
        if (active && !signal.aborted) {
          const context = grant !== undefined ? value : {
            ...value,
            executions: value.executions.filter((run) => !hasStarterProof(run)),
          };
          setFeed({ scope: signal, attempt, context });
        }
      },
      (problem) => {
        if (active && !signal.aborted) {
          if (problem instanceof ApiRequestError && problem.error.error_code === "session_changed") {
            reject();
            return;
          }
          setFeed({
            scope: signal, attempt,
            error: problem instanceof ApiRequestError
              ? problem.message
              : "The activity response could not be loaded. Please try again.",
          });
          const until = retryDeadline(problem, Date.now());
          if (until !== null) setRetryUntil(until);
        }
      },
    );
    return () => { active = false; };
  }, [api, attempt, grant, reject, signal]);
  useEffect(() => {
    if (error) errorRef.current?.focus();
  }, [error]);
  useEffect(() => {
    setNow(Date.now());
    if (retryUntil <= Date.now()) return;
    const timer = setInterval(() => {
      const current = Date.now();
      setNow(current);
      if (current >= retryUntil) clearInterval(timer);
    }, 250);
    return () => clearInterval(timer);
  }, [retryUntil]);
  useEffect(() => {
    if (selection !== null || !location.hash) {
      focusedHash.current = "";
      return;
    }
    if (focusedHash.current === location.hash) return;
    const match = /^#run-([1-9]\d*)$/u.exec(location.hash),
      id = match ? Number(match[1]) : null;
    if (id === null || !context?.executions.some((run) => run.id === id))
      return;
    focusedHash.current = location.hash;
    setOperation("all");
    setCategory("all");
    setExpanded((previous) => new Set([...previous, id]));
    focusRun(id);
  }, [location.hash, context, selection]);
  const runs = context
      ? filterRuns(context.executions, operation, category)
      : [],
    events = context ? filterEvents(context.activities, eventFilter) : [],
    visibleRuns = new Set(runs.map((run) => run.id)),
    visibleEvents = new Set(events.map((event) => event.id));
  function expandRun(id: number, open: boolean) {
    setExpanded((previous) => {
      if (previous.has(id) === open) return previous;
      const next = new Set(previous);
      if (open) next.add(id);
      else next.delete(id);
      return next;
    });
  }
  function changeRuns(
    nextOperation: string,
    nextCategory: string,
    control: HTMLSelectElement,
  ) {
    const shown = context
        ? filterRuns(context.executions, nextOperation, nextCategory)
        : [],
      active = document.activeElement?.closest<HTMLElement>(".sh-activity-run");
    if (active && !shown.some((run) => active.id === `run-${run.id}`))
      control.focus();
    setOperation(nextOperation);
    setCategory(nextCategory);
    announce(
      `${shown.length} loaded runs shown.`,
      `${identity}-filter-${++sequence.current}`,
    );
  }
  function changeEvents(value: string, control: HTMLSelectElement) {
    const shown = context ? filterEvents(context.activities, value) : [],
      active =
        document.activeElement?.closest<HTMLElement>(".sh-activity-event");
    if (active && !shown.some((event) => active.id === `event-${event.id}`))
      control.focus();
    setEventFilter(value);
    announce(
      `${shown.length} loaded events shown.`,
      `${identity}-filter-${++sequence.current}`,
    );
  }
  return (
    <div className="sh-activity-page">
      {context && <RetainedRestorationTasks />}
      <header className="sh-container sh-activity-header">
        <h1 className="sh-heading" tabIndex={-1} ref={heading}>
          Activity
        </h1>
        <p className="sh-detail sh-text-muted">
          Recent routine runs and app events
        </p>
      </header>
      {selection !== null && (
        grant !== undefined ? <SelectedActivityRun key={selection} selection={selection} actor={actor} signal={signal} grant={grant} />
          : <p className="sh-container" role="status">This run is unavailable.</p>
      )}
      {authority.failed ? (
        <div className="sh-container" role="alert">
          <State kind="error" title="Activity access could not be checked"
            action={<Button onClick={authority.recheck}>Try again</Button>} />
        </div>
      ) : !currentFeed ? (
        <div className="sh-container">
          <State kind="loading" title="Loading activity…" />
        </div>
      ) : error ? (
        <div className="sh-container" role="alert" tabIndex={-1} ref={errorRef}>
          <State
            kind="error"
            title="Activity could not be loaded"
            action={
              <Button
                aria-disabled={seconds > 0}
                onClick={() => {
                  if (seconds === 0) setAttempt((value) => value + 1);
                }}
              >
                Try again
              </Button>
            }
          >
            <p>{error}</p>
            {seconds > 0 && (
              <p aria-live="off">
                Try again in {seconds} {seconds === 1 ? "second" : "seconds"}.
              </p>
            )}
          </State>
        </div>
      ) : (
        context && (
          <>
            <ActivityStats stats={context.stats} />
            <section
              className="sh-container sh-activity-section"
              aria-labelledby="activity-runs-heading"
            >
              <div className="sh-activity-panel">
                <div className="sh-activity-panel-heading">
                  <div>
                    <h2 id="activity-runs-heading" className="sh-routine-title">
                      Recent routine runs
                    </h2>
                    <p className="sh-caption sh-text-muted">
                      Up to 20 recent routine runs loaded. Per-routine History
                      shows its latest 10.
                    </p>
                  </div>
                  <div className="sh-activity-filter">
                    <label htmlFor="activity-operation-filter">Operation</label>
                    <Select
                      id="activity-operation-filter"
                      value={operation}
                      onChange={(event) =>
                        changeRuns(
                          event.currentTarget.value,
                          category,
                          event.currentTarget,
                        )
                      }
                    >
                      <option value="all">All operations</option>
                      {Object.entries(operations).map(([value, label]) => (
                        <option value={value} key={value}>
                          {label}
                        </option>
                      ))}
                    </Select>
                    <label htmlFor="activity-run-filter">Show runs</label>
                    <Select
                      id="activity-run-filter"
                      value={category}
                      onChange={(event) =>
                        changeRuns(
                          operation,
                          event.currentTarget.value,
                          event.currentTarget,
                        )
                      }
                    >
                      {categories.map(([value, label]) => (
                        <option value={value} key={value}>
                          {label}
                        </option>
                      ))}
                    </Select>
                  </div>
                </div>
                <p id="activity-run-count" className="sh-caption sh-text-muted">
                  {runs.length} of {context.executions.length} loaded runs shown
                </p>
                {context.executions.length === 0 ? (
                  <p className="sh-activity-empty">No routine runs yet.</p>
                ) : (
                  <>
                    <p className="sh-activity-empty" hidden={runs.length !== 0}>
                      No loaded runs match this filter.
                    </p>
                    <div className="sh-activity-list">
                      {context.executions.map((run) => (
                        <ActivityRun
                          key={run.id}
                          run={run}
                          actor={actor}
                          hidden={!visibleRuns.has(run.id)}
                          expanded={expanded.has(run.id)}
                          onExpanded={(open) => expandRun(run.id, open)}
                        />
                      ))}
                    </div>
                  </>
                )}
              </div>
            </section>
            <section
              className="sh-container sh-activity-section"
              aria-labelledby="activity-events-heading"
            >
              <div className="sh-activity-panel">
                <div className="sh-activity-panel-heading">
                  <div>
                    <h2
                      className="sh-routine-title"
                      id="activity-events-heading"
                    >
                      App activity
                    </h2>
                    <p className="sh-caption sh-text-muted">
                      Up to 100 recent events loaded, including manual actions.
                    </p>
                  </div>
                  <div className="sh-activity-filter">
                    <label htmlFor="activity-event-filter">Show events</label>
                    <Select
                      id="activity-event-filter"
                      value={eventFilter}
                      onChange={(event) =>
                        changeEvents(
                          event.currentTarget.value,
                          event.currentTarget,
                        )
                      }
                    >
                      <option value="all">All loaded events</option>
                      <option value="manual">Manual actions</option>
                      {eventTypes(context.activities).map((type) => (
                        <option key={type} value={`type:${type}`}>
                          {displayType(type)}
                        </option>
                      ))}
                    </Select>
                  </div>
                </div>
                <p
                  className="sh-caption sh-text-muted"
                  id="activity-event-count"
                >
                  {events.length} of {context.activities.length} loaded events
                  shown
                </p>
                {context.activities.length === 0 ? (
                  <p className="sh-activity-empty">No app activity yet.</p>
                ) : (
                  <>
                    <p
                      className="sh-activity-empty"
                      hidden={events.length !== 0}
                    >
                      No loaded events match this filter.
                    </p>
                    <div className="sh-activity-list">
                      {context.activities.map((event) => {
                        const href = playlistHref(event.playlist_id),
                          name =
                            event.playlist_id &&
                            event.playlist_id === event.playlist_name
                              ? "Playlist name unavailable"
                              : event.playlist_name;
                        return (
                          <article
                            key={event.id}
                            id={`event-${event.id}`}
                            className="sh-activity-row sh-activity-event"
                            hidden={!visibleEvents.has(event.id)}
                          >
                            <div className="sh-activity-event-body">
                              <p className="sh-activity-description">
                                {eventDescription(event)}
                              </p>
                              {name &&
                                (href ? (
                                  <Link
                                    className="sh-activity-link sh-caption"
                                    to={href}
                                  >
                                    {name}
                                  </Link>
                                ) : (
                                  <p className="sh-caption sh-text-muted">
                                    {name}
                                  </p>
                                ))}
                              <p
                                className={
                                  event.triggered_by === "manual"
                                    ? "sh-activity-manual"
                                    : "sh-activity-origin"
                                }
                              >
                                {originLabel(event.triggered_by)}
                              </p>
                            </div>
                            <time
                              className="sh-activity-time"
                              {...(event.created_at
                                ? { dateTime: event.created_at }
                                : {})}
                            >
                              {dateText(event.created_at, "UTC")}
                            </time>
                          </article>
                        );
                      })}
                    </div>
                  </>
                )}
              </div>
            </section>
          </>
        )
      )}
    </div>
  );
}
