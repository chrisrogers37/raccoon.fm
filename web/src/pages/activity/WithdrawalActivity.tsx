import { useEffect, useState } from "react";
import { Link, useLocation } from "react-router";
import { record } from "../../api/guards";
import { connectionBroken, useServices, useSession } from "../../auth/SessionProvider";
import { Button } from "../../components/ui/controls";
import { activityRunSelection } from "./model";

const statusCopy = {
  pending: ["Checking the outcome", "raccoon.fm is recording the last known outcome of outstanding work."],
  outcome_unknown: ["Outcome unknown", "Spotify access ended before raccoon.fm could verify a change. Check your playlist in Spotify for its current order."],
  none: ["No withdrawal status available", "There is no local withdrawal status to show."],
} as const;
type WithdrawalStatus = keyof typeof statusCopy;

function isWithdrawalStatus(value: unknown): value is WithdrawalStatus {
  return typeof value === "string" && Object.hasOwn(statusCopy, value);
}

export function WithdrawalActivity({ standalone = false }: { standalone?: boolean }) {
  const { api } = useServices();
  const broken = connectionBroken(useSession());
  const selection = activityRunSelection(useLocation().search);
  const [attempt, setAttempt] = useState(0);
  const [status, setStatus] = useState<WithdrawalStatus | "loading" | "error">("loading");

  useEffect(() => {
    const controller = new AbortController();
    async function load() {
      try {
        const result = await api.request<unknown>("/api/activity/withdrawal", {
          cache: "no-store",
          signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        if (result.status === "completed" && record(result.data) && isWithdrawalStatus(result.data.withdrawal_status)) {
          setStatus(result.data.withdrawal_status);
        } else {
          setStatus("error");
        }
      } catch {
        if (!controller.signal.aborted) setStatus("error");
      }
    }
    void load();
    return () => controller.abort();
  }, [api, attempt]);

  function refresh() {
    setStatus("loading");
    setAttempt((value) => value + 1);
  }

  return (
    <div className="sh-container sh-foundation-page">
      {standalone && <header className="sh-foundation-heading">
        <h1 className="sh-heading" tabIndex={-1}>Activity</h1>
        {selection !== null && <p role="status">This run is unavailable.</p>}
        {!broken && <p>Spotify is disconnected. raccoon.fm can check its local withdrawal status.</p>}
      </header>}
      <section className="sh-foundation-card" aria-label="Spotify withdrawal status">
        {broken && <p>Your Spotify connection is broken. Nothing was deleted. Reconnect in Settings.</p>}
        {status === "loading" ? (
          <p role="status">Loading withdrawal status…</p>
        ) : status === "error" ? (
          <p role="alert">Withdrawal status could not be loaded.</p>
        ) : (
          <div role="status">
            <h2>{statusCopy[status][0]}</h2>
            <p>{statusCopy[status][1]}</p>
          </div>
        )}
        <Button variant="secondary" busy={status === "loading"} onClick={refresh}>Check withdrawal status</Button>
        <p><Link to="/settings">Back to Settings</Link></p>
      </section>
    </div>
  );
}
