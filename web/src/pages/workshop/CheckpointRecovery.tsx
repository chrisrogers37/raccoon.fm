import { useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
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

export function CheckpointPreference({ c }: { c: WorkshopController }) {
  const view = useCheckpointView(c);
  const [busy, setBusy] = useState(false);
  const status = useRef<HTMLParagraphElement>(null);
  if (!c.grant) return null;
  if (view.mode === "off") return (
    <>
      <p className="sh-caption sh-text-muted">
        Keep unfinished orders on this trusted browser for 7 days during this sign-in.
      </p>
      <Button variant="secondary" busy={busy} onClick={event => {
        const trigger = event.currentTarget;
        setBusy(true);
        void Promise.resolve(c.checkpoints.enable()).finally(() => {
          setBusy(false);
          requestAnimationFrame(() => {
            if (!trigger.isConnected && document.activeElement === document.body)
              status.current?.focus({ preventScroll: true });
          });
        });
      }}>Keep drafts here</Button>
    </>
  );
  if (view.mode === "ready" || view.preferenceOnly) return (
    <p role="status" className="sh-caption sh-text-muted" ref={status} tabIndex={-1}>
      {view.mode === "ready" ? "Browser recovery is on for this sign-in." : view.message}
    </p>
  );
  return null;
}

export type CheckpointSourceState = "loading" | "ready" | "error";

export function CheckpointRecovery({ c, sourceState }: {
  c: WorkshopController;
  sourceState: CheckpointSourceState;
}) {
  const ready = sourceState === "ready";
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
  const failed = authority.failed;
  useLayoutEffect(() => {
    if (!c.grant || c.workspaceId === null) return;
    if (!failed && (!signal || workspace === null)) {
      c.checkpoints.suspendAuthority();
      return;
    }
    const proof = { actor: c.actor, workspaceId: c.workspaceId, grantScope: c.grant, consentEpoch: 1 };
    const current = () => {
      const snapshot = store.getSnapshot();
      if (signal?.aborted || !c.accessConfirmed() || snapshot.status !== "ready") return null;
      const { session } = snapshot;
      return session.signed_in && session.user.id === proof.actor &&
        session.workspace.id === proof.workspaceId && session.setup.spotify_connected &&
        session.setup.spotify_grant_scope === proof.grantScope ? proof : null;
    };
    if (failed) {
      // Read only consent to decide whether the ordinary save path can proceed.
      // A failed authority check must never reveal stored orders or receipts.
      void c.checkpoints.inspectUnverifiedAuthority(proof, current);
      return c.checkpoints.suspendAuthority;
    }
    return c.checkpoints.connect(proof, current);
  }, [failed, signal, workspace, c, store]);

  if (!signal || workspace === null || signal.aborted || view.preferenceOnly) return null;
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
    if (!ready || !order || !signal) return;
    const earlier = order.coverage === "incomplete";
    if (earlier && !await confirm({
      title: "Resume the earlier draft?",
      message: "Only the song order was kept. Check Inbox and Archive for any further changes you wanted to make.",
      confirmLabel: "Resume earlier draft",
    })) return;
    const result = await c.restoreCheckpoint(order.version, signal, earlier);
    if ("message" in result) return result.message;
    requestAnimationFrame(() => {
      const content = document.querySelector(".sh-workshop-content");
      const heading = content?.querySelector<HTMLElement>("h1");
      const active = document.activeElement;
      if (signal.aborted || document.querySelector("dialog:modal") ||
          (active !== document.body && active !== trigger && active !== heading)) return;
      const target = result.focus
        ? content?.querySelector<HTMLElement>(`[data-occurrence="${CSS.escape(result.focus)}"] [data-row-actions]`)
        : null;
      const focus = target ?? heading;
      focus?.focus({ preventScroll: true });
      focus?.scrollIntoView({ block: "center", behavior: "instant" });
    });
  });
  const remove = () => perform(async () => {
    if (!expected || !signal) return;
    const accepted = await confirm({
      title: "Delete the browser draft?",
      message: "This removes the order kept on this browser for this playlist.",
      confirmLabel: "Delete now",
      danger: true,
    });
    if (accepted && !signal.aborted && await c.checkpoints.remove(expected))
      return "Browser order deleted.";
  });

  let status = view.message;
  if (view.mode === "kept") status = "Draft kept on this browser for 7 days.";
  if (entry?.kind === "unverified") status = "The browser order could not be matched to this Spotify version.";
  if (entry?.kind === "staged-only") status = "No earlier order was kept. Check Inbox and Archive separately.";
  if (operation) status = "An earlier save still needs verification. You can review a different order while this draft stays protected.";
  const needsSources = sourceState === "error" && !!(order || operation);
  const edits = order ? describeEdits(c.getSnapshot().baseline, order.rows) : null;

  if (!(status || order || expected || operation || message)) return null;
  return (
    <aside className="sh-checkpoint" aria-label="Browser draft recovery">
      <div className="sh-checkpoint-copy">
        {status && <p role="status">{status}</p>}
        {order && edits && (
          <>
            <p className="sh-checkpoint-label">
              <strong>{order.coverage === "incomplete" ? "Earlier draft on this browser" : "Draft on this browser"}</strong>
              <time dateTime={new Date(order.editedAt).toISOString()}>
                {new Date(order.editedAt).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}
              </time>
            </p>
            {order.coverage === "incomplete" && <p>Later Inbox, Archive or unsupported edits were outside this copy.</p>}
            <details>
              <summary>Preview track order</summary>
              <p>{edits.added.length} added · {edits.removed.length} removed · {edits.reordered.length} reordered</p>
              <ol className="sh-checkpoint-order">
                {order.rows.map(row => <li key={row.key}>{row.track.name}</li>)}
              </ol>
            </details>
          </>
        )}
        {needsSources && <p>Reload Workshop to check Inbox and Archive before resuming a draft.</p>}
        {message && <p role="status">{message}</p>}
      </div>
      {(order || expected || operation || view.mode === "warning") && (
        <div className="sh-checkpoint-actions">
          {needsSources && <Button variant="secondary" onClick={() => window.location.reload()}>Reload Workshop</Button>}
          {order && <Button disabled={!ready || busy || c.hasRetainedWork()}
            onClick={event => void resume(event.currentTarget)}>
            {order.coverage === "incomplete" ? "Resume earlier draft" : "Resume draft"}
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
    </aside>
  );
}
