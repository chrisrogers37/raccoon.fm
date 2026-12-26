import { useEffect, useRef, useState } from "react";
import { useLocation } from "react-router";
import type { ApiClient, ApiRequestInit } from "../../api/client";
import { ApiRequestError } from "../../api/errors";
import { record } from "../../api/guards";
import { useServices } from "../../auth/SessionProvider";
import { Button, Input, Toggle } from "../../components/ui/controls";

type TypeChoice = { value: string; label: string; enabled: boolean };
type Settings = {
  workspace_id: number; available: boolean; recipient: string | null;
  alternate: boolean; pending: string | null; types: TypeChoice[];
  manual_routine_failures?: "activity_only";
  scheduled_routine_alerts?: "per_type";
};
type Change =
  | { action: "preference"; type: string; enabled: boolean }
  | { action: "replace"; address: string }
  | { action: "confirm"; token: string }
  | { action: "cancel" | "use_sign_in" };

function validSettings(data: unknown, workspaceId: number): data is Settings {
  return record(data) && data.workspace_id === workspaceId && typeof data.available === "boolean"
    && typeof data.alternate === "boolean" && (data.recipient === null || typeof data.recipient === "string")
    && (data.pending === null || typeof data.pending === "string") && Array.isArray(data.types)
    && data.types.every(t => record(t) && typeof t.value === "string" && typeof t.label === "string"
      && typeof t.enabled === "boolean");
}

async function requestSettings(api: ApiClient, workspaceId: number, init: ApiRequestInit) {
  const response = await api.request<unknown>("/api/activity/email", { allowBareDto: true, ...init });
  if (response.status !== "completed" || !validSettings(response.data, workspaceId)) throw new Error();
  return response.data;
}

export function ActivityEmail({ workspaceId, action }: { workspaceId: number; action?: string | undefined }) {
  const { api } = useServices();
  const [settings, setSettings] = useState<Settings | null>(null);
  const [address, setAddress] = useState("");
  const [code, setCode] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const writing = useRef(false);
  const [revision, setRevision] = useState(0);
  const { hash } = useLocation();
  const heading = useRef<HTMLHeadingElement>(null);
  const loaded = settings !== null;

  // The section has its height only once its settings are there.
  useEffect(() => {
    if (hash !== "#activity-email" || !loaded) return;
    heading.current?.focus({ preventScroll: true });
    heading.current?.scrollIntoView({ block: "start", behavior: "instant" });
  }, [hash, loaded]);

  useEffect(() => {
    const match = /^#verify-activity-email=([A-Za-z0-9_-]{43})$/u.exec(window.location.hash);
    if (match?.[1]) {
      setCode(match[1]);
      window.history.replaceState(window.history.state, "", window.location.pathname + window.location.search);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    async function load() {
      try {
        const loaded = await requestSettings(api, workspaceId, { cache: "no-store", signal: controller.signal });
        if (!controller.signal.aborted) setSettings(loaded);
      } catch {
        if (!controller.signal.aborted) setError("Activity email settings could not be loaded.");
      }
    }
    void load();
    return () => controller.abort();
  }, [api, workspaceId, revision]);

  async function change(change: Change) {
    if (writing.current || !settings) return;
    writing.current = true;
    setBusy(true);
    setError("");
    try {
      setSettings(await requestSettings(api, workspaceId, {
        method: "POST", json: { workspace_id: workspaceId, ...change },
      }));
      if (change.action === "replace") setAddress("");
      if (change.action !== "preference") setCode("");
    } catch (cause) {
      setSettings(null);
      setError(cause instanceof ApiRequestError ? cause.message : "The change could not be confirmed.");
      setRevision(value => value + 1);
    } finally {
      setBusy(false);
      writing.current = false;
    }
  }

  const toggle = (t: TypeChoice) => <Toggle key={t.value} label={t.label} checked={t.enabled}
    onChange={enabled => void change({ action: "preference", type: t.value, enabled })} />;
  const problem = settings?.types.find(t => t.value === "routine_problem");
  const types = settings?.types.filter(t => t !== problem) ?? [];

  return <section className="sh-settings-section" aria-labelledby="activity-email-title">
    <h2 id="activity-email-title" className="sh-heading" ref={heading} tabIndex={-1}>Activity email</h2>
    {error && <p role="alert" className="sh-field-error">{error}</p>}
    {!settings ? error
      ? <Button variant="secondary" onClick={() => { setError(""); setRevision(value => value + 1); }}>Reload email settings</Button>
      : <p role="status">Loading email settings…</p>
      : <fieldset disabled={busy} aria-busy={busy} className="sh-settings-fields">
        <legend className="sh-field-label">Recipient</legend>
        <p>{settings.recipient
          ? <>{settings.alternate ? "Verified alternate address" : "Verified sign-in address"} · {settings.recipient}</>
          : "Enter your sign-in address or another email address below to verify it by email."}</p>
        {!settings.available && <p role="status">Activity email delivery is currently unavailable.</p>}
        {action && <p role="status">{action === "replace" ? "Enter a new address to request verification."
          : action === "use_sign_in" ? (settings.alternate ? "Review switching to your sign-in address." : "No alternate address is active.")
          : !settings.pending ? "There is no pending address to verify or cancel."
          : action === "confirm" ? "Enter your verification code here." : "Review the pending address before canceling."}</p>}
        {settings.pending && <div>
          <p role="status">Activity email is paused while you confirm {settings.pending}.</p>
          <p className="sh-field-help">If the code expires or the message doesn’t arrive, request a new verification email.</p>
          {(!action || action === "confirm") && <form onSubmit={event => { event.preventDefault(); void change({ action: "confirm", token: code }); }}>
            <label>Verification code <Input required autoComplete="off" value={code}
              onChange={event => setCode(event.target.value.trim())} /></label>
            <Button type="submit" variant="secondary" disabled={!code}>Confirm address</Button>
          </form>}
          {(!action || action === "cancel") && <Button variant="secondary" onClick={() => void change({ action: "cancel" })}>Cancel replacement</Button>}
        </div>}
        {settings.alternate && (!action || action === "use_sign_in") && <Button variant="secondary"
          onClick={() => void change({ action: "use_sign_in" })}>Use sign-in address</Button>}
        {(!action || action === "replace") && <form onSubmit={event => { event.preventDefault(); void change({ action: "replace", address }); }}>
          <label>{settings.recipient ? "Alternate email address" : "Email address"} <Input type="email" required maxLength={254} value={address}
            onChange={event => setAddress(event.target.value)} /></label>
          <Button type="submit" variant="secondary" disabled={!settings.available}>Send verification email</Button>
        </form>}
        {settings.manual_routine_failures === "activity_only" && settings.scheduled_routine_alerts === "per_type" && (
          <p className="sh-field-help">
            Run now failures appear in Activity only. Choose which scheduled routine alerts and other events to email.
            Turning off email keeps your Activity history.
          </p>
        )}
        {!action && problem && <div>
          {toggle(problem)}
          <p className="sh-field-help">
            You get an email when a routine starts failing, stops partway, needs your review, can’t start at its set
            time until you act, misses that time twice in a row, or pauses because of the Spotify connection.
          </p>
        </div>}
        {!action && <details>
          <summary className="sh-field-label">Activity types ({types.filter(t => t.enabled).length} selected)</summary>
          <p className="sh-field-help">Select the types you want. Turning a type off cancels its queued emails.</p>
          {types.map(toggle)}
        </details>}
      </fieldset>}
  </section>;
}
