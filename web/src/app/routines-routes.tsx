import { AuthGuard, useSession } from "../auth/SessionProvider";
import { ProofScopeContext, useProofReadAuthority } from "../auth/useProofReadAuthority";
import { AppShell } from "../shell/Shell";
import { TaskProvider } from "../components/tasks/TaskPanel";
import { State } from "../components/ui/States";
import { Button } from "../components/ui/controls";
import { GraphEditor } from "../pages/routines/GraphEditor";
import { RoutinesPage } from "../pages/routines/RoutinesPage";
import { RoutineSetupPage } from "../pages/routines/RoutineSetupPage";
import { StarterRoutinePage } from "../pages/routines/StarterRoutinePage";
import { PlaylistSetupPage } from "../pages/routines/PlaylistSetupPage";
function StarterRoute() {
  const session = useSession();
  if (session.status !== "ready" || !session.session.signed_in) return <AuthGuard>{null}</AuthGuard>;
  const identity = JSON.stringify([session.session.user.id, session.session.workspace.id]);
  return <StarterRoutinePage key={identity} />;
}

function RoutinesRoute() {
  const authority = useProofReadAuthority();
  const { session, owner } = authority;
  if (session && !session.signed_in) return <AuthGuard>{null}</AuthGuard>;
  if (session?.signed_in && !session.setup.spotify_connected) {
    const identity = JSON.stringify([session.user.id, session.workspace.id]);
    return <>
      <AuthGuard>{null}</AuthGuard>
      <div className="sh-container sh-foundation-page">
        <h2 className="sh-heading">Draft routines</h2>
        <p>You can check steps and dependencies now. {session.setup.spotify_app === "broken" ? "Reconnect" : "Connect"} Spotify to choose a playlist and activate.</p>
        <GraphEditor key={identity} playlists={[]} signal={null} grant={undefined}
          onSaved={authority.recheck} recheck={authority.recheck} />
      </div>
    </>;
  }
  if (!owner) return (
    <div className="sh-container">
      <h1 className="sh-heading" tabIndex={-1}>Routines</h1>
      {authority.failed ? (
        <State kind="error" title="Routines access could not be checked"
          action={<Button onClick={authority.recheck}>Try again</Button>} />
      ) : <State kind="loading" title="Checking Routines access…" />}
    </div>
  );
  return (
    <ProofScopeContext value={owner.grant ?? owner.key}>
      <TaskProvider key={owner.key}>
        <RoutinesPage authority={authority} owner={owner} />
      </TaskProvider>
    </ProofScopeContext>
  );
}

export function routinesRoutes() {
  return [
    {
      path: "/routines",
      element: (
        <AppShell>
          <RoutinesRoute />
        </AppShell>
      ),
    },
    {
      path: "/routines/starter",
      element: (
        <AppShell>
          <StarterRoute />
        </AppShell>
      ),
    },
    {
      path: "/playlist/:playlistId/routines/new",
      element: (
        <AppShell>
          <AuthGuard>
            <RoutineSetupPage />
          </AuthGuard>
        </AppShell>
      ),
    },
    {
      path: "/playlist/:playlistId/setup",
      element: (
        <AppShell>
          <AuthGuard>
            <PlaylistSetupPage />
          </AuthGuard>
        </AppShell>
      ),
    },
  ];
}
