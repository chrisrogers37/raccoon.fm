import { Fragment, useRef, useState } from "react";
import type { ReactNode } from "react";
import { Link, Navigate, useLocation, useSearchParams } from "react-router";
import type { SessionContext } from "../api/contracts";
import {
  AuthGuard,
  useServices,
  useSession,
} from "../auth/SessionProvider";
import { AppShell } from "../shell/Shell";
import { Button } from "../components/ui/controls";
import { OwnerReview } from "../pages/settings/OwnerReview";
import { ActivityEmail } from "../pages/settings/ActivityEmail";
import { CliSessions } from "../pages/settings/CliSessions";
import { AccountControls } from "../pages/settings/AccountControls";
import type { AccountStatus } from "../pages/settings/account";
import { WaitlistPage } from "../pages/ops/WaitlistPage";
import { SettingsPage } from "../pages/settings/SettingsPage";
import { AgentConnectionsPage } from "../pages/agent/AgentConnectionsPage";
import { AgentConsentPage } from "../pages/agent/AgentConsentPage";
import { grantRef } from "../pages/agent/model";
import { State } from "../components/ui/States";
import { RaccoonAccess } from "../raccoon/RaccoonAccess";

function SettingsRoute() {
  const { hash } = useLocation();
  const snapshot = useSession();
  const signedIn = snapshot.status === "ready" && snapshot.session.signed_in
    ? snapshot.session : null;
  const identity = useRef<string | null>(null);
  // Keep a draft through session loss, scoped to the identity that owns it.
  if (signedIn) identity.current = JSON.stringify([signedIn.user.id, signedIn.workspace.id]);
  if (hash.startsWith("#owner-review=") && !signedIn) {
    // Keep the sealed fragment out of provider URLs and persistent storage.
    return <AppShell><AuthGuard signedOutHint="After signing in, reopen the original review link in this browser. If it expires, request a new link.">
      <></>
    </AuthGuard></AppShell>;
  }
  if (signedIn && hash.startsWith("#owner-review=")) {
    return <AppShell><OwnerReview key={JSON.stringify([identity.current, hash])}
      instruction={hash.slice("#owner-review=".length)} owner={{
        mcpUrl: signedIn.features?.mcp_url ?? null,
        account: { name: signedIn.user.display_name || signedIn.user.id, workspace: signedIn.workspace.name },
        workspaceId: signedIn.workspace.id, emailAvailable: !!signedIn.activity_email_settings_enabled,
      }} /></AppShell>;
  }
  return <WorkspaceSettings key={identity.current} signedIn={signedIn} showSessionCheck={snapshot.status === "ready"} />;
}

function WorkspaceSettings({
  signedIn,
  showSessionCheck,
}: {
  signedIn: Extract<SessionContext, { signed_in: true }> | null;
  showSessionCheck: boolean;
}) {
  const { session } = useServices();
  const connected = useRef(false);
  const [account, setAccount] = useState<AccountStatus | null>(null);
  const [sessionPresent, setSessionPresent] = useState(!!signedIn);
  if (sessionPresent !== !!signedIn) {
    setSessionPresent(!!signedIn);
    setAccount(null);
  }
  const linked = account?.state === "active" && account.connected;
  const showPreferences = !!signedIn?.setup.spotify_connected && linked;
  if (showPreferences) connected.current = true;
  const retainPreferences = connected.current && (account === null || linked);

  return (
    <AppShell>
      {!signedIn && (
        <AuthGuard>
          <></>
        </AuthGuard>
      )}
      {(signedIn || connected.current) && (
        <div className="sh-container sh-settings-page" hidden={!signedIn} inert={!signedIn}>
          <div className="sh-settings-content">
            <header className="sh-settings-heading">
              <h1 className="sh-heading" tabIndex={-1}>Settings</h1>
              {showPreferences && <p className="sh-text-muted">Your preferences for shuffling, saved history, and your library.</p>}
            </header>
            {retainPreferences && (
              <div hidden={!showPreferences} inert={!showPreferences}>
                <SettingsPage />
              </div>
            )}
            {signedIn?.activity_email_settings_enabled && account?.state === "active" && (
              <ActivityEmail workspaceId={signedIn.workspace.id} />
            )}
            {signedIn?.features?.chat === true && account?.state === "active" && (
              <RaccoonAccess key={signedIn.workspace.id} />
            )}
            {signedIn && (
              <section className="sh-settings-section sh-settings-account" aria-labelledby="account-settings-title">
                <h2 className="sh-heading" id="account-settings-title">Account</h2>
                <p className="sh-text-muted">
                  {showPreferences ? "Connected as " : "Signed in as "}
                  <strong className="sh-settings-account-name">{signedIn.user.display_name || signedIn.user.id}</strong>.
                </p>
                <AccountControls account={account} onStatus={setAccount} />
                <p><Link className="sh-settings-link" to="/settings/agent-connections">Agent connections</Link></p>
                {account?.state === "active" && <CliSessions />}
                {showPreferences && (
                  <>
                    <p><a className="sh-settings-link" href="/setup/3">Change Spotify app</a></p>
                    {!signedIn.activity_email_settings_enabled &&
                      <p className="sh-field-help">Activity email is unavailable in this workspace.</p>}
                  </>
                )}
                <form id="settings-logout-form" action="/logout" method="post" data-navigation data-app-logout>
                  <input type="hidden" name="csrf_token" value={signedIn.csrf_token} />
                  <Button type="submit" variant="secondary">Log out</Button>
                </form>
              </section>
            )}
          </div>
        </div>
      )}
      {connected.current && showSessionCheck && !signedIn && (
        <div className="sh-container sh-settings-reconnect">
          <p>Your unsaved settings stay on this page while it remains open.</p>
          <Button variant="secondary" onClick={() => void session.refresh()}>Check connection</Button>
        </div>
      )}
    </AppShell>
  );
}

/** Owner only: a signed-in session is enough, with or without Spotify. Hidden as a 404 unless the server offers it. */
function AgentOwnerRoute({ children, signInNext }: {
  children: (owner: { mcpUrl: string | null; account: { name: string; workspace: string } }) => ReactNode;
  signInNext?: string | null;
}) {
  const snapshot = useSession();
  const { session } = useServices();
  if (snapshot.status === "pending") {
    return <AppShell><div className="sh-container sh-foundation-page"><State kind="loading" title="Connecting your session…" /></div></AppShell>;
  }
  if (snapshot.status === "error") {
    return (
      <AppShell>
        <div className="sh-container sh-foundation-page">
          <State heading="h1" kind="error" title="Your session could not be loaded"
            action={<Button onClick={() => void session.refresh()}>Try again</Button>}>Please try again.</State>
        </div>
      </AppShell>
    );
  }
  if (!snapshot.session.signed_in) {
    // A pending agent request survives sign-in through the server's own next=agent-<ref> hand-off.
    if (signInNext) return <Navigate to={`/signin?next=${signInNext}`} replace />;
    return <AppShell><AuthGuard><></></AuthGuard></AppShell>;
  }
  const { user, workspace, features } = snapshot.session;
  // A new person or workspace gets a new page, so no token or list carries over.
  return (
    <AppShell>
      <Fragment key={JSON.stringify([user.id, workspace.id])}>
        {children({ mcpUrl: features?.mcp_url ?? null, account: { name: user.display_name || user.id, workspace: workspace.name } })}
      </Fragment>
    </AppShell>
  );
}

function AgentConnectionsRoute() {
  return <AgentOwnerRoute>{({ mcpUrl, account }) => <AgentConnectionsPage mcpUrl={mcpUrl} account={account} />}</AgentOwnerRoute>;
}

function AgentConsentRoute() {
  const [params] = useSearchParams();
  const request = params.get("request");
  const valid = !!request && grantRef.test(request);
  return (
    <AgentOwnerRoute signInNext={valid ? `agent-${request}` : null}>
      {({ account }) => valid
        ? <AgentConsentPage request={request} account={account} />
        : <div className="sh-container sh-foundation-page">
            <State heading="h1" kind="error" title="This connection request is not valid"
              action={<p><Link className="sh-settings-link" to="/settings/agent-connections">Agent connections</Link></p>}>
              Start it again from your agent.
            </State>
          </div>}
    </AgentOwnerRoute>
  );
}

export function settingsRoutes() {
  return [
    { path: "/settings", element: <SettingsRoute /> },
    { path: "/settings/agent-connections", element: <AgentConnectionsRoute /> },
    { path: "/settings/agent-connections/authorize", element: <AgentConsentRoute /> },
    { path: "/ops", element: <Navigate to="/ops/waitlist" replace /> },
    { path: "/ops/waitlist", element: <WaitlistPage /> },
  ];
}
