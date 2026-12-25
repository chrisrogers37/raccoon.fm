import { useEffect, useId, useRef, useState } from "react";
import type { FormEvent } from "react";
import type { SettingsContext } from "../../api/contracts";
import { ApiRequestError, retryDeadline } from "../../api/errors";
import { useServices } from "../../auth/SessionProvider";
import { Button, Field, Input, Select } from "../../components/ui/controls";
import { State } from "../../components/ui/States";
import { Toast } from "../../components/ui/Toast";
import { useNavigationBlocker } from "../../navigation/NavigationGuard";
import {
  draftFromSettings,
  isDirty,
  loadSettings,
  maxSnapshotLimit,
  savedOptions,
  saveSettings,
  settingsProblem,
  storageHelp,
  validateDraft,
} from "./model";
import type { FieldErrors, SettingsDraft, SettingsProblem } from "./model";
const labels: Record<keyof SettingsDraft, string> = {
  default_algorithm: "Default shuffle algorithm",
  default_algorithm_params: "Shuffle options",
  theme: "Theme preference",
  notifications_enabled: "Legacy notification preference",
  auto_snapshot_enabled: "Save a snapshot before shuffling",
  max_snapshots_per_playlist: "Maximum snapshots per playlist",
  dashboard_show_recent_activity: "Show recent activity",
};
function useRetrySeconds(until: number): number {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    setNow(Date.now());
    if (until <= Date.now()) return;
    const timer = setInterval(() => {
      const current = Date.now();
      setNow(current);
      if (current >= until) clearInterval(timer);
    }, 250);
    return () => clearInterval(timer);
  }, [until]);
  return Math.max(0, Math.ceil((until - now) / 1000));
}
function SettingsToggle({
  name,
  checked,
  help,
  error,
  onChange,
}: {
  name: "auto_snapshot_enabled" | "dashboard_show_recent_activity" | "notifications_enabled";
  checked: boolean;
  help: string;
  error?: string;
  onChange: (checked: boolean) => void;
}) {
  return (
    <div className="sh-field">
      <label className="sh-toggle" htmlFor={name}>
        <span className="sh-field-label">{labels[name]}</span>
        <input
          type="checkbox"
          id={name}
          name={name}
          checked={checked}
          aria-describedby={`${name}-help${error ? ` ${name}-error` : ""}`}
          aria-invalid={error ? true : undefined}
          onChange={(event) => onChange(event.currentTarget.checked)}
        />
      </label>
      <p className="sh-field-help" id={`${name}-help`}>
        {help}
      </p>
      {error && (
        <p className="sh-field-error" id={`${name}-error`}>
          {error}
        </p>
      )}
    </div>
  );
}
export function SettingsPage() {
  const { api } = useServices(),
    id = useId();
  const [context, setContext] = useState<SettingsContext | null>(null),
    [draft, setDraft] = useState<SettingsDraft | null>(null),
    [loadError, setLoadError] = useState(""),
    [reload, setReload] = useState(0),
    [loading, setLoading] = useState(true),
    [saving, setSaving] = useState(false),
    [fields, setFields] = useState<FieldErrors>({}),
    [problem, setProblem] = useState<SettingsProblem | null>(null),
    [retryUntil, setRetryUntil] = useState(0),
    [toast, setToast] = useState<{ id: string; message: string } | null>(null);
  const inFlight = useRef(false),
    mounted = useRef(false),
    read = useRef<{
      attempt: number;
      promise: Promise<SettingsContext>;
    } | null>(null),
    errorRef = useRef<HTMLDivElement>(null),
    limitRef = useRef<HTMLInputElement>(null),
    saveSequence = useRef(0);
  const seconds = useRetrySeconds(retryUntil),
    dirty = !!context && !!draft && isDirty(draft, context.settings);
  useNavigationBlocker(
    `${id}-settings`,
    dirty || saving,
    saving
      ? "A settings save is still waiting for a response. Leaving will not cancel it. Unsaved changes on this page will be lost."
      : "Your unsaved settings will be lost.",
  );
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  useEffect(() => {
    let active = true;
    setLoading(true);
    setLoadError("");
    if (read.current?.attempt !== reload)
      read.current = { attempt: reload, promise: loadSettings(api) };
    void read.current.promise.then(
      (value) => {
        if (active) {
          setContext(value);
          setDraft(draftFromSettings(value.settings));
          setLoading(false);
        }
      },
      (error) => {
        if (!active) return;
        setLoadError(
          error instanceof ApiRequestError
            ? error.message
            : "The settings response could not be loaded. Please try again.",
        );
        const until = retryDeadline(error, Date.now());
        if (until !== null) setRetryUntil(until);
        setLoading(false);
      },
    );
    return () => {
      active = false;
    };
  }, [api, reload]);
  useEffect(() => {
    if (problem) errorRef.current?.focus();
  }, [problem]);
  function change<K extends keyof SettingsDraft>(
    key: K,
    value: SettingsDraft[K],
  ) {
    setDraft(previous => {
      if (!previous) return previous;
      const next = { ...previous, [key]: value };
      if (key === "default_algorithm") delete next.default_algorithm_params;
      return next;
    });
    setFields((previous) => {
      const next = { ...previous };
      delete next[key];
      if (key === "default_algorithm") delete next.default_algorithm_params;
      return next;
    });
    setToast(null);
  }
  const algorithm = context?.algorithms.find(item => item.class_name === draft?.default_algorithm);
  const options = draft?.default_algorithm_params ?? (algorithm && context ? savedOptions(context.settings, algorithm) : {});
  function setOption(name: string, raw: string) {
    const next = { ...options };
    if (raw === "") delete next[name];
    else next[name] = algorithm?.parameters[name]?.type === "string" ? raw : Number(raw);
    change("default_algorithm_params", next);
  }
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (inFlight.current || seconds > 0 || !draft || !context || (context.revision && !dirty)) return;
    const invalid = validateDraft(draft, algorithm);
    setFields(invalid);
    setProblem(null);
    setToast(null);
    if (Object.keys(invalid).length) {
      if (invalid.default_algorithm_params) document.getElementById("default_algorithm_params")?.focus();
      else limitRef.current?.focus();
      return;
    }
    // Capture before disabling the controls; a resend after a CSRF refusal sends this same body.
    const captured = { ...draft };
    inFlight.current = true;
    setSaving(true);
    try {
      const saved = await saveSettings(api, captured, context);
      if (mounted.current) {
        setContext(saved);
        setDraft(draftFromSettings(saved.settings));
        setFields({});
        setRetryUntil(0);
        setToast({
          id: `${id}-saved-${++saveSequence.current}`,
          message: saved.message || "Settings saved successfully.",
        });
      }
    } catch (error) {
      if (mounted.current) {
        const value = settingsProblem(error);
        setProblem(value);
        setFields(value.fields);
        if (value.retryAfterMs !== null)
          setRetryUntil(Date.now() + value.retryAfterMs);
      }
    } finally {
      inFlight.current = false;
      if (mounted.current) setSaving(false);
    }
  }
  const unavailableDefault =
    !!draft?.default_algorithm &&
    !context?.algorithm_options.some(
      (option) => option.value === draft.default_algorithm,
    );
  return (
    <>
    {loading ? (
      <State kind="loading" title="Loading settings…" />
    ) : loadError ? (
      <State
        kind="error"
        title="Settings could not be loaded"
        action={
          <Button
            aria-disabled={seconds > 0}
            onClick={() => setReload((value) => value + 1)}
          >
            Try again
          </Button>
        }
      >
        <p>{loadError}</p>
        {seconds > 0 && (
          <p aria-live="off">
            Try again in {seconds} {seconds === 1 ? "second" : "seconds"}.
          </p>
        )}
      </State>
    ) : (
      context &&
      draft && (
        <>
          <form
            id="settings-form"
            onSubmit={(event) => {
              void submit(event);
            }}
            noValidate
            aria-busy={saving || undefined}
          >
            <fieldset
              id="settings-fields"
              className="sh-settings-fields"
              disabled={saving}
            >
              <legend className="sr-only">App preferences</legend>
              <section
                className="sh-settings-section"
                aria-labelledby="shuffle-settings-title"
              >
                <h2 className="sh-heading" id="shuffle-settings-title">
                  Shuffle defaults
                </h2>
                <Field
                  id="default_algorithm"
                  label={labels.default_algorithm}
                  help="Pre-select this algorithm when shuffling playlists."
                  {...(fields.default_algorithm
                    ? { error: fields.default_algorithm }
                    : {})}
                >
                  {(props) => (
                    <Select
                      {...props}
                      name="default_algorithm"
                      value={draft.default_algorithm}
                      onChange={(event) =>
                        change(
                          "default_algorithm",
                          event.currentTarget.value,
                        )
                      }
                    >
                      {unavailableDefault && (
                        <option value={draft.default_algorithm}>
                          Saved algorithm (unavailable)
                        </option>
                      )}
                      {context.algorithm_options.map((option) => (
                        <option key={option.value} value={option.value}>
                          {option.label}
                        </option>
                      ))}
                    </Select>
                  )}
                </Field>
                {algorithm && Object.keys(algorithm.parameters).length > 0 && (
                  <div id="default_algorithm_params" tabIndex={-1}>
                    <p className="sh-field-help">
                      Leave an option empty to use the algorithm default. Editing these options replaces your saved options.
                    </p>
                    {Object.entries(algorithm.parameters).map(([name, info]) => (
                      <Field key={name} id={`shuffle-option-${name}`} label={info.description}
                        help={`Default value is ${info.default}.`}>
                        {props => info.type === "string"
                          ? <Select {...props} value={options[name] ?? ""} onChange={event => setOption(name, event.target.value)}>
                              <option value="">Use default</option>
                              {info.options.map(option => <option key={option} value={option}>{option}</option>)}
                            </Select>
                          : <Input {...props} type="number" step={info.type === "integer" ? 1 : "any"}
                              min={info.min} max={info.max} value={options[name] ?? ""} placeholder={String(info.default)}
                              onChange={event => setOption(name, event.target.value)} />}
                      </Field>
                    ))}
                    {fields.default_algorithm_params && <p role="alert">{fields.default_algorithm_params}</p>}
                    <Button type="button" variant="secondary" onClick={() => change("default_algorithm_params", {})}>
                      Reset shuffle options
                    </Button>
                  </div>
                )}
                {unavailableDefault && (
                  <p className="sh-field-help">
                    Your saved algorithm is currently unavailable. Choose an
                    available algorithm before saving.
                  </p>
                )}
              </section>
              <section
                className="sh-settings-section"
                aria-labelledby="history-settings-title"
              >
                <h2 className="sh-heading" id="history-settings-title">
                  Snapshots &amp; History
                </h2>
                <SettingsToggle
                  name="auto_snapshot_enabled"
                  checked={draft.auto_snapshot_enabled}
                  help="Keep the playlist order so you can restore it later."
                  {...(fields.auto_snapshot_enabled
                    ? { error: fields.auto_snapshot_enabled }
                    : {})}
                  onChange={(value) =>
                    change("auto_snapshot_enabled", value)
                  }
                />
                <Field
                  id="max_snapshots_per_playlist"
                  label={labels.max_snapshots_per_playlist}
                  help={`Keep 1–${maxSnapshotLimit} snapshots. The oldest is removed when the limit is reached.`}
                  {...(fields.max_snapshots_per_playlist
                    ? { error: fields.max_snapshots_per_playlist }
                    : {})}
                >
                  {(props) => (
                    <Input
                      {...props}
                      ref={limitRef}
                      type="number"
                      name="max_snapshots_per_playlist"
                      min="1"
                      max={maxSnapshotLimit}
                      step="1"
                      required
                      className="sh-settings-limit"
                      value={draft.max_snapshots_per_playlist}
                      onChange={(event) =>
                        change(
                          "max_snapshots_per_playlist",
                          event.currentTarget.value,
                        )
                      }
                    />
                  )}
                </Field>
                <p className="sh-field-help">{storageHelp}</p>
              </section>
              <section
                className="sh-settings-section"
                aria-labelledby="library-settings-title"
              >
                <h2 className="sh-heading" id="library-settings-title">
                  Library
                </h2>
                <SettingsToggle
                  name="dashboard_show_recent_activity"
                  checked={draft.dashboard_show_recent_activity}
                  help="Show recent shuffle and raid activity in your library."
                  {...(fields.dashboard_show_recent_activity
                    ? { error: fields.dashboard_show_recent_activity }
                    : {})}
                  onChange={(value) =>
                    change("dashboard_show_recent_activity", value)
                  }
                />
              </section>
              <section className="sh-settings-section" aria-labelledby="stored-settings-title">
                <h2 className="sh-heading" id="stored-settings-title">Saved preferences</h2>
                <Field id="theme" label={labels.theme} help="Saving a theme leaves the current appearance unchanged.">
                  {props => <Select {...props} value={draft.theme ?? context.settings.theme}
                    onChange={event => change("theme", event.target.value as SettingsContext["settings"]["theme"])}>
                    <option value="system">System</option>
                    <option value="light">Light</option>
                    <option value="dark">Dark</option>
                  </Select>}
                </Field>
                <SettingsToggle name="notifications_enabled"
                  checked={draft.notifications_enabled ?? context.settings.notifications_enabled}
                  help="This saved preference has no effect on delivery. Choose email alerts by type under Activity email."
                  onChange={value => change("notifications_enabled", value)} />
              </section>
            </fieldset>
            {problem && (
              <div
                id="settings-error"
                className="sh-form-error"
                role="alert"
                tabIndex={-1}
                ref={errorRef}
              >
                <p>{problem.message}</p>
                {Object.keys(fields).length > 0 && (
                  <ul>
                    {(Object.keys(fields) as (keyof SettingsDraft)[]).map(
                      (key) => (
                        <li key={key}>
                          <a
                            href={`#${key}`}
                            onClick={(event) => {
                              event.preventDefault();
                              document.getElementById(key)?.focus();
                            }}
                          >
                            {labels[key]}
                          </a>
                        </li>
                      ),
                    )}
                  </ul>
                )}
              </div>
            )}
            {seconds > 0 && (
              <p
                className="sh-field-help sh-settings-retry"
                aria-live="off"
              >
                Try again in {seconds}{" "}
                {seconds === 1 ? "second" : "seconds"}.
              </p>
            )}
            <div className="sh-settings-save">
              <p className="sh-field-help">Saves your app preferences.</p>
              <Button
                type="submit"
                busy={saving}
                aria-disabled={seconds > 0 || unavailableDefault || (!!context.revision && !dirty)}
              >
                {saving ? "Saving…" : "Save settings"}
              </Button>
            </div>
          </form>
        </>
      )
    )}
    {toast && (
      <Toast
        id={toast.id}
        message={toast.message}
        onDismiss={() => setToast(null)}
      />
    )}
    </>
  );
}
