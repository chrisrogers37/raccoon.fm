import {
  authNoticeCodes,
  brokenReasons,
  connectNoticeCodes,
  operationStates,
  spotifyAppStatuses,
} from "./contracts.ts";
import type {
  ApiError,
  Operation,
  OperationContext,
  SessionContext,
} from "./contracts.ts";
import {
  ApiRequestError,
  ConflictError,
  MissingCsrfTokenError,
  NetworkError,
  ProtocolError,
  RateLimitError,
  UnauthorizedError,
} from "./errors.ts";
import { count as isCount, digest, id as isId, record as isRecord } from "./guards.ts";
import { fetchTransport } from "./transport.ts";
import type { Transport } from "./transport.ts";
export type { Transport } from "./transport.ts";

export interface ApiClientOptions {
  transport?: Transport;
  getCsrfToken?: () => string | null | undefined;
  /** The session the owner has published, or null while no session is confirmed. */
  getConfirmedSession?: () => SessionContext | null;
  /** A new token once the server has refused the one sent; null or undefined when there is none. */
  refreshCsrfToken?: () => Promise<string | null | undefined>;
  onUnauthorized?: () => void;
}
export interface ApiRequestInit extends Omit<
  RequestInit,
  "credentials" | "redirect" | "mode"
> {
  /** A scoped reader can revalidate in place and present its own access error. */
  onUnauthorized?: () => void;
  /** JSON serialization is explicit; FormData and other native bodies are left intact. */
  json?: unknown;
  /** Accept a 200 DTO without the success envelope; the caller validates its fields. */
  allowBareDto?: boolean;
}
export type ApiResult<T> =
  | { status: "accepted"; operation: Operation }
  | { status: "completed"; data: T };

type RecordValue = Record<string, unknown>;
const states = new Set<string>(operationStates);
const noticeCodes = new Set<string>(authNoticeCodes);
const appStatuses = new Set<string>(spotifyAppStatuses);
const reasons = new Set<string>(brokenReasons);
const connectNotices = new Set<string>(connectNoticeCodes);
const isNullableString = (value: unknown): value is string | null =>
  value === null || typeof value === "string";

function assertApiPath(path: string): void {
  const pathname = path.split("?")[0] ?? "";
  if (
    !path.startsWith("/api/") ||
    /[\\#\u0000-\u0020\u007f]/u.test(path) ||
    /%(?:2e|2f|5c)/iu.test(pathname)
  ) {
    throw new TypeError("API requests require a root-relative /api/ path.");
  }
  const url = new URL(path, "https://raccoon.invalid");
  if (url.origin !== "https://raccoon.invalid" || url.pathname !== pathname) {
    throw new TypeError(
      "API paths cannot escape or normalize to another endpoint.",
    );
  }
}

/** Validate fields needed to observe an operation; deep page DTOs use shared schema tests. */
export function isOperation(value: unknown): value is Operation {
  if (
    !isRecord(value) ||
    !isId(value.id) ||
    typeof value.kind !== "string" ||
    value.kind.length === 0 ||
    typeof value.state !== "string" ||
    !states.has(value.state) ||
    !Array.isArray(value.targets) ||
    !value.targets.every((target) => typeof target === "string") ||
    !isNullableString(value.started_at) ||
    !isNullableString(value.completed_at) ||
    !isRecord(value.progress) ||
    !(value.result === null || isRecord(value.result)) ||
    !isRecord(value.recovery)
  )
    return false;
  const progress = value.progress;
  const recovery = value.recovery;
  return (
    (progress.batches_done === undefined || isCount(progress.batches_done)) &&
    (progress.total_batches === undefined || isCount(progress.total_batches)) &&
    (progress.phase === undefined ||
      progress.phase === "forward" ||
      progress.phase === "compensating") &&
    (recovery.acknowledged_targets === undefined ||
      (Array.isArray(recovery.acknowledged_targets) &&
        recovery.acknowledged_targets.every((id) => typeof id === "string"))) &&
    typeof recovery.available === "boolean" &&
    (recovery.action === null || recovery.action === "restore") &&
    isNullableString(recovery.reason)
  );
}

function isApiError(value: RecordValue): value is RecordValue & ApiError {
  return (
    value.success === false &&
    typeof value.error_code === "string" &&
    typeof value.message === "string" &&
    typeof value.category === "string" &&
    (value.retryable === undefined || typeof value.retryable === "boolean") &&
    (value.retry_after === undefined ||
      value.retry_after === null ||
      (typeof value.retry_after === "number" &&
        Number.isFinite(value.retry_after) &&
        value.retry_after >= 0)) &&
    (value.operation_id === undefined || isId(value.operation_id)) &&
    (value.field_errors === undefined ||
      (Array.isArray(value.field_errors) &&
        value.field_errors.every(
          (field) =>
            isRecord(field) &&
            typeof field.path === "string" &&
            typeof field.message === "string",
        )))
  );
}

// A write refused for its CSRF token never ran, so it can be sent once more with a new token.
// The code is at the top level of the body, or on its operation for live actions and reviews.
const csrfRejected = "session_verification_expired";
function isCsrfRejection(status: number, body: RecordValue): boolean {
  return (
    status === 400 &&
    (body.error_code === csrfRejected ||
      (isRecord(body.operation) && body.operation.error_code === csrfRejected))
  );
}

function retryHint(response: Response, body?: ApiError): number | null {
  const header = response.headers.get("Retry-After");
  let milliseconds: number | null = null;
  if (header !== null) {
    const numeric = /^\s*\d+(?:\.\d+)?\s*$/u.test(header)
      ? Number(header) * 1000
      : null;
    const date = numeric === null ? Date.parse(header) : Number.NaN;
    const hint =
      numeric ??
      (Number.isFinite(date) ? Math.max(0, date - Date.now()) : null);
    if (hint !== null && Number.isFinite(hint)) milliseconds = hint;
  }
  if (typeof body?.retry_after === "number")
    milliseconds = Math.max(milliseconds ?? 0, body.retry_after * 1000);
  return milliseconds;
}

function assertSession(value: unknown): asserts value is SessionContext {
  if (
    !isRecord(value) ||
    value.success !== true ||
    typeof value.signed_in !== "boolean" ||
    !(
      value.notice === null ||
      (isRecord(value.notice) &&
        typeof value.notice.code === "string" &&
        noticeCodes.has(value.notice.code) &&
        typeof value.notice.category === "string" &&
        ["error", "success", "info"].includes(value.notice.category) &&
        typeof value.notice.message === "string")
    )
  ) {
    throw new ProtocolError("The session response is incomplete.", 200);
  }
  if (value.signed_in) {
    if (
      (value.activity_feed_enabled !== undefined && typeof value.activity_feed_enabled !== "boolean") ||
      (value.activity_email_settings_enabled !== undefined && typeof value.activity_email_settings_enabled !== "boolean") ||
      !isRecord(value.user) ||
      typeof value.user.id !== "string" ||
      value.user.id.length === 0 ||
      !isNullableString(value.user.display_name) ||
      !isNullableString(value.user.image_url) ||
      !isRecord(value.workspace) ||
      !isId(value.workspace.id) ||
      typeof value.workspace.name !== "string" ||
      !isRecord(value.setup) ||
      typeof value.setup.spotify_app !== "string" ||
      !appStatuses.has(value.setup.spotify_app) ||
      typeof value.setup.spotify_connected !== "boolean" ||
      (value.setup.spotify_grant_scope !== undefined && value.setup.spotify_grant_scope !== null &&
        !digest(value.setup.spotify_grant_scope)) ||
      (value.setup.routine_starter_enabled !== undefined &&
        typeof value.setup.routine_starter_enabled !== "boolean") ||
      typeof value.setup.spotify_app_pending !== "boolean" ||
      !isNullableString(value.setup.redirect_url) ||
      !(
        value.setup.connect_notice === null ||
        (typeof value.setup.connect_notice === "string" &&
          connectNotices.has(value.setup.connect_notice))
      ) ||
      !(value.setup.spotify_app === "broken"
        ? typeof value.setup.broken_reason === "string" &&
          reasons.has(value.setup.broken_reason)
        : value.setup.broken_reason === null) ||
      !isCount(value.setup.enabled_schedule_count) ||
      !(
        value.features === undefined ||
        (isRecord(value.features) &&
          (value.features.mcp_url === null ||
            typeof value.features.mcp_url === "string"))
      ) ||
      typeof value.csrf_token !== "string" ||
      value.csrf_token.length === 0
    ) {
      throw new ProtocolError(
        "The signed-in session response is incomplete.",
        200,
      );
    }
  } else if (
    value.user !== null ||
    value.workspace !== null ||
    value.setup !== null ||
    value.csrf_token !== undefined
  ) {
    throw new ProtocolError(
      "The signed-out session response is inconsistent.",
      200,
    );
  }
}

function writeSession(session: SessionContext | null) {
  return session?.signed_in
    ? {
        identity: JSON.stringify([
          session.user.id,
          session.workspace.id,
          session.setup.spotify_grant_scope ?? null,
        ]),
        csrfToken: session.csrf_token,
      }
    : null;
}

export function createApiClient(options: ApiClientOptions = {}) {
  const transport = options.transport ?? fetchTransport;
  let sessionRead = 0;
  // Standalone clients can track sessions they read directly.
  let lastSession: ReturnType<typeof writeSession> | undefined;
  const currentWriteSession = () =>
    options.getConfirmedSession ? writeSession(options.getConfirmedSession()) : lastSession;

  function request<T>(
    path: string,
    init: ApiRequestInit = {},
  ): Promise<ApiResult<T>> {
    return send<T>(path, init);
  }
  /** csrfToken is set only on the one resend after a CSRF rejection. */
  async function send<T>(
    path: string,
    init: ApiRequestInit,
    csrfToken?: string,
  ): Promise<ApiResult<T>> {
    assertApiPath(path);
    const sessionBeforeSend = currentWriteSession();
    const sessionReadBeforeSend = sessionRead;
    const { json, allowBareDto, onUnauthorized, ...fetchInit } = init;
    const method = (init.method ?? "GET").toUpperCase();
    const headers = new Headers(init.headers);
    headers.set("Accept", "application/json");
    let body = init.body;
    if ("json" in init) {
      if (body !== undefined && body !== null)
        throw new TypeError("Use either json or body, not both.");
      body = JSON.stringify(json);
      if (body === undefined)
        throw new TypeError("The json payload must be serializable.");
      headers.set("Content-Type", "application/json");
    }
    if (!["GET", "HEAD", "OPTIONS"].includes(method)) {
      const token = csrfToken ?? options.getCsrfToken?.();
      if (!token) throw new MissingCsrfTokenError();
      headers.set("X-CSRFToken", token);
    }
    let response: Response;
    try {
      response = await transport(path, {
        ...fetchInit,
        ...(body === undefined ? {} : { body }),
        method,
        headers,
        credentials: "same-origin",
        mode: "same-origin",
        redirect: "error",
      });
    } catch (error) {
      if (init.signal?.aborted && ["GET", "HEAD", "OPTIONS"].includes(method))
        throw (
          init.signal.reason ??
          new DOMException("Observation aborted.", "AbortError")
        );
      throw new NetworkError(method, error);
    }
    if (response.status === 401 && !init.signal?.aborted) {
      if (onUnauthorized) onUnauthorized();
      else if (sessionReadBeforeSend === sessionRead) options.onUnauthorized?.();
    }
    const invalid = (message: string, cause?: unknown) =>
      new ProtocolError(message, response.status, { cause, retryAfterMs: retryHint(response) });
    let data: unknown;
    try {
      data = await response.json();
    } catch (error) {
      if (init.signal?.aborted && ["GET", "HEAD", "OPTIONS"].includes(method))
        throw (
          init.signal.reason ??
          new DOMException("Observation aborted.", "AbortError")
        );
      // Even an interrupted access-denial body cannot authorize stored details.
      if (!(error instanceof SyntaxError) && ![401, 403, 429, 503].includes(response.status))
        throw new NetworkError(method, error);
      throw invalid("The server returned an empty or invalid JSON response.", error);
    }
    if (allowBareDto && response.status === 200 && isRecord(data) &&
        !("success" in data) && !("operation_id" in data)) {
      return { status: "completed", data: data as T };
    }
    if (!isRecord(data) || typeof data.success !== "boolean")
      throw invalid("The response envelope is missing.");
    if (!response.ok) {
      if (!isApiError(data))
        throw invalid("The HTTP error response is inconsistent.");
      const hint = retryHint(response, data);
      if (response.status === 401) {
        throw new UnauthorizedError(data, hint);
      }
      if (response.status === 409) throw new ConflictError(data, hint);
      if (response.status === 429) throw new RateLimitError(data, hint);
      if (csrfToken === undefined && isCsrfRejection(response.status, data)) {
        const renewed = await options.refreshCsrfToken?.();
        const sessionAfterRenewal = currentWriteSession();
        // Bind both tokens to the same login and grant when that scope is available.
        const sameSession = sessionBeforeSend && sessionAfterRenewal &&
          sessionBeforeSend.identity === sessionAfterRenewal.identity &&
          sessionBeforeSend.csrfToken === headers.get("X-CSRFToken") &&
          sessionAfterRenewal.csrfToken === renewed;
        const untrackedSession = sessionBeforeSend === undefined && sessionAfterRenewal === undefined;
        if (renewed && (sameSession || untrackedSession))
          return send<T>(path, init, renewed);
      }
      throw new ApiRequestError(response.status, data, hint);
    }
    if (data.success !== true)
      throw new ProtocolError(
        "A successful HTTP response must contain a successful envelope.",
        response.status,
      );
    if (response.status === 202) {
      if (
        !isId(data.operation_id) ||
        !isOperation(data.operation) ||
        data.operation.id !== data.operation_id
      ) {
        throw new ProtocolError(
          "Accepted writes must identify their operation.",
          response.status,
        );
      }
      return { status: "accepted", operation: data.operation };
    }
    // Admission envelopes must never become completed writes merely because their status changed.
    const requestStatus = (init.method ?? "GET") === "GET" &&
      /^\/api\/workshop\/[^/?]+\/request-status\?kind=workshop_commit$/u.test(path);
    if ("operation_id" in data && !requestStatus)
      throw new ProtocolError(
        "An operation admission requires HTTP 202.",
        response.status,
      );
    const match = /^\/api\/operations\/(\d+)(?:\?|$)/u.exec(path);
    if (
      match &&
      (!isOperation(data.operation) || data.operation.id !== Number(match[1]))
    ) {
      throw new ProtocolError(
        "The operation response does not match the requested operation.",
        response.status,
      );
    }
    return { status: "completed", data: data as T };
  }
  async function getSession(
    init: Pick<ApiRequestInit, "signal"> = {},
  ): Promise<SessionContext> {
    const generation = ++sessionRead;
    const result = await request<unknown>("/api/session", { cache: "no-store", ...init });
    if (result.status !== "completed")
      throw new ProtocolError("Session reads cannot accept operations.", 202);
    const data = result.data;
    // During a rolling deploy the previous API omits this field on signed-in sessions.
    if (isRecord(data) && data.signed_in === true && isRecord(data.setup) && !("spotify_app_pending" in data.setup)) {
      data.setup.spotify_app_pending = false;
    }
    assertSession(data);
    init.signal?.throwIfAborted();
    if (!options.getConfirmedSession && generation === sessionRead) {
      lastSession = writeSession(data);
    }
    return data;
  }
  async function getOperation(
    id: number,
    init: Pick<ApiRequestInit, "signal"> = {},
  ): Promise<Operation> {
    if (!isId(id))
      throw new TypeError("Operation IDs must be positive integers.");
    const result = await request<OperationContext>(
      `/api/operations/${id}`,
      init,
    );
    if (result.status !== "completed")
      throw new ProtocolError("Operation reads cannot accept operations.", 202);
    return result.data.operation;
  }
  function getConfirmedGrantScope(actor: string) {
    const session = options.getConfirmedSession?.();
    return session?.signed_in && session.user.id === actor && session.setup.spotify_connected
      ? session.setup.spotify_grant_scope ?? undefined
      : undefined;
  }
  return { request, getSession, getOperation, getConfirmedGrantScope };
}
export type ApiClient = ReturnType<typeof createApiClient>;

export function spotifyGrantHeaders(scope?: string): HeadersInit {
  return scope ? { "X-Spotify-Grant-Scope": scope } : {};
}
