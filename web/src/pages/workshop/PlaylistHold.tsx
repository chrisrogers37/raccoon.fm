import { useEffect, useRef, useState } from "react";
import { useServices } from "../../auth/SessionProvider";
import { Button } from "../../components/ui/controls";

type Review = { version: number; issued_at: number; signature: string };

type Evidence = {
  history: "verified" | "acknowledged";
  version_matches: boolean | null;
  order_matches: boolean | null;
};
type Hold = { review: Review; evidence: Evidence | null };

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
  refreshHolds: () => Promise<void>;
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
      const result = await api.request<{ review: Review | null; evidence?: Evidence | null; message: string }>(
        `/api/playlist/${encodeURIComponent(playlistId)}/operation-review`,
        review ? { method: "POST", json: { review } } : {},
      );
      if (result.status !== "completed") throw new Error("Reload this review.");
      if (review) {
        setHold(null);
        setMessage(result.data.message);
      } else {
        const { review: next, evidence = null } = result.data;
        setHold(next ? { review: next, evidence } : null);
        setMessage(next ? "" : "This playlist has no hold to review.");
      }
      if (review || !result.data.review) {
        try {
          await refreshHolds();
        } catch {
          setMessage(review
            ? "The hold was released. Review again to refresh the Workshop receipt."
            : "This playlist has no hold. Review again to refresh the Workshop receipt.");
        }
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
            <ReviewEvidence evidence={hold.evidence} />
            <p className="sh-caption sh-text-muted">
              Keeping this playlist releases this hold for future changes. It won’t
              restore tracks, repeat the change or rerun a skipped time slot.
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
