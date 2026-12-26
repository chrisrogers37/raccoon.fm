import type { ReactNode } from "react";
import { useSession } from "../auth/SessionProvider";
import { AppShell, PublicShell } from "../shell/Shell";
import { LandingPage } from "../pages/public/LandingPage";
import { LegalPage } from "../pages/public/LegalPage";
import { SpotifyAppSetup } from "../pages/public/SpotifyAppSetup";
import { GuidePage } from "../pages/public/GuidePage";
import { InvitePage } from "../pages/public/InvitePage";
import { SignInPage } from "../pages/public/SignInPage";
/** Whoever is signed in has the app's menu here, with the way to Settings. */
function SetupShell({ children }: { children: ReactNode }) {
  const session = useSession();
  const Shell = session.status === "ready" && session.session.signed_in ? AppShell : PublicShell;
  return <Shell>{children}</Shell>;
}
export function publicRoutes() {
  return [
    ...["/setup/3", "/setup/4", "/setup/problem"].map((path) => ({
      path, element: <SetupShell><SpotifyAppSetup /></SetupShell>,
    })),
    {
      path: "/",
      element: (
        <PublicShell>
          <LandingPage />
        </PublicShell>
      ),
    },
    { path: "/invite", element: <PublicShell><InvitePage /></PublicShell> },
    { path: "/signin", element: <PublicShell><SignInPage /></PublicShell> },
    { path: "/guide", element: <PublicShell><GuidePage /></PublicShell> },
    {
      path: "/terms",
      element: (
        <PublicShell>
          <LegalPage document="terms" />
        </PublicShell>
      ),
    },
    {
      path: "/privacy",
      element: (
        <PublicShell>
          <LegalPage document="privacy" />
        </PublicShell>
      ),
    },
  ];
}
