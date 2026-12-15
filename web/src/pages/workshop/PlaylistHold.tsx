import { useEffect, useState } from "react";
import { Link } from "react-router";
import { useServices } from "../../auth/SessionProvider";
import { Button } from "../../components/ui/controls";

type Review = { version: number; issued_at: number; signature: string };

type Details = { name?: string | null; description?: string | null; public?: boolean | null };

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
  return <div className="sh-container sh-foundation-page">
    <h1 className="sh-heading">Playlist hold</h1>
    {target ? <>
      <PlaylistHold playlistId={target} />
      <Link className="sh-button-secondary" to={"/workshop/" + encodeURIComponent(target)}>Open Workshop</Link>
    </> : <p role="status">{failed ? "This link is unavailable. Request a fresh review." : "Checking this link…"}</p>}
  </div>;
}

export function PlaylistHold({ playlistId, refreshHolds }: {
  playlistId: string;
  refreshHolds?: () => Promise<void>;
}) {
  const { api } = useServices();
  const [review, setReview] = useState<Review | null>(null);
  const [current, setCurrent] = useState<Details | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  async function submit() {
    setBusy(true);
    try {
      const result = await api.request<{ review: Review | null; message: string; current_metadata?: Details }>(
        `/api/playlist/${encodeURIComponent(playlistId)}/operation-review`,
        review ? { method: "POST", json: { review } } : {},
      );
      if (result.status !== "completed") throw new Error("Reload this review.");
      if (review) {
        setReview(null);
        setMessage(result.data.message);
      } else {
        setCurrent(result.data.current_metadata ?? null);
        setReview(result.data.review);
        setMessage(result.data.review ? "" : "This playlist has no hold to review.");
      }
      if (review || !result.data.review) {
        try {
          await refreshHolds?.();
        } catch {
          setMessage(review
            ? "The hold was released. Review again to refresh the Workshop receipt."
            : "This playlist has no hold. Review again to refresh the Workshop receipt.");
        }
      }
    } catch (error) {
      setReview(null);
      setMessage(error instanceof Error ? error.message : "Review could not be loaded.");
    } finally {
      setBusy(false);
    }
  }
  return (
    <section aria-label="Playlist hold">
      {review && (
        <div>
          <p>Review the current playlist before releasing this hold on future operations.</p>
          {current && <dl>
            <dt>Name</dt><dd>{current.name || "Unavailable"}</dd>
            <dt>Description</dt><dd>{current.description || "No description"}</dd>
            <dt>Visibility</dt><dd>{current.public == null ? "Unavailable" : current.public ? "Public" : "Private"}</dd>
          </dl>}
          <p>Keeping this playlist releases one hold. It leaves other holds and any separate restore option in place.</p>
          <a
            className="sh-button-secondary"
            href={`https://open.spotify.com/playlist/${encodeURIComponent(playlistId)}`}
            target="_blank"
            rel="noreferrer"
          >
            Open current playlist on Spotify
          </a>
        </div>
      )}
      <Button variant="secondary" disabled={busy} onClick={() => void submit()}>
        {review ? "Keep current playlist and release hold" : "Review playlist hold"}
      </Button>
      {message && <p role="status">{message}</p>}
    </section>
  );
}
