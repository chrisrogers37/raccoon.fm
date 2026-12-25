import initial from "../../fixtures/settings/initial.json" with { type: "json" };
import signedIn from "../../fixtures/valid/session-signed-in.json" with { type: "json" };
import signedOut from "../../fixtures/valid/session-signed-out.json" with { type: "json" };
import type {
  ApiError,
  SettingsContext,
  SettingsUpdateRequest,
} from "../api/contracts";
import type { AccountStatus } from "../pages/settings/account";

export const settingsScenarios = [
  "settings-field-error",
  "settings-auth-loss",
  "settings-rate-limit",
  "settings-failure",
  "settings-conflict",
  "settings-load-error",
  "settings-network-error",
] as const;
export type SettingsScenario = (typeof settingsScenarios)[number];
const json = (body: unknown, status = 200, headers: HeadersInit = {}) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
const failure = (message: string, extra: Partial<ApiError> = {}) => ({
  success: false,
  error_code: "settings_error",
  category: "error",
  message,
  ...extra,
});
/** Fixture-only deterministic endpoint adapter. Unknown requests are delegated, never fetched. */
export function createSettingsFixtures(scenario: string) {
  let value = structuredClone(initial) as SettingsContext,
    posts = 0,
    gets = 0,
    signed = true,
    expiredRead = false;
  let account: AccountStatus = {
    state: "active",
    paused: false,
    connected: true,
    broken: false,
    reconnect_ready: true,
    requested_at: null,
    settled_at: null,
    purge_at: null,
  };

  return async (
    path: string,
    method: string,
    init?: RequestInit,
  ): Promise<Response | null> => {
    if (
      path === "/api/session" &&
      method === "GET" &&
      (scenario === "settings-auth-loss" || !account.connected)
    ) {
      if (!signed) {
        if (expiredRead) signed = true;
        else expiredRead = true;
      }
      return json(signed ? {
        ...signedIn,
        setup: { ...signedIn.setup, spotify_connected: account.connected },
      } : signedOut);
    }
    const action = /^\/api\/account\/(status|pause|disconnect|close|restore)$/u.exec(path)?.[1];
    if (!action && path !== "/api/settings") return null;
    if (action) {
      if (!signed || scenario === "signed-out" || scenario === "signed-out-notice") {
        return json(failure("Please sign in with Google.", { error_code: "authentication_required" }), 401);
      }
      if (action === "status" && method === "GET") {
        return json({ ...account, workspace_id: signedIn.workspace.id, user_id: signedIn.user.id });
      }
      if (action === "status" || method !== "POST") return json(failure("Method not allowed."), 405);
    }
    if (!action && method === "GET") {
      gets++;
      if (scenario === "settings-load-error" && gets === 1)
        return json(failure("Settings are temporarily unavailable."), 503);
      return json(value);
    }
    if (method !== "POST") return json(failure("Method not allowed."), 405);
    if (new Headers(init?.headers).get("X-CSRFToken") !== signedIn.csrf_token)
      return json(
        failure("Missing fixture CSRF.", { error_code: "csrf_failed" }),
        400,
      );
    if (action) {
      const wrongState = () => json(failure("The account cannot make this change in its current state."), 409);
      if (action === "restore") {
        if (account.state !== "closed" || !account.purge_at || Date.now() >= Date.parse(account.purge_at)) {
          return wrongState();
        }
        account = {
          ...account, state: "active", paused: false, reconnect_ready: true,
          requested_at: null, settled_at: null, purge_at: null,
        };
        return json(account);
      }
      if (account.state !== "active") return wrongState();
      if (action === "close") {
        const now = Date.now();
        const settled = new Date(now).toISOString();
        account = {
          state: "closed", paused: true, connected: false, broken: false, reconnect_ready: false,
          requested_at: settled, settled_at: settled,
          purge_at: new Date(now + 14 * 24 * 60 * 60 * 1000).toISOString(),
        };
        return json(account);
      }
      if (action === "disconnect") {
        account = { ...account, connected: false, paused: false };
        return json({ success: true, state: "disconnected", paused: false });
      }
      if (!account.connected) return json(failure("Connect Spotify before resuming work."), 409);
      const body = JSON.parse(String(init?.body ?? "{}")) as { paused?: unknown };
      const paused = body.paused ?? true;
      if (typeof paused !== "boolean") return json(failure("Use a boolean paused value."), 400);
      account = { ...account, paused };
      return json({ success: true, state: paused ? "paused" : "active", paused });
    }
    posts++;
    if (posts === 1) {
      if (scenario === "settings-field-error")
        return json(
          failure("Check your settings.", {
            field_errors: [
              {
                path: "max_snapshots_per_playlist",
                message: "Choose at most 20 snapshots.",
              },
            ],
          }),
          400,
        );
      if (scenario === "settings-auth-loss") {
        signed = false;
        return json(
          failure("Your session ended.", {
            error_code: "authentication_required",
          }),
          401,
        );
      }
      if (scenario === "settings-rate-limit")
        return json(
          failure("Wait before saving again.", { retry_after: 2 }),
          429,
          { "Retry-After": "1" },
        );
      if (scenario === "settings-failure")
        return json(failure("Settings could not be saved."), 500);
      if (scenario === "settings-conflict")
        return json(
          failure("Your preferences changed. Review them before saving again."),
          409,
        );
      if (scenario === "settings-network-error")
        throw new TypeError("Fixture connection interrupted.");
    }
    const update = JSON.parse(String(init?.body)) as SettingsUpdateRequest;
    value = {
      ...value,
      message: "Settings saved successfully.",
      settings: { ...value.settings, ...update },
    };
    return json(value);
  };
}
