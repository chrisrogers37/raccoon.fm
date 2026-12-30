import {
  checkpointStore, onCheckpointChange, type BrowserProof, type CheckpointRead,
  type CheckpointVersion,
} from "./checkpoint-store.ts";
import { receiptNeedsAttention } from "./permissions.ts";
import type { WorkshopState } from "./types.ts";

type Store = ReturnType<typeof checkpointStore>;
type Entry = Extract<CheckpointRead, { version: CheckpointVersion }>;
type LocalSubmission = { key: string; version: CheckpointVersion; previous: View; live: boolean };
type View = {
  mode: "checking" | "saving" | "off" | "ready" | "kept" | "offer" | "review" | "warning";
  message?: string;
  entry?: Entry;
  covered?: number;
  preferenceOnly?: boolean;
  storageUnavailable?: boolean;
};
type CompletedEdit = Pick<WorkshopState, "baseline" | "working" | "baselineSnapshotId" | "staging" | "revision"> & {
  clean: boolean;
  mixed: boolean;
  focusSlot: number;
  editedAt: number;
};
const checking: View = { mode: "checking" };

export async function checkpointDigest(value: unknown) {
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(value)));
  return Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, "0")).join("");
}

export const sameCheckpoint = (a: CheckpointVersion, b: CheckpointVersion) =>
  a.activation === b.activation && a.playlist === b.playlist && a.revision === b.revision;

export function createCheckpointSession(
  playlist: string, state: () => WorkshopState, dirty: () => boolean,
  authorityChanged: (editingVolatile?: boolean) => void = () => {},
) {
  const listeners = new Set<() => void>();
  let view = checking;
  let store: Store | null = null;
  let proofNow: (() => BrowserProof | null) | null = null;
  let consentProbe: Store | null = null;
  let version: CheckpointVersion | null = null;
  let ownsVersion = false;
  let enabled = false;
  let authorityPending = true;
  let editsPaused = true;
  let editWait: ReturnType<typeof setTimeout> | undefined;
  let authorityTicket = 0;
  let retained = false;
  let incomplete = false;
  let replaceEarlier = false;
  let queue = Promise.resolve();
  let editTicket = 0;
  let interrupted: { edit: CompletedEdit; expected: CheckpointVersion } | null = null;
  let submission: LocalSubmission | null = null;
  let settlement: { key: string; saved: boolean } | null = null;
  const holdsDraft = () => retained || submission?.live === true;

  const set = (next: View) => {
    view = next;
    listeners.forEach(fn => fn());
  };
  function setAuthorityPending(pending: boolean) {
    const changed = authorityPending !== pending;
    authorityPending = pending;
    if (!pending) {
      clearTimeout(editWait);
      editWait = undefined;
      editsPaused = false;
    } else {
      if (changed) editsPaused = true;
      if (editsPaused && editWait === undefined) {
        // Let people continue in memory if a proof or browser lock stalls.
        // Save still waits for the durable decision so a lost reply cannot be bypassed.
        editWait = setTimeout(() => {
          editWait = undefined;
          editsPaused = false;
          authorityChanged(true);
        }, 3500);
      }
    }
    if (changed) authorityChanged();
  }
  function warn(message: string, preferenceOnly = false) {
    set({ mode: "warning", message, preferenceOnly, ...(view.entry && { entry: view.entry }) });
  }
  function storageUnavailable() {
    set({ mode: "warning", message: "Browser storage is unavailable. Keep this tab open to retain your edits.",
      preferenceOnly: !holdsDraft(), storageUnavailable: true });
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
  async function read(active: Store) {
    return active.read(playlist, state().baseline, state().baselineSnapshotId);
  }
  function observe(entry: Entry) {
    // The conditional revision is authoritative even if another tab settles
    // the request before this editor receives its original operation receipt.
    if (submission?.live && !sameCheckpoint(submission.version, entry.version)) submission.live = false;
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
      if (submission?.live || entry.kind === "submission") set({ mode: "review", entry });
      else if (entry.kind === "unverified") set({ mode: "offer", entry });
      else if (incomplete) warn("Only the earlier order is kept. Source changes stay in this tab.");
      else if (view.mode === "saving") return; // A read of the previous order cannot confirm a queued edit.
      else if (retained && dirty() && view.covered !== state().revision)
        warn("Only the earlier order is kept. Your latest edits are still in this tab.");
      else if (retained) set({ mode: "kept", entry, ...(view.covered !== undefined && { covered: view.covered }) });
      else set({ mode: "ready" });
      return;
    }
    install(entry);
  }
  function stillCurrent(edit: CompletedEdit) {
    const live = state();
    return dirty() && !submission && live.revision === edit.revision &&
      live.working === edit.working && live.baseline === edit.baseline &&
      live.baselineSnapshotId === edit.baselineSnapshotId && !live.staging.length &&
      !live.sourceError && !live.sourceHandoff &&
      !live.retainedSourceWork.some(work => work.status !== "complete" && work.open !== false) &&
      live.receipt?.status !== "submitting" && live.receipt?.status !== "accepted" &&
      !receiptNeedsAttention(live.receipt);
  }
  async function open(active: Store, current: () => BrowserProof | null, enable = false) {
    await afterWrites(async () => {
      if (store !== active) return;
      const consent = await (enable ? active.optIn() : active.visit());
      if (store !== active || !current()) return;
      if (consent.kind !== "enabled") interrupted = null;
      if (consent.kind === "off") {
        setAuthorityPending(false);
        enabled = holdsDraft();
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
        setAuthorityPending(false);
        storageUnavailable();
        return;
      }
      enabled = true;
      const entry = await read(active);
      if (store !== active || !current()) return;
      const pending = interrupted;
      interrupted = null;
      setAuthorityPending(false);
      if (!("version" in entry)) {
        warn("The saved browser order could not be checked. Check it again before saving.");
        return;
      }
      // Finish inside this queue turn, before a waiting Save can inspect the slot.
      // A suspended transaction may already have committed. Never retry across
      // a version change, even if the other order looks identical.
      // Only explicit resumption authorizes replacing an earlier, incomplete order.
      const eligible = replaceEarlier
        ? entry.kind === "order" && entry.coverage === "incomplete"
        : entry.kind === "empty" || (entry.kind === "order" && entry.coverage === "complete");
      if (pending && eligible && ownsVersion && version &&
          sameCheckpoint(version, pending.expected) && sameCheckpoint(entry.version, pending.expected)) {
        if (stillCurrent(pending.edit)) await persistEdit(active, pending.edit, editTicket, true);
        else warn("This edit could not be kept on this browser. Check the current draft before leaving.");
      } else observe(entry);
      settleWhenConnected();
    });
  }
  function connect(proof: BrowserProof, current: () => BrowserProof | null) {
    const active = checkpointStore(proof, current);
    suspendAuthority();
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
    setAuthorityPending(true);
    consentProbe = null;
  }
  async function inspectUnverifiedAuthority(proof: BrowserProof, current: () => BrowserProof | null) {
    suspendAuthority();
    const ticket = authorityTicket;
    const active = checkpointStore(proof, current);
    const consent = await active.visit();
    if (ticket !== authorityTicket || !current()) return;
    consentProbe = active;
    enabled = consent.kind === "enabled" || holdsDraft();
    setAuthorityPending(false);
    set({ mode: "warning", message: "Browser recovery could not confirm your access. Reopen Workshop to try again.",
      preferenceOnly: true, storageUnavailable: consent.kind === "unavailable" });
  }
  function enable() {
    if (store && proofNow) return open(store, proofNow, true);
  }
  function recheck() {
    if (store && proofNow) return open(store, proofNow);
  }
  function capture(clean: boolean, key?: string, unsupported = false) {
    interrupted = null;
    const { baseline, working, baselineSnapshotId, staging, revision, sourceError } = state();
    const mixed = unsupported || !!sourceError || staging.length > 0;
    const focusSlot = key === undefined ? -1 : working.findIndex(row => row.key === key);
    if (store && version && ownsVersion && view.mode !== "review" && !authorityPending) {
      recordEdit(store, {
        baseline, working, baselineSnapshotId, staging, revision, clean, mixed, focusSlot, editedAt: Date.now(),
      });
    } else if (view.mode === "saving") {
      editTicket++;
      warn("Your latest edits are still in this tab. Check browser recovery before leaving.");
    }
  }
  function recordEdit(active: Store, edit: CompletedEdit) {
    const ticket = ++editTicket;
    if (edit.mixed) warn("Inbox and Archive changes stay in this tab.");
    else if (!incomplete || replaceEarlier) set({
      mode: "saving", message: "Updating this browser’s draft. Wait before reloading or closing this tab.",
    });
    void afterWrites(() => persistEdit(active, edit, ticket));
  }
  async function persistEdit(active: Store, edit: CompletedEdit, ticket: number, retry = false) {
    const { baseline, working, baselineSnapshotId, staging, revision, clean, mixed, focusSlot } = edit;
    if (!version || !ownsVersion || (incomplete && !replaceEarlier)) return;
    const hadOrder = retained;
    const result = store !== active ? { kind: "off" as const } : clean && !mixed
      ? await active.deleteNow(playlist, version)
      : mixed ? await active.markIncomplete(playlist, version)
        : await active.write(playlist, version, {
          baseline, working, snapshot: baselineSnapshotId, staging, coverage: "complete",
          ...(focusSlot >= 0 && { focusSlot }),
        }, replaceEarlier, edit.editedAt);
    if (result.kind === "off" && store !== active) {
      if (ticket === editTicket && !clean && !mixed) {
        interrupted = { edit, expected: version };
      } else if (ticket === editTicket && view.mode === "saving") {
        set(checking);
      }
      return;
    }
    if (result.kind === "committed") {
      version = result.version;
      retained = !clean || mixed;
      incomplete = mixed;
      replaceEarlier = false;
      if (store !== active) {
        if (ticket === editTicket && view.mode === "saving") set(checking);
        return;
      }
      if (!mixed && ticket !== editTicket) return;
      if (mixed) warn(hadOrder
        ? "Earlier draft kept on this browser. Inbox and Archive changes stay in this tab."
        : "Inbox and Archive changes stay in this tab.");
      else if (clean) set({ mode: "ready" });
      else set({ mode: "kept", covered: revision });
      return;
    }
    if (result.kind === "invalid" && !mixed && !retry) {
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
  function cancelRetry() {
    editTicket++;
    interrupted = null;
    if (view.mode === "saving") set(checking);
  }
  function releaseEditor() {
    cancelRetry();
    ownsVersion = replaceEarlier = false;
    set(checking);
  }
  function retire() {
    cancelRetry();
    const active = store;
    void afterWrites(async () => {
      if (!active || store !== active || !ownsVersion || !version || !retained || submission?.live) return;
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
    verifySave: (reason: "unavailable-storage" | "independent-order") => Promise<boolean>,
  ) {
    return afterWrites(async () => {
      if (!valid()) return false;
      if (authorityPending) return false;
      const active = store;
      const verifyWithoutStorage = async (probe: Store) => {
        if (holdsDraft()) return false;
        if (!view.storageUnavailable) {
          storageUnavailable();
          return false;
        }
        return await verifySave("unavailable-storage") &&
          valid() && !authorityPending && probe === (store ?? consentProbe);
      };
      // Another tab may have enabled recovery since this editor checked.
      // Broadcast is only a view notification, never proof that a slot is empty.
      if (!enabled) {
        const probe = active ?? consentProbe;
        if (!probe) return false;
        const consent = await probe.visit();
        if (!valid() || authorityPending || probe !== (store ?? consentProbe)) return false;
        if (consent.kind === "unavailable") return verifyWithoutStorage(probe);
        if (consent.kind !== "enabled") return !holdsDraft();
        enabled = true;
      }
      if (!active || submission?.live) return false;
      if (!ownsVersion || !retained || !version) {
        const latest = await read(active);
        if (!valid() || active !== store) return false;
        if (latest.kind === "submission") {
          const { orderDigest } = latest.submission;
          if (orderDigest === undefined || orderDigest === await checkpointDigest(desired) || !await verifySave("independent-order"))
            return false;
          const confirmed = await read(active);
          return valid() && active === store && confirmed.kind === "submission" &&
            sameCheckpoint(latest.version, confirmed.version);
        }
        // A separate editor may save its own reviewed draft. It cannot change
        // another tab's order record or adopt its compare-and-swap version.
        if ("version" in latest) return true;
        if (latest.kind === "unavailable" && version) return verifyWithoutStorage(active);
        warn("Browser storage could not verify the kept draft. Restore storage access and check it again.");
        return false;
      }
      const [requestDigest, orderDigest] = await Promise.all([checkpointDigest(body), checkpointDigest(desired)]);
      if (!valid() || active !== store) return false;
      const request = { key, digest: requestDigest, orderDigest };
      const previous = view;
      const result = await active.fence(playlist, version, request);
      if (result.kind !== "committed" && result.kind !== "suspended-fence") {
        if (active === store) warn("The browser order could not be protected. Check it before saving.");
        return false;
      }
      version = result.version;
      submission = { key, version, previous, live: true };
      // Keep conditional ownership for no-send cleanup even when this proof
      // no longer permits a status display or an admission request.
      if (result.kind === "suspended-fence" || active !== store || !valid()) return false;
      set({ mode: "review", entry: { kind: "submission", version, submission: request } });
      return true;
    });
  }
  function resolve(key: string, saved: boolean) {
    if (submission?.key !== key &&
        (view.entry?.kind !== "submission" || view.entry.submission.key !== key)) return;
    settlement = { key, saved };
    settleWhenConnected();
  }
  function settleWhenConnected() {
    const active = store;
    if (!active || !settlement) return;
    void afterWrites(async () => {
      if (active !== store || !settlement) return;
      const confirmed = settlement;
      const { key, saved } = confirmed;
      const original = submission?.key === key ? submission : null;
      const pending = original ?? (view.entry?.kind === "submission"
        ? { key: view.entry.submission.key, version: view.entry.version } : null);
      if (pending?.key !== key) {
        settlement = null;
        return;
      }
      const result = await active.resolveSubmission(playlist, pending.version, saved);
      if (result.kind === "conflict") {
        const latest = await read(active);
        if (store !== active || !("version" in latest)) return;
        if (settlement === confirmed) settlement = null;
        const successor = original && {
          ...original.version,
          revision: original.version.revision + 1,
        };
        if (successor && sameCheckpoint(successor, latest.version) &&
            (saved ? latest.kind === "empty" : latest.kind !== "empty" && latest.kind !== "submission")) {
          // A different tab resolved the same marker. The original editor's
          // receipt authorizes using that resolved slot, never a newer one.
          submission = null;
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
      if (result.kind !== "committed" || store !== active) return;
      if (settlement === confirmed) settlement = null;
      submission = null;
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
    connect, suspendAuthority, inspectUnverifiedAuthority, enable, recheck, capture, remove, retire, releaseEditor, adopt, verify, fence, resolve,
    awaitingAuthority: () => editsPaused,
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
