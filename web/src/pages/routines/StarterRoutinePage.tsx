import { RunConfirmation, RunPreview } from "./RunPreview";
import {
  useEffect,
  useEffectEvent,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { Link } from "react-router";
import {
  ApiRequestError,
  isOutcomeUnknown,
  NetworkError,
  ProtocolError,
} from "../../api/errors";
import { record } from "../../api/guards";
import type { RoutineRegistration } from "../../api/contracts";
import { useServices, useSession } from "../../auth/SessionProvider";
import {
  playlistCues,
  playlistDetail,
  playlistLabel,
} from "../../components/playlist-cue";
import { OperationRestoration } from "../../components/results/OperationRestoration";
import { Button, Field, Input, Select } from "../../components/ui/controls";
import { State } from "../../components/ui/States";
import {
  admissionUnknown,
  getAdmissionRegistry,
  spotifyResources,
} from "../../operations/admissions";
import { getOperationStore } from "../../operations/store";
import { CheckRuns } from "./CheckRuns";
import { createRoutineClient } from "./client";
import { activationBody, matchesReviewedShuffle, type RunReview } from "./model";
import { OperationView } from "./OperationView";
import {
  readStarterEligibility,
  readStarterPreview,
  readStarterReceipt,
  readStarterSession,
  type StarterExampleTrack,
  type StarterPlaylist,
  type StarterPreview,
  type StarterSession,
  type StarterUnavailableReason,
} from "./starter-client";
import {
  readPendingStarter,
  readStarterDraft,
  starterScheduleLabel,
  starterTimingBody,
  suggestStarterSchedule,
  validStarterSchedule,
  weekdays,
  writePendingStarter,
  writeStarterDraft,
  type PendingStarter,
  type StarterSchedule,
} from "./starter-state";
import { formatNextRun } from "./timingDisplay";
import "./routines.css";
import "./starter.css";

type RoutineClient = ReturnType<typeof createRoutineClient>;
type ActivationBody = ReturnType<typeof activationBody>;
type Review = { body: ActivationBody; firstDue: string };
type Accepted = {
  id: number;
  target: string;
  deleted: boolean;
  registration?: RoutineRegistration | undefined;
};
type Work =
  "load" | "preview" | "review" | "activate" | "receipt" | "registration";

const routineLink = (id: number) => `/routines?routine_id=${id}`;
const unavailableMessages: Record<StarterUnavailableReason, string> = {
  starter_paused: "Scheduled shuffle setup is paused for everyone.",
  scheduler_paused: "Scheduling is paused for everyone.",
  workspace_paused: "Routines are paused in this workspace. Resume them in Settings to schedule a shuffle.",
  spotify_unavailable: "Check your Spotify connection in Settings to schedule a shuffle.",
};
const problemMessage = (problem: unknown, fallback: string) =>
  problem instanceof Error ? problem.message : fallback;
const errorCode = (problem: unknown) =>
  problem instanceof ApiRequestError ? problem.error.error_code : null;

export function StarterRoutinePage() {
  const session = useSession();
  if (session.status !== "ready" || !session.session.signed_in) return null;
  const { user, workspace } = session.session;
  return (
    <StarterJourney
      key={JSON.stringify([user.id, workspace.id])}
      actor={user.id}
    />
  );
}

function StarterJourney({ actor }: { actor: string }) {
  const { api, session } = useServices();
  const client = useMemo(() => createRoutineClient(api), [api]);
  const heading = useRef<HTMLHeadingElement>(null);
  const task = useRef<{ view: AbortController; reads: AbortController } | null>(null);
  const scope = useRef<string | null | undefined>(undefined);
  const original = useRef<Review | null>(null);
  const [authority, setAuthority] = useState<StarterSession | null>(null);
  const [work, setWork] = useState<Work | null>(null);
  const [checkingAuthority, setCheckingAuthority] = useState(true);
  const [visible, setVisible] = useState(false);
  const [choices, setChoices] = useState<StarterPlaylist[] | null>(null);
  const [target, setTarget] = useState("");
  const [preview, setPreview] = useState<StarterPreview | null>(null);
  const [timing, setTiming] = useState(suggestStarterSchedule);
  const [editing, setEditing] = useState(false);
  const [another, setAnother] = useState(false);
  const [review, setReview] = useState<Review | null>(null);
  const [pending, setPending] = useState<PendingStarter | null>(null);
  const [canReplay, setCanReplay] = useState(false);
  const [accepted, setAccepted] = useState<Accepted | null>(null);
  const [rejected, setRejected] = useState("");
  const [error, setError] = useState("");
  const [storageLimited, setStorageLimited] = useState(false);
  const [manual, setManual] = useState(false);
  const reviewHeading = useRef<HTMLHeadingElement>(null);

  function resetForm() {
    setTarget("");
    setTiming(suggestStarterSchedule());
    setPreview(null);
    setReview(null);
    setAnother(false);
    setEditing(false);
  }

  async function run(
    kind: Work,
    action: (signal: AbortSignal) => Promise<void>,
  ) {
    if (task.current) return;
    const active = { view: new AbortController(), reads: new AbortController() };
    const signal = active.view.signal;
    task.current = active;
    setWork(kind);
    setError("");
    try {
      await action(signal);
    } catch (problem) {
      if (!signal.aborted)
        setError(
          problemMessage(
            problem,
            "The request could not be completed. Try again.",
          ),
        );
    } finally {
      if (task.current === active) {
        task.current = null;
        setWork(null);
      }
    }
  }

  function readOptions(signal: AbortSignal) {
    signal.throwIfAborted();
    return {
      signal: task.current?.reads.signal ?? null,
      onUnauthorized: () => {
        if (!signal.aborted) void session.refresh();
      },
    };
  }

  async function currentSession(signal: AbortSignal) {
    const current = await readStarterSession(api, readOptions(signal));
    signal.throwIfAborted();
    if (scope.current !== current.scope) {
      scope.current = current.scope;
      // These readers also remove malformed or differently scoped storage.
      const draft = readStarterDraft(current.scope);
      const saved = readPendingStarter(current.scope);
      resetForm();
      if (draft) {
        setTarget(draft.target);
        setTiming(draft.timing);
      }
      original.current = null;
      setChoices(null);
      setPending(saved);
      setCanReplay(false);
      setAccepted(null);
      setRejected("");
      setManual(false);
    }
    setAuthority(current);
    return current;
  }

  function saveDraft(targetId: string, schedule: StarterSchedule) {
    const current = scope.current;
    if (!current) return;
    if (
      !writeStarterDraft(
        targetId && validStarterSchedule(schedule)
          ? { version: 1, scope: current, target: targetId, timing: schedule }
          : null,
      )
    )
      setStorageLimited(true);
  }

  async function inspect(targetId: string, signal: AbortSignal) {
    setPreview(null);
    setReview(null);
    setAnother(false);
    const answer = await readStarterPreview(api, targetId, readOptions(signal));
    signal.throwIfAborted();
    setPreview(answer);
  }

  async function loadPicker(
    current: StarterSession,
    signal: AbortSignal,
    restore = true,
  ) {
    setChoices(null);
    setPreview(null);
    setReview(null);
    setAnother(false);
    if (!current.available) return;
    // The Routines offer requires an empty list. The picker must still work after a routine is added.
    const eligibility = await readStarterEligibility(api, "library", readOptions(signal));
    signal.throwIfAborted();
    if (eligibility.status === "eligible" && eligibility.scope !== current.scope) {
      throw new ProtocolError("Your starter session changed. Check your connection again.");
    }
    const owned =
      eligibility.status === "eligible" ? eligibility.playlists : [];
    setChoices(owned);
    if (eligibility.status === "unavailable") {
      setError("Starter playlists are temporarily unavailable. Try again.");
      return;
    }
    const draft = restore ? readStarterDraft(current.scope) : null;
    if (draft && !owned.some((item) => item.id === draft.target)) {
      writeStarterDraft(null);
      resetForm();
      setError(
        "The saved playlist is no longer available here. Choose another playlist.",
      );
      return;
    }
    if (!draft) {
      resetForm();
      return;
    }
    setTarget(draft.target);
    setTiming(draft.timing);
    await inspect(draft.target, signal);
  }

  function clearPending() {
    original.current = null;
    writePendingStarter(null);
    setPending(null);
    setCanReplay(false);
  }

  function finish(answer: Accepted) {
    clearPending();
    writeStarterDraft(null);
    resetForm();
    setRejected("");
    setAccepted(answer);
  }

  async function refreshRegistration(answer: Accepted, signal: AbortSignal) {
    const options = readOptions(signal);
    const list = await client.list(null, options.signal ?? undefined, options.onUnauthorized);
    signal.throwIfAborted();
    const exact = list.routines.find(
      (row) =>
        row.schedule_id === answer.id &&
        row.schedule.target_playlist_id === answer.target,
    );
    // The list can supply current registration after a receipt proves acceptance.
    if (!exact) {
      setAccepted({ ...answer, registration: undefined });
      setError(
        "This exact routine’s current scheduling status is unavailable.",
      );
      return;
    }
    setAccepted({ ...answer, registration: exact.registration });
  }

  async function checkReceipt(
    saved: PendingStarter,
    current: StarterSession,
    signal: AbortSignal,
  ) {
    setCanReplay(false);
    const canRetryOriginal = current.available && original.current?.body.request_key === saved.key;
    let receipt;
    try {
      receipt = await readStarterReceipt(api, saved.target, saved.key, readOptions(signal));
    } catch (problem) {
      signal.throwIfAborted();
      if (
        !(problem instanceof NetworkError) &&
        !((problem instanceof ApiRequestError || problem instanceof ProtocolError) &&
          problem.status !== null && problem.status >= 500)
      ) throw problem;
      setCanReplay(canRetryOriginal);
      setError("The original activation could not be checked. Try again.");
      return false;
    }
    signal.throwIfAborted();
    if (receipt.status === "unresolved") {
      setCanReplay(canRetryOriginal);
      return false;
    }
    if (receipt.status === "rejected") {
      clearPending();
      setRejected(
        receipt.error_code === "starter_due_elapsed"
          ? "The reviewed time passed before activation. Review again for the next run."
          : "The original activation was rejected. Review again to create a routine.",
      );
      await loadPicker(current, signal);
      return true;
    }
    const answer = {
      id: receipt.schedule_id,
      target: saved.target,
      deleted: receipt.status === "accepted_deleted",
    };
    finish(answer);
    if (!answer.deleted && current.available)
      await refreshRegistration(answer, signal);
    return true;
  }

  async function refresh(signal: AbortSignal) {
    const previousScope = scope.current;
    const current = await currentSession(signal);
    const saved = readPendingStarter(current.scope);
    if (saved) {
      setPending(saved);
      await checkReceipt(saved, current, signal);
    } else if (accepted && current.scope === previousScope) {
      if (!accepted.deleted && current.available)
        await refreshRegistration(accepted, signal);
    } else {
      await loadPicker(current, signal);
    }
  }

  const revalidate = useEffectEvent(() => {
    void run("load", async (signal) => {
      try {
        await refresh(signal);
      } finally {
        if (!signal.aborted) setCheckingAuthority(false);
      }
    });
  });

  useEffect(() => {
    document.title = "Set up a shuffle routine · raccoon.fm";
    heading.current?.focus();
    setVisible(document.visibilityState === "visible");
    function checkOnReturn() {
      // Superseded reads and writes must not publish their results to this tab.
      // Activation keeps its original receipt key until the in-flight answer settles.
      task.current?.view.abort();
      task.current?.reads.abort();
      setAuthority(null);
      setError("");
      setCheckingAuthority(true);
      setVisible(document.visibilityState === "visible");
    }
    function restored(event: PageTransitionEvent) {
      if (event.persisted) checkOnReturn();
    }
    document.addEventListener("visibilitychange", checkOnReturn);
    window.addEventListener("focus", checkOnReturn);
    window.addEventListener("pageshow", restored);
    return () => {
      document.removeEventListener("visibilitychange", checkOnReturn);
      window.removeEventListener("focus", checkOnReturn);
      window.removeEventListener("pageshow", restored);
      // Ordinary navigation can finish read-only requests without publishing their results.
      task.current?.view.abort();
      task.current = null;
    };
  }, []);

  useEffect(() => {
    if (visible && checkingAuthority && !work) revalidate();
  }, [visible, checkingAuthority, work]);

  useEffect(() => {
    if (review) reviewHeading.current?.focus();
  }, [review]);

  function selectPlaylist(nextTarget: string) {
    setPreview(null);
    setReview(null);
    setAnother(false);
    setRejected("");
    setError("");
    setTarget(nextTarget);
    saveDraft(nextTarget, timing);
    if (nextTarget)
      void run("preview", (signal) => inspect(nextTarget, signal));
  }

  function changeTiming(next: StarterSchedule) {
    setTiming(next);
    setReview(null);
    saveDraft(target, next);
  }

  async function reviewRoutine(signal: AbortSignal) {
    if (!preview || !validStarterSchedule(timing)) return;
    const previousScope = scope.current;
    const current = await currentSession(signal);
    if (!current.available || current.scope !== previousScope) {
      await loadPicker(current, signal);
      return;
    }
    setRejected("");
    setReview(null);
    saveDraft(target, timing);
    const request = {
      request_key: crypto.randomUUID(),
      starter_policy_version: 1,
      create_another: another,
      definition: {
        job_type: "shuffle",
        algorithm_name: "BasicShuffle",
        algorithm_params: { keep_first: 0 },
        timing: starterTimingBody(timing),
      },
    };
    const answer = await client.review(target, request);
    signal.throwIfAborted();
    const newCandidates = answer.candidate_schedule_ids.filter(
      (id) => !preview.candidates.some((candidate) => candidate.id === id),
    );
    if (
      newCandidates.length ||
      (answer.candidate_schedule_ids.length && !another)
    ) {
      const fresh = await readStarterPreview(api, target, readOptions(signal));
      signal.throwIfAborted();
      setPreview({
        ...fresh,
        candidates: [
          ...fresh.candidates,
          ...answer.candidate_schedule_ids
            .filter(
              (id) =>
                !fresh.candidates.some((candidate) => candidate.id === id),
            )
            .map((id) => ({ id, label: `Shuffle routine #${id}`, timing: "" })),
        ],
      });
      setAnother(false);
      return;
    }
    const starter = answer.intent.starter;
    if (
      answer.definition.target_playlist_id !== target ||
      !record(starter) ||
      starter.policy_version !== 1 ||
      typeof starter.first_due_at !== "string" ||
      !Number.isFinite(Date.parse(starter.first_due_at))
    )
      throw new ProtocolError(
        "The signed review did not confirm this playlist and its first run.",
      );
    setReview({
      body: activationBody(request, answer),
      firstDue: starter.first_due_at,
    });
  }

  async function submit(
    saved: PendingStarter,
    signed: Review,
    signal: AbortSignal,
    replay: boolean,
  ) {
    try {
      const reply = await client.activate(saved.target, signed.body);
      signal.throwIfAborted();
      if (
        reply.state !== "deleted" &&
        reply.schedule?.target_playlist_id !== saved.target
      )
        throw new ProtocolError(
          "The activation response did not identify this playlist.",
        );
      finish({
        id: reply.schedule_id,
        target: saved.target,
        deleted: reply.state === "deleted",
        registration: reply.registration,
      });
    } catch (problem) {
      signal.throwIfAborted();
      if (!replay && !isOutcomeUnknown(problem)) {
        clearPending();
        setReview(null);
        setRejected(
          problemMessage(problem, "Activation was rejected. Review again."),
        );
        if (errorCode(problem) === "existing_candidates")
          await inspect(saved.target, signal);
        return;
      }
      // Even a refused replay cannot settle an earlier unknown write.
      setCanReplay(false);
      throw problem;
    }
  }

  async function activateRoutine(signal: AbortSignal) {
    if (!review) return;
    const previousScope = scope.current;
    const current = await currentSession(signal);
    const existing = readPendingStarter(current.scope);
    if (existing) {
      setPending(existing);
      await checkReceipt(existing, current, signal);
      return;
    }
    if (
      !current.available ||
      !current.scope ||
      current.scope !== previousScope
    ) {
      await loadPicker(current, signal);
      return;
    }
    const saved = {
      key: review.body.request_key,
      target,
      scope: current.scope,
    };
    if (!writePendingStarter(saved)) setStorageLimited(true);
    original.current = review;
    setPending(saved);
    setReview(null);
    await submit(saved, review, signal, false);
  }

  async function resolveActivation(signal: AbortSignal, replay: boolean) {
    const current = await currentSession(signal);
    const saved = readPendingStarter(current.scope);
    if (!saved) {
      await loadPicker(current, signal);
      return;
    }
    setPending(saved);
    if (await checkReceipt(saved, current, signal)) return;
    const signed = original.current;
    if (replay && current.available && signed?.body.request_key === saved.key) {
      setError("");
      await submit(saved, signed, signal, true);
    }
  }

  function startAnother() {
    setAccepted(null);
    setManual(false);
    resetForm();
    writeStarterDraft(null);
    void run("load", async (signal) =>
      loadPicker(await currentSession(signal), signal, false),
    );
  }

  const canEdit = authority?.available && !pending && !accepted;
  const unavailable = authority?.available === false;
  const unavailableReason = authority?.unavailable_reason;
  const cues = playlistCues(choices ?? []);
  const detail = playlistDetail(
    choices?.find((item) => item.id === preview?.playlist.id),
    cues,
  );
  return (
    <div className="sh-container sh-starter">
      <header className="sh-starter-stack">
        <nav
          aria-label="Starter routine navigation"
          className="sh-starter-actions"
        >
          <Link to="/routines">Back to Routines</Link>
          <Link to="/library">Library</Link>
        </nav>
        <h1 className="sh-heading" tabIndex={-1} ref={heading}>
          Set up a shuffle routine
        </h1>
      </header>
      {storageLimited && (
        <p role="status">
          This browser can keep your progress until you reload or close this
          tab.
        </p>
      )}
      {error && (
        <State kind="error" title="Something needs attention">
          {error}
        </State>
      )}
      {!checkingAuthority && authority && rejected && (
        <State kind="error" title="Activation rejected">
          {rejected}
        </State>
      )}
      {checkingAuthority ? (
        <State kind="loading" title="Checking starter playlists…" />
      ) : !authority ? (
        <Button variant="secondary" onClick={() => setCheckingAuthority(true)}>
          Check again
        </Button>
      ) : pending ? (
        <section
          className="sh-surface sh-starter-stack"
          aria-labelledby="starter-pending"
        >
          <h2 id="starter-pending">Activation is unconfirmed</h2>
          <p>
            Check the original request to find out whether your routine was
            saved.
          </p>
          <div className="sh-starter-actions">
            <Button
              busy={work === "receipt"}
              disabled={!!work && work !== "receipt"}
              onClick={() =>
                void run("receipt", (signal) =>
                  resolveActivation(signal, false),
                )
              }
            >
              Check activation
            </Button>
            {canReplay && (
              <Button
                variant="secondary"
                disabled={!!work}
                onClick={() =>
                  void run("activate", (signal) =>
                    resolveActivation(signal, true),
                  )
                }
              >
                Retry original activation
              </Button>
            )}
          </div>
        </section>
      ) : accepted ? (
        <section
          className="sh-surface sh-starter-stack"
          aria-labelledby="starter-accepted"
        >
          <h2 id="starter-accepted">Routine #{accepted.id} saved</h2>
          {accepted.deleted ? (
            <p role="status">
              This activation was accepted. The routine was later deleted.
            </p>
          ) : (
            <>
              <p role="status">
                {authority?.available === false
                  ? "Current scheduling status is unavailable for this session."
                  : registrationText(accepted.registration)}
              </p>
              <p><CheckRuns /></p>
              <div className="sh-starter-actions">
                <Link className="sh-button" to={routineLink(accepted.id)}>
                  View exact routine
                </Link>
                {authority?.available && (
                  <Button
                    variant="secondary"
                    busy={work === "registration"}
                    disabled={!!work && work !== "registration"}
                    onClick={() =>
                      void run("registration", async (signal) => {
                        const previousScope = scope.current;
                        const current = await currentSession(signal);
                        if (
                          current.available &&
                          current.scope === previousScope
                        )
                          await refreshRegistration(accepted, signal);
                      })
                    }
                  >
                    Check scheduling status
                  </Button>
                )}
                {authority?.available && !manual && (
                  <Button
                    variant="secondary"
                    disabled={!!work}
                    onClick={() => setManual(true)}
                  >
                    Shuffle now
                  </Button>
                )}
              </div>
              {authority?.available && manual && (
                <ManualShuffle
                  actor={actor}
                  accepted={accepted}
                  client={client}
                  scope={authority.scope!}
                />
              )}
            </>
          )}
          {authority?.available && (
            <div className="sh-starter-actions">
              <Button
                variant="secondary"
                disabled={!!work}
                onClick={startAnother}
              >
                Create another
              </Button>
            </div>
          )}
        </section>
      ) : (
        <>
          {work === "load" && (
            <State kind="loading" title="Checking starter playlists…" />
          )}
          {unavailable && (
            <State
              kind="empty"
              title="Starter setup is unavailable"
              action={
                <Button
                  variant="secondary"
                  disabled={!!work}
                  onClick={() => void run("load", refresh)}
                >
                  Check again
                </Button>
              }
            >
              {unavailableReason
                ? unavailableMessages[unavailableReason]
                : "Check your Spotify connection and workspace controls before starting a routine."}
            </State>
          )}
          {!unavailable &&
            (!choices || (!choices.length && error)) &&
            work !== "load" && (
              <div className="sh-starter-actions">
                <Button
                  variant="secondary"
                  disabled={!!work}
                  onClick={() => void run("load", refresh)}
                >
                  Try again
                </Button>
              </div>
            )}
          {canEdit && choices?.length === 0 && !error && (
            <State kind="empty" title="No eligible playlists">
              Choose an owned playlist with enough tracks to shuffle.
            </State>
          )}
          {canEdit && !!choices?.length && (
            <section
              className="sh-surface sh-starter-stack"
              aria-labelledby="starter-choose"
            >
              <h2 id="starter-choose">Choose a playlist</h2>
              <Field id="starter-playlist" label="Playlist">
                {(props) => (
                  <Select
                    {...props}
                    value={target}
                    disabled={!!work}
                    onChange={(event) =>
                      selectPlaylist(event.currentTarget.value)
                    }
                  >
                    <option value="">Select a playlist</option>
                    {choices.map((item) => (
                      <option key={item.id} value={item.id}>
                        {playlistLabel(item, cues)}
                      </option>
                    ))}
                  </Select>
                )}
              </Field>
              {work === "preview" && (
                <p role="status">Loading shuffle example…</p>
              )}
              {target && !preview && !work && (
                <div className="sh-starter-actions">
                  <Button
                    variant="secondary"
                    onClick={() =>
                      void run("preview", (signal) => inspect(target, signal))
                    }
                  >
                    Retry playlist preview
                  </Button>
                </div>
              )}
              {target && (
                <div className="sh-starter-actions">
                  <Button
                    variant="secondary"
                    disabled={!!work}
                    onClick={() => {
                      resetForm();
                      setError("");
                      setRejected("");
                      writeStarterDraft(null);
                    }}
                  >
                    Discard draft
                  </Button>
                </div>
              )}
            </section>
          )}
          {canEdit && preview && (
            <>
              {!!preview.candidates.length && (
                <section
                  className="sh-surface sh-starter-stack"
                  aria-labelledby="starter-existing"
                >
                  <h2 id="starter-existing">Existing shuffle routines</h2>
                  <ul className="sh-starter-candidates">
                    {preview.candidates.map((candidate) => {
                      const identity = `Routine #${candidate.id}`;
                      const label = candidate.label.trim();
                      const linkText = label
                        .toLowerCase()
                        .endsWith(identity.toLowerCase())
                        ? label
                        : [label, identity].filter(Boolean).join(" · ");
                      return (
                        <li key={candidate.id}>
                          <Link to={routineLink(candidate.id)}>{linkText}</Link>
                          {candidate.timing && <span>{candidate.timing}</span>}
                        </li>
                      );
                    })}
                  </ul>
                  {preview.example && !another && (
                    <div className="sh-starter-actions">
                      <Button
                        variant="secondary"
                        disabled={!!work}
                        onClick={() => setAnother(true)}
                      >
                        Create another
                      </Button>
                    </div>
                  )}
                </section>
              )}
              {preview.example ? (
                <section
                  className="sh-surface sh-starter-stack"
                  aria-labelledby="starter-example"
                >
                  <h2 id="starter-example">
                    Shuffle example for {preview.playlist.name}
                  </h2>
                  <p>
                    This sample shows one possible order. Each run shuffles the
                    playlist as it exists then and keeps pinned positions in
                    place.
                  </p>
                  <div className="sh-starter-example">
                    <Example title="Before" tracks={preview.example.before} />
                    <Example title="After" tracks={preview.example.after} />
                  </div>
                </section>
              ) : (
                <p>Choose a playlist with at least two different movable tracks to create a new routine.</p>
              )}
              {preview.example && (!preview.candidates.length || another) && (
                <section
                  className="sh-surface sh-starter-stack"
                  aria-labelledby="starter-schedule"
                >
                  <h2 id="starter-schedule">Schedule</h2>
                  <p>{starterScheduleLabel(timing)}</p>
                  <div className="sh-starter-actions">
                    <Button
                      variant="secondary"
                      aria-expanded={editing}
                      aria-controls={
                        editing ? "starter-schedule-fields" : undefined
                      }
                      disabled={!!work}
                      onClick={() => setEditing(!editing)}
                    >
                      {editing ? "Hide schedule options" : "Edit schedule"}
                    </Button>
                  </div>
                  {editing && (
                    <ScheduleFields
                      timing={timing}
                      change={changeTiming}
                      disabled={!!work}
                    />
                  )}
                  <div className="sh-starter-actions">
                    <Button
                      busy={work === "review"}
                      disabled={
                        (!!work && work !== "review") ||
                        !validStarterSchedule(timing)
                      }
                      onClick={() => void run("review", reviewRoutine)}
                    >
                      Review
                    </Button>
                  </div>
                </section>
              )}
              {review && (
                <section
                  className="sh-surface sh-starter-stack"
                  aria-labelledby="starter-reviewed"
                >
                  <h2 id="starter-reviewed" tabIndex={-1} ref={reviewHeading}>
                    Review your routine
                  </h2>
                  <p>
                    Shuffle {preview.playlist.name}.{" "}
                    {starterScheduleLabel(timing)}.
                  </p>
                  {detail && (
                    <p className="sh-caption sh-text-muted">{detail}</p>
                  )}
                  <p>
                    First scheduled run{" "}
                    <time dateTime={review.firstDue}>
                      {formatNextRun(review.firstDue, timing.timezone)}
                    </time>
                    .
                  </p>
                  <p>
                    Activating saves the schedule. The playlist stays as it is
                    until a shuffle runs.
                  </p>
                  <div className="sh-starter-actions">
                    <Button
                      busy={work === "activate"}
                      disabled={!!work && work !== "activate"}
                      onClick={() => void run("activate", activateRoutine)}
                    >
                      Activate
                    </Button>
                  </div>
                </section>
              )}
            </>
          )}
        </>
      )}
    </div>
  );
}

function ScheduleFields({
  timing,
  change,
  disabled,
}: {
  timing: StarterSchedule;
  change: (next: StarterSchedule) => void;
  disabled: boolean;
}) {
  return (
    <fieldset
      id="starter-schedule-fields"
      className="sh-starter-fields"
      disabled={disabled}
      aria-label="Schedule options"
    >
      <Field id="starter-frequency" label="Frequency">
        {(props) => (
          <Select
            {...props}
            value={timing.kind}
            onChange={(event) =>
              change({
                ...timing,
                kind:
                  event.currentTarget.value === "daily" ? "daily" : "weekly",
              })
            }
          >
            <option value="weekly">Weekly</option>
            <option value="daily">Daily</option>
          </Select>
        )}
      </Field>
      {timing.kind === "weekly" && (
        <Field id="starter-weekday" label="Day of the week">
          {(props) => (
            <Select
              {...props}
              value={timing.weekday}
              onChange={(event) => {
                const day = weekdays.find(
                  ([code]) => code === event.currentTarget.value,
                );
                if (day) change({ ...timing, weekday: day[0] });
              }}
            >
              {weekdays.map(([code, label]) => (
                <option value={code} key={code}>
                  {label}
                </option>
              ))}
            </Select>
          )}
        </Field>
      )}
      <Field id="starter-time" label="Time">
        {(props) => (
          <Input
            {...props}
            type="time"
            required
            value={timing.time}
            onChange={(event) =>
              change({ ...timing, time: event.currentTarget.value })
            }
          />
        )}
      </Field>
      <Field
        id="starter-zone"
        label="Time zone"
        help="Use a zone such as America/New_York or Europe/London."
        {...(timing.time && !validStarterSchedule(timing)
          ? { error: "Enter a valid time zone." }
          : {})}
      >
        {(props) => (
          <Input
            {...props}
            type="text"
            required
            list="starter-time-zones"
            autoComplete="off"
            value={timing.timezone}
            onChange={(event) =>
              change({ ...timing, timezone: event.currentTarget.value })
            }
          />
        )}
      </Field>
      <datalist id="starter-time-zones">
        <option value="UTC" />
        {Intl.supportedValuesOf("timeZone").map((zone) => (
          <option key={zone} value={zone} />
        ))}
      </datalist>
    </fieldset>
  );
}

function Example({
  title,
  tracks,
}: {
  title: string;
  tracks: StarterExampleTrack[];
}) {
  return (
    <div className="sh-starter-track-card">
      <h3>{title}</h3>
      <ol aria-label={title}>
        {tracks.map((track) => (
          <li key={track.position}>
            <span
              className="sh-starter-position"
              aria-label={`Position ${track.position}`}
            >
              {track.position}
            </span>
            <span>
              <strong>{track.title}</strong>
              {track.artist && <small>{track.artist}</small>}
            </span>
            {track.locked && <span className="sh-starter-pin">Pinned</span>}
          </li>
        ))}
      </ol>
    </div>
  );
}

function nextRun(registration?: RoutineRegistration) {
  if (registration?.status !== "registered") return null;
  const time =
    registration.next_run_at ??
    (registration.starter_timing?.state === "future"
      ? registration.starter_timing.scheduled_for
      : null);
  return time && Number.isFinite(Date.parse(time))
    ? formatNextRun(time, registration.effective_timezone ?? undefined)
    : null;
}

function registrationText(registration?: RoutineRegistration) {
  if (registration?.status === "paused") return "This routine is paused.";
  if (registration?.status === "workspace_paused")
    return "Scheduling is paused for this workspace.";
  const timing = registration?.starter_timing;
  const next = nextRun(registration);
  if (registration?.status === "registered" && timing?.state === "due")
    return "The scheduled shuffle is due. It may still be catching up.";
  if (registration?.status === "registered" && timing?.state === "missed")
    return next
      ? `The previous slot was missed. Next scheduled shuffle: ${next}.`
      : "The scheduled slot was missed.";
  return next
    ? `Next scheduled shuffle: ${next}.`
    : "The routine is saved. Scheduler registration is pending confirmation.";
}

function ManualShuffle({
  actor,
  accepted,
  client,
  scope,
}: {
  actor: string;
  accepted: Accepted;
  client: RoutineClient;
  scope: string;
}) {
  const { api } = useServices();
  const store = getOperationStore(api, actor);
  const admissions = getAdmissionRegistry(api, actor, store);
  const claims = useSyncExternalStore(
    admissions.subscribe,
    admissions.getSnapshot,
  );
  const operations = useSyncExternalStore(store.subscribe, store.getSnapshot);
  const previous = [...claims.values()]
    .reverse()
    .find(
      (claim) =>
        claim.request.feature === "routines" &&
        claim.request.path === `/api/schedules/${accepted.id}/run` &&
        claim.request.expected.kind === "schedule_run" &&
        claim.request.expected.target === accepted.target,
    );
  const [answer, setAnswer] = useState<RunReview | null>(null);
  const review = answer && matchesReviewedShuffle(answer, accepted.id, accepted.target)
    ? answer
    : null;
  const changed = !!answer && !review;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const lock = useRef(false);
  const entry = previous?.operationId
    ? operations.get(previous.operationId)
    : undefined;
  const unknown = previous?.status === "unknown";
  const pending = unknown || previous?.status === "submitting";
  const deadline = review?.localDeadline;
  const expired = deadline !== undefined && Date.now() >= deadline;
  const resources = unknown
    ? previous.request.resources
    : spotifyResources(accepted.target, review?.resources ?? []);
  const conflict = admissions.conflict(
    resources,
    unknown ? previous.request.key : undefined,
  );

  useEffect(() => {
    if (busy || pending || entry || expired) return;
    let active = true;
    void client.runReview(accepted.id).then(
      (value) => {
        if (active) setAnswer(value);
      },
      (problem) => {
        if (active)
          setError(
            problemMessage(problem, "The manual run could not be reviewed."),
          );
      },
    );
    return () => {
      active = false;
    };
  }, [accepted.id, accepted.target, busy, client, entry?.id, pending, expired]); // Observation updates do not change the signed review.

  async function submit() {
    if (lock.current || conflict || (!unknown && (pending || !review))) return;
    lock.current = true;
    setBusy(true);
    setError("");
    const key = unknown ? previous.request.key : crypto.randomUUID();
    try {
      const current = await readStarterSession(api);
      if (
        current.scope !== scope ||
        !current.available ||
        (unknown &&
          previous.request.starterSessionScope !== undefined &&
          previous.request.starterSessionScope !== current.scope)
      ) {
        setError(
          unknown
            ? "Your starter session changed. The original run request could not be checked."
            : "Your starter session changed. Return to Routines to review this run.",
        );
        return;
      }
      // The account check can outlast the review. An existing request can
      // still be reconciled with its original key after that deadline.
      if (!unknown && deadline !== undefined && Date.now() >= deadline) return;
      const reply = unknown
        ? await admissions.retry(key, actor, current.scope)
        : await admissions.submit(
            {
              key,
              feature: "routines",
              label: `Shuffle now · Routine #${accepted.id}`,
              starterSessionScope: current.scope,
              path: `/api/schedules/${accepted.id}/run`,
              resources,
              body: {
                encoding: "json",
                value: {
                  reviewed_scope: review!.review_binding.scope,
                  starter_session_scope: current.scope,
                },
              },
              expected: { kind: "schedule_run", target: accepted.target },
            },
            actor,
          );
      if (reply.status === "accepted") store.accept(reply.operation);
      else
        throw new ProtocolError(
          "The run response did not identify an accepted operation.",
        );
    } catch (problem) {
      setError(
        admissionUnknown(admissions, key, problem) &&
          admissions.getSnapshot().has(key)
          ? "The manual run is unconfirmed. Check the original run request."
          : problemMessage(problem, "The manual run could not be accepted."),
      );
    } finally {
      lock.current = false;
      setBusy(false);
    }
  }

  const next = nextRun(accepted.registration);
  return (
    <section
      className="sh-starter-stack sh-starter-manual"
      aria-labelledby="starter-manual"
    >
      <h3 id="starter-manual">Review Shuffle now</h3>
      <p>
        This runs the saved routine once.{" "}
        {next
          ? `The next scheduled shuffle stays at ${next}.`
          : "Its schedule stays in place."}
      </p>
      {!pending && !entry && changed && (
        <State kind="error" title="This routine has changed">
          Open its current review in Routines.
        </State>
      )}
      {error && (
        <State kind="error" title="Manual shuffle needs attention">
          {error}
        </State>
      )}
      {!review && !pending && !entry && (changed || error) && (
        <Link className="sh-button-secondary" to={routineLink(accepted.id)}>
          Review this routine in Routines
        </Link>
      )}
      {!review && !pending && !entry && !changed && !error && (
        <p role="status">Loading manual run review…</p>
      )}
      {!entry && review && !unknown && <RunPreview review={review} />}
      {!entry && review && !unknown && (
        <ul className="sh-starter-candidates">
          {review.resources.map((resource, index) => (
            <li key={index}>
              {resource.resource_name ?? "Playlist"} ·{" "}
              {resource.access === "write" ? "May change" : "Read only"}
            </li>
          ))}
        </ul>
      )}
      {conflict && !entry && (
        <p role="status">
          {admissions.notice(conflict)}
        </p>
      )}
      {!entry && (review || unknown) && (
        <div className="sh-starter-actions">
          <RunConfirmation
            review={pending ? null : review}
            busy={busy || previous?.status === "submitting"}
            disabled={!!conflict}
            onClick={() => void submit()}
          >
            {unknown ? "Check the same run request" : "Run reviewed shuffle"}
          </RunConfirmation>
        </div>
      )}
      {entry?.operation && previous && (
        <>
          <OperationView operation={entry.operation} />
          <OperationRestoration
            operation={entry.operation}
            requestKey={previous.request.key}
            actor={actor}
          />
        </>
      )}
      {entry?.observation === "unavailable" && (
        <div className="sh-starter-actions">
          <Button variant="secondary" onClick={() => store.observe(entry.id)}>
            Check operation #{entry.id}
          </Button>
        </div>
      )}
    </section>
  );
}
