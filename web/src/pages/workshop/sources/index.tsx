import { useEffect, useRef, useState } from "react";
import { Link, useLocation, useSearchParams } from "react-router";
import { useWorkshopEntryController } from "../WorkshopPage";
import { RetainedRestorationTasks } from "../../../components/results/OperationRestoration";
import { Button } from "../../../components/ui/controls";
import { TaskProvider, useTasks } from "../../../components/tasks/TaskPanel";
import { useRetry } from "../tools/hooks";
import { ToolsWorkshopPage, workshopTools } from "../tools";
import type { CheckpointSourceState } from "../CheckpointRecovery";
import type { WorkshopController } from "../core/controller";
import type { WorkshopTool } from "../workspace";
import { useWorkshop, useWorkshopWorkspace } from "../workspace";
import { getSourcesController } from "./controller";
import type { SourcesController } from "./controller";
import { InboxPanel } from "./InboxPanel";
import { ArchivePanel } from "./ArchivePanel";
import { RoutinesPanel } from "./RoutinesPanel";
import { SourceSetupPanel } from "./SourceSetupPanel";
import { ArchiveSetupPanel } from "./ArchiveSetupPanel";
import { useSources, SourceActor, SourceAnnouncements } from "./hooks";
import "./sources.css";
export const sourceTools: readonly WorkshopTool[] = [
  {
    id: "sources",
    title: "Inbox",
    render: (context) => <InboxPanel {...context} />,
  },
  {
    id: "archive",
    title: "Archive",
    render: (context) => <ArchivePanel {...context} />,
  },
  {
    id: "routines",
    title: "Routines",
    render: (context) => <RoutinesPanel {...context} />,
  },
];
export const allWorkshopTools: readonly WorkshopTool[] = [
  ...workshopTools,
  ...sourceTools,
];
function SourceBootstrap({
  controller: c,
}: {
  controller: WorkshopController;
}) {
  const { t, state } = useSources(c),
    wait = useRetry(state.retryUntil);
  return state.pair.phase === "error" ? (
    <div className="sh-container sh-sources-bootstrap">
      <p>{state.pair.error}</p>
      <Button
        variant="secondary"
        aria-disabled={wait > 0}
        onClick={() => {
          void t.loadPair();
        }}
      >
        Retry archive settings read
      </Button>
    </div>
  ) : null;
}
function SetupDeepLink({ kind }: { kind: string }) {
  const context = useWorkshopWorkspace(),
    c = context.controller,
    tasks = useTasks(),
    opened = useRef(false),
    { workshop } = useSources(c);
  useEffect(() => {
    if (
      opened.current ||
      workshop.phase !== "ready" ||
      !c.permission("pause").allowed
    )
      return;
    const frame = requestAnimationFrame(() => {
      opened.current = true;
      const trigger = document.querySelector<HTMLElement>(
          "[data-workshop-tools]",
        ),
        fallback = document.querySelector<HTMLElement>("#main-content h1");
      void tasks.openTask(
        {
          id: `${c.actor}:${c.playlistId}:setup-link`,
          title: kind === "raids" ? "Source setup" : "Archive setup",
          content: (
            <SourceActor controller={c}>
              {kind === "raids" ? (
                <SourceSetupPanel {...context} />
              ) : (
                <ArchiveSetupPanel {...context} />
              )}
            </SourceActor>
          ),
          trigger,
          fallback,
          scrollKey: `${c.actor}:${c.playlistId}:setup-link`,
        },
        "push",
      );
    });
    return () => cancelAnimationFrame(frame);
  }, [context, c, kind, tasks, workshop.phase]);
  return null;
}
function InboxDeepLink() {
  const { controller, openTool } = useWorkshopWorkspace(),
    workshop = useWorkshop(controller),
    opened = useRef(false);
  useEffect(() => {
    if (
      opened.current ||
      workshop.context?.playlist.id !== controller.playlistId ||
      !controller.permission("pause").allowed
    )
      return;
    const frame = requestAnimationFrame(() => {
      opened.current = true;
      openTool("sources");
    });
    return () => cancelAnimationFrame(frame);
  }, [controller, openTool, workshop.context]);
  if (workshop.phase !== "error") return null;
  return (
    <div className="sh-container">
      <p>Requested playlist: {controller.playlistId}</p>
      <Link className="sh-button-secondary" to="/inbox">Back to New finds</Link>
    </div>
  );
}
function CombinedPage({
  controller: c,
  inbox = false,
}: {
  controller: WorkshopController;
  inbox?: boolean;
}) {
  useWorkshop(c);
  const accessConfirmed = c.accessConfirmed();
  const [source, setSource] = useState<SourcesController | null>(null),
    [sourceState, setSourceState] = useState<CheckpointSourceState>("loading"),
    [query] = useSearchParams();
  useEffect(() => {
    const value = getSourcesController(c);
    setSource(value);
    const syncSourceState = () => {
      const { pair, status, pending } = value.getSnapshot();
      const phases = [pair.phase, status.phase, pending.phase];
      setSourceState(phases.includes("error") ? "error" : phases.every(phase => phase === "ready") ? "ready" : "loading");
    };
    const unsubscribe = value.subscribe(syncSourceState);
    void value.initialize({ inboxHandoff: inbox }).then(syncSourceState);
    return () => { unsubscribe(); };
  }, [c, inbox]);
  const setup = query.get("setup");
  return source ? (
    <>
      {accessConfirmed && <SourceAnnouncements controller={c} />}
      {accessConfirmed && <SourceBootstrap controller={c} />}
      <ToolsWorkshopPage controller={c} tools={allWorkshopTools} checkpointSources={sourceState}>
        {accessConfirmed && <RetainedRestorationTasks />}
        {inbox && <InboxDeepLink />}
        {!inbox && setup && ["raids", "archive", "rotation"].includes(setup) && (
          <SetupDeepLink kind={setup} />
        )}
      </ToolsWorkshopPage>
    </>
  ) : (
    <p className="sh-container" role="status">
      Loading source settings…
    </p>
  );
}
export function SourcesWorkshopEntry() {
  const controller = useWorkshopEntryController(),
    location = useLocation(),
    [query] = useSearchParams(),
    intents = query.getAll("tool"),
    inbox = intents.length === 1 && intents[0] === "inbox";
  if (!controller) return null;
  return (
    <TaskProvider key={JSON.stringify([controller.identityKey, inbox && location.key])}>
      <CombinedPage controller={controller} inbox={inbox} />
    </TaskProvider>
  );
}
