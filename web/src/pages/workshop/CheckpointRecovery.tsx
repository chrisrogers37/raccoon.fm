import { useLayoutEffect, useState, useSyncExternalStore } from "react";
import { Link } from "react-router";
import { useServices } from "../../auth/SessionProvider";
import { useProofReadAuthority } from "../../auth/useProofReadAuthority";
import { useConfirm } from "../../components/tasks/ConfirmDialog";
import { Button } from "../../components/ui/controls";
import { describeEdits } from "./core/review-diff";
import type { WorkshopController } from "./core/controller";
import "./checkpoint-recovery.css";

export function useCheckpointView(c: WorkshopController) {
  const store = c.checkpoints;
  return useSyncExternalStore(store.subscribe, store.getSnapshot);
}

export function CheckpointRecovery({ c, ready }: { c: WorkshopController; ready: boolean }) {
  const { session: store } = useServices();
  const authority = useProofReadAuthority();
  const view = useCheckpointView(c);
  const { confirm } = useConfirm();
  const [action, setAction] = useState<{ signal: AbortSignal; busy: boolean; message?: string }>();
  const signal = authority.signal;
  const fresh = authority.session;
  const workspace = fresh?.signed_in && fresh.user.id === c.actor &&
    fresh.setup.spotify_grant_scope === c.grant && fresh.workspace.id === c.workspaceId
    ? fresh.workspace.id : null;
  useLayoutEffect(() => {
    if (!signal || workspace === null || !c.grant) return;
    const proof = { actor: c.actor, workspaceId: workspace, grantScope: c.grant, consentEpoch: 1 };
    return c.checkpoints.connect(proof, () => {
      const snapshot = store.getSnapshot();
      if (signal.aborted || !c.accessConfirmed() || snapshot.status !== "ready") return null;
      const { session } = snapshot;
      return session.signed_in && session.user.id === proof.actor &&
        session.workspace.id === proof.workspaceId && session.setup.spotify_connected &&
        session.setup.spotify_grant_scope === proof.grantScope ? proof : null;
    });
  }, [signal, workspace, c, store]);

  if (authority.failed)
    return <Button variant="secondary" onClick={() => authority.recheck()}>Check browser order access</Button>;
  if (!signal || workspace === null || !ready || signal.aborted) return null;
  const entry = view.entry;
  const order = view.mode === "offer" && entry?.kind === "order" ? entry : null;
  const operation = entry?.kind === "submission" ? entry.submission : null;
  const expected = c.checkpoints.deleteVersion();
  const busy = action?.signal === signal && action.busy;
  const message = action?.signal === signal ? action.message : undefined;
  async function perform(run: () => Promise<string | undefined>) {
    if (!signal || signal.aborted || busy) return;
    setAction({ signal, busy: true });
    try {
      const message = await run();
      if (!signal.aborted) setAction({ signal, busy: false, ...(message && { message }) });
    } catch {
      if (!signal.aborted) setAction({ signal, busy: false, message: "Try checking the browser order again." });
    }
  }
  const resume = (trigger: HTMLElement) => perform(async () => {
    if (!order || !signal) return;
    const earlier = order.coverage === "incomplete";
    if (earlier && !await confirm({
      title: "Resume the earlier order?",
      message: "Only the song order was kept. Check Inbox and Archive for any further changes you wanted to make.",
      confirmLabel: "Resume earlier order",
    })) return;
    const result = await c.restoreCheckpoint(order.version, signal, earlier);
    if ("message" in result) return result.message;
    requestAnimationFrame(() => {
      if (signal.aborted || document.querySelector("dialog:modal") ||
          (document.activeElement !== document.body && document.activeElement !== trigger)) return;
      const content = document.querySelector(".sh-workshop-content");
      const target = result.focus
        ? content?.querySelector<HTMLElement>(`[data-occurrence="${CSS.escape(result.focus)}"] [data-row-actions]`)
        : null;
      const focus = target ?? content?.querySelector<HTMLElement>("h1");
      focus?.focus({ preventScroll: true });
      focus?.scrollIntoView({ block: "center", behavior: "instant" });
    });
  });
  const remove = () => perform(async () => {
    if (!expected || !signal) return;
    const accepted = await confirm({
      title: "Delete the browser order?",
      message: "This removes the kept order for this playlist. Your current editor, saved drafts and Spotify are separate.",
      confirmLabel: "Delete now",
      danger: true,
    });
    if (accepted && !signal.aborted && await c.checkpoints.remove(expected))
      return "Browser order deleted.";
  });

  let status = view.message;
  if (view.mode === "ready") status = "This browser can keep an unfinished order for 7 days during this sign-in.";
  if (view.mode === "kept") status = "Order kept on this browser for 7 days.";
  if (entry?.kind === "unverified") status = "The browser order could not be matched to this Spotify version.";
  if (entry?.kind === "staged-only") status = "No earlier order was kept. Check Inbox and Archive separately.";
  if (operation) status = "An earlier save still needs verification. Review its result before resuming.";
  const edits = order ? describeEdits(c.getSnapshot().baseline, order.rows) : null;

  return (
    <aside className="sh-checkpoint" aria-label="Browser draft recovery">
      {view.mode === "off" && (
        <div className="sh-checkpoint-line">
          <span>Keep unfinished orders for 7 days on this trusted browser during this sign-in.</span>
          <Button variant="secondary" busy={busy} onClick={() => void perform(async () => {
            await c.checkpoints.enable();
          })}>Keep drafts here</Button>
        </div>
      )}
      {status && <p role="status">{status}</p>}
      {order && edits && (
        <>
          <p>
            {order.coverage === "incomplete" ? "Earlier browser order" : "Unsaved browser order"}
            {" · "}<time dateTime={new Date(order.editedAt).toISOString()}>{new Date(order.editedAt).toLocaleString()}</time>
          </p>
          {order.coverage === "incomplete" && <p>Later Inbox, Archive or unsupported edits were outside this copy.</p>}
          <details>
            <summary>Inspect browser order</summary>
            <p>{edits.added.length} added · {edits.removed.length} removed · {edits.reordered.length} reordered</p>
            <ol className="sh-checkpoint-order">
              {order.rows.map(row => <li key={row.key}>{row.track.name}</li>)}
            </ol>
          </details>
        </>
      )}
      {(order || expected || operation || view.mode === "warning") && (
        <div className="sh-checkpoint-line">
          {order && <Button variant="secondary" disabled={busy || c.hasRetainedWork()}
            onClick={event => void resume(event.currentTarget)}>
            {order.coverage === "incomplete" ? "Resume earlier order" : "Resume order"}
          </Button>}
          {expected && <Button variant="secondary" disabled={busy} onClick={() => void remove()}>Delete now</Button>}
          {view.mode === "warning" && <Button variant="secondary" disabled={busy}
            onClick={() => void perform(async () => { await c.checkpoints.recheck(); })}>Check browser order</Button>}
          {operation && <>
            <Button variant="secondary" disabled={busy} onClick={() => void perform(async () => {
              const result = await c.checkCheckpointSubmission(operation, signal);
              return result ? `Operation ${result.id} is ${result.state.replaceAll("_", " ")}. See Activity for details.`
                : "The earlier submission remains uncertain. Check its Activity before another save.";
            })}>Check save status</Button>
            <Link to="/activity">Open Activity</Link>
          </>}
        </div>
      )}
      {message && <p role="status">{message}</p>}
    </aside>
  );
}
