/** Public API wire contracts. JSON field names remain snake_case. */
import type { Routine as OwnerRoutine } from "./owner.ts";

/** Extra fields on a server-issued saved-run review. Omitted by earlier API versions. */
export type SavedRunReview = Pick<OwnerRoutine, "revision" | "enabled" | "timing" | "graph_role" | "next_run_at"> & {
  changes_schedule: false;
  request_started_at?: string;
  expires_at: string;
  pinned_positions: number[];
  move_count?: number | null;
  track_count?: number;
  order_method?: "move" | "no_change" | "replace";
  date_warning?: string | null;
  position_mapping?: number[];
  occurrence_only?: boolean;
  recovery_warning?: string | null;
};

/**
 * @asType integer
 * @minimum 0
 */
export type Count = number;
/**
 * @asType integer
 * @minimum 1
 */
export type DatabaseId = number;
/**
 * @asType integer
 * @minimum 1
 * @maximum 50
 */
export type SnapshotLimit = number;
/** An ISO 8601 timestamp supplied by the server. */
export type Timestamp = string;
export type JsonValue = string | number | boolean | null | JsonValue[] | { [key: string]: JsonValue };
/** Extensible metadata and preferences intentionally retain arbitrary JSON values. */
export type JsonRecord = { [key: string]: JsonValue };

export interface SuccessEnvelope {
  success: true;
  message?: string;
  category?: 'success';
}
export interface FieldError { path: string; message: string }
export interface ApiError {
  success: false;
  error_code: string;
  message: string;
  category: string;
  retryable?: boolean;
  retry_after?: number | null;
  field_errors?: FieldError[];
  operation_id?: DatabaseId;
}
export type ApiResponse<T extends SuccessEnvelope> = T | ApiError;

export const authNoticeCodes = [
  'access_denied', 'oauth_failed', 'missing_code', 'invalid_state',
  'authentication_failed', 'consent_required', 'invitation_required', 'login_failed',
] as const;
export type AuthNoticeCode = (typeof authNoticeCodes)[number];
/** A fixed-map notice is consumed from the session once. No OAuth query text is returned. */
export interface AuthNotice {
  code: AuthNoticeCode;
  category: 'error' | 'success' | 'info';
  message: string;
}
export interface SessionUser { id: string; display_name: string | null; image_url: string | null }
export interface SessionWorkspace { id: DatabaseId; name: string }
// The workspace's Spotify app: none until one is saved, then its connection's status.
export const spotifyAppStatuses = ['none', 'unchecked', 'ok', 'broken'] as const;
export type SpotifyAppStatus = (typeof spotifyAppStatuses)[number];
// Why a broken connection broke: Spotify refused its app, its access, or its account.
export const brokenReasons = ['app_rejected', 'access_revoked', 'user_not_allowed'] as const;
export type BrokenReason = (typeof brokenReasons)[number];
// How a Spotify connect ended short of connecting. The session keeps it until
// the next connect starts, a connect succeeds, an app is saved, or the person
// signs in or out.
export const connectNoticeCodes = [
  'access_denied', 'invalid_state', 'missing_code', 'oauth_failed', 'spotify_error',
  'spotify_app_rejected', 'spotify_user_not_allowed', 'wrong_spotify_account',
  'spotify_account_in_use_elsewhere', 'app_in_use_elsewhere', 'authentication_failed',
] as const;
export type ConnectNoticeCode = (typeof connectNoticeCodes)[number];
/** @pattern ^[0-9a-f]{64}$ */
export type SpotifyGrantScope = string;
export interface WorkspaceSetup {
  spotify_app: SpotifyAppStatus;
  // Whether the workspace's Spotify connection can act: an account connected,
  // its refresh token stored, and not broken.
  spotify_connected: boolean;
  /** Signed browser binding to this login and retained Spotify grant. */
  spotify_grant_scope?: SpotifyGrantScope | null;
  routine_starter_enabled?: boolean;
  // This session has an app awaiting a successful connect.
  spotify_app_pending: boolean;
  // The site's public origin plus /spotify/callback; null when none is configured.
  redirect_url: string | null;
  connect_notice: ConnectNoticeCode | null;
  // Why the connection broke while spotify_app is broken; null otherwise.
  broken_reason: BrokenReason | null;
  // How many of the workspace's schedules are enabled: all of them paused while its app can't act.
  enabled_schedule_count: Count;
}
/** Older API versions omit the endpoint metadata. */
export interface SessionFeatures {
  /** Compatibility field for older clients. Current owners always have the settings page. */
  agent_connections?: boolean;
  /** The public MCP endpoint; null where no public origin is configured. Never holds a credential. */
  mcp_url: string | null;
  /** Whether this person can talk to the raccoon. Older API versions omit it. */
  chat?: boolean;
}
export interface SignedOutSession extends SuccessEnvelope {
  signed_in: false;
  user: null;
  workspace: null;
  setup: null;
  notice: AuthNotice | null;
}
export interface SignedInSession extends SuccessEnvelope {
  signed_in: true;
  /** Older API versions omit the workspace feed capability. */
  activity_feed_enabled?: boolean;
  /** Older API versions omit owner email settings. */
  activity_email_settings_enabled?: boolean;
  user: SessionUser;
  workspace: SessionWorkspace;
  setup: WorkspaceSetup;
  features?: SessionFeatures;
  /** Present only when signed in; never persisted in fixtures or logs from real sessions. */
  csrf_token: string;
  notice: AuthNotice | null;
}
export type SessionContext = SignedOutSession | SignedInSession;

export interface ShuffleParams {
  keep_first?: Count;
  section_count?: Count;
  shuffle_percentage?: number;
  shuffle_location?: 'front' | 'back';
  min_spacing?: Count;
  jitter?: Count;
  shuffle_within_albums?: 'no' | 'yes';
}
export interface RoutineParams extends ShuffleParams {
  rotation_mode?: 'swap';
  rotation_count?: Count;
  target_size?: Count;
  protect_count?: Count;
  drip_count?: Count;
}
export interface NumberParameter {
  type: 'integer' | 'float';
  description: string;
  default: number;
  min?: number;
  max?: number;
}
export interface StringParameter {
  type: 'string';
  description: string;
  default: string;
  options: string[];
}
export type AlgorithmParameter = NumberParameter | StringParameter;
export interface Algorithm {
  name: string;
  class_name: string;
  description: string;
  parameters: { [name: string]: AlgorithmParameter };
}
export interface AlgorithmOption { value: string; label: string }
export type Theme = 'light' | 'dark' | 'system';
export interface UserSettings {
  id: DatabaseId;
  default_algorithm: string | null;
  /** Stored preferences retain parameters from custom or unavailable algorithms. */
  default_algorithm_params: JsonRecord;
  theme: Theme;
  notifications_enabled: boolean;
  auto_snapshot_enabled: boolean;
  max_snapshots_per_playlist: SnapshotLimit;
  /** Unused. The server still sends it for pages loaded before an update. */
  dashboard_show_recent_activity?: boolean;
  extra: JsonRecord;
  created_at: Timestamp | null;
  updated_at: Timestamp | null;
}
/** GET and POST /api/settings return this same complete context. */
export interface SettingsContext extends SuccessEnvelope {
  /** Opaque preference revision, omitted by older servers. */
  revision?: string;
  settings: UserSettings;
  algorithms: Algorithm[];
  algorithm_options: AlgorithmOption[];
}
export interface SettingsUpdateRequest {
  /** Send the revision from the context that the owner edited. */
  expected_revision?: string;
  default_algorithm?: string | null;
  default_algorithm_params?: JsonRecord;
  theme?: Theme;
  notifications_enabled?: boolean;
  auto_snapshot_enabled?: boolean;
  max_snapshots_per_playlist?: SnapshotLimit;
  extra?: JsonRecord;
}

export type JobType = 'raid' | 'shuffle' | 'raid_and_shuffle' | 'raid_and_drip' | 'rotate' | 'drip';
export type TriggeredBy = 'manual' | 'scheduler' | null;
export type ExecutionStepName = 'raid' | 'shuffle' | 'rotate' | 'drip';
export type ExecutionStepStatus = 'complete' | 'partial' | 'unknown' | 'failed' | 'restored' | 'not_started' | 'pending';
export type FactStatus = 'complete' | 'failed' | 'unknown' | 'restored' | 'not_required';
export interface ExecutionCounts {
  tracks_collected?: Count;
  tracks_moved_to_target?: Count;
  tracks_removed_from_collection?: Count;
  tracks_reordered?: Count;
  tracks_archived?: Count;
  tracks_returned?: Count;
  archive_overlaps_removed?: Count;
  tracks_removed_from_target?: Count;
  tracks_removed_from_archive?: Count;
}
export interface ExecutionResourceFact {
  resource: string;
  status: FactStatus;
  phase?: ExecutionStepName | 'archive_purge';
  kind?: 'target' | 'collection' | 'archive';
  mutation_type?: 'track_order' | 'track_membership';
  affected_count?: Count;
  dispatched: boolean;
}
export interface ExecutionBookkeepingFact {
  kind: 'pending_stage' | 'pending_promotion' | 'pending_restore' | 'execution_record';
  status: FactStatus;
  resource?: string;
  affected_count?: Count;
}
export interface ExecutionStep {
  step: ExecutionStepName;
  status: ExecutionStepStatus;
  counts?: ExecutionCounts;
  /**
   * The sources a Collect could not read. Empty when their names were not kept.
   * @maxItems 12
   */
  unread_sources?: string[];
  /**
   * The step stored no snapshot of the previous order. The reason, or empty when none can be told.
   * @maxLength 256
   */
  missing_snapshot?: string;
  /** @maxItems 12 */
  resources: ExecutionResourceFact[];
  /** @maxItems 12 */
  bookkeeping: ExecutionBookkeepingFact[];
}
export interface UnavailableExecutionDetail {
  detail_status: 'unavailable';
  version: null;
  steps: null;
}
export interface AvailableExecutionDetail {
  detail_status: 'available';
  version: 1;
  operation: JobType;
  execution_id: DatabaseId;
  outcome: 'complete' | 'partial' | 'unknown';
  /**
   * @minItems 1
   * @maxItems 4
   */
  steps: ExecutionStep[];
  run_state?: 'running' | 'finished';
  resource_ids?: { target?: string; collection?: string; archive?: string };
  execution_record?: 'complete' | 'unknown';
}
export type ExecutionDetail = UnavailableExecutionDetail | AvailableExecutionDetail;
export interface JobExecution {
  outcome?: 'queued' | 'running' | 'compensating' | 'succeeded' | 'failed' | 'rolled_back' | 'needs_attention' | 'skipped' | 'unknown';
  id: DatabaseId;
  schedule_id: DatabaseId | null;
  started_at: Timestamp | null;
  completed_at: Timestamp | null;
  status: string;
  tracks_added: Count | null;
  tracks_total: Count | null;
  error_message: string | null;
  result_detail: ExecutionDetail;
  scheduled_skip?: { scheduled_for: Timestamp; reason: string };
}
export interface RoutineHistoryEntry extends JobExecution {
  operation_available?: boolean;
  triggered_by?: TriggeredBy;
}
export interface ActivityExecution extends JobExecution {
  operation_available?: boolean;
  schedule_name: string | null;
  job_type: JobType | 'unknown';
  /** Null means no persisted origin is known; readers must never guess an origin. */
  triggered_by: TriggeredBy;
  starter_timezone?: string;
  starter_outcome_version?: 1;
  starter_outcome?: StarterOutcome | 'rolled_back';
  starter_changed_positions?: Count | null;
}
export type StarterOutcome = 'verified' | 'unchanged' | 'skipped' | 'failed' | 'uncertain';
export type StarterProgressState = StarterOutcome | 'pending' | 'waiting' | 'delayed' | 'running' | 'unavailable';
export interface StarterProgress {
  state: StarterProgressState;
  execution_id: DatabaseId | null;
  changed_positions: Count | null;
}
export interface Activity {
  id: DatabaseId;
  activity_type: string;
  description: string;
  playlist_id: string | null;
  playlist_name: string | null;
  metadata: JsonRecord | null;
  created_at: Timestamp | null;
  triggered_by: TriggeredBy;
}
export interface QuickStats {
  total_shuffles: Count;
  total_scheduled_runs: Count;
  total_snapshots: Count;
  active_schedule_count: Count;
}
export interface ActivityContext extends SuccessEnvelope {
  stats: QuickStats;
  /** @maxItems 100 */
  activities: Activity[];
  /** @maxItems 20 */
  executions: ActivityExecution[];
}
export interface ActivityRunContext extends SuccessEnvelope { execution: ActivityExecution | null }

export type AttentionState = 'open' | 'reviewed' | 'resolved';
export interface FeedEntry {
  id: DatabaseId;
  source_tasks?: true;
  operation_id?: DatabaseId;
  operation_available?: boolean;
  triggered_by?: TriggeredBy;
  type: string;
  title: string;
  occurred_at: Timestamp;
  state: AttentionState | null;
  description: string;
  href: string | null;
  run: ActivityExecution | null;
  activity: Activity | null;
  history: { occurred_at: Timestamp; description: string }[];
}
export interface FeedScope extends SuccessEnvelope {
  workspace_id: DatabaseId;
  show_spotify_history: boolean;
  grant_generation: Count;
}
export interface ActivityFeedPage extends FeedScope {
  entries: FeedEntry[];
  next_cursor: string | null;
  types: { value: string; label: string }[];
  stats?: QuickStats;
}
export interface ActivityFeedDetail extends FeedScope {
  entry: FeedEntry | null;
}

/** Shared playlist projection used by the library and user-playlist picker. */
export interface PlaylistSummary {
  id: string;
  name: string;
  image_url: string | null;
  track_count: Count;
  spotify_url: string;
}
export interface LibraryRow extends PlaylistSummary {
  public: boolean | null;
  pinned: boolean;
  hidden: boolean;
  can_undo: boolean;
  /** A snapshot saved before a change can be restored. Absent without one and while the session has history. */
  can_restore?: boolean;
  /** The playlist's own method. Absent while it starts from the default. */
  shuffle_method?: ShuffleDefaults;
}
export interface PlaylistRef { id: string; name: string }
export interface UserPlaylistsContext extends SuccessEnvelope { playlists: PlaylistSummary[] }
export interface ShuffleDefaults { algorithm: string | null; params: ShuffleParams }
export interface LibraryGreeting {
  is_new_user: boolean;
  is_returning_user: boolean;
  display_name: string | null;
  activity_since_last_login_count: Count;
}
export interface RoutineDefinition {
  advanced_cron?: true;
  job_type: JobType;
  target_playlist_id: string;
  target_playlist_name: string | null;
  source_playlist_ids: string[];
  algorithm_name: string | null;
  /** Persisted routines retain parameters from custom or unavailable algorithms. */
  algorithm_params: JsonRecord;
  schedule_type: 'interval' | 'cron';
  schedule_value: string;
  timezone: string | null;
}
export interface Schedule extends RoutineDefinition {
  id: DatabaseId;
  is_enabled: boolean;
  last_run_at: Timestamp | null;
  last_status: string | null;
  last_error: string | null;
  created_at: Timestamp | null;
  updated_at: Timestamp | null;
}
export interface Dashboard {
  is_returning_user: boolean;
  recent_activity: Activity[];
  activity_since_last_login: Activity[];
  activity_since_last_login_count: Count;
  quick_stats: QuickStats;
  active_schedules: Schedule[];
  recent_job_executions: ActivityExecution[];
}
export interface LibraryContext extends SuccessEnvelope {
  /** Arrays retain preference order; the three section names are fixed. */
  sections: { favorites: LibraryRow[]; playlists: LibraryRow[]; hidden: LibraryRow[] };
  algorithms: Algorithm[];
  shuffle_defaults: ShuffleDefaults;
  greeting: LibraryGreeting;
  dashboard: Dashboard;
}

export interface TimingBase {
  timezone: string | null;
  text: string;
  schedule_type: 'interval' | 'cron';
  schedule_value: string;
  effective_timezone: string | null;
  legacy: boolean;
  explanation: string | null;
}
export interface IntervalTiming extends TimingBase {
  kind: 'interval';
  interval: 'every_6h' | 'every_12h' | 'daily' | 'every_3d' | 'weekly';
}
export interface DailyTiming extends TimingBase { kind: 'daily'; time: string }
export interface WeeklyTiming extends TimingBase {
  kind: 'weekly';
  time: string;
  weekday: 'mon' | 'tue' | 'wed' | 'thu' | 'fri' | 'sat' | 'sun';
}
export interface AdvancedTiming extends TimingBase { kind: 'advanced'; expression: string }
export type RoutineTiming = IntervalTiming | DailyTiming | WeeklyTiming | AdvancedTiming;
export interface StarterTiming {
  state: 'pending' | 'future' | 'due' | 'missed';
  scheduled_for: Timestamp | null;
}
export interface RoutineRegistration {
  status: 'unavailable' | 'paused' | 'workspace_paused' | 'registered' | 'needs_attention';
  next_run_at: Timestamp | null;
  effective_timezone: string | null;
  starter_timing?: StarterTiming;
}
export interface RoutineGraphLink {
  role: 'anchor' | 'linked';
  anchor_id: DatabaseId;
  upstream_ids: DatabaseId[];
  reason: string | null;
  reason_label: string | null;
  /** The place in which the linked routines run, from 1. A deleted one leaves a gap. Older API versions omit it. */
  position?: Count;
  /** What becomes of the others if this one is deleted. Older API versions omit it. */
  others?: 'continue' | 'changed' | 'unusable';
  /** Only while a deleted or changed routine stops them: the review that approves them as they are now. */
  close_intent?: ReviewIntent;
  /** Comes with that review: what this routine does now, step by step. */
  does?: string[];
}
export interface ReviewIntent { version: number; issued_at: number; signature: string }
export interface RoutineRow {
  schedule_id: DatabaseId;
  schedule: Schedule;
  definition: RoutineDefinition;
  schedule_revision: string;
  delete_intent?: ReviewIntent;
  timing: RoutineTiming;
  /** The days on which it can run, in its own timezone. A linked one has those of the first. Older API versions omit it. */
  weekdays?: WeeklyTiming['weekday'][];
  registration: RoutineRegistration;
  graph?: RoutineGraphLink;
  starter_progress?: StarterProgress;
  state: 'active' | 'paused' | 'workspace_paused' | 'needs_attention';
  state_label: 'Active' | 'Paused' | 'Workspace paused' | 'Saved—registration needs attention';
}
export interface RoutinePlaylist { id: string; name: string; track_count?: Count | null }
export interface RoutinesContext extends SuccessEnvelope { routines: RoutineRow[]; playlists: RoutinePlaylist[] }
/** Navigation intent crosses the API boundary as a code, never as a URL. */
export type ReturnTarget = 'playlist' | 'routines' | 'routine' | 'library';

export interface WorkshopPlaylist {
  id: string;
  name: string;
  owner_id: string;
  description: string | null;
  total_tracks: Count | null;
  public: boolean | null;
}
export interface WorkshopTrack {
  id: string;
  name: string;
  uri: string;
  duration_ms: Count | null;
  is_local: boolean;
  added_at: Timestamp | null;
  artists: (string | null)[];
  artist_urls: (string | null)[];
  album_name: string | null;
  album_image_url: string | null;
  track_url: string | null;
}
export interface UpstreamSource {
  id: DatabaseId;
  target_playlist_id: string;
  source_playlist_id: string | null;
  source_url: string | null;
  source_type: 'own' | 'external' | 'search_query';
  source_name: string | null;
  search_query: string | null;
  last_resolved_at: Timestamp | null;
  last_resolve_pathway: string | null;
  last_resolve_status: string | null;
  last_track_count: Count | null;
  raid_count: Count;
  created_at: Timestamp | null;
}
export interface RecentlyLoadedPlaylist {
  id: string;
  name: string;
  owner_id: string;
  track_count: Count | null;
}
export interface WorkshopContext extends SuccessEnvelope {
  playlist: WorkshopPlaylist;
  tracks: WorkshopTrack[];
  snapshot_id?: string;
  algorithms: Algorithm[];
  /** The playlist's own method. Absent while it starts from the default. */
  shuffle_method?: ShuffleDefaults;
  shuffle_defaults?: ShuffleDefaults;
  upstream_sources: { [playlist_id: string]: UpstreamSource[] };
  previous: PlaylistRef | null;
  next: PlaylistRef | null;
  /** @maxItems 10 */
  recently_loaded: RecentlyLoadedPlaylist[];
}

export const operationStates = [
  'queued', 'running', 'compensating', 'succeeded',
  'failed', 'rolled_back', 'needs_attention',
] as const;
export type OperationState = (typeof operationStates)[number];
export const terminalOperationStates: ReadonlySet<OperationState> = new Set([
  'succeeded', 'failed', 'rolled_back', 'needs_attention',
]);
/** The terminal states other than needs_attention. */
export const confirmedOperationStates: ReadonlySet<OperationState> = new Set([
  'succeeded', 'failed', 'rolled_back',
]);
/** The terminal states other than succeeded. */
export const unsuccessfulOperationStates: ReadonlySet<OperationState> = new Set([
  'failed', 'rolled_back', 'needs_attention',
]);
export interface OperationProgress {
  batches_done?: Count;
  total_batches?: Count;
  phase?: 'forward' | 'compensating';
}
export interface OperationRecovery {
  available: boolean;
  action: 'restore' | null;
  reason: string | null;
  resolved_operation_id?: DatabaseId;
  restoration_operation_id?: DatabaseId;
  acknowledged_targets?: string[];
}
/** Private commands, credentials, baselines, and lease tokens never cross this boundary. */
export interface Operation {
  id: DatabaseId;
  kind: string;
  state: OperationState;
  targets: string[];
  started_at: Timestamp | null;
  completed_at: Timestamp | null;
  progress: OperationProgress;
  result: JsonRecord | null;
  recovery: OperationRecovery;
}
export interface OperationContext extends SuccessEnvelope { operation: Operation }
export interface OperationAccepted {
  success: true;
  category: 'info';
  message: string;
  operation_id: DatabaseId;
  operation: Operation;
}

/** @pattern ^[0-9a-f]{64}$ */
export type RestoreDigest = string;
/** @maxLength 1024 */
export type RestoreMetadataText = string;
export interface RestoreResourceDigest { playlist_id: string; digest: RestoreDigest }
export interface OperationRestoreReview {
  version: 1;
  reviewed_scope: RestoreDigest;
  /** @minItems 1 @maxItems 100 */
  reviewed_resources: RestoreResourceDigest[];
}
export interface OperationRestoreRequest { reviewed: OperationRestoreReview }
export interface RestoreCurrentMetadata {
  name?: RestoreMetadataText | null;
  description?: RestoreMetadataText | null;
  public?: boolean | null;
}
export interface RestoreDesiredMetadata {
  name?: RestoreMetadataText;
  description?: RestoreMetadataText;
  public?: boolean;
}
export interface OperationRestoreResource {
  playlist_id: string;
  name: string | null;
  role: 'restore' | 'guard';
  scope: 'tracks' | 'metadata';
  /** @maxItems 4 */
  write_fields: ('tracks' | 'name' | 'description' | 'public')[];
  current_count: Count | null;
  desired_count: Count | null;
  /** @maxItems 20 */
  current_preview: string[];
  /** @maxItems 20 */
  desired_preview: string[];
  current_metadata: RestoreCurrentMetadata;
  desired_metadata: RestoreDesiredMetadata;
  metadata_truncated: boolean;
}
export interface OperationRestoreContext extends SuccessEnvelope {
  context: {
    kind: 'operation_restore';
    operation_id: DatabaseId;
    available: true;
    reviewed: OperationRestoreReview;
    /** @minItems 1 @maxItems 100 */
    resources: OperationRestoreResource[];
  };
}
