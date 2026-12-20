import type { WorkshopTrack } from "../../../api/contracts.ts";
export interface TrackLock {
  id: number;
  spotify_playlist_id: string;
  track_uri: string;
  position: number;
  lock_tier: "standard" | "super";
  created_at: string | null;
  expires_at: string | null;
  /** Spotify added_at of the pinned row, when known. */
  added_at?: string | null;
  /** Spotify revision that verifies the pinned slot for an ambiguous copy. */
  occurrence_snapshot_id?: string;
}
export interface Snapshot {
  id: number;
  playlist_id: string;
  playlist_name: string;
  track_uris: string[];
  track_count: number;
  snapshot_type: string;
  trigger_description: string | null;
  created_at: string | null;
}
export interface ExternalPlaylist {
  id: string;
  name: string;
  owner_id: string;
  description: string | null;
  track_count: number | null;
}
export interface PlaylistChoice {
  id: string;
  name: string;
  owner_display_name: string;
  image_url: string | null;
  total_tracks: number | null;
}
export type ExternalIntent = { url: string; source_position?: number; source_revision?: string } | { query: string };
export type ExternalResult =
  | {
      mode: "tracks";
      playlist: ExternalPlaylist;
      tracks: WorkshopTrack[];
      sourcePositions?: (number | null)[];
      sourceRevision?: string;
    }
  | {
      mode: "restricted";
      playlist: ExternalPlaylist;
      tracks: [];
      message: string;
      suggested_search: string;
    }
  | { mode: "search"; playlists: PlaylistChoice[] };
export interface SearchPage {
  tracks: WorkshopTrack[];
  query: string;
  offset: number;
  limit: number;
  more: boolean;
}
export interface PreviewResult {
  uris: string[];
  /** Previewed row behind each slot; absent from servers that predate it. */
  sources?: number[];
  algorithm: string;
}
export interface PreviewBody {
  algorithm: string;
  tracks: readonly unknown[];
  locked_positions?: Readonly<Record<number, string>>;
  [key: string]: unknown;
}
