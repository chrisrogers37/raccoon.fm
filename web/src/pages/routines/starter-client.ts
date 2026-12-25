import type { ApiClient, ApiRequestInit } from "../../api/client";
import type { RoutinePlaylist } from "../../api/contracts";
import { ProtocolError } from "../../api/errors";
import { count, id, record } from "../../api/guards";
import { playlistPath } from "./model";
import { isStarterPlaylistId } from "./starter-state";

export type StarterSurface = "library" | "routines";
export type StarterAssertion = Record<string, unknown>;
export type StarterPlaylist = RoutinePlaylist;
export type StarterEligibility =
  | {
      success: true;
      status: "eligible";
      scope: string;
      assertion: StarterAssertion;
      playlists: StarterPlaylist[];
    }
  | { success: true; status: "unavailable" | "no_candidate" };

const unavailableReasons = ["starter_paused", "scheduler_paused", "workspace_paused", "spotify_unavailable"] as const;
export type StarterUnavailableReason = typeof unavailableReasons[number];

export type StarterSession = {
  success: true;
  scope: string | null;
  available: boolean;
  unavailable_reason?: StarterUnavailableReason;
};
export type StarterExampleTrack = {
  position: number;
  title: string;
  artist: string;
  locked: boolean;
};
export type StarterCandidate = { id: number; label: string; timing: string };
export type StarterPreview = {
  success: true;
  playlist: StarterPlaylist;
  example: { before: StarterExampleTrack[]; after: StarterExampleTrack[] } | null;
  candidates: StarterCandidate[];
};
export type StarterReceipt =
  | { status: "unresolved" }
  | { status: "rejected"; error_code: string }
  | {
      status: "accepted_current" | "accepted_deleted";
      schedule_id: number;
      accepted_at: string;
    };

const base = "/api/routines/starter";
const targetPath = (target: string) =>
  "/api" + playlistPath(target) + "/routines";

async function completed(api: ApiClient, path: string, init?: ApiRequestInit) {
  const response = await api.request<unknown>(path, {
    cache: "no-store",
    ...init,
  });
  if (
    response.status !== "completed" ||
    !record(response.data) ||
    response.data.success !== true
  )
    throw new ProtocolError("The starter response is incomplete.");
  return response.data;
}

function playlist(value: unknown): value is StarterPlaylist {
  return (
    record(value) &&
    isStarterPlaylistId(value.id) &&
    typeof value.name === "string" &&
    (value.track_count === undefined ||
      value.track_count === null ||
      count(value.track_count))
  );
}

type StarterReadOptions = Pick<ApiRequestInit, "signal" | "onUnauthorized">;

export async function readStarterEligibility(
  api: ApiClient,
  surface: StarterSurface,
  options: StarterReadOptions = {},
): Promise<StarterEligibility> {
  const value = await completed(api, `${base}/eligibility?surface=${surface}`, options);
  if (value.status === "unavailable" || value.status === "no_candidate")
    return { success: true, status: value.status };
  if (
    value.status === "eligible" &&
    typeof value.scope === "string" && value.scope.length > 0 &&
    record(value.assertion) &&
    Array.isArray(value.playlists) &&
    value.playlists.every(playlist) &&
    new Set(value.playlists.map((item) => item.id)).size ===
      value.playlists.length
  )
    return {
      success: true,
      status: value.status,
      scope: value.scope,
      assertion: value.assertion,
      playlists: value.playlists,
    };
  throw new ProtocolError(
    "The starter playlist choices could not be verified.",
  );
}

export function recordStarterVisit(
  api: ApiClient,
  surface: StarterSurface,
  assertion: StarterAssertion,
) {
  return completed(api, base + "/visit", {
    method: "POST",
    // The offer can be seen just before the browser leaves this document.
    keepalive: true,
    json: { surface, assertion },
  });
}

export async function readStarterSession(
  api: ApiClient,
  options: StarterReadOptions = {},
): Promise<StarterSession> {
  const value = await completed(api, base + "/session", options);
  if (
    (value.scope === null ||
      (typeof value.scope === "string" && value.scope.length > 0)) &&
    typeof value.available === "boolean" &&
    (!value.available || value.scope !== null)
  ) {
    const reason = !value.available && unavailableReasons.find((code) => code === value.unavailable_reason);
    return {
      success: true, scope: value.scope, available: value.available,
      ...(reason ? { unavailable_reason: reason } : {}),
    };
  }
  throw new ProtocolError("Your starter session could not be verified.");
}

function track(value: unknown): value is StarterExampleTrack {
  return (
    record(value) &&
    count(value.position) &&
    typeof value.title === "string" &&
    typeof value.artist === "string" &&
    typeof value.locked === "boolean"
  );
}

function candidate(value: unknown): value is StarterCandidate {
  return (
    record(value) &&
    id(value.id) &&
    typeof value.label === "string" &&
    typeof value.timing === "string"
  );
}

function example(value: unknown): value is NonNullable<StarterPreview["example"]> {
  return (
    record(value) &&
    Array.isArray(value.before) &&
    value.before.every(track) &&
    Array.isArray(value.after) &&
    value.after.every(track)
  );
}

export async function readStarterPreview(
  api: ApiClient,
  target: string,
  options: StarterReadOptions = {},
): Promise<StarterPreview> {
  const value = await completed(api, targetPath(target) + "/starter-preview", options);
  if (
    playlist(value.playlist) &&
    value.playlist.id === target &&
    Array.isArray(value.candidates) &&
    value.candidates.every(candidate) &&
    (example(value.example) || (value.example === null && value.candidates.length > 0))
  )
    return {
      success: true,
      playlist: value.playlist,
      example: value.example,
      candidates: value.candidates,
    };
  throw new ProtocolError(
    "The example for this playlist could not be verified.",
  );
}

export async function readStarterReceipt(
  api: ApiClient,
  target: string,
  key: string,
  options: StarterReadOptions = {},
): Promise<StarterReceipt> {
  const query = new URLSearchParams({ request_key: key });
  const value = await completed(
    api,
    targetPath(target) + "/activation-receipt?" + query,
    options,
  );
  if (value.status === "unresolved") return { status: value.status };
  if (value.status === "rejected" && typeof value.error_code === "string")
    return { status: value.status, error_code: value.error_code };
  if (
    (value.status === "accepted_current" ||
      value.status === "accepted_deleted") &&
    id(value.schedule_id) &&
    typeof value.accepted_at === "string" &&
    Number.isFinite(Date.parse(value.accepted_at))
  )
    return {
      status: value.status,
      schedule_id: value.schedule_id,
      accepted_at: value.accepted_at,
    };
  throw new ProtocolError("The activation receipt could not be verified.");
}
