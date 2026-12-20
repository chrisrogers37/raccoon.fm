import { count, record, trackURI } from "../../../api/guards.ts";
import {
  encodeCheckpoint,
  validateCheckpoint,
  type CheckpointScope,
} from "./checkpoint.ts";
import { isDraftMap } from "./draft-identity.ts";
import type { Occurrence } from "./types.ts";

export type CheckpointEdit = Omit<Parameters<typeof encodeCheckpoint>[0], "scope" | "generation"> & {
  readonly focusSlot?: number | undefined;
};

export type StoredOrder = {
  readonly version: 1;
  readonly generation: number;
  readonly order: readonly string[];
  readonly sources: readonly (number | null)[];
  readonly baselineCount: number;
  readonly fingerprint: string;
  readonly requiresSnapshot: boolean;
  readonly focusSlot?: number | undefined;
};

const fields = ["version", "generation", "order", "sources", "baselineCount", "fingerprint", "requiresSnapshot"];
const maxRows = 10_000;

function boundedArray(value: unknown): value is unknown[] {
  // A structured clone can preserve extra array properties alongside its entries.
  return Array.isArray(value) && value.length <= maxRows &&
    Reflect.ownKeys(value).length === value.length + 1;
}

/** Checks the stored shape. Restore separately verifies the proof against current data. */
export function isStoredOrder(value: unknown): value is StoredOrder {
  if (!record(value) || Reflect.ownKeys(value).length !== fields.length + Number(Object.hasOwn(value, "focusSlot")) ||
      !fields.every(field => Object.hasOwn(value, field)) || value.version !== 1 ||
      !count(value.generation) || typeof value.requiresSnapshot !== "boolean" ||
      !boundedArray(value.order) || !boundedArray(value.sources))
    return false;

  if (Object.hasOwn(value, "focusSlot") &&
      (!count(value.focusSlot) || value.focusSlot >= value.order.length)) return false;
  for (const uri of value.order) if (!trackURI(uri)) return false;
  return isDraftMap({
    version: 1,
    baseline_count: value.baselineCount,
    fingerprint: value.fingerprint,
    snapshot_id: null,
    sources: value.sources,
  }, value.order.length);
}

export async function encodeStoredOrder(
  scope: CheckpointScope,
  generation: number,
  edit: CheckpointEdit,
): Promise<StoredOrder | null> {
  const checkpoint = await encodeCheckpoint({ ...edit, scope, generation });
  if (!checkpoint) return null;

  return {
    version: 1,
    generation: checkpoint.generation,
    order: checkpoint.order,
    sources: checkpoint.map.sources,
    baselineCount: checkpoint.map.baseline_count,
    fingerprint: checkpoint.map.fingerprint,
    requiresSnapshot: checkpoint.map.snapshot_id !== null,
    ...(edit.focusSlot !== undefined && { focusSlot: edit.focusSlot }),
  };
}

export async function restoreStoredOrder(
  value: unknown,
  context: Parameters<typeof validateCheckpoint>[1],
): Promise<Occurrence[] | null> {
  if (!isStoredOrder(value) || (value.requiresSnapshot && context.snapshot === undefined)) return null;
  return validateCheckpoint({
    version: 1,
    scope: context.scope,
    generation: value.generation,
    order: value.order,
    map: {
      version: 1,
      baseline_count: value.baselineCount,
      fingerprint: value.fingerprint,
      snapshot_id: value.requiresSnapshot ? context.snapshot : null,
      sources: value.sources,
    },
  }, context);
}

/** Index tuple components may contain delimiters. Keep their types and boundaries. */
export async function storageKey(parts: readonly (string | number)[]): Promise<string> {
  const bytes = new TextEncoder().encode(JSON.stringify(["workshop-checkpoint-storage", 1, parts]));
  const hash = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, "0")).join("");
}
