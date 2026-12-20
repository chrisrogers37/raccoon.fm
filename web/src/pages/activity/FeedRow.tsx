import { useEffect, useRef } from "react";
import { Link } from "react-router";
import type { FeedEntry } from "../../api/contracts";
import { ExecutionDetails } from "../../components/results/ExecutionDetails";
import { HistoricalOperationRestoration } from "../../components/results/OperationRestoration";
import { SourceTasks } from "./SourceTasks";
import { attentionLabels } from "./feed";
import { canOpenOperation } from "../../operations/domain-evidence";
import { dateText, exactDetail, originLabel, playlistHref, runTitle } from "./model";

export function FeedRow({
  entry,
  actor,
  selected = false,
}: {
  entry: FeedEntry;
  actor: string;
  selected?: boolean;
}) {
  const row = useRef<HTMLElement>(null);
  const details = useRef<HTMLDetailsElement>(null);
  const { run, href, activity } = entry;
  const operationId = run?.id ?? entry.operation_id;
  const detail = run && exactDetail(run);
  const target = detail?.resource_ids?.target;
  const reviewHref = (entry.type === "routine_partial" || entry.type === "routine_unverified") &&
    run?.schedule_id && target && /^[A-Za-z0-9]{22}$/u.test(target) ? playlistHref(target) : null;
  const destination =
    run?.schedule_name ||
    activity?.playlist_name ||
    (href?.startsWith("/settings")
      ? "Open Settings"
      : href?.startsWith("/setup/")
        ? "Repair connection"
        : "View details");
  const origin = entry.triggered_by ?? (activity ?? run)?.triggered_by;
  useEffect(() => {
    if (selected) {
      row.current?.focus({ preventScroll: true });
      row.current?.scrollIntoView({ block: "start" });
    }
  }, [selected, entry.id]);
  return (
    <article
      ref={row}
      tabIndex={-1}
      id={
        entry.state
          ? `entry-${entry.id}`
          : run
            ? `run-${run.id}`
            : activity
              ? `event-${activity.id}`
              : `entry-${entry.id}`
      }
      className={`sh-activity-row ${run ? "sh-activity-run" : "sh-activity-event"}`}
    >
      <div className="sh-activity-event-body">
        <h3 className="sh-result-heading">{entry.title}</h3>
        {entry.state && (
          <p className="sh-badge">{attentionLabels[entry.state]}</p>
        )}
        {entry.description !== entry.title &&
          entry.description !== run?.scheduled_skip?.reason && (
            <p>{entry.description}</p>
          )}
        <time className="sh-result-time" dateTime={entry.occurred_at}>
          {dateText(entry.occurred_at, run?.starter_timezone)}
        </time>
        {!href && run?.schedule_name && <p>{run.schedule_name}</p>}
        {href && (
          <p>
            <Link className="sh-activity-link" to={href}>
              {destination}
            </Link>
          </p>
        )}
        {reviewHref && (
          <p>
            <Link className="sh-activity-link" to={reviewHref}>
              Review playlist in Workshop
            </Link>
          </p>
        )}
        {(activity || operationId !== undefined || origin) && (
          <p className="sh-activity-origin">{originLabel(origin ?? null)}</p>
        )}
        <Link
          className="sh-activity-link sh-caption"
          to={`#entry-${entry.id}`}
          onClick={() => {
            if (selected && details.current) {
              details.current.open = true;
              row.current?.focus();
            }
          }}
        >
          {run ? `Link to run #${run.id}` : "Link to activity"}
        </Link>
      </div>
      {operationId !== undefined && (
        <div className="sh-activity-result">
          {run && (
            <>
              <p className="sh-result-heading">{runTitle(run)}</p>
              {run.scheduled_skip ? (
                <p>{run.scheduled_skip.reason}</p>
              ) : detail ? (
                <details ref={details} open={selected}>
                  <summary>
                    Run details <span className="sr-only">#{run.id}</span>
                  </summary>
                  <ExecutionDetails detail={detail} />
                </details>
              ) : (
                <p className="sh-result-unavailable">
                  Step details unavailable
                </p>
              )}
            </>
          )}
          {entry.source_tasks && <SourceTasks key={operationId} operationId={operationId} />}
          {(run ? canOpenOperation(run) : entry.operation_available !== false) && (
            <HistoricalOperationRestoration operationId={operationId} actor={actor} />
          )}
        </div>
      )}
      {selected && entry.history.length > 0 && (
        <section aria-label="Activity history">
          <h3 className="sh-result-heading">History</h3>
          <ol>
            {entry.history.map((event, index) => (
              <li key={index}>
                <time dateTime={event.occurred_at}>
                  {dateText(event.occurred_at)}
                </time>{" "}
                {event.description}
              </li>
            ))}
          </ol>
        </section>
      )}
    </article>
  );
}
