import { useRef } from "react";
import { Button, Field, Input, Select } from "../../../components/ui/controls";
import { useTasks } from "../../../components/tasks/TaskPanel";
import type { WorkshopToolContext } from "../workspace";
import { ToolFeedback, useRetry, useTools } from "./hooks";
import { parameterErrors, showsSaved } from "./model";
import type { Algorithm } from "../../../api/contracts";

function trackCountReason(count: number) {
  if (count === 0) return "Add tracks before previewing a shuffle.";
  if (count === 1) return "A shuffle needs at least two tracks.";
  return "";
}

export function QuickShuffle({ controller: c, openTool }: WorkshopToolContext) {
  const { t, state, workshop } = useTools(c),
    tasks = useTasks(),
    s = state.algorithm,
    selected = workshop.context?.algorithms.find(
      (a) => a.class_name === s.selected,
    ),
    permission = c.permission("preview"),
    wait = useRetry(s.retryUntil);
  const reason = !permission.allowed
    ? permission.reason
    : trackCountReason(workshop.working.length);
  const invalid =
    !selected ||
    Object.keys(parameterErrors(selected as Algorithm, s.values)).length > 0;
  return (
    <>
      <Button
        variant="secondary"
        busy={s.busy}
        disabled={!!reason || wait > 0}
        aria-describedby="workshop-method"
        onClick={(e) => {
          if (invalid) openTool("algorithms", e.currentTarget);
          else void t.preview();
        }}
      >
        Preview shuffle
      </Button>
      <span
        className={
          reason || (selected && invalid) ? "sh-workshop-quick-info" : "sh-workshop-hidden"
        }
        id="workshop-method"
      >
        {reason ||
          (invalid
            ? "Choose a shuffle method in Shuffle options."
            : `${selected?.name}. Changes this draft only.`)}
      </span>
      {!tasks.stack.some((task) => task.id.endsWith("-algorithms")) &&
        (s.error || wait > 0) && (
          <div className="sh-workshop-quick-info">
            <ToolFeedback value={s} id="workshop-quick-preview" />
          </div>
        )}
    </>
  );
}

export function AlgorithmTool({ controller: c }: WorkshopToolContext) {
  const { t, state, workshop } = useTools(c),
    tasks = useTasks(),
    s = state.algorithm,
    selected = workshop.context?.algorithms.find(
      (a) => a.class_name === s.selected,
    ),
    permission = c.permission("preview"),
    wait = useRetry(s.retryUntil),
    rememberWait = useRetry(state.remember.retryUntil),
    methodSelect = useRef<HTMLSelectElement>(null);
  const reason = !permission.allowed
    ? permission.reason
    : trackCountReason(workshop.working.length);
  const saved = workshop.context?.algorithms.some(
      (a) => a.class_name === workshop.context?.shuffle_method?.algorithm,
    ),
    kept =
      !!workshop.context &&
      showsSaved(
        workshop.context,
        s.selected,
        s.values,
        state.remember.doubted,
      ),
    unavailable = rememberWait > 0 || !c.accessConfirmed();
  return (
    <div className="sh-tools-stack">
      <p>
        Try an arrangement in this draft. Spotify changes only after you review
        and save.
      </p>
      <form
        noValidate
        onSubmit={(e) => {
          e.preventDefault();
          void t.preview().then(async (applied) => {
            if (applied && tasks.narrow)
              for (let i = 0; i < tasks.stack.length; i++) {
                if (!(await tasks.closeTask())) break;
              }
          });
        }}
        className="sh-tools-stack"
      >
        <Field id="tools-algorithm" label="Shuffle algorithm">
          {(props) => (
            <Select
              {...props}
              ref={methodSelect}
              value={s.selected}
              onChange={(e) => t.selectAlgorithm(e.currentTarget.value)}
            >
              {workshop.context?.algorithms.map((a) => (
                <option key={a.class_name} value={a.class_name}>
                  {a.name}
                </option>
              ))}
            </Select>
          )}
        </Field>
        {selected && <p className="sh-tools-muted">{selected.description}</p>}
        {selected &&
          Object.entries(selected.parameters).map(([key, p]) => (
            <Field
              key={`${selected.class_name}-${key}`}
              id={`tools-param-${key}`}
              label={p.description}
              error={s.errors[key] ?? ""}
              help={
                p.type === "string"
                  ? ""
                  : [
                      p.min === undefined ? "" : `Minimum ${p.min}.`,
                      p.max === undefined ? "" : `Maximum ${p.max}.`,
                    ]
                      .filter(Boolean)
                      .join(" ")
              }
            >
              {(props) =>
                p.type === "string" ? (
                  <Select
                    {...props}
                    value={s.values[key] ?? ""}
                    onChange={(e) => t.setParameter(key, e.currentTarget.value)}
                  >
                    {p.options.map((v) => (
                      <option key={v} value={v}>
                        {v}
                      </option>
                    ))}
                  </Select>
                ) : (
                  <Input
                    {...props}
                    type="number"
                    min={p.min}
                    max={p.max}
                    step={p.type === "integer" ? 1 : "any"}
                    value={s.values[key] ?? ""}
                    onChange={(e) => t.setParameter(key, e.currentTarget.value)}
                  />
                )
              }
            </Field>
          ))}
        <p className="sh-tools-muted">
          Held rows stay exactly where they are; another copy of the same track
          can still move. Changing draft tracks or locks while a preview loads
          requires a new preview.
        </p>
        <ToolFeedback value={s} id="tools-preview" />
        <Button
          type="submit"
          busy={s.busy}
          aria-disabled={!!reason || !selected || wait > 0}
          aria-describedby={reason ? "tools-preview-unavailable" : undefined}
        >
          {s.busy ? "Preparing preview…" : "Preview shuffle"}
        </Button>
        {reason && (
          <p id="tools-preview-unavailable" className="sh-tools-muted">
            {reason}
          </p>
        )}
        <ToolFeedback value={state.remember} id="tools-remember" />
        <div className="sh-tools-actions">
          <Button
            variant="secondary"
            busy={state.remember.busy}
            aria-disabled={kept || !selected || unavailable}
            onClick={() => void t.rememberShuffle()}
          >
            {kept ? "Saved for this playlist" : "Remember for this playlist"}
          </Button>
          {saved && (
            <Button
              variant="secondary"
              busy={state.remember.busy}
              aria-disabled={unavailable}
              onClick={(event) => {
                const button = event.currentTarget;
                void t.forgetShuffle().then((done) => {
                  // This button goes away with the saved method. Somebody who
                  // has moved on to another control stays there.
                  const at = document.activeElement;
                  if (done && (at === button || at === document.body))
                    methodSelect.current?.focus();
                });
              }}
            >
              Use my default
            </Button>
          )}
        </div>
      </form>
    </div>
  );
}
