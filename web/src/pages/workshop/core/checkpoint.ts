import { count, digest, id, record, trackURI } from "../../../api/guards.ts";
import { encodeDraft, isDraftMap, restoreMappedDraft } from "./draft-identity.ts";
import { uris } from "./occurrences.ts";
import type {
  DeepReadonly,
  DraftOccurrenceMap,
  Occurrence,
  SourceStagingSnapshot,
} from "./types.ts";

export interface CheckpointScope {
  readonly actor: string;
  readonly workspaceId: number;
  readonly grantScope: string;
  readonly playlistId: string;
}

type CheckpointContext = {
  readonly scope: CheckpointScope;
  readonly generation: number;
  readonly baseline: readonly Occurrence[];
  readonly snapshot?: string | undefined;
};

/** Incomplete means a source edit began after the safe order. Unknown means coverage cannot be established. */
export type CheckpointCoverage = "complete" | "incomplete" | "unknown";

type CheckpointInput = CheckpointContext & {
  readonly working: readonly Occurrence[];
  readonly staging: readonly SourceStagingSnapshot[];
  readonly coverage: CheckpointCoverage;
};

export type OrderCheckpoint = DeepReadonly<{
  version: 1;
  scope: CheckpointScope;
  generation: number;
  order: string[];
  map: DraftOccurrenceMap;
}>;

export type CheckpointEvidence = {
  readonly scope: "verified" | "mismatch" | "unknown";
  readonly baseline: "verified" | "changed" | "unknown";
  readonly operation: "verified-no-conflict" | "outstanding" | "unknown";
  readonly coverage: CheckpointCoverage;
  readonly earlierOrder?: "verified" | "unknown" | undefined;
};

const maxRows = 10_000;

const nonblank = (value: unknown, limit: number): value is string =>
  typeof value === "string" && value.length <= limit && !!value.trim();

function readScope(value: unknown): CheckpointScope | null {
  if (!record(value)) return null;
  const { actor, workspaceId, grantScope, playlistId } = value;
  if (!nonblank(actor, 255) || !id(workspaceId) || !digest(grantScope) || !nonblank(playlistId, 255))
    return null;
  return { actor, workspaceId, grantScope, playlistId };
}

// Bind even an otherwise distinguishable order to the version the editor saw.
// Named drafts independently require a version only for ambiguous copies.
function checkpointIdentity(scope: CheckpointScope, generation: number, snapshot: string | undefined) {
  const { actor, workspaceId, grantScope, playlistId } = scope;
  return JSON.stringify([
    "workshop-checkpoint", 1, actor, workspaceId, grantScope, playlistId, generation, snapshot ?? null,
  ]);
}

function validRows(value: unknown): boolean {
  if (!Array.isArray(value) || value.length > maxRows) return false;
  const keys = new Set<string>();
  for (const row of value) {
    if (!record(row) || typeof row.key !== "string" || !row.key || keys.has(row.key) ||
        !trackURI(row.uri) || !record(row.track) || row.track.uri !== row.uri ||
        (row.track.added_at !== null && typeof row.track.added_at !== "string"))
      return false;
    keys.add(row.key);
  }
  return true;
}

function validOrder(value: unknown): value is string[] {
  if (!Array.isArray(value) || value.length > maxRows) return false;
  for (const uri of value) if (!trackURI(uri)) return false;
  return true;
}

/** Null means skip capture and keep the earlier order. Staging must never replace it. */
export async function encodeCheckpoint(input: CheckpointInput): Promise<OrderCheckpoint | null> {
  try {
    const { generation, baseline, working, snapshot, staging, coverage } = input;
    const scope = readScope(input.scope);
    if (coverage !== "complete" || !Array.isArray(staging) || staging.length !== 0 ||
        !scope || !count(generation) || (snapshot !== undefined && !nonblank(snapshot, 512)) ||
        !validRows(baseline) || !validRows(working))
      return null;

    const order = uris(working);
    const identity = checkpointIdentity(scope, generation, snapshot);
    const map = await encodeDraft(identity, baseline, working, snapshot);
    if (!isDraftMap(map, order.length)) return null;
    // A retained key and URI must still refer to the same dated copy.
    for (const [slot, source] of map.sources.entries()) {
      if (source !== null && working[slot]!.track.added_at !== baseline[source]!.track.added_at)
        return null;
    }
    return { version: 1, scope, generation, order, map };
  } catch {
    return null;
  }
}

/** Reconstruct the entire order against a fresh baseline or return no rows. */
export async function validateCheckpoint(value: unknown, context: CheckpointContext): Promise<Occurrence[] | null> {
  try {
    if (!record(value) || !Object.keys(value).every((key) =>
      ["version", "scope", "generation", "order", "map"].includes(key),
    ) || value.version !== 1 || !count(value.generation))
      return null;

    const { generation, baseline, snapshot } = context;
    const expectedScope = readScope(context.scope);
    const savedScope = readScope(value.scope);
    if (!expectedScope || !savedScope || !count(generation) ||
        (snapshot !== undefined && !nonblank(snapshot, 512)))
      return null;

    const identity = checkpointIdentity(expectedScope, generation, snapshot);
    if (checkpointIdentity(savedScope, value.generation, snapshot) !== identity || !validRows(baseline) ||
        !validOrder(value.order) || !isDraftMap(value.map, value.order.length))
      return null;

    // Array.every in the shared label guard skips holes in structured data.
    for (const { artists } of Object.values(value.map.additions ?? {})) {
      for (const artist of artists) if (typeof artist !== "string") return null;
    }
    // Copy the decoded payload before waiting for the occurrence proof.
    return await restoreMappedDraft(identity, [...value.order], structuredClone(value.map), [...baseline], snapshot);
  } catch {
    return null;
  }
}

/** Classify the choice to offer. Only authoritative status can establish no conflict. */
export function classifyCheckpoint(evidence: CheckpointEvidence):
  "hidden" | "inspect-only" | "resume" | "confirm-earlier-order" {
  if (evidence?.scope !== "verified") return "hidden";
  if (evidence.baseline !== "verified" || evidence.operation !== "verified-no-conflict")
    return "inspect-only";
  if (evidence.coverage === "complete") return "resume";
  if (evidence.coverage === "incomplete" && evidence.earlierOrder === "verified")
    return "confirm-earlier-order";
  return "inspect-only";
}
