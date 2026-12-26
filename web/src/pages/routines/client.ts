import type { Graph, GraphGet, GraphHistory, GraphPage, Routine, RoutineGet } from "../../api/owner.ts";
import type { ApiClient, ApiResult } from "../../api/client.ts";
import { spotifyGrantHeaders } from "../../api/client.ts";
import type { JsonRecord, ReviewIntent, RoutineRow, RoutinesContext } from "../../api/contracts.ts";
import { ProtocolError } from "../../api/errors.ts";
import { digest, record } from "../../api/guards.ts";
import {
  activationBody,
  normalizeRow,
  parseGuided,
  parseHistory,
  parseRoutines,
  parseSetup,
  playlistPath,
  stateCode,
} from "./model.ts";
import type {
  Linked,
  ActivationReply,
  ReviewRequest,
  RoutineReview,
  RunReview,
  SetupChange,
  SetupReview,
} from "./model.ts";
/** The body that confirms a review of this routine, if the list brought a complete one. */
const confirmed = (row: RoutineRow, intent: ReviewIntent | undefined) =>
  digest(row.schedule_revision) && intent?.version === 1 && Number.isSafeInteger(intent.issued_at) &&
  digest(intent.signature) ? { expected_revision: row.schedule_revision, intent: { ...intent }, confirmed: true } : null;
export function createRoutineClient(api: ApiClient, grant?: string) {
  async function completed<T>(
    path: string,
    init: Parameters<ApiClient["request"]>[1] = {},
  ): Promise<T> {
    const reply = await api.request<T>(path, { cache: "no-store", ...init });
    if (reply.status !== "completed")
      throw new ProtocolError(
        "This request requires a completed local response.",
      );
    return reply.data;
  }
  const base = (target: string) => "/api" + playlistPath(target);
  const proofRead = (signal?: AbortSignal) => ({
    signal: signal ?? null,
    headers: spotifyGrantHeaders(grant),
  });
  async function ownerRead<T>(path: string, json: JsonRecord, signal: AbortSignal): Promise<T> {
    const reply = await completed<{ v: 1; ok: true; data: T }>("/api/owner/web/v1" + path, {
      method: "POST", json, allowBareDto: true, ...proofRead(signal),
    });
    if (reply.v !== 1 || reply.ok !== true || !record(reply.data)) {
      throw new ProtocolError("This request requires a completed owner read.");
    }
    return reply.data;
  }

  return {
    graph: async (scheduleId: number, signal: AbortSignal) => {
      const routine = await ownerRead<Routine>(
        "/routines/get", { schedule_id: scheduleId } satisfies RoutineGet, signal,
      );
      const graph = await ownerRead<Graph>(
        "/graphs/get", { routine_ref: routine.routine_ref } satisfies GraphGet, signal,
      );
      if (routine.schedule_id !== scheduleId || !digest(graph.revision) || !Array.isArray(graph.members)
        || !graph.members.some((member) => member.routine_ref === routine.routine_ref)) {
        throw new ProtocolError("The routine no longer belongs to this graph.");
      }
      return graph;
    },
    graphHistory: (query: GraphHistory, signal: AbortSignal) =>
      ownerRead<GraphPage>("/graphs/history", query, signal),
    list: async (routineId: number | null = null, signal?: AbortSignal, onUnauthorized?: () => void) =>
      parseRoutines(await completed<RoutinesContext>(
        routineId === null ? "/api/routines" : `/api/routines?routine_id=${routineId}`,
        { ...proofRead(signal), ...(onUnauthorized ? { onUnauthorized } : {}) },
      )),
    guided: async (target: string, query: string) => {
      const value = parseGuided(
        await completed(base(target) + "/routines/context" + query),
      );
      if (value.target.id !== target)
        throw new ProtocolError("The response names a different playlist.");
      return value;
    },
    state: async (id: number, enabled: boolean, revision: string) =>
      normalizeRow(
        await completed(`/api/routines/${id}/state`, {
          method: "PUT",
          json: { desired_enabled: enabled, expected_revision: revision },
        }),
      ),
    remove: async (row: RoutineRow, linked?: Linked) => {
      const review = confirmed(row, row.delete_intent);
      if (!review) throw new ProtocolError("The review is missing or expired. Reload routines and confirm deletion again.");
      const receipt = await completed<{ schedule_id: number; deleted: boolean }>(
        `/api/schedules/${row.schedule_id}`, {
          method: "DELETE", headers: spotifyGrantHeaders(grant),
          json: { ...review, ...(linked ? { linked } : {}) },
        },
      );
      if (receipt.deleted !== true || receipt.schedule_id !== row.schedule_id) {
        throw new ProtocolError("Deletion could not be confirmed. Reload routines.");
      }
    },
    closeLinks: async (row: RoutineRow) => {
      const review = confirmed(row, row.graph?.close_intent);
      if (!review) throw new ProtocolError("The review is missing or expired. Reload routines and try again.");
      await completed(`/api/schedules/${row.schedule_id}/close-links`, {
        method: "POST", headers: spotifyGrantHeaders(grant), json: review,
      });
    },
    history: async (id: number, signal?: AbortSignal) =>
      parseHistory(await completed(`/api/schedules/${id}/history`, proofRead(signal))),
    latest: (signal?: AbortSignal) =>
      completed<{ success: true; results: Record<string, unknown> }>(
        "/api/schedules/latest-results",
        proofRead(signal),
      ),
    runReview: async (id: number): Promise<RunReview> => {
      const requestedAt = Date.now();
      const value = await completed<{ success: true; context: RunReview }>(
        `/api/schedules/${id}/run-context`,
        { headers: { ...spotifyGrantHeaders(grant), "X-Run-Review-Version": "2" } },
      );
      if (
        !record(value.context) ||
        !record(value.context.review_binding) ||
        !digest(value.context.review_binding.scope) ||
        !Array.isArray(value.context.resources)
      )
        throw new ProtocolError("This run cannot be reviewed.");
      const plan = value.context.run_once;
      if (plan?.order_method === "replace" && (
        !record(plan.timing) || typeof plan.date_warning !== "string" || !plan.date_warning.trim()
        || !Number.isSafeInteger(plan.track_count) || plan.move_count !== null
      )) throw new ProtocolError("Refresh the review to see how Date Added will change.");
      if (!plan) return value.context;
      // Keep the server timestamp for display. Count transit time against the
      // window and fall back to the absolute deadline on older deployments.
      const expires = Date.parse(plan.expires_at);
      const localDeadline = plan.request_started_at === undefined
        ? expires : requestedAt + (expires - Date.parse(plan.request_started_at));
      if (!Number.isFinite(localDeadline)) throw new ProtocolError("This review has no valid expiry. Review it again.");
      return { ...value.context, localDeadline };
    },
    run: (id: number, scope: string, key: string) =>
      api.request(`/api/schedules/${id}/run`, {
        method: "POST",
        headers: { "Idempotency-Key": key },
        json: { reviewed_scope: scope },
      }),
    review: async (
      target: string,
      body: ReviewRequest,
    ): Promise<RoutineReview> => {
      const value = await completed<RoutineReview>(
        base(target) + "/routines/review",
        { method: "POST", json: body },
      );
      if (
        !record(value.definition) ||
        !record(value.intent) ||
        !digest(value.dependency_revision) ||
        !Array.isArray(value.candidate_schedule_ids)
      )
        throw new ProtocolError("The review response is incomplete.");
      return value;
    },
    activate: async (
      target: string,
      body: ReturnType<typeof activationBody>,
    ): Promise<ActivationReply> => {
      const value = await completed<ActivationReply>(
        base(target) + "/routines/activate",
        { method: "POST", json: body },
      );
      const state = stateCode(value);
      if (
        value.accepted !== true ||
        !Number.isSafeInteger(value.schedule_id) ||
        (body.schedule_id && value.schedule_id !== body.schedule_id) ||
        typeof value.replayed !== "boolean" ||
        !value.accepted_at ||
        (value.schedule !== null && value.schedule.id !== value.schedule_id) ||
        !state
      )
        throw new ProtocolError(
          "Activation may already be saved. Check the same request.",
        );
      return { ...value, state };
    },
    setup: async (target: string, returnTarget: string) => {
      const value = await completed<{ success: true; context: unknown }>(
        base(target) + "/setup/context?return_target=" + returnTarget,
      );
      const context = parseSetup(value.context);
      if (context.target.id !== target)
        throw new ProtocolError("The response names a different playlist.");
      return context;
    },
    owned: (target: string, refresh = false) =>
      completed<{
        success: true;
        playlists: {
          id: string;
          name: string;
          owned: boolean;
          image_url: string | null;
          track_count?: number | null;
        }[];
      }>(base(target) + "/setup/playlists" + (refresh ? "?refresh=1" : "")),
    impact: (
      target: string,
      body: {
        configuration_revision: string;
        changes: SetupChange[];
        section_digests: Record<string, string>;
      },
    ) =>
      completed<SetupReview>(base(target) + "/setup/impact", {
        method: "POST",
        json: body,
      }),
    save: (
      target: string,
      body: {
        configuration_revision: string;
        changes: SetupChange[];
        acknowledgment: JsonRecord;
        section_digests: Record<string, string>;
      },
    ) =>
      completed<{ success: true; saved: true; context: unknown }>(
        base(target) + "/setup/settings",
        { method: "PUT", json: body },
      ),
    create: (
      target: string,
      purpose: "collection" | "archive",
      name: string,
      key: string,
    ): Promise<ApiResult<JsonRecord>> =>
      api.request(base(target) + "/setup/spotify-playlists", {
        method: "POST",
        headers: { "Idempotency-Key": key },
        json: { purpose, name },
      }),
  };
}
