import type { CheckpointSourceState } from "../CheckpointRecovery";
import { useEffect } from "react";
import type {ReactNode} from 'react';
import { TaskProvider } from "../../../components/tasks/TaskPanel";
import { useWorkshopEntryController, WorkshopPage } from "../WorkshopPage";
import type { WorkshopController } from "../core/controller";
import { useWorkshop, type WorkshopTool } from "../workspace";
import { AlgorithmTool, QuickShuffle } from "./AlgorithmTool";
import { LocksTool, LockRowAction } from "./LocksTool";
import { CatalogTool, ExternalTool } from "./SearchTools";
import { SnapshotsTool } from "./SnapshotsTool";
import { OverviewTool } from "./OverviewTool";
import { DetailsTool } from "./DetailsTool";
import { getToolsController } from "./controller";
import { useTools, ToolFeedback } from "./hooks";
import { Button } from "../../../components/ui/controls";
import "./tools.css";
export const workshopTools: readonly WorkshopTool[] = [
  {
    id: "overview",
    title: "Playlist overview",
    render: (context) => <OverviewTool {...context} />,
  },
  {
    id: "algorithms",
    title: "Shuffle options",
    quickAction: context => <QuickShuffle {...context} />,
    render: (context) => <AlgorithmTool {...context} />,
  },
  {
    id: "locks",
    title: "Track locks",
    render: (context) => <LocksTool {...context} />,
    rowActions: (context, occurrence) => (
      <LockRowAction context={context} occurrence={occurrence} />
    ),
  },
  {
    id: "catalog",
    title: "Add tracks",
    render: (context) => <CatalogTool {...context} />,
  },
  {
    id: "external",
    title: "Import playlist",
    render: (context) => <ExternalTool {...context} />,
  },
  {
    id: "snapshots",
    title: "Snapshots",
    render: (context) => <SnapshotsTool {...context} />,
  },
  {
    id: "details",
    title: "Playlist details",
    render: (context) => <DetailsTool {...context} />,
  },
];
function LockBootstrapNotice({
  controller,
}: {
  controller: WorkshopController;
}) {
  const { t, state } = useTools(controller);
  return state.locks.phase === "error" &&
    controller.permission("snapshot-read").allowed ? (
    <div className="sh-container sh-tools-bootstrap">
      <ToolFeedback value={state.locks} id="locks-bootstrap" />
      <Button
        variant="secondary"
        onClick={() => {
          void t.loadLocks();
        }}
      >
        Retry active lock read
      </Button>
    </div>
  ) : null;
}
export function ToolsWorkshopPage({
  controller,
  tools = workshopTools,
  children,
  checkpointSources,
}: {
  controller: WorkshopController;
  tools?: readonly WorkshopTool[];
  children?: ReactNode;
  checkpointSources?: CheckpointSourceState | undefined;
}) {
  const failed = useWorkshop(controller).phase === "error";
  useEffect(() => {
    if (controller.getSnapshot().phase !== "error")
      void getToolsController(controller).initialize();
  }, [controller, failed]);
  return (
    <>
      <LockBootstrapNotice controller={controller} />
      <WorkshopPage controller={controller} tools={tools} checkpointSources={checkpointSources ?? "ready"}>{children}</WorkshopPage>
    </>
  );
}
export function ToolsWorkshopEntry() {
  const controller = useWorkshopEntryController();
  return controller ? (
    <TaskProvider key={controller.identityKey}>
      <ToolsWorkshopPage controller={controller} />
    </TaskProvider>
  ) : null;
}
