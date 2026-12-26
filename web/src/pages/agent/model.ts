import type { ApiClient } from "../../api/client.ts";
import { isOperation } from "../../api/client.ts";
import type { OwnerResultClass, OwnerTool } from "../../api/owner.ts";
import type { Operation } from "../../api/contracts.ts";
import { ProtocolError } from "../../api/errors.ts";
import { count, record } from "../../api/guards.ts";

/** Owner-managed agent connections and their permissions. */
export const grantRef = /^[A-Za-z0-9_-]{22}$/u;
export const runRef = /^[A-Za-z0-9_-]{32}$/u;
export const tokenShape = /^sfa1_[A-Za-z0-9_-]{43}$/u;
const grantStates = ["active", "expired", "revoked"] as const;
export type GrantState = (typeof grantStates)[number];
export type Grant = {
  ref: string;
  label: string;
  scope: "workspace:read";
  write_enabled: boolean;
  token_class: "manual" | "oauth";
  state: GrantState;
  created_at: string;
  expires_at: string;
  last_used_at: string | null;
  /** First successful workspace read by the client; null until then, and from an older backend. */
  verified_read_at: string | null;
  ended_at: string | null;
  end_reason: string | null;
};
export type Overview = {
  enabled: boolean;
  /** Browser sign-in for agent clients is offered. An older backend omits it, which means off. */
  oauth_enabled: boolean;
  limits: { max_active_grants: number; default_lifetime_days: number; max_lifetime_days: number; history_retention_days: number };
  grants: Grant[];
};
export type HistoryItem = {
  kind: string;
  grant_ref: string | null;
  occurred_at: string;
  tool: string | null;
  result_class: string | null;
  duration_ms: number | null;
  run_ref: string | null;
};
export type HistoryPage = { items: HistoryItem[]; next_cursor: string | null };
export type Issued = { grant: Grant; token: string };

const bad = (what: string) => new ProtocolError(`The ${what} response is incomplete.`);
const text = (v: unknown): v is string => typeof v === "string";
const nullableText = (v: unknown): v is string | null => v === null || typeof v === "string";
const instant = (v: unknown): v is string => text(v) && Number.isFinite(Date.parse(utc(v)));
const nullableInstant = (v: unknown): v is string | null => v === null || instant(v);

/** A server time with no zone is UTC. */
export function utc(value: string): string {
  return /(?:Z|[+-]\d\d:\d\d)$/u.test(value) ? value : `${value}Z`;
}
export function showTime(value: string): string {
  const date = new Date(utc(value));
  return Number.isFinite(date.getTime()) ? `${date.toISOString().slice(0, 16).replace("T", " ")} UTC` : "Unknown time";
}

export function parseGrant(value: unknown): Grant {
  if (!record(value) || !text(value.ref) || !grantRef.test(value.ref) || !text(value.label) ||
      value.scope !== "workspace:read" || (value.token_class !== "manual" && value.token_class !== "oauth") ||
      (value.write_enabled !== undefined && typeof value.write_enabled !== "boolean") ||
      !grantStates.includes(value.state as GrantState) || !instant(value.created_at) || !instant(value.expires_at) ||
      !nullableInstant(value.last_used_at) || !(value.verified_read_at === undefined || nullableInstant(value.verified_read_at)) ||
      !nullableInstant(value.ended_at) || !nullableText(value.end_reason)) {
    throw bad("connection");
  }
  return {
    ref: value.ref, label: value.label, scope: value.scope, token_class: value.token_class,
    state: value.state as GrantState, write_enabled: value.write_enabled === true, created_at: value.created_at, expires_at: value.expires_at,
    last_used_at: value.last_used_at, verified_read_at: value.verified_read_at ?? null, ended_at: value.ended_at, end_reason: value.end_reason,
  };
}

export function parseOverview(value: unknown): Overview {
  if (!record(value) || typeof value.enabled !== "boolean" || !Array.isArray(value.scopes) ||
      !value.scopes.every((scope) => scope === "workspace:read") || !record(value.limits) ||
      !count(value.limits.max_active_grants) || !count(value.limits.default_lifetime_days) ||
      !count(value.limits.max_lifetime_days) || !count(value.limits.history_retention_days) ||
      !Array.isArray(value.grants)) {
    throw bad("agent connections");
  }
  const limits = value.limits;
  return {
    enabled: value.enabled,
    oauth_enabled: value.oauth_enabled === true,
    limits: {
      max_active_grants: limits.max_active_grants as number,
      default_lifetime_days: limits.default_lifetime_days as number,
      max_lifetime_days: limits.max_lifetime_days as number,
      history_retention_days: limits.history_retention_days as number,
    },
    grants: value.grants.map(parseGrant),
  };
}

export function parseHistory(value: unknown): HistoryPage {
  if (!record(value) || !Array.isArray(value.items) || !(value.next_cursor === null || (text(value.next_cursor) && /^\d{1,18}$/u.test(value.next_cursor)))) {
    throw bad("history");
  }
  const items = value.items.map((row): HistoryItem => {
    if (!record(row) || !text(row.kind) || !nullableText(row.grant_ref) || !instant(row.occurred_at) ||
        !nullableText(row.tool) || !nullableText(row.result_class) ||
        !(row.duration_ms === null || count(row.duration_ms)) ||
        !(row.run_ref === null || (text(row.run_ref) && runRef.test(row.run_ref)))) {
      throw bad("history");
    }
    return {
      kind: row.kind, grant_ref: row.grant_ref, occurred_at: row.occurred_at, tool: row.tool,
      result_class: row.result_class, duration_ms: row.duration_ms as number | null, run_ref: row.run_ref,
    };
  });
  return { items, next_cursor: value.next_cursor };
}

export function parseIssued(value: unknown): Issued {
  if (!record(value) || value.success !== true || !text(value.token) || !tokenShape.test(value.token)) throw bad("token");
  return { grant: parseGrant(value.grant), token: value.token };
}

const noStore = { cache: "no-store" } as const;
async function read(api: ApiClient, path: string, signal?: AbortSignal) {
  const result = await api.request<unknown>(path, { allowBareDto: true, ...noStore, ...(signal ? { signal } : {}) });
  if (result.status !== "completed") throw new ProtocolError("Agent connections cannot accept operations.", 202);
  return result.data;
}
async function write(api: ApiClient, path: string, json: unknown) {
  const result = await api.request<unknown>(path, { method: "POST", json, ...noStore });
  if (result.status !== "completed") throw new ProtocolError("The change could not be confirmed.", 202);
  return result.data;
}

export type Audience = "mcp" | "cli";
const connectionPath = (audience: Audience) => audience === "cli" ? "/api/cli-sessions" : "/api/agent-connections";
export const readOverview = async (api: ApiClient, signal?: AbortSignal) =>
  parseOverview(await read(api, "/api/agent-connections", signal));
export const readHistory = async (api: ApiClient, before: string | null, signal?: AbortSignal, limit = 25) =>
  parseHistory(await read(api, `/api/agent-connections/history?limit=${limit}${before ? `&before=${encodeURIComponent(before)}` : ""}`, signal));

export async function readCliSessions(api: ApiClient, signal: AbortSignal): Promise<Grant[]> {
  const data = await read(api, connectionPath("cli"), signal);
  if (!record(data) || data.success !== true || !Array.isArray(data.grants)) throw bad("CLI sessions");
  const sessions = data.grants.map(parseGrant);
  if (sessions.some(item => item.state !== "active" || item.token_class !== "oauth" || item.ended_at !== null) ||
      new Set(sessions.map(item => item.ref)).size !== sessions.length) throw bad("CLI sessions");
  return sessions.map(session => session.label === legacyCliName ? { ...session, label: cliDisplayName } : session);
}

export async function setAccess(api: ApiClient, enabled: boolean): Promise<boolean> {
  const data = await write(api, `/api/agent-connections/${enabled ? "enable" : "disable"}`, {});
  if (!record(data) || data.enabled !== enabled) throw bad("agent access");
  return enabled;
}
export const createGrant = async (api: ApiClient, label: string, days: number) =>
  parseIssued(await write(api, "/api/agent-connections/grants", { label, expires_in_days: days }));
export async function rotateGrant(api: ApiClient, ref: string, days: number) {
  if (!grantRef.test(ref)) throw new TypeError("Invalid connection reference.");
  return parseIssued(await write(api, `/api/agent-connections/grants/${ref}/rotate`, { expires_in_days: days }));
}
export async function setWriteAccess(api: ApiClient, ref: string, enabled: boolean, audience: Audience = "mcp"): Promise<Grant> {
  if (!grantRef.test(ref)) throw new TypeError("Invalid connection reference.");
  const data = await write(api, `${connectionPath(audience)}/grants/${ref}/write-access`, { write_enabled: enabled });
  if (!record(data) || data.success !== true || !record(data.grant) || data.grant.write_enabled !== enabled) {
    throw bad("confirmed changes permission");
  }
  const grant = parseGrant(data.grant);
  if (grant.ref !== ref || grant.state !== "active") throw bad("confirmed changes permission");
  return grant;
}
export async function revokeGrant(api: ApiClient, ref: string, audience: Audience = "mcp") {
  if (!grantRef.test(ref)) throw new TypeError("Invalid connection reference.");
  const data = await write(api, `${connectionPath(audience)}/grants/${ref}/revoke`, {});
  if (!record(data) || data.success !== true) throw bad("revocation");
  const grant = parseGrant(data.grant);
  if (grant.ref !== ref || grant.state !== "revoked") throw bad("revocation");
  return grant;
}

/**
 * The endpoint as configured by the server, or null when it is not a clean
 * HTTPS (or loopback HTTP) origin URL. The token is never part of it.
 */
export function endpointUrl(value: string | null | undefined): string | null {
  if (!value) return null;
  try {
    const url = new URL(value);
    const loopback = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
    if ((url.protocol !== "https:" && !(loopback && url.protocol === "http:")) || url.username || url.password ||
        url.search || url.hash || url.pathname !== "/mcp") return null;
    return url.origin + url.pathname;
  } catch {
    return null;
  }
}
/** An active credential is connected once its client completes a workspace read. */
export function grantStatus(grant: Grant, oauthEnabled = true): string {
  if (grant.state === "expired") return "Expired";
  if (grant.state === "revoked") return "Revoked";
  if (grant.token_class === "oauth" && !oauthEnabled) return "Unavailable";
  return grant.verified_read_at ? "Connected" : "Waiting for first read";
}

const publicMcpEndpoint = "https://raccoon.fm/mcp";
export function claudeConnectorSetup(endpoint: string) {
  if (endpoint !== publicMcpEndpoint) return null;
  const href = "https://claude.ai/customize/connectors?modal=add-custom-connector&connectorName=raccoon.fm" +
    `&connectorUrl=${encodeURIComponent(publicMcpEndpoint)}`;
  return { href, endpoint: publicMcpEndpoint };
}

export const oauthEntry = "raccoon-web";
// Use the public ID Claude Code advertises so the CLI also has it at code exchange.
const claudeCodeId = "https://claude.ai/oauth/claude-code-client-metadata";
export const oauthClients = {
  "claude-desktop": { name: "Claude Desktop" },
  claude: {
    name: "Claude Code",
    add: (url: string) => `claude mcp add --transport http --scope user --client-id ${claudeCodeId} ${oauthEntry} ${url}`,
    login: `claude mcp login ${oauthEntry}`,
  },
  "codex-desktop": { name: "Codex Desktop" },
  codex: {
    name: "Codex CLI",
    add: (url: string) => `codex mcp add ${oauthEntry} --url ${url}`,
    login: `codex mcp login ${oauthEntry}`,
  },
} as const;
/** The public prefix of a connection reference, shown to tell same-day reconnects apart. */
export const refPrefix = (grant: Pick<Grant, "ref">) => grant.ref.slice(0, 6);
export type OauthClient = keyof typeof oauthClients;

export const cliDisplayName = "raccoon.fm CLI";
const legacyCliName = "Raccoon CLI";
export type Consent = { client_name: string; expires_at: string; replaceable: { ref: string; label: string }[] };
export function parseConsent(value: unknown): Consent {
  if (!record(value) || !text(value.client_name) || value.scope !== "workspace:read" || !instant(value.expires_at) ||
      !Array.isArray(value.replaceable)) throw bad("consent");
  const replaceable = value.replaceable.map((row) => {
    if (!record(row) || !text(row.ref) || !grantRef.test(row.ref) || !text(row.label)) throw bad("consent");
    return { ref: row.ref, label: row.label };
  });
  const client_name = value.client_name === legacyCliName ? cliDisplayName : value.client_name;
  if (client_name === cliDisplayName && replaceable.length) throw bad("CLI consent");
  return { client_name, expires_at: value.expires_at, replaceable };
}
export async function readConsent(api: ApiClient, request: string, signal?: AbortSignal) {
  if (!grantRef.test(request)) throw new TypeError("Invalid request reference.");
  return parseConsent(await read(api, `/api/agent-oauth/consent?request=${request}`, signal));
}

/** Accept only the registered Claude account callback and the supported loopback forms. */
export function oauthCallback(value: unknown): string | null {
  if (!text(value) || value.length > 2048 || /[#\s\u0000-\u001f\u007f]/u.test(value)) return null;
  const [target = ""] = value.split("?", 1);
  if (target === "https://claude.ai/api/mcp/auth_callback") return value;

  const local = /^http:\/\/(localhost|127\.0\.0\.1):([1-9][0-9]{0,4})(\/callback(?:\/[A-Za-z0-9_-]{12})?)$/u.exec(target);
  if (!local || Number(local[2]) > 65535) return null;
  return local[1] === "127.0.0.1" || local[3] === "/callback" ? value : null;
}
export async function decide(api: ApiClient, request: string, allow: boolean, replaceRef: string | null): Promise<string> {
  if (!grantRef.test(request) || (replaceRef !== null && !grantRef.test(replaceRef))) throw new TypeError("Invalid reference.");
  const result = await api.request<unknown>("/api/agent-oauth/decision", {
    method: "POST", allowBareDto: true, ...noStore,
    json: { request, allow, ...(replaceRef ? { replace_ref: replaceRef } : {}) },
  });
  const url = result.status === "completed" && record(result.data) ? oauthCallback(result.data.redirect_url) : null;
  if (!url) throw bad("decision");
  return url;
}

/** Claude Code reads the token from the environment, so the command and the config file hold only its name. */
export const tokenVariable = "RACCOON_AGENT_TOKEN";
export const claudeCodeCommand = (url: string) =>
  `claude mcp add --transport http raccoon ${url} --header 'Authorization: Bearer \${${tokenVariable}}'`;
/** Codex CLI also reads the token from the environment; the command names the variable only. */
export const codexCommand = (url: string) =>
  `codex mcp add raccoon --url ${url} --bearer-token-env-var ${tokenVariable}`;

/** What every authorized connection can do, shown before access is granted. Both sign-in and manual tokens get all of it. */
export const agentAccess = {
  reads: "Your agent can check setup progress, recent activity and run status. It can also read Library preferences, workspace status, email preferences, saved snapshot details and its own playlist history. It can draft routines with dependencies and look up a Spotify playlist you own by name or link. It can inspect pending collections, holds, archives, pins, sources and schedules, and preview changes to sources, collections, pins and automatic additions.",
  privacy: "raccoon.fm won’t send playlist titles or track lists.",
  limits: "Your agent can’t activate routines or change playlists or settings.",
} as const;

const toolLabels: Record<string, string> = {
  get_setup: "Inspect playlist links and sources",
  preview_source_watch: "Preview watching a playlist source",
  preview_setup: "Preview playlist links and sources",
  get_playlist_hold: "Check playlist hold",
  preview_hold_keep: "Preview keeping the current order",
  preview_operation_restore: "Preview restoring an operation",
  get_account_status: "Check workspace and connection status",
  preview_workspace_pause: "Preview pausing or resuming the workspace",
  list_playlists: "Choose a playlist",
  inspect_playlist: "Inspect a playlist and its saved result",
  list_library: "Browse Library",
  get_activation_receipt: "Check saved routine receipt",
  get_asset_result: "Check playlist creation",
  manage_email_recipient: "Open email address settings",
  start_spotify_setup: "Open Spotify app setup",
  start_spotify_connect: "Open Spotify connection",
  start_spotify_disconnect: "Review disconnecting Spotify",
  start_account_change: "Review account changes",
  manage_connections: "Open connections",
  manage_connection_access: "Review agent access",
  manage_connection_create: "Open connection setup",
  manage_connection_rotate: "Review replacing a connection",
  manage_connection_write: "Review change permissions",
  manage_connection_revoke: "Review revoking a connection",
  manage_connection_history: "Open connection history",
  manage_connection_consent: "Open connection consent",
  stage_draft: "Edit a temporary Workshop draft",
  shuffle_draft: "Shuffle a temporary draft",
  get_draft: "Inspect a temporary draft",
  discard_draft: "Discard a temporary draft",
  stage_pending: "Stage Inbox tracks",
  stage_archived: "Stage archived tracks",
  list_saved_drafts: "List saved Workshop sessions",
  get_saved_draft: "Inspect a saved session",
  preview_saved_draft: "Preview saving a session",
  preview_saved_draft_edit: "Preview updating a session",
  preview_saved_draft_delete: "Preview deleting a session",
  list_cleanup: "List pending Workshop cleanup",
  inspect_cleanup: "Inspect a cleanup task",
  preview_cleanup_retry: "Review a pending source task",
  preview_unarchive: "Preview unarchiving selected tracks",
  preview_workshop_commit: "Preview saving Workshop order",
  preview_asset_create: "Preview creating a playlist",
  preview_archive_link: "Preview linking an archive",
  preview_collection_link: "Preview linking a collection",
  get_workshop: "Inspect Workshop order",
  search_tracks: "Search the catalog",
  find_external_playlist: "Look up an external playlist",
  list_archived_tracks: "Inspect archived tracks",
  list_snapshot_tracks: "Inspect snapshot order",
  get_playlist: "Check playlist details",
  preview_library_update: "Preview Library preferences",
  preview_library_move: "Preview moving a playlist",
  preview_library_reset: "Preview resetting Library preferences",
  list_pins: "List pins",
  get_pin: "Inspect a pin",
  preview_pin_update: "Preview a pin change",
  preview_pin_clear: "Preview clearing playlist pins",
  list_snapshots: "List snapshots",
  get_snapshot: "Inspect a snapshot",
  preview_snapshot_create: "Preview saving a snapshot",
  preview_snapshot_delete: "Preview deleting a snapshot",
  preview_snapshot_restore: "Preview restoring a snapshot",
  get_playlist_history: "Read this connection’s playlist history",
  preview_collection_run: "Preview a one-time collection action",
  preview_playlist_undo: "Preview undoing a playlist change",
  preview_playlist_visibility: "Preview playlist visibility",
  preview_playlist_shuffle: "Preview a shuffle",
  list_inbox: "List pending collections",
  get_inbox: "Read pending items",
  preview_inbox_dismiss: "Preview dismissing pending items",
  get_starter: "Check starter routine",
  record_starter_visit: "Record starter visit",
  preview_starter: "Preview creating a starter routine",
  get_settings: "Read preferences",
  preview_settings: "Preview preferences",
  get_activity_email: "Read Activity email settings",
  preview_activity_email: "Preview Activity email settings",
  list_routines: "List saved routines",
  get_routine: "Read a saved routine",
  preview_routine_run: "Preview a manual run",
  preview_routine_create: "Preview creating a routine",
  preview_routine_edit: "Preview editing a routine",
  preview_routine_state: "Preview pausing or resuming a routine",
  preview_routine_delete: "Preview deleting a routine",
  get_graph: "Inspect routine dependencies",
  list_graph_history: "Read dependency graph history",
  get_preview: "Check preview",
  list_routine_history: "Read routine history",
  list_routine_latest: "Read latest routine results",
  get_run: "Read run details",
  resolve_playlist: "Look up playlist",
  get_playlist_setup: "Check playlist setup",
  get_setup_status: "Read setup status",
  list_recent_activity: "Read recent activity",
  list_activity: "Read Activity",
  get_activity: "Inspect an Activity entry",
  get_activity_summary: "Read Activity summary",
  preview_activity_review: "Preview marking an entry reviewed",
  get_operation_status: "Read run status",
  draft_routine: "Draft routine",
  draft_routine_graph: "Draft routine graph",
  draft_playlist_setup: "Draft playlist setup",
  preview_reorder: "Preview playlist reorder",
  preview_playlist_setup: "Preview playlist setup",
  apply_preview: "Apply confirmed preview",
  cancel_preview: "Cancel preview",
} satisfies Record<OwnerTool, string>;
const kindLabels: Record<string, string> = {
  access_enabled: "Agent access turned on",
  access_disabled: "Agent access turned off",
  grant_created: "Connection created",
  grant_rotated: "Token replaced",
  grant_revoked: "Connection revoked",
  grant_write_enabled: "Confirmed changes turned on",
  grant_write_disabled: "Confirmed changes turned off",
};
const resultLabels: Record<string, string> = {
  ok: "Succeeded", invalid_input: "Invalid request", invalid_cursor: "Invalid cursor", scope_denied: "Not permitted",
  not_found: "Not found", rate_limited: "Rate limited", unavailable: "Unavailable",
  review_changed: "Preview no longer current",
  review_expired: "Preview expired",
  pin_unresolved: "Pinned track could not be matched",
  missing_date: "Track date unavailable",
  playlist_busy: "Playlist busy",
  too_many_moves: "Too many track moves",
  unsupported_order: "Order unavailable",
  empty_snapshot: "Empty snapshot cannot be restored",
  check_playlist: "Playlist needs review",
  ambiguous_copy: "Track copies could not be distinguished",
  setup_prerequisites: "Setup incomplete",
  unsupported_change: "Change unavailable",
  existing_routine: "Similar routine already exists",
  routine_graph_linked: "Run through its routine graph",
  workspace_paused: "Workspace paused",
} satisfies Record<OwnerResultClass, string>;
export function describeHistory(item: HistoryItem): string {
  if (item.kind === "call") {
    if (item.tool === "apply_preview" && item.result_class === "ok") {
      return "Confirmation received. Check Activity for the outcome.";
    }
    const tool = item.tool ? (toolLabels[item.tool] ?? "Unknown tool") : "Tool call";
    const result = item.result_class ? (resultLabels[item.result_class] ?? "Unknown result") : "No result";
    return `${tool}: ${result}`;
  }
  return kindLabels[item.kind] ?? "Other change";
}

/** The owner run page's input: the reference shape the server issues, checked before any request. */
export const validRunRef = (value: string | undefined): value is string => !!value && runRef.test(value);
/** What the server verified about the playlist, computed once for the agent tool and this page alike. */
const effects = ["none_verified", "target_verified", "inbox_verified", "unchanged_verified", "baseline_verified",
  "partial_known", "unknown"] as const;
export type RunEffect = (typeof effects)[number];
const resolutions = ["none", "open", "accepted_current_order", "restored"] as const;
const actions = ["none", "review_activity", "inspect_attention", "review_restore"] as const;
export type RunDetail = {
  operation: Operation;
  runRef: string;
  effect: RunEffect;
  resolution: (typeof resolutions)[number];
  nextAction: (typeof actions)[number];
};
export async function readRun(api: ApiClient, ref: string, signal?: AbortSignal): Promise<RunDetail> {
  if (!validRunRef(ref)) throw new TypeError("Invalid run reference.");
  const result = await api.request<unknown>(`/api/activity/runs/${ref}`, { ...noStore, ...(signal ? { signal } : {}) });
  const data = result.status === "completed" ? result.data : null;
  if (!record(data) || !isOperation(data.operation) || data.run_ref !== ref) throw bad("run");
  const effect = effects.find((name) => name === data.effect);
  const resolution = resolutions.find((name) => name === data.attention_resolution);
  const nextAction = actions.find((name) => name === data.next_action);
  if (!effect || !resolution || !nextAction) throw bad("run");
  return { operation: data.operation, runRef: ref, effect, resolution, nextAction };
}

const runLabels: Record<string, string> = {
  queued: "Waiting to start", running: "In progress", compensating: "Undoing a partial change",
  succeeded: "Completed", failed: "Failed", rolled_back: "Rolled back", needs_attention: "Needs your attention",
};
export type RunView = { title: string; uncertain: boolean; notes: string[] };
/**
 * What to tell the owner. The server's verified effect decides; a state alone (completed, rolled back) never
 * implies the playlist is as expected, and no effect is invented here.
 */
export function describeRun(
  operation: Operation, disconnected: boolean, effect: RunEffect, resolution: RunDetail["resolution"] = "none", broken = false,
): RunView {
  if (operation.state === "needs_attention" && resolution === "restored")
    return { title: "Restoration verified", uncertain: false, notes: ["A later restore resolved this run."] };
  if (operation.state === "needs_attention" && resolution === "accepted_current_order")
    return { title: "Current order accepted", uncertain: false, notes: ["You chose to keep the order in Spotify."] };
  const settled = operation.state === "succeeded" || operation.state === "rolled_back" || operation.state === "failed";
  const inProgress = operation.state === "queued" || operation.state === "running";
  // Order verified but raccoon.fm's own history confirmation failed: the playlist is known, only the record is not.
  const historyOnly = operation.state === "needs_attention" && effect === "target_verified";
  // Rolled back and verified at the original order, but the history confirmation failed afterwards.
  const baselineHistory = operation.state === "needs_attention" && effect === "baseline_verified";
  const uncertain = !historyOnly && !baselineHistory && !(inProgress && effect === "unknown") &&
    (operation.state === "needs_attention" || operation.state === "compensating" ||
      effect === "unknown" || effect === "partial_known");
  const notes: string[] = [];
  if (inProgress && effect === "unknown") notes.push("This change is still in progress. Check back for the result.");
  else if (historyOnly)
    notes.push("raccoon.fm verified the playlist change but couldn't confirm its saved history.");
  else if (baselineHistory)
    notes.push("The playlist was verified to be back at its original order, but raccoon.fm couldn't confirm its saved history.");
  else if (operation.state === "compensating") notes.push("A partial change is being undone. Check back for the final result.");
  else if (effect === "partial_known")
    notes.push(operation.state === "rolled_back"
      ? "The change was rolled back, but some steps were kept. Check the playlist in Spotify."
      : "Some of the change was applied. Check the playlist in Spotify.");
  else if (effect === "unknown" && (settled || operation.state === "needs_attention"))
    notes.push("The result could not be verified. Check the playlist in Spotify for its current order.");
  else if (effect === "baseline_verified") notes.push("The playlist was verified to be back at its original order.");
  else if (effect === "unchanged_verified") notes.push("Nothing was changed.");
  else if (effect === "inbox_verified") notes.push("New songs were added to the Inbox. No playlist was changed.");
  if (disconnected) notes.push(`${broken ? "Your Spotify connection is broken" : "Spotify is disconnected"}, so only the local status is shown. Playlist details and restore are unavailable${broken ? " until you reconnect in Settings" : ""}.`);
  return { title: runLabels[operation.state] ?? "Unknown", uncertain, notes };
}
