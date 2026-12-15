import { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router";
import type { ApiClient } from "../../api/client";
import { ApiRequestError, retryDeadline } from "../../api/errors";
import { Artwork } from "../../components/Artwork";
import { Button, Field, Input } from "../../components/ui/controls";
import { State } from "../../components/ui/States";
import { useClock } from "../library/hooks";
import { loadPicker, type PickerPlaylist } from "./core/client";

type Choice = PickerPlaylist & { cue: string };
function choices(rows: PickerPlaylist[]): Choice[] {
  // Compute suffixes once for the full list. Filtering must never change a cue.
  const groups = new Map<string, string[]>();
  for (const row of rows) {
    const name = row.name.toLocaleLowerCase();
    const ids = groups.get(name) ?? [];
    ids.push(row.id);
    groups.set(name, ids);
  }
  return rows.map((row) => {
    const ids = groups.get(row.name.toLocaleLowerCase())!;
    let n = 4;
    while (
      n < row.id.length &&
      ids.some((id) => id !== row.id && id.endsWith(row.id.slice(-n)))
    )
      n++;
    return {
      ...row,
      cue: ids.length < 2 ? "" : "ID ending " + row.id.slice(-n),
    };
  });
}
interface Entry {
  rows: Choice[] | null;
  pending?: Promise<void>;
  retryUntil: number;
  error: string;
}
const cached = new WeakMap<ApiClient, Map<string, Entry>>();
function entryFor(api: ApiClient, actor: string) {
  const scopes = cached.get(api) ?? new Map<string, Entry>();
  cached.set(api, scopes);
  let entry = scopes.get(actor);
  if (!entry) {
    entry = { rows: null, retryUntil: 0, error: "" };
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
}: {
  api: ApiClient;
  actor: string;
  current?: string | null;
}) {
  const entry = useMemo(() => entryFor(api, actor), [api, actor]);
  const [query, setQuery] = useState(""),
    [refresh, setRefresh] = useState(0),
    [state, setState] = useState(() => ({ ...entry })),
    search = useRef<HTMLInputElement>(null);
  const { rows, error, retryUntil, pending } = state;
  const now = useClock(retryUntil);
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
  const index = rows?.findIndex((p) => p.id === current) ?? -1;
  const neighbor = (row: Choice | undefined, label: string) =>
    row && (
      <Link
        className="sh-workshop-text"
        to={`/workshop/${encodeURIComponent(row.id)}`}
      >
        {label}: {row.name} {row.cue}
      </Link>
    );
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
      {index >= 0 && !q && rows && rows.length > 1 && (
        <nav className="sh-workshop-neighbors" aria-label="Playlist navigation">
          {neighbor(rows[index - 1], "Previous playlist")}
          {neighbor(rows[index + 1], "Next playlist")}
        </nav>
      )}
      {!!filtered?.length && (
        <ul className="sh-workshop-picker">
          {filtered.map((p) => {
            const identity = (
              <span>
                <strong>{p.name}</strong>
                <small>
                  {p.cue && p.cue + " · "}
                  {p.track_count === null
                    ? "Count unavailable"
                    : `${p.track_count} ${p.track_count === 1 ? "track" : "tracks"}`}
                </small>
              </span>
            );
            return (
              <li className="sh-picker-choice" key={p.id}>
                {p.id === current ? (
                  <span aria-current="page">
                    {identity}
                    <small>Current playlist</small>
                  </span>
                ) : (
                  <Link to={`/workshop/${encodeURIComponent(p.id)}`}>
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
