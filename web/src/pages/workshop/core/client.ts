import { spotifyGrantHeaders } from "../../../api/client.ts";
import type { CheckpointSubmission } from "./checkpoint-store.ts";
import { parseSourceContext } from "./source-review.ts";
import { isDraftMap } from "./draft-identity.ts";
import { loadReview } from "../../library/api.ts";
import type { ApiClient } from "../../../api/client.ts";
import type {
  JsonRecord,
  PlaylistSummary,
  UserPlaylistsContext,
  Operation,
  WorkshopContext,
  WorkshopTrack,
} from "../../../api/contracts.ts";
import { ProtocolError } from "../../../api/errors.ts";
import { count, digest, id, record, trackURI } from "../../../api/guards.ts";
import type {
  CommitBody,
  CurrentObservation,
  NamedDraft,
  NamedDraftWrite,
  SnapshotRestoreReview,
  TargetResult,
  VisibilityReview,
  ReviewedAction,
} from "./types.ts";
export const strings = (v: unknown): v is string[] =>
  Array.isArray(v) && v.every((u) => typeof u === "string");
const nullable = (v: unknown) => v === null || typeof v === "string";
const spotifySnapshot = (v: unknown): { snapshot_id?: string } =>
  typeof v === "string" && v.trim() ? { snapshot_id: v } : {};
export function parseTrack(v: unknown, current = false): WorkshopTrack {
  if (
    !record(v) ||
    !trackURI(v.uri) ||
    typeof v.id !== "string" ||
    v.uri !== `spotify:track:${v.id}` ||
    typeof v.name !== "string" ||
    !Array.isArray(v.artists) ||
    !v.artists.every(nullable) ||
    !nullable(v.added_at) ||
    v.is_local !== false ||
    !(
      v.duration_ms === null ||
      (Number.isFinite(v.duration_ms) && Number(v.duration_ms) >= 0)
    ) ||
    ![v.album_name, v.album_image_url, v.track_url].every(nullable) ||
    (!current &&
      (!Array.isArray(v.artist_urls) || !v.artist_urls.every(nullable)))
  )
    throw new ProtocolError("The complete track presentation is unavailable.");
  return {
    ...v,
    artist_urls: current ? [] : v.artist_urls,
  } as unknown as WorkshopTrack;
}
export function parseContext(v: unknown, id: string): WorkshopContext {
  if (
    !record(v) ||
    !record(v.playlist) ||
    v.playlist.id !== id ||
    typeof v.playlist.name !== "string" ||
    typeof v.playlist.owner_id !== "string" ||
    !nullable(v.playlist.description) ||
    !(v.playlist.public === null || typeof v.playlist.public === "boolean") ||
    !Array.isArray(v.tracks) ||
    !Array.isArray(v.algorithms) ||
    !record(v.upstream_sources) ||
    !Array.isArray(v.recently_loaded)
  )
    throw new ProtocolError(
      "The Workshop response is incomplete or names a different target.",
    );
  v.tracks.forEach((t) => parseTrack(t));
  const { snapshot_id, ...context } = v;
  return {
    ...context,
    ...spotifySnapshot(snapshot_id),
  } as unknown as WorkshopContext;
}
export function parseCurrent(v: unknown): Omit<CurrentObservation, "id"> {
  if (
    !record(v) ||
    v.representable !== true ||
    !strings(v.current_track_uris) ||
    !v.current_track_uris.every(trackURI) ||
    !Array.isArray(v.current_tracks) ||
    typeof v.loaded_at !== "string"
  )
    throw new ProtocolError(
      "The current playlist is incomplete or unrepresentable.",
    );
  const order = v.current_track_uris;
  const tracks = v.current_tracks.map((t) => parseTrack(t, true));
  if (
    tracks.length !== v.current_track_uris.length ||
    tracks.some((t, i) => t.uri !== order[i])
  )
    throw new ProtocolError(
      "The current playlist has contradictory occurrence data.",
    );
  return {
    track_uris: v.current_track_uris,
    tracks,
    ...spotifySnapshot(v.snapshot_id),
    loaded_at: v.loaded_at,
    representable: true,
    ...(typeof v.recovery_blocked === "boolean" && { recovery_blocked: v.recovery_blocked }),
  };
}
export function targetResult(facts: JsonRecord | null): TargetResult | null {
  if (!facts) return null;
  const v = record(facts.target) ? facts.target : facts;
  if (
    !["saved", "already_applied", "not_written", "partial", "unknown"].includes(
      String(v.target_status),
    ) ||
    ![v.confirmed_batches, v.total_batches].every(
      (n) => Number.isSafeInteger(n) && Number(n) >= 0,
    )
  )
    return null;
  let savedTracks: TargetResult["saved_tracks"];
  let snapshotId: string | undefined;
  if (
    "current_tracks" in v &&
    ["saved", "already_applied"].includes(String(v.target_status))
  ) {
    savedTracks = null;
    try {
      const { tracks, track_uris, snapshot_id } = parseCurrent(v);
      if (
        strings(v.saved_track_uris) &&
        track_uris.length === v.saved_track_uris.length &&
        v.saved_track_uris.every((uri, i) => uri === track_uris[i])
      ) {
        savedTracks = tracks;
        snapshotId = snapshot_id;
      }
    } catch {
      // Keep the receipt for reconciliation when its observed rows are invalid.
    }
  }
  return {
    target_status: v.target_status as TargetResult["target_status"],
    message:
      typeof v.message === "string"
        ? v.message
        : "The target result needs review.",
    error_code: typeof v.error_code === "string" ? v.error_code : null,
    requires_refresh: v.requires_refresh === true,
    confirmed_batches:
      typeof v.confirmed_batches === "number" ? v.confirmed_batches : 0,
    total_batches: typeof v.total_batches === "number" ? v.total_batches : 0,
    retryable: v.retryable === true,
    ...(strings(v.saved_track_uris)
      ? { saved_track_uris: v.saved_track_uris }
      : {}),
    ...(savedTracks !== undefined ? { saved_tracks: savedTracks } : {}),
    ...(snapshotId !== undefined && { snapshot_id: snapshotId }),
    ...(record(v.playlist_state)
      ? { playlist_state: v.playlist_state as JsonRecord }
      : {}),
    facts,
  };
}
function draft(
  v: unknown,
  target: string,
  id?: number,
  list = false,
): NamedDraft {
  if (
    !record(v) ||
    !Number.isSafeInteger(v.id) ||
    Number(v.id) < 1 ||
    (id !== undefined && v.id !== id) ||
    v.playlist_id !== target ||
    typeof v.session_name !== "string" ||
    typeof v.revision !== "string" || !v.revision.trim() || v.revision.length > 64 ||
    !strings(v.track_uris) ||
    !v.track_uris.every(trackURI) ||
    v.track_count !== v.track_uris.length ||
    !nullable(v.created_at) ||
    !nullable(v.updated_at)
  )
    throw new ProtocolError(
      "The saved draft is incomplete or belongs to a different playlist.",
    );
  if (
    v.occurrence_map != null &&
    !isDraftMap(v.occurrence_map, v.track_uris.length)
  ) {
    if (!list)
      throw new ProtocolError(
        record(v.occurrence_map) && v.occurrence_map.version !== 1
          ? "This saved draft uses an unsupported version."
          : "This saved draft has invalid track references.",
      );
    return {
      ...v,
      occurrence_map: null,
      mapUnavailable:
        record(v.occurrence_map) && v.occurrence_map.version !== 1
          ? "version"
          : "references",
    } as unknown as NamedDraft;
  }
  return v as unknown as NamedDraft;
}
export function parseSnapshotReview(
  v: unknown,
  target: string,
  id: number,
): SnapshotRestoreReview {
  if (
    !record(v) ||
    v.version !== 1 ||
    v.kind !== "snapshot_restore" ||
    typeof v.label !== "string" ||
    !record(v.target) ||
    v.target.id !== target ||
    typeof v.target.name !== "string" ||
    !record(v.snapshot) ||
    v.snapshot.id !== id ||
    typeof v.snapshot.created_at !== "string" ||
    !record(v.action) ||
    v.action.snapshot_id !== id ||
    !strings(v.action.desired_track_uris) ||
    !v.action.desired_track_uris.every(trackURI) ||
    !record(v.action.summary) ||
    !record(v.current) ||
    !strings(v.current.track_uris) ||
    !v.current.track_uris.every(trackURI) ||
    v.current.track_count !== v.current.track_uris.length ||
    typeof v.current.loaded_at !== "string" ||
    !record(v.review_binding) ||
    v.review_binding.version !== 1 ||
    !digest(v.review_binding.scope) ||
    !digest(v.review_binding.before_order) ||
    !Array.isArray(v.resources) ||
    v.resources.length !== 1 ||
    !v.resources.every(
      (r) =>
        record(r) &&
        r.resource === target &&
        r.role === "target" &&
        r.access === "write" &&
        r.domain === "spotify",
    ) ||
    !strings(v.required_bookkeeping) ||
    !v.required_bookkeeping.includes("session_history") ||
    !Array.isArray(v.steps)
  )
    throw new ProtocolError("This snapshot restore cannot be safely reviewed.");
  return v as unknown as SnapshotRestoreReview;
}
export function createWorkshopClient(api: ApiClient, target: string) {
  // A path check, not the PlaylistID rule: the target goes into the request
  // path unencoded, so it may contain only letters, digits, "_" and "-".
  if (!/^[A-Za-z0-9_-]+$/u.test(target))
    throw new TypeError("Invalid playlist identifier.");
  const base = `/api/workshop/${target}`;
  async function completed<T>(
    path: string,
    init: Parameters<ApiClient["request"]>[1] = {},
  ): Promise<T> {
    const r = await api.request<T>(path, { cache: "no-store", ...init });
    if (r.status !== "completed")
      throw new ProtocolError(
        "This read or local change requires a completed response.",
      );
    return r.data;
  }
  const queued = async (path: string, json: unknown, key: string) => {
    const r = await api.request(path, {
      method: "POST",
      json,
      headers: { "Idempotency-Key": key },
    });
    if (r.status !== "accepted")
      throw new ProtocolError(
        "This Spotify change requires queued HTTP202 admission.",
        202,
      );
    return r.operation;
  };
  return {
    context: async (grant?: string) =>
      parseContext(await completed(base, { headers: spotifyGrantHeaders(grant) }), target),
    current: async (grant?: string, signal?: AbortSignal) =>
      parseCurrent(await completed(`${base}/current-state`, {
        headers: spotifyGrantHeaders(grant), signal: signal ?? null,
      })),
    requestStatus: async (grant: string, submission: CheckpointSubmission, signal: AbortSignal) => {
      const status = await completed<unknown>(`${base}/request-status?kind=workshop_commit`, {
        signal,
        headers: {
          ...spotifyGrantHeaders(grant),
          "Idempotency-Key": submission.key,
          "X-Workshop-Request-Digest": submission.digest,
        },
      });
      if (!record(status) || status.status !== "accepted" || !id(status.operation_id)) return null;
      return status.operation_id;
    },
    sourceContext: async (raid: boolean, archive: boolean) =>
      parseSourceContext(
        await completed(`${base}/source-context?raid=${+raid}&archive=${+archive}`),
        target,
      ),
    commit: (body: CommitBody, key: string) =>
      queued(`${base}/commit`, body, key),
    visibilityReview: async (publicValue: boolean) =>
      (await loadReview(api, target, {
        kind: "privacy",
        public: publicValue,
      })) as VisibilityReview,
    visibility: (publicValue: boolean, scope: string, key: string) =>
      queued(
        `/api/playlist/${target}/toggle-visibility`,
        { public: publicValue, reviewed_scope: scope },
        key,
      ),
    snapshotReview: async (id: number) => {
      const v = await completed<{
        success: true;
        context: SnapshotRestoreReview;
      }>(`/api/snapshots/${id}/restore-context`);
      return parseSnapshotReview(v.context, target, id);
    },
    restore: (
      id: number,
      binding: SnapshotRestoreReview["review_binding"],
      key: string,
    ) =>
      queued(
        `/api/snapshots/${id}/restore`,
        {
          reviewed_scope: binding.scope,
          reviewed_before_order: binding.before_order,
        },
        key,
      ),
    drafts: async (writeId?: string) => {
      const v = await completed<{ success: true; sessions: NamedDraft[]; applied_write_id?: string | null }>(
        `${base}/sessions${writeId ? `?draft_write_id=${encodeURIComponent(writeId)}` : ""}`,
      );
      if (!Array.isArray(v.sessions) ||
          (writeId && v.applied_write_id !== null && v.applied_write_id !== writeId))
        throw new ProtocolError("Saved drafts are unavailable.");
      return {
        drafts: v.sessions.map((d) => draft(d, target, undefined, true)),
        applied: !!writeId && v.applied_write_id === writeId,
      };
    },
    draft: async (id: number) =>
      draft(
        (
          await completed<{ success: true; session: NamedDraft }>(
            `/api/workshop/sessions/${id}`,
          )
        ).session,
        target,
        id,
      ),
    writeDraft: async (write: NamedDraftWrite) => {
      const body = {
        draft_write_id: write.writeId,
        ...(write.kind !== "create" ? { expected_revision: write.revision } : {}),
        ...(write.kind !== "delete" ? {
          session_name: write.name,
          track_uris: write.order,
          occurrence_map: write.map,
        } : {}),
      };
      const result = await completed<{ success: true; draft_write_id: string; session?: NamedDraft | null }>(
        write.kind === "create" ? `${base}/sessions` : `/api/workshop/sessions/${write.id}`,
        { method: { create: "POST", update: "PUT", delete: "DELETE" }[write.kind], json: body },
      );
      if (result.draft_write_id !== write.writeId)
        throw new ProtocolError("The server did not confirm the saved draft request.");
      if (write.kind === "delete" || !result.session) return null;
      return draft(result.session, target, write.kind === "update" ? write.id : undefined);
    },
  };
}
export type WorkshopClient = ReturnType<typeof createWorkshopClient>;
export type PickerPlaylist = Omit<PlaylistSummary, "track_count"> & {
  track_count: number | null;
};
export async function loadPicker(
  api: ApiClient,
  refresh = false,
): Promise<PickerPlaylist[]> {
  const r = await api.request<UserPlaylistsContext>(
    refresh ? "/api/user-playlists?refresh=1" : "/api/user-playlists",
    { cache: "no-store" },
  );
  const bad = () => new ProtocolError("The playlist list could not be loaded.");
  if (r.status !== "completed" || !Array.isArray(r.data.playlists)) throw bad();
  const seen = new Set<string>();
  return r.data.playlists.flatMap((p) => {
    if (
      !record(p) ||
      typeof p.id !== "string" ||
      !/^[A-Za-z0-9_-]+$/.test(p.id) ||
      typeof p.name !== "string"
    )
      throw bad();
    if (seen.has(p.id)) return [];
    seen.add(p.id);
    return {
      id: p.id,
      name: p.name.trim() || "Untitled playlist",
      image_url:
        typeof p.image_url === "string" &&
        /^https:\/\/([\w-]+\.)+(scdn\.co|spotifycdn\.com)\//i.test(p.image_url)
          ? p.image_url
          : null,
      track_count: count(p.track_count) ? p.track_count : null,
      spotify_url:
        "https://open.spotify.com/playlist/" + encodeURIComponent(p.id),
    };
  });
}

/** Direct snapshot results expose observed resource order and playlist tracks, never Workshop batch counts. */
export function verifiedRestore(
  operation: Operation,
  review: ReviewedAction,
): {
  track_uris: string[];
  tracks: WorkshopTrack[];
  snapshot_id?: string;
} | null {
  if (
    review.kind !== "snapshot_restore" ||
    operation.state !== "succeeded" ||
    operation.result?.success !== true
  )
    return null;
  const facts = operation.result,
    detail = facts.operation,
    playlist = facts.playlist;
  if (
    !record(detail) ||
    detail.kind !== "snapshot_restore" ||
    detail.aggregate_status !== "complete" ||
    !Array.isArray(detail.resources) ||
    !Array.isArray(detail.bookkeeping) ||
    !record(playlist) ||
    playlist.id !== review.target.id ||
    !Array.isArray(playlist.tracks)
  )
    return null;
  const resource = detail.resources.find(
    (r) => record(r) && r.resource === review.target.id,
  );
  if (
    !record(resource) ||
    !["complete", "not_required"].includes(String(resource.status)) ||
    !strings(resource.current_track_uris) ||
    !detail.bookkeeping.some(
      (b) =>
        record(b) &&
        b.kind === "session_history" &&
        ["complete", "not_required"].includes(String(b.status)),
    )
  )
    return null;
  const order = resource.current_track_uris;
  if (
    order.length !== review.desired.length ||
    order.some((u, i) => u !== review.desired[i]?.uri)
  )
    return null;
  try {
    const tracks = playlist.tracks.map((t) => parseTrack(t, true));
    return tracks.length === order.length &&
      tracks.every((t, i) => t.uri === order[i])
      ? { track_uris: order, tracks, ...spotifySnapshot(facts.snapshot_id) }
      : null;
  } catch {
    return null;
  }
}
