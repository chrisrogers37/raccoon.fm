import { useEffect, useMemo, useRef, useState } from "react";
import type { MouseEvent } from "react";
import { Link } from "react-router";
import type { ApiClient } from "../../api/client";
import { ApiRequestError, retryDeadline } from "../../api/errors";
import { Artwork } from "../../components/Artwork";
import { playlistCues, playlistSize } from "../../components/playlist-cue";
import { Button, Field, Input } from "../../components/ui/controls";
import { State } from "../../components/ui/States";
import { useClock } from "../library/hooks";
import { loadPicker, type PickerPlaylist } from "./core/client";

type Choice = PickerPlaylist & { cue: string };
function choices(rows: PickerPlaylist[]): Choice[] {
  const cues = playlistCues(rows);
  return rows.map((row) => ({ ...row, cue: cues.get(row.id) ?? "" }));
}
interface Entry {
  rows: Choice[] | null;
  pending?: Promise<void>;
  retryUntil: number;
  error: string;
  /** The search text of each visit, by its history entry. It is kept nowhere else. */
  searches: Map<string, string>;
}
const cached = new WeakMap<ApiClient, Map<string, Entry>>();
function entryFor(api: ApiClient, actor: string) {
  const scopes = cached.get(api) ?? new Map<string, Entry>();
  cached.set(api, scopes);
  let entry = scopes.get(actor);
  if (!entry) {
    entry = { rows: null, retryUntil: 0, error: "", searches: new Map() };
    scopes.set(actor, entry);
  }
  return entry;
}
function request(api: ApiClient, entry: Entry, force: boolean) {
  if (entry.pending) return entry.pending;
  if (Date.now() < entry.retryUntil) return Promise.resolve();
  entry.error = "";
  const pending = loadPicker(api, force)
    .then((rows) => {
      entry.rows = choices(rows);
      entry.retryUntil = 0;
    })
    .catch((e: unknown) => {
      // Transient failures can keep the last list, loss of access cannot.
      if (e instanceof ApiRequestError && [401, 403].includes(e.status))
        entry.rows = null;
      entry.error =
        e instanceof Error ? e.message : "Playlists could not be loaded.";
      entry.retryUntil = retryDeadline(e, Date.now()) ?? 0;
    })
    .finally(() => {
      if (entry.pending === pending) delete entry.pending;
    });
  entry.pending = pending;
  return pending;
}
export function PlaylistPicker({
  api,
  actor,
  current = null,
  visit,
  onChoose,
}: {
  api: ApiClient;
  actor: string;
  current?: string | null;
  /** The history entry to bring the search back for. Without it, each search starts empty. */
  visit?: string;
  onChoose?: (
    event: MouseEvent<HTMLAnchorElement>,
    playlist: PickerPlaylist,
  ) => void;
}) {
  const entry = useMemo(() => entryFor(api, actor), [api, actor]);
  const [query, setQuery] = useState(
      () => (visit && entry.searches.get(visit)) || "",
    ),
    [refresh, setRefresh] = useState(0),
    [state, setState] = useState(() => ({ ...entry })),
    search = useRef<HTMLInputElement>(null);
  const { rows, error, retryUntil, pending } = state;
  const now = useClock(retryUntil);
  const [arrived, setArrived] = useState(visit);
  if (visit !== arrived) {
    // Back or Forward to another visit of this page brings its own search. A
    // fragment, such as that of the skip link, belongs to the same visit.
    setArrived(visit);
    if (visit && !visit.includes("#"))
      setQuery(entry.searches.get(visit) ?? query);
  }
  useEffect(() => {
    if (visit) entry.searches.set(visit, query);
  }, [entry, visit, query]);
  useEffect(() => {
    const frame = requestAnimationFrame(() =>
      search.current?.focus({ preventScroll: true }),
    );
    return () => cancelAnimationFrame(frame);
  }, []);
  useEffect(() => {
    let active = true;
    const read =
      entry.pending ??
      (refresh || !current || !entry.rows
        ? request(api, entry, refresh > 0)
        : null);
    setState({ ...entry });
    void read?.then(() => {
      if (active) setState({ ...entry });
    });
    return () => {
      active = false;
    };
  }, [api, entry, refresh, current]);
  const q = query.trim().toLocaleLowerCase();
  const filtered = rows?.filter((p) => p.name.toLocaleLowerCase().includes(q));
  return (
    <div className="sh-picker">
      <div className="sh-picker-search">
        <Field id="workshop-playlist-search" label="Find a playlist">
          {(props) => (
            <Input
              {...props}
              ref={search}
              type="search"
              value={query}
              onChange={(e) => setQuery(e.currentTarget.value)}
            />
          )}
        </Field>
        {query && (
          <Button
            variant="secondary"
            onClick={() => {
              setQuery("");
              search.current?.focus();
            }}
          >
            Clear search
          </Button>
        )}
        <Button
          variant="secondary"
          busy={!!pending}
          disabled={now < retryUntil}
          onClick={() => setRefresh((n) => n + 1)}
        >
          {error && !rows ? "Try again" : "Refresh playlists"}
        </Button>
      </div>
      {error && (
        <p role="alert">
          {error} {rows && "Showing previous results."}{" "}
          {now < retryUntil &&
            `Try again in ${Math.ceil((retryUntil - now) / 1000)}s.`}
        </p>
      )}
      {!rows && !error && <State kind="loading" title="Loading playlists…" />}
      {rows && (
        <p role="status" className="sh-caption sh-text-muted">
          {!rows.length
            ? "No editable playlists here."
            : !filtered?.length
              ? "No playlists match."
              : `${filtered.length} ${filtered.length === 1 ? "playlist" : "playlists"}`}
        </p>
      )}
      {rows?.length === 0 && (
        <Link className="sh-workshop-text" to="/library">
          Check hidden playlists in Library
        </Link>
      )}
      {!!filtered?.length && (
        <ul className="sh-workshop-picker">
          {filtered.map((p) => {
            const identity = (
              <span>
                <strong>{p.name}</strong>
                <small>
                  {p.cue && p.cue + " · "}
                  {playlistSize(p.track_count)}
                  {p.id === current && <span>Current playlist</span>}
                </small>
              </span>
            );
            return (
              <li className="sh-picker-choice" key={p.id}>
                {p.id === current ? (
                  <span aria-current="page">{identity}</span>
                ) : (
                  <Link
                    to={`/workshop/${encodeURIComponent(p.id)}`}
                    onClick={(event) => onChoose?.(event, p)}
                  >
                    {identity}
                  </Link>
                )}
                <Artwork
                  compact
                  name={p.name + (p.cue ? " " + p.cue : "")}
                  src={p.image_url}
                  spotifyUrl={p.spotify_url}
                />
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
