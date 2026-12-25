import { useEffect, useId, useRef, useState } from "react";
import type { RefObject } from "react";
import { Link, useLocation } from "react-router";
import { Artwork } from "../components/Artwork";
import { Button } from "../components/ui/controls";
import type { Closed } from "./conversation";
import type { Review } from "./model";

const closedWords: Record<Closed, string> = {
  started: "Started", saved: "Saved", cancelled: "Canceled", over: "No longer open",
  reloaded: "The page was loaded again. Ask me again if you still want this.",
};

/** Everything the server prepared, and below it the only button that makes it happen. */
export function ReviewCard({ review, closed, replaced, old, busy, since, off, settle, leave }: {
  review: Review;
  closed: Closed | undefined;
  /** A newer review stands below. */
  replaced: boolean;
  old: boolean;
  busy: boolean;
  /** Changes when something new moves the buttons. */
  since: number;
  off: boolean;
  settle: (what: "confirm" | "cancel") => void;
  leave: Leave;
}) {
  const end = useRef<HTMLSpanElement>(null), oldId = useId();
  const seen = useSeen(end, since);
  const { title, playlist, lines, wrote, confirm, path } = review;
  return (
    <section className="sh-raccoon-review" aria-label={title}>
      <h3>{title}</h3>
      {playlist && (
        <div className="sh-raccoon-playlist">
          <strong>{playlist.name}</strong>
          {playlist.spotify_url && (
            <Artwork compact name={playlist.name} src={playlist.image_url} spotifyUrl={playlist.spotify_url} />
          )}
        </div>
      )}
      {lines.length > 0 && <ul>{lines.map((line, index) => <li key={index}>{line}</li>)}</ul>}
      {wrote.length > 0 && (
        <>
          <h4>Written by me</h4>
          <dl>
            {wrote.map(({ label, text }, index) => (
              <div key={index}>
                <dt>{label}</dt>
                <dd>{text || "(empty)"}</dd>
              </div>
            ))}
          </dl>
        </>
      )}
      {path && <PageLink path={path} leave={leave} />}
      {closed || replaced ? (
        <p className="sh-raccoon-ended">{closed ? closedWords[closed] : "There is a newer one below."}</p>
      ) : (
        <>
          <div className="sh-raccoon-settle">
            <Button
              busy={busy}
              aria-disabled={off || !seen}
              aria-describedby={old ? oldId : undefined}
              onClick={() => settle("confirm")}
            >
              {confirm}
            </Button>
            <Button variant="secondary" aria-disabled={off} onClick={() => settle("cancel")}>Not now</Button>
            {/* The end of the buttons can be reached on any screen. All of them at once may not fit on a low one. */}
            <span ref={end} />
          </div>
          {/* The buttons stay, switched off, so that the focus on one of them is not lost. */}
          {old && <p className="sh-raccoon-ended" id={oldId}>This is too old. Ask me again.</p>}
        </>
      )}
    </section>
  );
}

const pageNames = [
  ["/activity", "Open Activity"], ["/routines", "Open Routines"], ["/workshop", "Open the Workshop"],
  ["/library", "Open the Library"], ["/inbox", "Open the Inbox"], ["/settings", "Open Settings"],
] as const;
type Leave = (samePage: boolean) => void;
export function PageLink({ path, leave }: { path: string; leave: Leave }) {
  const { pathname, search, hash } = useLocation();
  return (
    <Link className="sh-raccoon-link" to={path} onClick={() => leave(path === pathname + search + hash)}>
      {pageNames.find(([start]) => path.startsWith(start))?.[1] ?? "Open the page"}
    </Link>
  );
}

/**
 * True once the element has stood on the screen for a moment, so a press meant for something else can't hit it.
 * The moment begins again with each new `since`.
 */
function useSeen(element: RefObject<HTMLElement | null>, since: number) {
  const [seen, setSeen] = useState<number | null>(null);
  useEffect(() => {
    if (!element.current || seen === since) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const observer = new IntersectionObserver(([entry]) => {
      clearTimeout(timer);
      if (entry && entry.intersectionRatio >= 0.99) timer = setTimeout(() => setSeen(since), 600);
    }, { threshold: 0.99 });
    observer.observe(element.current);
    return () => {
      clearTimeout(timer);
      observer.disconnect();
    };
  }, [element, seen, since]);
  return seen === since;
}
