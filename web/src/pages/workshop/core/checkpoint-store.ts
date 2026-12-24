import { count, digest, id, record } from "../../../api/guards.ts";
import { checkpointTransaction, databaseName, readRequest } from "./checkpoint-db.ts";
import {
  encodeStoredOrder,
  isStoredOrder,
  restoreStoredOrder,
  storageKey,
  type CheckpointEdit,
  type StoredOrder,
} from "./checkpoint-record.ts";
import type { CheckpointScope } from "./checkpoint.ts";
import type { Occurrence } from "./types.ts";

const lifetime = 7 * 24 * 60 * 60 * 1000;
// A failed durable fence still suspends this document, including rebuilt adapters.
const suspendedEpochs = new Map<string, number>();

// The caller supplies fresh login and grant evidence independently of local opt-in.
export type BrowserProof = Omit<CheckpointScope, "playlistId"> & {
  readonly consentEpoch: number;
};

type Consent = { epoch: number; activation: string | null };
export type CheckpointVersion = { readonly activation: string; readonly playlist: string; readonly revision: number };
export type CheckpointSubmission = {
  readonly key: string;
  readonly digest: string;
  readonly orderDigest?: string;
};
const changes = "raccoon.fm.workshop.checkpoint-changes";
let documentTag: string | undefined;

function broadcastChange() {
  try {
    const channel = new BroadcastChannel(changes);
    channel.postMessage(documentTag ??= crypto.randomUUID());
    channel.close();
  } catch { /* Conditional transactions also protect browsers without broadcast. */ }
}

export function onCheckpointChange(listener: () => void) {
  try {
    const channel = new BroadcastChannel(changes);
    channel.onmessage = event => {
      if (typeof event.data === "string" && event.data !== documentTag) listener();
    };
    return () => channel.close();
  } catch {
    return () => {};
  }
}
type Version = CheckpointVersion;
type Slot = {
  revision: number;
  order: StoredOrder | null;
  incomplete: boolean;
  editedAt?: number;
  submission?: CheckpointSubmission;
};
type UnverifiedSlot = { revision: number; unverified: true };
type Failure = { kind: "off" | "conflict" | "invalid" | "unavailable" | "incomplete" };
type SuspendedFence = { kind: "suspended-fence"; version: Version };
type WriteResult = Failure | SuspendedFence | { kind: "committed"; version: Version };
export type CheckpointRead = Failure |
  { kind: "empty" | "staged-only" | "unverified"; version: Version } |
  { kind: "submission"; version: Version; submission: CheckpointSubmission } | {
  kind: "order";
  version: Version;
  rows: Occurrence[];
  editedAt: number;
  focusSlot: number | undefined;
  coverage: "incomplete" | "complete";
};

function login(value: BrowserProof | null) {
  return value && typeof value.actor === "string" && value.actor.trim() &&
    id(value.workspaceId) && digest(value.grantScope) && id(value.consentEpoch)
    ? { actor: value.actor, workspaceId: value.workspaceId, grantScope: value.grantScope }
    : null;
}

function consent(value: unknown): Consent | null {
  if (value === undefined) return null;
  if (!record(value) || !id(value.epoch) ||
      !(value.activation === null || (typeof value.activation === "string" && value.activation)))
    throw new Error("Invalid local consent");
  return { epoch: value.epoch, activation: value.activation };
}

function isSubmission(value: unknown): value is CheckpointSubmission {
  return record(value) && Object.keys(value).length === 2 + Number(Object.hasOwn(value, "orderDigest")) &&
    (!Object.hasOwn(value, "orderDigest") || digest(value.orderDigest)) &&
    typeof value.key === "string" && !!value.key.trim() && value.key.length <= 128 &&
    digest(value.digest);
}

const empty = (revision: number): Slot => ({ revision, order: null, incomplete: false });

function readSlot(value: unknown): Slot | UnverifiedSlot {
  if (value === undefined) return empty(0);
  if (!record(value) || !id(value.revision)) throw new Error("Invalid local order revision");
  if (typeof value.incomplete !== "boolean" ||
      (value.submission !== undefined && !isSubmission(value.submission)) ||
      (value.order === null
        ? (value.incomplete ? !count(value.editedAt) : value.editedAt !== undefined)
        : !isStoredOrder(value.order) || !count(value.editedAt) ||
          value.order.generation > value.revision))
    return { revision: value.revision, unverified: true };
  return value as Slot;
}

function nextRevision(slot: Pick<Slot, "revision">) {
  if (!id(slot.revision + 1)) throw new Error("Checkpoint revision exhausted");
  return slot.revision + 1;
}

// Remove the content but keep the version fence. A tab that once saw an empty
// playlist must not be able to put a delayed first edit after deletion.
async function sweep(orders: IDBObjectStore, now: number) {
  const expired = orders.index("editedAt").openCursor(IDBKeyRange.upperBound(now - lifetime));
  for (let cursor = await readRequest(expired); cursor; cursor = await readRequest(expired)) {
    // Even an unreadable payload must age out. Only the revision survives.
    const revision = cursor.value.revision;
    if (id(revision) && id(revision + 1)) cursor.update(empty(revision + 1));
    else cursor.update({ revision: null });
    cursor.continue();
  }
}

/** Sign-out: switch every sign-in's consent off, so an open tab cannot write an
 * order back, then delete all stored orders. */
export async function clearStoredOrders() {
  await checkpointTransaction(async settings => {
    const rows = settings.openCursor();
    for (let cursor = await readRequest(rows); cursor; cursor = await readRequest(rows)) {
      // A row without a readable epoch cannot authorize a write and is left as it is.
      const row: unknown = cursor.value;
      if (record(row) && id(row.epoch)) cursor.update({ epoch: row.epoch, activation: null });
      cursor.continue();
    }
  });
  broadcastChange();
  await checkpointTransaction(async (_, orders) => { await readRequest(orders.clear()); });
}

/** Best effort at app start: age out old orders without waiting for Workshop. */
export async function sweepStoredOrders(now = Date.now) {
  try {
    // Do not create the database just to find nothing in it.
    const existing = await indexedDB.databases?.();
    if (existing && !existing.some(db => db.name === databaseName)) return;
    await checkpointTransaction((_, orders) => sweep(orders, now()));
  } catch {
    // The next Workshop visit sweeps again.
  }
}

type Change =
  | { kind: "delete"; version: Version }
  | { kind: "stage"; version: Version }
  | { kind: "fence"; version: Version; submission: CheckpointSubmission }
  | { kind: "resolved"; version: Version; saved: boolean }
  | { kind: "write"; version: Version; order: StoredOrder; editedAt: number; replaceIncomplete: boolean };

export function checkpointStore(
  proof: BrowserProof | null,
  currentProof: () => BrowserProof | null,
  now = Date.now,
) {
  const owner = login(proof);
  const epoch = proof?.consentEpoch ?? 0;
  const scope = owner ? [owner.actor, owner.workspaceId, owner.grantScope] as const : null;
  const documentKey = scope ? JSON.stringify(scope) : null;
  const current = () => {
    if (!documentKey || !owner) return false;
    const fresh = currentProof();
    return (suspendedEpochs.get(documentKey) ?? 0) < epoch &&
      !!fresh && fresh.actor === owner.actor &&
      fresh.workspaceId === owner.workspaceId && fresh.grantScope === owner.grantScope &&
      fresh.consentEpoch === epoch;
  };
  const ownerKey = () => storageKey(["owner", ...scope!]);

  async function visit(enable = false): Promise<Failure | { kind: "enabled" }> {
    try {
      const key = current() ? await ownerKey() : null;
      const result = await checkpointTransaction(async (settings, orders) => {
        await sweep(orders, now());
        if (!key || !epoch || !current()) return false;
        const prior = consent(await readRequest(settings.get(key)));
        if (!current()) return false;
        if (prior && prior.epoch >= epoch) return prior.epoch === epoch && !!prior.activation;
        if (!enable) return false;
        orders.delete(IDBKeyRange.bound([key], [key, []]));
        settings.put({ epoch, activation: crypto.randomUUID() }, key);
        return true;
      });
      return { kind: result && current() ? "enabled" : "off" };
    } catch {
      return { kind: "unavailable" };
    }
  }

  // Local suspension is immediate, including if the purge fails. A new opt-in
  // requires a higher independently verified epoch. This never revokes remotely.
  async function signOut(): Promise<Failure | { kind: "cleared" | "purge-failed" }> {
    if (!documentKey) return { kind: "off" };
    suspendedEpochs.set(documentKey, Math.max(epoch, suspendedEpochs.get(documentKey) ?? 0));
    let fenced = false;
    try {
      const key = await ownerKey();
      // Commit suspension first so a failed or interrupted purge cannot revive access.
      fenced = await checkpointTransaction(async settings => {
        const prior = consent(await readRequest(settings.get(key)));
        if (prior && prior.epoch > epoch) return false;
        settings.put({ epoch, activation: null }, key);
        return true;
      });
      if (!fenced) return { kind: "conflict" };
      broadcastChange();
      const cleared = await checkpointTransaction(async (settings, orders) => {
        const prior = consent(await readRequest(settings.get(key)));
        if (prior?.epoch !== epoch || prior.activation !== null) return false;
        orders.delete(IDBKeyRange.bound([key], [key, []]));
        return true;
      });
      return { kind: cleared ? "cleared" : "conflict" };
    } catch {
      return { kind: fenced ? "purge-failed" : "unavailable" };
    }
  }

  async function access(playlistId: string, change?: Change): Promise<
    Failure | SuspendedFence | { kind: "slot"; slot: Slot | UnverifiedSlot; version: Version }
  > {
    if (!current()) return { kind: "off" };
    if (!playlistId.trim() || playlistId.length > 255) return { kind: "invalid" };
    const key = await ownerKey();
    const playlist = await storageKey(["playlist", key, playlistId]);
    const result = await checkpointTransaction(async (settings, orders) => {
      const local = consent(await readRequest(settings.get(key)));
      if (!local?.activation || local.epoch !== epoch || !current()) return "off";
      const address = [key, playlist];
      let slot = readSlot(await readRequest(orders.get(address)));
      if (!current()) return "off";
      const time = now();
      if (!("unverified" in slot) && slot.editedAt !== undefined) {
        if (time < slot.editedAt && !slot.submission) {
          slot = { revision: slot.revision, unverified: true };
        } else if (time - slot.editedAt >= lifetime) {
          slot = empty(nextRevision(slot));
          orders.put(slot, address);
        }
      }
      const activation = local.activation;
      if (change) {
        const expected = change.version;
        if (expected.activation !== activation || expected.playlist !== playlist ||
            expected.revision !== slot.revision) return "conflict";
        const revision = nextRevision(slot);
        if (change.kind === "resolved") {
          if ("unverified" in slot || !slot.submission) return "invalid";
          const { submission: _, ...retained } = slot;
          slot = change.saved ? empty(revision) : { ...retained, revision };
        } else if ("submission" in slot) return "conflict";
        else if (change.kind === "delete") slot = empty(revision);
        else if ("unverified" in slot) return "invalid";
        else if (change.kind === "fence") {
          if (!isSubmission(change.submission) || slot.editedAt === undefined) return "invalid";
          slot = { ...slot, revision, submission: change.submission };
        } else if (slot.incomplete && (change.kind !== "write" || !change.replaceIncomplete)) return "incomplete";
        else if (change.kind === "stage") {
          slot = { revision, order: slot.order, incomplete: true, editedAt: slot.editedAt ?? time };
        } else {
          if (change.order.generation !== revision || !count(change.editedAt) ||
              time < change.editedAt || time - change.editedAt >= lifetime ||
              (slot.editedAt !== undefined && change.editedAt < slot.editedAt)) return "invalid";
          slot = { revision, order: change.order, editedAt: change.editedAt, incomplete: false };
        }
        orders.put(slot, address);
      }
      return { slot, version: { activation, playlist, revision: slot.revision } };
    });
    if (!current()) {
      // The transaction may already have committed. Keep only the exact fence
      // handle so this editor can undo its unsent request after revalidation.
      return change?.kind === "fence" && typeof result !== "string"
        ? { kind: "suspended-fence", version: result.version }
        : { kind: "off" };
    }
    return typeof result === "string" ? { kind: result } : { kind: "slot", ...result };
  }

  async function read(
    playlistId: string,
    baseline: readonly Occurrence[],
    snapshot?: string,
  ): Promise<CheckpointRead> {
    try {
      const entry = await access(playlistId);
      if (entry.kind === "suspended-fence") return { kind: "off" };
      if (entry.kind !== "slot") return entry;
      if (!current()) return { kind: "off" };
      const { slot, version } = entry;
      if ("unverified" in slot) return { kind: "unverified", version };
      if (slot.submission) return { kind: "submission", version, submission: slot.submission };
      if (!slot.order) return { kind: slot.incomplete ? "staged-only" : "empty", version };
      const rows = await restoreStoredOrder(slot.order, {
        scope: { ...owner!, playlistId }, baseline, snapshot, generation: slot.order.generation,
      });
      // The asynchronous proof ran outside the lock. Recheck before disclosure.
      const latest = await access(playlistId);
      if (latest.kind === "suspended-fence") return { kind: "off" };
      if (latest.kind !== "slot") return latest;
      const time = now();
      if (!current()) return { kind: "off" };
      if (latest.version.activation !== version.activation || latest.version.revision !== version.revision)
        return { kind: "conflict" };
      // Retain the conditional deletion handle even when the baseline has changed.
      if (!rows || "unverified" in latest.slot) return { kind: "unverified", version };
      const editedAt = slot.editedAt!;
      if (time < editedAt) return { kind: "unverified", version };
      if (time - editedAt >= lifetime) return { kind: "conflict" };
      return {
        kind: "order", rows, version, editedAt, focusSlot: slot.order.focusSlot,
        coverage: slot.incomplete ? "incomplete" : "complete",
      };
    } catch {
      return { kind: "unavailable" };
    }
  }

  async function update(playlistId: string, change: Change): Promise<WriteResult> {
    try {
      const result = await access(playlistId, { ...change, version: { ...change.version } });
      if (result.kind === "slot" || result.kind === "suspended-fence") broadcastChange();
      return result.kind === "slot" ? { kind: "committed", version: result.version } : result;
    } catch {
      return { kind: "unavailable" };
    }
  }

  async function write(playlistId: string, version: Version, edit: CheckpointEdit, replaceIncomplete = false): Promise<WriteResult> {
    try {
      if (!owner || !current()) return { kind: "off" };
      const editedAt = now();
      const expected = { ...version };
      const order = await encodeStoredOrder({ ...owner, playlistId }, expected.revision + 1, edit);
      if (!order) return { kind: "invalid" };
      return update(playlistId, { kind: "write", version: expected, order, editedAt, replaceIncomplete });
    } catch {
      return { kind: "unavailable" };
    }
  }

  return {
    visit: () => visit(),
    optIn: () => visit(true),
    signOut,
    read,
    write,
    markIncomplete: (playlistId: string, version: Version) => update(playlistId, { kind: "stage", version }),
    fence: (playlistId: string, version: Version, submission: CheckpointSubmission) =>
      update(playlistId, { kind: "fence", version, submission }),
    resolveSubmission: (playlistId: string, version: Version, saved: boolean) =>
      update(playlistId, { kind: "resolved", version, saved }),
    deleteNow: (playlistId: string, version: Version) => update(playlistId, { kind: "delete", version }),
  };
}
