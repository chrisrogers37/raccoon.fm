import { useState, type FormEvent, type ReactNode } from "react";
import { spotifyGrantHeaders } from "../../api/client";
import type { JsonRecord, RoutinePlaylist } from "../../api/contracts";
import { ApiRequestError } from "../../api/errors";
import { useServices } from "../../auth/SessionProvider";
import { playlistCues, playlistLabel } from "../../components/playlist-cue";
import { Button, Input, Select } from "../../components/ui/controls";
import { useNavigationBlocker } from "../../navigation/NavigationGuard";
import { SourceComparison, ComparedSetup, sourceChanges } from "./SetupComparison";
import type { Addition, Comparison, Source } from "./SetupComparison";
import { CheckRuns } from "./CheckRuns";
import { playlistPath } from "./model";
import { deviceTimeZone } from "./timingDisplay";

type Part = { actions: string; count: string; newest: boolean; parents: number[] };
const choices = [
  "Collect",
  "Add",
  "Shuffle",
  "Collect + Add",
  "Collect + Shuffle",
  "Add + Shuffle",
  "Collect + Add + Shuffle",
];
const part = (index: number): Part => ({
  actions: choices[index] ?? "Shuffle",
  count: "3",
  newest: false,
  parents: index ? [index] : [],
});
const weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const intervals = {
  every_6h: "6 hours",
  every_12h: "12 hours",
  daily: "24 hours",
  every_3d: "3 days",
  weekly: "7 days",
};

function steps(node: Part): JsonRecord[] {
  const actions: JsonRecord[] = [];
  if (node.actions.includes("Collect")) actions.push({ action: "collect" });
  if (node.actions.includes("Add")) actions.push({ action: "add", count: Number(node.count) });
  if (node.actions.includes("Shuffle"))
    actions.push(node.newest ? { action: "shuffle", method: "newest_first" } : { action: "shuffle" });
  return actions;
}

// The refusals that name a limit. Another review leads to the same answer.
const routineLimits = ["routine_user_limit", "routine_target_limit"];

type Step = { action: string; method?: string; count?: number };
type Draft = {
  nodes?: { id: number; depends_on: number[]; steps: Step[] }[];
  steps?: Step[];
  trigger: { kind: string; time?: string; timezone?: string; weekday?: string; interval?: keyof typeof intervals };
  execution: { support: string };
  prerequisites: string[];
};
type Review = {
  routine?: Draft;
  comparison?: Comparison & { routine?: Draft };
  preview?: { consequences: string[] };
  approval?: JsonRecord;
  blocked_reason?: string;
  blocked_message?: string;
};
type Receipt = { status: "activated" | "unresolved"; routines?: number; graph_ref?: string; accepted_at?: string };

function DraftSummary({ review, name }: { review: Review; name: string | undefined }) {
  const { comparison, preview } = review;
  const routine = comparison?.routine ?? review.routine;
  if (!routine)
    return comparison ? (
      <div className="sh-run-preview" role="status">
        <strong>Setup draft only · {name}</strong>
        <p>Nothing has been saved or run.</p>
        <ComparedSetup result={comparison} />
      </div>
    ) : null;
  const { trigger } = routine;
  const nodes = routine.nodes ?? [{ id: 1, depends_on: [], steps: routine.steps ?? [] }];
  const when =
    trigger.kind === "after_success"
      ? "After another routine succeeds"
      : trigger.interval
        ? "Every " + intervals[trigger.interval]
        : (trigger.weekday ?? "Daily") + " at " + trigger.time;
  return (
    <div className="sh-run-preview" role="status">
      <strong>
        {preview ? "Review before activation" : "Draft only"} · {name ?? "No playlist selected"}
      </strong>
      <p>
        {when} {trigger.timezone}. Nothing has been saved or run.
      </p>
      {trigger.time && <p>A repeated clock hour may trigger this schedule twice.</p>}
      <ol>
        {nodes.map((node) => (
          <li key={node.id}>
            {node.steps
              .map((step) =>
                step.action === "add"
                  ? "Add up to " + step.count
                  : step.action === "collect"
                    ? "Collect"
                    : step.method === "newest_first"
                      ? "Newest First"
                      : "Shuffle",
              )
              .join(" → ")}
            {node.depends_on.length > 0 && <> after {node.depends_on.join(" and ")} succeed in this run</>}
          </li>
        ))}
      </ol>
      {comparison ? (
        <ComparedSetup result={comparison} />
      ) : (
        <p>Before saving · {routine.prerequisites.map((code) => code.replaceAll("_", " ")).join(", ")}</p>
      )}
      {routine.execution.support !== "supported" && (
        <p>This combination can be drafted only. Separate the steps into linked routines.</p>
      )}
      {review.blocked_reason && (
        <p>
          Activation is unavailable.{" "}
          {review.blocked_message ?? "Check existing routines, pins and playlist setup."}
        </p>
      )}
      {preview?.consequences.map((line) => (
        <p key={line}>{line}</p>
      ))}
    </div>
  );
}

export function GraphEditor({
  playlists,
  grant,
  signal,
  onSaved,
  recheck,
}: {
  playlists: RoutinePlaylist[];
  grant: string | undefined;
  signal: AbortSignal | null;
  onSaved: () => void;
  recheck: () => void;
}) {
  const { api } = useServices();
  const [target, setTarget] = useState("");
  const [parts, setParts] = useState([part(0)]);
  const [kind, setKind] = useState("weekly");
  const [day, setDay] = useState("fri");
  const [time, setTime] = useState("08:00");
  const [zone, setZone] = useState(deviceTimeZone);
  const [interval, setIntervalValue] = useState("weekly");
  const [pin, setPin] = useState("");
  const [position, setPosition] = useState("1");
  const [sources, setSources] = useState<Addition[]>([]);
  const [saved, setSaved] = useState<Source[]>([]);
  const [limits, setLimits] = useState<Record<string, string>>({});
  const [automaticCount, setAutomaticCount] = useState("");
  const [collection, setCollection] = useState("");
  const [replace, setReplace] = useState(false);
  const [automatic, setAutomatic] = useState("");
  const [review, setReview] = useState<Review>();
  const [decision, setDecision] = useState<{
    body: JsonRecord;
    path: string;
    name: string;
    count: number;
  }>();
  const [message, setMessage] = useState<ReactNode>("");
  const [busy, setBusy] = useState(false);
  const [unknown, setUnknown] = useState(false);
  const [dirty, setDirty] = useState(false);
  const selected = signal && playlists.find((p) => p.id === target);
  const cues = playlistCues(playlists);
  const selectedName = selected ? playlistLabel(selected, cues) : undefined;
  const path = target ? "/api" + playlistPath(target) + "/routines/graph/" : "";
  useNavigationBlocker(
    "routine-sequence",
    dirty || unknown || busy,
    unknown
      ? "Activation is unconfirmed. Leaving loses this receipt check. Leave anyway?"
      : "This routine draft is only on this page. Leave without saving?",
  );

  function invalidate() {
    setDirty(true);
    setReview(undefined);
    setDecision(undefined);
    setMessage("");
  }
  function patch(index: number, update: Partial<Part>) {
    invalidate();
    setParts(parts.map((value, i) => (i === index ? { ...value, ...update } : value)));
  }
  function proposal(setupOnly: boolean) {
    const trigger: JsonRecord = { kind };
    if (kind !== "after_success") trigger.timezone = zone;
    if (kind === "interval") trigger.interval = interval;
    if (kind === "daily" || kind === "weekly") trigger.time = time;
    if (kind === "weekly") trigger.weekday = day;
    const routine: JsonRecord = { trigger };
    if (parts.length === 1) routine.steps = steps(parts[0]!);
    else routine.nodes = parts.map((node, i) => ({ id: i + 1, depends_on: node.parents, steps: steps(node) }));
    if (!target) return routine;
    const changes = sourceChanges(sources, limits);
    if (collection)
      changes.push({ op: replace ? "replace_collection" : "link_collection", playlist_ref: collection });
    if (automatic) {
      const change: JsonRecord = { op: "set_automatic_add", enabled: automatic === "on" };
      if (automaticCount) change.count = Number(automaticCount);
      changes.push(change);
    }
    const data: JsonRecord = setupOnly ? {} : { routine };
    if (changes.length) data.changes = changes;
    if (pin) data.pin = { action: pin, position: Number(position) };
    return data;
  }
  async function post<T>(endpoint: string, json: JsonRecord) {
    const result = await api.request<T>(endpoint, {
      method: "POST",
      headers: spotifyGrantHeaders(endpoint === "/api/routines/draft" ? undefined : grant),
      signal,
      json,
      cache: "no-store",
    });
    if (result.status !== "completed") throw new Error("Incomplete response");
    return result.data;
  }
  async function submit(event: FormEvent, setupOnly = false) {
    event.preventDefault();
    if (busy || signal?.aborted || unknown || (target && !selected)) return;
    invalidate();
    setBusy(true);
    try {
      const data = proposal(setupOnly);
      const result = await post<Review>(target ? path + "review" : "/api/routines/draft", data);
      if (signal?.aborted) return;
      if (!result.routine && !result.comparison) throw new Error("Missing draft");
      if (result.comparison?.saved_sources) setSaved(result.comparison.saved_sources);
      setReview(result);
      if (
        target &&
        selected &&
        result.approval &&
        result.preview?.consequences.length &&
        !setupOnly &&
        result.comparison?.routine?.nodes
      )
        setDecision({
          body: { proposal: data, approval: result.approval },
          path,
          name: playlistLabel(selected, cues),
          count: result.comparison.routine.nodes.length,
        });
    } catch (error) {
      if (signal?.aborted) return;
      if (error instanceof ApiRequestError && error.error.error_code === "session_changed") recheck();
      setMessage("Could not review this draft. Check the timing, playlist and steps, then try again.");
    } finally {
      setBusy(false);
    }
  }
  async function confirm(check: boolean) {
    if (!decision || busy || !signal || signal.aborted || (!check && !selected)) return;
    setBusy(true);
    setMessage("");
    try {
      const receipt = await post<Receipt>(
        decision.path + (check ? "receipt" : "activate"),
        check ? decision.body : { ...decision.body, confirmed: true },
      );
      if (signal?.aborted) return;
      if (
        receipt.status !== "activated" ||
        !receipt.graph_ref ||
        !receipt.accepted_at ||
        receipt.routines !== decision.count
      )
        throw new Error("No receipt");
      setMessage(
        <>
          Activated {receipt.routines} routines at {receipt.accepted_at}. No run was started. Receipt{" "}
          {receipt.graph_ref}. <CheckRuns />
        </>,
      );
      setDecision(undefined);
      setReview(undefined);
      setUnknown(false);
      setDirty(false);
      onSaved();
    } catch (error) {
      if (signal?.aborted) return;
      if (error instanceof ApiRequestError && error.error.error_code === "session_changed") recheck();
      if (!unknown && error instanceof ApiRequestError && error.status < 500) {
        invalidate();
        setMessage(
          routineLimits.includes(error.error.error_code)
            ? `Activation is unavailable. ${error.message}`
            : "This review is no longer valid. Review the current sequence before activating.",
        );
      } else {
        setUnknown(true);
        setMessage("Activation is unconfirmed. Check the receipt before trying the same approval again.");
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <details className="sh-graph-editor">
      <summary>Draft a routine or sequence</summary>
      <form onSubmit={submit} onChange={invalidate}>
        <fieldset disabled={busy || unknown}>
          <legend>Shared schedule</legend>
          <div className="sh-graph-fields">
            <label>
              Sequence playlist
              <Select
                value={target}
                disabled={!target && playlists.length === 0}
                onChange={(e) => {
                  setTarget(e.target.value);
                  setCollection("");
                  setSources([]);
                  setSaved([]);
                  setLimits({});
                  setAutomaticCount("");
                  setAutomatic("");
                  setPin("");
                  setReplace(false);
                }}
              >
                <option value="">Draft without a playlist</option>
                {target && !selected && <option value={target} disabled>Playlist unavailable</option>}
                {playlists.map((p) => (
                  <option key={p.id} value={p.id}>
                    {playlistLabel(p, cues)}
                  </option>
                ))}
              </Select>
            </label>
            <label>
              Start
              <Select value={kind} onChange={(e) => setKind(e.target.value)}>
                <option value="weekly">Weekly</option>
                <option value="daily">Daily</option>
                <option value="interval">Every interval</option>
                {parts.length === 1 && <option value="after_success">After success · draft only</option>}
              </Select>
            </label>
            {kind === "weekly" && (
              <label>
                Day of week
                <Select value={day} onChange={(e) => setDay(e.target.value)}>
                  {weekdays.map((day) => (
                    <option key={day} value={day.slice(0, 3).toLowerCase()}>
                      {day}
                    </option>
                  ))}
                </Select>
              </label>
            )}
            {kind === "interval" ? (
              <label>
                Interval
                <Select value={interval} onChange={(e) => setIntervalValue(e.target.value)}>
                  {Object.entries(intervals).map(([id, label]) => (
                    <option key={id} value={id}>
                      {label}
                    </option>
                  ))}
                </Select>
              </label>
            ) : (
              kind !== "after_success" && (
                <label>
                  Start time
                  <Input type="time" required value={time} onChange={(e) => setTime(e.target.value)} />
                </label>
              )
            )}
            {kind !== "after_success" && (
              <label>
                Time zone
                <Input required maxLength={64} value={zone} onChange={(e) => setZone(e.target.value)} />
              </label>
            )}
          </div>
        </fieldset>
        {parts.map((node, index) => (
          <fieldset key={index} disabled={busy || unknown}>
            <legend>Routine {index + 1}</legend>
            <div className="sh-graph-fields">
              <label>
                Steps
                <Select value={node.actions} onChange={(e) => patch(index, { actions: e.target.value })}>
                  {choices.map((choice) => (
                    <option key={choice}>{choice}</option>
                  ))}
                </Select>
              </label>
              {node.actions.includes("Add") && (
                <label>
                  Maximum to add
                  <Input
                    type="number"
                    min={1}
                    max={50}
                    required
                    value={node.count}
                    onChange={(e) => patch(index, { count: e.target.value })}
                  />
                </label>
              )}
              {node.actions.includes("Shuffle") && (
                <label>
                  Order
                  <Select
                    value={node.newest ? "newest" : "shuffle"}
                    onChange={(e) => patch(index, { newest: e.target.value === "newest" })}
                  >
                    <option value="shuffle">Shuffle</option>
                    <option value="newest">Newest First</option>
                  </Select>
                </label>
              )}
            </div>
            {index > 0 && (
              <div className="sh-graph-parents">
                Wait for
                {parts.slice(0, index).map((_, i) => (
                  <label key={i}>
                    <input
                      type="checkbox"
                      checked={node.parents.includes(i + 1)}
                      onChange={(e) =>
                        patch(index, {
                          parents: e.target.checked
                            ? [...node.parents, i + 1].sort((a, b) => a - b)
                            : node.parents.filter((id) => id !== i + 1),
                        })
                      }
                    />{" "}
                    Routine {i + 1}
                  </label>
                ))}
                {!node.parents.length && <span>Starts at the shared schedule.</span>}
              </div>
            )}
          </fieldset>
        ))}
        <p>
          Linked routines wait for all selected routines to verify success in the same run. Add moves tracks from
          the collection to the front. Ordering applies to the whole playlist and honors active pins.
        </p>
        <div className="sh-graph-parents">
          <Button
            type="button"
            variant="secondary"
            disabled={parts.length >= 12 || kind === "after_success" || busy || unknown}
            onClick={() => {
              invalidate();
              setParts([...parts, part(parts.length)]);
            }}
          >
            Add linked routine
          </Button>
          {parts.length > 1 && (
            <Button
              type="button"
              variant="secondary"
              disabled={busy || unknown}
              onClick={() => {
                invalidate();
                setParts(parts.slice(0, -1));
              }}
            >
              Remove last routine
            </Button>
          )}
        </div>
        {target && (
          <fieldset disabled={busy || unknown}>
            <legend>Compare playlist setup</legend>
            <p>Proposed setup changes are for comparison only. Save them separately before activation.</p>
            <SourceComparison
              playlists={playlists.filter((item) => item.id !== target)}
              cues={cues}
              rows={sources}
              saved={saved}
              limits={limits}
              onChange={(next) => {
                invalidate();
                setSources(next);
              }}
              onLimit={(next) => {
                invalidate();
                setLimits(next);
              }}
            />
            <div className="sh-graph-fields">
              <label>
                Collection
                <Select value={collection} onChange={(e) => setCollection(e.target.value)}>
                  <option value="">Keep current choice</option>
                  {playlists
                    .filter((p) => p.id !== target)
                    .map((p) => (
                      <option key={p.id} value={p.id}>
                        {playlistLabel(p, cues)}
                      </option>
                    ))}
                </Select>
              </label>
              {collection && (
                <label>
                  <input type="checkbox" checked={replace} onChange={(e) => setReplace(e.target.checked)} />{" "}
                  Replace existing link
                </label>
              )}
              <label>
                Automatic additions
                <Select value={automatic} onChange={(e) => setAutomatic(e.target.value)}>
                  <option value="">Keep current setting</option>
                  <option value="on">Turn on</option>
                  <option value="off">Turn off</option>
                </Select>
              </label>
              {automatic && (
                <label>
                  Automatic additions per run
                  <Input
                    type="number"
                    min={1}
                    max={50}
                    value={automaticCount}
                    onChange={(e) => setAutomaticCount(e.target.value)}
                  />
                </label>
              )}
              <label>
                Exact copy
                <Select value={pin} onChange={(e) => setPin(e.target.value)}>
                  <option value="">No pin check</option>
                  <option value="keep">Keep existing pin</option>
                  <option value="pin">Pin</option>
                  <option value="unpin">Unpin</option>
                </Select>
              </label>
              {pin && (
                <label>
                  Track position
                  <Input
                    type="number"
                    required
                    min={1}
                    max={10000}
                    value={position}
                    onChange={(e) => setPosition(e.target.value)}
                  />
                </label>
              )}
            </div>
            <Button type="button" variant="secondary" onClick={(e) => submit(e, true)}>
              Compare setup only
            </Button>
          </fieldset>
        )}
        <Button type="submit" disabled={busy || unknown || (!!target && !selected)}>
          Review draft
        </Button>
      </form>
      {review && <DraftSummary review={review} name={decision?.name ?? selectedName} />}
      {decision && !selected && <p>This playlist is no longer listed. Activation is unavailable.</p>}
      {decision && (
        <div className="sh-graph-parents">
          {unknown && (
            <Button variant="secondary" disabled={busy} onClick={() => confirm(true)}>
              Check activation receipt
            </Button>
          )}
          <Button disabled={busy || !selected} onClick={() => confirm(false)}>
            {unknown ? "Retry same approval" : "Activate reviewed sequence"}
          </Button>
        </div>
      )}
      {message && <p role="status">{message}</p>}
      {(dirty || unknown) && (
        <Button
          variant="secondary"
          disabled={busy}
          onClick={() => {
            setDirty(false);
            setUnknown(false);
            setReview(undefined);
            setDecision(undefined);
            setMessage("");
          }}
        >
          {unknown ? "Dismiss receipt check" : "Dismiss draft"}
        </Button>
      )}
    </details>
  );
}
