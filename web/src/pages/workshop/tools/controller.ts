import type {
  Algorithm,
  ShuffleDefaults,
  WorkshopTrack,
} from "../../../api/contracts.ts";
import {
  ConflictError,
  isOutcomeUnknown,
  retryDeadline,
} from "../../../api/errors.ts";
import { noteShuffleMethod } from "../../library/shuffle-methods.ts";
import { typedMethod } from "../../library/model.ts";
import type { WorkshopController } from "../core/controller.ts";
import { freeze } from "../core/occurrences.ts";
import type { DeepReadonly, WorkshopState } from "../core/types.ts";
import { createToolsClient } from "./client.ts";
import type { ToolsClient } from "./client.ts";
import {
  externalIntent,
  observePinGroups,
  parameterErrors,
  pinCompleteDatesRequiredMessage,
  pinSnapshotRequiredMessage,
  pinTierChangeNeedsCompleteDates,
  requiresPinSnapshot,
  resolveLocks,
  savedLockSlots,
  startingShuffle,
  startingValues,
} from "./model.ts";
import type { PinGroupKnowledge } from "./model.ts";
import type { ExternalResult, Snapshot, TrackLock } from "./types.ts";
interface Action {
  busy: boolean;
  error: string;
  message: string;
  retryUntil: number;
  operationId: number | null;
}
interface ToolsState {
  algorithm: Action & {
    selected: string;
    values: Record<string, string>;
    errors: Record<string, string>;
  };
  // doubted: what was shown as saved when a later save got no answer.
  remember: Action & { doubted: ShuffleDefaults | undefined };
  locks: Action & {
    phase: "idle" | "loading" | "ready" | "error" | "installing";
    items: TrackLock[];
    unknown: boolean;
    conflict: string;
  };
  catalog: Action & {
    query: string;
    loadedQuery: string;
    tracks: WorkshopTrack[];
    offset: number;
    more: boolean;
  };
  external: Action & { input: string; result: ExternalResult | null };
  snapshots: Action & {
    loaded: boolean;
    items: Snapshot[];
    form: boolean;
    description: string;
    createUnknown: boolean;
    deleteUnknown: number | null;
    confirming: number | null;
    details: Record<
      number,
      { busy: boolean; open: boolean; error: string; value: Snapshot | null }
    >;
  };
}
const action = (): Action => ({
  busy: false,
  error: "",
  message: "",
  retryUntil: 0,
  operationId: null,
});
const message = (error: unknown) =>
  error instanceof Error
    ? error.message
    : "This request could not be confirmed.";
export function createToolsController(
  core: WorkshopController,
  client: ToolsClient = createToolsClient(core.api, core.playlistId),
) {
  let state: DeepReadonly<ToolsState> = freeze({
    algorithm: { ...action(), selected: "", values: {}, errors: {} },
    remember: { ...action(), doubted: undefined },
    locks: {
      ...action(),
      phase: "idle",
      items: [],
      unknown: false,
      conflict: "",
    },
    catalog: {
      ...action(),
      query: "",
      loadedQuery: "",
      tracks: [],
      offset: 0,
      more: false,
    },
    external: { ...action(), input: "", result: null },
    snapshots: {
      ...action(),
      loaded: false,
      items: [],
      form: false,
      description: "",
      createUnknown: false,
      deleteUnknown: null,
      confirming: null,
      details: {},
    },
  });
  const listeners = new Set<() => void>();
  const update = <K extends keyof ToolsState>(
    key: K,
    patch: Partial<ToolsState[K]>,
  ) => {
    state = freeze({
      ...state,
      [key]: {
        ...state[key],
        ...("error" in patch && patch.error === ""
          ? { operationId: null }
          : {}),
        ...patch,
      },
    }) as DeepReadonly<ToolsState>;
    listeners.forEach((fn) => fn());
  };
  const canRead = () => core.permission("snapshot-read").allowed;
  const error = (key: keyof ToolsState, e: unknown) => {
    if (e instanceof ConflictError && e.error.operation_id)
      core.operations.observe(e.error.operation_id);
    update(key, {
      error: message(e),
      message: "",
      operationId:
        e instanceof ConflictError ? (e.error.operation_id ?? null) : null,
      retryUntil: retryDeadline(e, Date.now()) ?? 0,
    } as Partial<ToolsState[typeof key]>);
  };
  const waiting = (key: keyof ToolsState) => Date.now() < state[key].retryUntil;
  let algorithmRevision = 0,
    previewTicket = 0,
    lockReadGeneration = 0,
    queryTicket = 0,
    externalTicket = 0,
    listTicket = 0;
  let lockPending: Promise<void> | null = null,
    releaseLocks: (() => void) | null = null,
    confirmedLocks: TrackLock[] | null = null,
    refreshAfterToggle = false,
    installing = false,
    initialized = false,
    claimingLocks = false;
  // The row each pin was last set on in this draft; saved slots decide the rest.
  const pinnedRows = new Map<number, string>();
  let pinGroups = new Map<number, PinGroupKnowledge>();
  let pinnedBaseline: WorkshopState["baseline"] | undefined;
  const lockRows = (rows: WorkshopState["baseline"]) =>
    rows.map((o) => ({ key: o.key, uri: o.uri, added_at: o.track.added_at }));
  const lockResolution = (
    items: readonly TrackLock[] = state.locks.items,
    view: Pick<WorkshopState, "baseline" | "working" | "baselineSnapshotId"> = core.getSnapshot(),
    groups = pinGroups,
  ) => {
    return resolveLocks(
      lockRows(view.baseline),
      view.working,
      items,
      pinnedBaseline === view.baseline ? pinnedRows : undefined,
      undefined,
      groups,
      view.baselineSnapshotId,
    );
  };
  // An unresolvable pin blocks preview and save until the user unlocks it.
  let releaseConflict: (() => void) | null = null,
    claimingConflict = false;
  const lockConflict = (items?: readonly TrackLock[]) =>
    Object.values(lockResolution(items).conflicts)[0] ?? "";
  function syncConflictClaim(text: string) {
    if (text && !releaseConflict && !claimingConflict) {
      claimingConflict = true;
      releaseConflict = core.claim({
        owner: "workshop-tools-lock-conflict",
        resource: `pins:${core.playlistId}`,
        access: "write",
        reason: text,
      });
      claimingConflict = false;
    } else if (!text && releaseConflict) {
      const fn = releaseConflict;
      releaseConflict = null;
      fn();
    }
  }
  function syncConflict() {
    const text = state.locks.phase === "ready" ? lockConflict() : "";
    syncConflictClaim(text);
    if (state.locks.conflict !== text) update("locks", { conflict: text });
  }
  let deferredList: Snapshot[] | null = null;
  const lockClaim = () => {
    if (releaseLocks || claimingLocks) return;
    claimingLocks = true;
    releaseLocks = core.claim({
      owner: "workshop-tools-locks",
      resource: `tracks:${core.playlistId}`,
      access: "write",
      reason: "Confirm the active track locks before changing this draft.",
    });
    claimingLocks = false;
  };
  const release = () => {
    const fn = releaseLocks;
    releaseLocks = null;
    fn?.();
  };
  // A refresh pauses editing and expires old previews. Only new lock facts
  // should invalidate order history. Include copy evidence even if the same
  // slots remain held, independent of response order.
  let installedLocks: { revision: number; facts: string } | undefined;
  function installLocks() {
    if (!confirmedLocks || installing || !canRead()) return;
    installing = true;
    const items = confirmedLocks;
    try {
      core.atomic(() => {
        release();
        const view = core.getSnapshot();
        const groups = observePinGroups(
          lockRows(view.baseline),
          items,
          pinGroups,
          undefined,
          view.baselineSnapshotId,
        );
        const facts = JSON.stringify(
          [...items].sort((a, b) => a.id - b.id).map((lock) => [
            Object.entries(lock).sort(([a], [b]) => a.localeCompare(b)),
            groups.get(lock.id),
            pinnedBaseline === view.baseline ? pinnedRows.get(lock.id) : null,
          ]),
        );
        const unchanged =
          installedLocks?.revision === view.lockRevision &&
          installedLocks.facts === facts;
        if (
          core.permission("locks").allowed &&
          (unchanged || core.setLocks(
            (view) => lockResolution(items, view, groups).held,
            undefined,
            (view) => savedLockSlots(lockRows(view.baseline), items, view.baselineSnapshotId),
          ))
        ) {
          installedLocks = { revision: core.getSnapshot().lockRevision, facts };
          confirmedLocks = null;
          pinGroups = groups;
          const conflict = lockConflict(items);
          syncConflictClaim(conflict);
          update("locks", {
            items,
            phase: "ready",
            unknown: false,
            busy: false,
            error: "",
            conflict,
            message: "Track locks are up to date.",
          });
          if (refreshAfterToggle) {
            refreshAfterToggle = false;
            void loadLocks();
          }
        } else {
          lockClaim();
          update("locks", {
            phase: "installing",
            busy: false,
            message:
              "Lock confirmation is retained until the other target change settles.",
          });
        }
      });
    } finally {
      installing = false;
    }
  }
  core.onBaselineReplaced((_previous, reason) => {
    if (reason === "save")
      pinGroups = new Map([...pinGroups].filter(([, group]) => group.kind === "snapshot-bound"));
    // Reload or save can leave the cached pins out of sync with the new rows.
    installedLocks = undefined;
    lockReadGeneration++;
    lockPending = null;
    confirmedLocks = null;
    refreshAfterToggle = false;
    pinnedRows.clear();
    pinnedBaseline = undefined;
    lockClaim();
    update("locks", {
      items: [],
      busy: false,
      phase: waiting("locks") ? "error" : "idle",
    });
    void loadLocks();
  });
  core.subscribe(() => {
    configure();
    syncConflict();
    if (confirmedLocks) installLocks();
    if (
      initialized &&
      !claimingLocks &&
      state.locks.phase === "idle" &&
      core.getSnapshot().phase === "ready"
    )
      void loadLocks();
  });
  // Until the user picks a method or changes an option, the controls follow
  // what is saved.
  let chosen = false;
  function configure() {
    const context = core.getSnapshot().context;
    if (!context || chosen) return;
    const start = startingShuffle(context);
    const { selected, values } = state.algorithm;
    if (!start || JSON.stringify(start) === JSON.stringify({ selected, values }))
      return;
    algorithmRevision++;
    update("algorithm", { ...start, errors: {} });
  }
  async function loadLocks() {
    if (lockPending || state.locks.busy || !canRead() || waiting("locks"))
      return lockPending ?? Promise.resolve();
    lockClaim();
    const generation = ++lockReadGeneration;
    update("locks", { busy: true, phase: "loading", error: "", message: "" });
    lockPending = (async () => {
      try {
        const items = await client.locks();
        if (generation !== lockReadGeneration) return;
        if (!canRead()) {
          // Keep the claim. The ready notification will start a fresh read.
          update("locks", { phase: "idle", busy: false });
          return;
        }
        confirmedLocks = items;
        installLocks();
      } catch (e) {
        if (generation !== lockReadGeneration) return;
        error("locks", e);
        update("locks", { phase: "error", busy: false });
      } finally {
        if (generation === lockReadGeneration) lockPending = null;
      }
    })();
    return lockPending;
  }
  async function initialize() {
    initialized = true;
    if (state.locks.phase === "idle") lockClaim();
    await core.load();
    configure();
    if (lockPending) await lockPending;
    else if (state.locks.phase === "idle") await loadLocks();
  }
  function choose() {
    chosen = true;
    update("remember", { error: "", message: "" });
  }
  function selectAlgorithm(name: string) {
    choose();
    const context = core.getSnapshot().context;
    const a = context?.algorithms.find((a) => a.class_name === name);
    if (!context || !a) return;
    algorithmRevision++;
    core.configurationChanged("settings");
    update("algorithm", {
      selected: name,
      values: startingValues(context, a as Algorithm),
      errors: {},
      error: "",
      message: "",
    });
  }
  function setParameter(name: string, value: string) {
    choose();
    algorithmRevision++;
    core.configurationChanged("settings");
    update("algorithm", {
      values: { ...state.algorithm.values, [name]: value },
      errors: {},
      error: "",
      message: "",
    });
  }
  /** Save the playlist's own method; the empty method returns it to the default. */
  async function saveMethod(method: ShuffleDefaults) {
    const context = core.getSnapshot().context;
    if (
      !context ||
      state.remember.busy ||
      waiting("remember") ||
      !core.accessConfirmed()
    )
      return false;
    const revision = algorithmRevision;
    const forgets = method.algorithm === null;
    update("remember", { busy: true, error: "", message: "" });
    try {
      if (forgets) await client.forgetShuffle();
      else await client.rememberShuffle(method);
      // Controls changed while a method was being saved stay as they are.
      if (revision === algorithmRevision) chosen = false;
      noteShuffleMethod(core.api, core.actor, core.playlistId, method);
      const { name } = context.playlist;
      update("remember", {
        message: forgets
          ? `${name} is back to your default.`
          : `Saved the shuffle method for ${name}.`,
      });
      return true;
    } catch (e) {
      error("remember", e);
      if (isOutcomeUnknown(e))
        update("remember", {
          doubted: core.getSnapshot().context?.shuffle_method,
        });
      return false;
    } finally {
      update("remember", { busy: false });
    }
  }
  async function rememberShuffle() {
    const a = core
      .getSnapshot()
      .context?.algorithms.find(
        (a) => a.class_name === state.algorithm.selected,
      );
    if (!a) return false;
    const errors = parameterErrors(a as Algorithm, state.algorithm.values);
    if (Object.keys(errors).length) {
      update("algorithm", { errors });
      return false;
    }
    return saveMethod(typedMethod(a as Algorithm, state.algorithm.values));
  }
  const forgetShuffle = () => saveMethod({ algorithm: null, params: {} });
  async function preview() {
    if (
      state.algorithm.busy ||
      waiting("algorithm") ||
      core.getSnapshot().working.length < 2 ||
      !core.permission("preview").allowed
    )
      return false;
    if (lockConflict()) {
      update("algorithm", { error: lockConflict(), message: "" });
      return false;
    }
    const a = core
      .getSnapshot()
      .context?.algorithms.find(
        (a) => a.class_name === state.algorithm.selected,
      );
    if (!a) return false;
    if (a.class_name === "ArtistSpacingShuffle" && core.getSnapshot().working.some(row => row.track.ambiguousPrimary)) {
      update("algorithm", {
        error: "An older Inbox find has no verified primary artist. Add it from search to use Artist Spacing.",
        message: "",
      });
      return false;
    }
    const needsDetails = core.getSnapshot().working.some(row => row.restoredAddition && (
      a.class_name === "NewestFirstShuffle" || a.class_name === "AlbumSequenceShuffle" ||
      (a.class_name === "ArtistSpacingShuffle" && !row.exactPrimary)
    ));
    if (needsDetails) {
      update("algorithm", {
        error: "This draft restored the order without source details. Remove the restored additions and add them again to use this method.",
        message: "",
      });
      return false;
    }
    const errors = parameterErrors(a as Algorithm, state.algorithm.values);
    if (Object.keys(errors).length) {
      update("algorithm", { errors });
      return false;
    }
    const input = core.getPreviewInput(),
      ticket = ++previewTicket,
      revision = algorithmRevision;
    const body = {
      algorithm: a.class_name,
      tracks: core.getSnapshot().working.map(({ track: { ambiguousPrimary: _local, ...track } }) => track),
      ...state.algorithm.values,
      ...(Object.keys(input.locked_positions).length
        ? { locked_positions: input.locked_positions }
        : {}),
    };
    update("algorithm", { busy: true, error: "", message: "", errors: {} });
    try {
      const result = await client.preview(body);
      if (ticket !== previewTicket) return false;
      if (
        revision !== algorithmRevision ||
        !core.applyPreview(input, result.uris, result.sources)
      ) {
        update("algorithm", {
          message:
            "The draft, locks or options changed. Preview again to use the current version.",
        });
        return false;
      }
      const preflight = core.getCommitPreflight();
      update("algorithm", {
        message: "error" in preflight
          ? preflight.message
          : `${result.algorithm} preview applied to this local draft. Review and save when ready.`,
      });
      return true;
    } catch (e) {
      error("algorithm", e);
      return false;
    } finally {
      if (ticket === previewTicket) update("algorithm", { busy: false });
    }
  }
  function reviewLocks() {
    const view = core.getSnapshot(), selection = view.selection;
    if (!selection?.keys.length || !core.canSelectTracks() || !core.permission("locks").allowed ||
        state.locks.phase !== "ready" || state.locks.busy || state.locks.unknown || waiting("locks"))
      throw Error("Refresh track locks before locking the selection.");
    const resolution = lockResolution();
    const slots = new Map(view.baseline.map((row, i) => [row.key, i]));
    const tracks = selection.keys.map(key => {
      const position = slots.get(key);
      if (position === undefined) throw Error("Save newly added tracks before locking them.");
      if (resolution.byKey[key] || resolution.overlappingRows[key] || state.locks.conflict)
        throw Error("Review the existing locks before locking this selection.");
      if (!view.baselineSnapshotId && requiresPinSnapshot(view.baseline, key))
        throw Error(pinSnapshotRequiredMessage);
      const row = view.baseline[position]!;
      return { position, track_uri: row.uri, added_at: row.track.added_at ?? null };
    });
    const generation = lockReadGeneration;
    return {
      positionFor: (key: string) => slots.get(key)!,
      async confirm() {
        const current = core.getSnapshot();
        if (generation !== lockReadGeneration || current.selection !== selection ||
            current.baseline !== view.baseline || current.baselineSnapshotId !== view.baselineSnapshotId ||
            current.revision !== view.revision || current.lockRevision !== view.lockRevision ||
            !core.canSelectTracks() || !core.permission("locks").allowed || state.locks.busy ||
            state.locks.unknown || state.locks.phase !== "ready" || waiting("locks"))
          throw Error("The draft or locks changed. Review the selection again.");
        lockClaim();
        update("locks", { busy: true, error: "", message: "" });
        try {
          const created = await client.lockSelection(tracks, view.baselineSnapshotId);
          if (!canRead() || generation !== lockReadGeneration) return;
          pinnedBaseline = view.baseline;
          created.forEach((lock, i) => pinnedRows.set(lock.id, selection.keys[i]!));
          confirmedLocks = [...state.locks.items, ...created];
          refreshAfterToggle = true;
          installLocks();
        } catch (e) {
          if (generation !== lockReadGeneration) return;
          if (e instanceof ConflictError && e.error.error_code === "stale_pin_baseline")
            core.invalidateBaselineSnapshot(view.baseline);
          error("locks", e);
          if (isOutcomeUnknown(e)) {
            update("locks", { unknown: true, phase: "error" });
            throw Error("The locks may have changed. Refresh locks to check before trying again.");
          }
          release();
          throw e;
        } finally {
          if (generation === lockReadGeneration && !lockPending) update("locks", { busy: false });
        }
      },
    };
  }
  async function toggleLock(key: string) {
    if (
      state.locks.busy ||
      state.locks.unknown ||
      state.locks.phase !== "ready" ||
      waiting("locks") ||
      !core.permission("locks").allowed
    )
      return;
    const view = core.getSnapshot();
    const position = view.baseline.findIndex((o) => o.key === key);
    if (position < 0 || !view.working.some((o) => o.key === key)) return;
    const resolution = lockResolution();
    const overlap = resolution.overlappingRows[key];
    if (overlap) {
      update("locks", { error: overlap, message: "", operationId: null });
      return;
    }
    const row = view.baseline[position]!,
      existing = resolution.byKey[key];
    if (existing && pinTierChangeNeedsCompleteDates(view.baseline, existing)) {
      update("locks", { error: pinCompleteDatesRequiredMessage, message: "", operationId: null });
      return;
    }
    const needsSnapshot =
      existing?.occurrence_snapshot_id !== undefined || requiresPinSnapshot(view.baseline, key);
    const expectedSnapshotId = needsSnapshot ? view.baselineSnapshotId : undefined;
    if (needsSnapshot && !expectedSnapshotId) {
      update("locks", { error: pinSnapshotRequiredMessage, message: "", operationId: null });
      return;
    }
    lockClaim();
    update("locks", { busy: true, error: "", message: "" });
    try {
      const value = await client.toggleLock(
        row.uri,
        position,
        existing?.id,
        row.track.added_at,
        expectedSnapshotId,
      );
      if (!canRead()) return;
      const items = state.locks.items.filter(
        (l) => l.id !== existing?.id,
      ) as TrackLock[];
      if (existing) pinnedRows.delete(existing.id);
      if (value) {
        if (!existing) pinGroups.delete(value.id);
        if (pinnedBaseline !== view.baseline) pinnedRows.clear();
        pinnedBaseline = view.baseline;
        items.push(value);
        pinnedRows.set(value.id, key);
      }
      // A dated creation can relocate or retire a sibling pin. Its reply
      // acknowledges the selected row; refresh to pick up sibling changes.
      refreshAfterToggle = !existing && !!row.track.added_at;
      confirmedLocks = items;
      installLocks();
    } catch (e) {
      if (
        needsSnapshot &&
        e instanceof ConflictError &&
        e.error.error_code === "stale_pin_baseline"
      )
        core.invalidateBaselineSnapshot(view.baseline);
      error("locks", e);
      if (isOutcomeUnknown(e))
        update("locks", {
          unknown: true,
          message:
            "The lock change may have completed. Refresh locks to confirm its current tier.",
        });
      else release();
    } finally {
      if (!lockPending) update("locks", { busy: false });
    }
  }
  async function removeLocks(selection: "all" | { lockId: number }) {
    if (
      state.locks.busy ||
      state.locks.unknown ||
      state.locks.phase !== "ready" ||
      waiting("locks") ||
      !core.permission("locks").allowed
    )
      return false;
    if (selection !== "all") {
      const lock = state.locks.items.find((item) => item.id === selection.lockId);
      if (
        !lock ||
        (!lockResolution().conflicts[lock.id] &&
          !pinTierChangeNeedsCompleteDates(core.getSnapshot().baseline, lock))
      )
        return false;
    }
    lockClaim();
    update("locks", { busy: true, error: "", message: "" });
    try {
      if (selection === "all") {
        await client.unlockAll();
        if (!canRead()) return false;
        pinnedRows.clear();
        confirmedLocks = [];
        installLocks();
      } else {
        const { lockId } = selection;
        await client.removeLock(lockId);
        pinnedRows.delete(lockId);
        pinGroups.delete(lockId);
        update("locks", { phase: "idle", busy: false });
        await loadLocks();
      }
      return true;
    } catch (e) {
      error("locks", e);
      if (isOutcomeUnknown(e))
        update("locks", {
          unknown: true,
          message: "Lock removal may have completed. Refresh locks to confirm.",
        });
      else release();
      return false;
    } finally {
      update("locks", { busy: false });
    }
  }
  function setQuery(query: string) {
    queryTicket++;
    update("catalog", { query, busy: false, error: "", message: "" });
  }
  async function search(more = false) {
    if (!canRead() || waiting("catalog") || (more && state.catalog.busy))
      return;
    const query = state.catalog.query.trim(),
      offset = more ? state.catalog.offset : 0;
    if (!query || query.length > 200) {
      update("catalog", { error: "Enter a search of at most 200 characters." });
      return;
    }
    if (more && query !== state.catalog.loadedQuery) return;
    const ticket = ++queryTicket;
    update("catalog", { busy: true, error: "", message: "" });
    try {
      const result = await client.search(query, offset);
      if (ticket !== queryTicket || !canRead()) return;
      const previous = more ? state.catalog.tracks : [];
      update("catalog", {
        tracks: [...previous, ...result.tracks] as WorkshopTrack[],
        loadedQuery: query,
        offset: offset + result.limit,
        more: result.more,
        message: result.tracks.length ? "" : "No tracks found.",
      });
    } catch (e) {
      if (ticket === queryTicket) error("catalog", e);
    } finally {
      if (ticket === queryTicket) update("catalog", { busy: false });
    }
  }
  function allTracks(): readonly DeepReadonly<WorkshopTrack>[] {
    return [
      ...core.getSnapshot().baseline.map((o) => o.track),
      ...core.getSnapshot().working.map((o) => o.track),
      ...state.catalog.tracks,
      ...(state.external.result?.mode === "tracks"
        ? state.external.result.tracks
        : []),
    ];
  }
  async function addTrack(
    track: DeepReadonly<WorkshopTrack>,
    origin: "catalog" | "external" = "catalog",
    expectedCopies = 0,
  ) {
    // Equal URIs can represent distinct playlist additions, each with its own date.
    const external = state.external.result;
    const source: readonly DeepReadonly<WorkshopTrack>[] = origin === "catalog"
      ? state.catalog.tracks : external?.mode === "tracks" ? external.tracks : [];
    if (!source.includes(track)) return false;
    const copies = core.getSnapshot().working.filter((o) => o.uri === track.uri).length;
    if (copies !== expectedCopies) return false;
    if (origin === "external" && !await confirmExternalRows(source.indexOf(track))) return false;
    return core.appendTracks([track], { mode: copies ? "append" : "append-missing", origin });
  }
  function setExternalInput(input: string) {
    externalTicket++;
    update("external", { input, busy: false, error: "", message: "" });
  }
  async function loadExternal(id?: string) {
    if (!canRead() || waiting("external")) return;
    let intent;
    try {
      intent = id ? { url: id } : externalIntent(state.external.input);
    } catch (e) {
      error("external", e);
      return;
    }
    const ticket = ++externalTicket;
    update("external", { busy: true, error: "", message: "" });
    try {
      const result = await client.external(intent);
      if (ticket !== externalTicket || !canRead()) return;
      update("external", {
        result,
        message:
          result.mode === "tracks"
            ? "Source tracks loaded. Add missing tracks to this draft; the source playlist stays unchanged."
            : "",
      });
    } catch (e) {
      if (ticket === externalTicket) error("external", e);
    } finally {
      if (ticket === externalTicket) update("external", { busy: false });
    }
  }
  async function confirmExternalRows(index?: number) {
    const { result, busy } = state.external;
    if (result?.mode !== "tracks" || busy || waiting("external") || !canRead()
      || !core.permission("draft").allowed) return false;
    const revision = core.getSnapshot().revision;
    const ticket = ++externalTicket;
    update("external", { busy: true, error: "", message: "Checking source tracks…" });
    try {
      const position = index === undefined ? null : result.sourcePositions?.[index];
      const single = position && result.sourceRevision && index !== undefined;
      const fresh = await client.external({
        url: result.playlist.id,
        ...(single ? { source_position: position, source_revision: result.sourceRevision } : {}),
      });
      if (ticket !== externalTicket || !canRead()) return false;
      const selected = single ? [result.tracks[index]!] : result.tracks;
      if (fresh.mode !== "tracks" || result.playlist.id !== fresh.playlist.id
        || result.sourceRevision !== fresh.sourceRevision || selected.length !== fresh.tracks.length
        || selected.some((row, i) => row.uri !== fresh.tracks[i]!.uri
          || row.added_at !== fresh.tracks[i]!.added_at
          || (single ? position : result.sourcePositions?.[i]) !== fresh.sourcePositions?.[i])) {
        update("external", { result: null, error: "The source changed. Load it again to review its tracks." });
        return false;
      }
      if (revision !== core.getSnapshot().revision) {
        update("external", { error: "The draft changed. Review it before adding tracks." });
        return false;
      }
      return true;
    } catch (e) {
      if (ticket === externalTicket) error("external", e);
      return false;
    } finally {
      if (ticket === externalTicket) update("external", { busy: false, message: "" });
    }
  }
  async function appendExternal() {
    const result = state.external.result;
    if (result?.mode !== "tracks" || !await confirmExternalRows()) return false;
    const ok = core.appendTracks(result.tracks, {
      mode: "append-missing",
      origin: "external",
    });
    if (ok)
      update("external", {
        message:
          "Missing source tracks added to this draft. The source playlist stays unchanged.",
      });
    return ok;
  }
  function applyList(items: Snapshot[]) {
    if (state.snapshots.form || state.snapshots.confirming !== null) {
      deferredList = items;
      update("snapshots", { loaded: true });
    } else update("snapshots", { items, loaded: true });
  }
  function flushList() {
    if (
      deferredList &&
      !state.snapshots.form &&
      state.snapshots.confirming === null
    ) {
      const items = deferredList;
      deferredList = null;
      update("snapshots", { items, loaded: true });
    }
  }
  async function loadSnapshots() {
    if (!canRead() || waiting("snapshots")) return;
    const ticket = ++listTicket;
    update("snapshots", { busy: true, error: "", message: "" });
    try {
      const items = await client.snapshots();
      if (ticket !== listTicket || !canRead()) return;
      applyList(items);
      if (state.snapshots.deleteUnknown !== null)
        update("snapshots", {
          deleteUnknown: null,
          message: items.some((s) => s.id === state.snapshots.deleteUnknown)
            ? "This snapshot is still listed. You may explicitly choose Delete again."
            : "The snapshot is no longer in this timeline.",
        });
    } catch (e) {
      if (ticket === listTicket) error("snapshots", e);
    } finally {
      if (ticket === listTicket) update("snapshots", { busy: false });
    }
  }
  function showSnapshotForm(form: boolean) {
    update("snapshots", { form, error: "", message: "" });
    if (!form) flushList();
  }
  function setSnapshotDescription(description: string) {
    update("snapshots", { description });
  }
  async function createSnapshot() {
    if (
      state.snapshots.busy ||
      state.snapshots.createUnknown ||
      waiting("snapshots") ||
      !core.permission("snapshot-create").allowed
    )
      return;
    const context = core.getSnapshot().context;
    if (!context) return;
    update("snapshots", { busy: true, error: "", message: "" });
    try {
      const s = await client.createSnapshot(
        context.playlist.name,
        core.getSnapshot().working.map((o) => o.uri),
        state.snapshots.description,
      );
      if (!canRead()) return;
      update("snapshots", {
        form: false,
        description: "",
        message: "Snapshot saved. Spotify is unchanged.",
      });
      const items = [
        s,
        ...state.snapshots.items.filter((x) => x.id !== s.id),
      ] as Snapshot[];
      deferredList = null;
      update("snapshots", { items, loaded: true });
    } catch (e) {
      error("snapshots", e);
      if (isOutcomeUnknown(e))
        update("snapshots", {
          createUnknown: true,
          message:
            "This snapshot may have been saved. Refresh the timeline to inspect it, or explicitly choose to create another snapshot.",
        });
    } finally {
      update("snapshots", { busy: false });
    }
  }
  function allowAnotherSnapshot() {
    if (!core.permission("snapshot-create").allowed) return;
    update("snapshots", {
      createUnknown: false,
      message: "A new snapshot will be created only when you submit again.",
      error: "",
    });
  }
  async function viewSnapshot(id: number) {
    if (!canRead()) return;
    const existing = state.snapshots.details[id];
    if (existing?.busy) return;
    if (existing?.value) {
      update("snapshots", {
        details: {
          ...state.snapshots.details,
          [id]: { ...existing, open: true },
        } as ToolsState["snapshots"]["details"],
      });
      return;
    }
    update("snapshots", {
      details: {
        ...state.snapshots.details,
        [id]: { busy: true, open: true, error: "", value: null },
      } as ToolsState["snapshots"]["details"],
    });
    try {
      const value = await client.snapshot(id);
      if (!canRead()) return;
      update("snapshots", {
        details: {
          ...state.snapshots.details,
          [id]: { busy: false, open: true, error: "", value },
        } as ToolsState["snapshots"]["details"],
      });
    } catch (e) {
      update("snapshots", {
        details: {
          ...state.snapshots.details,
          [id]: { busy: false, open: true, error: message(e), value: null },
        } as ToolsState["snapshots"]["details"],
      });
    }
  }
  function closeSnapshot(id: number) {
    const d = state.snapshots.details[id];
    if (d)
      update("snapshots", {
        details: {
          ...state.snapshots.details,
          [id]: { ...d, open: false },
        } as ToolsState["snapshots"]["details"],
      });
  }
  function confirmingSnapshot(id: number | null) {
    update("snapshots", { confirming: id });
    if (id === null) flushList();
  }
  async function deleteSnapshot(id: number) {
    if (
      state.snapshots.busy ||
      state.snapshots.deleteUnknown === id ||
      waiting("snapshots") ||
      !core.permission("snapshot-delete", String(id)).allowed
    )
      return false;
    update("snapshots", { busy: true, error: "", message: "" });
    try {
      await client.deleteSnapshot(id);
      if (!canRead()) return false;
      deferredList = null;
      update("snapshots", {
        items: state.snapshots.items.filter((s) => s.id !== id) as Snapshot[],
        message: "Snapshot deleted. Spotify is unchanged.",
      });
      return true;
    } catch (e) {
      error("snapshots", e);
      if (isOutcomeUnknown(e))
        update("snapshots", {
          deleteUnknown: id,
          message:
            "The deletion could not be confirmed. Refresh the timeline before doing anything else with this snapshot.",
        });
      return false;
    } finally {
      update("snapshots", { busy: false });
    }
  }
  return {
    core,
    subscribe: (fn: () => void) => {
      listeners.add(fn);
      return () => {
        listeners.delete(fn);
      };
    },
    getSnapshot: () => state,
    initialize,
    loadLocks,
    selectAlgorithm,
    setParameter,
    rememberShuffle,
    forgetShuffle,
    preview,
    toggleLock,
    reviewLocks,
    unlockAll: () => removeLocks("all"),
    removeLock: (lockId: number) => removeLocks({ lockId }),
    setQuery,
    search,
    addTrack,
    setExternalInput,
    loadExternal,
    appendExternal,
    loadSnapshots,
    showSnapshotForm,
    setSnapshotDescription,
    createSnapshot,
    allowAnotherSnapshot,
    viewSnapshot,
    closeSnapshot,
    confirmingSnapshot,
    deleteSnapshot,
    lockFor: (key: string) => lockResolution().byKey[key],
    getLockResolution: () => lockResolution(),
    knownTrack: (uri: string) => allTracks().find((t) => t.uri === uri),
  };
}
export type ToolsController = ReturnType<typeof createToolsController>;
const controllers = new WeakMap<WorkshopController, ToolsController>();
export function getToolsController(core: WorkshopController) {
  let c = controllers.get(core);
  if (!c) {
    c = createToolsController(core);
    controllers.set(core, c);
  }
  return c;
}
