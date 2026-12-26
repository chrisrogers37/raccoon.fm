import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import type { ReactNode } from "react";
import { flushSync } from "react-dom";
import { Link, useLocation } from "react-router";
import { useAnnouncer } from "../a11y/Announcer";
import type { ApiClient } from "../api/client";
import type { AuthNotice } from "../api/contracts";
import type { SessionState, SessionStore } from "./session-store";
import { State } from "../components/ui/States";
import { Button, ConsentCheckbox } from "../components/ui/controls";
import { Toast } from "../components/ui/Toast";
import type { createInboxReader } from "../pages/inbox/reader";
export type Services = { api: ApiClient; session: SessionStore; inbox: ReturnType<typeof createInboxReader> };
const Context = createContext<Services | null>(null);
export function SessionProvider({
  services,
  children,
}: {
  services: Services;
  children: ReactNode;
}) {
  const { pathname, hash, search } = useLocation();
  const snapshot = useSyncExternalStore(
    services.session.subscribe,
    services.session.getSnapshot,
    services.session.getSnapshot,
  );
  const [notice, setNotice] = useState<AuthNotice | null>(null);
  useEffect(() => {
    void services.session.load();
  }, [services]);
  useEffect(() => {
    if (snapshot.status === "ready" && snapshot.session.notice) {
      const incoming = snapshot.session.notice;
      const signInError = pathname === "/signin" ? new URLSearchParams(search).get("error") : null;
      const shownInline =
        (incoming.code === "invitation_required" && (
          signInError === "not_admitted" || signInError === "claim_refused" || (pathname === "/" && hash === "#request-access")
        ));
      setNotice(shownInline ? null : incoming);
      services.session.consumeNotice();
    }
  }, [snapshot, services, pathname, hash, search]);
  const restore = useRestoreCheck(services.session);
  return (
    <Context value={services}>
      {/* Hidden rather than unmounted: the same person returns to their unsaved work. */}
      <div hidden={!!restore.state} inert={!!restore.state}>
        {children}
        {notice && (
          <Toast
            id={`auth-${notice.code}`}
            kind={notice.category === "error" ? "error" : "success"}
            message={notice.code === "invitation_required"
              ? "This Google account doesn’t have an invitation. Reopen the invitation from your email and sign in with the Google account that received it."
              : notice.message}
            onDismiss={() => setNotice(null)}
          />
        )}
      </div>
      {restore.state && (
        <div className="sh-shell">
          <main className="sh-container sh-foundation-page">
            {restore.state === "checking"
              ? <State kind="loading" title="Connecting your session…" />
              : <SessionError retry={restore.retry} />}
          </main>
        </div>
      )}
    </Context>
  );
}
/** The back/forward cache brings a page back as it was left, perhaps after a
 * sign-out. Keep it out of view until the session has been read again. */
function useRestoreCheck(session: SessionStore) {
  const [state, setState] = useState<"checking" | "failed" | null>(null);
  const ticket = useRef(0);
  // What hiding the page disturbs: the reader's place, and a title that may name a playlist.
  const before = useRef<{ scroll: number; title: string } | null>(null);
  const announce = useAnnouncer(), hides = useRef(0);
  const hide = useCallback(() => {
    // The last message to screen readers stays on the page, and can name a playlist.
    const id = `hidden-page-${++hides.current}`;
    announce("", `${id}-polite`);
    announce("", `${id}-assertive`, "assertive");
    before.current ??= { scroll: window.scrollY, title: document.title };
    document.title = "raccoon.fm";
    setState("checking");
  }, [announce]);
  const check = useCallback(async () => {
    const current = ++ticket.current;
    hide();
    try {
      await session.reread();
      if (current === ticket.current) setState(null);
    } catch {
      if (current === ticket.current) setState("failed");
    }
  }, [session, hide]);
  useLayoutEffect(() => {
    if (state || !before.current) return;
    document.title = before.current.title;
    window.scrollTo({ top: before.current.scroll, behavior: "instant" });
    before.current = null;
  }, [state]);
  useEffect(() => {
    // A page already known to be signed out has nothing to keep out of view.
    const personal = () => {
      const snapshot = session.getSnapshot();
      return snapshot.status !== "ready" || snapshot.session.signed_in;
    };
    // pagehide can freeze this document immediately, so hide before it returns.
    const leave = (event: PageTransitionEvent) => {
      if (event.persisted && personal()) flushSync(hide);
    };
    const restored = (event: PageTransitionEvent) => {
      if (event.persisted && personal()) void check();
    };
    // Capture runs before the pages' own listeners, so their reads follow this one.
    window.addEventListener("pagehide", leave, true);
    window.addEventListener("pageshow", restored, true);
    return () => {
      window.removeEventListener("pagehide", leave, true);
      window.removeEventListener("pageshow", restored, true);
    };
  }, [session, hide, check]);
  return { state, retry: () => void check() };
}
function SessionError({ retry }: { retry: () => void }) {
  return (
    <State
      heading="h1"
      kind="error"
      title="Your session could not be loaded"
      action={<Button onClick={retry}>Try again</Button>}
    >
      Please try again.
    </State>
  );
}
export function useServices() {
  const value = useContext(Context);
  if (!value) throw Error("SessionProvider is required");
  return value;
}
export function useSession() {
  const { session } = useServices();
  return useSyncExternalStore(
    session.subscribe,
    session.getSnapshot,
    session.getSnapshot,
  );
}
/** Every page reads Spotify, so the app opens once the person is signed in
 * and their workspace's Spotify connection can act. */
export function isConnected(snapshot: SessionState): boolean {
  return (
    snapshot.status === "ready" &&
    snapshot.session.signed_in &&
    snapshot.session.setup.spotify_connected
  );
}
/** Whether Spotify refused the workspace's connection. raccoon.fm keeps the
 * workspace's data while it waits for a reconnect. */
export function connectionBroken(snapshot: SessionState): boolean {
  return (
    snapshot.status === "ready" &&
    snapshot.session.signed_in &&
    snapshot.session.setup.spotify_app === "broken"
  );
}
export function AuthGuard({ children, returnTo, signedOutHint }: {
  children: ReactNode; returnTo?: string; signedOutHint?: string;
}) {
  const snapshot = useSession(),
    { session } = useServices(),
    signedIn = snapshot.status === "ready" && snapshot.session.signed_in,
    signed = isConnected(snapshot);
  const mounted = useRef(false);
  if (signed) mounted.current = true;
  return (
    <>
      {!signed && (
        <div className="sh-container sh-foundation-page">
          {snapshot.status === "pending" ? (
            <State kind="loading" title="Connecting your session…" />
          ) : snapshot.status === "error" ? (
            <SessionError retry={() => void session.refresh()} />
          ) : connectionBroken(snapshot) ? (
            <State heading="h1" kind="error" title="Your Spotify connection is broken">
              <p>Nothing was deleted. Reconnect in Settings to go on.</p>
              <p><Link className="sh-button-secondary" to="/settings">Open Settings</Link></p>
            </State>
          ) : signedIn ? (
            <State heading="h1" kind="empty" title="Connect Spotify">
              <p>Check your account status and Spotify setup in Settings.</p>
              <p><Link className="sh-button-secondary" to="/settings">Open Settings</Link></p>
            </State>
          ) : (
            <State heading="h1" kind="empty" title="Sign in to continue">
              <p>{signedOutHint ?? "Your session has ended. Sign in to continue."}</p>
              <form
                className="sh-reconnect-form"
                action="/login"
                method="get"
                data-navigation
              >
                {returnTo && <input type="hidden" name="next" value={returnTo} />}
                <ConsentCheckbox id="reconnect-consent" />
                <Button type="submit">Continue with Google</Button>
              </form>
            </State>
          )}
        </div>
      )}
      {(signed || mounted.current) && (
        <div hidden={!signed} inert={!signed}>
          {children}
        </div>
      )}
    </>
  );
}
