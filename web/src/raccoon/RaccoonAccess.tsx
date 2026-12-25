import { useEffect, useRef, useState } from "react";
import type { ApiClient, ApiRequestInit } from "../api/client";
import { ApiRequestError } from "../api/errors";
import { record } from "../api/guards";
import { useServices } from "../auth/SessionProvider";
import { Button, Toggle } from "../components/ui/controls";

type Access = { allowed: boolean; last_used_at: string | null };

async function requestAccess(api: ApiClient, init: ApiRequestInit): Promise<Access> {
  const response = await api.request<unknown>("/api/chat/access", { cache: "no-store", ...init });
  const data = response.status === "completed" ? response.data : null;
  if (
    !record(data) || typeof data.allowed !== "boolean" ||
    !(data.last_used_at === null || (typeof data.last_used_at === "string" && !Number.isNaN(Date.parse(data.last_used_at))))
  )
    throw new Error("The answer is incomplete.");
  return { allowed: data.allowed, last_used_at: data.last_used_at };
}

/** The switch for what the raccoon may do in the account. It appears only when the server has it. */
export function RaccoonAccess() {
  const { api } = useServices();
  /** Undefined until the server has said something, null when nobody knows. */
  const [access, setAccess] = useState<Access | null>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [reads, setReads] = useState(0);
  const writing = useRef(false);
  function fail(cause: unknown, words: string) {
    // The server does not have the switch, or no longer: the line goes.
    if (cause instanceof ApiRequestError && cause.status === 404) return setAccess(undefined);
    // Nobody knows which one applies now, so the page shows neither.
    setAccess(null);
    setError(cause instanceof ApiRequestError ? cause.message : words);
  }
  useEffect(() => {
    const controller = new AbortController();
    requestAccess(api, { signal: controller.signal }).then(
      (loaded) => controller.signal.aborted || setAccess(loaded),
      (cause) => controller.signal.aborted || fail(cause, "This setting could not be loaded."),
    );
    return () => controller.abort();
  }, [api, reads]);

  async function allow(allowed: boolean) {
    if (writing.current) return;
    writing.current = true;
    setBusy(true);
    try {
      setAccess(await requestAccess(api, { method: "POST", json: { allowed } }));
    } catch (cause) {
      fail(cause, "The change could not be confirmed.");
    } finally {
      setBusy(false);
      writing.current = false;
    }
  }

  if (access === undefined) return null;
  return (
    <section className="sh-settings-section" aria-labelledby="raccoon-access-title">
      <h2 id="raccoon-access-title" className="sh-heading">The raccoon</h2>
      {access ? (
        <div aria-busy={busy} className="sh-settings-fields">
          <Toggle
            label="The raccoon can look things up in my account and prepare changes"
            checked={access.allowed}
            onChange={(allowed) => void allow(allowed)}
          />
          <p className="sh-field-help">
            {access.allowed ? "It looks up your routines and how their last runs went. It changes nothing until you press the button." : "Off. The raccoon still talks with you."}
          </p>
          {access.last_used_at && (
            <p className="sh-field-help">
              It last looked something up on{" "}
              <time dateTime={access.last_used_at}>
                {new Date(access.last_used_at).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}
              </time>.
            </p>
          )}
        </div>
      ) : (
        <>
          <p role="alert" className="sh-field-error">{error}</p>
          <p>
            <Button variant="secondary" onClick={() => setReads((count) => count + 1)}>Load it again</Button>
          </p>
        </>
      )}
    </section>
  );
}
