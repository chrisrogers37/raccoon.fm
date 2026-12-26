import { useEffect, useRef, useState } from "react";
import { Link } from "react-router";
import { useServices, useSession } from "../../auth/SessionProvider";
import { useConfirm } from "../../components/tasks/ConfirmDialog";
import type { ConfirmOptions } from "../../components/tasks/ConfirmDialog";
import { Button } from "../../components/ui/controls";
import { changeAccount, readAccount } from "./account";
import type { Review } from "./OwnerReview";
import type { AccountAction, AccountStatus } from "./account";

const actionLabels = {
  pause: "Pause new work",
  resume: "Resume new work",
  disconnect: "Disconnect Spotify",
  close: "Close account",
  restore: "Undo account closure",
};

// What a Spotify withdrawal erases once its outstanding work settles: the
// histories and routine fields that raccoon/services/account_closure.py clears.
const erasure = "Once raccoon.fm records the outcome of outstanding work, it deletes what it keeps about your playlists: snapshots, activity, favorites, hidden playlists, custom order, saved shuffle methods, workshop sessions, track locks, sources, collected tracks, raid and archive playlist links, the links between routines, and the playlists, options and run history of your routines.";

const confirmations: Partial<Record<AccountAction, ConfirmOptions>> = {
  disconnect: {
    title: "Disconnect Spotify?",
    message: `This immediately withdraws Spotify access and stops new work. A change already sent to Spotify may still happen. ${erasure} Reconnecting does not bring them back. You will have to set up your Spotify app again. Your playlists stay in Spotify.`,
    confirmLabel: actionLabels.disconnect,
    danger: true,
  },
  close: {
    title: "Close your raccoon.fm account?",
    message: `This immediately disconnects Spotify and stops new work. A change already sent to Spotify may still happen. ${erasure} Activity email is turned off and queued emails are canceled. An email already submitted may arrive. Undoing closure does not bring them back. Your playlists stay in Spotify. You can leave this page while closure finishes. After that, sign in with Google and undo closure in Settings within 14 days.`,
    confirmLabel: actionLabels.close,
    danger: true,
  },
};

export function AccountControls({
  account,
  onStatus,
  review,
}: {
  review?: Review;
  account: AccountStatus | null;
  onStatus: (value: AccountStatus | null) => void;
}) {
  const { api, session } = useServices();
  const snapshot = useSession();
  const { confirm } = useConfirm();
  const [error, setError] = useState("");
  const [action, setAction] = useState<AccountAction | null>(null);
  const [revision, setRevision] = useState(0);
  const [now, setNow] = useState(Date.now);
  const writing = useRef(false);

  useEffect(() => {
    const controller = new AbortController();
    async function observe() {
      try {
        // On an explicit status check, refresh setup metadata as well as the
        // account state. Erasure can clear the app while this page stays open.
        if (revision > 0 && !await session.revalidate()) {
          throw new Error("Session could not be checked.");
        }
        if (controller.signal.aborted) return;
        const value = await readAccount(api, controller.signal);
        if (controller.signal.aborted) return;
        setNow(Date.now());
        onStatus(value);
      } catch {
        if (controller.signal.aborted) return;
        onStatus(null);
        setError("Account status could not be loaded.");
      }
    }
    void observe();
    return () => controller.abort();
  }, [api, onStatus, revision, session]);

  useEffect(() => {
    if (!account?.purge_at || account.state !== "closed") return;
    const deadline = Date.parse(account.purge_at);
    const timer = window.setTimeout(() => setNow(Date.now()), Math.max(0, deadline - Date.now()));
    return () => window.clearTimeout(timer);
  }, [account]);

  async function run(next: AccountAction) {
    if (writing.current || !account) return;
    if (next === "restore" && (!account.purge_at || Date.parse(account.purge_at) <= Date.now())) {
      setNow(Date.now());
      return;
    }
    writing.current = true;
    try {
      const confirmation = confirmations[next];
      if (confirmation && !await confirm(confirmation)) return;
      setAction(next);
      setError("");
      try {
        const value = await changeAccount(api, next);
        setNow(Date.now());
        onStatus(value);
        await session.revalidate();
      } catch {
        onStatus(null);
        setError("The change could not be confirmed. Check your account status before trying again.");
      }
    } finally {
      writing.current = false;
      setAction(null);
    }
  }

  const setup = snapshot.status === "ready" && snapshot.session.signed_in ? snapshot.session.setup : null;
  function refresh() {
    if (writing.current) return;
    onStatus(null);
    setError("");
    setRevision((value) => value + 1);
  }
  function control(next: AccountAction, danger = false) {
    return <Button variant={danger ? "danger" : "secondary"} busy={action === next}
      aria-disabled={action !== null} onClick={() => void run(next)}>{actionLabels[next]}</Button>;
  }
  const checkStatus = <Button variant="secondary" aria-disabled={action !== null} onClick={refresh}>Check account status</Button>;
  const disconnect = !review || review.command === "spotify disconnect";
  const connect = !review || review.command === "spotify connect";
  const closing = !review || (review.command === "account change" && review.options.action === "close");
  const disconnected = !!account && !account.connected && !account.broken;
  const deadline = account?.purge_at;
  const canRestore = !!deadline && Date.parse(deadline) > now;

  return (
    <div className="sh-account-controls" aria-busy={action !== null}>
      {error && <p className="sh-field-error" role="alert">{error}</p>}
      {!account ? (
        error ? checkStatus : <p role="status">Loading account status…</p>
      ) : account.state === "active" ? (
        <>
          {!review && account.connected && (
            <div>
              <p role="status">{account.paused ? "New work is paused." : "New work is enabled."}</p>
              {control(account.paused ? "resume" : "pause")}
              <p className="sh-field-help">
                {account.paused
                  ? "Resume to allow new work. Enable any disabled routines individually."
                  : "Pausing stops new work and cancels queued jobs. Work already running can finish."}
              </p>
            </div>
          )}
          <div>
            {account.connected && review?.command === "spotify connect" && <p role="status">Spotify is already connected.</p>}
            {account.broken && (connect || disconnect) && (
              <>
                <p role="status">Your Spotify connection is broken.</p>
                <p className="sh-field-help">Routines do not run until you reconnect, and missed runs are not made up. Everything raccoon.fm keeps about your playlists and routines is still here. It stays when you reconnect with the same Spotify account. If you remove raccoon.fm in your Spotify account before that, it is deleted.{account.paused && " New work is also paused. You can resume it after reconnecting."}</p>
                {/* A full page load reads the reason from a fresh session. */}
                {connect && !action && <a className="sh-button-secondary" href="/setup/problem">Reconnect Spotify</a>}
              </>
            )}
            {disconnected && review?.command === "spotify disconnect" && <p role="status">Spotify is disconnected.</p>}
            {(account.connected || account.broken) && disconnect && (
              <>
                {control("disconnect")}
                <p className="sh-field-help">This immediately withdraws Spotify access. A change already sent to Spotify may still happen. raccoon.fm then deletes what it keeps about your playlists, such as snapshots and activity. Reconnecting does not bring them back. Your playlists stay in Spotify.</p>
              </>
            )}
            {disconnected && connect && (
              <>
                <p role="status">Spotify is disconnected.</p>
                {!account.reconnect_ready ? (
                  <>
                    <p className="sh-field-help">You can reconnect after raccoon.fm finishes removing data from your previous Spotify connection.</p>
                    {checkStatus}
                  </>
                ) : action ? (
                  <p role="status">Checking Spotify setup…</p>
                ) : setup?.spotify_app === "none" && !setup.spotify_app_pending ? (
                  <Link className="sh-button-secondary" to="/setup/3">Set up Spotify</Link>
                ) : (
                  <a className="sh-button-secondary" href="/spotify/connect">Reconnect Spotify</a>
                )}
              </>
            )}
          </div>
          {closing && <div>{control("close", true)}</div>}
          {review?.options.action === "restore" && <p role="status">This account is active.</p>}
        </>
      ) : account.state === "closing" ? (
        <>
          <p role="status">Account closure is pending while raccoon.fm records the outcome of outstanding work. Spotify is disconnected. You can leave this page and return to Settings to check your 14-day undo deadline.</p>
          {checkStatus}
        </>
      ) : (
        <>
          <p role="status">Your account is closed.</p>
          {deadline && <p>Undo deadline <time dateTime={deadline}>{deadline.replace("T", " ").replace(/(?:Z|\+00:00)$/u, " UTC")}</time>.</p>}
          {canRestore && account.state === "closed" ? (
            <>
              {control("restore")}
              <p className="sh-field-help">After undoing closure, authorize Spotify again to load the current order of your playlists. Reselect playlist targets where needed and enable routines individually.</p>
            </>
          ) : <p>The deadline to undo closure has passed.</p>}
        </>
      )}
      {disconnected && <a className="sh-settings-link" href="/activity">View withdrawal activity</a>}
    </div>
  );
}
