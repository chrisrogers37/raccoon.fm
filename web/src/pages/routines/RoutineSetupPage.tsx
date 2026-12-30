import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router";
import type { JobType, RoutineDefinition, RoutineRow } from "../../api/contracts";
import { useServices, useSession } from "../../auth/SessionProvider";
import { ConflictError, isOutcomeUnknown, ProtocolError } from "../../api/errors";
import { useAnnouncer } from "../../a11y/Announcer";
import { ROUTINE_CONTINUATION_KEY as CONTINUATION_KEY } from "../../auth/browser-storage";
import {
  Button,
  Field,
  Input,
  Select,
  Toggle,
} from "../../components/ui/controls";
import { State } from "../../components/ui/States";
import { useNavigationBlocker } from "../../navigation/NavigationGuard";
import { CheckRuns } from "./CheckRuns";
import { createRoutineClient } from "./client";
import {
  activationBody,
  changeTimingKind,
  countInputs,
  draftFromRow,
  graphEditMessage,
  labels,
  operationLabel,
  makeContinuation,
  newRoutineDraft,
  parseNavigation,
  playlistPath,
  readContinuation,
  stateLabels,
} from "./model";
import type {
  ActivationReply,
  GuidedContext,
  ReviewRequest,
  RoutineDraft,
  RoutineReview,
} from "./model";
import { basicShuffle, intervals, sameRules, scheduleLabel, weekdays } from "./futureRuns";
import { NextRunTime, scheduledShufflesPaused } from "./timingDisplay";
import { readStarterReceipt } from "./starter-client";
import { pendingEdit, rememberEdit } from "./starter-state";
import "./routines.css";
export { CONTINUATION_KEY };

function routineChanged(problem: unknown) {
  return problem instanceof ConflictError && problem.error.error_code === "routine_changed";
}

function RunRules({ saved, proposed }: { saved: RoutineRow; proposed?: RoutineDefinition }) {
  const definition = proposed ?? saved.definition;
  const shuffle = basicShuffle(definition);
  return (
    <div className="sh-routine-rule">
      <h3>{proposed ? "After saving" : "Currently saved"}</h3>
      <p>{scheduleLabel(definition, saved)}</p>
      {shuffle ? <p>{shuffle}</p> : (
        <>
          <p>{operationLabel(definition.job_type)}{definition.algorithm_name && " · " + definition.algorithm_name}</p>
          {Object.entries(definition.algorithm_params).map(([name, value]) => (
            <p key={name}>{name.replaceAll("_", " ")} · {String(value)}</p>
          ))}
        </>
      )}
    </div>
  );
}

export function RoutineSetupPage() {
  const location = useLocation();
  return <RoutineEditor key={location.pathname + location.search} />;
}

function RoutineEditor() {
  const { playlistId = "" } = useParams(),
    location = useLocation(),
    navigate = useNavigate(),
    { api } = useServices(),
    session = useSession(),
    announce = useAnnouncer(),
    client = useMemo(() => createRoutineClient(api), [api]);
  const owner = session.status === "ready" && session.session.signed_in ? session.session : null;
  const actor = owner?.user.id ?? "";
  const identity = JSON.stringify([actor, owner?.workspace.id, owner?.setup.spotify_grant_scope]);
  const loadedIdentity = useRef(identity);
  const editScope = (id: number) => JSON.stringify([actor, owner?.workspace.id, playlistId, id]);
  const [receipt, setReceipt] = useState<"accepted_current" | "accepted_deleted" | null>(null);
  const [unresolvedKey, setUnresolvedKey] = useState<string | null>(null);
  const [temporary, setTemporary] = useState(false);
  const reviewHeading = useRef<HTMLHeadingElement>(null);
  const navigation = useMemo(() => {
    try {
      return parseNavigation(location.search);
    } catch {
      return null;
    }
  }, [location.search]);
  const [context, setContext] = useState<GuidedContext | null>(null),
    [draft, setDraft] = useState<RoutineDraft>(newRoutineDraft),
    [selected, setSelected] = useState<number | null>(
      navigation?.scheduleId ?? null,
    ),
    [revision, setRevision] = useState<string | null>(null),
    [createAnother, setCreateAnother] = useState(false),
    [timingDirty, setTimingDirty] = useState(false),
    [dirty, setDirty] = useState(false),
    [review, setReview] = useState<RoutineReview | null>(null),
    [reviewRequest, setReviewRequest] = useState<ReviewRequest | null>(null),
    [accepted, setAccepted] = useState<ActivationReply | null>(null),
    [error, setError] = useState(""),
    [busy, setBusy] = useState(false),
    [unknown, setUnknown] = useState(() => !!navigation?.scheduleId && !!pendingEdit(editScope(navigation.scheduleId))),
    [stale, setStale] = useState(false),
    [handoff, setHandoff] = useState("");
  const request = useRef<ReturnType<typeof activationBody> | null>(null),
    inflight = useRef(false),
    read = useRef<Promise<GuidedContext> | null>(null),
    heading = useRef<HTMLHeadingElement>(null),
    requestKey = useRef(crypto.randomUUID());
  useNavigationBlocker(
    `routine-${playlistId}`,
    dirty,
    unknown && selected
      ? "This save is still unconfirmed. Leaving won’t cancel it."
      : "Your unsaved routine changes will be lost.",
  );
  const query = navigation
    ? `?origin=${navigation.origin}${navigation.scheduleId ? `&schedule_id=${navigation.scheduleId}` : ""}`
    : "";
  const choose = (row: RoutineRow) => {
    const pending = pendingEdit(editScope(row.schedule_id));
    setUnknown(!!pending);
    setUnresolvedKey(null);
    setError("");
    setSelected(row.schedule_id);
    setRevision(row.schedule_revision);
    setDraft(draftFromRow(row));
    setCreateAnother(false);
    setTimingDirty(false);
    setReview(null);
    setReviewRequest(null);
    setStale(false);
    setDirty(false);
    request.current = null;
    requestKey.current = crypto.randomUUID();
  };
  useEffect(() => {
    if (!navigation || !playlistId || identity !== loadedIdentity.current) return;
    let active = true;
    const initial = read.current ??= client.guided(playlistId, query);
    void initial.then(
      (value) => {
        if (!active || read.current !== initial) return;
        let continuation = null;
        try {
          continuation = readContinuation(
            sessionStorage.getItem(CONTINUATION_KEY),
            actor,
            playlistId,
          );
        } catch {
          /* Storage is optional. */
        }
        // An old playlist-setup return must never replace an explicitly requested sibling.
        const wanted = navigation.scheduleId;
        const row = value.routines.find((item) => item.schedule_id === wanted);
        if (wanted && (!row || row.definition.target_playlist_id !== playlistId)) {
          setError("This exact routine is unavailable.");
          return;
        }
        setContext(value);
        if (row && pendingEdit(editScope(row.schedule_id))) {
          choose(row);
        } else if (continuation && continuation.scheduleId === wanted) {
          setSelected(continuation.scheduleId);
          setRevision(continuation.revision);
          setDraft(continuation.draft);
          setTimingDirty(continuation.timingDirty === true);
          setDirty(true);
          setStale(!!row && row.schedule_revision !== continuation.revision);
          setCreateAnother(continuation.scheduleId === null);
          setError(
            "Playlist settings may have changed. Review the routine again before saving.",
          );
          try {
            sessionStorage.removeItem(CONTINUATION_KEY);
          } catch {
            /* Optional storage. */
          }
        } else if (row) choose(row);
      },
      (problem) => {
        if (active && read.current === initial) setError(problem.message);
      },
    );
    return () => {
      active = false;
    };
  }, [client, playlistId, query, actor, identity, navigation]);
  useEffect(() => {
    document.title = selected
      ? `Edit routine #${selected} · raccoon.fm`
      : "Create routine · raccoon.fm";
    heading.current?.focus();
  }, [selected]);
  useEffect(() => {
    if (!handoff) return;
    void navigate(handoff, { state: location.state });
  }, [handoff, location.state, navigate]);
  useEffect(() => {
    if (review && selected) {
      reviewHeading.current?.focus({ preventScroll: true });
      reviewHeading.current?.scrollIntoView({ block: "start" });
    }
  }, [review, selected]);
  function edit(next: Partial<RoutineDraft>) {
    setDraft((old) => ({ ...old, ...next }));
    setDirty(true);
    setReview(null);
    setReviewRequest(null);
    request.current = null;
    requestKey.current = crypto.randomUUID();
    setError("");
  }
  function parameter(name: string, value: string | number) {
    edit({ algorithm_params: { ...draft.algorithm_params, [name]: value } });
  }
  async function doReview() {
    if (inflight.current || !context || stale || unknown || (selected && !saved)) return;
    request.current = null;
    setReview(null);
    inflight.current = true;
    setBusy(true);
    setError("");
    const definition: Record<string, unknown> = {
      job_type: draft.job_type,
      algorithm_name: ["shuffle", "raid_and_shuffle"].includes(draft.job_type)
        ? draft.algorithm_name
        : null,
      algorithm_params: structuredClone(draft.algorithm_params),
    };
    if (!selected || timingDirty)
      definition.timing = Object.fromEntries(
        Object.entries(draft.timing).filter(([key]) =>
          [
            "kind",
            "timezone",
            ...(draft.timing.kind === "interval"
              ? ["interval"]
              : draft.timing.kind === "advanced"
                ? ["expression"]
                : draft.timing.kind === "weekly"
                  ? ["time", "weekday"]
                  : ["time"]),
          ].includes(key),
        ),
      );
    const body: ReviewRequest = {
      request_key: requestKey.current,
      definition,
      create_another: createAnother,
      ...(selected
        ? { schedule_id: selected, expected_revision: revision }
        : {}),
    };
    try {
      const answer = await client.review(playlistId, body);
      const fresh = await client.guided(playlistId, query);
      if (answer.definition.target_playlist_id !== playlistId ||
          answer.resource_scope?.target_id !== playlistId ||
          answer.definition.job_type !== draft.job_type)
        throw Error("This review belongs to a different playlist. Reload the routine.");
      if (selected && fresh.routines.some(row => row.schedule_id === selected && row.definition.target_playlist_id !== playlistId)) {
        setStale(true);
        throw Error("This routine now belongs to another playlist. Reload Routines.");
      }
      setContext(fresh);
      if (answer.dependency_revision !== fresh.dependency_revision)
        throw Error(
          "Playlist settings changed after review. Check connections and review again.",
        );
      const current = fresh.routines.find((row) => row.schedule_id === selected);
      if (selected && (!current || current.graph || current.schedule_revision !== revision)) {
        setStale(true);
        throw Error(
          "This exact routine changed. Use its current definition before reviewing.",
        );
      }
      request.current = activationBody(body, answer);
      setReview(answer);
      setReviewRequest(structuredClone(body));
      announce("Routine reviewed. Nothing is saved yet.", crypto.randomUUID());
    } catch (problem) {
      if (selected && routineChanged(problem)) setStale(true);
      setError(
        problem instanceof Error
          ? problem.message
          : "Review could not be completed.",
      );
      setReview(null);
    } finally {
      inflight.current = false;
      setBusy(false);
    }
  }
  async function startOver(id: number, unresolved: string | null = null) {
    if (inflight.current || identity !== loadedIdentity.current) return;
    inflight.current = true;
    setBusy(true);
    const scope = editScope(id);
    try {
      // Read the exact routine again. Never resubmit the earlier signed edit.
      const fresh = await client.guided(playlistId, query);
      const row = fresh.routines.find(item => item.schedule_id === id);
      if (!row || row.definition.target_playlist_id !== playlistId || pendingEdit(scope) !== unresolved)
        throw Error();
      read.current = null;
      if (unresolved) rememberEdit(scope, null);
      setContext(fresh);
      choose(row);
      heading.current?.focus();
    } catch {
      setError("Couldn’t load this routine’s current settings. Check again before editing.");
    } finally {
      inflight.current = false;
      setBusy(false);
    }
  }
  async function checkEdit(id: number) {
    if (inflight.current || identity !== loadedIdentity.current) return;
    inflight.current = true;
    setBusy(true);
    setError("");
    const scope = editScope(id);
    setUnresolvedKey(null);
    try {
      const key = pendingEdit(scope);
      if (!key) throw Error();
      const found = await readStarterReceipt(api, playlistId, key);
      if (pendingEdit(scope) !== key) throw Error();
      if (found.status === "unresolved") {
        setUnresolvedKey(key);
        setError("This save is still unconfirmed. Wait and check again.");
        return;
      }
      if (found.status === "rejected") {
        rememberEdit(scope, null);
        setUnknown(false);
        setReview(null);
        setReviewRequest(null);
        setError("This edit was declined. Review your changes again before saving.");
        requestKey.current = crypto.randomUUID();
        return;
      }
      if (found.schedule_id !== id) throw Error();
      rememberEdit(scope, null);
      setDirty(false);
      setReceipt(found.status);
    } catch {
      setError("This save is still unconfirmed. Wait and check again.");
    } finally {
      inflight.current = false;
      setBusy(false);
    }
  }
  async function activate() {
    if (
      inflight.current ||
      !request.current ||
      session.status !== "ready" ||
      !session.session.signed_in ||
      identity !== loadedIdentity.current || (selected && (unknown || !saved || unchanged))
    )
      return;
    const scope = selected ? editScope(selected) : null;
    const key = request.current.request_key;
    if (scope && pendingEdit(scope)) {
      setUnknown(true);
      return;
    }
    if (scope) setTemporary(!rememberEdit(scope, key));
    inflight.current = true;
    setBusy(true);
    setError("");
    try {
      const result = await client.activate(playlistId, request.current);
      if (selected && result.state !== "deleted" && result.schedule?.target_playlist_id !== playlistId)
        throw new ProtocolError("The save did not identify this playlist.");
      if (scope && pendingEdit(scope) === key) rememberEdit(scope, null);
      setAccepted(result);
      setDirty(false);
      setUnknown(false);
      announce(`Routine #${result.schedule_id} saved.`, crypto.randomUUID());
    } catch (problem) {
      if (selected && routineChanged(problem)) setStale(true);
      const unresolved = isOutcomeUnknown(problem);
      setUnknown(unresolved);
      if (scope) request.current = null;
      if (!unresolved) {
        if (scope && pendingEdit(scope) === key) rememberEdit(scope, null);
        setReview(null);
        setReviewRequest(null);
        request.current = null;
        requestKey.current = crypto.randomUUID();
      }
      setError(
        selected && unresolved ? "" : problem instanceof Error
          ? problem.message
          : "Activation could not be confirmed.",
      );
    } finally {
      inflight.current = false;
      setBusy(false);
    }
  }
  function setup() {
    if (!navigation) return;
    try {
      sessionStorage.setItem(
        CONTINUATION_KEY,
        JSON.stringify(
          { ...makeContinuation(actor, playlistId, selected, revision, navigation.origin, draft), timingDirty },
        ),
      );
    } catch {
      setError(
        "This browser cannot retain the routine draft. Save a copy of your choices before leaving.",
      );
      return;
    }
    setDirty(false);
    setHandoff(`${playlistPath(playlistId)}/setup?return_target=routine`);
  }
  useEffect(() => {
    if (error) announce(error, crypto.randomUUID());
  }, [error, announce]);
  if (identity !== loadedIdentity.current)
    return (
      <State kind="error" title="Your account changed">
        <a href={location.pathname + location.search}>
          Reload this routine for your current account
        </a>
      </State>
    );
  if (!navigation)
    return (
      <div className="sh-container sh-routine-task">
        <h1 className="sh-heading">This routine link is unavailable</h1>
        <Link to="/routines">Back to routines</Link>
      </div>
    );
  const candidates =
      context?.routines.filter(
        (row) => row.definition.job_type === draft.job_type,
      ) ?? [],
    algorithm = context?.algorithms.find(
      (value) => value.class_name === draft.algorithm_name,
    ),
    capability = context?.capabilities[draft.job_type],
    saved = context?.routines.find((row) => row.schedule_id === selected),
    graphEditBlocked = !!saved?.graph,
    unchanged = !!saved && !!review && sameRules(saved.definition, review.definition),
    canReview =
      !!context &&
      (!selected || !!saved) &&
      !busy &&
      !unknown &&
      !stale &&
      capability?.available !== false;
  // History state is whatever the browser kept, or nothing.
  const kept = location.state as { playlistDetail?: unknown } | null,
    detail = kept?.playlistDetail,
    playlistName =
      context && typeof detail === "string" && detail
        ? `${context.target.name} · ${detail}`
        : context?.target.name;
  const back = navigation.origin === "routines"
    ? (selected ? "/routines#routine-" + selected : "/routines")
    : "/workshop/" + encodeURIComponent(playlistId);
  const cancelEdit = selected && !busy && !unknown && (
    <Link className="sh-button-secondary" to={back}>Cancel edit</Link>
  );
  const starterPaused = saved?.registration.starter_timing && saved.schedule.is_enabled &&
    owner?.setup.routine_starter_enabled === false;
  return (
    <div className="sh-container sh-routine-task">
      <header className="sh-routine-task-header">
        <Link
          className="sh-button-secondary"
          to={back}
        >
          Back to {navigation.origin === "routines" ? "routines" : "playlist"}
        </Link>
        <p className="sh-eyebrow">A little structure. A different listen.</p>
        <h1 className="sh-heading" tabIndex={-1} ref={heading}>
          {selected ? `Edit routine #${selected}` : "Create a routine"}
        </h1>
        <p>{playlistName ?? "Loading playlist…"}</p>
      </header>
      {error && (
        <State
          kind="error"
          title={unknown ? (selected ? "Save not confirmed" : "Activation is not confirmed") : "Check this routine"}
        >
          {error}
        </State>
      )}
      {receipt ? (
        <section className="sh-routine-step sh-surface">
          <h2>Routine #{selected} edit confirmed</h2>
          <p>{receipt === "accepted_deleted"
            ? "The edit was saved before this routine was deleted."
            : "The edit was saved. Open the routine to see its current settings and next run."}</p>
          <Link className="sh-button" to={receipt === "accepted_deleted" ? "/routines" : "/routines#routine-" + selected}>
            View routines
          </Link>
        </section>
      ) : selected && unknown ? (
        <section className="sh-routine-step sh-surface">
          <h2>Did the edit save?</h2>
          <p>We couldn’t confirm the change to routine #{selected}. Check the original save before editing again.</p>
          <p>Checking only looks up the result. It won’t submit another edit or start a run.</p>
          {temporary && <p>Keep this page open. This browser couldn’t store the check for a reload.</p>}
          <Button busy={busy} onClick={() => void checkEdit(selected)}>Check save status</Button>
          {unresolvedKey && (
            <>
              <p>Starting over discards this draft and its status check. The earlier save could still finish.</p>
              <Button variant="secondary" busy={busy} onClick={() => void startOver(selected, unresolvedKey)}>
                Start over from saved settings
              </Button>
            </>
          )}
        </section>
      ) : accepted ? (
        <section className="sh-routine-step sh-surface">
          <h2>Routine #{accepted.schedule_id} saved</h2>
          <p>{stateLabels[accepted.state]}</p>
          <p>
            {accepted.state === "deleted"
              ? "This accepted routine was subsequently deleted. It will not be recreated."
              : accepted.state === "paused"
                ? "This routine will stay paused until you resume it."
              : accepted.registration?.status === "registered"
                ? "Scheduling is registered."
                : "The definition is saved. Check its scheduling status in Routines."}
          </p>
          {accepted.state !== "deleted" && <p><CheckRuns /></p>}
          <Link
            className="sh-button"
            to={`/routines#routine-${accepted.schedule_id}`}
          >
            View exact routine
          </Link>
        </section>
      ) : context && selected && !saved ? (
        <Link to={back}>Return without changes</Link>
      ) : graphEditBlocked ? (
        <section className="sh-routine-step sh-surface">
          <h2>Routine definition is locked</h2>
          <p>{graphEditMessage}</p>
        </section>
      ) : (
        context && (
          <div className="sh-routine-layout">
            <div className="sh-routine-main">
              <fieldset
                disabled={busy || unknown || stale}
                className="sh-routine-step sh-surface"
              >
                <legend className="sh-routine-title">
                  {saved ? "Change future runs" : "Choose what happens"}
                </legend>
                {saved && (
                  <p>Saving changes future runs. To pause the schedule or run it once now, go back to Routines.</p>
                )}
                <Field id="routine-operation" label="Operation">
                  {(props) => (
                    <Select
                      {...props}
                      value={draft.job_type}
                      onChange={(event) =>
                        edit({
                          job_type: event.currentTarget.value as JobType,
                          algorithm_name: [
                            "shuffle",
                            "raid_and_shuffle",
                          ].includes(event.currentTarget.value)
                            ? "BasicShuffle"
                            : null,
                          algorithm_params:
                            event.currentTarget.value === "rotate"
                              ? {
                                  rotation_mode: "swap",
                                  target_size: 50,
                                  rotation_count: 5,
                                  protect_count: 0,
                                }
                              : {},
                        })
                      }
                    >
                      {Object.entries(labels).map(([value, label]) => (
                        <option value={value} key={value}>
                          {label}
                        </option>
                      ))}
                    </Select>
                  )}
                </Field>
                {!selected && candidates.length > 0 && (
                  <section className="sh-routine-group">
                    <h2>Choose an exact routine or create another</h2>
                    {candidates.map((row) => (
                      <Button
                        key={row.schedule_id}
                        variant="secondary"
                        disabled={!!row.graph}
                        aria-describedby={row.graph ? "routine-graph-edit-hint" : undefined}
                        onClick={() => choose(row)}
                      >
                        Edit routine #{row.schedule_id} · {row.timing.text}
                      </Button>
                    ))}
                    {candidates.some((row) => !!row.graph) && (
                      <p id="routine-graph-edit-hint">{graphEditMessage}</p>
                    )}
                    <Button
                      variant="secondary"
                      aria-pressed={createAnother}
                      onClick={() => {
                        setCreateAnother(true);
                        setDirty(true);
                        setReview(null);
                      }}
                    >
                      Create another routine
                    </Button>
                  </section>
                )}
                <section className="sh-routine-group">
                  <h2>Connections</h2>
                  {saved && draft.job_type === "shuffle" && <p>Only this playlist will be shuffled. Linked playlists stay as they are.</p>}
                  <p>
                    {context.prerequisites.sources.length} saved source
                    {context.prerequisites.sources.length === 1 ? "" : "s"}
                  </p>
                  <p>
                    Collection:{" "}
                    {context.prerequisites.collection?.name ?? "Not linked"}
                  </p>
                  <p>
                    Archive:{" "}
                    {context.prerequisites.archive?.name ?? "Not linked"}
                  </p>
                  <p className="sh-caption">
                    These playlist settings are shared by every routine. Saving
                    setup does not activate this draft.
                  </p>
                  {capability?.available === false && (
                    <p className="sh-routine-warning">{capability.reason}</p>
                  )}
                  <Button variant="secondary" onClick={setup}>
                    Open playlist setup
                  </Button>
                </section>
                {["shuffle", "raid_and_shuffle"].includes(draft.job_type) && (
                  <section className="sh-routine-group">
                    <h2>Shuffle options</h2>
                    <Field id="routine-algorithm" label="Shuffle algorithm">
                      {(props) => (
                        <Select
                          {...props}
                          value={draft.algorithm_name ?? ""}
                          onChange={(event) =>
                            edit({
                              algorithm_name: event.currentTarget.value,
                              algorithm_params: {},
                            })
                          }
                        >
                          {!algorithm && (
                            <option value={draft.algorithm_name ?? ""}>
                              {draft.algorithm_name ?? "Choose an algorithm"}{" "}
                              (unavailable)
                            </option>
                          )}
                          {context.algorithms.map((value) => (
                            <option
                              key={value.class_name}
                              value={value.class_name}
                            >
                              {value.name}
                            </option>
                          ))}
                        </Select>
                      )}
                    </Field>
                    <p>{algorithm?.description}</p>
                    {algorithm &&
                      Object.entries(algorithm.parameters).map(
                        ([name, parameter]) => (
                          <Field
                            key={name}
                            id={`routine-param-${name}`}
                            label={name.replaceAll("_", " ")}
                            help={draft.job_type === "shuffle" && draft.algorithm_name === "BasicShuffle" && name === "keep_first"
                              ? "How many unlocked songs to leave in place at the start. Locked songs don’t count."
                              : parameter.description}
                          >
                            {(props) =>
                              parameter.type === "string" ? (
                                <Select
                                  {...props}
                                  value={String(
                                    draft.algorithm_params[name] ??
                                      parameter.default,
                                  )}
                                  onChange={(event) =>
                                    parameterValue(
                                      name,
                                      event.currentTarget.value,
                                    )
                                  }
                                >
                                  {parameter.options.map((value) => (
                                    <option value={value} key={value}>
                                      {value}
                                    </option>
                                  ))}
                                </Select>
                              ) : (
                                <Input
                                  {...props}
                                  type="number"
                                  step={
                                    parameter.type === "integer" ? 1 : "any"
                                  }
                                  min={parameter.min}
                                  max={parameter.max}
                                  value={String(
                                    draft.algorithm_params[name] ??
                                      parameter.default,
                                  )}
                                  onChange={(event) =>
                                    parameterValue(
                                      name,
                                      event.currentTarget.value === ""
                                        ? ""
                                        : Number(event.currentTarget.value),
                                    )
                                  }
                                />
                              )
                            }
                          </Field>
                        ),
                      )}
                  </section>
                )}
                {draft.job_type === "rotate" && (
                  <section className="sh-routine-group">
                    <h2>Rotation options</h2>
                    {[
                      ["target_size", "Playlist size cap", 50],
                      ["rotation_count", "Tracks to rotate", 5],
                      ["protect_count", "Protected first tracks", 0],
                    ].map(([name, label, fallback]) => (
                      <Field
                        key={name}
                        id={`routine-${name}`}
                        label={String(label)}
                      >
                        {(props) => (
                          <Input
                            {...props}
                            type="number"
                            min={name === "protect_count" ? 0 : 1}
                            value={String(
                              draft.algorithm_params[String(name)] ?? fallback,
                            )}
                            onChange={(event) =>
                              parameter(
                                String(name),
                                event.currentTarget.value === ""
                                  ? ""
                                  : Number(event.currentTarget.value),
                              )
                            }
                          />
                        )}
                      </Field>
                    ))}
                  </section>
                )}
                {["drip", "raid_and_drip"].includes(draft.job_type) && (
                  <section className="sh-routine-group">
                    <h2>Adding collected tracks</h2>
                    <p>
                      Saved runs respect the collection’s shared adding setting.
                      This does not force it on.
                    </p>
                    <Field
                      id="routine-drip-count"
                      label="Tracks per run (optional override)"
                      help="Leave empty to use the shared collection count."
                    >
                      {(props) => (
                        <Input
                          {...props}
                          type="number"
                          {...countInputs(context.prerequisites).drip}
                          value={String(
                            draft.algorithm_params.drip_count ?? "",
                          )}
                          onChange={(event) => {
                            const next = { ...draft.algorithm_params };
                            if (event.currentTarget.value === "")
                              delete next.drip_count;
                            else
                              next.drip_count = Number(
                                event.currentTarget.value,
                              );
                            edit({ algorithm_params: next });
                          }}
                        />
                      )}
                    </Field>
                  </section>
                )}
                <section className="sh-routine-group">
                  <h2>Timing</h2>
                  {selected && !timingDirty && (
                    <p>
                      {saved && scheduleLabel(saved.definition, saved)}
                    </p>
                  )}
                  <Field id="routine-timing-kind" label="Timing type">
                    {(props) => (
                      <Select
                        {...props}
                        value={String(draft.timing.kind)}
                        onChange={(event) => {
                          setTimingDirty(true);
                          edit({ timing: changeTimingKind(draft.timing, event.currentTarget.value) });
                        }}
                      >
                        {["interval", "daily", "weekly", "advanced"].map(
                          (value) => (
                            <option key={value} value={value}>
                              {value === "advanced" ? "Advanced cron" : value}
                            </option>
                          ),
                        )}
                      </Select>
                    )}
                  </Field>
                  {draft.timing.kind === "interval" ? (
                    <Field id="routine-interval" label="Interval">
                      {(props) => (
                        <Select
                          {...props}
                          value={String(draft.timing.interval ?? "daily")}
                          onChange={(event) =>
                            timing("interval", event.currentTarget.value)
                          }
                        >
                          {Object.entries(intervals).map(([value, label]) => (
                            <option value={value} key={value}>
                              {label}
                            </option>
                          ))}
                        </Select>
                      )}
                    </Field>
                  ) : draft.timing.kind === "advanced" ? (
                    <Field
                      id="routine-cron"
                      label="Five-field cron expression"
                      help={[
                        "Write weekdays as names, such as mon-fri.",
                        saved?.timing.explanation,
                      ].filter(Boolean).join(" ")}
                    >
                      {(props) => (
                        <Input
                          {...props}
                          value={String(draft.timing.expression ?? "")}
                          onChange={(event) =>
                            timing("expression", event.currentTarget.value)
                          }
                        />
                      )}
                    </Field>
                  ) : (
                    <>
                      <Field id="routine-clock" label="Local time">
                        {(props) => (
                          <Input
                            {...props}
                            type="time"
                            value={String(draft.timing.time ?? "09:00")}
                            onChange={(event) =>
                              timing("time", event.currentTarget.value)
                            }
                          />
                        )}
                      </Field>
                      {draft.timing.kind === "weekly" && (
                        <Field id="routine-weekday" label="Weekday">
                          {(props) => (
                            <Select
                              {...props}
                              value={String(draft.timing.weekday ?? "mon")}
                              onChange={(event) =>
                                timing("weekday", event.currentTarget.value)
                              }
                            >
                              {weekdays.map(([value, name]) => (
                                <option key={value} value={value}>{name}</option>
                              ))}
                            </Select>
                          )}
                        </Field>
                      )}
                    </>
                  )}
                  <Field
                    id="routine-timezone"
                    label="Time zone"
                    help={draft.timing.kind === "interval"
                      ? "An interval has no time of day. It counts from when the routine was first activated."
                      : saved ? "The routine follows this time zone, even when you travel."
                      : "9:00 means 9:00 in this time zone."}
                  >
                    {(props) => (
                      <Input
                        {...props}
                        value={String(draft.timing.timezone ?? "")}
                        onChange={(event) =>
                          timing("timezone", event.currentTarget.value)
                        }
                      />
                    )}
                  </Field>
                </section>
              </fieldset>
              {stale && selected && (
                <div>
                  <p>This routine changed. Loading its saved settings will discard your draft.</p>
                  <Button variant="secondary" busy={busy} onClick={() => void startOver(selected)}>
                    Use current routine definition
                  </Button>
                </div>
              )}
              <div className="sh-routine-actions">
                <Button
                  busy={busy}
                  disabled={!canReview}
                  onClick={() => void doReview()}
                >
                  Review routine
                </Button>
                {!review && cancelEdit}
                {unknown && (
                  <Button
                    variant="secondary"
                    busy={busy}
                    onClick={() => void activate()}
                  >
                    Check activation
                  </Button>
                )}
              </div>
              {review && reviewRequest && (
                <section
                  className="sh-routine-step sh-surface"
                  aria-labelledby="routine-review-heading"
                  data-edit={saved ? "" : undefined}
                >
                  <h2 className="sh-routine-title" id="routine-review-heading" tabIndex={-1} ref={reviewHeading}>
                    {saved ? "Review future runs" : "Review and activate"}
                  </h2>
                  {saved ? (
                    <>
                      <p><strong>{playlistName}</strong> · Routine #{selected}</p>
                      <div className="sh-routine-field-grid">
                        <RunRules saved={saved} />
                        {!unchanged && <RunRules saved={saved} proposed={review.definition} />}
                      </div>
                      {unchanged ? <p role="status">No changes to save.</p> : (
                        <>
                          {basicShuffle(review.definition) && (
                            <p>Locked songs keep their positions. No copies are removed. The order may stay the same, and Spotify may reset added dates.</p>
                          )}
                          <p className="sh-routine-shared-note">
                            {!saved.schedule.is_enabled ? "This routine stays paused."
                              : saved.state === "workspace_paused" ? "The workspace stays paused."
                              : starterPaused ? scheduledShufflesPaused
                              : "This routine stays enabled."}{" "}
                            Saving won’t start a run.
                          </p>
                        </>
                      )}
                    </>
                  ) : (
                    <>
                      <p>{operationLabel(review.definition.job_type)} · {review.definition.target_playlist_name}</p>
                      <p>{review.definition.schedule_value} · {review.definition.timezone ?? "Scheduler timezone"}</p>
                      <p>Create a new enabled routine. Only the server-reviewed definition and signed intent will be saved.</p>
                    </>
                  )}
                  {review.warnings.map((value) => (
                    <p key={value}>{value}</p>
                  ))}
                  <div className="sh-routine-footer">
                    {cancelEdit}
                    {!unchanged && (
                      <Button busy={busy} disabled={unknown} onClick={() => void activate()}>
                        {selected ? "Save routine" : "Activate routine"}
                      </Button>
                    )}
                  </div>
                </section>
              )}
            </div>
            <aside className="sh-routine-summary sh-surface">
              {saved ? (
                <>
                  <h2 className="sh-routine-title">Current schedule</h2>
                  <p>{playlistName} · #{saved.schedule_id}</p>
                  <p>{scheduleLabel(saved.definition, saved)}</p>
                  <p>{basicShuffle(saved.definition) ?? operationLabel(saved.definition.job_type)}</p>
                  {starterPaused && saved.state !== "workspace_paused"
                    ? <p>{scheduledShufflesPaused}</p>
                    : <NextRunTime row={saved} stale={stale} />}
                  <p className="sh-caption">A busy playlist can delay or skip a run.
                    {saved.state === "active" && !starterPaused && " The current schedule can still run while you edit."}</p>
                </>
              ) : (
                <>
                  <h2 className="sh-routine-title">Your routine</h2>
                  <dl>
                    <dt>Playlist</dt>
                    <dd>{playlistName}</dd>
                    <dt>Operation</dt>
                    <dd>{operationLabel(draft.job_type)}</dd>
                    <dt>Identity</dt>
                    <dd>New routine</dd>
                  </dl>
                  <p>Nothing is saved until you activate. Playlist setup changes are saved separately.</p>
                </>
              )}
            </aside>
          </div>
        )
      )}
    </div>
  );
  function parameterValue(name: string, value: string | number) {
    parameter(name, value);
  }
  function timing(name: string, value: string) {
    setTimingDirty(true);
    edit({ timing: { ...draft.timing, [name]: value } });
  }
}
