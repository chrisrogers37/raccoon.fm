import { useEffect, useState } from "react";
import { Link } from "react-router";
import { ApiRequestError } from "../../api/errors";
import type { RunDetail } from "./model";
import { connectionBroken, useServices, useSession } from "../../auth/SessionProvider";
import { Button } from "../../components/ui/controls";
import { ErrorPage } from "../errors/ErrorPage";
import { activityRunHref } from "../activity/model";
import { describeRun, readRun, showTime, validRunRef } from "./model";

type View = { status: "loading" | "missing" | "error" } | ({ status: "ready" } & RunDetail);
const reviewLabels = {
  review_restore: "Review restoration options",
  inspect_attention: "See what needs attention",
  review_activity: "Review this run in Activity",
};

export function RunPage({ runRef }: { runRef: string | undefined }) {
  const { api } = useServices();
  const snapshot = useSession();
  const disconnected = snapshot.status === "ready" && snapshot.session.signed_in && !snapshot.session.setup.spotify_connected;
  const [attempt, setAttempt] = useState(0);
  const [view, setView] = useState<View>({ status: validRunRef(runRef) ? "loading" : "missing" });

  useEffect(() => {
    if (!validRunRef(runRef)) { setView({ status: "missing" }); return; }
    const controller = new AbortController();
    setView({ status: "loading" });
    readRun(api, runRef, controller.signal).then(
      (detail) => { if (!controller.signal.aborted) setView({ status: "ready", ...detail }); },
      (error) => {
        if (controller.signal.aborted) return;
        setView({ status: error instanceof ApiRequestError && error.status === 404 ? "missing" : "error" });
      },
    );
    return () => controller.abort();
  }, [api, runRef, attempt]);

  if (view.status === "missing") return <ErrorPage code={404} />;
  const detail = view.status === "ready" ? describeRun(view.operation, disconnected, view.effect, view.resolution, connectionBroken(snapshot)) : null;
  return (
    <div className="sh-container sh-foundation-page">
      <header className="sh-foundation-heading">
        <h1 className="sh-heading" tabIndex={-1}>Run details</h1>
        <p><Link to="/activity">Back to Activity</Link></p>
      </header>
      <section className="sh-foundation-card" aria-label="Run status">
        {view.status === "loading" && <p role="status">Loading run…</p>}
        {view.status === "error" && (
          <>
            <p role="alert">The run could not be loaded.</p>
            <Button variant="secondary" onClick={() => setAttempt((value) => value + 1)}>Try again</Button>
          </>
        )}
        {view.status === "ready" && detail && (
          <div role="status">
            <h2>{detail.title}</h2>
            {detail.uncertain && <p><strong>The outcome is not confirmed.</strong></p>}
            {detail.notes.map((note) => <p key={note}>{note}</p>)}
            <dl>
              <div><dt>Started</dt><dd>{view.operation.started_at ? showTime(view.operation.started_at) : "Not started"}</dd></div>
              <div><dt>Finished</dt><dd>{view.operation.completed_at ? showTime(view.operation.completed_at) : "Not finished"}</dd></div>
            </dl>
            {!disconnected && view.nextAction !== "none" && (
              <Link to={activityRunHref(view.operation.id)}>{reviewLabels[view.nextAction]}</Link>
            )}
          </div>
        )}
      </section>
    </div>
  );
}
