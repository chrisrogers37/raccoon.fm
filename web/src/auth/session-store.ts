import type { SessionContext } from "../api/contracts.ts";
export type SessionState =
  | { status: "pending" }
  | { status: "ready"; session: SessionContext }
  | { status: "error"; error: Error };
export function createSessionStore(
  fetchSession: (signal?: AbortSignal) => Promise<SessionContext>,
) {
  let state: SessionState = { status: "pending" };
  let pending: Promise<void> | undefined;
  let revalidating: Promise<SessionContext | null> | undefined;
  let generation = 0;
  let published = 0;
  const listeners = new Set<() => void>();
  const update = (value: SessionState) => {
    state = value;
    listeners.forEach((listener) => listener());
  };
  const load = () => {
    if (pending) return pending;
    if (state.status === "ready") return Promise.resolve();
    pending = fetchSession()
      .then(
        (session) => update({ status: "ready", session }),
        (error) =>
          update({
            status: "error",
            error:
              error instanceof Error ? error : new Error("Session unavailable"),
          }),
      )
      .finally(() => {
        pending = undefined;
      });
    return pending;
  };
  function readSession(signal?: AbortSignal, isCurrent = () => true) {
    const started = ++generation;
    return fetchSession(signal).then((session) => {
      if (started !== generation || signal?.aborted || !isCurrent()) return null;
      published = started;
      update({ status: "ready", session });
      return session;
    });
  }
  /** Reads again without passing through pending, so mounted pages keep their state.
   * A newer read cancels this one only once that read has answered. Rejects when
   * neither has, leaving the last session in place. */
  async function reread(): Promise<void> {
    if (pending) await pending;
    revalidating = undefined;
    const started = ++generation;
    try {
      const session = await fetchSession();
      if (published >= started) return;
      published = started;
      update({ status: "ready", session });
    } catch (error) {
      if (published < started) throw error;
    }
  }
  function revalidateOrThrow(): Promise<SessionContext | null> {
    if (pending)
      return pending.then(() => {
        if (state.status === "error") throw state.error;
        return state.status === "ready" ? state.session : null;
      });
    if (!revalidating) {
      const request = readSession().finally(() => {
        if (revalidating === request) revalidating = undefined;
      });
      revalidating = request;
    }
    return revalidating;
  }
  return {
    getSnapshot: () => state,
    subscribe: (listener: () => void) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    load,
    reread,
    refresh: () => {
      generation++;
      revalidating = undefined;
      update({ status: "pending" });
      return load();
    },
    /** A scoped caller needs a fresh read and may be gone before it finishes. */
    revalidate: async (signal?: AbortSignal, isCurrent = () => true) => {
      try {
        if (!signal) return await revalidateOrThrow();
        if (pending) await pending;
        if (signal.aborted || !isCurrent()) return null;
        revalidating = undefined;
        return await readSession(signal, isCurrent);
      } catch {
        return null;
      }
    },
    revalidateOrThrow,
    consumeNotice: () => {
      if (state.status === "ready" && state.session.notice)
        update({
          status: "ready",
          session: { ...state.session, notice: null },
        });
    },
  };
}
export type SessionStore = ReturnType<typeof createSessionStore>;
