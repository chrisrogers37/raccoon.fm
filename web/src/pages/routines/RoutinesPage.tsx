import { RunConfirmation, RunPreview } from "./RunPreview";
import {
  getAdmissionRegistry,
  spotifyResources,
} from "../../operations/admissions";
import type { Admission } from "../../operations/admissions";
import { canOpenOperation, executionLabel } from "../../operations/domain-evidence";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { Link, useLocation } from "react-router";
import type { ApiClient } from "../../api/client";
import type {
  RoutineHistoryEntry,
  RoutineRow,
  RoutinesContext,
} from "../../api/contracts";
import { ApiRequestError } from "../../api/errors";
import { weekdays } from "./starter-state";
import { formatNextRun, legacyTimingNote, NextRunTime, runTime, scheduledShufflesPaused, timingLine } from "./timingDisplay";
import { useServices, useSession } from "../../auth/SessionProvider";
import type { useProofReadAuthority } from "../../auth/useProofReadAuthority";
import { useAnnouncer } from "../../a11y/Announcer";
import { Button, Select } from "../../components/ui/controls";
import { State } from "../../components/ui/States";
import {
  playlistCues,
  playlistDetail,
  playlistLabel,
} from "../../components/playlist-cue";
import { useConfirm } from "../../components/tasks/ConfirmDialog";
import { useTasks, Workspace } from "../../components/tasks/TaskPanel";
import { useNavigationBlocker } from "../../navigation/NavigationGuard";
import { ExecutionDetails } from "../../components/results/ExecutionDetails";
import { getOperationStore } from "../../operations/store";
import { activityRunHref, originLabel, playlistHoldHref, starterStatus } from "../activity/model";
import { savedShuffle } from "./futureRuns";
import { GraphEditor } from "./GraphEditor";
import { GraphHistoryPanel } from "./GraphHistoryPanel";
import { createRoutineClient } from "./client";
import {
  labels,
  confirmDeletion,
  graphEditMessage,
  graphRunMessage,
  graphTiming,
  repairReview,
  operationLabel,
  playlistPath,
  listDeepLink,
  matchesReviewedShuffle,
  safeAvailableDetail,
} from "./model";
import type { RunReview } from "./model";
import { OperationView } from "./OperationView";
import { RoutineTargetTask } from "./RoutineTargetTask";
import { StarterOffer, StarterSetupLink } from "./StarterOffer";
import { readStarterSession } from "./starter-client";
import {
  HistoricalOperationRestoration,
  OperationRestoration,
  RetainedRestorationTasks,
} from "../../components/results/OperationRestoration";
import "./routines.css";
const observedRuns = new WeakMap<
  object,
  Map<string, { key: string; operationId: number }>
>();
const isRoutineRun = ({ request }: Admission) =>
  request.feature === "routines" && request.expected.kind === "schedule_run";
const runPath = (row: RoutineRow) => `/api/schedules/${row.schedule_id}/run`;
const matchesRun = (claim: Admission, row: RoutineRow) =>
  isRoutineRun(claim) &&
  claim.request.path === runPath(row) &&
  claim.request.expected.target === row.schedule.target_playlist_id;
const runRecordKey = (browserScope: string, row: RoutineRow) =>
  JSON.stringify([browserScope, row.schedule_id, row.schedule.target_playlist_id]);
const inBrowserScope = (value: Admission, browserScope: string) =>
  (value.request.browserScope ?? value.request.starterSessionScope) === browserScope;

type ScopedRunReview = { review: RunReview; starterSessionScope: string | undefined };

class StarterGrantChanged extends Error {}

function isSessionChanged(problem: unknown): boolean {
  return problem instanceof StarterGrantChanged ||
    (problem instanceof ApiRequestError && problem.status === 409 && problem.error.error_code === "session_changed");
}

async function readRunStarterScope(
  api: ApiClient,
  expectedGrant: string | undefined,
) {
  const { scope } = await readStarterSession(api);
  if (expectedGrant !== undefined && scope !== expectedGrant) throw new StarterGrantChanged();
  return scope ?? undefined;
}

function RunTask({
  row,
  actor,
  browserScope,
  grant,
  recheck,
}: {
  row: RoutineRow;
  actor: string;
  browserScope: string;
  grant: string | undefined;
  recheck: () => void;
}) {
  const { api } = useServices(),
    session = useSession(),
    client = useMemo(() => createRoutineClient(api, grant), [api, grant]),
    store = getOperationStore(api, actor),
    admissions = getAdmissionRegistry(api, actor, store),
    entries = useSyncExternalStore(store.subscribe, store.getSnapshot),
    claims = useSyncExternalStore(admissions.subscribe, admissions.getSnapshot),
    [reviewed, setReviewed] = useState<ScopedRunReview | null>(null),
    [error, setError] = useState(""),
    [busy, setBusy] = useState(false),
    recordKey = runRecordKey(browserScope, row),
    [observed, setObserved] = useState(() =>
      observedRuns.get(api)?.get(recordKey),
    ),
    locked = useRef(false),
    requestKey = useRef<string | null>(null),
    read = useRef<Promise<ScopedRunReview> | null>(null);
  const review = reviewed?.review;
  const starterShuffle = !!row.registration.starter_timing && row.schedule.job_type === "shuffle";
  let records = observedRuns.get(api);
  if (!records) {
    records = new Map();
    observedRuns.set(api, records);
  }
  const pendingRun = [...claims.values()].find(
    (value) =>
      (value.status === "unknown" || value.status === "submitting") &&
      inBrowserScope(value, browserScope) &&
      matchesRun(value, row),
  );
  const unknown = pendingRun?.status === "unknown";
  useEffect(() => {
    if (busy || observed || pendingRun) return;
    let active = true;
    read.current ??= (async () => {
      const starterSessionScope = starterShuffle ? await readRunStarterScope(api, grant) : undefined;
      if (starterShuffle && !starterSessionScope) {
        throw new Error("The starter session could not be verified. Check your connection and try again.");
      }
      const context = await client.runReview(row.schedule_id);
      if (starterShuffle && !matchesReviewedShuffle(context, row.schedule_id, row.schedule.target_playlist_id)) {
        throw new Error("This routine changed. Reload Routines before running it.");
      }
      return { review: context, starterSessionScope };
    })();
    void read.current.then(
      (value) => {
        if (active) setReviewed(value);
      },
      (problem) => {
        if (!active) return;
        if (isSessionChanged(problem)) recheck();
        else setError(problem.message);
      },
    );
    return () => {
      active = false;
    };
  }, [api, busy, client, grant, recheck, row.schedule_id, row.schedule.target_playlist_id, observed, pendingRun, starterShuffle]);
  const entry = observed ? entries.get(observed.operationId) : undefined;
  const resources =
    pendingRun?.request.resources ??
    spotifyResources(row.schedule.target_playlist_id, review?.resources ?? []);
  const claim = admissions.conflict(
    resources,
    pendingRun?.request.key,
    browserScope,
  );
  const submit = async () => {
    if (
      locked.current ||
      records.has(recordKey) ||
      claim ||
      (pendingRun && !unknown) ||
      session.status !== "ready" ||
      !session.session.signed_in ||
      session.session.user.id !== actor
    )
      return;
    const scope = review?.review_binding.scope;
    if (!unknown && !scope) return;
    locked.current = true;
    setBusy(true);
    setError("");
    const key =
      pendingRun?.request.key ?? (requestKey.current ??= crypto.randomUUID());
    const observe = (operationId: number) => {
      const value = { key, operationId };
      records.set(recordKey, value);
      setObserved(value);
    };
    try {
      const starterSessionScope = unknown && pendingRun.request.starterSessionScope !== undefined
        ? await readRunStarterScope(api, grant)
        : reviewed?.starterSessionScope;
      if (
        grant !== undefined && unknown && pendingRun.request.starterSessionScope !== undefined &&
        starterSessionScope !== pendingRun.request.starterSessionScope
      ) throw new StarterGrantChanged();
      const reply = unknown
        ? await admissions.retry(
            key,
            actor,
            starterSessionScope,
          )
        : await admissions.submit(
            {
              key,
              feature: "routines",
              browserScope,
              label: `Run routine #${row.schedule_id} · ${row.schedule.target_playlist_name ?? row.schedule.target_playlist_id}`,
              ...(starterSessionScope ? { starterSessionScope } : {}),
              resources,
              path: runPath(row),
              body: {
                encoding: "json",
                value: {
                  reviewed_scope: scope!,
                  ...(starterSessionScope ? { starter_session_scope: starterSessionScope } : {}),
                },
              },
              expected: {
                kind: "schedule_run",
                target: row.schedule.target_playlist_id,
              },
            },
            actor,
          );
      if (reply.status !== "accepted")
        throw Error("The run response did not identify an accepted operation.");
      observe(reply.operation.id);
      store.accept(reply.operation);
    } catch (problem) {
      if (isSessionChanged(problem)) {
        recheck();
        return;
      }
      const retained = admissions.getSnapshot().get(key);
      if (retained?.operationId) observe(retained.operationId);
      setError(
        problem instanceof Error
          ? problem.message
          : "Run could not be accepted.",
      );
    } finally {
      locked.current = false;
      setBusy(false);
    }
  };
  if (
    session.status !== "ready" ||
    !session.session.signed_in ||
    session.session.user.id !== actor
  )
    return (
      <State kind="error" title="Your account changed">
        Close this review and reopen it for the current account.
      </State>
    );
  return (
    <div className="sh-routine-stack">
      <p>
        {operationLabel(row.schedule.job_type)} · Routine #{row.schedule_id}
      </p>
      {!review?.run_once && row.registration.starter_timing && row.registration.next_run_at && (
        <p>Next scheduled run {formatNextRun(
          row.registration.next_run_at,
          row.timing.effective_timezone ?? undefined,
        )}</p>
      )}
      {error && (
        <State kind="error" title="The run needs attention">
          {error}
        </State>
      )}
      {!observed && !unknown && review && (
        <>
          <RunPreview review={review} />
          <p>Review the playlists this routine can read or change.</p>
          <ul>
            {review.resources.map((resource, index) => (
              <li key={index}>
                {resource.resource_name ?? "Playlist name unavailable"} ·{" "}
                {resource.access === "write" ? "May change" : "Read only"}
              </li>
            ))}
          </ul>
        </>
      )}
      {!observed && unknown && (
        <p>
          The request may already be accepted. Checking uses the same request
          key; do not start another run.
        </p>
      )}
      {!observed && (review || pendingRun) && (
        <>
          {claim && (
            <p role="status">
              {admissions.notice(claim)}
            </p>
          )}
          <RunConfirmation
            review={pendingRun ? null : review}
            busy={busy || pendingRun?.status === "submitting"}
            disabled={!!claim}
            onClick={() => void submit()}
          >
            {unknown || !review
              ? "Check the same run request"
              : review.run_once?.order_method === "replace" ? "Rebuild and reorder" : "Run reviewed routine"}
          </RunConfirmation>
        </>
      )}
      {entry?.operation && <OperationView operation={entry.operation} />}
      {entry?.operation && observed && (
        <OperationRestoration
          operation={entry.operation}
          requestKey={observed.key}
          actor={actor}
        />
      )}{" "}
      {entry?.observation === "unavailable" && (
        <>
          <p>
            Observation stopped. The accepted operation may still be running.
          </p>
          <Button variant="secondary" onClick={() => store.observe(entry.id)}>
            Check operation #{entry.id}
          </Button>
        </>
      )}
      {!review && !pendingRun && !entry && !error && (
        <p role="status">Loading run review…</p>
      )}
    </div>
  );
}
/** How a run ended, and when it started. */
function runLabel(run: object, row: RoutineRow) {
  const started = runTime("started_at" in run ? run.started_at : null, row.timing.effective_timezone);
  return [executionLabel(run), started].filter(Boolean).join(" · ");
}
/** Linked routines can't be changed while they run. Activity shows the run. */
const runsNow = (problem: unknown) =>
  problem instanceof ApiRequestError && problem.error.error_code === "linked_run_under_way";
type ProofAuthority = ReturnType<typeof useProofReadAuthority>;
export function RoutinesPage({ authority, owner }: {
  authority: ProofAuthority;
  owner: NonNullable<ProofAuthority["owner"]>;
}) {
  const { actor, grant } = owner;
  const session = useSession();
  const starterPaused = session.status === "ready" && session.session.signed_in &&
    session.session.setup.routine_starter_enabled === false;
  const browserScope = grant ?? owner.key;
  const { api } = useServices(),
    client = useMemo(() => createRoutineClient(api, grant), [api, grant]),
    store = getOperationStore(api, actor),
    admissions = getAdmissionRegistry(api, actor, store),
    entries = useSyncExternalStore(store.subscribe, store.getSnapshot),
    claims = useSyncExternalStore(admissions.subscribe, admissions.getSnapshot),
    tasks = useTasks(),
    { confirm, choose } = useConfirm(),
    announce = useAnnouncer(),
    location = useLocation();
  const { signal, recheck } = authority;
  const preferredRoutine = useMemo(() => {
    try {
      return listDeepLink(location.search, location.hash);
    } catch {
      // The navigation effect displays the invalid-link message.
      return null;
    }
  }, [location.search, location.hash]);
  const [read, setRead] = useState<{ scope: AbortSignal; context: RoutinesContext; stale?: boolean }>(),
    [problem, setProblem] = useState<{ scope: AbortSignal; message: string; running?: boolean }>(),
    [playlist, setPlaylist] = useState(""),
    [kind, setKind] = useState(""),
    [weekday, setWeekday] = useState(""),
    [state, setState] = useState(""),
    [createTarget, setCreateTarget] = useState(""),
    [pending, setPending] = useState(new Set<number>()),
    [historyPage, setHistoryPage] = useState<{
      scope: AbortSignal; rows: Record<number, RoutineHistoryEntry[] | null>;
    }>(),
    [openHistory, setOpenHistory] = useState(new Set<number>()),
    [latestRead, setLatestRead] = useState<{ scope: AbortSignal; results: Record<string, unknown> }>();
  const listRequest = useRef<symbol | null>(null),
    latestRequest = useRef<symbol | null>(null),
    historyRequests = useRef<{
      scope: AbortSignal;
      ids: Set<number>;
    } | null>(null),
    inflight = useRef(new Set<number>()),
    heading = useRef<HTMLHeadingElement>(null);
  const context = signal && read?.scope === signal ? read.context : null;
  const error = signal && problem?.scope === signal ? problem.message : "";
  const histories = signal && historyPage?.scope === signal ? historyPage.rows : {};
  const latest = signal && latestRead?.scope === signal ? latestRead.results : {};
  const scopedClaims = [...claims.values()].filter((claim) => inBrowserScope(claim, browserScope));
  const ownedOperations = new Set(scopedClaims.map((claim) => claim.operationId));
  const unknownRuns = scopedClaims.filter(
    (claim) => claim.status === "unknown" && isRoutineRun(claim),
  );
  useNavigationBlocker(
    "routines-unconfirmed-run",
    !!actor && unknownRuns.length > 0,
    "A run request is unconfirmed. Its original request and result are retained only in this document. Leave this page?",
  );
  async function refresh() {
    if (!signal || signal.aborted) {
      authority.recheck();
      return;
    }
    setHistoryPage(undefined);
    historyRequests.current = null;
    setOpenHistory(new Set());
    setProblem(undefined);
    void readLatest(signal);
    await readList(signal);
  }
  const readLatest = useCallback(async (scope: AbortSignal) => {
    const request = Symbol();
    latestRequest.current = request;
    const isCurrent = () => latestRequest.current === request && !scope.aborted;
    await client.latest(scope).then(
      (reply) => {
        if (isCurrent()) setLatestRead({ scope, results: reply.results });
      },
      (problem) => {
        if (!isCurrent()) return;
        if (isSessionChanged(problem)) recheck();
        else setLatestRead(undefined);
      },
    );
  }, [client, recheck]);
  const readList = useCallback(async (scope: AbortSignal) => {
    const request = Symbol();
    listRequest.current = request;
    const isCurrent = () => listRequest.current === request && !scope.aborted;
    await client.list(preferredRoutine, scope).then(
      (value) => {
        if (isCurrent()) {
          setRead({ scope, context: value });
          setCreateTarget((old) => value.playlists.some((item) => item.id === old) ? old : value.playlists[0]?.id ?? "");
          setProblem(undefined);
        }
      },
      (problem) => {
        if (!isCurrent()) return;
        if (isSessionChanged(problem)) recheck();
        else {
          setRead((old) => old?.scope === scope ? { ...old, stale: true } : old);
          setProblem({ scope, message: problem.message });
        }
      },
    );
  }, [client, preferredRoutine, recheck]);
  useEffect(() => {
    if (!signal) return;
    void readList(signal);
    void readLatest(signal);
    return () => {
      listRequest.current = null;
      latestRequest.current = null;
    };
  }, [readLatest, readList, signal]);
  useEffect(() => {
    document.title = "Routines · raccoon.fm";
    heading.current?.focus();
  }, []);
  useEffect(() => {
    if (!context || !signal) return;
    try {
      const wanted = listDeepLink(location.search, location.hash);
      if (!wanted) return;
      const row = context.routines.find(
        (value) => value.schedule_id === wanted,
      );
      if (!row) {
        setProblem({ scope: signal, message: "This exact routine is unavailable." });
        return;
      }
      document.getElementById(`routine-${wanted}-title`)?.focus();
      if (new URLSearchParams(location.search).get("view") === "history") {
        setOpenHistory((old) => new Set([...old, wanted]));
      }
    } catch (problem) {
      setProblem({ scope: signal, message: (problem as Error).message });
    }
  }, [context, location.hash, location.search, signal]);
  useEffect(() => {
    if (!signal || !context) return;
    if (historyRequests.current?.scope !== signal)
      historyRequests.current = { scope: signal, ids: new Set() };
    const requests = historyRequests.current;
    for (const id of openHistory) {
      if (requests.ids.has(id) || !context.routines.some((row) => row.schedule_id === id)) continue;
      requests.ids.add(id);
      function save(rows: RoutineHistoryEntry[] | null) {
        if (requests.scope.aborted || historyRequests.current !== requests) return;
        setHistoryPage((old) => ({
          scope: requests.scope,
          rows: { ...(old?.scope === requests.scope ? old.rows : {}), [id]: rows },
        }));
      }
      void client.history(id, signal).then(save, (problem) => {
        if (signal.aborted || historyRequests.current !== requests) return;
        if (isSessionChanged(problem)) recheck();
        else save(null);
      });
    }
  }, [client, context, openHistory, recheck, signal]);
  const rows =
    context?.routines.filter(
      (row) =>
        (!playlist || row.schedule.target_playlist_id === playlist) &&
        (!kind || row.schedule.job_type === kind) &&
        (!weekday || (row.weekdays?.some((day) => day === weekday) ?? true)) &&
        (!state || row.state === state),
    ) ?? [];
  const cues = playlistCues(context?.playlists ?? []);
  const detailState = (id: string) => ({
    playlistDetail: playlistDetail(
      context?.playlists.find((value) => value.id === id),
      cues,
    ),
  });
  useEffect(() => {
    if (context)
      announce(
        `${rows.length} of ${context.routines.length} routines shown.`,
        `routine-filter-${playlist}-${kind}-${weekday}-${state}-${context.routines.length}`,
      );
  }, [playlist, kind, weekday, state, context, rows.length, announce]);
  async function stateAction(row: RoutineRow) {
    if (!signal || signal.aborted || inflight.current.has(row.schedule_id)) return;
    inflight.current.add(row.schedule_id);
    setPending(new Set(inflight.current));
    try {
      const changed = await client.state(
        row.schedule_id,
        !row.schedule.is_enabled,
        row.schedule_revision,
      );
      if (signal.aborted) return;
      if (changed.schedule_id !== row.schedule_id)
        throw Error("The response names a different routine.");
      const proofList = row.starter_progress && !changed.starter_progress
        ? await client.list(row.schedule_id, signal).catch((problem) => {
            if (!signal.aborted && isSessionChanged(problem)) recheck();
            return null;
          })
        : null;
      if (signal.aborted) return;
      const updated = proofList?.routines.find((item) => item.schedule_id === row.schedule_id) ??
        // Only the list brings the weekdays.
        { ...changed, ...(row.graph && !changed.graph && { graph: row.graph }),
          ...(row.weekdays && { weekdays: row.weekdays }) };
      setRead((old) =>
        old?.scope === signal
          ? {
              ...old,
              context: {
                ...old.context,
                routines: old.context.routines.map((item) =>
                  item.schedule_id === row.schedule_id ? updated : item,
                ),
              },
            }
          : old,
      );
      if (row.graph) await readList(signal);
      if (signal.aborted) return;
      announce(
        `${changed.state_label} routine #${changed.schedule_id}.`,
        crypto.randomUUID(),
      );
    } catch (problem) {
      if (signal.aborted) return;
      setProblem({ scope: signal, message: problem instanceof Error
        ? problem.message : "The state change could not be confirmed. Reload routines." });
    } finally {
      inflight.current.delete(row.schedule_id);
      setPending(new Set(inflight.current));
    }
  }
  async function remove(row: RoutineRow) {
    if (!signal || signal.aborted || inflight.current.has(row.schedule_id)) return;
    const accepted = await confirmDeletion({ confirm, choose }, row, context?.routines ?? []);
    if (!accepted || signal.aborted) return;
    inflight.current.add(row.schedule_id);
    setPending(new Set(inflight.current));
    try {
      await client.remove(row, accepted.linked);
      if (signal.aborted) return;
      setRead((old) =>
        old?.scope === signal
          ? {
              ...old,
              context: {
                ...old.context,
                routines: old.context.routines.filter(
                  (item) => item.schedule_id !== row.schedule_id,
                ),
              },
            }
          : old,
      );
      if (row.graph) await readList(signal);
      if (signal.aborted) return;
      heading.current?.focus();
      announce(accepted.linked === "delete_all" ? "All linked routines deleted."
        : `Routine #${row.schedule_id} deleted.`, crypto.randomUUID());
    } catch (problem) {
      if (signal.aborted) return;
      setProblem({ scope: signal, running: runsNow(problem), message: problem instanceof Error
        ? problem.message : "Deletion could not be confirmed. Reload routines." });
    } finally {
      inflight.current.delete(row.schedule_id);
      setPending(new Set(inflight.current));
    }
  }
  async function closeLinks(row: RoutineRow) {
    if (!signal || signal.aborted || inflight.current.has(row.schedule_id)) return;
    const { routines, ...review } = repairReview(row, context?.routines ?? []);
    const details = (
      <ol className="sh-linked-now" id="linked-now">
        {routines.map(({ id, name, does }) => (
          <li key={id}><strong>{name}</strong>{does.map((step, index) => <span key={index}> {step}</span>)}</li>
        ))}
      </ol>
    );
    if (!(await confirm({ ...review, details, describedBy: "linked-now" })) || signal.aborted) return;
    inflight.current.add(row.schedule_id);
    setPending(new Set(inflight.current));
    try {
      await client.closeLinks(row);
      if (signal.aborted) return;
      await readList(signal);
      if (signal.aborted) return;
      heading.current?.focus();
      announce("The linked routines go on.", crypto.randomUUID());
    } catch (problem) {
      if (signal.aborted) return;
      setProblem({ scope: signal, running: runsNow(problem), message: problem instanceof Error
        ? problem.message : "The change could not be confirmed. Reload routines." });
    } finally {
      inflight.current.delete(row.schedule_id);
      setPending(new Set(inflight.current));
    }
  }
  function history(row: RoutineRow) {
    const id = row.schedule_id;
    setOpenHistory((old) => {
      const value = new Set(old);
      value.has(id) ? value.delete(id) : value.add(id);
      return value;
    });
  }
  return (
    <div className="sh-container sh-routines-page">
      <header className="sh-routine-header">
        <div>
          <p className="sh-eyebrow">Your listening, on a rhythm</p>
          <h1 className="sh-heading" tabIndex={-1} ref={heading}>
            Routines
          </h1>
          <p className="sh-text-muted">
            Exact routines. Shared playlist settings. Every run accounted for.
          </p>
        </div>
        <Button variant="secondary" onClick={refresh}>
          Reload routines
        </Button>
      </header>
      <Workspace hideTasks={!context}>
        {context && <RetainedRestorationTasks />}
        {authority.failed && (
          <State kind="error" title="Routines access could not be checked">
            Reload routines to try again.
          </State>
        )}
        {signal && error && (
          <State kind="error" title="Routines need attention">
            {error}
            {problem?.running && <>{" "}<Link to="/activity">Open Activity</Link></>}
          </State>
        )}
        {signal && <GraphEditor key={browserScope} playlists={error ? [] : context?.playlists ?? []}
          grant={grant} signal={signal} onSaved={refresh} recheck={recheck} />}
        {!context && !authority.failed && (!signal || !error) ? (
          <State kind="loading" title="Loading routines" />
        ) : (
          context && (
            <>
              <section
                className="sh-routine-create"
                aria-label="Create a routine"
              >
                <div>
                  <label htmlFor="routine-new-playlist">Playlist</label>
                  <Select
                    id="routine-new-playlist"
                    value={createTarget}
                    onChange={(event) =>
                      setCreateTarget(event.currentTarget.value)
                    }
                  >
                    {context.playlists.map((value) => (
                      <option value={value.id} key={value.id}>
                        {playlistLabel(value, cues)}
                      </option>
                    ))}
                  </Select>
                </div>
                {createTarget ? (
                  <Link
                    className="sh-button"
                    to={`${playlistPath(createTarget)}/routines/new?origin=routines`}
                    state={detailState(createTarget)}
                  >
                    Create routine
                  </Link>
                ) : (
                  <Link className="sh-button-secondary" to="/library">
                    Choose a playlist in Library
                  </Link>
                )}
                {context.routines.length > 0 && <StarterSetupLink surface="routines" />}
              </section>
              {context.routines.length > 0 && (
                <div className="sh-routine-filters">
                  <div>
                    <label htmlFor="routine-playlist-filter">Playlist</label>
                    <Select
                      id="routine-playlist-filter"
                      value={playlist}
                      onChange={(event) => setPlaylist(event.currentTarget.value)}
                    >
                      <option value="">All playlists</option>
                      {context.playlists.map((value) => (
                        <option value={value.id} key={value.id}>
                          {playlistLabel(value, cues)}
                        </option>
                      ))}
                    </Select>
                  </div>
                  <div>
                    <label htmlFor="routine-type-filter">Operation</label>
                    <Select
                      id="routine-type-filter"
                      value={kind}
                      onChange={(event) => setKind(event.currentTarget.value)}
                    >
                      <option value="">All operations</option>
                      {Object.entries(labels).map(([value, label]) => (
                        <option value={value} key={value}>
                          {label}
                        </option>
                      ))}
                    </Select>
                  </div>
                  <div>
                    <label htmlFor="routine-weekday-filter">Weekday</label>
                    <Select
                      id="routine-weekday-filter"
                      value={weekday}
                      onChange={(event) => setWeekday(event.currentTarget.value)}
                    >
                      <option value="">All days</option>
                      {weekdays.map(([value, label]) => (
                        <option value={value} key={value}>
                          {label}
                        </option>
                      ))}
                    </Select>
                  </div>
                  <div>
                    <label htmlFor="routine-state-filter">State</label>
                    <Select
                      id="routine-state-filter"
                      value={state}
                      onChange={(event) => setState(event.currentTarget.value)}
                    >
                      <option value="">All states</option>
                      <option value="active">Active</option>
                      <option value="paused">Paused</option>
                      <option value="workspace_paused">Workspace paused</option>
                      <option value="needs_attention">Needs attention</option>
                    </Select>
                  </div>
                </div>
              )}
              <p className="sh-caption sh-text-muted">
                {rows.length} of {context.routines.length} routines shown
              </p>
              {!rows.length && (
                <State
                  kind="empty"
                  title={
                    context.routines.length
                      ? "No routines match these filters"
                      : "No routines yet"
                  }
                >
                  {!context.routines.length ? (
                    <StarterOffer surface="routines" />
                  ) : "Change the filters to see more routines."}
                </State>
              )}
              <div className="sh-routine-list">
                {rows.map((row) => {
                  const starterTiming = row.registration.starter_timing;
                  const shuffle = savedShuffle(row);
                  const starterProgress = grant ? row.starter_progress : undefined;
                  const zone = starterTiming ? row.timing.effective_timezone ?? undefined : undefined;
                  const bound = Boolean(row.schedule.target_playlist_id),
                    current = [...entries.values()]
                      .filter((value) =>
                        ownedOperations.has(value.id) && value.operation?.targets.includes(
                          row.schedule.target_playlist_id,
                        ),
                      )
                      .sort((a, b) => b.id - a.id)[0],
                    restoredCurrent =
                      current &&
                      [...claims.values()].some(
                        (entry) =>
                          entry.operationId === current.id &&
                          entry.resolution?.kind === "restored" &&
                          Number.isSafeInteger(entry.resolution.operationId) &&
                          entry.resolution.operationId > 0,
                      ),
                    blocked =
                      current?.operation &&
                      !restoredCurrent &&
                      [
                        "queued",
                        "running",
                        "compensating",
                        "needs_attention",
                      ].includes(current.operation.state),
                    ownUnknown = unknownRuns.find((claim) =>
                      matchesRun(claim, row),
                    ),
                    sharedClaim = admissions.conflict(
                      ownUnknown?.request.resources ??
                        spotifyResources(row.schedule.target_playlist_id),
                      ownUnknown?.request.key,
                      browserScope,
                    ),
                    uncertain = unknownRuns.some(
                      (claim) =>
                        claim.request.expected.target === row.schedule.target_playlist_id,
                    ),
                    latestRecord = latest[String(row.schedule_id)],
                    description = `routine-${row.schedule_id}-title`,
                    graphRestrictions = `routine-${row.schedule_id}-graph-restrictions`,
                    graphRunBlocked = row.graph?.role === "linked";
                  return (
                    <article
                      className="sh-routine-card"
                      id={`routine-${row.schedule_id}`}
                      key={row.schedule_id}
                    >
                      <div className="sh-routine-card-heading">
                        <h2
                          className="sh-routine-title"
                          id={description}
                          tabIndex={-1}
                        >
                          {bound
                            ? row.schedule.target_playlist_name ?? "Playlist name unavailable"
                            : "No playlist selected"}
                        </h2>
                        <span className="sh-badge">{row.state_label}</span>
                      </div>
                      <p>
                        {operationLabel(row.definition.job_type)} · Routine #
                        {row.schedule_id}
                      </p>
                      {shuffle && <p>{shuffle} Locked songs stay in place.</p>}
                      {row.graph?.role !== "linked" && (
                        <>
                          <p className="sh-text-muted">{timingLine(row.timing, "Timezone unavailable")}</p>
                          {row.timing.legacy && <p>{legacyTimingNote(row.timing)}</p>}
                        </>
                      )}
                      {row.graph && <p className="sh-text-muted">{graphTiming(row.graph)}</p>}
                      {row.graph?.reason_label && <p className="sh-caption">{row.graph.reason_label}</p>}
                      {row.graph?.close_intent && (
                        <Button variant="secondary" busy={pending.has(row.schedule_id)} aria-describedby={description}
                          onClick={() => void closeLinks(row)}>
                          Let them go on
                        </Button>
                      )}
                      {row.graph && (
                        <div id={graphRestrictions} className="sh-caption">
                          <p>{graphEditMessage}</p>
                          {graphRunBlocked && <p>{graphRunMessage}</p>}
                          {signal && <GraphHistoryPanel
                            client={client}
                            scheduleId={row.schedule_id}
                            signal={signal}
                            onError={(error) => { if (isSessionChanged(error)) recheck(); }}
                          />}
                        </div>
                      )}
                      {row.state === "workspace_paused" ? (
                        <p className="sh-caption">
                          Enabled for when the workspace resumes.{" "}
                          <Link to="/settings">Workspace settings</Link>
                        </p>
                      ) : bound && starterTiming && starterPaused && row.schedule.is_enabled ? (
                        <p className="sh-caption">{scheduledShufflesPaused}</p>
                      ) : bound && row.graph?.role !== "linked" && !row.graph?.reason &&
                        (!starterProgress || row.registration.next_run_at || row.state === "paused") && (
                        <NextRunTime row={row} stale={!!read?.stale} className="sh-caption" />
                      )}
                      {shuffle && row.state === "active" && (
                        <p className="sh-caption">A busy playlist can delay or skip a run.</p>
                      )}
                      {row.state !== "paused" && row.state !== "workspace_paused" && starterTiming?.state === "missed" && (
                        <p className="sh-caption">
                          A scheduled run was missed{starterTiming.scheduled_for
                            ? ` (${formatNextRun(starterTiming.scheduled_for, zone)})` : ""}.
                        </p>
                      )}
                      {starterProgress ? (
                        <p>
                          {starterStatus(starterProgress.state, starterProgress.changed_positions)}
                          {starterProgress.execution_id !== null && (
                            <>{" "}<Link className="sh-routine-proof-link" to={activityRunHref(starterProgress.execution_id)}>
                              {starterProgress.state === "delayed" ? "View last recorded run" : "View scheduled run"} #{starterProgress.execution_id}
                            </Link></>
                          )}
                        </p>
                      ) : starterTiming ? (
                        <p>
                          {!grant || row.schedule_id === preferredRoutine ? starterStatus("unavailable") : (
                            <Link
                              className="sh-routine-proof-link"
                              to={`/routines?routine_id=${row.schedule_id}`}
                              aria-describedby={description}
                            >
                              Check scheduled result
                            </Link>
                          )}
                        </p>
                      ) : latestRecord === null ? (
                        <p>Never run.</p>
                      ) : latestRecord && typeof latestRecord === "object" ? (
                        <p>
                          Last run:{" "}
                          {runLabel(latestRecord, row)}
                        </p>
                      ) : (
                        <p>Latest result unavailable.</p>
                      )}
                      {uncertain && (
                        <p className="sh-routine-warning">
                          A run request for this playlist is unconfirmed. Check
                          that exact request before editing, deleting or
                          starting another run.
                        </p>
                      )}
                      {blocked && (
                        <p className="sh-routine-warning">
                          Operation #{current.id}{" "}
                          {current.operation?.state.replaceAll("_", " ")}. Run,
                          edit and delete require its result to be resolved.
                          Pause and Resume remain available.
                        </p>
                      )}
                      <div className="sh-routine-actions">
                        {row.graph ? (
                          <Button variant="secondary" disabled aria-describedby={graphRestrictions}>
                            Edit this routine
                          </Button>
                        ) : !bound ? (
                          <Button
                            variant="secondary"
                            aria-describedby={description}
                            onClick={(event) => {
                              const saveStatus = { current: "idle" } as {
                                current: "idle" | "saving" | "unknown";
                              };
                              void tasks.openTask({
                                id: `target-${row.schedule_id}`,
                                title: `Choose a playlist for routine #${row.schedule_id}`,
                                trigger: event.currentTarget,
                                fallback: heading.current,
                                beforeClose: () => {
                                  if (saveStatus.current === "unknown")
                                    return confirm({
                                      title: "Leave this routine?",
                                      message: "The playlist save may already be accepted. Reload routines to check.",
                                      confirmLabel: "Leave routine",
                                    });
                                  return saveStatus.current !== "saving";
                                },
                                content: (
                                  <RoutineTargetTask
                                    row={row}
                                    playlists={context.playlists}
                                    client={client}
                                    actor={actor}
                                    saveStatus={saveStatus}
                                    onSaved={refresh}
                                  />
                                ),
                              });
                            }}
                          >
                            Edit this routine
                          </Button>
                        ) : !blocked && !uncertain ? (
                          <Link
                            aria-describedby={description}
                            className="sh-button-secondary"
                            to={`${playlistPath(row.schedule.target_playlist_id)}/routines/new?schedule_id=${row.schedule_id}&origin=routines`}
                            state={detailState(row.schedule.target_playlist_id)}
                          >
                            Edit this routine
                          </Link>
                        ) : (
                          <Button
                            variant="secondary"
                            disabled
                            aria-describedby={description}
                          >
                            Edit this routine
                          </Button>
                        )}
                        <Button
                          variant="secondary"
                          aria-describedby={description}
                          busy={pending.has(row.schedule_id)}
                          disabled={!bound}
                          onClick={() => void stateAction(row)}
                        >
                          {row.schedule.is_enabled ? "Pause" : "Resume"}
                        </Button>
                        {sharedClaim && (
                          <p role="status">
                            {admissions.notice(sharedClaim)}
                          </p>
                        )}
                        <Button
                          variant="secondary"
                          aria-describedby={graphRunBlocked ? graphRestrictions : description}
                          disabled={
                            graphRunBlocked ||
                            !bound ||
                            !!blocked ||
                            (!!uncertain && !ownUnknown) ||
                            !!sharedClaim
                          }
                          onClick={(event) => {
                            const records = observedRuns.get(api);
                            const recordKey = runRecordKey(browserScope, row);
                            const remembered = records?.get(recordKey);
                            if (
                              remembered?.operationId &&
                              entries.get(remembered.operationId)
                                ?.observation === "settled"
                            )
                              records?.delete(recordKey);
                            void tasks.openTask({
                              id: `run-${row.schedule_id}`,
                              title: `Run routine #${row.schedule_id}`,
                              trigger: event.currentTarget,
                              fallback: heading.current,
                              content: <RunTask row={row} actor={actor} browserScope={browserScope}
                                grant={grant} recheck={recheck} />,
                            });
                          }}
                        >
                          {ownUnknown
                            ? "Check run request"
                            : starterTiming && row.schedule.job_type === "shuffle"
                              ? "Shuffle now"
                              : "Run now"}
                        </Button>
                        <Button
                          variant="secondary"
                          aria-describedby={description}
                          aria-expanded={openHistory.has(row.schedule_id)}
                          aria-controls={`routine-${row.schedule_id}-history`}
                          onClick={() => void history(row)}
                        >
                          History
                        </Button>
                        <Button
                          variant="danger"
                          aria-describedby={description}
                          disabled={!!blocked || !!uncertain}
                          busy={pending.has(row.schedule_id)}
                          onClick={() => void remove(row)}
                        >
                          Delete routine
                        </Button>
                      </div>
                      {current?.operation && (
                        <>
                          <OperationView operation={current.operation} />
                          {scopedClaims
                            .filter(
                              (a) =>
                                a.relation === "original" &&
                                a.operationId === current.id,
                            )
                            .slice(0, 1)
                            .map((a) => (
                              <OperationRestoration
                                key={a.request.key}
                                operation={current.operation!}
                                requestKey={a.request.key}
                                actor={actor}
                              />
                            ))}
                        </>
                      )}
                      <div
                        id={`routine-${row.schedule_id}-history`}
                        hidden={!openHistory.has(row.schedule_id)}
                      >
                        {histories[row.schedule_id] === undefined ? (
                          <p role="status">Loading recent history…</p>
                        ) : histories[row.schedule_id] === null ? (
                          <p>
                            History unavailable. Close and reload routines to
                            try again.
                          </p>
                        ) : histories[row.schedule_id]?.length === 0 ? (
                          <p>No executions yet.</p>
                        ) : (
                          histories[row.schedule_id]?.map((run) => {
                            const detail = safeAvailableDetail(
                                run.result_detail,
                                run.id,
                              ),
                              origin = run.triggered_by;
                            return (
                              <section
                                className="sh-routine-history-row"
                                key={run.id}
                              >
                                <h3>
                                  Run #{run.id} · {run.scheduled_skip ? executionLabel(run) : runLabel(run, row)}
                                </h3>
                                <p>
                                  {originLabel(
                                    origin === "manual" ||
                                      origin === "scheduler"
                                      ? origin
                                      : null,
                                  )}
                                </p>
                                {run.scheduled_skip ? (
                                  <p>
                                    {run.scheduled_skip.reason} Scheduled for{" "}
                                    <time dateTime={run.scheduled_skip.scheduled_for}>
                                      {runTime(run.scheduled_skip.scheduled_for, row.timing.effective_timezone) ??
                                        run.scheduled_skip.scheduled_for}
                                    </time>
                                  </p>
                                ) : detail ? (
                                  <ExecutionDetails detail={detail} />
                                ) : (
                                  <p>
                                    Step details unavailable. No verified result
                                    is inferred.
                                  </p>
                                )}
                                {run.held_playlist_id && (
                                  <p>
                                    <Link className="sh-routine-proof-link" to={playlistHoldHref(run.held_playlist_id)}>
                                      Review playlist hold
                                    </Link>
                                  </p>
                                )}
                                {canOpenOperation(run) && (
                                  <HistoricalOperationRestoration
                                    operationId={run.id}
                                    actor={actor}
                                  />
                                )}
                              </section>
                            );
                          })
                        )}
                      </div>
                    </article>
                  );
                })}
              </div>
            </>
          )
        )}
      </Workspace>
    </div>
  );
}
