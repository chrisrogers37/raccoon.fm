import { terminalOperationStates } from "../../../api/contracts.ts";
import type {
  JsonRecord,
  Operation,
  RoutineRow,
  WorkshopTrack,
} from "../../../api/contracts.ts";
import {
  ApiRequestError,
  isOutcomeUnknown,
  ProtocolError,
  retryDeadline,
} from "../../../api/errors.ts";
import { inRange, record } from "../../../api/guards.ts";
import type { AdmissionRequest } from "../../../operations/admissions.ts";
import { getAdmissionRegistry } from "../../../operations/admissions.ts";
import { sourceStepRefused } from "../../../operations/domain-evidence.ts";
import type { OperationStore } from "../../../operations/store.ts";
import type { WorkshopController } from "../core/controller.ts";
import type {
  InboxEdit,
  ObservedSource,
  PreparedInbox,
  SourceStep,
  RemovalPrompt,
  GroupRemovalPrompt,
  SourcePrepareInput,
  SourceContext,
  SourceTargetConfirmation,
  RefusedSource,
  ManualDraftMutation,
} from "../core/source-types.ts";
import { notifyInboxListeners } from "../core/draft-history.ts";
import { stepSummary } from "./linked-review.ts";
import { reviewSourceRemoval } from "../core/source-review.ts";
import { collection, inboxEdit, mismatches, pendingAfterRemoval, projection } from "./inbox-edit.ts";
import { checkRemovalSource, groupRemoval } from "./group-removal.ts";
import { reviewMatches } from "../core/review.ts";
import { sameOrder } from "../core/occurrences.ts";

import type { SourceStagingSnapshot } from "../core/types.ts";
import { createRoutineClient } from "../../routines/client.ts";
import type { Linked } from "../../routines/model.ts";
import { createSourcesClient } from "./client.ts";
import {
  cancelArchiveCopies,
  confirmedDismissal,
  createSourceAction,
  freeze,
  matchPendingRows,
  prepareTasks,
  records,
  removeArchiveCopy,
  retainedOutcome,
  sharedRestoreConflict,
  sourceResult,
  stepFacts,
  taskOperationKind,
  taskPath,
} from "./model.ts";
import type {
  ArchivePair,
  PendingTrack,
  PendingIdentity,
  SelectionReview,
  DismissalReview,
  QueuedAction,
  RaidStatus,
  ReadState,
  RetainedTask,
  SourceState,
  SourceTask,
  SourceWork,
  Staging,
} from "./types.ts";
const initial = <T>(value: T): ReadState<T> => ({
  phase: "idle",
  value,
  error: "",
  retryUntil: 0,
});
const message = (e: unknown) =>
  e instanceof Error ? e.message : "This action could not be confirmed.";
type ReportStepError = (error: string) => void;
export function createSourcesController(
  c: WorkshopController,
  options: {
    operations?: OperationStore;
    key?: () => string;
  } = {},
) {
  const client = createSourcesClient(c.api, c.playlistId),
    operations = options.operations ?? c.operations,
    admissions = getAdmissionRegistry(c.api, c.actor, operations),
    listeners = new Set<() => void>(),
    stagingListeners = new Set<() => void>(),
    key = options.key ?? (() => crypto.randomUUID());
  const routineClient = createRoutineClient(c.api);
  let state: SourceState = {
    routines: initial([]),
    latest: {},
    histories: {},
    runReview: null,
    pair: initial(null),
    status: initial(null),
    pending: initial([]),
    pendingSelection: null,
    selectionRevision: 0,
    missingPending: [],
    archive: initial({ tracks: [], total: 0 }),
    owned: initial([]),
    stagedPending: [],
    stagedRestore: [],
    archiveQueue: [],
    pendingSource: null,
    archiveSource: null,
    retained: [],
    actions: [],
    url: "",
    dripInput: "",
    sourceCountInputs: {},
    selectedCollection: "",
    selectedArchive: "",
    message: "",
    error: "",
    busy: false,
    retryUntil: 0,
    configurationUnknown: false,
  };
  let syncActionClaims = () => {};
  // Keep successful evidence when a later refresh is in progress or fails.
  let confirmedPending: readonly PendingTrack[] | null = null;
  // Each input edit has its own identity, even when the user types the same value again.
  let dripDraft: { value: string } | null = null;
  const candidate = (patch: Partial<SourceState>) => {
    const next = { ...state, ...patch };
    if (patch.pending || patch.stagedPending) {
      next.missingPending = next.pending.phase === "ready"
        ? mismatches(next.pending.value, next.stagedPending) : [];
    }
    // Undoing a removal can re-stage a find checked since it was released.
    if (patch.stagedPending?.length && next.pendingSelection?.length) {
      const staged = new Set(patch.stagedPending.map((row) => row.id));
      const checked = next.pendingSelection.filter((row) => !staged.has(row.id));
      if (checked.length !== next.pendingSelection.length)
        next.pendingSelection = checked.length ? checked : null;
    }
    if ("pendingSelection" in patch || next.pendingSelection !== state.pendingSelection)
      next.selectionRevision++;
    return freeze(next);
  };
  const update = (patch: Partial<SourceState>) => {
    state = candidate(patch);
    syncActionClaims();
    listeners.forEach((fn) => fn());
  };
  const stageUpdate = (patch: Partial<SourceState>) => {
    update(patch);
    stagingListeners.forEach((fn) => fn());
  };
  const active = () => c.permission("pause").allowed;
  const assertActor = () => {
    if (!active())
      throw Error("Confirm the original signed-in account before continuing.");
  };
  const errorPatch = (e: unknown) => ({
    error: message(e),
    retryUntil: retryDeadline(e, Date.now()) ?? state.retryUntil,
  });
  const cooling = () => Date.now() < state.retryUntil;
  let bootRelease: (() => void) | null = null,
    pairPromise: Promise<void> | null = null,
    initialization: Promise<void> | null = null,
    initializationTicket = 0,
    accessEpoch = 0,
    booted = false,
    reading = new Map<string, number>();
  function bootClaim() {
    bootRelease ??= c.claim({
      owner: "workshop-sources-pair-bootstrap",
      resource: `tracks:${c.playlistId}`,
      access: "write",
      reason:
        "Confirm archive settings before editing tracks. Retry the archive settings read if it failed.",
    });
  }
  async function read<
    K extends "pair" | "status" | "pending" | "archive" | "owned",
  >(name: K, load: () => Promise<SourceState[K]["value"]>) {
    if (!active() || cooling() || c.isPublishingInbox()) return;
    if (name === "pending" || name === "status" || name === "pair")
      cancelSelectionReview();
    const ticket = (reading.get(name) ?? 0) + 1;
    const epoch = accessEpoch;
    const sourceRevision = c.getSnapshot().sourceRevision;
    reading.set(name, ticket);
    update({
      [name]: { ...state[name], phase: "loading", error: "" },
    } as Partial<SourceState>);
    try {
      const value = await load();
      assertActor();
      if (reading.get(name) !== ticket) return;
      if (epoch !== accessEpoch ||
          (name === "pending" && sourceRevision !== c.getSnapshot().sourceRevision))
        throw Error("The draft or access changed during this read. Refresh to try again.");
      if (name === "pending") {
        acceptPending(value as PendingTrack[]);
        return;
      }
      if (name === "status") {
        acceptStatus(value as RaidStatus | null);
        return;
      }
      const pairingChanged =
        name === "pair" &&
        (state.pair.value?.archive_playlist_id ?? null) !==
          ((value as ArchivePair | null)?.archive_playlist_id ?? null);
      if (pairingChanged)
        reading.set("archive", (reading.get("archive") ?? 0) + 1);
      if (pairingChanged && state.pair.value)
        c.configurationChanged();
      update({
        [name]: { phase: "ready", value, error: "", retryUntil: 0 },
        ...(pairingChanged
          ? { archive: initial({ tracks: [], total: 0 }) }
          : {}),
      } as Partial<SourceState>);
    } catch (e) {
      if (reading.get(name) !== ticket) return;
      const retryUntil = retryDeadline(e, Date.now()) ?? 0;
      update({
        [name]: {
          ...state[name],
          phase: "error",
          error: message(e),
          retryUntil,
        },
        retryUntil: Math.max(state.retryUntil, retryUntil),
      } as Partial<SourceState>);
    }
  }
  async function loadPair() {
    if (pairPromise) return pairPromise;
    bootClaim();
    pairPromise = (async () => {
      await read("pair", client.pair);
      if (state.pair.phase === "ready") {
        bootRelease?.();
        bootRelease = null;
      }
    })();
    try {
      await pairPromise;
    } finally {
      pairPromise = null;
    }
  }
  function acceptStatus(value: RaidStatus | null, sourceChanged = false) {
    const previous = state.status.value?.raid_link;
    const link = value?.raid_link;
    const relinked = previous?.id !== link?.id ||
      previous?.raid_playlist_id !== link?.raid_playlist_id;
    if (sourceChanged || (relinked && state.status.value)) c.configurationChanged();
    update({
      status: { phase: "ready", value, error: "", retryUntil: 0 },
      dripInput: dripDraft?.value ?? (link ? String(link.drip_count) : ""),
    });
  }
  const loadStatus = () => read("status", client.status);
  const loadPending = () => read("pending", client.pending);
  const loadArchive = () =>
    state.pair.value ? read("archive", client.archive) : Promise.resolve();
  const loadOwned = (refresh = false) =>
    read("owned", () => client.owned(refresh));
  c.subscribe(() => {
    if (!active()) {
      accessEpoch++;
      confirmedPending = null;
      cancelSelectionReview();
      if (state.pendingSelection) update({ pendingSelection: null });
    } else if (openReview && (!c.permission("draft").allowed || !c.permission("collect").allowed)) {
      cancelSelectionReview();
    }
    if (
      booted &&
      c.getSnapshot().phase === "ready" &&
      state.pair.phase === "idle"
    )
      queueMicrotask(() => {
        if (state.pair.phase === "idle") void loadPair();
      });
  });
  function initialize({ inboxHandoff = false } = {}) {
    if (initialization && !inboxHandoff) return initialization;
    const ticket = ++initializationTicket;
    initialization = bootstrap(inboxHandoff, ticket).finally(() => {
      if (ticket === initializationTicket) initialization = null;
    });
    return initialization;
  }
  async function bootstrap(inboxHandoff: boolean, ticket: number) {
    if (!booted) {
      booted = true;
      bootClaim();
    }
    if (inboxHandoff) {
      cancelSelectionReview();
      // Even during a retry delay an older read must not restore cached rows.
      reading.set("pending", (reading.get("pending") ?? 0) + 1);
      update({
        pendingSelection: null,
        pending: cooling()
          ? {
              phase: "error",
              value: [],
              error: "Wait before refreshing pending tracks.",
              retryUntil: state.retryUntil,
            }
          : initial([]),
      });
    }
    const cleanReturn = c.accessConfirmed() && !c.hasRetainedWork();
    if (cleanReturn) bootClaim();
    await c.load({ recheckAccess: inboxHandoff || cleanReturn });
    if (ticket !== initializationTicket || !active()) return;
    await Promise.all([loadPair(), loadStatus(), loadPending()]);
  }
  const heldPending = () =>
    new Set(
      state.actions
        .filter((a) => a.kind === "pending_dismiss" && a.phase !== "refused")
        .flatMap((a) => {
          if (a.result) {
            try {
              const confirmed = confirmedDismissal(a.result, a.requestedIds);
              if (confirmed !== null) return confirmed;
            } catch {
              return a.requestedIds;
            }
          }
          return a.phase === "complete" ? [] : a.requestedIds;
        }),
    );
  const visiblePending = () => {
    const held = heldPending();
    state.stagedPending.forEach((x) => held.add(x.id));
    state.retained
      .filter((x) => x.task.kind === "raid_promotion")
      .forEach((x) => {
        if (x.task.kind === "raid_promotion")
          x.task.body.track_ids.forEach((id) => held.add(id));
      });
    return state.pending.value.filter((x) => !held.has(x.id));
  };
  const visibleArchive = () => {
    const held = new Set(state.stagedRestore.map((x) => x.uri));
    state.retained
      .filter(
        (x) =>
          (x.task.kind === "archive_restore" ||
            x.task.kind === "archive_append") &&
          x.phase !== "complete",
      )
      .forEach((x) => {
        if (x.task.kind !== "raid_promotion")
          x.task.body.track_uris.forEach((id) => held.add(id));
      });
    return state.archive.value.tracks.filter((x) => !held.has(x.uri));
  };
  function snapshot(view = state): Staging {
    const staging: SourceStagingSnapshot[] = [];
    if (view.stagedPending.length)
      staging.push({
        kind: "raid_promotion",
        source_playlist_id: view.pendingSource?.id ?? null,
        pending_rows: view.stagedPending,
      });
    if (view.stagedRestore.length)
      staging.push({
        kind: "archive_restore",
        source_playlist_id: view.archiveSource!.id,
        track_uris: view.stagedRestore.map((x) => x.uri),
      });
    if (view.archiveQueue.length)
      staging.push({
        kind: "archive_append",
        source_playlist_id: view.archiveSource!.id,
        track_uris: [...view.archiveQueue],
        baseline_track_uris: [],
      });
    return freeze(staging);
  }
  let openReview: SelectionReview | null = null;
  let confirming: SelectionReview | null = null;
  function cancelSelectionReview(review?: SelectionReview) {
    if (review && openReview !== review) return;
    openReview = null;
    confirming = null;
  }
  function canEditInbox() {
    return !c.isPublishingInbox() && c.permission("draft").allowed &&
      c.permission("collect").allowed && !c.getSnapshot().reviewing &&
      !c.hasUnresolvedReceipt() && !c.hasRetainedSourceWork() &&
      !state.busy && !state.configurationUnknown &&
      state.pair.phase === "ready" && state.pending.phase === "ready" &&
      state.status.phase === "ready";
  }
  function acceptPending(value: PendingTrack[]) {
    const staged = state.stagedPending;
    const prior = new Map((confirmedPending ?? staged).map((row) => [row.id, row.track_uri]));
    const current = new Map(value.map((row) => [row.id, row.track_uri]));
    const changed = c.inboxReleaseChanged(current) ||
      staged.some(({ id }) => prior.get(id) !== current.get(id));
    confirmedPending = value;
    const lost = mismatches(value, state.pendingSelection ?? []);
    // Compare confirmed identities. Loading and failed reads clear the visible warning only.
    if (changed) c.configurationChanged();
    update({
      pending: { phase: "ready", value, error: "", retryUntil: 0 },
      ...(lost.length && {
        pendingSelection: state.pendingSelection!.filter((row) => !lost.includes(row.id)),
        error: `Pending finds changed: #${lost.join(", #")}. Review the remaining checks again.`,
      }),
    });
  }
  function confirmPendingEvidence(value: PendingTrack[], staged: readonly PendingIdentity[]) {
    const returned = confirmedPending && mismatches(confirmedPending, staged).length;
    const released = c.inboxReleaseChanged(new Map(value.map((row) => [row.id, row.track_uri])));
    if (returned || released) {
      acceptPending(value);
      throw Error(returned
        ? "Previously missing finds returned. Review the draft again."
        : "Released Inbox finds changed. Review the draft again.");
    }
    confirmedPending = value;
  }
  function setSelection(pendingSelection: readonly PendingIdentity[] | null) {
    if (c.isPublishingInbox()) return;
    cancelSelectionReview();
    update({ pendingSelection, error: "", message: "" });
  }
  function togglePending(id: number) {
    const selection = state.pendingSelection;
    const rows = visiblePending();
    if (!selection || !canEditInbox() || !rows.some((row) => row.id === id)) return;
    const ids = new Set(selection.map((entry) => entry.id));
    if (!ids.delete(id)) ids.add(id);
    setSelection(rows.filter((row) => ids.has(row.id)).map(({ id, track_uri }) => ({ id, track_uri })));
  }
  function reviewSelection() {
    cancelSelectionReview();
    if (!canEditInbox() || !state.pendingSelection?.length || cooling()) {
      update({ error: "Wait for the Inbox and draft to be ready before reviewing." });
      return null;
    }
    const rows = matchPendingRows(visiblePending(), state.pendingSelection);
    if (!rows || rows.length !== state.pendingSelection.length ||
        new Set(rows.map((row) => row.track_uri)).size !== rows.length) {
      update({ error: "Choose distinct, currently pending finds and review again." });
      return null;
    }
    if (state.error) update({ error: "" });
    const draft = c.getSnapshot();
    const present = new Set(draft.working.map((row) => row.uri));
    const review = freeze({
      rows,
      additions: rows.filter((row) => !present.has(row.track_uri)),
      destination: { id: c.playlistId, name: draft.context!.playlist.name.trim() || c.playlistId },
      collection: collection(state),
      linkId: state.status.value?.raid_link?.id ?? null,
      selectionRevision: state.selectionRevision,
      revision: draft.revision,
      lockRevision: draft.lockRevision,
      configRevision: draft.configRevision,
      sourceRevision: draft.sourceRevision,
    });
    openReview = review;
    return review;
  }
  function currentSelection(review: SelectionReview) {
    const draft = c.getSnapshot();
    return openReview === review && canEditInbox() && !cooling() &&
      state.selectionRevision === review.selectionRevision &&
      reviewMatches(draft, review) &&
      (state.status.value?.raid_link?.id ?? null) === review.linkId &&
      (collection(state)?.id ?? null) === (review.collection?.id ?? null) &&
      !!matchPendingRows(visiblePending(), review.rows);
  }
  type SourceLinks = { collectionId: string | null; archiveId: string };
  type RestoreRow = Pick<WorkshopTrack, "uri">;
  function interactingSources(
    collectionId: string | null | undefined,
    archiveId: string | null | undefined,
    finds: readonly PendingIdentity[],
    restores: readonly RestoreRow[],
  ): SourceLinks | null {
    if (!archiveId || !finds.length || !restores.length) return null;
    if (collectionId === archiveId) return { collectionId, archiveId };
    const restored = new Set(restores.map((row) => row.uri));
    return finds.some((row) => restored.has(row.track_uri))
      ? { collectionId: collectionId ?? null, archiveId }
      : null;
  }
  function reviewInboxRemovals(source: ObservedSource, rows: readonly PendingIdentity[]) {
    return reviewSourceRemoval(source, rows.map((row) => row.track_uri), "raid_promotion");
  }
  function reviewJointStaging(
    scope: SourceContext,
    links: SourceLinks,
    finds: readonly PendingIdentity[],
    restores: readonly RestoreRow[],
  ) {
    const { raid, archive } = scope;
    if ((raid?.id ?? null) !== links.collectionId || archive?.id !== links.archiveId)
      throw Error("The linked sources changed. Refresh Inbox and Archive and try again.");
    if (raid) {
      const shared = raid.id === archive.id;
      if (shared && (raid.snapshot_id !== archive.snapshot_id ||
          !sameOrder(raid.baseline_track_uris, archive.baseline_track_uris)))
        throw Error("The shared playlist changed. Refresh Inbox and Archive and try again.");
      if (reviewInboxRemovals(raid, finds).track_uris.length && shared)
        throw Error(sharedRestoreConflict);
    }
    reviewSourceRemoval(archive, restores.map((row) => row.uri), "archive_restore");
  }
  function captureJointSourceCheck(links: SourceLinks) {
    const before = c.getSnapshot();
    const epoch = accessEpoch;
    const selectionRevision = state.selectionRevision;
    const reads = (["pair", "status", "pending", "archive"] as const)
      .map((kind) => [kind, reading.get(kind), state[kind].phase] as const);
    // Check in the caller's continuation, with no yield before applying the edit.
    return () => {
      if (!active() || epoch !== accessEpoch || !reviewMatches(c.getSnapshot(), before) ||
          selectionRevision !== state.selectionRevision ||
          reads.some(([kind, ticket, phase]) => reading.get(kind) !== ticket || state[kind].phase !== phase) ||
          state.archive.phase === "loading" || state.status.phase !== "ready" ||
          (collection(state)?.id ?? null) !== links.collectionId || state.pair.value?.archive_playlist_id !== links.archiveId)
        throw Error("The draft or its sources changed. Refresh Inbox and Archive and try again.");
    };
  }
  async function confirmSelection(review: SelectionReview) {
    if (confirming || !review || openReview !== review) return false;
    confirming = review;
    const stale = "The draft, checks or Inbox changed. Review your selection again.";
    try {
      if (!currentSelection(review)) throw Error(stale);
      const archiveStaging = state.archiveQueue.length || state.stagedRestore.length;
      const finds = [...state.stagedPending, ...review.rows];
      const restores = state.stagedRestore;
      const links = interactingSources(review.collection?.id, state.archiveSource?.id, finds, restores);
      const checkSources = links ? captureJointSourceCheck(links) : null;
      const [pending, status, scope, pair] = await Promise.all([
        client.pending(), client.status(), client.sourceContext(true, !!links),
        archiveStaging ? client.pair() : state.pair.value,
      ]);
      if (!currentSelection(review)) throw Error(stale);
      if (pair?.id !== state.pair.value?.id ||
          pair?.archive_playlist_id !== state.pair.value?.archive_playlist_id ||
          (archiveStaging && state.archiveSource?.id !== pair?.archive_playlist_id)) {
        c.configurationChanged();
        throw Error("The Archive changed. Refresh Archive settings before staging these finds.");
      }
      const link = status.raid_link;
      if ((link?.id ?? null) !== review.linkId ||
          (link?.raid_playlist_id ?? null) !== (review.collection?.id ?? null) ||
          (scope.raid?.id ?? null) !== (review.collection?.id ?? null)) {
        acceptStatus(status, true);
        throw Error("The linked collection changed. Review the new source before staging.");
      }
      if (!matchPendingRows(pending, review.rows)) {
        acceptPending(pending);
        return false;
      }
      if (mismatches(pending, state.stagedPending).length) {
        acceptPending(pending);
        throw Error("Earlier staged finds changed. Review their Inbox links before staging more.");
      }
      confirmPendingEvidence(pending, state.stagedPending);
      if (links) {
        checkSources?.();
        reviewJointStaging(scope, links, finds, restores);
      } else if (scope.raid) reviewInboxRemovals(scope.raid, finds);
      return stageRows(review.rows);
    } catch (error) {
      if (openReview === review && active()) update(errorPatch(error));
      return false;
    } finally {
      if (confirming === review) cancelSelectionReview();
    }
  }
  function stageRows(rows: readonly PendingTrack[]) {
    if (state.stagedPending.length &&
        (state.pendingSource?.id ?? null) !== (collection(state)?.id ?? null)) {
      update({ error: "The collection changed. Review the new collection before staging more tracks." });
      return false;
    }
    const edit = inboxEdit(state, c.getSnapshot(), { rows });
    return !!edit && c.commitInbox(coordinator, edit);
  }
  async function stagePending(ids: readonly number[]) {
    if (!canEditInbox() || state.pendingSelection) return false;
    const requested = new Set(ids);
    const ready = visiblePending().filter((row) => requested.has(row.id));
    if (!ready.length || ready.length !== requested.size) {
      update({ error: "One of these rows is held by another action or no longer pending." });
      return false;
    }
    const finds = [...state.stagedPending, ...ready];
    const restores = state.stagedRestore;
    const links = interactingSources(collection(state)?.id, state.archiveSource?.id, finds, restores);
    if (links) {
      try {
        const check = captureJointSourceCheck(links);
        const scope = await client.sourceContext(true, true);
        check();
        if (!canEditInbox() || state.pendingSelection || !matchPendingRows(visiblePending(), ready))
          throw Error("The Inbox changed. Review the current finds and try again.");
        reviewJointStaging(scope, links, finds, restores);
      } catch (error) {
        if (active()) update(errorPatch(error));
        return false;
      }
    }
    return stageRows(ready);
  }
  function releasePending(id: number) {
    if (!canEditInbox()) return false;
    const edit = inboxEdit(state, c.getSnapshot(), { release: id });
    return !!edit && c.commitInbox(coordinator, edit);
  }
  function prepareInbox(edit: InboxEdit, undo: boolean): PreparedInbox | null {
    const expected = undo ? edit.next : edit.previous;
    const target = undo ? edit.previous : edit.next;
    if (!canEditInbox() ||
        (state.status.value?.raid_link?.id ?? null) !== edit.linkId ||
        (collection(state)?.id ?? null) !== edit.collectionId ||
        (state.pair.value?.archive_playlist_id ?? null) !== edit.archiveId ||
        JSON.stringify(projection(state)) !== JSON.stringify(expected)) return null;
    const held = heldPending();
    if (edit.kind === "Inbox group") {
      const added = edit.next.stagedPending.slice(edit.previous.stagedPending.length);
      if (!matchPendingRows(state.pending.value, added) || added.some((row) => held.has(row.id))) return null;
    } else {
      const current = (confirmedPending ?? state.pending.value).find((row) => row.id === edit.findId);
      if (held.has(edit.findId) || (current?.track_uri ?? null) !== edit.observedUri) return null;
    }
    return prepareStage(target);
  }
  function prepareStage(target: Partial<SourceState>): PreparedInbox {
    const next = candidate({ ...target, error: "", message: "" });
    return {
      staging: snapshot(next),
      install: () => { state = next; },
      notify: () => notifyInboxListeners(listeners),
    };
  }
  type Restaging = Pick<SourceState, "stagedPending" | "stagedRestore">;
  function checkRestaging(from: Restaging, to: Restaging) {
    const current = new Map(from.stagedPending.map((find) => [find.id, find]));
    const restoring = to.stagedPending.filter((find) => {
      const match = current.get(find.id);
      return !match || match.track_uri !== find.track_uri ||
        match.draft_occurrence_key !== find.draft_occurrence_key;
    });
    const missing = confirmedPending ? mismatches(confirmedPending, restoring) : [];
    if (missing.length)
      return { refused: `Inbox ${missing.length === 1 ? "find" : "finds"} #${missing.join(", #")} ${missing.length === 1 ? "is" : "are"} missing or changed. Refresh the Inbox before trying again.` };
    const held = heldPending();
    if (restoring.some((find) => held.has(find.id)))
      return { refused: "An Inbox action holds one of its finds." };
    const kept = new Set(from.stagedRestore.map((track) => track.uri));
    const restaged = to.stagedRestore.filter(({ uri }) => !kept.has(uri));
    if (restaged.length && state.archive.phase !== "ready")
      return { refused: "The Archive isn’t loaded. Refresh it before trying again." };
    const archived = state.archive.value.tracks;
    if (restaged.some(({ uri }) => archived.filter((track) => track.uri === uri).length !== 1))
      return { refused: "The Archive changed. Review its songs before trying again." };
  }
  /** Follow one draft edit through every kind of staging it can change. */
  function beginStep() {
    const capture = () => {
      const { stagedPending, pendingSource, stagedRestore, archiveQueue, archiveSource } = state;
      return { stagedPending, pendingSource, stagedRestore, archiveQueue, archiveSource };
    };
    const same = (a: ReturnType<typeof capture>, b: ReturnType<typeof capture>) =>
      JSON.stringify(a) === JSON.stringify(b);
    const previous = capture();
    return (): SourceStep | null => {
      const next = capture();
      if (same(previous, next)) return null;
      return {
        prepare(undo) {
          const from = undo ? next : previous, to = undo ? previous : next;
          // Loading a review counts as busy too, so this doesn't claim that anything is changing.
          if (state.busy)
            return { refused: "Another action for this playlist is still in progress. Try again when it is done." };
          if (state.configurationUnknown)
            return { refused: "A change to this playlist’s setup isn’t confirmed yet. Read the current settings before trying again." };
          if (!same(capture(), from))
            return { refused: "The staged Inbox or Archive songs changed since then." };
          return checkRestaging(from, to) ?? prepareStage(to);
        },
      };
    };
  }
  function canStageArchive() {
    return !c.isPublishingInbox() && c.permission("draft").allowed &&
      state.pair.phase === "ready" && state.archive.phase === "ready" &&
      !state.busy && !state.configurationUnknown && !cooling();
  }
  async function stageArchive(all = false, trackUri?: string) {
    const pair = state.pair.value;
    if (!pair || !canStageArchive())
      return false;
    const ready = visibleArchive().filter((x) => all || x.uri === trackUri);
    if (!ready.length) return false;
    const selected = new Set(ready.map((track) => track.uri));
    if (
      state.archive.value.tracks.filter((track) => selected.has(track.uri)).length !== selected.size
    ) {
      update({
        error: all
          ? "This archive has duplicate tracks. Add the songs that have one copy individually."
          : "This track has multiple copies in the archive. Workshop can only restore tracks with one copy.",
      });
      return false;
    }
    if (
      (state.stagedRestore.length || state.archiveQueue.length) &&
      state.archiveSource?.id !== pair.archive_playlist_id
    ) {
      update({
        error:
          "The archive changed. Review the new archive before staging more tracks.",
      });
      return false;
    }
    const finds = state.stagedPending;
    const restores = [...state.stagedRestore, ...ready];
    const links = interactingSources(state.pendingSource?.id, pair.archive_playlist_id, finds, restores);
    if (links) {
      try {
        const check = captureJointSourceCheck(links);
        const scope = await client.sourceContext(true, true);
        check();
        if (!canStageArchive()) throw Error("The Archive changed. Review its songs and try again.");
        reviewJointStaging(scope, links, finds, restores);
      } catch (error) {
        if (active()) update(errorPatch(error));
        return false;
      }
    }
    const present = new Set(c.getSnapshot().working.map((x) => x.uri));
    if (!all && present.has(ready[0]!.uri)) {
      update({ message: "Track already in playlist.", error: "" });
      return false;
    }
    return c.appendTracks(ready, { mode: "append-missing", origin: "archive" }, () =>
      stageUpdate({
        stagedRestore: restores,
        archiveSource: state.archiveSource ?? {
          id: pair.archive_playlist_id,
          name: pair.archive_playlist_name ?? pair.archive_playlist_id,
        },
        message: "Archive tracks staged for restore after saving.",
        error: "",
      }),
    );
  }
  function discard() {
    if (c.isPublishingInbox()) return;
    cancelSelectionReview();
    const staged = !!(state.pendingSelection || state.stagedPending.length ||
      state.stagedRestore.length || state.archiveQueue.length);
    stageUpdate({
      pendingSelection: null,
      stagedPending: [],
      stagedRestore: [],
      archiveQueue: [],
      pendingSource: null,
      archiveSource: null,
      message: staged
        ? "Uncommitted source staging returned. Saved or uncertain work is retained."
        : "",
    });
  }
  function removalGuard(checking: () => void) {
    const before = c.getSnapshot();
    const pair = state.pair.value;
    const inboxPhase = state.pending.phase;
    const inboxTicket = reading.get("pending");
    const inboxEvidence = confirmedPending;
    const ticket = reading.get("pair") ?? 0;
    const { stagedRestore, archiveQueue, archiveSource } = state;
    const assertCurrent = (expectedTicket: number) => {
      const current = c.getSnapshot();
      if (
        state.pair.phase !== "ready" || state.configurationUnknown ||
        state.busy || cooling()
      ) throw Error("Check the Archive settings before removing this song.");
      if (
        !c.permission("draft").allowed || reading.get("pair") !== expectedTicket ||
        current.revision !== before.revision || current.configRevision !== before.configRevision ||
        current.lockRevision !== before.lockRevision || current.sourceRevision !== before.sourceRevision ||
        current.working !== before.working
      ) throw Error("The draft or its sources changed. Review the song and try again.");
    };
    assertCurrent(ticket);
    if ((stagedRestore.length || archiveQueue.length) &&
        (!pair || archiveSource?.id !== pair.archive_playlist_id))
      throw Error("The linked Archive changed. Review the existing Archive staging before removing this song.");

    async function recheck(changesFinds: boolean) {
      checking();
      // Recheck even an absent link. Another tab may have linked or replaced the Archive.
      await loadPair();
      const fresh = state.pair.value;
      const relinked = pair?.id !== fresh?.id || pair?.archive_playlist_id !== fresh?.archive_playlist_id;
      if (
        relinked ||
        pair?.archive_playlist_name !== fresh?.archive_playlist_name ||
        pair?.auto_archive_on_remove !== fresh?.auto_archive_on_remove
      ) {
        // A changed playlist ID can already have invalidated the review during read().
        if (c.getSnapshot().configRevision === before.configRevision)
          c.configurationChanged(relinked ? "sources" : "settings");
        throw Error("The linked Archive or its settings changed. Review the song again.");
      }
      assertCurrent(ticket + 1);
      if (changesFinds && (state.pending.phase !== inboxPhase ||
          reading.get("pending") !== inboxTicket || confirmedPending !== inboxEvidence))
        throw Error("The Inbox changed while you reviewed the removal. Review the song again.");
    }
    return { pair, ticket, inboxPhase, inboxEvidence, assertCurrent, recheck };
  }
  async function requestGroupRemoval(
    keys: ReadonlySet<string>,
    ask: GroupRemovalPrompt,
    checking: () => void,
    apply: (stage: PreparedInbox, archiveCount: number) => boolean,
  ) {
    const guard = removalGuard(checking);
    const plan = groupRemoval(c.getSnapshot(), state, keys);
    const checkUndo = () => {
      const refusal = checkRestaging(plan.stage(false), state);
      if (refusal) throw Error(refusal.refused + " Resolve that staging separately before removing the group.");
    };
    checkUndo();
    const answer = await ask(freeze(plan.choice));
    if (answer === null) return false;
    const count = plan.choice.archiveKeys.length;
    if (answer === "archive" ? !count : answer !== "remove" || (count && plan.choice.automatic))
      throw Error("Review the Archive choice again.");
    guard.assertCurrent(guard.ticket);
    await guard.recheck(plan.choice.released.length > 0 || plan.choice.noLongerAdded.length > 0);
    checkUndo();
    return apply(prepareStage(plan.stage(answer === "archive")), answer === "archive" ? count : 0);
  }
  async function requestRemoval(
    key: string,
    ask: RemovalPrompt,
    checking: () => void,
    apply: (archive: boolean) => boolean,
  ): Promise<boolean> {
    const before = c.getSnapshot();
    const row = before.working.find((occurrence) => occurrence.key === key);
    if (!row) throw Error("This song is no longer in the draft. Review the draft again.");
    const { pair, ticket, inboxPhase, inboxEvidence, assertCurrent, recheck } = removalGuard(checking);
    const { stagedPending, stagedRestore, archiveQueue } = state;
    const copies = before.working.filter((copy) => copy.uri === row.uri);
    const baseline = before.baseline.filter((copy) => copy.uri === row.uri);
    const savedKeys = new Set(baseline.map((copy) => copy.key));
    const restore = stagedRestore.some((track) => track.uri === row.uri);
    const finds = stagedPending.filter((track) => track.track_uri === row.uri);
    const pending = finds.length;
    checkRemovalSource(copies, savedKeys, finds, restore);

    let archive = false;
    let releasesFinds = false;
    if (pair) {
      const saved = savedKeys.has(key);
      const remaining = copies.length - 1;
      const eligible = saved && !restore &&
        removeArchiveCopy(archiveQueue, row.uri, remaining, baseline.length).length >
          archiveQueue.length;
      let detail = "";
      if (restore) detail = "Removing this song cancels its staged restore.";
      else if (pending) {
        const next = pendingAfterRemoval(state, row.uri, key, remaining);
        const remainingIds = new Set(next.map((find) => find.id));
        const released = finds.filter((find) => !remainingIds.has(find.id));
        releasesFinds = released.length > 0;
        if (releasesFinds) {
          const missing = inboxEvidence ? mismatches(inboxEvidence, released) : [];
          const present = inboxPhase === "ready" && inboxEvidence ? released.length - missing.length : 0;
          const unconfirmed = released.length - present - missing.length;
          detail = [
            present === 1 ? "One find was pending at the last Inbox check. Removing this song releases its staging."
              : present > 1 ? `${present} finds were pending at the last Inbox check. Removing this song releases their staging.` : "",
            missing.length ? "Staged links for finds that were missing or changed when last checked will be removed." : "",
            unconfirmed ? "Staged links will be removed for finds whose current Inbox status is unconfirmed." : "",
          ].filter(Boolean).join(" ");
        } else if (finds.some((find) => find.draft_occurrence_key === key))
          detail = "The Inbox finds stay staged because another copy remains. This copy will no longer count as an Inbox addition.";
        else
          detail = "Another copy remains, so Inbox staging stays unchanged.";
      } else if (!saved) detail = "This copy was added in the draft.";
      else if (!eligible) detail = "The draft still has at least as many copies as the saved playlist.";
      const answer = await ask({
        archiveName: pair.archive_playlist_name?.trim() || pair.archive_playlist_id,
        automatic: pair.auto_archive_on_remove,
        eligible,
        detail,
      });
      if (answer === null) return false;
      archive = answer === "archive";
      if (archive ? !eligible : answer !== "remove" || (eligible && pair.auto_archive_on_remove))
        throw Error("That Archive choice is no longer available. Review the song again.");
      assertCurrent(ticket);
    }

    await recheck(releasesFinds);
    return apply(archive);
  }
  function manualDraftMutation(event: ManualDraftMutation) {
    if (c.isPublishingInbox()) return;
    if (event.kind === "remove") {
      const u = event.occurrence.uri,
        restoration = state.stagedRestore.findIndex((x) => x.uri === u);
      let queue = [...state.archiveQueue],
        restored = [...state.stagedRestore],
        source = state.archiveSource;
      if (restoration >= 0) restored.splice(restoration, 1);
      else if (event.archive && state.pair.value) {
        queue = removeArchiveCopy(
          queue,
          u,
          event.afterCount,
          event.baselineCount,
        );
        if (queue.length)
          source ??= {
            id: state.pair.value.archive_playlist_id,
            name:
              state.pair.value.archive_playlist_name ??
              state.pair.value.archive_playlist_id,
          };
      }
      const stagedPending = pendingAfterRemoval(state, u, event.occurrence.key, event.afterCount);
      stageUpdate({
        stagedRestore: restored,
        archiveQueue: queue,
        archiveSource: queue.length || restored.length ? source : null,
        stagedPending,
        pendingSource: stagedPending.length ? state.pendingSource : null,
      });
    } else {
      let queue = [...state.archiveQueue];
      for (const u of new Set(event.occurrences.map((x) => x.uri)))
        queue = cancelArchiveCopies(
          queue,
          u,
          event.afterCounts[u] ?? 0,
          event.baselineCounts[u] ?? 0,
        );
      if (queue.length !== state.archiveQueue.length)
        stageUpdate({
          archiveQueue: queue,
          archiveSource:
            queue.length || state.stagedRestore.length
              ? state.archiveSource
              : null,
        });
    }
  }
  async function prepareReview(input: SourcePrepareInput) {
    if (state.busy || state.configurationUnknown)
      throw Error(
        "Confirm pending source settings before reviewing this save.",
      );
    const raid = input.staging.find((entry) => entry.kind === "raid_promotion");
    if (raid?.pending_rows.length) {
      // Staged IDs are deliberately hidden from visiblePending. Re-read the
      // raw ledger for this unsent review only, never for an uncertain retry.
      const before = c.getSnapshot();
      const byKey = new Map(before.working.map((row) => [row.key, row.uri]));
      if (raid.pending_rows.some((row) => row.draft_occurrence_key &&
          byKey.get(row.draft_occurrence_key) !== row.track_uri))
        throw Error("A staged copy is missing from the draft. Review the Inbox links before saving.");
      const epoch = accessEpoch;
      const ticket = reading.get("pending");
      const pending = await client.pending();
      const draft = c.getSnapshot();
      if (!c.permission("review").allowed || !c.permission("collect").allowed ||
          state.busy || state.configurationUnknown || state.status.phase !== "ready" ||
          epoch !== accessEpoch || ticket !== reading.get("pending") || state.pending.phase === "loading" ||
          !reviewMatches(draft, before) ||
          (collection(state)?.id ?? null) !== raid.source_playlist_id)
        throw Error("The draft or Inbox changed. Review it again.");
      const missing = mismatches(pending, raid.pending_rows);
      if (missing.length) {
        acceptPending(pending);
        throw Error(`Pending finds changed: #${missing.join(", #")}. Open Inbox to review their links.`);
      }
      confirmPendingEvidence(pending, raid.pending_rows);
    }
    return prepareTasks(input.staging, input.desired, input.sourceContext, key);
  }
  const actionFor = (id: string) => state.actions.find((x) => x.id === id);
  const patchAction = (id: string, patch: Partial<QueuedAction>) => {
    update({
      actions: state.actions.map((x) => (x.id === id ? { ...x, ...patch } : x)),
    });
    stagingListeners.forEach((fn) => fn());
  };
  const patchTask = (id: string, patch: Partial<RetainedTask>) => {
    update({
      retained: state.retained.map((x) =>
        x.task.id === id ? { ...x, ...patch } : x,
      ),
    });
    stagingListeners.forEach((fn) => fn());
  };
  function actionResources(
    source: string | null,
    targetAccess: "read" | "write" = "write",
  ) {
    const values = [
      { resource: `playlist:${c.playlistId}`, access: targetAccess },
    ];
    if (source && source !== c.playlistId)
      values.push({ resource: `playlist:${source}`, access: "write" });
    return values;
  }
  const newAction = (values: Parameters<typeof createSourceAction>[1]) =>
    createSourceAction(key, values);
  function retain(action: QueuedAction) {
    if (!actionFor(action.id)) update({ actions: [...state.actions, action] });
    stagingListeners.forEach((fn) => fn());
    return action;
  }
  async function submit(id: string, retry = false) {
    const action = actionFor(id);
    const linked = state.retained.some((item) => item.task.id === id);
    if (
      !action ||
      (linked && (retry || action.phase !== "ready" ||
        admissions.getSnapshot().get(action.key)?.status !== "reserved")) ||
      !active() ||
      Date.now() < action.retryUntil ||
      cooling() ||
      !["ready", "unknown"].includes(action.phase)
    )
      return false;
    patchAction(id, { phase: "submitting", error: "" });
    try {
      const reply = retry
        ? await admissions.retry(action.key, c.actor)
        : admissions.getSnapshot().get(action.key)?.status === "reserved"
          ? await admissions.submitContinuation(action.key, c.actor)
          : await admissions.submit(
              {
                key: action.key,
                feature: "workshop",
                label: action.label,
                resources: action.resources,
                path: action.path,
                body: { encoding: "json", value: action.body },
                expected: { kind: action.kind, target: c.playlistId },
              },
              c.actor,
            );
      assertActor();
      if (reply.status !== "accepted")
        throw new ProtocolError(
          "This change did not identify an accepted operation.",
        );
      patchAction(id, {
        phase: "accepted",
        operationId: reply.operation.id,
        operation: reply.operation,
        blockingOperationId: null,
      });
      operations.accept(reply.operation);
      reconcile();
      return true;
    } catch (e) {
      const a = admissions.getSnapshot().get(action.key);
      const original = a?.relation === "original" ? a.operationId : null;
      patchAction(id, {
        phase:
          a?.status === "unknown"
            ? "unknown"
            : a?.status === "refused"
              ? "refused"
              : original
                ? "accepted"
                : "failed",
        operationId: original ?? null,
        blockingOperationId: a?.relation === "blocking" ? a.operationId : null,
        error: message(e),
        ...(e instanceof ApiRequestError
          ? { result: JSON.parse(JSON.stringify(e.error)) as JsonRecord }
          : {}),
        retryUntil: a?.retryUntil ?? retryDeadline(e, Date.now()) ?? 0,
      });
      update({
        retryUntil: Math.max(
          state.retryUntil,
          a?.retryUntil ?? 0,
          retryDeadline(e, Date.now()) ?? 0,
        ),
      });
      return false;
    }
  }
  const seenOperations = new Map<number, Operation>();
  const liveTargetBases = new Map<
    string,
    { revision: number; configRevision: number; sourceRevision: number; lockRevision: number;
      returnOrder?: string[] }
  >();
  const refreshedLiveTargets = new Set<number>();
  async function refreshLiveTarget(action: QueuedAction) {
    const original = liveTargetBases.get(action.id),
      op = action.operation,
      admission = admissions.getSnapshot().get(action.key);
    if (
      !original || !op || refreshedLiveTargets.has(op.id) || action.phase !== "complete" ||
      op.state !== "succeeded" || op.result?.success !== true || !op.targets.includes(c.playlistId) ||
      admission?.relation !== "original" || admission.operationId !== op.id
    ) return;
    let expected = original.returnOrder;
    if (!expected) {
      if (!record(op.result.operation) || op.result.operation.aggregate_status !== "complete") return;
      const facts = records(op.result.operation.resources),
        target = facts.findLast((resource) => resource.resource === c.playlistId);
      if (
        !target || !["complete", "not_required"].includes(String(target.status)) ||
        target.verification !== "ordered" || !Array.isArray(target.current_track_uris) ||
        !target.current_track_uris.every((uri) => typeof uri === "string") ||
        !Array.isArray(target.desired_track_uris) ||
        JSON.stringify(target.current_track_uris) !== JSON.stringify(target.desired_track_uris)
      ) return;
      expected = target.current_track_uris;
    }
    refreshedLiveTargets.add(op.id);
    const unchanged = () => {
      const current = c.getSnapshot();
      return active() && !c.hasDraft() && current.revision === original.revision &&
        current.configRevision === original.configRevision && current.sourceRevision === original.sourceRevision &&
        current.lockRevision === original.lockRevision;
    };
    if (!unchanged()) return;
    if (!(await c.checkCurrent())) {
      update({
        error: "The live action completed, but its current target could not be read. Use Compare draft with Spotify before editing.",
      });
      return;
    }
    const observation = c.getSnapshot().observation;
    if (!unchanged() || !observation) return;
    if (JSON.stringify(observation.track_uris) !== JSON.stringify(expected)) {
      update({
        error: "The live action completed, but Spotify has changed again. Compare its current order before editing.",
      });
      return;
    }
    c.adoptCurrent(observation.id);
  }
  function reconcile() {
    let changed = false;
    const changedActions = new Set<string>();
    const actions = state.actions.map((a) => {
      if (!a.operationId) return a;
      const observed = operations.getSnapshot().get(a.operationId);
      if (
        !observed?.operation ||
        seenOperations.get(a.operationId) === observed.operation
      )
        return a;
      seenOperations.set(a.operationId, observed.operation);
      changed = true;
      changedActions.add(a.id);
      const op = observed.operation;
      if (op.kind !== a.kind || !op.targets.includes(c.playlistId))
        return {
          ...a,
          phase: "failed" as const,
          error: "The operation identity does not match this request.",
        };
      let receiptError = "";
      if (
        terminalOperationStates.has(op.state) &&
        op.state === "succeeded" &&
        op.result?.success === true
      ) {
        const review = a.archiveReturn;
        if (review && (
          op.targets.length !== 2 || !op.targets.includes(review.archiveId) ||
          op.result.playlist_id !== c.playlistId || op.result.archive_playlist_id !== review.archiveId ||
          op.result.status !== "complete" || op.result.unarchived_count !== review.tracksAdded ||
          op.result.tracks_added !== review.tracksAdded || op.result.removed_count !== review.removed ||
          op.result.tracks_total !== review.totalAfter
        )) receiptError = "The return receipt does not confirm both playlists. Check Activity before retrying.";
        if (a.kind === "pending_dismiss") {
          try {
            if (confirmedDismissal(op.result, a.requestedIds) === null)
              receiptError = "The required inbox receipt remains unconfirmed.";
          } catch (error) {
            receiptError = message(error);
          }
        }
        const task = state.retained.find((x) => x.task.id === a.id)?.task;
        if (
          task &&
          !["complete", "not_required"].includes(
            sourceResult(task, op.result).status,
          )
        )
          receiptError =
            "The source result could not be verified for its original resource.";
      }
      return {
        ...a,
        operation: op,
        phase: terminalOperationStates.has(op.state)
          ? op.state === "succeeded" &&
            op.result?.success === true &&
            !receiptError
            ? ("complete" as const)
            : ("failed" as const)
          : ("accepted" as const),
        result: op.result,
        error:
          receiptError ||
          (typeof op.result?.message === "string" && op.result?.success !== true
            ? op.result.message
            : ""),
      };
    });
    if (changed) {
      update({ actions });
      for (const a of actions) {
        if (changedActions.has(a.id) && a.phase === "complete") {
          queueMicrotask(() => {
            void refreshLiveTarget(a);
          });
          if (a.kind === "unarchive")
            queueMicrotask(() => {
              void loadArchive();
            });
          else if (a.kind === "pair_create")
            queueMicrotask(() => {
              void loadPair();
            });
          else if (a.kind === "raid_link_create")
            queueMicrotask(() => {
              void loadStatus();
            });
        }
      }
    }
    let taskChanged = false;
    const retained = state.retained.map((t) => {
      const a = actionFor(t.task.id);
      if (!a || a.phase === "ready" || !changedActions.has(a.id)) return t;
      taskChanged = true;
      return {
        ...t,
        phase: a.phase,
        result: a.operation?.result
          ? sourceResult(t.task, stepFacts(a.operation, t.task.source?.id ?? null))
          : t.result,
      };
    });
    if (taskChanged) {
      const archiveConfirmed = retained.some(
        (x) =>
          changedActions.has(x.task.id) &&
          x.phase === "complete" &&
          x.task.kind !== "raid_promotion" &&
          x.task.source?.id === state.pair.value?.archive_playlist_id,
      );
      update({
        retained,
        ...(archiveConfirmed
          ? { archive: initial({ tracks: [], total: 0 }) }
          : {}),
      });
      if (archiveConfirmed)
        queueMicrotask(() => {
          void loadArchive();
        });
    }
    if (taskChanged) releaseDependents();
    if (changed || taskChanged) stagingListeners.forEach((fn) => fn());
  }
  const actionClaims = new Map<string, () => void>();
  const liveKinds = new Set([
    "unarchive",
    "raid_now",
    "drip_now",
    "raid_and_drip",
    "schedule_run",
  ]);
  const actionHeld = (a: QueuedAction) => {
    const admission = admissions.getSnapshot().get(a.key);
    return admission
      ? !["settled", "refused"].includes(admission.status) &&
          !admission.acknowledgedOrphan
      : ["ready", "submitting", "unknown", "accepted"].includes(a.phase);
  };
  syncActionClaims = () => {
    const desired = new Map<string, { resource: string; reason: string }>();
    for (const a of state.actions.filter(
      (a) => liveKinds.has(a.kind) && actionHeld(a),
    )) {
      const name = `source-action:${a.key}`;
      if (
        a.resources.some(
          (r) =>
            r.resource === `playlist:${c.playlistId}` && r.access === "write",
        )
      )
        desired.set(`${name}:tracks`, {
          resource: `tracks:${c.playlistId}`,
          reason:
            "The retained live action may change target tracks. Inspect its original operation before editing.",
        });
      if (a.declaredSteps.includes("raid"))
        desired.set(`${name}:inbox`, {
          resource: `inbox:${c.playlistId}`,
          reason:
            "A retained live action is using the inbox and source configuration.",
        });
      const schedule = /\/schedules\/(\d+)\/run$/.exec(a.path)?.[1];
      if (schedule)
        desired.set(`${name}:routine`, {
          resource: `routine:${schedule}`,
          reason: "This exact routine has a retained live operation.",
        });
    }
    for (const [name, release] of actionClaims)
      if (!desired.has(name)) {
        actionClaims.delete(name);
        release();
      }
    for (const [name, value] of desired)
      if (!actionClaims.has(name))
        actionClaims.set(
          name,
          c.claim({
            owner: name,
            resource: value.resource,
            access: "write",
            reason: value.reason,
          }),
        );
  };
  admissions.subscribe(() => syncActionClaims());
  operations.subscribe(reconcile);
  function sourceConfigurationAllowed() {
    if (
      state.actions.some(
        (a) => actionHeld(a) && a.declaredSteps.includes("raid"),
      )
    ) {
      update({
        error:
          "A retained Collect is using these source settings. Pause or inspect its original operation before changing shared configuration.",
      });
      return false;
    }
    return true;
  }
  function associationAllowed(source: string | null) {
    if (
      source &&
      state.actions.some(
        (a) =>
          actionHeld(a) &&
          a.resources.some((r) => r.resource === `playlist:${source}`),
      )
    ) {
      update({
        error:
          "A retained operation still uses this exact source association. Inspect its original receipt before changing the link.",
      });
      return false;
    }
    return true;
  }
  async function wait(id: string) {
    const a = actionFor(id);
    if (!a?.operationId) return false;
    const opId = a.operationId;
    const done = () => {
      const observed = operations.getSnapshot().get(opId);
      return observed?.observation === "unavailable"
        ? false
        : observed?.operation &&
            terminalOperationStates.has(observed.operation.state)
          ? actionFor(id)?.phase === "complete"
          : null;
    };
    const ready = done();
    if (ready !== null) return ready;
    return new Promise<boolean>((resolve) => {
      const off = operations.subscribe(() => {
        const value = done();
        if (value !== null) {
          off();
          resolve(value);
        }
      });
    });
  }
  function taskAction(task: SourceTask) {
    return newAction({
      id: task.id, key: task.key, label: task.label,
      kind: taskOperationKind(task.kind),
      path: taskPath(c.playlistId, task.kind),
      body: structuredClone(task.body) as unknown as JsonRecord,
      resources: actionResources(task.source?.id ?? null, "read"),
    });
  }
  function waitingForRemoval(task: SourceTask) {
    return task.dependsOn.some(
      (dep) =>
        !state.retained.some(
          (x) =>
            x.task.id === dep &&
            x.result &&
            ["complete", "not_required"].includes(x.result.status),
        ),
    );
  }
  /** Whether this step can still change something, or its outcome is unclear. */
  function stepOpen(x: RetainedTask): boolean {
    const outcome = retainedOutcome(x), action = actionFor(x.task.id);
    if (outcome === "ready")
      return !state.retained.some((y) =>
        x.task.dependsOn.includes(y.task.id) && y.phase !== "complete" && !stepOpen(y));
    if (outcome !== "failed" && outcome !== "refused") return outcome !== "complete";
    if (canReviewRetry(x.task.id)) return !x.superseded;
    return outcome === "failed"
      ? !action?.operation || !sourceStepRefused(action.operation)
      : action?.result?.status !== "failed" || action.result.retryable === true;
  }
  function releaseDependents() {
    for (const x of state.retained)
      if (x.phase !== "complete" && !stepOpen(x)) admissions.refuseDependents(x.task.key);
  }
  function canRunTask(t: RetainedTask) {
    if (t.phase !== "ready" || waitingForRemoval(t.task) || actionFor(t.task.id))
      return false;
    const claims = admissions.getSnapshot();
    const claim = claims.get(t.task.key);
    return claim?.status === "reserved" && claim.continuation?.activated === true &&
      claims.get(claim.continuation.parentKey)?.operationId === t.targetOperationId;
  }
  async function runTask(id: string, confirmed?: RetainedTask) {
    const t = state.retained.find((x) => x.task.id === id);
    if (!t || !active() || cooling() || !canRunTask(t)) return false;
    // An unsent step stays reserved until the worker checks the original order.
    // Only explicit confirmation of this exact step can request that check after a change.
    if ((t.superseded || confirmed) && t !== confirmed) return false;
    retain(taskAction(t.task));
    patchTask(id, { phase: "submitting" });
    const accepted = await submit(id);
    const action = actionFor(id)!;
    patchTask(id, { phase: action.phase });
    releaseDependents();
    return accepted && (await wait(id));
  }
  async function continueInitial(ids: readonly string[]) {
    for (const id of ids) {
      const t = state.retained.find((x) => x.task.id === id);
      if (!t || t.phase !== "ready") continue;
      if (waitingForRemoval(t.task)) continue;
      await runTask(id);
    }
  }
  const confirmedTargets = new Set<number>();
  function targetConfirmed(proof: SourceTargetConfirmation) {
    if (confirmedTargets.has(proof.operationId)) return;
    const tasks = proof.sourceReview.tasks;
    if (
      tasks.some(
        (t) =>
          t.body.target_track_uris.length !== proof.savedTrackUris.length ||
          t.body.target_track_uris.some(
            (u, i) => u !== proof.savedTrackUris[i],
          ),
      )
    )
      throw Error("The source handoff does not match the saved target.");
    confirmedTargets.add(proof.operationId);
    const ids = new Set(
      proof.staging.flatMap((x) =>
        x.kind === "raid_promotion" ? x.pending_rows.map((r) => r.id) : [],
      ),
    );
    const subtract = (
      items: readonly string[],
      selected: readonly string[],
    ) => {
      const copy = [...items];
      selected.forEach((u) => {
        const at = copy.indexOf(u);
        if (at >= 0) copy.splice(at, 1);
      });
      return copy;
    };
    const restore = proof.staging.flatMap((x) =>
      x.kind === "archive_restore" ? x.track_uris : [],
    );
    const append = proof.staging.flatMap((x) =>
      x.kind === "archive_append" ? x.track_uris : [],
    );
    let remaining = [...restore];
    stageUpdate({
      stagedPending: state.stagedPending.filter((x) => !ids.has(x.id)),
      stagedRestore: state.stagedRestore.filter((x) => {
        const at = remaining.indexOf(x.uri);
        if (at < 0) return true;
        remaining.splice(at, 1);
        return false;
      }),
      archiveQueue: subtract(state.archiveQueue, append),
      retained: [
        ...state.retained,
        ...tasks.map((task) => ({
          task,
          targetOperationId: proof.operationId,
          phase: "ready" as const,
          result: null,
          inspection: null,
          superseded: !!proof.recovered &&
            !sameOrder(c.getSnapshot().baseline.map((row) => row.uri), proof.savedTrackUris),
        })),
      ],
      message: proof.recovered
        ? "Reopened the saved target. Review unfinished steps before running them."
        : "Target saved. Finishing its reviewed source tasks.",
    });
    if (proof.recovered) {
      // Never resend from a read. Reattach accepted steps to their old receipts.
      for (const task of tasks) {
        const claim = admissions.getSnapshot().get(task.key);
        if (!claim?.operationId || claim.relation !== "original") continue;
        retain({ ...taskAction(task), phase: "accepted", operationId: claim.operationId });
      }
      reconcile();
    } else {
      queueMicrotask(() => {
        void continueInitial(tasks.map((t) => t.id));
      });
    }
  }
  function listRefused(saves: readonly RefusedSource[]) {
    for (const { operationId, tasks, children } of saves)
      for (const task of tasks) {
        if (state.retained.some((x) => x.task.id === task.id)) continue;
        const operation = children.find((child) => child.key === task.key)?.operation;
        const facts = operation && stepFacts(operation, task.source?.id ?? null);
        const result = facts ? sourceResult(task, facts) : null;
        const phase = result && ["complete", "not_required"].includes(result.status) ? "complete" as const
          : operation ? "failed" as const : "ready" as const;
        if (operation)
          retain({ ...taskAction(task), phase, operationId: operation.id, operation, result: operation.result });
        update({ retained: [...state.retained, {
          task, targetOperationId: operationId, phase, result, inspection: null, superseded: true,
        }] });
      }
    stagingListeners.forEach((fn) => fn());
  }
  function canReviewRetry(id: string) {
    const retained = state.retained.find((x) => x.task.id === id),
      action = actionFor(id),
      admission = action ? admissions.getSnapshot().get(action.key) : null;
    return (
      !!retained && ["failed", "refused"].includes(retainedOutcome(retained)) &&
      (retained.result?.retryable === true ||
        (admission?.status === "refused" &&
          admission.operationId === null &&
          admission.relation === null &&
          admission.conclusiveRefusal !== undefined))
    );
  }
  function currentStep(retained: RetainedTask, epoch: number) {
    return (
      epoch === accessEpoch && active() &&
      state.retained.some((item) =>
        item.targetOperationId === retained.targetOperationId &&
        item.task.id === retained.task.id && item.task.key === retained.task.key,
      )
    );
  }
  function reportStepFailure(
    retained: RetainedTask,
    epoch: number,
    e: unknown,
    reportError?: ReportStepError,
  ) {
    if (epoch !== accessEpoch || !active()) return;
    const current = currentStep(retained, epoch);
    const { error, retryUntil } = errorPatch(e);
    update({
      retryUntil: Math.max(retryUntil, state.retryUntil),
      ...(current && !reportError ? { error } : {}),
    });
    if (current) reportError?.(error);
  }
  async function reviewRetry(id: string, reportError?: ReportStepError) {
    const retained = state.retained.find((x) => x.task.id === id);
    if (
      !retained ||
      !canReviewRetry(id) ||
      !active() ||
      state.busy ||
      cooling()
    )
      return false;
    const epoch = accessEpoch;
    const over = (reason: string) => {
      patchTask(id, { superseded: true });
      releaseDependents();
      return Error(reason);
    };
    update({ busy: true, ...(!reportError ? { error: "" } : {}) });
    try {
      const context = await client.sourceContext(
        retained.task.kind === "raid_promotion",
        retained.task.kind !== "raid_promotion",
      );
      if (!currentStep(retained, epoch)) return false;
      const bound =
        retained.task.kind === "raid_promotion"
          ? context.raid
          : context.archive;
      if ((bound?.id ?? null) !== (retained.task.source?.id ?? null))
        throw over(
          "The original source is no longer linked. Saved work cannot follow a replacement source.",
        );
      if (
        retained.task.kind !== "archive_append" &&
        bound &&
        retained.task.body.source_review?.snapshot_id !== bound.snapshot_id
      )
        throw over("The original source changed. Inspect its current tracks before making new changes.");
      const current = await c.client.current();
      if (!currentStep(retained, epoch)) return false;
      if (
        current.track_uris.length !==
          retained.task.body.target_track_uris.length ||
        current.track_uris.some(
          (u, i) => u !== retained.task.body.target_track_uris[i],
        )
      )
        throw over(
          "The saved target changed. Inspect the original source task before retrying.",
        );
      const original = admissions.getSnapshot().get(retained.task.key);
      if (!original)
        throw Error(
          "The original reviewed task is unavailable. Keep its saved receipt.",
        );
      const newKey = key(),
        request: AdmissionRequest = {
          ...(JSON.parse(JSON.stringify(original.request)) as AdmissionRequest),
          key: newKey,
        },
        task = freeze({ ...retained.task, id: newKey, key: newKey });
      if (
        !admissions.reserveContinuationRetry(
          {
            failedKey: retained.task.key,
            request,
            currentTarget: { id: c.playlistId, track_uris: current.track_uris },
            sourceContext: context,
          },
          c.actor,
        )
      )
        throw Error(
          "This task or a dependent action is still uncertain. Keep the original receipt and inspect its status before another review.",
        );
      update({
        retained: state.retained.map((x) =>
          x.task.id === id
            ? { ...x, task, phase: "ready", result: null, inspection: null, superseded: false }
            : {
                ...x,
                task: {
                  ...x.task,
                  dependsOn: x.task.dependsOn.map((dep) =>
                    dep === id ? newKey : dep,
                  ),
                },
              },
        ),
        message:
          "The original source task was reviewed again. Run this exact reviewed cleanup when ready.",
      });
      stagingListeners.forEach((fn) => fn());
      return true;
    } catch (e) {
      reportStepFailure(retained, epoch, e, reportError);
      return false;
    } finally {
      update({ busy: false });
    }
  }
  function retainedWork() {
    return [
      ...state.retained
        .filter(
          (x) =>
            !x.result ||
            !["complete", "not_required"].includes(x.result.status),
        )
        .map((x) => ({
          id: x.task.id,
          targetOperationId: x.targetOperationId,
          waitingForRemoval: waitingForRemoval(x.task),
          summary: stepSummary(x, waitingForRemoval(x.task), canRunTask(x)),
          open: stepOpen(x),
          kind: x.task.kind,
          label: x.task.label,
          source: x.task.source,
          operationId: actionFor(x.task.id)?.operationId ?? null,
          status: retainedOutcome(x),
        })),
      ...state.actions
        .filter(
          (x) =>
            !state.retained.some((t) => t.task.id === x.id) &&
            ![
              "workshop_finalize_raids",
              "workshop_finalize_restore",
              "workshop_archive_append",
            ].includes(x.kind) &&
            !admissions.getSnapshot().get(x.key)?.acknowledgedOrphan &&
            !["complete", "refused"].includes(x.phase),
        )
        .map((x) => ({
          id: x.id,
          kind: x.kind,
          label: x.label,
          source: null,
          operationId: x.operationId,
          status: x.phase,
        })),
    ];
  }
  const coordinator = {
    snapshot,
    prepareInbox,
    discard,
    beginStep,
    subscribe(fn: () => void) {
      stagingListeners.add(fn);
      return () => stagingListeners.delete(fn);
    },
    prepareReview,
    targetConfirmed,
    retainedWork,
    listRefused,
    requestRemoval,
    requestGroupRemoval,
    manualDraftMutation,
  };
  c.registerSourceCoordinator(coordinator);
  async function local(
    run: () => Promise<unknown>,
    refresh: () => Promise<void>,
    changed: "sources" | "settings" = "sources",
  ) {
    if (state.busy || state.configurationUnknown || !active() || cooling())
      return false;
    update({ busy: true, error: "" });
    c.configurationChanged(changed);
    try {
      await run();
      assertActor();
      await refresh();
      update({
        message: "Playlist settings saved.",
        configurationUnknown: false,
      });
      return true;
    } catch (e) {
      update({ ...errorPatch(e), configurationUnknown: isOutcomeUnknown(e) });
      return false;
    } finally {
      update({ busy: false });
      c.configurationChanged(changed);
    }
  }
  function returnSelection(positions: number[]) {
    const pair = state.pair.value;
    if (!active() || cooling() || state.busy || state.configurationUnknown || !pair ||
        state.pair.phase !== "ready" || state.archive.phase !== "ready" || !positions.length ||
        positions.length > 25 || new Set(positions).size !== positions.length ||
        c.hasDraft() || !c.permission("review").allowed) return;
    const visible = visibleArchive();
    const rows = positions.map((position) => visible.find((track) => track.archive_position === position));
    if (rows.some((row) => !row)) return;
    return { archiveId: pair.archive_playlist_id, uris: rows.map((row) => row!.uri) };
  }
  async function reviewReturn(positions: number[]) {
    const selection = returnSelection(positions);
    if (!selection) return;
    const current = c.getSnapshot(), listed = reading.get("archive");
    update({ busy: true, error: "" });
    try {
      const review = await client.previewReturn(selection.archiveId, state.archive.value.total, positions, selection.uris);
      assertActor();
      return { review, current, listed };
    } catch (e) {
      update(errorPatch(e));
      return;
    } finally {
      update({ busy: false });
    }
  }
  async function returnReviewed(saved: NonNullable<Awaited<ReturnType<typeof reviewReturn>>>) {
    const { review, current, listed } = saved;
    const selection = returnSelection(review.positions), now = c.getSnapshot();
    if (!selection || selection.archiveId !== review.archiveId || listed !== reading.get("archive") ||
        now.revision !== current.revision || now.configRevision !== current.configRevision ||
        now.lockRevision !== current.lockRevision || now.sourceRevision !== current.sourceRevision ||
        actionFor(review.key)) {
      update({ error: "The playlist or archive changed. Review these tracks again." });
      return false;
    }
    const action = retain(newAction({
      key: review.key,
      label: "Return archived tracks now",
      kind: "unarchive",
      path: `/api/playlist/${encodeURIComponent(c.playlistId)}/pair/unarchive/confirm`,
      body: { preview_ref: review.previewRef, confirmed: true },
      archiveReturn: review,
      resources: actionResources(review.archiveId),
    }));
    liveTargetBases.set(action.id, {
      revision: current.revision, configRevision: current.configRevision, lockRevision: current.lockRevision,
      sourceRevision: current.sourceRevision, returnOrder: [...current.baseline.map((row) => row.uri), ...selection.uris],
    });
    return submit(action.id);
  }
  function dismissalBody(ids: number[], shown: SourceState) {
    const link = shown.status.value?.raid_link;
    const uris = new Map(shown.pending.value.map((row) => [row.id, row.track_uri]));
    return {
      track_ids: ids,
      reviewed_selection: {
        track_uris: ids.map((id) => uris.get(id)!),
        collection: link ? { id: link.id, playlist_id: link.raid_playlist_id } : null,
      },
    };
  }
  function dismissalCurrent(shown: SourceState) {
    if (shown.pending.value === state.pending.value && shown.status.value === state.status.value)
      return true;
    update({ error: "The Inbox or its collection changed. Review the pending tracks again." });
    return false;
  }
  async function dismiss(ids: readonly number[], shown = state) {
    if (!dismissalCurrent(shown)) return false;
    if (state.pendingSelection || c.isPublishingInbox()) return false;
    const visible = new Set(visiblePending().map((x) => x.id)),
      selected = [...new Set(ids)];
    if (
      !active() ||
      cooling() ||
      state.status.phase !== "ready" ||
      !selected.length ||
      selected.length > 200 ||
      selected.some((id) => !visible.has(id))
    ) {
      update({ error: "Choose at most 200 currently shown pending rows." });
      return false;
    }
    const action = retain(
      newAction({
        label: `Dismiss ${selected.length} pending tracks`,
        kind: "pending_dismiss",
        path: `/api/playlist/${c.playlistId}/pending-raids/dismiss`,
        body: dismissalBody(selected, shown),
        requestedIds: selected,
        resources: actionResources(
          state.status.value?.raid_link?.raid_playlist_id ?? null,
          "read",
        ),
      }),
    );
    return submit(action.id);
  }
  async function dismissMany(
    ids: readonly number[],
    shown = state,
    reviewed: readonly PendingIdentity[] | null = null,
  ) {
    if (!dismissalCurrent(shown)) return false;
    // While finds are checked, only the dismissal reviewed from those checks may run.
    if (state.pendingSelection !== reviewed || c.isPublishingInbox()) return false;
    const visible = new Set(visiblePending().map((x) => x.id)),
      selected = [...new Set(ids)];
    if (
      !active() ||
      cooling() ||
      state.status.phase !== "ready" ||
      !selected.length ||
      selected.some((id) => !visible.has(id))
    )
      return false;
    const batch: QueuedAction[] = [];
    for (let offset = 0; offset < selected.length; offset += 200) {
      const rows = selected.slice(offset, offset + 200);
      batch.push(
        newAction({
          label: `Dismiss ${rows.length} pending tracks`,
          kind: "pending_dismiss",
          path: `/api/playlist/${c.playlistId}/pending-raids/dismiss`,
          body: dismissalBody(rows, shown),
          requestedIds: rows,
          resources: actionResources(
            state.status.value?.raid_link?.raid_playlist_id ?? null,
            "read",
          ),
        }),
      );
    }
    batch.forEach(retain);
    for (let i = 0; i < batch.length; i++) {
      const action = batch[i]!;
      if (!(await submit(action.id)) || !(await wait(action.id))) {
        for (const rest of batch.slice(i + 1))
          patchAction(rest.id, {
            phase: "refused",
            error: "Not submitted because an earlier batch needs attention.",
          });
        return false;
      }
    }
    return true;
  }
  function reviewDismissal(): DismissalReview | null {
    const selection = state.pendingSelection;
    const rows = selection && matchPendingRows(visiblePending(), selection);
    if (!canEditInbox() || cooling() || !selection?.length || rows?.length !== selection.length) {
      update({ error: "Wait for the Inbox and draft to be ready before reviewing." });
      return null;
    }
    // Cleared before capturing: any later update makes the reviewed reads stale.
    if (state.error || state.message) update({ error: "", message: "" });
    // Not the copying freeze: confirmation compares the reviewed reads and checks by identity.
    return Object.freeze({
      rows,
      selection,
      shown: state,
      destination: { id: c.playlistId, name: c.getSnapshot().context!.playlist.name.trim() || c.playlistId },
      collection: collection(state)?.name ?? null,
    });
  }
  const sentDismissals = new WeakSet<DismissalReview>();
  async function dismissSelection(review: DismissalReview) {
    if (sentDismissals.has(review)) return false;
    sentDismissals.add(review);
    const known = new Set(state.actions.map((a) => a.id));
    const done = await dismissMany(review.rows.map((row) => row.id), review.shown, review.selection);
    const sent = state.actions.filter((a) => !known.has(a.id) && a.kind === "pending_dismiss");
    if (!sent.length) {
      // A changed Inbox or collection has already explained itself.
      if (!state.error)
        update({ error: "Your checks or access changed. Review your selection again." });
      return false;
    }
    const refusal = sent.find((a) => a.phase === "refused" || a.blockingOperationId !== null);
    const dismissed = new Set(sent.filter((a) => a.phase === "complete").flatMap((a) => a.requestedIds ?? []));
    const outcome = dismissed.size
      ? `Dismissed ${dismissed.size} of ${review.rows.length} finds. The rest were not dismissed.`
      : "Nothing was dismissed.";
    if (refusal && sent.every((a) => a.phase === "complete" || a.phase === "refused")) {
      // The server holds something newer than this screen. Reading it drops checks for lost finds,
      // so the finds just dismissed must not count as lost.
      if (dismissed.size && state.pendingSelection)
        update({ pendingSelection: state.pendingSelection.filter((row) => !dismissed.has(row.id)) });
      await Promise.all([loadPending(), loadStatus()]);
      update({ error: `${outcome} ${state.error || refusal.error}` });
      return false;
    }
    if (refusal?.blockingOperationId)
      update({ error: `${outcome} ${refusal.error} Reload this page to choose the finds again.` });
    const visible = new Set(visiblePending().map((row) => row.id));
    const kept = state.pendingSelection?.filter((row) => visible.has(row.id));
    if (kept && kept.length !== state.pendingSelection!.length) update({ pendingSelection: kept });
    if (done) {
      const count = review.rows.length;
      update({
        message: `Dismissed ${count} ${count === 1 ? "find" : "finds"} for ${review.destination.name}.`,
        error: "",
      });
    }
    return done;
  }
  async function createAsset(
    purpose: "collection" | "archive",
    createNew: boolean,
    choiceId?: string,
  ) {
    if (!active() || cooling() || state.busy || state.configurationUnknown)
      return false;
    if (
      (purpose === "collection" &&
        (!sourceConfigurationAllowed() ||
          state.stagedPending.length > 0 ||
          !associationAllowed(
            state.status.value?.raid_link?.raid_playlist_id ?? null,
          ))) ||
      (purpose === "archive" &&
        (state.stagedRestore.length > 0 ||
          state.archiveQueue.length > 0 ||
          !associationAllowed(state.pair.value?.archive_playlist_id ?? null)))
    ) {
      update({
        error:
          "Keep the captured source association until its staged or retained work is resolved.",
      });
      return false;
    }
    const existing = state.actions.find(
      (a) =>
        ["raid_link_create", "pair_create"].includes(a.kind) &&
        !["complete", "refused"].includes(a.phase) &&
        !admissions.getSnapshot().get(a.key)?.acknowledgedOrphan,
    );
    if (existing) {
      update({
        error:
          "Resolve the retained playlist creation or association before creating another.",
      });
      return false;
    }
    const choice = state.owned.value.find((x) => x.id === choiceId);
    if (!createNew && !choice) return false;
    const name = c.getSnapshot().context?.playlist.name ?? c.playlistId;
    const body: JsonRecord =
      purpose === "collection"
        ? {
            create_new: createNew,
            target_playlist_name: name,
            ...(createNew
              ? { drip_count: 3, drip_enabled: false }
              : {
                  raid_playlist_id: choice!.id,
                  raid_playlist_name: choice!.name,
                }),
          }
        : {
            create_new: createNew,
            production_playlist_name: name,
            ...(createNew
              ? {}
              : {
                  archive_playlist_id: choice!.id,
                  archive_playlist_name: choice!.name,
                }),
          };
    const a = retain(
      newAction({
        label: createNew
          ? `Create ${purpose} playlist`
          : `Link ${purpose} playlist #${choice!.id}`,
        kind: purpose === "collection" ? "raid_link_create" : "pair_create",
        path: `/api/playlist/${c.playlistId}/${purpose === "collection" ? "raid-link" : "pair"}`,
        body,
        resources: actionResources(choice?.id ?? null),
      }),
    );
    return submit(a.id);
  }
  const inspecting = new Set<string>();
  async function inspect(id: string, reportError?: ReportStepError) {
    const retained = state.retained.find((x) => x.task.id === id);
    if (!retained || !active() || cooling() || inspecting.has(id)) return;
    const epoch = accessEpoch;
    inspecting.add(id);
    try {
      const result = await client.inspect(retained.task);
      if (!currentStep(retained, epoch)) return;
      patchTask(id, { inspection: result });
      if (!reportError) update({ message: result.message, error: "" });
    } catch (e) {
      reportStepFailure(retained, epoch, e, reportError);
    } finally {
      inspecting.delete(id);
    }
  }
  async function loadRoutines() {
    await readRoutines();
    try {
      const data = await routineClient.latest();
      assertActor();
      const latest: SourceState["latest"] = {};
      for (const row of state.routines.value) {
        const value = data.results[String(row.schedule_id)];
        latest[row.schedule_id] = record(value)
          ? (value as unknown as SourceState["latest"][number])
          : null;
      }
      update({ latest });
    } catch (e) {
      update(errorPatch(e));
    }
  }
  async function readRoutines() {
    if (!active() || cooling()) return;
    update({ routines: { ...state.routines, phase: "loading", error: "" } });
    try {
      const value = await routineClient.guided(c.playlistId, "?from=playlist");
      assertActor();
      update({
        routines: {
          phase: "ready",
          value: value.routines,
          error: "",
          retryUntil: 0,
        },
      });
    } catch (e) {
      update({
        routines: {
          ...state.routines,
          phase: "error",
          error: message(e),
          retryUntil: 0,
        },
      });
    }
  }
  async function history(id: number) {
    if (!active()) return;
    update({
      histories: {
        ...state.histories,
        [id]: { ...initial([]), phase: "loading" },
      },
    });
    try {
      const value = await routineClient.history(id);
      assertActor();
      update({
        histories: {
          ...state.histories,
          [id]: { phase: "ready", value, error: "", retryUntil: 0 },
        },
      });
    } catch (e) {
      update({
        histories: {
          ...state.histories,
          [id]: { ...initial([]), phase: "error", error: message(e) },
        },
      });
    }
  }
  async function routineState(id: number) {
    const row = state.routines.value.find((x) => x.schedule_id === id);
    if (!row) return false;
    return local(async () => {
      await routineClient.state(
        id,
        !row.schedule.is_enabled,
        row.schedule_revision,
      );
    }, loadRoutines, "settings");
  }
  async function deleteRoutine(row: RoutineRow, linked?: Linked) {
    if (!c.permission("routine", String(row.schedule_id)).allowed) return false;
    return local(() => routineClient.remove(row, linked), async () => {
      // The status names the routine that goes with the last source.
      await Promise.all([loadRoutines(), loadStatus()]);
    }, "settings");
  }
  async function prepareRun(
    kind: "raid" | "drip" | "raid_and_drip" | "schedule",
    scheduleId?: number,
  ) {
    if (!active() || cooling() || state.busy) return false;
    const before = c.getSnapshot();
    update({ busy: true, error: "" });
    try {
      const context =
        kind === "schedule"
          ? await routineClient.runReview(scheduleId!)
          : await client.runReview(kind);
      assertActor();
      const after = c.getSnapshot();
      if (
        before.configRevision !== after.configRevision ||
        before.sourceRevision !== after.sourceRevision ||
        before.revision !== after.revision
      )
        throw Error(
          "The draft or configuration changed while this review loaded. Review again.",
        );
      update({
        runReview: {
          id: key(),
          label:
            kind === "schedule"
              ? `Routine #${scheduleId}`
              : {
                  raid: "Collect for review",
                  drip: "Add collected tracks",
                  raid_and_drip: "Collect and add tracks",
                }[kind],
          context: context as JsonRecord,
          revision: after.revision,
          configRevision: after.configRevision,
          sourceRevision: after.sourceRevision,
          actionId: null,
          kind,
          scheduleId: scheduleId ?? null,
        },
      });
      return true;
    } catch (e) {
      update(errorPatch(e));
      return false;
    } finally {
      update({ busy: false });
    }
  }
  async function runReviewed() {
    const r = state.runReview;
    if (!r || r.actionId || !active() || cooling()) return false;
    const current = c.getSnapshot();
    if (
      current.configRevision !== r.configRevision ||
      current.sourceRevision !== r.sourceRevision ||
      current.revision !== r.revision
    ) {
      update({
        error:
          "This run review is stale. Review the current configuration again.",
      });
      return false;
    }
    const binding = r.context.review_binding;
    if (!record(binding) || typeof binding.scope !== "string") return false;
    const resources = Array.isArray(r.context.resources)
      ? records(r.context.resources)
          .filter(
            (x) => x.domain === "spotify" && typeof x.resource === "string",
          )
          .map((x) => ({
            resource: `playlist:${x.resource}`,
            access:
              x.access === "write" ? ("write" as const) : ("read" as const),
          }))
      : [];
    if (!resources.some((x) => x.resource === `playlist:${c.playlistId}`))
      resources.push({ resource: `playlist:${c.playlistId}`, access: "read" });
    const path =
      r.kind === "schedule"
        ? `/api/schedules/${r.scheduleId}/run`
        : `/api/playlist/${c.playlistId}/` +
          {
            raid: "raid-now",
            drip: "drip-now",
            raid_and_drip: "raid-and-drip",
          }[r.kind as "raid" | "drip" | "raid_and_drip"];
    const action = retain(
      newAction({
        id: r.id,
        key: r.id,
        label: r.label,
        kind:
          r.kind === "schedule"
            ? "schedule_run"
            : {
                raid: "raid_now",
                drip: "drip_now",
                raid_and_drip: "raid_and_drip",
              }[r.kind as "raid" | "drip" | "raid_and_drip"],
        path,
        body: { reviewed_scope: binding.scope },
        declaredSteps: Array.isArray(r.context.steps)
          ? r.context.steps.filter((x): x is string => typeof x === "string")
          : [],
        resources,
      }),
    );
    if (resources.some((resource) =>
      resource.resource === `playlist:${c.playlistId}` && resource.access === "write",
    )) {
      liveTargetBases.set(action.id, {
        revision: current.revision,
        configRevision: current.configRevision,
        sourceRevision: current.sourceRevision,
        lockRevision: current.lockRevision,
      });
    }
    update({ runReview: { ...r, actionId: action.id } });
    return submit(action.id);
  }
  async function retarget(
    kind: "collection" | "archive",
    expectedOld: string | null,
    expectedNew: string | null,
  ) {
    if (!active() || state.busy || state.configurationUnknown) return false;
    await (kind === "collection" ? loadStatus() : loadPair());
    if (
      (kind === "collection" ? state.status.phase : state.pair.phase) !==
      "ready"
    )
      return false;
    const current =
      kind === "collection"
        ? (state.status.value?.raid_link?.raid_playlist_id ?? null)
        : (state.pair.value?.archive_playlist_id ?? null);
    const old =
      kind === "collection"
        ? (state.pendingSource?.id ?? null)
        : (state.archiveSource?.id ?? null);
    if (
      current !== expectedNew ||
      old !== expectedOld ||
      (kind === "archive" && !current)
    ) {
      update({
        error:
          "The source changed again. Review its exact identity before retargeting.",
      });
      return false;
    }
    if (kind === "collection") {
      const link = state.status.value?.raid_link;
      stageUpdate({
        pendingSource: link
          ? {
              id: link.raid_playlist_id,
              name: link.raid_playlist_name ?? link.raid_playlist_id,
            }
          : null,
      });
    } else {
      const pair = state.pair.value!;
      stageUpdate({
        archiveSource: {
          id: pair.archive_playlist_id,
          name: pair.archive_playlist_name ?? pair.archive_playlist_id,
        },
      });
    }
    c.configurationChanged();
    update({
      message:
        "Unsubmitted staging now names the explicitly reviewed source. Review changes again.",
    });
    return true;
  }
  return {
    client,
    creationAcknowledged: (id: string) => {
      const action = actionFor(id);
      return (
        !!action &&
        !!admissions.getSnapshot().get(action.key)?.acknowledgedOrphan
      );
    },
    creationAcknowledgement: (id: string) => {
      const action = actionFor(id);
      return action && active()
        ? admissions.unidentifiedCreationAcknowledgement(action.key, c.actor)
        : null;
    },
    acknowledgeCreation: (
      id: string,
      proof: import("../../../operations/domain-evidence.ts").UnidentifiedCreationAcknowledgement,
    ) => {
      const action = actionFor(id);
      if (
        !active() ||
        !action ||
        action.key !== proof.key ||
        !admissions.acknowledgeUnidentifiedCreation(proof, c.actor)
      )
        return false;
      update({
        message: `Unidentified creation #${proof.operationId} remains recorded. Choose an exact playlist or explicitly create another.`,
        error: "",
      });
      stagingListeners.forEach((fn) => fn());
      return true;
    },
    initialize,
    loadRoutines,
    history,
    routineState,
    deleteRoutine,
    prepareRun,
    runReviewed,
    retarget,
    loadPair,
    loadStatus,
    loadPending,
    loadArchive,
    loadOwned,
    snapshot,
    visiblePending,
    visibleArchive,
    archiveVersion: () => reading.get("archive"),
    stagePending,
    canEditInbox,
    startSelection: () => {
      if (canEditInbox() && !state.pendingSelection) setSelection([]);
    },
    endSelection: () => setSelection(null),
    clearSelection: () => {
      if (state.pendingSelection) setSelection([]);
    },
    togglePending,
    reviewSelection,
    cancelSelectionReview,
    confirmSelection,
    releasePending,
    stageArchive,
    discard,
    manualDraftMutation,
    prepareReview,
    targetConfirmed,
    retainedWork,
    reviewReturn,
    returnReviewed,
    dismiss,
    dismissMany,
    reviewDismissal,
    dismissSelection,
    createAsset,
    waitingForRemoval,
    runTask,
    canRunTask,
    reviewRetry,
    canReviewRetry,
    inspect,
    submit,
    actionFor,
    subscribe(fn: () => void) {
      listeners.add(fn);
      return () => listeners.delete(fn);
    },
    getSnapshot: () => state,
    setURL: (url: string) => update({ url }),
    setDripInput: (dripInput: string) => {
      dripDraft = { value: dripInput };
      update({ dripInput });
    },
    setSourceCountInput: (id: number, value: string) =>
      update({
        sourceCountInputs: { ...state.sourceCountInputs, [id]: value },
      }),
    selectCollection: (selectedCollection: string) =>
      update({ selectedCollection }),
    selectArchive: (selectedArchive: string) => update({ selectedArchive }),
    addURL: () =>
      sourceConfigurationAllowed()
        ? local(
            () =>
              client.addURL(
                state.url,
                c.getSnapshot().context?.playlist.name ?? c.playlistId,
              ),
            async () => {
              update({ url: "" });
              await loadStatus();
            },
            "settings",
          )
        : Promise.resolve(false),
    saveCount: () => {
      const n = Number(state.dripInput),
        drip = state.status.value?.drip_count_range,
        submitted = dripDraft;
      if (!drip) return Promise.resolve(false);
      if (!inRange(n, drip)) {
        update({ error: `Tracks per run must be ${drip[0]}–${drip[1]}.` });
        return Promise.resolve(false);
      }
      return local(
        () => client.updateLink({ drip_count: n }, drip),
        async () => {
          if (dripDraft === submitted) dripDraft = null;
          await loadStatus();
        },
        "settings",
      );
    },
    toggleDrip: () => {
      const drip = state.status.value?.drip_count_range;
      return drip
        ? local(
            () =>
              client.updateLink(
                { drip_enabled: !state.status.value?.raid_link?.drip_enabled },
                drip,
              ),
            loadStatus,
            "settings",
          )
        : Promise.resolve(false);
    },
    async updateSourceCount(id: number, n: number) {
      const row = state.status.value?.sources.find((x) => x.id === id),
        range = state.status.value?.raid_count_range;
      if (
        !sourceConfigurationAllowed() ||
        !row ||
        !range ||
        state.busy ||
        state.configurationUnknown ||
        !active()
      )
        return false;
      if (!inRange(n, range) || n === row.raid_count) {
        update({
          sourceCountInputs: {
            ...state.sourceCountInputs,
            [id]: String(row.raid_count),
          },
        });
        return false;
      }
      const ok = await local(() => client.sourceCount(id, n), loadStatus, "settings");
      if (ok || !state.configurationUnknown)
        update({
          sourceCountInputs: {
            ...state.sourceCountInputs,
            [id]: String(
              state.status.value?.sources.find((x) => x.id === id)
                ?.raid_count ?? row.raid_count,
            ),
          },
        });
      return ok;
    },
    unwatch: (id: number) =>
      sourceConfigurationAllowed()
        ? local(
            () => client.unwatch(id),
            async () => {
              await loadStatus();
              if (state.routines.phase !== "idle") await loadRoutines();
            },
            "settings",
          )
        : Promise.resolve(false),
    toggleArchive: () =>
      local(
        () => client.autoArchive(!state.pair.value?.auto_archive_on_remove),
        loadPair,
        "settings",
      ),
    unlinkCollection: () =>
      !associationAllowed(
        state.status.value?.raid_link?.raid_playlist_id ?? null,
      ) ||
      state.stagedPending.length ||
      state.retained.some(
        (x) => x.task.kind === "raid_promotion" && x.phase !== "complete",
      )
        ? Promise.resolve(false)
        : local(client.unlinkCollection, loadStatus),
    unlinkArchive: () =>
      !associationAllowed(state.pair.value?.archive_playlist_id ?? null) ||
      state.stagedRestore.length ||
      state.archiveQueue.length ||
      state.retained.some(
        (x) => x.task.kind !== "raid_promotion" && x.phase !== "complete",
      )
        ? Promise.resolve(false)
        : local(client.unlinkArchive, async () => {
            await loadPair();
            update({ archive: initial({ tracks: [], total: 0 }) });
          }),
    async refreshConfiguration() {
      const routinesLoaded = state.routines.phase !== "idle";
      await Promise.all([
        loadPair(),
        loadStatus(),
        ...(routinesLoaded ? [loadRoutines()] : []),
      ]);
      if (
        state.pair.phase === "ready" &&
        state.status.phase === "ready" &&
        (!routinesLoaded || state.routines.phase === "ready")
      )
        update({
          configurationUnknown: false,
          error: "",
          message: "Current settings read. Review them before another change.",
        });
    },
    retryStatus: (id: number) => {
      if (active()) operations.observe(id);
    },
  };
}
export type SourcesController = ReturnType<typeof createSourcesController>;
const cache = new WeakMap<WorkshopController, SourcesController>();
export function getSourcesController(c: WorkshopController) {
  let value = cache.get(c);
  if (!value) {
    value = createSourcesController(c);
    cache.set(c, value);
  }
  return value;
}
