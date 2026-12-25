import type { ApiClient } from "../../api/client.ts";
import { record } from "../../api/guards.ts";
import type {
  Algorithm,
  AlgorithmParameter,
  JsonValue,
  SettingsContext,
  SettingsUpdateRequest,
  UserSettings,
} from "../../api/contracts.ts";
import {
  ApiRequestError,
  isOutcomeUnknown,
  ProtocolError,
  retryDeadline,
} from "../../api/errors.ts";
import { parameterError } from "../library/model.ts";

/** The largest snapshot limit a user can choose. */
export const maxSnapshotLimit = 50;
/** What a workspace can store in total. A server test compares both numbers with the server's limits. */
const maxStoredSnapshots = 200;
const maxStoredPlaylists = 50;
export const storageHelp =
  `In total, you can store up to ${maxStoredSnapshots} snapshots, and snapshots or saved drafts for up to ${maxStoredPlaylists} playlists. ` +
  "At either limit, a playlist can still change without a new snapshot. To make room, delete snapshots in Workshop, or everything saved for one playlist to add another.";
export interface SettingsDraft {
  default_algorithm: string;
  // Omit these fields until the user edits them. Preserve old or retired options on unrelated saves.
  default_algorithm_params?: Record<string, number | string>;
  theme?: UserSettings["theme"];
  notifications_enabled?: boolean;
  auto_snapshot_enabled: boolean;
  max_snapshots_per_playlist: string;
  dashboard_show_recent_activity: boolean;
}
export type FieldErrors = Partial<Record<keyof SettingsDraft, string>>;
export interface SettingsProblem {
  message: string;
  fields: FieldErrors;
  retryAfterMs: number | null;
}
export function draftFromSettings(settings: UserSettings): SettingsDraft {
  return {
    default_algorithm: settings.default_algorithm ?? "",
    auto_snapshot_enabled: settings.auto_snapshot_enabled,
    max_snapshots_per_playlist: String(settings.max_snapshots_per_playlist),
    dashboard_show_recent_activity: settings.dashboard_show_recent_activity,
  };
}
export function savedOptions(settings: UserSettings, algorithm: Algorithm): Record<string, number | string> {
  const values: Record<string, number | string> = {};
  for (const [name, metadata] of Object.entries(algorithm.parameters)) {
    const value = settings.default_algorithm_params[name];
    if ((typeof value === "number" || typeof value === "string") &&
        typeof value === typeof metadata.default &&
        !parameterError(metadata, String(value), name, Number.MAX_SAFE_INTEGER)) values[name] = value;
  }
  return values;
}
export function validateDraft(draft: SettingsDraft, algorithm?: Algorithm): FieldErrors {
  if (algorithm && draft.default_algorithm_params) {
    for (const [name, value] of Object.entries(draft.default_algorithm_params)) {
      const metadata = algorithm.parameters[name];
      if (!metadata) return { default_algorithm_params: "Choose options for this algorithm." };
      const problem = parameterError(metadata, String(value), name, Number.MAX_SAFE_INTEGER);
      if (problem) return { default_algorithm_params: metadata.description + ". " + problem };
    }
  }
  return /^\d+$/u.test(draft.max_snapshots_per_playlist) &&
    Number(draft.max_snapshots_per_playlist) >= 1 &&
    Number(draft.max_snapshots_per_playlist) <= maxSnapshotLimit
    ? {}
    : {
        max_snapshots_per_playlist: `Choose a whole number from 1 to ${maxSnapshotLimit}.`,
      };
}
export function updateFromDraft(draft: SettingsDraft, source?: SettingsContext): SettingsUpdateRequest {
  if (Object.keys(validateDraft(draft)).length)
    throw new TypeError("Invalid settings draft.");
  const update: SettingsUpdateRequest = {
    default_algorithm: draft.default_algorithm || null,
    ...(draft.default_algorithm_params !== undefined ? { default_algorithm_params: draft.default_algorithm_params } : {}),
    ...(draft.theme !== undefined ? { theme: draft.theme } : {}),
    ...(draft.notifications_enabled !== undefined ? { notifications_enabled: draft.notifications_enabled } : {}),
    auto_snapshot_enabled: draft.auto_snapshot_enabled,
    max_snapshots_per_playlist: Number(draft.max_snapshots_per_playlist),
    dashboard_show_recent_activity: draft.dashboard_show_recent_activity,
  };
  if (!source) return update;
  // Send just the fields edited against this document. Older servers can still accept the same patch.
  for (const key of Object.keys(update) as (keyof SettingsUpdateRequest)[]) {
    if (key !== "expected_revision" && update[key] === source.settings[key]) delete update[key];
  }
  if (source.revision) update.expected_revision = source.revision;
  return update;
}
export function isDirty(draft: SettingsDraft, settings: UserSettings): boolean {
  if (draft.default_algorithm_params !== undefined ||
      (draft.theme !== undefined && draft.theme !== settings.theme) ||
      (draft.notifications_enabled !== undefined && draft.notifications_enabled !== settings.notifications_enabled)) return true;
  const saved = draftFromSettings(settings);
  return (Object.keys(saved) as (keyof SettingsDraft)[]).some(
    (key) => draft[key] !== saved[key],
  );
}
const nullableString = (value: unknown) =>
  value === null || typeof value === "string";
const jsonValue = (value: unknown): value is JsonValue =>
  value === null ||
  typeof value === "string" ||
  typeof value === "boolean" ||
  (typeof value === "number" && Number.isFinite(value)) ||
  (Array.isArray(value) && value.every(jsonValue)) ||
  (record(value) && Object.values(value).every(jsonValue));
function parameter(value: unknown): value is AlgorithmParameter {
  if (!record(value) || typeof value.description !== "string") return false;
  if (value.type === "string")
    return (
      typeof value.default === "string" &&
      Array.isArray(value.options) &&
      value.options.every((item) => typeof item === "string")
    );
  return (
    (value.type === "integer" || value.type === "float") &&
    typeof value.default === "number" &&
    Number.isFinite(value.default) &&
    (value.min === undefined || typeof value.min === "number") &&
    (value.max === undefined || typeof value.max === "number")
  );
}
function assertContext(value: unknown): asserts value is SettingsContext {
  if (
    !record(value) ||
    value.success !== true ||
    (value.revision !== undefined && (typeof value.revision !== "string" || !/^[a-f0-9]{64}$/u.test(value.revision))) ||
    (value.message !== undefined && typeof value.message !== "string") ||
    (value.category !== undefined && value.category !== "success") ||
    !record(value.settings) ||
    !Array.isArray(value.algorithm_options) ||
    !value.algorithm_options.every(
      (option) =>
        record(option) &&
        typeof option.value === "string" &&
        typeof option.label === "string",
    ) ||
    !Array.isArray(value.algorithms) ||
    !value.algorithms.every(
      (algorithm) =>
        record(algorithm) &&
        typeof algorithm.name === "string" &&
        typeof algorithm.class_name === "string" &&
        typeof algorithm.description === "string" &&
        record(algorithm.parameters) &&
        Object.values(algorithm.parameters).every(parameter),
    )
  )
    throw new ProtocolError("The settings response is incomplete.", 200);
  const s = value.settings;
  if (
    !Number.isSafeInteger(s.id) ||
    Number(s.id) <= 0 ||
    !nullableString(s.default_algorithm) ||
    !record(s.default_algorithm_params) ||
    !jsonValue(s.default_algorithm_params) ||
    !["light", "dark", "system"].includes(String(s.theme)) ||
    typeof s.notifications_enabled !== "boolean" ||
    typeof s.auto_snapshot_enabled !== "boolean" ||
    typeof s.dashboard_show_recent_activity !== "boolean" ||
    !Number.isSafeInteger(s.max_snapshots_per_playlist) ||
    Number(s.max_snapshots_per_playlist) < 1 ||
    Number(s.max_snapshots_per_playlist) > maxSnapshotLimit ||
    !record(s.extra) ||
    !jsonValue(s.extra) ||
    !nullableString(s.created_at) ||
    !nullableString(s.updated_at)
  )
    throw new ProtocolError("The settings response is incomplete.", 200);
}
export async function loadSettings(
  api: ApiClient,
  signal?: AbortSignal,
): Promise<SettingsContext> {
  const result = await api.request<unknown>(
    "/api/settings",
    signal ? { signal } : {},
  );
  if (result.status !== "completed")
    throw new ProtocolError("Settings reads cannot accept operations.", 202);
  assertContext(result.data);
  return result.data;
}
export async function saveSettings(
  api: ApiClient,
  draft: SettingsDraft,
  source?: SettingsContext,
): Promise<SettingsContext> {
  const result = await api.request<unknown>("/api/settings", {
    method: "POST",
    json: updateFromDraft(draft, source),
  });
  if (result.status !== "completed")
    throw new ProtocolError(
      "The settings save returned an unexpected operation. Check your settings before trying again.",
      202,
    );
  assertContext(result.data);
  return result.data;
}
export function settingsProblem(error: unknown): SettingsProblem {
  const fields: FieldErrors = {};
  if (error instanceof ApiRequestError) {
    for (const item of error.error.field_errors ?? []) {
      const key = item.path.replace(/^body\./u, "");
      if (
        [
          "default_algorithm",
          "default_algorithm_params",
          "theme",
          "notifications_enabled",
          "auto_snapshot_enabled",
          "max_snapshots_per_playlist",
          "dashboard_show_recent_activity",
        ].includes(key)
      )
        fields[key as keyof SettingsDraft] = item.message;
    }
  }
  return {
    message: isOutcomeUnknown(error)
      ? "Could not confirm your settings were saved. Check your connection and try again."
      : error instanceof ApiRequestError
        ? error.message
        : "Your settings could not be saved. Please try again.",
    fields,
    // Counted from 0, the deadline is the wait itself.
    retryAfterMs: retryDeadline(error, 0),
  };
}
