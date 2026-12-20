import {
  checkpointStore, onCheckpointChange, type BrowserProof, type CheckpointRead, type CheckpointSubmission,
  type CheckpointVersion,
} from "./checkpoint-store.ts";
import type { WorkshopState } from "./types.ts";

type Store = ReturnType<typeof checkpointStore>;
type Entry = Extract<CheckpointRead, { version: CheckpointVersion }>;
type LocalSubmission = { key: string; version: CheckpointVersion; previous: View };
type View = {
  mode: "checking" | "off" | "ready" | "kept" | "offer" | "review" | "warning";
  message?: string;
  entry?: Entry;
  covered?: number;
};
const checking: View = { mode: "checking" };

async function digest(value: unknown) {
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(value)));
  return Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, "0")).join("");
}

export const sameCheckpoint = (a: CheckpointVersion, b: CheckpointVersion) =>
  a.activation === b.activation && a.playlist === b.playlist && a.revision === b.revision;

export function createCheckpointSession(playlist: string, state: () => WorkshopState, dirty: () => boolean) {
  const listeners = new Set<() => void>();
  let view = checking;
  let store: Store | null = null;
  let proofNow: (() => BrowserProof | null) | null = null;
  let version: CheckpointVersion | null = null;
  let ownsVersion = false;
  let enabled = false;
  let authorityPending = true;
  let authorityTicket = 0;
  let retained = false;
  let incomplete = false;
  let replaceEarlier = false;
  let queue = Promise.resolve();
  let editTicket = 0;
  let submission: LocalSubmission | null = null;
  let advancedSubmission: LocalSubmission | null = null;

  const set = (next: View) => {
    view = next;
    listeners.forEach(fn => fn());
  };
  function warn(message: string) {
    set({ mode: "warning", message, ...(view.entry && { entry: view.entry }) });
  }
  function afterWrites<T>(run: () => Promise<T>) {
    const result = queue.then(run);
    queue = result.then(() => {}, () => {});
    return result;
  }
  function install(entry: Entry) {
    version = entry.version;
    retained = entry.kind !== "empty";
    incomplete = entry.kind === "staged-only" ||
      (entry.kind === "order" && entry.coverage === "incomplete");
    if (entry.kind === "empty") {
      ownsVersion = true;
      set({ mode: "ready" });
    } else {
      ownsVersion = false;
      set({ mode: entry.kind === "submission" ? "review" : "offer", entry });
    }
  }
  async function read(active: Store, baseline = state().baseline, snapshot = state().baselineSnapshotId) {
    return active.read(playlist, baseline, snapshot);
  }
  function observe(entry: Entry) {
    // The conditional revision is authoritative even if another tab settles
    // the request before this editor receives its original operation receipt.
    if (submission && !sameCheckpoint(submission.version, entry.version)) {
      advancedSubmission = submission;
      submission = null;
    }
    if (version && !sameCheckpoint(version, entry.version) && dirty()) {
      ownsVersion = false;
      retained = entry.kind !== "empty";
      version = entry.version;
      set({ mode: entry.kind === "submission" ? "review" : "warning", entry,
        message: "Another tab changed the browser draft. Your current edits are still in this tab." });
      return;
    }
    if (entry.kind === "empty" && !ownsVersion && dirty() && version) return;
    if (ownsVersion && version && sameCheckpoint(version, entry.version)) {
      if (submission || entry.kind === "submission") set({ mode: "review", entry });
      else if (incomplete) warn("Only the earlier order is kept. Source changes stay in this tab.");
      else if (retained) set({ mode: "kept", entry, ...(view.covered !== undefined && { covered: view.covered }) });
      else set({ mode: "ready" });
      return;
    }
    install(entry);
  }
  async function open(active: Store, current: () => BrowserProof | null, enable = false) {
    await afterWrites(async () => {
      if (store !== active) return;
      const consent = await (enable ? active.optIn() : active.visit());
      if (store !== active || !current()) return;
      authorityPending = false;
      if (consent.kind === "off") {
        enabled = retained || !!submission;
        if (enabled) {
          warn("Browser recovery could not verify the previously kept draft.");
          return;
        }
        version = null;
        ownsVersion = incomplete = replaceEarlier = false;
        set({ mode: "off" });
        return;
      }
      if (consent.kind !== "enabled") {
        warn("Browser storage is unavailable. Keep this tab open to retain your edits.");
        return;
      }
      enabled = true;
      const entry = await read(active);
      if (store !== active) return;
      if (!("version" in entry)) {
        warn("The saved browser order could not be checked. Check it again before saving.");
        return;
      }
      observe(entry);
    });
  }
  function connect(proof: BrowserProof, current: () => BrowserProof | null) {
    const active = checkpointStore(proof, current);
    authorityTicket++;
    authorityPending = true;
    store = active;
    proofNow = current;
    void open(active, current);
    const unsubscribe = onCheckpointChange(() => { void open(active, current); });
    return () => {
      unsubscribe();
      if (store === active) {
        store = proofNow = null;
        suspendAuthority();
      }
    };
  }
  function suspendAuthority() {
    authorityTicket++;
    authorityPending = true;
  }
  async function inspectUnverifiedAuthority(proof: BrowserProof, current: () => BrowserProof | null) {
    const ticket = ++authorityTicket;
    const consent = await checkpointStore(proof, current).visit();
    if (ticket !== authorityTicket || !current()) return;
    enabled = consent.kind === "enabled" || retained || !!submission;
    authorityPending = false;
  }
  function enable() {
    if (store && proofNow) return open(store, proofNow, true);
  }
  function recheck() {
    if (store && proofNow) return open(store, proofNow);
  }
  function capture(clean: boolean, key?: string, unsupported = false) {
    const active = store;
    if (!active || !version || !ownsVersion || view.mode === "review") return;
    const { baseline, working, baselineSnapshotId, staging, revision, sourceError } = state();
    const ticket = ++editTicket;
    const mixed = unsupported || !!sourceError || staging.length > 0;
    const focusSlot = key === undefined ? -1 : working.findIndex(row => row.key === key);
    if (mixed) warn("Inbox and Archive changes stay in this tab.");
    else if (!incomplete || replaceEarlier) set({ mode: "checking" });
    void afterWrites(async () => {
      if (store !== active || !version || !ownsVersion || (incomplete && !replaceEarlier)) return;
      const hadOrder = retained && (!incomplete || replaceEarlier);
      const result = clean && !mixed
        ? await active.deleteNow(playlist, version)
        : mixed ? await active.markIncomplete(playlist, version)
          : await active.write(playlist, version, {
            baseline, working, snapshot: baselineSnapshotId, staging, coverage: "complete",
            ...(focusSlot >= 0 && { focusSlot }),
          }, replaceEarlier);
      if (result.kind === "committed") {
        version = result.version;
        retained = !clean || mixed;
        incomplete = mixed;
        replaceEarlier = false;
        if (store !== active || (!mixed && ticket !== editTicket)) return;
        if (mixed) warn(hadOrder
          ? "Earlier draft kept on this browser. Inbox and Archive changes stay in this tab."
          : "Inbox and Archive changes stay in this tab.");
        else if (clean) set({ mode: "ready" });
        else set({ mode: "kept", covered: revision });
        return;
      }
      if (result.kind === "invalid" && !mixed) {
        const marked = await active.markIncomplete(playlist, version);
        if (marked.kind === "committed") {
          version = marked.version;
          retained = incomplete = true;
          replaceEarlier = false;
          if (store === active) warn(hadOrder
            ? "These tracks could not be kept. The earlier browser order is preserved."
            : "These tracks could not be kept on this browser.");
          return;
        }
      }
      ownsVersion = false;
      warn(result.kind === "conflict"
        ? "Another tab changed the browser order. Your current changes are still in this tab."
        : "This edit could not be kept on this browser. Your current changes are still in this tab.");
    });
  }
  async function remove(expected: CheckpointVersion) {
    const active = store;
    return afterWrites(async () => {
      if (!active || active !== store || !version || !sameCheckpoint(expected, version)) {
        warn("The browser order changed. Check it again before deleting.");
        return false;
      }
      const result = await active.deleteNow(playlist, expected);
      if (active !== store) return false;
      if (result.kind !== "committed") {
        warn("The browser order could not be deleted. Check it again before deleting.");
        return false;
      }
      install({ kind: "empty", version: result.version });
      replaceEarlier = false;
      return true;
    });
  }
  function retire() {
    const active = store;
    void afterWrites(async () => {
      if (!active || store !== active || !ownsVersion || !version || !retained || submission) return;
      const result = await active.deleteNow(playlist, version);
      if (result.kind === "committed") install({ kind: "empty", version: result.version });
      else warn("The earlier browser order could not be removed.");
    });
  }
  function adopt(entry: Extract<Entry, { kind: "order" }>, revision: number) {
    ownsVersion = true;
    replaceEarlier = entry.coverage === "incomplete";
    set({ mode: "kept", entry, covered: revision });
  }
  async function verify(expected: CheckpointVersion) {
    const active = store;
    return afterWrites(async () => {
      if (!active || store !== active || !version || !sameCheckpoint(expected, version)) return null;
      const entry = await read(active);
      return store === active && "version" in entry && sameCheckpoint(expected, entry.version) ? entry : null;
    });
  }
  async function fence(
    key: string, body: unknown, desired: readonly string[], valid: () => boolean,
    independent: () => Promise<boolean>,
  ) {
    return afterWrites(async () => {
      if (!valid()) return false;
      // Recovery is optional until this editor has observed browser consent.
      if (authorityPending) return false;
      if (!enabled) return true;
      const active = store;
      if (!version || submission) return false;
      if (!active) return !retained;
      if (!ownsVersion || !retained) {
        const latest = await read(active);
        if (!valid() || active !== store) return false;
        if (latest.kind === "submission") {
          const { orderDigest } = latest.submission;
          if (orderDigest === undefined || orderDigest === await digest(desired) || !await independent())
            return false;
          const confirmed = await read(active);
          return valid() && active === store && confirmed.kind === "submission" &&
            sameCheckpoint(latest.version, confirmed.version);
        }
        // A separate editor may save its own reviewed draft. It cannot change
        // another tab's order record or adopt its compare-and-swap version.
        if ("version" in latest) return true;
        if (latest.kind === "unavailable" && !retained) return true;
        warn("Browser storage could not verify the kept draft. Restore storage access and check it again.");
        return false;
      }
      const [requestDigest, orderDigest] = await Promise.all([digest(body), digest(desired)]);
      if (!valid() || active !== store) return false;
      const request = { key, digest: requestDigest, orderDigest };
      const result = await active.fence(playlist, version, request);
      if (result.kind !== "committed") {
        warn("The browser order could not be protected. Check it before saving.");
        return false;
      }
      version = result.version;
      submission = { key: request.key, version, previous: view };
      set({ mode: "review", entry: { kind: "submission", version, submission: request } });
      return true;
    });
  }
  function resolve(key: string, saved: boolean) {
    const active = store;
    void afterWrites(async () => {
      if (!active || active !== store) return;
      const local = submission ?? advancedSubmission;
      const original = local?.key === key ? local : null;
      const pending = original ?? (view.entry?.kind === "submission"
        ? { key: view.entry.submission.key, version: view.entry.version } : null);
      if (pending?.key !== key) return;
      const result = await active.resolveSubmission(playlist, pending.version, saved);
      if (result.kind === "conflict") {
        const latest = await read(active);
        if (store !== active || !("version" in latest)) return;
        const successor = original?.version && {
          ...original.version,
          revision: original.version.revision + 1,
        };
        if (successor && sameCheckpoint(successor, latest.version) &&
            (saved ? latest.kind === "empty" : latest.kind !== "empty" && latest.kind !== "submission")) {
          // A different tab resolved the same marker. The original editor's
          // receipt authorizes using that resolved slot, never a newer one.
          submission = advancedSubmission = null;
          install(latest);
          if (!saved && original) {
            ownsVersion = true;
            set(original.previous);
          }
        } else {
          observe(latest);
        }
        return;
      }
      if (result.kind !== "committed") return;
      submission = advancedSubmission = null;
      version = result.version;
      if (saved) install({ kind: "empty", version });
      else if (original && ownsVersion) {
        set(original.previous);
      } else {
        const entry = await read(active);
        if (active === store && "version" in entry) install(entry);
      }
    });
  }
  return {
    connect, suspendAuthority, inspectUnverifiedAuthority, enable, recheck, capture, remove, retire, adopt, verify, fence, resolve,
    deleteVersion: () => retained && view.entry?.kind !== "submission" &&
      (ownsVersion || view.mode === "offer") ? version : null,
    canLeave: async (revision: number) => {
      if (view.covered !== revision || !version) return false;
      const entry = await verify(version);
      return state().revision === revision && view.covered === revision && entry?.kind === "order";
    },
    getSnapshot: () => view,
    subscribe(fn: () => void) {
      listeners.add(fn);
      return () => { listeners.delete(fn); };
    },
  };
}
