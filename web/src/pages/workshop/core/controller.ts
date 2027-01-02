import { checkpointDigest, createCheckpointSession } from "./checkpoint-session.ts";
import type { CheckpointSubmission, CheckpointVersion } from "./checkpoint-store.ts";
import { pendingSave, sourcePlan } from "./recovery.ts";
import {
  editName,
  emptyHistory,
  notifyInboxListeners,
  recordEdit,
  redoEntry,
  summarizeHistory,
  trackCount,
  undoEntry,
  type DraftHistory,
} from "./draft-history.ts";
import {
  encodeDraft,
  recoverDraftWrite,
  rememberDraftWrite,
  restoreDraft,
} from "./draft-identity.ts";
import { ambiguousGroups, commitPreflight, type LockedSlots } from "./save-plan.ts";
import { validateSourceReview, continuationRequests } from "./source-review.ts";
import type {
  ManualDraftMutation,
  RemovalPrompt,
  GroupRemovalPrompt,
  InboxEdit,
  SourceTargetConfirmation,
} from "./source-types.ts";
import {
  getAdmissionRegistry,
  spotifyResources,
  admissionUnknown,
  refusedBeforePlaylistWrite,
  safelySettled,
} from "../../../operations/admissions.ts";
import type { AdmissionRequest } from "../../../operations/admissions.ts";
import type { ApiClient } from "../../../api/client.ts";
import { terminalOperationStates } from "../../../api/contracts.ts";
import type {
  Operation,
  ShuffleDefaults,
  WorkshopTrack,
} from "../../../api/contracts.ts";
import { SAVED_DRAFT_KEY } from "../../../auth/browser-storage.ts";
import { confirmedWorkspace } from "../../../auth/workspace.ts";
import type { SessionStore } from "../../../auth/session-store.ts";
import {
  ApiRequestError,
  ConflictError,
  isOutcomeUnknown,
  ProtocolError,
  retryDeadline,
} from "../../../api/errors.ts";
import { trackURI } from "../../../api/guards.ts";
import { getOperationStore } from "../../../operations/store.ts";
import type { OperationStore } from "../../../operations/store.ts";
import { onShuffleMethod } from "../../library/shuffle-methods.ts";
import {
  createWorkshopClient,
  targetResult,
  verifiedRestore,
} from "./client.ts";
import {
  commitSources,
  freeze,
  moveOccurrence,
  appendedRows,
  planMove,
  observedOccurrences,
  remap,
  removeOccurrence,
  sameObservedRows,
  sameOrder,
  sameRows,
  summarizeRows,
  uris,
} from "./occurrences.ts";
import { captureReview, reviewMatches } from "./review.ts";
import { selectTrack, survivingSelection } from "./selection.ts";
import { receiptNeedsAttention, workshopPermission } from "./permissions.ts";
import type {
  CommitBody,
  DeepReadonly,
  NamedDraftWrite,
  Occurrence,
  PermissionGroup,
  PreviewInput,
  ResourceClaim,
  ReviewedAction,
  SourceCoordinator,
  ToolId,
  WorkshopState,
} from "./types.ts";
type ResolveLockedSlots = (
  view: Pick<WorkshopState, "baseline" | "baselineSnapshotId">,
) => LockedSlots;
type ResolveHeldRows = (
  view: Pick<WorkshopState, "baseline" | "working" | "baselineSnapshotId">,
) => WorkshopState["locks"];
type BaselineReplacementListener = (
  previous: WorkshopState["baseline"],
  reason: "reload" | "save",
) => void;

function matchesBaseline(
  current: { tracks: Parameters<typeof sameObservedRows>[0]; snapshot_id?: string | null },
  captured: Pick<WorkshopState, "baseline" | "baselineSnapshotId">,
) {
  return sameObservedRows(current.tracks, captured.baseline) &&
    (captured.baselineSnapshotId === undefined || captured.baselineSnapshotId === current.snapshot_id);
}

function verifiedNoWrite(operation: Operation) {
  if (refusedBeforePlaylistWrite(operation)) return true;
  const result = targetResult(operation.result);
  return operation.state === "failed" && operation.result?.success === false &&
    result?.target_status === "not_written" && result.confirmed_batches === 0 &&
    safelySettled(operation);
}

let reviewIssued = 0,
  observationIssued = 0;
function spotifyGrant(session: SessionStore) {
  const snapshot = session.getSnapshot();
  return snapshot.status === "ready" && snapshot.session.signed_in &&
    snapshot.session.setup.spotify_connected
    ? snapshot.session.setup.spotify_grant_scope ?? undefined : undefined;
}

const recoveryWaitNotice = "Browser recovery is still checking. Edits stay in this tab until it’s ready.";
const asError = (e: unknown) =>
  e instanceof Error ? e : Error("This action could not be completed.");
export function createWorkshopController(
  api: ApiClient,
  session: SessionStore,
  actor: string,
  playlistId: string,
  options: { operations?: OperationStore; key?: () => string; checkpoint?: boolean } = {},
) {
  const grant = options.checkpoint ? spotifyGrant(session) : undefined;
  const workspaceId = confirmedWorkspace(session.getSnapshot(), actor),
    client = createWorkshopClient(api, playlistId),
    operations = options.operations ?? getOperationStore(api, actor),
    admissions = getAdmissionRegistry(api, actor, operations),
    listeners = new Set<() => void>(),
    baselineReplacementListeners = new Set<BaselineReplacementListener>(),
    tools = new Map<ToolId | "named-drafts", object>();
  const draftStorageKey = `${SAVED_DRAFT_KEY}:${JSON.stringify([actor, workspaceId, playlistId])}`;
  let pendingDraft = workspaceId == null ? null : recoverDraftWrite(draftStorageKey);
  function retainPendingDraft(write: NamedDraftWrite | null) {
    pendingDraft = write;
    if (workspaceId != null) rememberDraftWrite(draftStorageKey, write);
  }
  let state: WorkshopState = {
    selection: null,
    phase: "idle",
    context: null,
    error: null,
    baseline: [],
    baselineSnapshotId: undefined,
    working: [],
    revision: 0,
    configRevision: 0,
    lockRevision: 0,
    sourceRevision: 0,
    locks: {},
    staging: [],
    claims: [],
    removing: 0,
    retainedSourceWork: [],
    sourceHandoff: null,
    sourceError: "",
    orderUndo: null,
    orderRedo: null,
    editHistory: summarizeHistory(emptyHistory),
    reviewing: false,
    review: null,
    receipt: null,
    observation: null,
    checking: false,
    notice: "",
    retryUntil: 0,
    drafts: [],
    draftsLoaded: false,
    draftsBusy: false,
    draftsUnknown: pendingDraft !== null,
    draftsError: "",
  };
  const checkpoints = createCheckpointSession(playlistId, () => state, () => hasDraft(), (editingVolatile) => {
    if (editingVolatile) update({ notice: recoveryWaitNotice });
    else update(state.notice === recoveryWaitNotice ? { notice: "" } : {});
  });
  let checkpointDispatch = false;
  const captureOrder = (key?: string, unsupported = false) =>
    checkpoints.capture(!hasDraft(), key, unsupported);
  let loading: Promise<boolean> | null = null,
    loadGeneration = 0,
    currentReadGeneration = 0,
    source: SourceCoordinator | null = null,
    sourceOff: (() => void) | null = null,
    draftTicket = 0;
  let atomicDepth = 0,
    notificationPending = false;
  let resolveHeldRows: ResolveHeldRows | null = null;
  let resolveLockedSlots: ResolveLockedSlots | null = null;
  // Keep the sequence outside the recursively frozen, observable snapshot.
  // Only the current actions are public. Submit can end an edit lifetime
  // without advancing the draft revision used to reconcile its receipt.
  let history: DraftHistory = emptyHistory;
  let previewGeneration = 0;
  let publishing: "Inbox" | "move" | null = null;
  let removal: Promise<"landed" | "failed"> | null = null;
  function notify() {
    if (publishing) notifyInboxListeners(listeners, publishing);
    else listeners.forEach((fn) => fn());
  }
  function publish(label: "Inbox" | "move", run: () => void) {
    publishing = label;
    try {
      run();
    } finally {
      publishing = null;
    }
  }
  const update = (patch: Partial<WorkshopState>, replacement?: DraftHistory, relinked = false) => {
    const next = { ...state, ...patch };
    const boundary =
      next.phase !== "ready" ||
      !authenticated() ||
      patch.baseline !== undefined ||
      "baselineSnapshotId" in patch ||
      next.receipt?.status === "submitting" ||
      // Entering retained work ends the old sequence. New local edits
      // can be recorded while cleanup pauses both history controls.
      (!hasSourceWork(state) && hasSourceWork(next)) ||
      next.lockRevision !== state.lockRevision ||
      (next.sourceRevision !== state.sourceRevision && !replacement) ||
      (patch.working !== undefined && !replacement);
    const configChanged = next.configRevision !== state.configRevision;
    const clearSourceEdits = relinked &&
      history.edits.some((edit) => edit.kind === "remove" || "previous" in edit || edit.sources);
    const nextHistory = boundary || clearSourceEdits
      ? emptyHistory
      : replacement ?? history;
    if (nextHistory !== history) {
      const undo = undoEntry(nextHistory), redo = redoEntry(nextHistory);
      next.orderUndo = undo ? { kind: undo.kind } : null;
      next.orderRedo = redo ? { kind: redo.kind } : null;
      next.editHistory = summarizeHistory(nextHistory);
    }
    // Publish the new rows and their holds together. An observation can reuse a
    // draft key for a different occurrence of the same Spotify track.
    if (
      resolveHeldRows &&
      patch.locks === undefined &&
      (patch.working ||
        patch.baseline ||
        next.baselineSnapshotId !== state.baselineSnapshotId)
    ) {
      next.locks = resolveHeldRows(next);
    }
    if (next.phase !== "ready" || !authenticated() || patch.baseline ||
        next.receipt?.status === "submitting") next.selection = null;
    else if (next.selection && (next.working !== state.working || next.locks !== state.locks))
      next.selection = survivingSelection(next);
    state = freeze(next) as WorkshopState;
    history = nextHistory;
    // Temporary claims pause the cursor but invalidate previews in flight.
    if (boundary || configChanged || (patch.claims && !permission("preview").allowed))
      previewGeneration++;
    if (atomicDepth) notificationPending = true;
    else notify();
  };
  function atomic<T>(run: () => T): T {
    atomicDepth++;
    try {
      return run();
    } finally {
      atomicDepth--;
      if (!atomicDepth && notificationPending) {
        notificationPending = false;
        notify();
      }
    }
  }
  function replaceBaseline(
    patch: Partial<WorkshopState>,
    reason: "reload" | "save",
  ) {
    atomic(() => {
      if (baselineReplacementListeners.size) {
        const previous = state.baseline;
        resolveHeldRows = null;
        resolveLockedSlots = null;
        update({ ...patch, locks: {} });
        baselineReplacementListeners.forEach((fn) => fn(previous, reason));
      } else update(patch);
    });
  }
  const authenticated = () =>
    workspaceId !== null &&
    confirmedWorkspace(session.getSnapshot(), actor) === workspaceId &&
    (!options.checkpoint || spotifyGrant(session) === grant);
  const accessConfirmed = () => state.phase === "ready" && authenticated();
  function hasSourceWork(view: WorkshopState) {
    return !!view.sourceHandoff || !!view.sourceError ||
      view.retainedSourceWork.some((x) => x.status !== "complete" && x.open !== false);
  }
  const hasRetainedSourceWork = () => hasSourceWork(state);
  const permission = (group: PermissionGroup, subject?: string) => {
    if (grant && (group === "draft" || group === "preview") && checkpoints.awaitingAuthority())
      return { allowed: false, reason: "Checking browser recovery. Edit the draft once it’s ready." };
    if (
      ["save", "review", "snapshot", "metadata"].includes(group) &&
      hasRetainedSourceWork()
    )
      return {
        allowed: false,
        reason:
          state.sourceError ||
          "Check the earlier linked update before saving another change to Spotify.",
      };
    const p = workshopPermission(
      state,
      group,
      playlistId,
      authenticated(),
      subject,
    );
    const held = ["save", "review", "snapshot", "metadata"].includes(group)
      ? admissions.conflict(spotifyResources(playlistId))
      : null;
    return !p.allowed || !held
      ? p
      : {
          allowed: false,
          reason: `${admissions.notice(held)} Other changes to this playlist have to wait.`,
        };
  };
  admissions.subscribe(() => {
    const receipt = state.receipt;
    const claim = receipt
      ? admissions.getSnapshot().get(receipt.review.key)
      : null;
    const resolution = claim?.resolution;
    if (
      receipt &&
      claim?.relation === "original" &&
      claim.operationId === receipt.operationId &&
      resolution?.kind === "restored" &&
      receipt.restoredBy !== resolution.operationId
    )
      update({
        receipt: {
          ...receipt,
          restoredBy: resolution.operationId,
          status: "settled",
          message: `Operation ${receipt.operationId} was restored by operation ${resolution.operationId}. Original result facts are retained; review the current draft before another change.`,
        },
      });
    else if (
      receipt &&
      !receipt.holdAcknowledged &&
      claim?.relation === "original" &&
      claim.operationId === receipt.operationId &&
      claim.acknowledgedTargets?.includes(playlistId)
    ) {
      update({
        receipt: {
          ...receipt,
          holdAcknowledged: true,
          message:
            "The playlist hold was released. Review any draft changes before saving.",
        },
        review: null,
      });
    } else update({});
  });
  const refuse = (group: PermissionGroup) => {
    if (publishing) return true;
    const p = permission(group);
    if (!p.allowed) update({ notice: p.reason });
    return !p.allowed;
  };
  const retryHint = (e: unknown) =>
    retryDeadline(e, Date.now()) ?? state.retryUntil;
  const cooling = () => Date.now() < state.retryUntil;
  const hasDraft = () =>
    !sameOrder(uris(state.baseline), uris(state.working)) ||
    !sameRows(state.baseline, state.working) ||
    state.staging.some((s) =>
      s.kind === "raid_promotion"
        ? s.pending_rows.length > 0
        : s.track_uris.length > 0,
    );
  const hasUnresolvedReceipt = () =>
    state.receipt?.status === "submitting" ||
    state.receipt?.status === "accepted" ||
    receiptNeedsAttention(state.receipt);
  const hasRetainedWork = () =>
    hasDraft() || hasRetainedSourceWork() || hasUnresolvedReceipt();
  function clearOrderUndo() {
    if (publishing) return;
    previewGeneration++;
    if (state.orderUndo || state.orderRedo) update({}, emptyHistory);
  }
  function canStep() {
    return (
      accessConfirmed() &&
      permission("draft").allowed &&
      !state.reviewing &&
      !hasUnresolvedReceipt() &&
      !hasRetainedSourceWork()
    );
  }
  const canUndoOrder = () => !!state.orderUndo && canStep();
  const canRedoOrder = () => !!state.orderRedo && canStep();
  const inboxReleaseChanged = (pending: ReadonlyMap<number, string>) =>
    history.edits.some((edit) =>
      edit.kind === "Inbox release" && (pending.get(edit.findId) ?? null) !== edit.observedUri);
  function applyInbox(edit: InboxEdit, undo: boolean, next: DraftHistory, notice: string) {
    if (publishing || !canStep() || state.working !== (undo ? edit.after : edit.before))
      return false;
    const prepared = source?.prepareInbox?.(edit, undo);
    if (!prepared) {
      update({ notice: "The Inbox is unavailable or changed. Refresh it before trying this edit again." });
      return false;
    }
    publish("Inbox", () => atomic(() => {
      update({
        working: undo ? edit.before : edit.after,
        revision: state.revision + 1,
        staging: prepared.staging,
        sourceRevision: state.sourceRevision + 1,
        review: null,
        notice,
      }, next);
      prepared.install();
      prepared.notify();
    }));
    captureOrder(undefined, true);
    return true;
  }
  function commitInbox(owner: SourceCoordinator, edit: InboxEdit) {
    if (source !== owner) return false;
    return applyInbox(edit, false, recordEdit(history, edit, !hasDraft()),
      edit.kind === "Inbox release"
        ? "Pending link released. The song stays in the draft."
        : "Inbox finds staged locally. Review and save to apply them.");
  }
  function step(direction: "undo" | "redo") {
    if (publishing || !canStep()) return false;
    const undo = direction === "undo";
    const edit = undo ? undoEntry(history) : redoEntry(history);
    // Each side is the frozen array installed for that exact draft, including
    // occurrence identities and metadata even when two URIs are identical.
    if (!edit || state.working !== (undo ? edit.after : edit.before)) return false;
    const name = editName(edit.kind);
    const cursor = history.cursor + (undo ? -1 : 1);
    const remaining = undo ? cursor : history.edits.length - cursor;
    const action = `${name[0]!.toUpperCase()}${name.slice(1)} ${undo ? "undone" : "redone"}.`;
    const notice = remaining
      ? `${action} ${remaining} more ${remaining === 1 ? "edit" : "edits"} to ${direction}.`
      : action;
    const nextHistory = { ...history, cursor };
    if ("previous" in edit) return applyInbox(edit, undo, nextHistory, notice);
    const prepared = edit.sources?.prepare(undo);
    if (prepared && "refused" in prepared) {
      update({ notice: `Cannot ${direction} the ${name}. ${prepared.refused}` });
      return false;
    }
    const install = () => atomic(() => {
      update(
        {
          working: undo ? edit.before : edit.after,
          selection: undo ? edit.beforeSelection : edit.afterSelection,
          revision: state.revision + 1,
          ...(prepared && {
            staging: prepared.staging,
            sourceRevision: state.sourceRevision + 1,
          }),
          review: null,
          notice,
        },
        nextHistory,
      );
      prepared?.install();
      prepared?.notify();
      if (!undo && edit.kind === "shuffle") warnAboutShuffle(action);
    });
    if (prepared) publish("Inbox", install);
    else if (edit.beforeSelection || edit.afterSelection) publish("move", install);
    else install();
    const previous = undo ? edit.after : edit.before;
    const landed = state.working.find((row, i) => row.key !== previous[i]?.key) ?? state.working.at(-1);
    captureOrder(state.selection?.active ?? landed?.key);
    return true;
  }
  /** Keep one membership edit and any source staging it changes as a single step. */
  function recordStep(kind: "remove" | "add", label: string, run: () => void) {
    const prior = history, clean = !hasDraft(), retained = hasRetainedSourceWork();
    const { working: before, selection: beforeSelection } = state;
    const finish = source?.beginStep?.();
    atomic(() => {
      run();
      // A coordinator that cannot describe its staging cannot replay it.
      if (state.sourceError || (!retained && hasRetainedSourceWork()) ||
          (source?.manualDraftMutation && !finish)) return;
      const sources = finish?.();
      update({}, recordEdit(prior, {
        kind, label, before, after: state.working,
        beforeSelection, afterSelection: state.selection,
        ...(sources && { sources }),
      }, clean));
    });
  }
  function changed(
    rows: readonly Occurrence[],
    edit?: { readonly kind: "move" | "shuffle"; readonly label: string },
    selection = state.selection,
  ) {
    const working = [...rows];
    const nextHistory = edit
      ? recordEdit(history, {
          ...edit, before: state.working, after: working,
          beforeSelection: state.selection, afterSelection: selection,
        }, !hasDraft())
      : undefined;
    update(
      {
        working,
        selection,
        ...(edit && selection && { review: null }),
        revision: state.revision + 1,
        notice: "Draft changes are local until you review and save.",
      },
      nextHistory,
    );
  }
  function beginSelection(key?: string) {
    if (publishing || !canStep() || state.selection || !state.working.length) return false;
    if (key && (state.locks[key] || !state.working.some((row) => row.key === key))) return false;
    const active = key ?? state.working.find((row) => !state.locks[row.key])?.key;
    if (!active) return false;
    update({ selection: { keys: key ? [key] : [], anchor: key ?? null, active } });
    return true;
  }
  function clearSelection() {
    if (!publishing && state.selection) update({ selection: null });
  }
  function toggleTrack(key: string, extend = false) {
    if (publishing || !canStep() || !state.selection) return false;
    const selection = selectTrack(state, state.selection, key, extend);
    if ("error" in selection) return false;
    update({ selection });
    return true;
  }
  function focusTrack(key: string) {
    if (publishing || !state.selection || state.selection.active === key || !accessConfirmed() ||
        !state.working.some((row) => row.key === key)) return;
    update({ selection: { ...state.selection, active: key } });
  }
  // A legacy pin can follow a copy by date in the editor while the save
  // check still binds its original slot. Cleanup needs both to agree.
  function cleanupLocks() {
    const unmatched = new Set(Object.keys(state.locks).filter(key => state.locks[key]));
    let conflict = false;
    for (const slot of lockedSlots()) {
      if (slot === null || !unmatched.delete(state.baseline[slot]!.key)) conflict = true;
    }
    return { unmatched, conflict: conflict || unmatched.size > 0 };
  }
  // Overview edits only the inspected occurrence. The editor's checks remain
  // part of the stale-preview guard and of Undo, never implicit edit targets.
  function cleanupRefusal(key: string) {
    const permissionCheck = permission("preview");
    if (!permissionCheck.allowed) return permissionCheck.reason;
    const row = state.working.find(item => item.key === key);
    if (!row) return "This copy is no longer in the draft.";
    if (state.locks[key]) return "This track is held in place.";
    if (cleanupLocks().conflict) return "Check unresolved holds in Track locks first.";
    if (ambiguousGroups(uris(state.baseline), state.baseline.map(r => r.track.added_at)).has(row.uri))
      return "The saved copies have matching or missing added dates. Keep them in their original order.";
    return null;
  }
  function previewMove(start: number, key?: string) {
    const selection = state.selection;
    const keys = key === undefined ? selection?.keys : [key];
    if (!keys || !canStep()) return { error: "The draft is not ready to move tracks." };
    const refusal = key === undefined ? null : cleanupRefusal(key);
    if (refusal) return { error: refusal };
    const plan = planMove(state.working, keys, start, state.locks);
    if ("error" in plan) return plan;
    if (key !== undefined && plan.shiftedHolds)
      return { error: "This move would shift a held track. Keep the run or choose another track." };
    const preflight = commitPreflight(commitBody(plan.rows), lockedSlots());
    if (key !== undefined && "error" in preflight) return { error: preflight.message };
    Object.freeze(plan.rows);
    Object.freeze(plan.moved);
    return Object.freeze({
      ...plan,
      preflight,
      key,
      selection,
      generation: previewGeneration,
      revision: state.revision,
      lockRevision: state.lockRevision,
      sourceRevision: state.sourceRevision,
      configRevision: state.configRevision,
    });
  }
  function isMoveCurrent(expected: ReturnType<typeof previewMove>) {
    return !("error" in expected) && expected.generation === previewGeneration &&
      expected.selection === state.selection && reviewMatches(state, expected);
  }
  function moveSelection(expected: ReturnType<typeof previewMove>) {
    if (publishing || !canStep() || "error" in expected || !isMoveCurrent(expected)) return false;
    const plan = previewMove(expected.start, expected.key);
    if ("error" in plan || !plan.changed || !sameRows(plan.rows, expected.rows)) return false;
    if (expected.key !== undefined && ("error" in expected.preflight ||
        "error" in plan.preflight || expected.preflight.mode !== plan.preflight.mode)) return false;
    const first = plan.moved[0]!.key;
    const label = plan.moved.length === 1
      ? `Moved “${plan.moved[0]!.track.name}” to #${plan.start}`
      : `Moved ${plan.moved.length} tracks to #${plan.start}–#${plan.end}`;
    publish("move", () => changed(plan.rows, { kind: "move", label }, expected.key !== undefined ? state.selection : {
      keys: plan.moved.map((row) => row.key), active: first, anchor: first,
    }));
    captureOrder(first);
    return true;
  }
  function refreshStaging() {
    const staging = source
      ? structuredClone(source.snapshot())
      : [...state.staging];
    const changed = JSON.stringify(staging) !== JSON.stringify(state.staging);
    update({
      staging,
      sourceRevision: state.sourceRevision + Number(changed),
      retainedSourceWork: source?.retainedWork
        ? structuredClone(source.retainedWork())
        : [...state.retainedSourceWork],
    });
    const receipt = state.receipt;
    if (receipt?.status === "settled" && receipt.review.kind === "commit" &&
        receipt.operation?.state === "succeeded" && receipt.operation.result?.success === true &&
        receipt.result?.saved_tracks && receipt.result.saved_track_uris &&
        sameOrder(receipt.result.saved_track_uris, uris(receipt.review.desired)) &&
        receipt.operationId && handedOff.has(receipt.operationId) && !hasRetainedSourceWork()) {
      checkpoints.resolve(receipt.review.key, true);
    }
    if (changed && staging.length && !atomicDepth && accessConfirmed()) captureOrder(undefined, true);
  }
  function manualChange(
    rows: readonly Occurrence[],
    event: ManualDraftMutation,
  ) {
    atomic(() => {
      changed(rows);
      try {
        source?.manualDraftMutation?.(freeze(event));
      } catch (error) {
        update({
          sourceError: `The draft changed but its source staging needs review: ${asError(error).message}`,
        });
      }
    });
  }
  function discardStaging() {
    source?.discard();
    refreshStaging();
  }
  // Ordinary bootstrap callers share a read. Each inbox entry needs its own access check.
  async function load({ recheckAccess = false } = {}) {
    if (!recheckAccess && loading) return loading;
    if (!recheckAccess && accessConfirmed()) return true;
    if (state.phase === "error" && cooling()) return false;
    const generation = ++loadGeneration;
    if (!authenticated()) {
      update({
        phase: "error",
        error: Error("Confirm your session before loading this Workshop."),
      });
      loading = null;
      return false;
    }
    const baseline = state.baseline,
      readGeneration = currentReadGeneration;
    update({ phase: "loading", error: null });
    loading = (async () => {
      try {
        const savedBefore = savedMethod;
        const context = await client.context(grant);
        // A method saved during this read is newer than its answer.
        if (savedMethod && savedMethod !== savedBefore)
          context.shuffle_method = savedMethod;
        if (generation !== loadGeneration) return false;
        if (!authenticated()) throw Error("The signed-in workspace changed.");
        const pending = !hasRetainedWork() && source ? pendingSave(context, playlistId) : null;
        const readIsCurrent =
          baseline === state.baseline &&
          readGeneration === currentReadGeneration;
        const rows =
          readIsCurrent && (!state.context || !hasRetainedWork())
            ? observedOccurrences(state.working, context.tracks)
            : null;
        const snapshotChanged =
          readIsCurrent &&
          context.snapshot_id !== undefined &&
          context.snapshot_id !== state.baselineSnapshotId;
        if (snapshotChanged) currentReadGeneration++;
        const loaded: Partial<WorkshopState> = {
          context,
          ...(snapshotChanged && {
            baselineSnapshotId: undefined,
            observation: null,
          }),
          ...(rows && {
            baseline: rows,
            baselineSnapshotId: context.snapshot_id,
            working: rows,
            revision: state.revision + (state.context ? 1 : 0),
            review: null,
            observation: null,
          }),
          phase: "ready",
          error: null,
          retryUntil: cooling() ? state.retryUntil : 0,
        };
        if (state.context && rows) replaceBaseline(loaded, "reload");
        else update(loaded);
        if (pending && rows && source && !handedOff.has(pending.operation.id) &&
            state.receipt?.operationId !== pending.operation.id)
          recoverSourceSave(pending, source);
        return true;
      } catch (e) {
        if (generation === loadGeneration)
          update({
            phase: "error",
            error: asError(e),
            retryUntil: retryHint(e),
          });
        return false;
      } finally {
        if (generation === loadGeneration) loading = null;
      }
    })();
    return loading;
  }
  function move(key: string, position: number) {
    if (refuse("draft")) return false;
    const rows = state.working,
      from = rows.findIndex((r) => r.key === key),
      to = Math.max(0, Math.min(rows.length - 1, Math.trunc(position) - 1));
    if (from < 0 || !Number.isFinite(position)) return false;
    if (state.locks[rows[from]!.key] || state.locks[rows[to]!.key]) {
      update({
        notice:
          "Held tracks cannot be moved directly or used as a destination. Choose an unheld row and destination.",
      });
      return false;
    }
    const next = moveOccurrence(rows, key, position);
    if (!sameRows(rows, next)) {
      changed(next, {
        kind: "move",
        label: `Moved “${rows[from]!.track.name}” from #${from + 1} to #${to + 1}`,
      });
      captureOrder(key);
    }
    return true;
  }
  async function removeSelection(ask: GroupRemovalPrompt, signal?: AbortSignal, key?: string) {
    const before = state, owner = source, selection = before.selection;
    const targets = key === undefined ? selection?.keys : [key];
    if (!targets?.length || publishing || !canStep() || signal?.aborted) return false;
    const refusal = key === undefined ? null : cleanupRefusal(key);
    if (refusal) throw Error(refusal);
    if (!owner?.requestGroupRemoval)
      throw Error("Check Archive settings before removing selected tracks.");
    const keys = new Set(targets);
    const rows = before.working.filter(row => !keys.has(row.key));
    if (rows.length + keys.size !== before.working.length || targets.some(key => before.locks[key]))
      throw Error("The selection changed. Check the held tracks and select again.");
    if (key !== undefined && rows.some((row, i) => before.locks[row.key] && before.working[i] !== row))
      throw Error("Removing this copy would shift a held track.");
    const preflight = commitPreflight(commitBody(rows), lockedSlots());
    if ("error" in preflight) throw Error(preflight.message);
    const slot = before.working.findIndex(row => keys.has(row.key));
    return followRemoval(keys.size, signal, (checking, land) => owner.requestGroupRemoval!(keys, choice => ask(preflight.mode === "replace"
      ? { ...choice, resetDates: rows.length } : choice), checking, (stage, archiveCount) => {
      if (signal?.aborted) return false;
      if (publishing || !canStep() || owner !== source || state.selection?.keys !== selection?.keys ||
          state.working !== before.working || state.baseline !== before.baseline ||
          state.baselineSnapshotId !== before.baselineSnapshotId || !reviewMatches(state, before))
        throw Error("The selection or draft changed. Review the tracks again.");
      const current = commitPreflight(commitBody(rows), lockedSlots());
      if ("error" in current || current.mode !== preflight.mode ||
          (key !== undefined && cleanupRefusal(key)))
        throw Error("This edit can no longer be saved as shown. Review the tracks again.");
      const label = `Removed ${trackCount(keys.size)}` +
        (archiveCount ? ` and set ${archiveCount} to archive on save` : "");
      publish("Inbox", () => recordStep("remove", label, () => {
        changed(rows, undefined, key === undefined ? null : state.selection);
        stage.install();
        refreshStaging();
        stage.notify();
      }));
      captureOrder((rows[slot] ?? rows.at(-1))?.key, archiveCount > 0);
      return land(true);
    }));
  }
  async function requestRemoval(key: string, ask: RemovalPrompt, signal?: AbortSignal) {
    if (signal?.aborted) return false;
    const owner = source;
    if (!owner?.requestRemoval) return remove(key);
    return followRemoval(1, signal, (checking, land) => owner.requestRemoval!(key, ask, checking, (archive) =>
      land(!signal?.aborted && source === owner && remove(key, archive)),
    ));
  }
  /**
   * Follows a removal from its last check until it lands, fails or is given up. It lands together with the change to
   * the draft: what showed the removal can be gone right after that, and gives it up. The source refuses a second
   * removal while it checks the first.
   */
  async function followRemoval(
    tracks: number, signal: AbortSignal | undefined,
    run: (checking: () => void, land: (done: boolean) => boolean) => Promise<boolean>,
  ) {
    let settle = (_outcome: "landed" | "failed") => {};
    const outcome = new Promise<"landed" | "failed">((resolve) => { settle = resolve; });
    function checking() {
      if (signal?.aborted) return;
      removal = outcome;
      update({ removing: tracks });
    }
    function end(done: boolean) {
      settle(done ? "landed" : "failed");
      if (removal === outcome) {
        removal = null;
        update({ removing: 0 });
      }
      return done;
    }
    const giveUp = () => { end(false); };
    signal?.addEventListener("abort", giveUp, { once: true });
    try {
      return await run(checking, end);
    } finally {
      signal?.removeEventListener("abort", giveUp);
      end(false);
    }
  }
  /** How the removal under way ends, or "landed" without one. Nobody who leaves waits longer than three seconds to know. */
  async function removalOutcome() {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const waited = new Promise<"waiting">((resolve) => { timer = setTimeout(() => resolve("waiting"), 3000); });
    try {
      return await Promise.race([removal ?? "landed", waited]);
    } finally {
      clearTimeout(timer);
    }
  }
  function remove(key: string, archive = false) {
    if (refuse("draft") || !state.working.some((r) => r.key === key))
      return false;
    const removed = state.working.find((r) => r.key === key)!;
    const beforeCount = state.working.filter(
      (r) => r.uri === removed.uri,
    ).length;
    const before = state.working;
    const slot = before.indexOf(removed);
    const label = `Removed “${removed.track.name}” from #${slot + 1}${archive ? " and set it to archive on save" : ""}`;
    recordStep("remove", label, () => {
      manualChange(removeOccurrence(before, key), {
        kind: "remove",
        archive,
        occurrence: removed,
        beforeCount,
        afterCount: beforeCount - 1,
        baselineCount: state.baseline.filter((r) => r.uri === removed.uri).length,
        beforeRevision: state.revision,
        afterRevision: state.revision + 1,
      });
    });
    captureOrder((state.working[slot] ?? state.working[slot - 1])?.key, archive);
    return true;
  }
  function replace(
    next: readonly string[],
    args: {
      expectedRevision: number;
      expectedLockRevision?: number;
      tracks?: readonly DeepReadonly<WorkshopTrack>[];
      discardStaging?: boolean;
      /** Rows already matched to `next` by identity; skips URI matching. */
      rows?: readonly Occurrence[];
    },
  ) {
    if (refuse("draft")) return false;
    if (
      args.expectedRevision !== state.revision ||
      (args.expectedLockRevision !== undefined &&
        args.expectedLockRevision !== state.lockRevision)
    ) {
      update({
        notice:
          "The draft changed while this read was running. Its result was not applied.",
      });
      return false;
    }
    if (!next.every(trackURI)) {
      update({
        notice: "This order contains unsupported tracks and cannot be applied.",
      });
      return false;
    }
    if (args.discardStaging) discardStaging();
    const replacement = args.rows
      ? [...args.rows]
      : remap(state.working, next, args.tracks);
    changed(replacement);
    return true;
  }
  function append(
    tracks: readonly DeepReadonly<WorkshopTrack>[],
    args: { mode: "append" | "append-missing"; origin: string },
    /** Source staging that belongs to the same edit. */
    stage?: () => void,
  ) {
    if (refuse("draft")) return false;
    const next = appendedRows(state.working, tracks, args.mode);
    const added = next.slice(state.working.length);
    if (!added.length && !stage) return true;
    const counts = (rows: readonly Occurrence[]) =>
      Object.fromEntries(
        [...new Set(added.map((r) => r.uri))].map((uri) => [
          uri,
          rows.filter((r) => r.uri === uri).length,
        ]),
      );
    const origin = args.origin === "archive" ? " from the Archive"
      : args.origin === "external" && added.length > 1 ? " from another playlist" : "";
    const label = !added.length
      ? `Set ${trackCount(tracks.length)} already in the draft to leave the Archive on save`
      : `Added ${added.length === 1 ? `“${added[0]!.track.name}”` : trackCount(added.length)}${origin}`;
    recordStep("add", label, () => {
      if (added.length) manualChange(next, {
        kind: "append",
        occurrences: added,
        origin: args.origin,
        afterCounts: counts(next),
        baselineCounts: counts(state.baseline),
        beforeRevision: state.revision,
        afterRevision: state.revision + 1,
      });
      stage?.();
    });
    captureOrder(added.at(-1)?.key, args.origin === "archive");
    return true;
  }
  function getPreviewInput(): PreviewInput {
    return freeze({
      previewGeneration,
      draftRevision: state.revision,
      lockRevision: state.lockRevision,
      keys: state.working.map((r) => r.key),
      track_uris: uris(state.working),
      locked_positions: Object.fromEntries(
        state.working.flatMap((r, i) =>
          state.locks[r.key] ? [[i, r.uri]] : [],
        ),
      ),
    });
  }
  /**
   * Apply a preview order. `sources[i]` is the previewed row that fills slot i,
   * so duplicates of one URI keep their own identity; without it rows are
   * matched by URI and the result must still leave every held row in place.
   */
  function applyPreview(
    input: PreviewInput,
    next: readonly string[],
    sources?: readonly number[],
  ) {
    if (refuse("preview")) return false;
    const refused = () => {
      update({
        notice:
          "The preview did not preserve the complete order and held positions.",
      });
      return false;
    };
    const current = state.working;
    if (
      input.previewGeneration !== previewGeneration ||
      input.draftRevision !== state.revision ||
      input.lockRevision !== state.lockRevision ||
      input.keys.length !== current.length ||
      current.some((row, i) => input.keys[i] !== row.key)
    ) {
      update({ notice: "The draft changed while this read was running. Its result was not applied." });
      return false;
    }
    if (next.length !== current.length || !next.every(trackURI)) return refused();
    let indexes = sources;
    if (!indexes) {
      // Reserve held rows first. URI alone cannot identify two free copies.
      const free = new Map<string, number>();
      for (const [i, row] of current.entries()) {
        if (state.locks[row.key]) continue;
        if (free.has(row.uri)) {
          update({ notice: "The preview could not identify each copy. Preview the shuffle again." });
          return false;
        }
        free.set(row.uri, i);
      }
      indexes = next.map((uri, i) =>
        state.locks[current[i]!.key] ? i : free.get(uri) ?? -1,
      );
    }
    if (indexes.length !== current.length || new Set(indexes).size !== current.length)
      return refused();
    const rows: Occurrence[] = [];
    for (const [i, index] of indexes.entries()) {
      const row = current[index];
      if (
        !Number.isInteger(index) || !row || row.uri !== next[i] ||
        (state.locks[row.key] && index !== i)
      ) return refused();
      rows.push(row);
    }
    if (sameRows(current, rows)) return true;
    atomic(() => {
      changed(rows, { kind: "shuffle", label: "Shuffled the order" });
      warnAboutShuffle("Shuffle preview applied to this draft.");
    });
    captureOrder(rows.find((row, i) => row.key !== current[i]?.key)?.key);
    return true;
  }
  function warnAboutShuffle(action: string) {
    const preflight = getCommitPreflight();
    if ("error" in preflight) update({ notice: `${action} ${preflight.message}` });
  }
  function setLocks(
    locks: WorkshopState["locks"] | ResolveHeldRows,
    expectedRevision?: number,
    lockedSlots?: ResolveLockedSlots,
  ) {
    if (
      refuse("locks") ||
      (expectedRevision !== undefined &&
        expectedRevision !== state.lockRevision)
    )
      return false;
    resolveHeldRows = typeof locks === "function" ? locks : null;
    resolveLockedSlots = lockedSlots ?? null;
    update({
      locks: typeof locks === "function" ? locks(state) : { ...locks },
      lockRevision: state.lockRevision + 1,
    });
    return true;
  }
  // Every change here makes an open review stale. Only a changed Inbox or
  // Archive can also invalidate recorded edits.
  const configurationChanged = (changed: "sources" | "settings" = "sources") =>
    update({ configRevision: state.configRevision + 1 }, undefined, changed === "sources");
  // The playlist's saved method is no part of the draft, so an open review,
  // previews and recorded edits all stay as they are.
  let savedMethod: ShuffleDefaults | undefined;
  onShuffleMethod(api, actor, (id, method) => {
    if (id !== playlistId) return;
    savedMethod = method;
    if (state.context)
      update({ context: { ...state.context, shuffle_method: method } });
  });
  const validateReview = (review: Parameters<typeof reviewMatches>[1]) =>
    reviewMatches(state, review);
  const snapshotReviewBase = () =>
    captureReview(state, playlistId, ++reviewIssued, options.key?.() ?? crypto.randomUUID());
  const reviewCoordinators = new Map<number, SourceCoordinator>();
  const handedOff = new Set<number>();
  function commitBody(rows: readonly Occurrence[] = state.working): CommitBody {
    return {
      baseline_track_uris: uris(state.baseline),
      track_uris: uris(rows),
      ...commitSources(state.baseline, rows),
      baseline_added_at: state.baseline.map((row) => row.track.added_at ?? null),
      ...(state.baselineSnapshotId ? { baseline_snapshot_id: state.baselineSnapshotId } : {}),
    };
  }
  // Held rows cover only the draft. A removed row's lock still binds the save.
  const lockedSlots = () =>
    resolveLockedSlots?.(state) ??
    state.baseline.flatMap((row, position) => (state.locks[row.key] ? [position] : []));
  const getCommitPreflight = () => commitPreflight(commitBody(), lockedSlots());
  // An operation already complete on entry must not overwrite a later Spotify
  // read. If it finishes while we're watching the old baseline, adopt the
  // verified result exactly as for a save started on this page.
  const recovered = new Map<number, { watchingBaseline: boolean }>();
  function recoverSourceSave(
    pending: NonNullable<ReturnType<typeof pendingSave>>,
    coordinator: SourceCoordinator,
  ) {
    const { operation, key, tasks, children, track_uris, baseline_track_uris } = pending;
    const body = { track_uris, baseline_track_uris };
    const sourceReview = { tasks };
    const reservation = admissions.reserveReviewedContinuations(
      {
        key,
        feature: "workshop",
        label: "Recover playlist save",
        resources: spotifyResources(playlistId),
        expected: { kind: "workshop_commit", target: playlistId },
        path: `/api/workshop/${encodeURIComponent(playlistId)}/commit`,
        body: { encoding: "json", value: body },
      },
      continuationRequests(playlistId, sourceReview),
      actor,
    );
    const baseline = remap(state.baseline, baseline_track_uris);
    const desired = remap(state.baseline, track_uris);
    const refused = pending.refused ?? [];
    coordinator.listRefused?.(refused.map((save) => ({
      operationId: save.operation.id, tasks: save.tasks, children: save.children,
    })));
    refused.forEach((save) => handedOff.add(save.operation.id));
    const review: ReviewedAction = freeze({
      ...snapshotReviewBase(), key, kind: "commit" as const, sourceReview, body,
      preflight: pending.reviewed_mode ? { mode: pending.reviewed_mode } : commitPreflight(body, lockedSlots()),
      baseline, desired, summary: summarizeRows(baseline, desired),
    });
    reviewCoordinators.set(review.id, coordinator);
    recovered.set(operation.id, {
      watchingBaseline: !terminalOperationStates.has(operation.state) &&
        sameOrder(uris(state.baseline), baseline_track_uris),
    });
    atomic(() => {
      update({
        receipt: {
          review, status: "accepted", operationId: operation.id, busyId: null,
          operation, result: null, retryUntil: 0,
          message: "Checking the interrupted save and its linked playlist steps.",
        },
      });
      reservation.restore(operation, children, actor);
      reconcileReceipt();
    });
  }
  async function prepareReview() {
    if (refuse("review")) throw Error(state.notice);
    if (state.reviewing) throw Error("A review is already being prepared.");
    const coordinator = source;
    const staged = state.staging.some((s) =>
      s.kind === "raid_promotion" ? s.pending_rows.length : s.track_uris.length,
    );
    if (
      staged &&
      (!coordinator?.prepareReview || !coordinator.targetConfirmed)
    ) {
      const message =
        "Source staging needs its source coordinator review before it can be saved.";
      update({ notice: message });
      throw Error(message);
    }
    const body = commitBody();
    const preflight = commitPreflight(body, lockedSlots());
    const captured = freeze({
      ...snapshotReviewBase(),
      kind: "commit" as const,
      sourceReview: { tasks: [] },
      preflight,
      body: {
        ...body,
        ...("mode" in preflight ? { reviewed_mode: preflight.mode } : {}),
      },
    });
    if ("error" in preflight) {
      update({ review: captured });
      return captured;
    }
    const generation = previewGeneration;
    update({ reviewing: true, review: null, notice: "" });
    try {
      const scope = await client.sourceContext(
        captured.staging.some(
          (s) => s.kind === "raid_promotion" && s.pending_rows.length > 0,
        ),
        captured.staging.some(
          (s) => s.kind !== "raid_promotion" && s.track_uris.length > 0,
        ),
      );
      if (
        generation !== previewGeneration || !permission("review").allowed ||
        !validateReview(captured) ||
        coordinator !== source
      )
        throw Error("The draft or configuration changed. Review it again.");
      const input = freeze({
        actor,
        target: scope.target,
        reviewId: captured.id,
        draftRevision: captured.revision,
        configRevision: captured.configRevision,
        lockRevision: captured.lockRevision,
        sourceRevision: captured.sourceRevision,
        baseline: captured.body.baseline_track_uris,
        desired: captured.body.track_uris,
        staging: captured.staging,
        sourceContext: scope,
      });
      const sourceReview = coordinator?.prepareReview
        ? validateSourceReview(input, await coordinator.prepareReview(input))
        : { tasks: [] };
      if (
        generation !== previewGeneration || !permission("review").allowed ||
        !validateReview(captured) ||
        coordinator !== source
      )
        throw Error("The draft or configuration changed. Review it again.");
      if (sourceReview.tasks.some((task) => task.key === captured.key))
        throw new ProtocolError(
          "The target and source tasks need distinct reviewed request identities.",
        );
      const reviewed = freeze({
        ...captured,
        target: scope.target,
        sourceReview,
      });
      if (coordinator) reviewCoordinators.set(reviewed.id, coordinator);
      update({ review: reviewed });
      return reviewed;
    } catch (error) {
      update({ retryUntil: retryHint(error), notice: asError(error).message });
      throw error;
    } finally {
      update({ reviewing: false });
    }
  }
  async function prepareSnapshotRestore(snapshotId: number, previewWithDraft = false) {
    if (refuse("snapshot")) throw Error(state.notice);
    if (hasDraft() && !previewWithDraft)
      throw Error(
        "Resolve the independent local draft and source staging before restoring a snapshot.",
      );
    if (state.reviewing) throw Error("A review is already being prepared.");
    const base = freeze(snapshotReviewBase());
    update({ reviewing: true });
    try {
      const context = await client.snapshotReview(snapshotId);
      if (!authenticated() || !validateReview(base))
        throw Error("The draft changed. Review the snapshot again.");
      const review = freeze({
        ...base,
        kind: "snapshot_restore" as const,
        snapshotId,
        context,
        desired: remap(state.working, context.action.desired_track_uris),
        summary: context.action.summary,
      });
      update({ review });
      return review;
    } catch (error) {
      update({ retryUntil: retryHint(error), notice: asError(error).message });
      throw error;
    } finally {
      update({ reviewing: false });
    }
  }
  async function prepareVisibility(publicValue: boolean) {
    if (refuse("metadata")) throw Error(state.notice);
    if (state.reviewing) throw Error("A review is already being prepared.");
    const base = freeze(snapshotReviewBase());
    update({ reviewing: true });
    try {
      const context = await client.visibilityReview(publicValue);
      if (!authenticated()) throw Error("The signed-in account changed.");
      const review = freeze({
        ...base,
        kind: "privacy" as const,
        public: publicValue,
        context,
      });
      update({ review });
      return review;
    } catch (error) {
      update({ retryUntil: retryHint(error), notice: asError(error).message });
      throw error;
    } finally {
      update({ reviewing: false });
    }
  }
  async function dispatch(review: ReviewedAction, exactRetry = false) {
    const begin = () => update({
      receipt: {
        review,
        status: "submitting",
        operationId: null,
        busyId: null,
        operation: null,
        result: null,
        message: "Submitting this exact reviewed request…",
        retryUntil: 0,
      },
    });
    try {
      const binding =
        review.kind !== "commit" ? review.context.review_binding : null;
      const request: AdmissionRequest = {
        key: review.key,
        feature: "workshop",
        label: `${review.kind === "commit" ? "Save" : review.kind === "snapshot_restore" ? "Restore snapshot to" : "Change visibility of"} ${review.target.name}`,
        resources: spotifyResources(
          playlistId,
          review.kind === "commit" ? [] : review.context.resources,
          // A commit reserves each source atomically through its own continuation.
          review.kind === "commit"
            ? []
            : review.staging.map((s) => s.source_playlist_id),
        ),
        ...(review.kind === "commit" && grant && { workshopGrant: grant }),
        expected: {
          kind:
            review.kind === "commit"
              ? "workshop_commit"
              : review.kind === "privacy"
                ? "visibility"
                : "snapshot_restore",
          target: playlistId,
        },
        path:
          review.kind === "commit"
            ? `/api/workshop/${encodeURIComponent(playlistId)}/commit`
            : review.kind === "snapshot_restore"
              ? `/api/snapshots/${review.snapshotId}/restore`
              : `/api/playlist/${encodeURIComponent(playlistId)}/toggle-visibility`,
        body: {
          encoding: "json",
          value:
            review.kind === "commit"
              ? {
                  ...(review.sourceReview.tasks.length
                    ? { source_plan: sourcePlan(review.sourceReview) }
                    : {}),
                  baseline_track_uris: [...review.body.baseline_track_uris],
                  track_uris: [...review.body.track_uris],
                  ...(review.body.sources
                    ? { sources: [...review.body.sources] }
                    : {}),
                  ...(review.body.baseline_added_at
                    ? { baseline_added_at: [...review.body.baseline_added_at] }
                    : {}),
                  ...(review.body.baseline_snapshot_id
                    ? { baseline_snapshot_id: review.body.baseline_snapshot_id }
                    : {}),
                  ...(review.body.reviewed_mode
                    ? { reviewed_mode: review.body.reviewed_mode }
                    : {}),
                }
              : review.kind === "privacy"
                ? { public: review.public, reviewed_scope: binding!.scope }
                : {
                    reviewed_scope: binding!.scope,
                    reviewed_before_order: binding!.before_order,
                  },
        },
      };
      if (!exactRetry && review.kind === "commit" && grant && request.body.encoding === "json") {
        const captured = state;
        const valid = () => state.review === review && stillCurrent(captured) &&
          validateReview(review) && permission("save").allowed &&
          (!review.staging.some(step => step.kind === "raid_promotion") || permission("collect").allowed);
        let stillOpen = false;
        const verifySave = async (reason: "unavailable-storage" | "independent-order") => {
          if (!valid() || (reason === "independent-order" && review.sourceReview.tasks.length)) return false;
          const latest = await client.current(grant);
          stillOpen = latest.recovery_blocked === true;
          return latest.recovery_blocked === false && matchesBaseline(latest, captured);
        };
        if (!await checkpoints.fence(review.key, request.body.value, review.body.track_uris, valid, verifySave) || !valid()) {
          // No admission call has run. Release only this exact marker.
          checkpoints.resolve(review.key, false);
          update({ notice: `This save was not sent. ${stillOpen
            ? "Review any open save results or playlist holds before saving."
            : "Check the browser order and review the draft again."}` });
          return false;
        }
      }
      begin();
      const accepted = exactRetry
        ? await admissions.retry(review.key, authenticated() ? actor : null)
        : review.kind === "commit" && review.sourceReview.tasks.length
          ? await admissions
              .reserveReviewedContinuations(
                request,
                continuationRequests(playlistId, review.sourceReview),
                accessConfirmed() ? actor : null,
              )
              .submitTarget(authenticated() ? actor : null)
          : await admissions.submit(request, authenticated() ? actor : null);
      if (accepted.status !== "accepted")
        throw new ProtocolError("This write requires an accepted operation.");
      const op = accepted.operation;
      const expected =
        review.kind === "commit"
          ? "workshop_commit"
          : review.kind === "privacy"
            ? "visibility"
            : review.kind;
      if (op.kind !== expected || !op.targets.includes(playlistId))
        throw new ProtocolError(
          "The accepted operation names a different action or target.",
        );
      update({
        receipt: {
          review,
          status: "accepted",
          operationId: op.id,
          busyId: null,
          operation: op,
          result: null,
          message: `Operation ${op.id} was accepted. Closing this panel does not cancel it.`,
          retryUntil: 0,
        },
      });
      operations.accept(op);
      // A different surface may already have published this terminal operation.
      reconcileReceipt();
    } catch (e) {
      const error = asError(e),
        unknown =
          admissions.getSnapshot().has(review.key) &&
          admissionUnknown(admissions, review.key, e),
        until = retryDeadline(e, Date.now()) ?? 0;
      const busy =
        !unknown && e instanceof ConflictError ? e.error.operation_id : null;
      update({
        retryUntil: until,
        receipt: {
          review,
          status: unknown ? "unknown" : "refused",
          operationId: null,
          busyId: busy ?? null,
          operation: null,
          result:
            e instanceof ApiRequestError
              ? targetResult(
                  e.error as unknown as import("../../../api/contracts.ts").JsonRecord,
                )
              : null,
          message: busy
            ? `${error.message} Operation ${busy} retains this target.`
            : unknown
              ? `${error.message} Keep this exact request; no new save is safe until it is reconciled.`
              : error.message,
          retryUntil: until,
        },
      });
      if (busy) operations.observe(busy);
      if (!unknown) checkpoints.resolve(review.key, false);
    }
    return true;
  }
  async function submitReviewed(id: number) {
    const r = state.review;
    if (checkpointDispatch || state.reviewing || !r || r.id !== id) return false;
    if (refuse(r.kind === "privacy" ? "metadata" : "save")) return false;
    if (r.kind === "commit" && r.staging.some((s) => s.kind === "raid_promotion") &&
        refuse("collect")) return false;
    if (!validateReview(r)) {
      update({
        notice: "This review is out of date. Review the current draft again.",
      });
      return false;
    }
    if (r.kind === "commit" && "error" in r.preflight) {
      update({ notice: r.preflight.message });
      return false;
    }
    checkpointDispatch = true;
    try {
      return await dispatch(r);
    } finally {
      checkpointDispatch = false;
    }
  }
  async function retryExactRequest() {
    const r = state.receipt;
    if (
      !r ||
      r.status !== "unknown" ||
      r.review.kind === "commit" ||
      !accessConfirmed() ||
      Date.now() < r.retryUntil
    )
      return false;
    await dispatch(r.review, true);
    return true;
  }
  const observeReceipt = () => {
    const id = state.receipt?.operationId;
    if (id) operations.observe(id);
  };
  function deliverSourceHandoff(proof: SourceTargetConfirmation) {
    const coordinator = reviewCoordinators.get(proof.reviewId);
    if (!coordinator?.targetConfirmed) {
      update({
        sourceHandoff: proof,
        sourceError:
          "The target was saved. Reopen its original source tools to finish the retained source work.",
      });
      return false;
    }
    try {
      coordinator.targetConfirmed(proof);
      handedOff.add(proof.operationId);
      refreshStaging();
      update({ sourceHandoff: null, sourceError: "" });
      return true;
    } catch (error) {
      update({
        sourceHandoff: proof,
        sourceError: `The target was saved; source work is retained: ${asError(error).message}`,
      });
      return false;
    }
  }
  function retrySourceHandoff() {
    if (!accessConfirmed() || !state.sourceHandoff) return false;
    const proof = state.sourceHandoff;
    const operation = operations
      .getSnapshot()
      .get(proof.operationId)?.operation;
    if (
      !operation ||
      !admissions.activateReviewedContinuations(proof.key, operation, actor)
    )
      return false;
    return atomic(() => deliverSourceHandoff(proof));
  }
  function reconcileReceipt() {
    const receipt = state.receipt;
    if (!receipt?.operationId) return;
    const observed = operations.getSnapshot().get(receipt.operationId);
    if (!observed?.operation) return;
    const op = observed.operation;
    const claim = admissions.getSnapshot().get(receipt.review.key);
    const expected =
      receipt.review.kind === "commit"
        ? "workshop_commit"
        : receipt.review.kind === "privacy"
          ? "visibility"
          : receipt.review.kind;
    if (
      claim?.relation !== "original" ||
      claim.operationId !== receipt.operationId ||
      op.kind !== expected ||
      !op.targets.includes(playlistId)
    )
      return;
    const terminal = terminalOperationStates.has(op.state);
    // A recovered operation may already be terminal at admission. Object identity
    // only deduplicates a result after its effects have been applied.
    if (receipt.operation === op && (!terminal || receipt.status === "settled"))
      return;
    const result = targetResult(op.result);
    let patch: Partial<WorkshopState> = {
      receipt: {
        ...receipt,
        status: terminal ? "settled" : "accepted",
        operation: op,
        result,
        message:
          typeof op.result?.message === "string"
            ? op.result.message
            : `Operation ${op.id}: ${op.state.replaceAll("_", " ")}.`,
      },
    };
    const recovery = recovered.get(op.id);
    const restoring = !!recovery;
    const useResult = !recovery || recovery.watchingBaseline;
    if (terminal && useResult && receipt.review.kind !== "privacy") {
      // An inspection begun before a possible write cannot supply a new baseline.
      currentReadGeneration++;
      patch = { ...patch, baselineSnapshotId: undefined, observation: null };
    }
    let commitSaved = false;
    if (
      terminal &&
      op.state === "succeeded" &&
      op.result?.success === true &&
      admissions.getSnapshot().get(receipt.review.key)?.relation === "original"
    ) {
      if (
        receipt.review.kind === "privacy" &&
        typeof op.result.public === "boolean" &&
        state.context
      )
        patch = {
          ...patch,
          context: {
            ...state.context,
            playlist: { ...state.context.playlist, public: op.result.public },
          },
        };
      else if (receipt.review.kind === "snapshot_restore") {
        const verified = verifiedRestore(op, receipt.review);
        if (
          verified &&
          state.revision === receipt.review.revision &&
          state.sourceRevision === receipt.review.sourceRevision
        ) {
          const rows = observedOccurrences(
            receipt.review.desired,
            verified.tracks,
          );
          patch = {
            ...patch,
            baseline: rows,
            baselineSnapshotId: verified.snapshot_id,
            working: rows,
            revision: state.revision + 1,
            review: null,
            observation: null,
            notice: "Snapshot restored to Spotify.",
          };
        }
      } else if (
        receipt.review.kind === "commit" &&
        useResult &&
        result &&
        ["saved", "already_applied"].includes(result.target_status) &&
        result.saved_tracks !== null &&
        result.saved_track_uris &&
        sameOrder(result.saved_track_uris, uris(receipt.review.desired)) &&
        state.revision === receipt.review.revision &&
        state.sourceRevision === receipt.review.sourceRevision
      ) {
        const rows = result.saved_tracks
          ? observedOccurrences(receipt.review.desired, result.saved_tracks)
          : remap(receipt.review.desired, result.saved_track_uris);
        commitSaved = true;
        patch = {
          ...patch,
          baseline: rows,
          baselineSnapshotId: result.snapshot_id,
          working: rows,
          revision: state.revision + 1,
          review: null,
          observation: null,
          notice: "Playlist saved to Spotify.",
        };
      }
    }
    atomic(() => {
      if (receipt.review.kind === "snapshot_restore" && patch.baseline) {
        discardStaging();
        replaceBaseline(patch, "save");
      } else if (commitSaved) replaceBaseline(patch, "save");
      else update(patch);
      if (
        receipt.review.kind === "commit" &&
        receipt.review.sourceReview.tasks.length &&
        !handedOff.has(op.id) &&
        !state.sourceHandoff &&
        op.state === "succeeded" &&
        op.result?.success === true &&
        result &&
        ["saved", "already_applied"].includes(result.target_status) &&
        result.saved_track_uris &&
        sameOrder(result.saved_track_uris, uris(receipt.review.desired)) &&
        admissions.getSnapshot().get(receipt.review.key)?.relation ===
          "original"
      ) {
        const proof = freeze({
          ...(restoring && { recovered: true }),
          actor,
          target: receipt.review.target,
          reviewId: receipt.review.id,
          operationId: op.id,
          key: receipt.review.key,
          savedTrackUris: [...result.saved_track_uris],
          sourceReview: structuredClone(receipt.review.sourceReview),
          staging: structuredClone(receipt.review.staging),
          sourceRevision: receipt.review.sourceRevision,
        });
        if (
          admissions.activateReviewedContinuations(
            receipt.review.key,
            op,
            accessConfirmed() ? actor : null,
          )
        ) {
          deliverSourceHandoff(proof);
          if (restoring) {
            const matches = sameOrder(uris(state.baseline), proof.savedTrackUris);
            update({ notice: matches
              ? "Recovered a previous save. Open Review save results to finish its linked playlist steps."
              : "The previous save finished with a different order. Compare with Spotify before continuing." });
          }
        } else
          update({
            sourceHandoff: proof,
            sourceError:
              "The target was saved. Confirm the original account and finish its reviewed source changes.",
          });
      }
    });
    if (commitSaved && !hasRetainedSourceWork() && !receipt.review.staging.length) {
      checkpoints.resolve(receipt.review.key, true);
    } else if (admissions.getSnapshot().get(receipt.review.key)?.relation === "original" &&
      verifiedNoWrite(op)) {
      checkpoints.resolve(receipt.review.key, false);
    }
  }
  operations.subscribe(reconcileReceipt);
  async function checkCurrent() {
    if (state.checking || !accessConfirmed() || cooling()) return false;
    const generation = currentReadGeneration,
      baseline = state.baseline;
    update({ checking: true, observation: null, notice: "" });
    try {
      const value = await client.current();
      if (!authenticated()) throw Error("The signed-in account changed.");
      if (generation !== currentReadGeneration || baseline !== state.baseline)
        return false;
      const snapshotChanged =
        state.baselineSnapshotId !== undefined &&
        ((value.snapshot_id !== undefined &&
          value.snapshot_id !== state.baselineSnapshotId) ||
          !sameObservedRows(value.tracks, baseline));
      if (snapshotChanged) currentReadGeneration++;
      update({
        observation: freeze({ ...value, id: ++observationIssued }),
        ...(snapshotChanged && { baselineSnapshotId: undefined }),
        notice:
          "Current Spotify order loaded. This read does not settle a queued operation or confirm history.",
      });
      return true;
    } catch (e) {
      if (generation !== currentReadGeneration || baseline !== state.baseline)
        return false;
      update({
        observation: null,
        notice: asError(e).message,
        retryUntil: retryHint(e),
      });
      return false;
    } finally {
      update({ checking: false });
    }
  }
  async function restoreCheckpoint(expected: CheckpointVersion, signal: AbortSignal, earlier: boolean) {
    const captured = state;
    const valid = () => !!grant && !signal.aborted && stillCurrent(captured) &&
      captured.configRevision === state.configRevision &&
      !hasRetainedWork() && !state.reviewing && permission("draft").allowed &&
      permission("review").allowed;
    if (!valid()) return { message: "Finish the current draft or save result before resuming." };
    try {
      const current = await client.current(grant, signal);
      if (!valid()) return { message: "Workshop changed while checking the order. Try again." };
      if (current.recovery_blocked !== false)
        return { message: "Review any open save results or playlist holds before resuming." };
      if (!matchesBaseline(current, captured))
        return { message: "Spotify’s order changed. The browser order is still kept for inspection." };
      const verified = await session.revalidate(signal, valid);
      if (!verified?.signed_in || !valid())
        return { message: "Your Workshop access could not be confirmed. Check it again." };
      const entry = await checkpoints.verify(expected);
      if (!valid() || entry?.kind !== "order" || (entry.coverage === "incomplete" && !earlier))
        return { message: "The saved browser order changed or could not be verified. Check it again." };
      if (captured.baseline.some((row, i) => captured.locks[row.key] && entry.rows[i]?.key !== row.key))
        return { message: "The browser order moves a pinned copy. Review pinned tracks before continuing." };
      update({
        working: entry.rows,
        selection: null,
        revision: state.revision + 1,
        review: null,
        notice: "Browser order resumed. Review changes before saving to Spotify.",
      });
      checkpoints.adopt(entry, state.revision);
      return { focus: entry.focusSlot === undefined ? null : entry.rows[entry.focusSlot]?.key ?? null };
    } catch (error) {
      if (!signal.aborted) update({ retryUntil: retryHint(error) });
      return { message: "Spotify’s current order or access could not be verified. Try again." };
    }
  }
  async function checkSaveStatus(reviewId: number, signal: AbortSignal) {
    const receipt = state.receipt;
    if (!grant || !accessConfirmed() || signal.aborted || cooling() ||
        receipt?.review.kind !== "commit" || receipt.review.id !== reviewId ||
        receipt.status !== "unknown" || Date.now() < receipt.retryUntil) return null;
    // The registered body includes the exact linked plan. Never rebuild it from a later draft.
    const key = receipt.review.key;
    const claim = admissions.getSnapshot().get(key);
    if (claim?.status !== "unknown" || claim.request.workshopGrant !== grant ||
        claim.request.body.encoding !== "json") return null;
    try {
      const digest = await checkpointDigest(claim.request.body.value);
      if (state.receipt !== receipt) return null;
      return await lookupSubmission({ key, digest }, signal);
    } catch {
      return null;
    }
  }
  async function lookupSubmission(submission: CheckpointSubmission, signal: AbortSignal) {
    if (!grant || !accessConfirmed() || signal.aborted || cooling()) return null;
    try {
      const id = await client.requestStatus(grant, submission, signal);
      if (!id || signal.aborted || !accessConfirmed()) return null;
      const operation = await api.getOperation(id, { signal });
      if (signal.aborted || !accessConfirmed() || operation.id !== id || operation.kind !== "workshop_commit" ||
          !operation.targets.includes(playlistId)) return null;
      const original = state.receipt;
      if (original?.status === "unknown" && original.review.kind === "commit" &&
          original.review.key === submission.key &&
          admissions.getSnapshot().get(submission.key)?.status === "unknown") {
        // This read proves the original admission. Reattach its result without
        // dispatching another target request or starting new source writes.
        recovered.set(operation.id, { watchingBaseline: true });
        atomic(() => {
          update({ receipt: {
            ...original, status: "accepted", operationId: operation.id, operation,
            message: "We found the original save. You can close this panel while it finishes.",
          } });
          admissions.accept(submission.key, operation);
          reconcileReceipt();
        });
      }
      return operation;
    } catch (error) {
      if (!signal.aborted) update({ retryUntil: retryHint(error) });
      return null;
    }
  }
  async function checkCheckpointSubmission(submission: CheckpointSubmission, signal: AbortSignal) {
    const operation = await lookupSubmission(submission, signal);
    if (!operation || !grant || signal.aborted || !accessConfirmed()) return null;
    try {
      if (verifiedNoWrite(operation)) {
        checkpoints.resolve(submission.key, false);
      } else if (operation.state === "succeeded" && operation.result?.success === true) {
        const result = targetResult(operation.result);
        if (result?.saved_tracks && result.saved_track_uris &&
            ["saved", "already_applied"].includes(result.target_status)) {
          const current = await client.current(grant, signal);
          if (!signal.aborted && accessConfirmed() && !hasRetainedSourceWork() &&
              current.recovery_blocked === false) {
            checkpoints.resolve(submission.key, true);
          }
        }
      }
      return operation;
    } catch (error) {
      if (!signal.aborted) update({ retryUntil: retryHint(error) });
      return null;
    }
  }
  function invalidateBaselineSnapshot(baseline: WorkshopState["baseline"]) {
    if (baseline !== state.baseline) return;
    currentReadGeneration++;
    update({ baselineSnapshotId: undefined, observation: null });
  }
  function adoptCurrent(id: number) {
    const o = state.observation;
    if (!o || o.id !== id || refuse("history")) return false;
    atomic(() => {
      discardStaging();
      const rows = observedOccurrences(state.working, o.tracks);
      replaceBaseline(
        {
          baseline: rows,
          baselineSnapshotId: o.snapshot_id,
          working: rows,
          revision: state.revision + 1,
          review: null,
          notice:
            "This view now uses the inspected Spotify order. Local Undo and Redo were cleared. Spotify is unchanged.",
        },
        "reload",
      );
    });
    checkpoints.retire();
    return true;
  }
  function parkCoveredDraft(revision: number) {
    if (publishing || !accessConfirmed() || state.revision !== revision || state.staging.length ||
        hasUnresolvedReceipt() || hasRetainedSourceWork()) return;
    currentReadGeneration++;
    checkpoints.releaseEditor();
    update({
      phase: "idle",
      working: state.baseline,
      revision: revision + 1,
      review: null,
      observation: null,
      notice: "",
    });
  }
  function discardLocal() {
    if (publishing || !authenticated()) return false;
    if (
      state.receipt?.review.kind !== "privacy" &&
      (state.receipt?.status === "submitting" ||
        state.receipt?.status === "accepted" ||
        state.receipt?.status === "unknown")
    ) {
      update({
        notice:
          "Resolve the pending Spotify save before discarding the draft.",
      });
      return false;
    }
    discardStaging();
    update({
      working: [...state.baseline],
      selection: null,
      revision: state.revision + 1,
      review: null,
      notice: "Local draft changes discarded.",
      sourceError: state.sourceHandoff ? state.sourceError : "",
    });
    checkpoints.retire();
    return true;
  }
  function stillCurrent(captured: WorkshopState) {
    return (
      accessConfirmed() &&
      !cooling() &&
      captured.revision === state.revision &&
      captured.lockRevision === state.lockRevision &&
      captured.sourceRevision === state.sourceRevision &&
      captured.baseline === state.baseline &&
      captured.baselineSnapshotId === state.baselineSnapshotId
    );
  }
  async function readDrafts() {
    const { drafts, applied } = await client.drafts(pendingDraft?.writeId);
    if (!authenticated()) return false;
    if (applied) retainPendingDraft(null);
    update({
      drafts,
      draftsLoaded: true,
      draftsUnknown: pendingDraft !== null,
      draftsError: pendingDraft
        ? "No saved result yet. You can safely retry the same request."
        : "",
      ...(applied ? { notice: "The previous saved draft change is confirmed." } : {}),
    });
    return true;
  }
  async function loadDrafts() {
    if (state.draftsBusy || !authenticated() || cooling()) return false;
    update({ draftsBusy: true, draftsError: "" });
    try {
      return await readDrafts();
    } catch (e) {
      update({ retryUntil: retryHint(e), draftsError: asError(e).message });
      return false;
    } finally {
      update({ draftsBusy: false });
    }
  }
  async function writeDraft(write: NamedDraftWrite) {
    const retrying = pendingDraft !== null;
    retainPendingDraft(write);
    let saved;
    try {
      saved = await client.writeDraft(write);
    } catch (e) {
      // A refusal before reaching the named draft service (for example, an
      // expired session) cannot resolve an earlier ambiguous attempt.
      const authoritativeRefusal = e instanceof ApiRequestError &&
        ["saved_draft_not_found", "draft_revision_conflict"].includes(e.error.error_code);
      if (!isOutcomeUnknown(e) && (!retrying || authoritativeRefusal))
        retainPendingDraft(null);
      if (authoritativeRefusal && authenticated()) {
        try {
          await readDrafts();
        } catch {
          // Preserve the conflict message even if refreshing the list fails.
        }
      }
      update({
        draftsUnknown: pendingDraft !== null,
        retryUntil: retryHint(e),
        draftsError: asError(e).message,
      });
      return false;
    }
    retainPendingDraft(null);
    if (!authenticated()) return false;
    if (write.kind === "delete") {
      update({ drafts: state.drafts.filter((d) => d.id !== write.id) });
    } else if (saved?.draft_write_id === write.writeId) {
      update({
        drafts: [saved, ...state.drafts.filter((d) => d.id !== saved.id)],
        draftsLoaded: true,
      });
    } else {
      // An exact retry can confirm a past write after someone else changed or
      // deleted that draft. Show the current list, without reconstructing it.
      try {
        await readDrafts();
      } catch (e) {
        update({ retryUntil: retryHint(e), draftsError: asError(e).message });
      }
    }
    update({
      draftsUnknown: false,
      notice: write.kind === "delete"
        ? "Saved draft deleted."
        : `Draft “${write.name}” saved.`,
    });
    return true;
  }
  async function saveDraft(name: string, id?: number, revision?: string) {
    if (state.draftsBusy || state.draftsUnknown || cooling() || refuse("history"))
      return false;
    name = name.trim();
    if (!name) {
      update({ draftsError: "Give this draft a name." });
      return false;
    }
    if (id !== undefined && !revision) return false;
    draftTicket++;
    const captured = state,
      order = uris(state.working);
    update({ draftsBusy: true, draftsError: "" });
    try {
      const map = await encodeDraft(
        playlistId,
        captured.baseline,
        captured.working,
        captured.baselineSnapshotId,
      );
      if (!stillCurrent(captured) || !permission("history").allowed) {
        update({
          draftsError:
            "This draft changed while saving. Check the order and save again.",
        });
        return false;
      }
      const write = { writeId: crypto.randomUUID(), name, order, map };
      return await writeDraft(id === undefined
        ? { kind: "create", ...write }
        : { kind: "update", id, revision: revision!, ...write });
    } catch (e) {
      update({ draftsError: asError(e).message });
      return false;
    } finally {
      update({ draftsBusy: false });
    }
  }
  async function deleteDraft(id: number, revision: string) {
    if (state.draftsBusy || state.draftsUnknown || cooling() || refuse("history"))
      return false;
    draftTicket++;
    update({ draftsBusy: true, draftsError: "" });
    try {
      return await writeDraft({
        kind: "delete", id, revision, writeId: crypto.randomUUID(),
      });
    } finally {
      update({ draftsBusy: false });
    }
  }
  async function retryDraftWrite() {
    if (!pendingDraft || state.draftsBusy || cooling() || refuse("history"))
      return false;
    draftTicket++;
    update({ draftsBusy: true, draftsError: "" });
    try {
      return await writeDraft(pendingDraft);
    } finally {
      update({ draftsBusy: false });
    }
  }
  async function loadNamedDraft(id: number, allowReplace = false) {
    if (
      cooling() ||
      state.draftsBusy ||
      refuse("draft") ||
      refuse("history") ||
      hasUnresolvedReceipt() ||
      hasRetainedSourceWork()
    )
      return false;
    const ticket = ++draftTicket,
      captured = state;
    const valid = () =>
      ticket === draftTicket &&
      stillCurrent(captured) &&
      permission("draft").allowed &&
      permission("history").allowed &&
      !state.draftsBusy &&
      !hasUnresolvedReceipt() &&
      !hasRetainedSourceWork();
    update({ draftsError: "" });
    try {
      const saved = await client.draft(id);
      if (!valid()) return false;
      const listed = captured.drafts.find((d) => d.id === id);
      if (
        listed &&
        listed.revision !== saved.revision
      ) {
        update({
          draftsError:
            "That saved draft changed. Refresh saved drafts before loading it.",
        });
        return false;
      }
      if (
        !saved.occurrence_map &&
        (!listed || !allowReplace || Object.keys(captured.locks).length)
      ) {
        update({
          draftsError:
            "This older draft only stores the order. Confirm the order and check for locked tracks first.",
        });
        return false;
      }
      const rows = await restoreDraft(
        saved,
        captured.baseline,
        captured.baselineSnapshotId,
      );
      if (!valid()) return false;
      if (hasDraft() && !allowReplace) {
        update({
          draftsError:
            "Confirm replacing the local draft before loading this saved draft.",
        });
        return false;
      }
      return atomic(() => {
        const applied = replace(saved.track_uris, {
          expectedRevision: captured.revision,
          expectedLockRevision: captured.lockRevision,
          discardStaging: true,
          rows,
        });
        if (applied) {
          checkpoints.retire();
          update({
            review: null,
            notice: `Draft “${saved.session_name}” loaded. Review the order before saving to Spotify.`,
          });
        }
        return applied;
      });
    } catch (e) {
      if (valid())
        update({ retryUntil: retryHint(e), draftsError: asError(e).message });
      return false;
    }
  }
  const registerSourceCoordinator = (coordinator: SourceCoordinator) => {
    if (source && source !== coordinator)
      throw Error("Only one source coordinator may own this target.");
    if (source !== coordinator) clearOrderUndo();
    source = coordinator;
    sourceOff?.();
    sourceOff = coordinator.subscribe(refreshStaging);
    refreshStaging();
    return () => {
      sourceOff?.();
      sourceOff = null;
      source =
        null; /* Keep staging until an explicit coordinator discard/reconciliation. */
      clearOrderUndo();
    };
  };
  const claim = (c: ResourceClaim) => {
    update({
      claims: [
        ...state.claims.filter(
          (x) => x.owner !== c.owner || x.resource !== c.resource,
        ),
        c,
      ],
    });
    return () => update({ claims: state.claims.filter((x) => x !== c) });
  };
  session.subscribe(() => update({}));
  return {
    api,
    client,
    operations,
    actor,
    playlistId,
    workspaceId,
    identityKey: JSON.stringify([actor, workspaceId, playlistId, grant]),
    grant,
    checkpoints,
    restoreCheckpoint,
    checkCheckpointSubmission,
    accessConfirmed,
    hasRetainedWork,
    hasUnresolvedReceipt,
    subscribe: (fn: () => void) => {
      listeners.add(fn);
      return () => {
        listeners.delete(fn);
      };
    },
    atomic,
    onBaselineReplaced: (fn: BaselineReplacementListener) => {
      baselineReplacementListeners.add(fn);
    },
    getSnapshot: () => state,
    load,
    permission,
    hasDraft,
    hasRetainedSourceWork,
    retrySourceHandoff,
    refreshPlaylistHolds: () =>
      admissions.refreshPlaylistHolds(playlistId, () =>
        authenticated() ? actor : null,
      ),
    moveOccurrence: move,
    canSelectTracks: canStep,
    beginSelection,
    clearSelection,
    toggleTrack,
    focusTrack,
    previewMove,
    isMoveCurrent,
    moveSelection,
    clearOrderUndo,
    canUndoOrder,
    canRedoOrder,
    inboxReleaseChanged,
    undoOrder: () => step("undo"),
    redoOrder: () => step("redo"),
    requestRemoval,
    removeSelection,
    removalOutcome,
    removeOccurrence: (key: string) => !source?.requestRemoval && remove(key),
    appendTracks: append,
    commitInbox,
    isPublishingInbox: () => publishing === "Inbox",
    replaceDraftOrder: replace,
    getPreviewInput,
    applyPreview,
    getCommitPreflight,
    cleanupLocks,
    setLocks,
    configurationChanged,
    prepareReview,
    prepareSnapshotRestore,
    prepareVisibility,
    submitReviewed,
    retryExactRequest,
    checkSaveStatus,
    observeReceipt,
    checkCurrent,
    invalidateBaselineSnapshot,
    adoptCurrent,
    discardLocal,
    parkCoveredDraft,
    registerSourceCoordinator,
    claim,
    loadDrafts,
    saveDraft,
    deleteDraft,
    retryDraftWrite,
    loadNamedDraft,
    reviewIsCurrent: () => !!state.review && validateReview(state.review),
    retainTool: <T extends object>(
      id: ToolId | "named-drafts",
      initial: () => T,
    ): T => {
      if (!tools.has(id)) tools.set(id, initial());
      return tools.get(id) as T;
    },
  };
}
export type WorkshopController = ReturnType<typeof createWorkshopController>;
const controllers = new WeakMap<ApiClient, Map<string, WorkshopController>>();
export function getWorkshopController(
  api: ApiClient,
  session: SessionStore,
  actor: string,
  playlistId: string,
) {
  let cache = controllers.get(api);
  if (!cache) {
    cache = new Map();
    controllers.set(api, cache);
  }
  const key = JSON.stringify([
    actor,
    confirmedWorkspace(session.getSnapshot(), actor),
    playlistId,
    spotifyGrant(session),
  ]);
  let c = cache.get(key);
  if (!c) {
    c = createWorkshopController(api, session, actor, playlistId, { checkpoint: true });
    cache.set(key, c);
  }
  return c;
}
