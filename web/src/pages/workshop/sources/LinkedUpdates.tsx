import { useTasks } from "../../../components/tasks/TaskPanel";
import { Button } from "../../../components/ui/controls";
import type { WorkshopController } from "../core/controller";
import { useWorkshop } from "../workspace";
import { Continuations, SourceActor } from "./hooks";
import { hasStepLabels, stepEffect, stepLabels, type StepSelection } from "./linked-review";

export function LinkedUpdates({ controller: c }: { controller: WorkshopController }) {
  const { retainedSourceWork, sourceError, sourceHandoff } = useWorkshop(c);
  const tasks = useTasks();
  const items = retainedSourceWork.filter((item) => item.status !== "complete");
  if (!items.length && !sourceError && !sourceHandoff) return null;

  function openReview(trigger: HTMLElement, title: string, selection: StepSelection) {
    if (!c.accessConfirmed()) return;
    // Task IDs can be original request keys. Keep them out of the DOM and URLs.
    void tasks.openTask({
      id: `${c.identityKey}-linked-review-${selection.targetOperationId}`,
      title,
      trigger,
      fallback: trigger.closest(".sh-task-panel")?.querySelector("h2") ?? null,
      content: (
        <SourceActor controller={c}>
          <Continuations controller={c} selection={selection} />
        </SourceActor>
      ),
    }, "push");
  }

  return (
    <section className="sh-sources-stack" aria-labelledby="workshop-retained-sources-heading">
      <h3 id="workshop-retained-sources-heading">Linked updates</h3>
      {sourceError && <p role="status">{sourceError}</p>}
      <ul className="sh-sources-list" aria-live="polite" aria-atomic="true">
        {items.map((item) => {
          const { targetOperationId, id, operationId } = item;
          // Retained work also lists kinds that have no focused review.
          const title = hasStepLabels(item.kind) ? stepLabels[item.kind].review : null;
          return (
            <li className="sh-sources-card" key={id}>
              <span>
                {item.summary ?? <>{item.label} · {item.source?.name ?? "This playlist"} · {item.status.replaceAll("_", " ")}</>}
              </span>
              {targetOperationId ? (
                <small>
                  Save #{targetOperationId}
                  {item.operationId && ` · Linked operation #${item.operationId}`}
                </small>
              ) : item.operationId && <small>Operation #{item.operationId}</small>}
              {targetOperationId && title && (
                <Button
                  variant="secondary"
                  onClick={(e) => openReview(e.currentTarget, title, { targetOperationId, id, operationId })}
                >
                  {title}
                </Button>
              )}
            </li>
          );
        })}
      </ul>
      <p>Reviewing leaves your draft and Spotify unchanged. Discarding a draft cannot cancel a submitted update.</p>
      {sourceHandoff && (
        <>
          <p>Continue only the linked steps approved with save #{sourceHandoff.operationId}.</p>
          <ul>
            {sourceHandoff.sourceReview.tasks.map(task => <li key={task.id}>{stepEffect(task)}</li>)}
          </ul>
          <Button
            variant="secondary"
            disabled={!c.permission("pause").allowed}
            onClick={() => c.retrySourceHandoff()}
          >
            {sourceHandoff.recovered ? "Reopen linked steps" : "Continue reviewed updates"}
          </Button>
        </>
      )}
    </section>
  );
}
