import { useState } from "react";
import type { Graph, GraphPage } from "../../api/owner";
import type { createRoutineClient } from "./client";
import { formatNextRun } from "./timingDisplay";

type View = { scope: AbortSignal; graph: Graph; page: GraphPage };

export function GraphHistoryPanel({ client, scheduleId, signal, onError }: {
  client: ReturnType<typeof createRoutineClient>;
  scheduleId: number;
  signal: AbortSignal;
  onError: (error: unknown) => void;
}) {
  const [loaded, setLoaded] = useState<View>();
  const [pending, setPending] = useState<AbortSignal>();
  const [failure, setFailure] = useState<AbortSignal>();
  const current = loaded?.scope === signal && !signal.aborted ? loaded : undefined;
  const busy = pending === signal;

  async function read(previous?: View) {
    setPending(signal);
    setFailure(undefined);
    try {
      const graph = previous?.graph ?? await client.graph(scheduleId, signal);
      const cursor = previous?.page.next_cursor;
      const page = await client.graphHistory({
        graph_ref: graph.graph_ref, ...(cursor ? { cursor } : {}),
      }, signal);
      if (!signal.aborted) setLoaded({
        scope: signal, graph,
        page: { ...page, items: [...(previous?.page.items ?? []), ...page.items] },
      });
    } catch (error) {
      if (!signal.aborted) {
        setFailure(signal);
        onError(error);
      }
    } finally {
      if (!signal.aborted) setPending(undefined);
    }
  }

  return (
    <div>
      <button type="button" className="sh-button-secondary" disabled={busy}
        aria-expanded={!!current}
        onClick={() => {
          if (current) {
            setLoaded(undefined);
            setFailure(undefined);
          } else void read();
        }}>
        {current ? "Hide dependencies" : "Show dependencies"}
      </button>
      {busy && <p role="status">Loading scheduled runs…</p>}
      {failure === signal && <p role="alert">Couldn’t load the scheduled runs. Try again.</p>}
      {current && (
        <section aria-label="Scheduled graph runs">
          <p>Each step waits for all its dependencies to finish successfully in the same scheduled run.
            Run now only runs the anchor.</p>
          <ul>
            {current.graph.members.map((member) => (
              <li key={member.node_id}>
                Step {member.node_id} · {member.actions.join(" → ")}
                {member.anchor && " (anchor)"}
                {!member.routine_ref && " (removed)"}
                {member.depends_on.length > 0 && " · waits for " + member.depends_on.join(", ")}
              </li>
            ))}
          </ul>
          {current.page.items.length === 0 && <p>No scheduled graph runs yet.</p>}
          {current.page.items.map((run) => (
            <div key={run.scheduled_for}>
              <strong>{formatNextRun(run.scheduled_for)} · {run.state}</strong>
              <ul>{run.nodes.map((node) => (
                <li key={node.node_id}>
                  Step {node.node_id} · {node.state}
                  {node.reason && " · " + node.reason.replaceAll("_", " ")}
                </li>
              ))}</ul>
            </div>
          ))}
          {current.page.next_cursor && (
            <button type="button" className="sh-button-secondary" disabled={busy}
              onClick={() => void read(current)}>Load older runs</button>
          )}
        </section>
      )}
    </div>
  );
}
