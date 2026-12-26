import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { Link } from "react-router";
import { ApiRequestError, isOutcomeUnknown } from "../../api/errors";
import { useServices } from "../../auth/SessionProvider";
import { useConfirm } from "../../components/tasks/ConfirmDialog";
import { Button, Field, Input } from "../../components/ui/controls";
import {
  agentAccess, claudeCodeCommand, codexCommand, createGrant, describeHistory, endpointUrl, grantStatus, readHistory, readOverview,
  refPrefix, revokeGrant, rotateGrant, setAccess, setWriteAccess, showTime, tokenVariable,
} from "./model";
import { CopyValue } from "../../components/ui/CopyValue";
import { AgentSetup, CheckAgentRead } from "./AgentSetup";
import type { Review } from "../settings/OwnerReview";
import type { AgentAccount } from "./AgentSetup";
import type { Grant, HistoryItem, Issued, Overview } from "./model";

const lostChange = "The change could not be confirmed. The list below is being checked. If a connection you did not see a token for appears, revoke it and create another.";
function failure(error: unknown, unknownMessage: string): string {
  if (error instanceof ApiRequestError && error.status < 500) return error.message;
  return isOutcomeUnknown(error) ? unknownMessage : "Agent connections are unavailable. Try again.";
}

type Shown = { ref: string; label: string; token: string };

export function AgentConnectionsPage({ mcpUrl, account, review }: {
  mcpUrl: string | null; account: AgentAccount; review?: Review;
}) {
  const action = review?.command;
  const target = review?.options.grant_ref;
  const showHistory = !review || action === "connection history";
  const historyStart = review?.options.cursor ?? null;
  const historyLimit = review?.options.limit ?? 25;
  const showList = !review || action === "connection list" || !!target;
  const { api } = useServices();
  const { confirm } = useConfirm();
  const [overview, setOverview] = useState<Overview | null>(null);
  const [history, setHistory] = useState<HistoryItem[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loadError, setLoadError] = useState("");
  const [historyError, setHistoryError] = useState("");
  const [historyLoading, setHistoryLoading] = useState(true);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [pagingBusy, setPagingBusy] = useState(false);
  const [shown, setShown] = useState<Shown | null>(null);
  const [copyStatus, setCopyStatus] = useState("");
  const [label, setLabel] = useState(review?.options.label ?? "");
  const [days, setDays] = useState(review?.options.expires_in_days?.toString() ?? "");
  const alive = useRef(true);
  const writing = useRef(false);
  const paging = useRef(false);
  const hidden = useRef(0);
  const generation = useRef(0);
  const historyGeneration = useRef(0);
  const tokenField = useRef<HTMLInputElement>(null);
  const tokenHeading = useRef<HTMLHeadingElement>(null);
  // After any change the overview is stale until a refresh succeeds. Creating is blocked meanwhile, because a
  // creation whose reply was lost may already exist and a second one would leave an extra connection.
  const stale = useRef(false);
  const [staleView, setStaleView] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const endpoint = endpointUrl(mcpUrl);

  // The overview (the revoke and disable controls) and the history load on their own, so a slow or failing
  // history never hides or delays the controls. Each has its own generation, so a late reply is dropped.
  const loadOverview = useCallback(async (signal?: AbortSignal) => {
    if (writing.current) return;
    const mine = ++generation.current;
    try {
      const next = await readOverview(api, signal);
      if (!alive.current || mine !== generation.current) return;
      setOverview(next);
      setLoadError("");
      stale.current = false;
      setStaleView(false);
    } catch {
      if (!alive.current || mine !== generation.current || signal?.aborted) return;
      setLoadError("Agent connections could not be loaded.");
    }
  }, [api]);
  const loadHistory = useCallback(async (signal?: AbortSignal) => {
    if (!showHistory) return;
    const mine = ++historyGeneration.current;
    paging.current = false;
    setPagingBusy(false);
    setHistoryLoading(true);
    setHistoryError("");
    try {
      const page = await readHistory(api, historyStart, signal, historyLimit);
      if (!alive.current || mine !== historyGeneration.current) return;
      setHistory(page.items);
      setCursor(page.next_cursor);
      setHistoryLoading(false);
    } catch {
      if (!alive.current || mine !== historyGeneration.current || signal?.aborted) return;
      setHistoryError("History could not be loaded.");
      setHistoryLoading(false);
    }
  }, [api, showHistory, historyStart, historyLimit]);
  const load = useCallback((signal?: AbortSignal) => {
    void loadOverview(signal);
    void loadHistory(signal);
  }, [loadOverview, loadHistory]);
  // A token lives only in this component's state. Leaving, hiding or ending the page drops it.
  useEffect(() => {
    alive.current = true;
    // Hiding the page also voids any issuance still in flight, so its token is never shown later.
    const drop = () => { hidden.current += 1; setShown(null); setCopyStatus(""); };
    // Hidden tabs and backgrounded windows clear a visible token too, and also void a pending issuance.
    // Coming back to the page re-reads the list, so a client that just signed in shows up without a reload.
    const visibility = () => { if (document.visibilityState === "hidden") drop(); else void loadOverview(); };
    // A page restored from the back/forward cache re-reads its state and never shows a token.
    const restored = (event: PageTransitionEvent) => { if (event.persisted) { drop(); load(); } };
    window.addEventListener("pagehide", drop);
    document.addEventListener("visibilitychange", visibility);
    window.addEventListener("pageshow", restored);
    return () => {
      alive.current = false;
      generation.current += 1;
      historyGeneration.current += 1;
      window.removeEventListener("pagehide", drop);
      document.removeEventListener("visibilitychange", visibility);
      window.removeEventListener("pageshow", restored);
    };
  }, [load, loadOverview]);

  // Focus the token heading once per reveal, not on later rerenders from delayed refreshes.
  useEffect(() => { if (shown) tokenHeading.current?.focus(); }, [shown]);

  useEffect(() => {
    const controller = new AbortController();
    load(controller.signal);
    return () => controller.abort();
  }, [load]);

  async function more() {
    if (!cursor || historyLoading || writing.current || paging.current) return;
    paging.current = true;
    setPagingBusy(true);
    const mine = historyGeneration.current;
    try {
      const page = await readHistory(api, cursor, undefined, historyLimit);
      if (!alive.current || mine !== historyGeneration.current) return;
      setHistory((rows) => [...rows, ...page.items]);
      setCursor(page.next_cursor);
    } catch {
      if (alive.current && mine === historyGeneration.current) setError("More history could not be loaded.");
    } finally {
      if (alive.current && mine === historyGeneration.current) {
        paging.current = false;
        setPagingBusy(false);
      }
    }
  }

  function showGrant(grant: Grant) {
    setOverview((current) => current && {
      ...current,
      grants: current.grants.some((row) => row.ref === grant.ref)
        ? current.grants.map((row) => row.ref === grant.ref ? grant : row)
        : [grant, ...current.grants],
    });
  }

  async function change(action: () => Promise<Issued | void>, unknownMessage = lostChange) {
    if (!alive.current || writing.current) return;
    writing.current = true;
    generation.current += 1;
    setBusy(true);
    setError("");
    setShown(null);
    setCopyStatus("");
    const epoch = hidden.current;
    const startedHidden = document.visibilityState === "hidden";
    try {
      const issued = await action();
      if (!alive.current) return;
      if (issued) showGrant(issued.grant);
      if (issued && (epoch !== hidden.current || startedHidden || document.visibilityState === "hidden")) {
        setError("The page was hidden before the new token could be shown, so it was discarded. Replace the token for that connection to get another.");
      } else if (issued) {
        setShown({ ref: issued.grant.ref, label: issued.grant.label, token: issued.token });
        setLabel("");
        setDays("");
      }
    } catch (problem) {
      if (alive.current) setError(failure(problem, unknownMessage));
    } finally {
      writing.current = false;
      if (alive.current) { stale.current = true; setStaleView(true); setBusy(false); load(); }
    }
  }

  async function toggle(on: boolean) {
    if (!on && !await confirm({
      title: "Turn off agent access?",
      message: "This revokes every agent connection now. Tokens stop working immediately and cannot be restored. You can create new ones later.",
      confirmLabel: "Turn off and revoke all", danger: true,
    })) return;
    await change(async () => {
      const enabled = await setAccess(api, on);
      if (!alive.current) return;
      setOverview((current) => current && {
        ...current,
        enabled,
        grants: enabled ? current.grants : current.grants.map((grant) =>
          grant.state === "revoked" ? grant : { ...grant, state: "revoked", write_enabled: false, verified_read_at: null }),
      });
    });
  }
  function create(event: FormEvent) {
    event.preventDefault();
    if (stale.current || writing.current) return;
    const lifetime = days === "" ? overview?.limits.default_lifetime_days ?? 30 : Number(days);
    void change(() => createGrant(api, label.trim(), lifetime));
  }
  async function rotate(grant: Grant) {
    const lifetime = review?.options.expires_in_days ?? overview?.limits.default_lifetime_days ?? 30;
    if (!await confirm({
      title: `Replace the token for “${grant.label}”?`,
      message: `The earlier token stops working immediately. The replacement expires in ${lifetime} days and appears once. Allow confirmed changes again if you want the replacement token to have that permission.`,
      confirmLabel: "Replace token",
    })) return;
    await change(() => rotateGrant(api, grant.ref, lifetime));
  }
  async function revoke(grant: Grant) {
    if (!await confirm({
      title: `Revoke “${grant.label}”?`,
      message: "Its token stops working immediately. This cannot be undone.",
      confirmLabel: "Revoke", danger: true,
    })) return;
    await change(async () => {
      const revoked = await revokeGrant(api, grant.ref);
      if (alive.current) showGrant(revoked);
    }, "The revocation could not be confirmed. Check the refreshed connection list.");
  }
  async function toggleWriteAccess(grant: Grant) {
    const enabled = !grant.write_enabled;
    if (enabled && (stale.current || !await confirm({
      title: `Allow confirmed changes for “${grant.label}”?`,
      message: `Connection ref ${refPrefix(grant)}. Review a raccoon.fm preview and say yes in your agent conversation before each change. Only allow an agent you trust. raccoon.fm relies on it to wait for your approval.`,
      confirmLabel: "Allow confirmed changes",
    }))) return;
    await change(async () => {
      const updated = await setWriteAccess(api, grant.ref, enabled);
      if (alive.current) showGrant(updated);
    }, "The permission change could not be confirmed. Check the refreshed connection list.");
  }
  async function copyToken(value: string) {
    const field = tokenField.current;
    try {
      await navigator.clipboard.writeText(value);
      if (field && tokenField.current === field) setCopyStatus("Token copied.");
    } catch {
      if (!field || tokenField.current !== field) return;
      field.focus();
      field.select();
      setCopyStatus("Copying was blocked. Copy the selected token manually.");
    }
  }

  async function refresh() {
    setRefreshing(true);
    void loadHistory(); // not awaited: the overview must not wait for the history
    await loadOverview();
    if (alive.current) setRefreshing(false);
  }
  const labelFor = (ref: string | null) => overview?.grants.find((grant) => grant.ref === ref)?.label ?? (ref ? "Earlier connection" : "—");
  const active = overview?.grants.filter((grant) => grant.state === "active").length ?? 0;
  const atLimit = !!overview && active >= overview.limits.max_active_grants;
  const signIn = !!overview?.enabled && overview.oauth_enabled && !!endpoint;
  // Off: turning it on is the first step. On: the destructive switch sits below the setup and the list.
  const accessSection = (!review || action === "connection set") && overview && (
    <section className="sh-settings-section" aria-labelledby="agent-access-title" aria-busy={busy}>
      <h2 className="sh-heading" id="agent-access-title">Agent access</h2>
      <p role="status">{overview.enabled ? "Agent access is on." : "Agent access is off."}</p>
      {review && review.options.enabled === overview.enabled
        ? <p role="status">Agent access already matches the requested setting.</p>
        : <Button variant={overview.enabled ? "danger" : "primary"} busy={busy} onClick={() => void toggle(!overview.enabled)}>
        {overview.enabled ? "Turn off and revoke all" : "Turn on agent access"}
      </Button>}
      <p className="sh-field-help">Works without Spotify connected. Turning access off revokes every agent connection. CLI sessions stay signed in.</p>
    </section>
  );

  return (
    <div className="sh-container sh-settings-page">
      <div className="sh-settings-content sh-agent-page">
        <header className="sh-settings-heading">
          {!review && <h1 className="sh-heading" tabIndex={-1}>Agent connections</h1>}
          <p className="sh-text-muted">Connections start read-only. {agentAccess.reads} {agentAccess.privacy} With read-only access, your agent can’t activate routines or change playlists or settings.</p>
          {!review && <p><Link className="sh-settings-link" to="/settings">Back to Settings</Link></p>}
        </header>
        {error && <p className="sh-field-error" role="alert">{error}</p>}
        {loadError && (
          <div role="alert">
            <p>{loadError}</p>
            <Button variant="secondary" onClick={() => void loadOverview()}>Try again</Button>
          </div>
        )}
        {!overview && !loadError && <p role="status">Loading agent connections…</p>}
        {overview && (
          <>
            {!overview.enabled && accessSection}

            {shown && (
              <section className="sh-settings-section" aria-labelledby="agent-token-title">
                <h2 className="sh-heading" id="agent-token-title" tabIndex={-1} ref={tokenHeading}>New token for “{shown.label}”</h2>
                <p role="status">Copy this token now. It is shown once and cannot be retrieved later.</p>
                <Field id="agent-token" label="Read-only token">
                  {(props) => <Input {...props} ref={tokenField} readOnly value={shown.token} autoComplete="off" spellCheck={false}
                    data-private onFocus={(event) => event.currentTarget.select()} />}
                </Field>
                <Button variant="secondary" onClick={() => void copyToken(shown.token)}>Copy token</Button>
                {copyStatus && <span role="status"> {copyStatus}</span>}
                <Button variant="secondary" onClick={() => { setShown(null); setCopyStatus(""); }}>I have saved the token</Button>
              </section>
            )}

            {!review && signIn && endpoint && <AgentSetup endpoint={endpoint} account={account} />}

            {review && !overview.enabled && action === "connection create" && (
              <p role="status">Agent access is off. Open Agent connections in Settings to review access first.</p>
            )}
            {(!review || action === "connection create") && <ManualWrap secondary={signIn && !review}>
            {overview.enabled && (
              <section className="sh-settings-section" aria-labelledby="agent-create-title">
                <h2 className="sh-heading" id="agent-create-title">Create a read-only token</h2>
                <form onSubmit={create}>
                  <Field id="agent-label" label="Name" help="For example, the laptop or tool using it. Up to 40 characters.">
                    {(props) => <Input {...props} value={label} maxLength={40} required autoComplete="off" onChange={(event) => setLabel(event.target.value)} />}
                  </Field>
                  <Field id="agent-days" label="Expires in (days)" help={`Default ${overview.limits.default_lifetime_days}, at most ${overview.limits.max_lifetime_days}.`}>
                    {(props) => <Input {...props} type="number" inputMode="numeric" min={1} max={overview.limits.max_lifetime_days}
                      placeholder={String(overview.limits.default_lifetime_days)} value={days} onChange={(event) => setDays(event.target.value)} />}
                  </Field>
                  <p className="sh-field-help">This token starts with read-only access. You can allow confirmed changes for it under Connections.</p>
                  <Button type="submit" busy={busy} aria-disabled={atLimit || busy || staleView}>Create token</Button>
                  {staleView && !busy && <p className="sh-field-help" role="status">{loadError ? "The list could not be refreshed, so creating is paused. Try again above." : "Checking the list before another token can be created…"}</p>}
                  {atLimit && <p className="sh-field-help" role="status">The limit of {overview.limits.max_active_grants} active connections is reached. Revoke one first.</p>}
                </form>
              </section>
            )}

            {!review && overview.enabled && (
              <section className="sh-settings-section" aria-labelledby="agent-connect-title">
                <h2 className="sh-heading" id="agent-connect-title">Connect an agent</h2>
                {endpoint ? (
                  <>
                    <p>Endpoint: <code>{endpoint}</code></p>
                    <p>Save the token in your shell as <code>{tokenVariable}</code>, outside any shared file. Then run the command for your tool.</p>
                    <h3>Claude Code</h3>
                    <CopyValue key={`claude:${endpoint}`} label="Claude Code command" value={claudeCodeCommand(endpoint)} />
                    <h3>Codex CLI</h3>
                    <CopyValue key={`codex:${endpoint}`} label="Codex CLI command" value={codexCommand(endpoint)} />
                    <CheckAgentRead connector="raccoon" />
                  </>
                ) : (
                  <p role="status">The endpoint address is not configured for this installation, so connection instructions are unavailable.</p>
                )}
              </section>
            )}

            </ManualWrap>}

            {showList && <section className="sh-settings-section" aria-labelledby="agent-list-title">
              <h2 className="sh-heading" id="agent-list-title">Connections</h2>
              {active > 0 && <p className="sh-field-help">
                Allow confirmed changes for a connection to make write tools available. Review a preview and say yes in your agent conversation before each change.
                This permission includes changing playlists and settings, deleting snapshots and pausing the workspace.
                Pausing cancels queued work. Turning permission off invalidates pending previews. Changes already accepted and schedules already approved can continue.
              </p>}
              <Button variant="secondary" busy={refreshing} aria-disabled={busy} onClick={() => void refresh()}>Refresh</Button>
              {action === "connection list" && <p>Agent access is {overview.enabled ? "on" : "off"}.
                {" "}{active} of {overview.limits.max_active_grants} active agent connections.
                {" "}Manual tokens last {overview.limits.default_lifetime_days} days by default and up to {overview.limits.max_lifetime_days} days.
              </p>}
              {target && !overview.grants.some(grant => grant.ref === target && grant.state === "active") &&
                <p role="status">The selected connection is no longer active.</p>}
              {overview.grants.length === 0 ? <p>No connections yet.</p> : (
                <ul className="sh-agent-list">
                  {overview.grants.filter(grant => !target || target === grant.ref).map((grant) => {
                    const endTime = grant.state === "revoked" ? grant.ended_at : grant.expires_at;
                    return (
                      <li key={grant.ref}>
                        <h3>{grant.label} <span className="sh-text-muted">({grantStatus(grant, overview.oauth_enabled)}, {grant.write_enabled ? "confirmed changes allowed" : "read-only"}, ref {refPrefix(grant)})</span></h3>
                        <dl>
                          <div><dt>Connection</dt><dd>Hosted MCP · {grant.token_class === "oauth" ? "Browser sign-in" : "Manual token"} · <code>{grant.ref}</code></dd></div>
                          <div><dt>Created</dt><dd><time dateTime={grant.created_at}>{showTime(grant.created_at)}</time></dd></div>
                          <div><dt>{grant.state === "active" ? "Expires" : grant.state === "expired" ? "Expired" : "Revoked"}</dt>
                            <dd>{endTime ? <time dateTime={endTime}>{showTime(endTime)}</time> : "—"}</dd></div>
                          {grant.state === "active" && (
                            <div><dt>First successful read</dt><dd>{grant.verified_read_at ? <time dateTime={grant.verified_read_at}>{showTime(grant.verified_read_at)}</time> : "Not yet"}</dd></div>
                          )}
                          <div><dt>Last used</dt><dd>{grant.last_used_at ? <time dateTime={grant.last_used_at}>{showTime(grant.last_used_at)}</time> : "Never"}</dd></div>
                        </dl>
                        {signIn && grant.token_class === "oauth" && grant.state !== "active" && (
                          <p className="sh-field-help">To connect again, sign in from your agent.</p>
                        )}
                        {grant.state === "active" && overview.enabled && grant.write_enabled && (
                          <p className="sh-field-help">Refresh the tools in your agent or start a new chat. Authorizing a new connection resets write access.</p>
                        )}
                        {grant.state === "active" && overview.enabled && (
                          <div>
                            {action === "connection write" && grant.write_enabled === review?.options.enabled &&
                              <p role="status">This connection already has the requested permission.</p>}
                            {(!review || (action === "connection write" && grant.write_enabled !== review.options.enabled)) &&
                            <Button variant="secondary" className="sh-agent-write" role="switch" aria-checked={grant.write_enabled}
                              aria-disabled={busy || (staleView && !grant.write_enabled)}
                              aria-label={`Allow confirmed changes for ${grant.label}, ref ${refPrefix(grant)}`}
                              onClick={() => void toggleWriteAccess(grant)}>
                              <span aria-hidden="true" />Allow confirmed changes
                            </Button>}
                            {(!review || action === "connection rotate") && grant.token_class === "manual" && <Button variant="secondary" aria-disabled={busy} onClick={() => void rotate(grant)} aria-label={`Replace token for ${grant.label}`}>Replace token</Button>}
                            {(!review || action === "connection revoke") && <Button variant="danger" aria-disabled={busy} onClick={() => void revoke(grant)} aria-label={`Revoke ${grant.label}`}>Revoke</Button>}
                          </div>
                        )}
                      </li>
                    );
                  })}
                </ul>
              )}
            </section>}

            {overview.enabled && accessSection}
          </>
        )}
        {showHistory && <section className="sh-settings-section" aria-labelledby="agent-history-title">
          <h2 className="sh-heading" id="agent-history-title">History</h2>
          <p className="sh-field-help">Changes and tool calls{overview ? `, kept ${overview.limits.history_retention_days} days` : ""}. No token or playlist data is recorded.</p>
          {historyError && (
            <div role="alert">
              <p>{historyError}</p>
              <Button variant="secondary" onClick={() => void loadHistory()}>Try again</Button>
            </div>
          )}
          {historyLoading && !historyError && <p role="status">Loading history…</p>}
          {!historyLoading && !historyError && history.length === 0 ? <p>No history yet.</p> : history.length === 0 ? null : (
            <ol className="sh-agent-history">
              {history.map((item, index) => (
                <li key={`${item.occurred_at}-${index}`}>
                  <time dateTime={item.occurred_at}>{showTime(item.occurred_at)}</time>{" "}
                  {describeHistory(item)} · {labelFor(item.grant_ref)}
                  {item.duration_ms !== null && ` · ${item.duration_ms} ms`}
                  {item.run_ref && <> · <Link to={`/activity/runs/${item.run_ref}`}>View run</Link></>}
                </li>
              ))}
            </ol>
          )}
          {cursor && !historyLoading && <Button variant="secondary" busy={pagingBusy} aria-disabled={pagingBusy} onClick={() => void more()}>Load older history</Button>}
        </section>}
      </div>
    </div>
  );
}

/** With browser sign-in on, the token flow stays available but folded away. */
function ManualWrap({ secondary, children }: { secondary: boolean; children: ReactNode }) {
  if (!secondary) return <>{children}</>;
  return (
    <details className="sh-agent-manual">
      <summary>Use a token instead</summary>
      {children}
    </details>
  );
}
