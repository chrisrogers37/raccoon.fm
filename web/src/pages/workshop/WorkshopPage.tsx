import type { MouseEvent, ReactNode } from "react";
import {
  Fragment,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Link, useLocation, useParams } from "react-router";
import { ApiRequestError } from "../../api/errors";
import { useServices, useSession } from "../../auth/SessionProvider";
import { useAnnouncer } from "../../a11y/Announcer";
import { Button } from "../../components/ui/controls";
import { State } from "../../components/ui/States";
import {
  TaskProvider,
  useTasks,
  Workspace,
} from "../../components/tasks/TaskPanel";
import { useConfirm } from "../../components/tasks/ConfirmDialog";
import { useNavigationBlocker } from "../../navigation/NavigationGuard";
import { heldPlaylist } from "../activity/model";
import { useClock } from "../library/hooks";
import { editName } from "./core/draft-history";
import { receiptNeedsAttention } from "./core/permissions";
import { getWorkshopController } from "./core/controller";
import type { WorkshopController } from "./core/controller";
import type { ReviewedAction, ToolId } from "./core/types";
import { useWorkshop, WorkshopWorkspaceContext } from "./workspace";
import type { WorkshopTool, WorkshopToolContext } from "./workspace";
import { EditHistory, useEditShortcuts } from "./EditHistory";
import { TrackList } from "./TrackList";
import {
  ReviewPanel,
  ActorTask,
  type PlaylistDestination,
  type ReviewIntent,
} from "./ReviewPanel";
import { NamedDrafts } from "./NamedDrafts";
import { HoldPage, HoldReviewLink, PlaylistHold } from "./PlaylistHold";
import { PlaylistPicker } from "./PlaylistPicker";
import { CheckpointPreference, CheckpointRecovery, type CheckpointSourceState } from "./CheckpointRecovery";
import { useDraftDecision } from "./DraftDecision";
import type { OverviewView } from "./tools/overview-view";
import "./workshop.css";
const noTools: readonly WorkshopTool[] = [];
export function useWorkshopEntryController() {
  const { playlistId } = useParams(),
    { api, session: store } = useServices(),
    session = useSession(),
    last = useRef<WorkshopController | null>(null);
  const controller =
    playlistId &&
    session.status === "ready" &&
    session.session.signed_in &&
    session.session.setup.spotify_connected
      ? getWorkshopController(api, store, session.session.user.id, playlistId)
      : null;
  useLayoutEffect(() => {
    if (session.status !== "pending") last.current = controller;
  }, [session.status, controller]);
  // AuthGuard hides the entry during refresh. Keep its bootstrap mounted for this target.
  if (
    session.status === "pending" &&
    last.current?.api === api &&
    last.current.playlistId === playlistId
  )
    return last.current;
  return controller;
}
export function WorkshopEntry({
  tools = noTools,
}: {
  tools?: readonly WorkshopTool[];
}) {
  const controller = useWorkshopEntryController();
  return controller ? (
    <TaskProvider key={controller.identityKey}>
      <WorkshopPage controller={controller} tools={tools} />
    </TaskProvider>
  ) : null;
}
export function WorkshopHub() {
  const { api } = useServices(),
    s = useSession();
  const { hash, key } = useLocation();
  const pickerScope = s.status === "ready" && s.session.signed_in
    ? JSON.stringify([s.session.user.id, s.session.workspace.id])
    : null;
  if (pickerScope && hash.startsWith("#hold=")) {
    return <HoldReviewLink key={pickerScope + hash} ticket={hash.slice(6)} />;
  }
  const held = heldPlaylist(hash);
  if (pickerScope && held) return <HoldPage key={pickerScope + hash} target={held} />;
  return (
    <div className="sh-container sh-workshop-hub">
      <h1 className="sh-heading">Workshop</h1>
      <p>
        Choose a playlist to arrange its draft and review changes before saving.
      </p>
      {pickerScope && (
        <PlaylistPicker
          api={api}
          key={pickerScope}
          actor={pickerScope}
          visit={key + hash}
        />
      )}
    </div>
  );
}
export function WorkshopPage({
  controller: c,
  tools = noTools,
  children,
  checkpointSources = "ready",
}: {
  controller: WorkshopController;
  tools?: readonly WorkshopTool[];
  children?: ReactNode;
  checkpointSources?: CheckpointSourceState;
}) {
  const s = useWorkshop(c),
    now = useClock(s.retryUntil),
    tasks = useTasks(),
    { confirm } = useConfirm(),
    announce = useAnnouncer(),
    heading = useRef<HTMLHeadingElement>(null),
    toolsButton = useRef<HTMLButtonElement>(null),
    status = useRef<HTMLParagraphElement>(null),
    undoButton = useRef<HTMLButtonElement>(null),
    redoButton = useRef<HTMLButtonElement>(null),
    decision = useDraftDecision(),
    notice = useRef(""),
    events = useRef(0);
  // Reload may reuse an occurrence key for a different saved copy.
  const ignored = useMemo(() => new Set<string>(), [s.baseline]);
  const [lastInspection, setOverviewReturn] = useState<{
    baseline: typeof s.baseline;
    view: OverviewView;
    rowKey: string | null;
  } | null>(null);
  const overviewReturn = lastInspection?.baseline === s.baseline ? lastInspection : null;
  const [jump, setJump] = useState<{
    key: string; view: OverviewView; baseline: typeof s.baseline; nearby: (string | undefined)[];
  } | null>(null);
  const taskId = (id: ToolId | "tools") => `workshop-${c.actor}-${c.playlistId}-${id}`;
  const panelStack = useRef<typeof tasks.stack | null>(tasks.stack);
  useLayoutEffect(() => {
    panelStack.current = tasks.stack;
    return () => { panelStack.current = null; };
  }, [tasks.stack]);
  const switchDestination = useRef<PlaylistDestination | null>(null);
  const parkedRevision = useRef<number | null>(null);
  const reviewedDestination = useRef<{
    reviewId: number;
    playlist: PlaylistDestination;
  } | null>(null);
  const totalTime = useMemo(() => {
    let ms = 0;
    for (const row of s.working) {
      if (row.track.duration_ms == null) return null;
      ms += row.track.duration_ms;
    }
    const minutes = Math.floor(ms / 60000);
    if (!s.working.length) return null;
    if (minutes < 1) return Math.floor(ms / 1000) + " sec";
    return (
      (minutes >= 60 ? Math.floor(minutes / 60) + " hr " : "") +
      (minutes % 60) +
      " min"
    );
  }, [s.working]);
  const handlers = useRef<{
    review: (destination?: PlaylistDestination) => Promise<void>;
    openResults: () => void;
    ask: typeof decision.ask;
  }>({ review: async () => {}, openResults: () => {}, ask: decision.ask });
  const accessConfirmed = c.accessConfirmed();
  // A removal that is still being checked isn’t part of the draft yet, and would be lost by leaving.
  const unsaved = () => c.hasDraft() || c.getSnapshot().removing > 0;
  const Layout = accessConfirmed ? Workspace : Fragment;
  useEffect(() => {
    if (c.getSnapshot().phase === "idle") void c.load();
    return () => {
      const revision = parkedRevision.current;
      parkedRevision.current = null;
      if (revision !== null) c.parkCoveredDraft(revision);
      c.clearSelection();
      c.clearOrderUndo();
    };
  }, [c]);
  useEffect(() => {
    if (!accessConfirmed) decision.cancel();
  }, [accessConfirmed]);
  function openIntent(
    intent: ReviewIntent,
    trigger: HTMLElement | null = toolsButton.current,
    mode: "replace" | "push" = "replace",
  ) {
    if (!c.accessConfirmed()) return;
    const id = JSON.stringify([
      c.identityKey,
      intent.mode,
      "reviewId" in intent ? intent.reviewId : null,
    ]);
    const original = intent.mode === "review" ? c.getSnapshot().review : null;
    if (tasks.stack.at(-1)?.id === id) {
      document
        .querySelector<HTMLElement>(".sh-task-panel:not([hidden]) h2")
        ?.focus();
      return;
    }
    void tasks.openTask(
      {
        id,
        title:
          intent.mode === "compare"
            ? "Compare draft with Spotify"
            : intent.mode === "result"
              ? "Save result"
              : intent.mode === "error"
                ? "Review unavailable"
                : "Review changes",
        trigger,
        fallback: heading.current,
        content: (
          <ReviewPanel
            controller={c}
            taskId={id}
            intent={intent}
            openCompare={(button) =>
              openIntent({ mode: "compare" }, button, "push")
            }
            openResults={() => openResults(trigger)}
            review={async () => {
              if (original?.kind === "snapshot_restore") openTool("snapshots");
              else if (original?.kind === "privacy") openTool("details");
              else await review(intent.destination);
            }}
            retryLabel={
              original?.kind === "snapshot_restore" ? "Return to snapshots" :
                original?.kind === "privacy" ? "Return to playlist details" : "Review again"
            }
            openTool={openTool}
          />
        ),
      },
      mode,
    );
  }
  function openCompare() {
    openIntent({ mode: "compare" });
  }
  function openResults(trigger: HTMLElement | null = toolsButton.current) {
    const receipt = c.getSnapshot().receipt;
    const reviewId = receipt?.review.id ?? null;
    const selection = reviewedDestination.current;
    openIntent(
      {
        mode: "result",
        reviewId,
        saveId: receipt?.review.kind === "commit" ? receipt.operationId : null,
        destination:
          selection?.reviewId === reviewId ? selection.playlist : undefined,
      },
      trigger,
    );
  }
  function openReview(r: ReviewedAction) {
    openIntent({ mode: "review", reviewId: r.id });
  }
  function stepOrderHistory(direction: "undo" | "redo") {
    const startingPanel = panelStack.current;
    const startingFocus = document.activeElement;
    if (!(direction === "undo" ? c.undoOrder() : c.redoOrder())) return;
    requestAnimationFrame(() => {
      const footer = status.current?.closest("footer");
      const active = document.activeElement;
      if (
        !footer ||
        footer.closest("[hidden],[inert]") ||
        panelStack.current !== startingPanel ||
        document.querySelector("dialog:modal") ||
        active?.closest('.sh-task-panel,[role="dialog"]') ||
        (active !== document.body && active !== startingFocus)
      )
        return;
      // Focus outside the footer stays put. When the step removed its row, the
      // body has it, and the footer takes over.
      if (active !== document.body && !footer.contains(active)) return;

      const songControl = footer.querySelector<HTMLElement>(
        '.sh-workshop-selection [data-group-move]:enabled, .sh-workshop-selection:not(.sh-group-actions) button:enabled:not([aria-disabled="true"])',
      );
      const historyControl =
        direction === "undo"
          ? undoButton.current ?? redoButton.current
          : redoButton.current ?? undoButton.current;
      (songControl ?? historyControl ?? status.current)?.focus({
        preventScroll: true,
      });
    });
  }
  useEditShortcuts((direction) => {
    const footer = status.current?.closest("footer");
    // A full-width panel hides the draft it would change.
    if (footer && !footer.closest("[hidden],[inert]")) stepOrderHistory(direction);
  });
  function openEditHistory(trigger: HTMLElement) {
    void tasks.openTask({
      id: `workshop-${c.actor}-${c.playlistId}-edits`,
      title: "Edit history",
      trigger,
      fallback: heading.current,
      content: (
        <ActorTask actor={c.actor}>
          <EditHistory controller={c} />
        </ActorTask>
      ),
    });
  }
  async function review(destination?: PlaylistDestination) {
    const startingPanel = panelStack.current;
    const active = document.activeElement;
    const trigger =
      active instanceof HTMLElement &&
      active.closest(".sh-workshop-draft-footer")
        ? active
        : toolsButton.current;
    try {
      const r = await c.prepareReview();
      if (!startingPanel || panelStack.current !== startingPanel) return;
      reviewedDestination.current = destination
        ? { reviewId: r.id, playlist: destination }
        : null;
      const selected = document.querySelector<HTMLElement>(
        "[data-occurrence][data-selected] [data-row-actions]",
      );
      openIntent({ mode: "review", reviewId: r.id, destination }, selected ?? trigger);
    } catch (e) {
      if (!c.accessConfirmed() || !startingPanel || panelStack.current !== startingPanel) return;
      announce(
        e instanceof Error ? e.message : "The draft could not be reviewed.",
        `workshop-review-error-${++events.current}`,
      );
      openIntent(
        {
          mode: "error",
          message:
            e instanceof Error ? e.message : "The draft could not be reviewed.",
          destination,
        },
        trigger,
      );
    }
  }
  function choosePlaylist(
    event: MouseEvent<HTMLAnchorElement>,
    { id, name }: PlaylistDestination,
  ) {
    if (
      event.defaultPrevented ||
      event.button !== 0 ||
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey ||
      !c.accessConfirmed() ||
      !unsaved() ||
      c.hasUnresolvedReceipt() ||
      c.hasRetainedSourceWork()
    )
      return;
    event.currentTarget.focus({ preventScroll: true });
    switchDestination.current = { id, name };
  }
  handlers.current = { review, openResults, ask: decision.ask };
  const resolveDraft = useCallback(
    async (action: string, destination?: PlaylistDestination) => {
      if (!c.accessConfirmed() || !c.hasDraft()) return true;
      const choice = await handlers.current.ask(action);
      if (destination && (!c.accessConfirmed() || c.hasUnresolvedReceipt() || c.hasRetainedSourceWork()))
        return false;
      if (choice === "review") {
        await handlers.current.review(destination);
        return false;
      }
      return choice === "discard" && c.discardLocal();
    },
    [c],
  );
  const navigateDecision = useCallback(async () => {
    const destination = switchDestination.current ?? undefined;
    switchDestination.current = null;
    parkedRevision.current = null;
    if (!c.accessConfirmed()) return true;
    const removal = await c.removalOutcome();
    // Nothing covers the page during that wait, and a playlist tapped meanwhile doesn’t count.
    switchDestination.current = null;
    // Once a removal has landed it is part of the draft, which decides below.
    if (removal !== "landed" && !(await confirm({
      title: "Leave this page?",
      message: removal === "failed"
        ? "The last removal from your draft didn’t go through. The draft is as it was before."
        : "The removal from your draft isn’t finished yet. If you leave now, it won’t happen.",
      confirmLabel: "Leave page",
      cancelLabel: "Stay",
      danger: true,
    }))) return false;
    if (!c.accessConfirmed()) return true;
    if (c.hasUnresolvedReceipt() || c.hasRetainedSourceWork()) {
      const choice = await handlers.current.ask("leave this playlist", true);
      if (choice === "review") handlers.current.openResults();
      return choice === "discard";
    }
    const revision = c.getSnapshot().revision;
    if (await c.checkpoints.canLeave(revision)) {
      parkedRevision.current = revision;
      return true;
    }
    return resolveDraft(destination ? "switch playlists" : "leave this playlist", destination);
  }, [c, confirm, resolveDraft]);
  useNavigationBlocker(
    `workshop-${c.identityKey}`,
    accessConfirmed && (unsaved() || c.hasRetainedWork()),
    "This Workshop has a local draft or an operation needing review.",
    navigateDecision,
  );
  useEffect(() => {
    if (accessConfirmed && s.notice && notice.current !== s.notice) {
      notice.current = s.notice;
      announce(s.notice, `workshop-notice-${++events.current}`);
    }
  }, [accessConfirmed, s.notice, announce]);
  const toolContext: WorkshopToolContext = {
    controller: c,
    openReview,
    openCompare,
    resolveDraft,
    openTool,
    fallback: heading.current,
  };
  function openTool(
    id: ToolId,
    trigger: HTMLElement | null = toolsButton.current,
    mode: "push" | "replace" = "replace",
    resume: OverviewView | null = null,
  ) {
    const tool = tools.find((t) => t.id === id);
    if (!tool) return;
    const context = id === "overview"
      ? { ...toolContext, overview: { baseline: s.baseline, ignored, resume, showOccurrence: showOverviewOccurrence } }
      : toolContext;
    void tasks.openTask(
      {
        id: taskId(id),
        // Overview reveals the resumed control itself. Fresh opens start at the summary.
        ...(id !== "overview" && { scrollKey: `${c.actor}:${c.playlistId}:${id}` }),
        title: tool.title,
        trigger,
        fallback: heading.current,
        content: (
          <ActorTask actor={c.actor}>
            <WorkshopWorkspaceContext value={context}>
              {tool.render(context)}
            </WorkshopWorkspaceContext>
          </ActorTask>
        ),
      },
      mode,
    );
  }
  async function showOverviewOccurrence(key: string, view: OverviewView) {
    const entries = panelStack.current;
    if (!c.accessConfirmed() || entries?.at(-1)?.id !== taskId("overview")) return;
    const chooser = entries.length === 2 && entries[0]?.id === taskId("tools");
    if (!chooser && entries.length !== 1) return;
    const { working, baseline } = c.getSnapshot();
    if (baseline !== s.baseline) return;
    const index = working.findIndex((row) => row.key === key);
    if (index < 0 || !(await tasks.closeTask())) return;
    if (chooser) {
      const parent = panelStack.current?.at(-1)?.id;
      if (parent !== taskId("overview") && parent !== taskId("tools")) return;
      if (!(await tasks.closeTask())) return;
    }
    setJump({ key, view, baseline, nearby: [working[index + 1]?.key, working[index - 1]?.key] });
  }
  // A removal finishes after an async source check. Wait for React to restore
  // the editor before scheduling focus after the task host's scroll reset.
  useLayoutEffect(() => {
    if (!jump || tasks.active) return;
    const { key, view, baseline, nearby } = jump;
    const frame = requestAnimationFrame(() => {
      setJump(null);
      const primary = toolsButton.current?.closest(".sh-workshop-content");
      if (
        !c.accessConfirmed() ||
        panelStack.current?.length !== 0 ||
        !primary?.isConnected ||
        primary.closest("[hidden],[inert]") ||
        document.querySelector("dialog:modal")
      ) return;
      if (baseline !== c.getSnapshot().baseline) return;
      const candidates = [key, ...nearby];
      const row = candidates.map((candidate) => candidate && primary.querySelector(
        `[data-occurrence="${CSS.escape(candidate)}"]`,
      )).find(Boolean);
      const focus = (row && row.querySelector<HTMLElement>("[data-row-actions]")) ||
        primary.querySelector<HTMLElement>("#workshop-tracks-heading");
      focus?.focus({ preventScroll: true });
      if (row) row.scrollIntoView({ block: "center", behavior: "instant" });
      const actualKey = row ? row.getAttribute("data-occurrence") : null;
      setOverviewReturn({ baseline, view, rowKey: actualKey });
      const actualPosition = c.getSnapshot().working.findIndex((item) => item.key === actualKey) + 1;
      if (actualKey !== key) {
        announce(
          actualPosition
            ? `That track is no longer in the draft. Showing nearby track ${actualPosition}.`
            : "That track is no longer in the draft.",
          `workshop-inspect-${++events.current}`,
        );
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [jump, tasks.active, c, announce]);
  function returnToOverview(trigger: HTMLElement) {
    if (overviewReturn) openTool("overview", trigger, "replace", overviewReturn.view);
  }
  function openTools(trigger: HTMLElement) {
    const group = (ids: ToolId[]) =>
      ids.map((id) => {
        const tool = tools.find((t) => t.id === id);
        return (
          tool && (
            <Button
              key={id}
              variant="secondary"
              onClick={(e) => openTool(id, e.currentTarget, "push")}
            >
              {tool.title}
            </Button>
          )
        );
      });
    void tasks.openTask({
      id: taskId("tools"),
      scrollKey: `${c.actor}:${c.playlistId}:tools`,
      title: "Playlist tools",
      trigger,
      fallback: heading.current,
      content: (
        <ActorTask actor={c.actor}>
          <div className="sh-workshop-panel-stack sh-workshop-chooser">
            {tools.some((t) =>
              ["overview", "algorithms", "locks", "external"].includes(t.id),
            ) && (
              <section aria-label="Arrange">
                <h3>Arrange</h3>
                {group(["overview", "algorithms", "locks", "external"])}
              </section>
            )}
            {tools.some((t) =>
              ["sources", "archive", "routines"].includes(t.id),
            ) && (
              <section aria-label="Collect">
                <h3>Collect</h3>
                {group(["sources", "archive", "routines"])}
              </section>
            )}
            <section aria-label="History and settings">
              <h3>History and settings</h3>
              <Button
                variant="secondary"
                onClick={() =>
                  void tasks.openTask({
                    id: `workshop-drafts-${c.actor}-${c.playlistId}`,
                    scrollKey: `${c.actor}:${c.playlistId}:drafts`,
                    title: "Saved drafts",
                    trigger: toolsButton.current,
                    fallback: heading.current,
                    content: <NamedDrafts controller={c} />,
                  })
                }
              >
                Saved drafts
              </Button>
              <CheckpointPreference c={c} />
              <Button
                variant="secondary"
                onClick={() => {
                  openCompare();
                }}
              >
                Compare draft with Spotify
              </Button>

              <p className="sh-caption sh-text-muted">
                Read the latest Spotify order and see what differs. Nothing is
                saved.
              </p>
              {group(["snapshots", "details"])}
              <PlaylistHold
                playlistId={c.playlistId}
                refreshHolds={c.refreshPlaylistHolds}
              />
            </section>
          </div>
        </ActorTask>
      ),
    });
  }
  const ctx = s.context,
    receipt = s.receipt,
    attention = receiptNeedsAttention(receipt),
    busy =
      receipt &&
      (receipt.status === "submitting" || receipt.status === "accepted");
  const undoLabel =
    s.orderUndo && c.canUndoOrder()
      ? `Undo ${editName(s.orderUndo.kind)}`
      : null;
  const redoLabel =
    s.orderRedo && c.canRedoOrder() ? `Redo ${editName(s.orderRedo.kind)}` : null;
  return (
    <WorkshopWorkspaceContext value={toolContext}>
      <div className="sh-workshop-page">
        <Layout>
          <div className="sh-container sh-workshop-content">
            {s.phase === "loading" || s.phase === "idle" ? (
              <State heading="h1" kind="loading" title="Loading Workshop…" />
            ) : s.phase === "error" ? (
              <State
                heading="h1"
                kind="error"
                title={
                  s.error instanceof ApiRequestError && s.error.status === 404
                    ? "Playlist unavailable"
                    : "Workshop could not be loaded"
                }
                action={
                  <div className="sh-workshop-action-buttons">
                    <Button
                      disabled={now < s.retryUntil}
                      onClick={() => void c.load()}
                    >
                      Try again
                    </Button>
                    {s.error instanceof ApiRequestError &&
                      s.error.status === 404 && (
                        <Link className="sh-workshop-text" to="/workshop">
                          Choose another playlist
                        </Link>
                      )}
                  </div>
                }
              >
                {s.error?.message}
              </State>
            ) : (
              accessConfirmed &&
              ctx && (
                <>
                  <header className="sh-workshop-header">
                    <div className="sh-workshop-identity">
                      <h1 className="sh-heading" ref={heading} tabIndex={-1}>
                        {ctx.playlist.name}
                      </h1>
                      <div className="sh-workshop-links">
                        <span>
                          {s.working.length}{" "}
                          {s.working.length === 1 ? "track" : "tracks"}
                          {totalTime && (
                            <span className="sh-workshop-time">
                              {totalTime}
                            </span>
                          )}
                        </span>
                        <Button
                          variant="secondary"
                          onClick={(e) =>
                            void tasks.openTask({
                              id: `workshop-picker-${c.actor}`,
                              title: "Switch playlist",
                              trigger: e.currentTarget,
                              fallback: heading.current,
                              content: (
                                <ActorTask actor={c.actor}>
                                  <PlaylistPicker
                                    api={c.api}
                                    actor={JSON.stringify([
                                      c.actor,
                                      c.workspaceId,
                                    ])}
                                    current={c.playlistId}
                                    onChoose={choosePlaylist}
                                  />
                                </ActorTask>
                              ),
                            })
                          }
                        >
                          Switch playlist
                        </Button>
                        <a
                          className="sh-workshop-text"
                          href={`https://open.spotify.com/playlist/${ctx.playlist.id}`}
                          target="_blank"
                          rel="noopener noreferrer"
                        >
                          <span className="sh-workshop-open">
                            Open on&nbsp;
                          </span>
                          Spotify
                        </a>
                      </div>
                    </div>
                    <div className="sh-workshop-commands">
                      {tools.some((t) => t.id === "catalog") && (
                        <Button
                          variant="secondary"
                          onClick={(e) => openTool("catalog", e.currentTarget)}
                        >
                          Add tracks
                        </Button>
                      )}
                      {tools
                        .find((t) => t.id === "algorithms")
                        ?.quickAction?.(toolContext)}
                      <Button
                        ref={toolsButton}
                        data-workshop-tools
                        variant="secondary"
                        onClick={(e) => openTools(e.currentTarget)}
                      >
                        Playlist tools
                      </Button>
                    </div>
                  </header>
                  {!c.permission("review").allowed && !busy && !attention && (
                    <p role="status" className="sh-workshop-notice">
                      {c.permission("review").reason}
                    </p>
                  )}
                  {s.notice && (
                    <p
                      className={
                        s.notice ===
                        "Draft changes are local until you review and save."
                          ? "sh-workshop-hidden"
                          : "sh-workshop-notice"
                      }
                      role="status"
                    >
                      {s.notice}
                    </p>
                  )}
                  {c.grant && <CheckpointRecovery c={c} sourceState={checkpointSources} />}
                  <TrackList
                    controller={c}
                    rowReturn={overviewReturn?.rowKey ? {
                      key: overviewReturn.rowKey,
                      content: (
                        <Button
                          className="sh-overview-row-return"
                          variant="secondary"
                          onClick={(event) => returnToOverview(event.currentTarget)}
                        >
                          Return to overview
                        </Button>
                      ),
                    } : undefined}
                    renderActions={(row) =>
                      tools.map((tool) =>
                        tool.rowActions ? (
                          <Fragment key={tool.id}>
                            {tool.rowActions(toolContext, row)}
                          </Fragment>
                        ) : null,
                      )
                    }
                  >
                    <p ref={status} tabIndex={-1}>
                      <strong>
                        {attention
                          ? "Attention"
                          : busy
                            ? "Busy"
                            : c.hasRetainedSourceWork()
                              ? unsaved() ? "Draft changes · Linked update pending" : "Linked update pending"
                              : unsaved() ? "Draft changes" : "No unsaved changes"}
                      </strong>
                    </p>
                    {s.editHistory.labels.length > 0 && (
                      <button
                        type="button"
                        className="sh-workshop-text sh-workshop-history-open"
                        onClick={(event) => openEditHistory(event.currentTarget)}
                      >
                        Edit history
                      </button>
                    )}
                    <div className="sh-workshop-action-buttons">
                      {overviewReturn && tools.some((tool) => tool.id === "overview") && (
                        <Button
                          variant="secondary"
                          onClick={(event) => returnToOverview(event.currentTarget)}
                        >
                          Back to overview
                        </Button>
                      )}
                      {undoLabel && (
                        <Button
                          ref={undoButton}
                          variant="secondary"
                          aria-label={undoLabel}
                          aria-keyshortcuts="Control+Z Meta+Z"
                          title={undoLabel}
                          onClick={() => stepOrderHistory("undo")}
                        >
                          Undo
                        </Button>
                      )}
                      {redoLabel && (
                        <Button
                          ref={redoButton}
                          variant="secondary"
                          aria-label={redoLabel}
                          aria-keyshortcuts="Control+Shift+Z Meta+Shift+Z Control+Y"
                          title={redoLabel}
                          onClick={() => stepOrderHistory("redo")}
                        >
                          Redo
                        </Button>
                      )}
                      {(receipt || c.hasRetainedSourceWork()) && (
                        <Button
                          variant="secondary"
                          onClick={(e) => {
                            openResults(e.currentTarget);
                          }}
                        >
                          {receipt ? "Review save results" : "View linked updates"}
                        </Button>
                      )}
                      {c.hasDraft() && (
                        <Button
                          variant="secondary"
                          disabled={
                            (!!busy || receipt?.status === "unknown") && receipt?.review.kind !== "privacy"
                          }
                          onClick={async () => {
                            if (
                              await confirm({
                                title: "Discard local draft changes?",
                                message:
                                  "Restore the confirmed baseline and return uncommitted source staging. Retained saved or uncertain results stay available.",
                                confirmLabel: "Discard draft",
                                danger: true,
                              })
                            )
                              c.discardLocal();
                          }}
                          className="sh-workshop-discard"
                          aria-label="Discard draft changes"
                        >
                          Discard draft
                        </Button>
                      )}
                      <Button
                        busy={s.reviewing}
                        disabled={
                          !c.hasDraft() || !c.permission("review").allowed
                        }
                        onClick={() => {
                          void review();
                        }}
                      >
                        Review changes
                      </Button>
                    </div>
                  </TrackList>
                </>
              )
            )}
            {s.phase === "error" && !ctx && (
              <PlaylistHold
                playlistId={c.playlistId}
                refreshHolds={c.refreshPlaylistHolds}
              />
            )}
          </div>
        </Layout>
        {accessConfirmed && decision.element}
        {children}
      </div>
    </WorkshopWorkspaceContext>
  );
}
