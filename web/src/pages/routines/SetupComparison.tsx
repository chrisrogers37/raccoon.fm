import type { JsonRecord, RoutinePlaylist } from "../../api/contracts";
import { playlistLabel } from "../../components/playlist-cue";
import { Button, Input, Select } from "../../components/ui/controls";

type Setup = {
  saved_source_count: number;
  linked_collection: string;
  automatic_add: boolean;
  automatic_add_count?: number | null;
  active_pin_count: number;
};

export type Source = { source_ref: string; count: number; proposed_count: number; ordinal: number };
export type Comparison = {
  current: Setup;
  proposed: Setup;
  missing: string[];
  pin?: { action: string; position: number; add_can_shift_slot: boolean };
  saved_routines: { affected: boolean; ordinal: number }[];
  saved_sources?: Source[];
  changes?: { op: string; already_saved_ordinal?: number; requires_limit_update?: boolean }[];
};

function describe(setup: Setup) {
  const limit = setup.automatic_add_count;
  return [
    setup.saved_source_count + " sources",
    "collection " + setup.linked_collection,
    "automatic additions " +
      (setup.automatic_add ? "on" : "off") +
      (limit != null ? " (up to " + limit + ")" : ""),
    setup.active_pin_count + " pins",
  ].join(", ");
}

export function ComparedSetup({ result }: { result: Comparison }) {
  const impacted = result.saved_routines.filter((row) => row.affected).map((row) => row.ordinal);
  return (
    <>
      <p>Current · {describe(result.current)}</p>
      <p>
        Proposed · {describe(result.proposed)}.{" "}
        {impacted.length
          ? "Affects saved routines " + impacted.join(", ") + "."
          : "No existing routines affected."}
      </p>
      {result.pin && (
        <p>
          {result.pin.action} the copy at position {result.pin.position}.
          {result.pin.add_can_shift_slot && " Adding tracks can move this copy."}
        </p>
      )}
      {result.saved_sources
        ?.filter((row) => row.count !== row.proposed_count)
        .map((row) => (
          <p key={row.ordinal}>
            Source {row.ordinal} · collect up to {row.proposed_count} per run (currently {row.count}).
          </p>
        ))}
      {result.changes?.map((change, index) => (
        <p key={index}>
          Change {index + 1} · {change.op.replaceAll("_", " ")}
          {change.already_saved_ordinal && " · already saved as source " + change.already_saved_ordinal}
          {change.requires_limit_update && " · update its limit separately after adding."}
        </p>
      ))}
      {result.missing.length > 0 && (
        <p>Still needed · {result.missing.map((code) => code.replaceAll("_", " ")).join(", ")}</p>
      )}
    </>
  );
}

export type Addition = { kind: string; value: string; count: string };
export function sourceChanges(rows: Addition[], limits: Record<string, string>) {
  const changes: JsonRecord[] = rows.map(({ kind, value, count }) => {
    const source: JsonRecord =
      kind === "search"
        ? { op: "add_search_source", query: value.trim() }
        : kind === "url"
          ? { op: "add_playlist_source", url: value.trim() }
          : { op: "add_playlist_source", playlist_ref: value };
    if (count) source.count = Number(count);
    return source;
  });
  for (const [source_ref, count] of Object.entries(limits)) {
    if (count) changes.push({ op: "set_source_count", source_ref, count: Number(count) });
  }
  return changes;
}

export function SourceComparison({
  playlists,
  cues,
  rows,
  saved,
  limits,
  onChange,
  onLimit,
}: {
  playlists: RoutinePlaylist[];
  cues: ReadonlyMap<string, string>;
  rows: Addition[];
  saved: Source[];
  limits: Record<string, string>;
  onChange: (next: Addition[]) => void;
  onLimit: (next: Record<string, string>) => void;
}) {
  function patch(index: number, update: Partial<Addition>) {
    onChange(rows.map((item, i) => (i === index ? { ...item, ...update } : item)));
  }
  return (
    <>
      <div className="sh-graph-fields">
        {saved.map((row) => (
          <label key={row.source_ref}>
            Source {row.ordinal} limit
            <Input
              type="number"
              min={1}
              max={100}
              placeholder={String(row.count)}
              value={limits[row.source_ref] ?? ""}
              onChange={(event) => onLimit({ ...limits, [row.source_ref]: event.target.value })}
            />
          </label>
        ))}
      </div>
      {rows.map((row, i) => (
        <div className="sh-graph-fields" key={i}>
          <label>
            Source {i + 1} type
            <Select value={row.kind} onChange={(event) => patch(i, { kind: event.target.value, value: "" })}>
              <option value="search">Search</option>
              <option value="playlist">My playlist</option>
              <option value="url">Spotify URL</option>
            </Select>
          </label>
          {row.kind === "playlist" ? (
            <label>
              Source playlist
              <Select required value={row.value} onChange={(event) => patch(i, { value: event.target.value })}>
                <option value="">Choose a playlist</option>
                {playlists.map((item) => (
                  <option key={item.id} value={item.id}>
                    {playlistLabel(item, cues)}
                  </option>
                ))}
              </Select>
            </label>
          ) : (
            <label>
              {row.kind === "search" ? "Search source" : "Source URL"}
              <Input
                required
                type={row.kind === "search" ? "text" : "url"}
                value={row.value}
                onChange={(event) => patch(i, { value: event.target.value })}
              />
            </label>
          )}
          <label>
            Collect up to
            <Input
              type="number"
              min={1}
              max={100}
              value={row.count}
              onChange={(event) => patch(i, { count: event.target.value })}
            />
          </label>
          <Button variant="secondary" type="button" onClick={() => onChange(rows.filter((_, j) => i !== j))}>
            Remove source {i + 1}
          </Button>
        </div>
      ))}
      <Button
        variant="secondary"
        type="button"
        disabled={rows.length >= 20}
        onClick={() => onChange([...rows, { kind: "search", value: "", count: "" }])}
      >
        Compare another source
      </Button>
    </>
  );
}
