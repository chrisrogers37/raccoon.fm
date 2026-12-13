import { useLocation, useParams } from "react-router";
import { AuthGuard, useSession } from "../auth/SessionProvider";
import { ProofScopeContext, useProofReadAuthority } from "../auth/useProofReadAuthority";
import { AppShell } from "../shell/Shell";
import { TaskProvider, Workspace } from "../components/tasks/TaskPanel";
import { State } from "../components/ui/States";
import { Button } from "../components/ui/controls";
import { ActivityPage } from "../pages/activity/ActivityPage";
import { validRunRef } from "../pages/agent/model";
import { RunPage } from "../pages/agent/RunPage";
import { WorkspaceFeedPage } from "../pages/activity/WorkspaceFeedPage";
import { WithdrawalActivity } from "../pages/activity/WithdrawalActivity";
import { activityTarget } from "../pages/activity/feed";
import { activityRunHref, activityRunSelection, validExecutionId } from "../pages/activity/model";

function ActivityRoute() {
  const authority = useProofReadAuthority();
  const { session, signal, owner } = authority;
  const { hash, search } = useLocation();
  if (session && !session.signed_in) {
    const target = activityTarget(hash);
    const selection = activityRunSelection(search);
    const returnTo = validExecutionId(selection)
      ? activityRunHref(Number(selection))
      : target ? `/activity#${target.kind}-${target.id}` : "/activity";
    return <AuthGuard returnTo={returnTo}>{null}</AuthGuard>;
  }
  if (session?.signed_in && !session.setup.spotify_connected) {
    if (!session.activity_feed_enabled) return <WithdrawalActivity standalone />;
    return (
      <TaskProvider key={JSON.stringify([session.user.id, session.workspace.id, "disconnected"])}>
        <Workspace><WorkspaceFeedPage actor={session.user.id} workspaceId={session.workspace.id}
          connected={false} authority={authority} /></Workspace>
      </TaskProvider>
    );
  }
  if (!owner) return (
    <div className="sh-container">
      <h1 className="sh-heading" tabIndex={-1}>Activity</h1>
      {authority.failed ? (
        <State kind="error" title="Activity access could not be checked"
          action={<Button onClick={authority.recheck}>Try again</Button>} />
      ) : <State kind="loading" title="Checking Activity access…" />}
    </div>
  );
  return (
    <ProofScopeContext value={owner.grant ?? owner.key}>
      <TaskProvider key={owner.key}>
        <Workspace hideTasks={!signal}>
          {session?.signed_in && session.activity_feed_enabled ? (
            <WorkspaceFeedPage key={owner.key} actor={owner.actor} workspaceId={session.workspace.id}
              connected authority={authority} />
          ) : <ActivityPage key={owner.key} authority={authority} actor={owner.actor} />}
        </Workspace>
      </TaskProvider>
    </ProofScopeContext>
  );
}

/** Owner only, with or without Spotify: the page behind the links an agent is given. */
function RunRoute() {
  const snapshot = useSession();
  const { runRef } = useParams();
  if (snapshot.status !== "ready" || !snapshot.session.signed_in)
    return validRunRef(runRef)
      ? <AuthGuard returnTo={`/activity/runs/${runRef}`}>{null}</AuthGuard>
      : <AuthGuard>{null}</AuthGuard>;
  const { user, workspace } = snapshot.session;
  return <RunPage key={JSON.stringify([user.id, workspace.id, runRef])} runRef={runRef} />;
}

export function activityRoutes() {
  return [
    { path: "/activity/runs/:runRef", element: <AppShell><RunRoute /></AppShell> },
    { path: "/activity", element: <AppShell><ActivityRoute /></AppShell> },
  ];
}
