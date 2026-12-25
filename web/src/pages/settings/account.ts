import { spotifyGrantHeaders, type ApiClient } from "../../api/client.ts";
import { ProtocolError } from "../../api/errors.ts";
import { id, record } from "../../api/guards.ts";

export type AccountStatus = {
  // Older servers and account mutations can return an unscoped status.
  workspace_id?: number;
  user_id?: string;
  state: "active" | "closing" | "closed" | "purge_due";
  paused: boolean;
  connected: boolean;
  /** Spotify refused the saved connection. Everything kept under it is still there. */
  broken: boolean;
  reconnect_ready: boolean;
  requested_at: string | null;
  settled_at: string | null;
  purge_at: string | null;
};

export type AccountAction = "pause" | "resume" | "disconnect" | "close" | "restore";

function timestamp(value: unknown): value is string | null {
  return value === null ||
    (typeof value === "string" && /(?:Z|\+00:00)$/u.test(value) && Number.isFinite(Date.parse(value)));
}

function parseStatus(value: unknown): AccountStatus {
  if (!record(value) ||
      (value.state !== "active" && value.state !== "closing" && value.state !== "closed" && value.state !== "purge_due") ||
      typeof value.paused !== "boolean" ||
      typeof value.connected !== "boolean" ||
      typeof value.reconnect_ready !== "boolean" ||
      !timestamp(value.requested_at) || !timestamp(value.settled_at) || !timestamp(value.purge_at) ||
      (value.state === "closed" && value.purge_at === null)) {
    throw new ProtocolError("The account status response is incomplete.");
  }
  return {
    ...(typeof value.user_id === "string" ? { user_id: value.user_id } : {}),
    ...(id(value.workspace_id) ? { workspace_id: value.workspace_id } : {}),
    state: value.state,
    paused: value.paused,
    connected: value.connected,
    // A server that does not send it yet has nothing to report.
    broken: value.broken === true,
    reconnect_ready: value.reconnect_ready,
    requested_at: value.requested_at,
    settled_at: value.settled_at,
    purge_at: value.purge_at,
  };
}

export async function readAccount(api: ApiClient, signal?: AbortSignal, onUnauthorized?: () => void, grant?: string) {
  const response = await api.request<unknown>("/api/account/status", {
    allowBareDto: true,
    cache: "no-store",
    headers: spotifyGrantHeaders(grant),
    ...(signal ? { signal } : {}),
    ...(onUnauthorized ? { onUnauthorized } : {}),
  });
  if (response.status !== "completed") throw new ProtocolError("The account status is unavailable.");
  return parseStatus(response.data);
}

export async function changeAccount(api: ApiClient, action: AccountAction) {
  const path = action === "resume" ? "pause" : action;
  const returnsStatus = action === "close" || action === "restore";
  const result = await api.request<unknown>(`/api/account/${path}`, {
    method: "POST",
    allowBareDto: returnsStatus,
    ...(action === "pause" || action === "resume" ? { json: { paused: action === "pause" } } : {}),
  });
  if (result.status !== "completed") throw new ProtocolError("The account change could not be confirmed.");
  return returnsStatus ? parseStatus(result.data) : readAccount(api);
}
