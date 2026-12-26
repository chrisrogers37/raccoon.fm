import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import type { ReactNode } from "react";
import { useBlocker } from "react-router";
import { useConfirm } from "../components/tasks/ConfirmDialog";
import { useServices } from "../auth/SessionProvider";
import type { SessionState } from "../auth/session-store";
import { clearRaccoon, clearRoutineContinuation, clearSavedDrafts } from "../auth/browser-storage";
import { checkpointStore, clearStoredOrders } from "../pages/workshop/core/checkpoint-store";
import { decideNavigation } from "./decisions";
import type { NavigationDecision } from "./decisions";
const Context = createContext<
  (id: string, message: string | null, decide?: () => Promise<boolean>) => void
>(() => {});
/** Fences the loaded sign-in, if there is one, then removes every stored order. */
async function purgeOrders(snapshot: SessionState) {
  const signedIn = snapshot.status === "ready" && snapshot.session.signed_in ? snapshot.session : null;
  const grant = signedIn?.setup.spotify_grant_scope;
  if (signedIn && grant) {
    const proof = {
      actor: signedIn.user.id, workspaceId: signedIn.workspace.id, grantScope: grant, consentEpoch: 1,
    };
    await checkpointStore(proof, () => null).signOut();
  }
  await clearStoredOrders();
}
export function NavigationGuard({ children }: { children: ReactNode }) {
  const blockers = useRef(new Map<string, NavigationDecision>()),
    [dirty, setDirty] = useState(false),
    pending = useRef(false),
    approvedDocumentNavigation = useRef(false),
    routerDecision = useRef(false);
  const { confirm } = useConfirm();
  const { session } = useServices();
  const register = useCallback(
    (id: string, message: string | null, decide?: () => Promise<boolean>) => {
      if (message)
        blockers.current.set(id, { message, ...(decide ? { decide } : {}) });
      else blockers.current.delete(id);
      setDirty(blockers.current.size > 0);
    },
    [],
  );
  const ask = useCallback(async () => {
    if (pending.current) return false;
    pending.current = true;
    try {
      return await decideNavigation([...blockers.current.values()], (message) =>
        confirm({
          title: "Leave this page?",
          message,
          confirmLabel: "Leave page",
          cancelLabel: "Stay",
          danger: true,
        }),
      );
    } finally {
      pending.current = false;
    }
  }, [confirm]);
  // Back can run before React Router receives a callback from the next render.
  const blocked = useBlocker(
    ({ currentLocation, nextLocation }) =>
      blockers.current.size > 0 &&
      currentLocation.pathname !== nextLocation.pathname,
  );
  useEffect(() => {
    if (blocked.state === "blocked" && !routerDecision.current) {
      routerDecision.current = true;
      void ask()
        .then((leave) => {
          if (leave) blocked.proceed();
          else blocked.reset();
        })
        .finally(() => {
          routerDecision.current = false;
        });
    }
  }, [blocked, ask]);
  useEffect(() => {
    const unload = (event: BeforeUnloadEvent) => {
      if (approvedDocumentNavigation.current) return;
      event.preventDefault();
      event.returnValue = "";
    };
    const pageShown = () => {
      approvedDocumentNavigation.current = false;
    };
    const click = (event: MouseEvent) => {
      if (
        event.defaultPrevented ||
        event.button !== 0 ||
        event.metaKey ||
        event.ctrlKey ||
        event.shiftKey ||
        event.altKey
      )
        return;
      const anchor = (event.target as Element).closest<HTMLAnchorElement>(
        "a[href]",
      );
      if (
        !anchor ||
        anchor.download ||
        (anchor.target && anchor.target !== "_self")
      )
        return;
      const destination = new URL(anchor.href, location.href);
      if (
        destination.origin === location.origin &&
        destination.pathname === location.pathname &&
        destination.search === location.search
      )
        return;
      event.preventDefault();
      void ask().then((leave) => {
        if (leave) {
          approvedDocumentNavigation.current = true;
          location.assign(destination.href);
        }
      });
    };
    const submit = (event: SubmitEvent) => {
      const form = event.target;
      if (
        event.defaultPrevented ||
        !(form instanceof HTMLFormElement) ||
        !form.hasAttribute("data-navigation")
      )
        return;
      const destination = new URL(form.action, location.href);
      const logout = form.method.toLowerCase() === "post" &&
        destination.origin === location.origin && destination.pathname === "/logout";
      if (!dirty && !logout) return;
      event.preventDefault();
      void (dirty ? ask() : Promise.resolve(true)).then(async (leave) => {
        if (!leave) return;
        if (logout) {
          // Local browser storage must not delay native sign-out indefinitely.
          let deadline: ReturnType<typeof setTimeout> | undefined;
          const timeout = new Promise<void>(resolve => { deadline = setTimeout(resolve, 750); });
          try { await Promise.race([purgeOrders(session.getSnapshot()), timeout]); }
          catch { /* The login still ends. */ }
          finally { clearTimeout(deadline); }
          // Last, so nothing settling during the wait leaves a key behind.
          clearRoutineContinuation();
          clearSavedDrafts();
          clearRaccoon();
        }
        approvedDocumentNavigation.current = true;
        HTMLFormElement.prototype.submit.call(form);
      });
    };
    if (dirty) {
      window.addEventListener("beforeunload", unload);
      window.addEventListener("pageshow", pageShown);
      document.addEventListener("click", click);
    }
    document.addEventListener("submit", submit);
    return () => {
      window.removeEventListener("beforeunload", unload);
      window.removeEventListener("pageshow", pageShown);
      document.removeEventListener("click", click);
      document.removeEventListener("submit", submit);
    };
  }, [dirty, ask, session]);
  return <Context value={register}>{children}</Context>;
}
export function useNavigationBlocker(
  id: string,
  active: boolean,
  message: string,
  decide?: () => Promise<boolean>,
) {
  const register = useContext(Context);
  useLayoutEffect(() => {
    register(id, active ? message : null, decide);
    return () => register(id, null);
  }, [register, id, active, message, decide]);
}
