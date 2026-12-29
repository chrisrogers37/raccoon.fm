import { useEffect, useRef, useState } from "react";
import { Link } from "react-router";
import { useServices } from "../../auth/SessionProvider";
import { Button } from "../../components/ui/controls";

type Review = { version: number; issued_at: number; signature: string };

type Details = { name?: string | null; description?: string | null; public?: boolean | null };

/** A page of its own for one held playlist, reached with a short-lived ticket or with the playlist itself. */
export function HoldPage({ target, status }: { target: string | undefined; status?: string }) {
  return <div className="sh-container sh-foundation-page">
    <h1 className="sh-heading">Playlist hold</h1>
    {target ? <>
      <PlaylistHold playlistId={target} />
      <Link className="sh-button-secondary" to={"/workshop/" + encodeURIComponent(target)}>Open Workshop</Link>
    </> : <p role="status">{status}</p>}
  </div>;
}

export function HoldReviewLink({ ticket }: { ticket: string }) {
  const { api } = useServices();
  const [target, setTarget] = useState<string>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    void api.request<{ playlist_id: string }>("/api/operations/hold-review", {
      method: "POST", json: { ticket }, signal, cache: "no-store",
    }).then(response => {
      if (signal.aborted) return;
      if (response.status !== "completed" || typeof response.data.playlist_id !== "string" || !response.data.playlist_id) {
        setFailed(true);
      } else {
        setTarget(response.data.playlist_id);
      }
    }).catch(() => {
      if (!signal.aborted) setFailed(true);
    });
    return () => controller.abort();
  }, [api, ticket]);
  return <HoldPage target={target}
    status={failed ? "This link is unavailable. Request a fresh review." : "Checking this link…"} />;
}

type Evidence = {
  history: "verified" | "acknowledged";
  version_matches: boolean | null;
  order_matches: boolean | null;
};
type Hold = { review: Review; evidence: Evidence | null; current: Details | null };

function comparison(matches: boolean | null, same: string, different: string, unknown: string) {
  if (matches === true) return same;
  if (matches === false) return different;
  return unknown;
}

function ReviewEvidence({ evidence }: Pick<Hold, "evidence">) {
  if (!evidence) {
    return (
      <p>
        We don’t have a reliable order to compare with this version. Check the
        playlist on Spotify before deciding.
      </p>
    );
  }
  return (
    <>
      <p>
        {evidence.history === "verified"
          ? "We verified the track order after the last recorded change."
          : "We recorded a change but couldn’t verify the resulting order."}
      </p>
      <p>
        <strong>
          {comparison(
            evidence.version_matches,
            "The Spotify version matches our record.",
            "The Spotify version has changed.",
            "The earlier Spotify version is unknown.",
          )}
        </strong>{" "}
        {comparison(
          evidence.order_matches,
          "The tracks are in the recorded order.",
          "The playlist entries or their order differ from the record.",
          "We couldn’t check the full track order.",
        )}
      </p>
    </>
  );
}

type Props = {
  playlistId: string;
  refreshHolds?: () => Promise<void>;
};

export function PlaylistHold(props: Props) {
  return <HoldDecision key={props.playlistId} {...props} />;
}

function HoldDecision({ playlistId, refreshHolds }: Props) {
  const { api } = useServices();
  const [hold, setHold] = useState<Hold | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (hold) heading.current?.focus();
  }, [hold]);

  async function submit() {
    const review = hold?.review;
    setBusy(true);
    setMessage("");
    try {
      const result = await api.request<{
        review: Review | null;
        evidence?: Evidence | null;
        current_metadata?: Details | null;
        message: string;
      }>(
        `/api/playlist/${encodeURIComponent(playlistId)}/operation-review`,
        review ? { method: "POST", json: { review } } : {},
      );
      if (result.status !== "completed") throw new Error("Reload this review.");
      const { review: next, evidence = null, current_metadata: current = null, message } = result.data;
      if (!review && next) {
        setHold({ review: next, evidence, current });
        return;
      }
      setHold(null);
      setMessage(review ? message : "This playlist has no hold to review.");
      try {
        await refreshHolds?.();
      } catch {
        setMessage(review
          ? "The hold was released. Review again to refresh the Workshop receipt."
          : "This playlist has no hold. Review again to refresh the Workshop receipt.");
      }
    } catch (error) {
      setHold(null);
      setMessage(error instanceof Error ? error.message : "Review could not be loaded.");
    } finally {
      setBusy(false);
    }
  }
  return (
    <section aria-label="Playlist hold" className="sh-workshop-panel-stack">
      {hold && (
        <>
          <div className="sh-workshop-panel-stack">
            <h3 tabIndex={-1} ref={heading}>Keep this version?</h3>
            {hold.current && (
              <>
                <dl className="sh-tools-facts">
                  <div>
                    <dt>Name</dt>
                    <dd>{hold.current.name || "Unavailable"}</dd>
                  </div>
                  <div>
                    <dt>Visibility</dt>
                    <dd>{hold.current.public == null ? "Unavailable" : hold.current.public ? "Public" : "Private"}</dd>
                  </div>
                </dl>
                <div>
                  <p className="sh-caption sh-text-muted">Description</p>
                  <p>{hold.current.description || "No description"}</p>
                </div>
              </>
            )}
            <ReviewEvidence evidence={hold.evidence} />
            <p className="sh-caption sh-text-muted">
              Keeping this playlist releases one hold on future changes. Other holds
              and restore options stay in place. It won’t restore tracks, repeat the
              change or rerun a skipped time slot.
            </p>
          </div>
          <a
            className="sh-button-secondary"
            href={`https://open.spotify.com/playlist/${encodeURIComponent(playlistId)}`}
            target="_blank"
            rel="noreferrer"
          >
            Open current playlist on Spotify
          </a>
        </>
      )}
      <Button variant="secondary" disabled={busy} onClick={() => void submit()}>
        {hold ? "Keep current playlist and release hold" : "Review playlist hold"}
      </Button>
      {message && <p role="status">{message}</p>}
    </section>
  );
}
