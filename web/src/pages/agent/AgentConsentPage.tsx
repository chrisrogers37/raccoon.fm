import { useLayoutEffect, useRef, useState } from "react";
import { Link, useLocation } from "react-router";
import { ApiRequestError, isOutcomeUnknown } from "../../api/errors";
import { useServices } from "../../auth/SessionProvider";
import { Button, Field, Select } from "../../components/ui/controls";
import type { AgentAccount } from "./AgentSetup";
import { agentAccess, cliDisplayName, decide, readConsent } from "./model";
import type { Consent } from "./model";

const expired = "This request has expired or was already used. Start it again from your client.";
const loadFailed = "This request could not be loaded. Try again.";

function reason(error: unknown, fallback: string, unknown?: string): string {
  if (error instanceof ApiRequestError && error.status === 404) return expired;
  if (unknown && isOutcomeUnknown(error)) return unknown;
  return error instanceof ApiRequestError && error.status < 500 ? error.message : fallback;
}

/** The signed-in owner decides whether one agent client may read this workspace. First-party, no client-supplied text. */
export function AgentConsentPage({ request, account }: { request: string; account: AgentAccount }) {
  const location = useLocation();
  return <ConsentRequest key={`${location.key}:${request}`} request={request} account={account} />;
}

function ConsentRequest({ request, account }: { request: string; account: AgentAccount }) {
  const { api } = useServices();
  const [consent, setConsent] = useState<Consent | null>(null);
  const [load, setLoad] = useState({ notice: "" });
  const [problem, setProblem] = useState("");
  const [fatal, setFatal] = useState(false);
  const [replace, setReplace] = useState("");
  const [busy, setBusy] = useState(false);
  const [leaving, setLeaving] = useState(false);
  const destination = consent?.client_name === "Claude" ? "claude.ai" : "your local computer";
  const cli = consent?.client_name === cliDisplayName;
  const deciding = useRef(false);
  const lifetime = useRef<AbortSignal | null>(null);

  useLayoutEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller.signal;
    setConsent(null);
    setProblem("");
    readConsent(api, request, controller.signal).then((next) => {
      if (controller.signal.aborted) return;
      setConsent(next);
      setProblem(load.notice);
    }, (error: unknown) => {
      if (controller.signal.aborted) return;
      setFatal(error instanceof ApiRequestError && error.status < 500 && error.status !== 429);
      setProblem(reason(error, loadFailed));
    });
    return () => controller.abort();
  }, [api, request, load]);

  async function answer(allow: boolean) {
    const signal = lifetime.current;
    if (!signal || signal.aborted || deciding.current) return;
    const replacement = allow && replace ? replace : null;
    deciding.current = true;
    setBusy(true);
    setProblem("");
    try {
      const url = await decide(api, request, allow, replacement);
      if (signal.aborted) return;
      setLeaving(true);
      window.location.assign(url);
    } catch (error) {
      if (signal.aborted) return;
      setLeaving(false);
      if (!cli && allow && error instanceof ApiRequestError && error.status === 409) {
        setReplace("");
        setLoad({ notice: replacement ? "That connection is no longer available. Choose again." : error.message });
      } else {
        if (error instanceof ApiRequestError && error.status === 404) setFatal(true);
        setProblem(reason(error, "The answer could not be sent. Try again.",
          cli ? "We couldn’t confirm the answer. Check CLI sessions before trying again."
            : "We couldn’t confirm the answer. Check Agent connections before trying again."));
      }
      deciding.current = false;
      setBusy(false);
    }
  }

  return (
    <div className="sh-container sh-settings-page">
      <div className="sh-settings-content sh-agent-page">
        <section className="sh-settings-section" aria-labelledby="agent-consent-title" aria-busy={busy && !leaving}>
          <h1 className="sh-heading" id="agent-consent-title" tabIndex={-1}>
            {consent ? `Let ${consent.client_name} read your workspace?` : "Connect an agent"}
          </h1>
          {problem && <p className="sh-field-error" role="alert">{problem}</p>}
          {!consent && !problem && <p role="status">Loading the request…</p>}
          {!consent && problem && !fatal && (
            <Button variant="secondary" onClick={() => setLoad({ ...load })}>Retry loading request</Button>
          )}
          {fatal && <p><Link className="sh-settings-link" to="/settings">Back to Settings</Link></p>}
          {consent && !fatal && !leaving && (
            <>
              <dl className="sh-agent-facts">
                <div><dt>Account</dt><dd>{account.name}</dd></div>
                <div><dt>Workspace</dt><dd>{account.workspace}</dd></div>
              </dl>
              {cli ? (
                <p>Only approve if you just ran <code>raccoon auth login</code> on this computer.
                  The CLI can read your workspace status, Library settings, routines, activity, email preferences,
                  pins, snapshot details and this session’s playlist history. Changes start turned off. {agentAccess.privacy}</p>
              ) : (
                <p>This connection is read-only. {agentAccess.reads} {agentAccess.privacy} {agentAccess.limits}</p>
              )}
              <p className="sh-field-help">
                Access lasts 30 days. Manage this connection and its confirmed changes permission in{" "}
                {cli ? <Link to="/settings#cli-sessions">CLI sessions</Link> : <Link to="/settings/agent-connections">Agent connections</Link>}.
              </p>
              <p className="sh-field-help">After you answer, this browser returns to {destination}.</p>
              {consent.replaceable.length > 0 && (
                <Field id="agent-replace" label="Replace an existing connection (optional)"
                  help="Leave this as new unless you are reconnecting. The one you pick stops working.">
                  {(props) => (
                    <Select {...props} value={replace} disabled={busy} onChange={(event) => setReplace(event.target.value)}>
                      <option value="">Add as a new connection</option>
                      {consent.replaceable.map((row) => <option key={row.ref} value={row.ref}>{row.label}</option>)}
                    </Select>
                  )}
                </Field>
              )}
              <div className="sh-agent-actions">
                <Button busy={busy} onClick={() => void answer(true)}>Allow read access</Button>
                <Button variant="secondary" aria-disabled={busy} onClick={() => void answer(false)}>Decline</Button>
              </div>
            </>
          )}
          {leaving && <p role="status">Returning to {destination}…</p>}
        </section>
      </div>
    </div>
  );
}
