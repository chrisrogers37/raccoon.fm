import { useEffect, useRef, useState } from "react";
import { useLocation } from "react-router";
import { useServices } from "../../auth/SessionProvider";
import { useConfirm } from "../../components/tasks/ConfirmDialog";
import { Button } from "../../components/ui/controls";
import { readCliSessions, revokeGrant, setWriteAccess, showTime } from "../agent/model";
import type { Review } from "./OwnerReview";
import type { Grant } from "../agent/model";

/** Only load the signed-in owner's sessions when the disclosure is open. */
export function CliSessions({ review }: { review?: Review }) {
  const { hash } = useLocation();
  const disclosure = useRef<HTMLDetailsElement>(null);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (hash === "#cli-sessions" && disclosure.current) {
      disclosure.current.open = true;
      disclosure.current.scrollIntoView({ block: "nearest" });
    }
  }, [hash]);
  if (review) return <SessionList review={review} />;
  return (
    <details id="cli-sessions" className="sh-agent-manual" ref={disclosure}
      onToggle={event => setOpen(event.currentTarget.open)}>
      <summary>CLI sessions</summary>
      {open && <SessionList />}
    </details>
  );
}

function SessionList({ review }: { review?: Review }) {
  const { api } = useServices();
  const { confirm } = useConfirm();
  const [sessions, setSessions] = useState<Grant[] | null>(null);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [version, refresh] = useState(0);
  const lifetime = useRef<AbortSignal | null>(null);
  const writing = useRef(false);

  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    lifetime.current = signal;
    setSessions(null);
    setError("");
    readCliSessions(api, signal).then(rows => {
      const target = review?.options.grant_ref;
      if (!signal.aborted) setSessions(target ? rows.filter(row => row.ref === target) : rows);
    }, () => {
      if (!signal.aborted) setError("CLI sessions could not be loaded.");
    });
    return () => controller.abort();
  }, [api, version, review]);

  async function change(session: Grant, action: "logout" | "permission") {
    const signal = lifetime.current;
    if (!signal || signal.aborted || writing.current) return;
    writing.current = true;
    setBusy(true);
    setNotice("");
    const logout = action === "logout";
    const enable = !session.write_enabled;
    try {
      if (logout || enable) {
        const accepted = await confirm(logout ? {
          title: "Sign out this CLI session?",
          message: `Session ${session.ref} will lose access immediately. Work already accepted can finish. Other sessions stay signed in.`,
          confirmLabel: "Sign out", danger: true,
        } : {
          title: "Allow confirmed changes?",
          message: `Session ${session.ref} can change playlists and settings, delete snapshots and pause the workspace. Only allow a terminal you trust. Review and confirm each change there.`,
          confirmLabel: "Allow confirmed changes",
        });
        if (!accepted || signal.aborted) return;
      }
      const updated = logout ? await revokeGrant(api, session.ref, "cli")
        : await setWriteAccess(api, session.ref, enable, "cli");
      if (signal.aborted) return;
      setSessions(rows => rows?.flatMap(row => row.ref !== updated.ref ? [row] : logout ? [] : [updated]) ?? null);
      setNotice(logout ? "CLI session signed out." : enable ? "Confirmed changes allowed." : "Session is read-only.");
    } catch {
      if (!signal.aborted) {
        setNotice("The change could not be confirmed. Check the refreshed sessions before trying again.");
        refresh(previous => previous + 1);
      }
    } finally {
      writing.current = false;
      if (!signal.aborted) setBusy(false);
    }
  }

  return (
    <div className="sh-agent-command">
      <p className="sh-field-help">Match a session with <code>raccoon auth status</code> in your terminal.
        Sign out any session you no longer use.</p>
      {error && <p role="alert">{error}</p>}
      {notice && <p role="status">{notice}</p>}
      {!sessions && !error && <p role="status">Loading CLI sessions…</p>}
      {sessions?.length === 0 && (review?.options.grant_ref
        ? <p>The selected CLI session is no longer active.</p>
        : <p>No active CLI sessions. Sign in with <code>raccoon auth login</code>.</p>)}
      {sessions && sessions.length > 0 && (
        <ul className="sh-agent-list" aria-label="Active CLI sessions">
          {sessions.map(session => (
            <li key={session.ref}>
              <strong>Session <code>{session.ref}</code></strong>
              <dl className="sh-agent-facts">
                <div><dt>Signed in</dt><dd>{showTime(session.created_at)}</dd></div>
                <div><dt>Permission</dt><dd>{session.write_enabled ? "Confirmed changes allowed" : "Read-only"}</dd></div>
                <div><dt>First successful read</dt><dd>{session.verified_read_at ? showTime(session.verified_read_at) : "Not yet"}</dd></div>
                <div><dt>Last used</dt><dd>{session.last_used_at ? showTime(session.last_used_at) : "Never"}</dd></div>
                <div><dt>Expires</dt><dd>{showTime(session.expires_at)}</dd></div>
              </dl>
              <div className="sh-agent-actions">
                {review?.command === "connection write" && session.write_enabled === review.options.enabled &&
                  <p role="status">This session already has the requested permission.</p>}
                {(!review || (review.command === "connection write" && session.write_enabled !== review.options.enabled)) &&
                <Button variant="secondary" className="sh-agent-write" role="switch" aria-checked={session.write_enabled}
                  aria-disabled={busy} aria-label={`Allow confirmed changes for session ${session.ref}`}
                  onClick={() => void change(session, "permission")}>
                  <span aria-hidden="true" />Allow confirmed changes
                </Button>}
                {(!review || review.command === "connection revoke") && <Button variant="secondary" aria-disabled={busy} aria-label={`Sign out session ${session.ref}`}
                  onClick={() => void change(session, "logout")}>Sign out</Button>}
              </div>
            </li>
          ))}
        </ul>
      )}
      <div>
        <Button variant="secondary" aria-disabled={busy || (!sessions && !error)}
          onClick={() => { setNotice(""); refresh(previous => previous + 1); }}>
          {error ? "Try again" : "Refresh sessions"}
        </Button>
      </div>
    </div>
  );
}
