"""Public owner operations. Only the bindings below can be invoked from a client."""

from dataclasses import dataclass, field
from importlib import import_module

from raccoon.schemas.owner import (
    activation,
    activity,
    assets,
    cleanup,
    controls,
    creation,
    direct,
    drafts,
    graphs,
    immediate,
    inbox,
    library,
    outcomes,
    pins,
    recovery,
    routines,
    schedules,
    selections,
    settings,
    snapshots,
    starter,
    unarchive,
    undo,
)
from raccoon.services.owner import continuations


@dataclass(frozen=True)
class Binding:
    command: str
    path: str
    tool: str
    discovery: bool = field(default=False, kw_only=True)
    continuation_fields: tuple[str, ...] | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class Operation(Binding):
    domain: str
    request: type[routines.PublicModel]
    description: str
    # Reads specify their own closed projection. Configuration and queue requests return a review.
    result: type[routines.PublicModel] | tuple[type[outcomes.Outcome], ...] = outcomes.PREVIEW
    provider_read: bool = False

    def service(self):
        # Resolve the declared module only after Flask and its services have initialized.
        return import_module(f"raccoon.services.owner.{self.domain}")


READS = (
    *activation.registrations(Operation),
    *creation.reads(Operation),
    *continuations.operations(Operation),
    Operation("draft stage", "/drafts/stage", "stage_draft", "drafts", drafts.Stage,
              "Open a private expiring draft with the workshop revision, or edit the current draft revision. "
              "Each position starts at one. No save or playlist change.", drafts.DraftPage, provider_read=True),
    Operation("draft shuffle", "/drafts/shuffle", "shuffle_draft", "drafts", drafts.Shuffle,
              "Apply one shuffle to this private draft only. Review the resulting order.", drafts.DraftPage,
              provider_read=True),
    Operation("draft get", "/drafts/get", "get_draft", "drafts", drafts.DraftGet,
              "Inspect a private draft and original positions before review.", drafts.DraftPage),
    Operation("draft discard", "/drafts/discard", "discard_draft", "drafts", drafts.DraftChange,
              "Discard only this version of a temporary draft. Does not delete a saved session.", drafts.Discarded),
    Operation("inbox stage", "/inbox/stage", "stage_pending", "drafts", drafts.StagePending,
              "Stage the selected pending tracks on a private draft. Inbox entries remain pending.",
              drafts.DraftPage, provider_read=True),
    Operation("archive stage", "/archive/stage", "stage_archived", "drafts", drafts.StageArchive,
              "Stage selected recent archive tracks or all remaining visible rows. Bulk staging skips existing copies "
              "but retains their cleanup for separate review. The originals do not change.",
              drafts.DraftPage, provider_read=True),
    Operation("session list", "/sessions/list", "list_saved_drafts", "saved_drafts", drafts.SessionList,
              "List saved Workshop sessions by revision and size. Names remain private.", drafts.SessionPage),
    Operation("session get", "/sessions/get", "get_saved_draft", "saved_drafts", drafts.SessionGet,
              "Inspect one saved order. Load it into a current draft with the load edit.", drafts.SessionDetail,
              provider_read=True),
    Operation("workshop get", "/workshop/get", "get_workshop", "selections", selections.WorkshopGet,
              "Reload editable order by one-based position with pin and duplicate evidence.",
              selections.OccurrencePage, provider_read=True),
    Operation("track search", "/tracks/search", "search_tracks", "selections", selections.TrackSearch,
              "Search the catalog. Return opaque choices in provider order without titles.",
              selections.SearchPage, provider_read=True, discovery=True),
    Operation("playlist external", "/playlists/external", "find_external_playlist", "selections",
              selections.ExternalGet,
              "Find an external playlist by name, link, ID or scoped reference. Restricted tracks stay unavailable.",
              selections.ExternalPage, provider_read=True, discovery=True),
    Operation("archive list", "/archive/list", "list_archived_tracks", "selections", selections.ArchiveList,
              "Inspect the recent archive window for one playlist.", selections.OccurrencePage, provider_read=True),
    Operation("snapshot tracks", "/snapshots/tracks", "list_snapshot_tracks", "selections", selections.SnapshotTracks,
              "Inspect a saved snapshot by position. Duplicate occurrences stay distinct.", selections.OccurrencePage),
    Operation("operation get", "/operations/get", "get_run", "routines", routines.RunGet,
              "Check an owned run's verified effect, recovery eligibility and state. Queued is pending.",
              routines.RunStatus),
    Operation("routine latest", "/routines/latest", "list_routine_latest", "routines", routines.LatestRequest,
              "Inspect the latest run for each saved routine. A null result means no execution.",
              routines.LatestResults),
    Operation("routine history", "/routines/history", "list_routine_history", "routines", routines.RoutineHistory,
              "Read saved routine runs newest first. Use get_run for proof of each effect.", routines.HistoryPage),
    Operation("routine list", "/routines/list", "list_routines", "routines", routines.RoutineList,
              "Find saved routines by playlist, job type, state or the weekday they run on. A weekday finds the daily "
              "ones, too. weekday_unclear names those whose timing alone does not tell, such as every 3 days: compare "
              "next_run_at. A linked routine runs with the first one of its chain. Ask which one if ambiguous.",
              routines.RoutinePage),
    Operation("routine get", "/routines/get", "get_routine", "routines", routines.RoutineGet,
              "Inspect a saved routine, revision, timer and manual eligibility before review.", routines.Routine),
    Operation("graph get", "/graphs/get", "get_graph", "graphs", graphs.GraphGet,
              "Inspect an approved graph, its anchor and dependencies by routine or graph reference.", graphs.Graph),
    Operation("graph history", "/graphs/history", "list_graph_history", "graphs", graphs.GraphHistory,
              "Inspect graph slots and worker-settled node outcomes. Manual runs are separate.", graphs.GraphPage),
    Operation("account get", "/account/get", "get_account_status", "controls", controls.AccountGet,
              "Check this workspace, pause status and the current connection only.", controls.AccountStatus),
    Operation("settings get", "/settings/get", "get_settings", "settings", settings.SettingsGet,
              "Inspect the workspace's Library defaults and snapshot preferences.", settings.SettingsView),
    Operation("email get", "/email/get", "get_activity_email", "settings", settings.EmailGet,
              "Inspect email preferences and delivery readiness. Recipient details are private.", settings.EmailView),
    Operation("activity list", "/activity/list", "list_activity", "activity", activity.ActivityList,
              "Browse the workspace Activity feed by type, state or origin.", activity.ActivityPage),
    Operation("activity get", "/activity/get", "get_activity", "activity", activity.ActivityGet,
              "Inspect a feed entry by entry_ref or run_ref. Use get_run for execution proof.", activity.ActivityEntry),
    Operation("activity summary", "/activity/summary", "get_activity_summary", "activity", activity.SummaryRequest,
              "Get workspace totals when history is visible.", activity.ActivitySummary),
    Operation("inbox list", "/inbox/list", "list_inbox", "inbox", inbox.InboxList,
              "List destinations with pending collection items.", inbox.InboxPage, discovery=True),
    Operation("inbox get", "/inbox/get", "get_inbox", "inbox", inbox.InboxGet,
              "Inspect pending items by destination. Use pending references to select exact copies.",
              inbox.InboxDetail),
    Operation("snapshot list", "/snapshots/list", "list_snapshots", "snapshots", snapshots.SnapshotList,
              "List saved snapshots for this playlist without track content.", snapshots.SnapshotPage),
    Operation("snapshot get", "/snapshots/get", "get_snapshot", "snapshots", snapshots.SnapshotGet,
              "Inspect a snapshot's date, size and revision.", snapshots.SnapshotView),
    Operation("hold get", "/holds/get", "get_playlist_hold", "holds", recovery.HoldGet,
              "Inspect the affected resources and any active playlist hold.", recovery.HoldView, provider_read=True),
    Operation("setup get", "/setup/get", "get_setup", "assets", assets.SetupGet,
              "Inspect sources, collection, archive, revision and dependencies for one playlist.",
              assets.SetupView, provider_read=True),
    Operation("starter get", "/starter/get", "get_starter", "starter", starter.StarterGet,
              "Check starter eligibility, an example or first scheduled progress. This never enrolls anyone.",
              starter.StarterView, provider_read=True, discovery=True),
    Operation("playlist history", "/playlists/history/get", "get_playlist_history", "undo", undo.HistoryGet,
              "Inspect undo eligibility for this connection only.", undo.HistoryView, provider_read=True),
    Operation("pin list", "/pins/list", "list_pins", "pins", pins.PinList,
              "Inspect current saved pins by one-based position and lifetime.", pins.PinPage, provider_read=True),
    Operation("pin get", "/pins/get", "get_pin", "pins", pins.PinGet,
              "Check one exact pin or playlist position before a change.", pins.PinDetail, provider_read=True),
    Operation("library list", "/library/list", "list_library", "library", library.LibraryList,
              "List playlist references and preferences. Filter by an exact owner-supplied name. "
              "Titles and track content stay private.", library.LibraryPage, provider_read=True, discovery=True),
    Operation("playlist get", "/playlists/get", "get_playlist", "library", library.PlaylistGet,
              "Inspect a playlist reference, setup and optional one-based pin position.",
              library.PlaylistDetail, provider_read=True),
    Operation("playlist list", "/playlists/list", "list_playlists", "library", library.PlaylistList,
              "List owned or editable playlists. Shared Workshop access requires a fresh check.",
              library.LibraryPage, provider_read=True, discovery=True),
    Operation("cleanup list", "/cleanup/list", "list_cleanup", "cleanup", cleanup.CleanupList,
              "List source tasks for one verified Workshop save. Does not run cleanup.", cleanup.CleanupPage),
    Operation("cleanup inspect", "/cleanup/inspect", "inspect_cleanup", "cleanup", cleanup.CleanupInspect,
              "Inspect a source task and all matching copies without writing.", cleanup.CleanupView,
              provider_read=True),
    Operation("playlist inspect", "/playlists/inspect", "inspect_playlist", "library", library.PlaylistInspect,
              "Inspect a live playlist and optional retained run status without applying changes.",
              library.PlaylistInspection, provider_read=True),
)

# These operations commit their configuration and confirmation receipt together.
CONFIGURATION = (
    Operation("session save", "/sessions/save/preview", "preview_saved_draft", "saved_drafts", drafts.Save,
              "Review saving this draft under the supplied name. Does not change Spotify."),
    Operation("session edit", "/sessions/edit/preview", "preview_saved_draft_edit", "saved_drafts", drafts.Edit,
              "Review renaming or updating this saved session from a draft revision."),
    Operation("session delete", "/sessions/delete/preview", "preview_saved_draft_delete", "saved_drafts", drafts.Delete,
              "Review deleting this exact saved session. Does not change Spotify."),
    Operation("hold keep", "/holds/keep/preview", "preview_hold_keep", "holds", recovery.HoldKeep,
              "Review keeping the observed order and releasing the selected hold.", provider_read=True),
    Operation("source watch", "/sources/watch/preview", "preview_source_watch", "assets", assets.SourceWatch,
              "Review watching a Spotify playlist link, URI or ID. No new timer unless auto_schedule is explicitly "
              "true. Omit timing to keep an existing timer.", provider_read=True),
    Operation("setup save", "/setup/save/preview", "preview_setup", "assets", assets.SetupSave,
              "Review exact setup edits, including removals, link changes and affected routines.", provider_read=True),
    Operation("workspace pause", "/workspace/pause/preview", "preview_workspace_pause", "controls",
              controls.WorkspacePause, "Review pausing or resuming this workspace and any queued work affected."),
    Operation("settings update", "/settings/preview", "preview_settings", "settings", settings.SettingsPatch,
              "Review preferences against the current revision. Omitted fields stay unchanged."),
    Operation("email update", "/email/preview", "preview_activity_email", "settings", settings.EmailPatch,
              "Review switching one Activity email category on or off. The recipient stays private. The type "
              "routine_problem mails a scheduled routine that fails or stops partway after a good run, every run that "
              "needs review, a run that cannot start at its set time until somebody acts, the second set time missed "
              "in a row, and a connection that pauses routines. Once an email says that an operation needs review, the "
              "other runs on the same playlist that wait for that review send none. Linked routines that do not start "
              "because of one another send one email together."),
    Operation("starter create", "/starter/create/preview", "preview_starter", "starter", starter.StarterCreate,
              "Review the guided shuffle schedule and first due time. This does not run it now.", provider_read=True),
    Operation("routine create", "/routines/create/preview", "preview_routine_create", "schedules",
              schedules.RoutineCreateRequest, "Review a new saved routine and its timer.", provider_read=True),
    Operation("routine edit", "/routines/edit/preview", "preview_routine_edit", "schedules",
              schedules.RoutineEditRequest, "Review definition changes to one saved routine.", provider_read=True),
    Operation("routine set-state", "/routines/state/preview", "preview_routine_state", "schedules",
              schedules.RoutineStateRequest, "Review pausing or resuming one saved routine. No immediate run.",
              provider_read=True),
    Operation("routine delete", "/routines/delete/preview", "preview_routine_delete", "schedules",
              schedules.RoutineDeleteRequest,
              "Review deleting one saved routine. Tell the user what happens to the routines linked with it."),
    Operation("library update", "/library/preview", "preview_library_update", "library", library.LibraryPatch,
              "Review a change to favorite or hidden state for one playlist.", provider_read=True),
    Operation("library move", "/library/move/preview", "preview_library_move", "library", library.LibraryMove,
              "Review a move to a one-based position in this Library section.", provider_read=True),
    Operation("library reset", "/library/reset/preview", "preview_library_reset", "library", library.LibraryReset,
              "Review resetting Library preferences and order."),
    Operation("activity review", "/activity/review/preview", "preview_activity_review", "activity",
              activity.ActivityReview, "Review marking a partial result reviewed. Playlist holds stay in place."),
    Operation("pin update", "/pins/preview", "preview_pin_update", "pins", pins.PinUpdate,
              "Review pinning, making permanent or releasing one exact copy.", provider_read=True),
    Operation("pin clear", "/pins/clear/preview", "preview_pin_clear", "pins", pins.PinClear,
              "Review releasing exact saved pins. Omit pin_refs to review all active pins.", provider_read=True),
    Operation("snapshot create", "/snapshots/create/preview", "preview_snapshot_create", "snapshots",
              snapshots.SnapshotCreate, "Review an optionally named snapshot of the saved order "
              "or of an exact draft revision.", provider_read=True),
    Operation("snapshot delete", "/snapshots/delete/preview", "preview_snapshot_delete", "snapshots",
              snapshots.SnapshotDelete, "Review deleting exactly one snapshot. This cannot be undone."),
)

# Each accepted review in this group creates one durable worker operation.
QUEUED = (
    *creation.registrations(Operation),
    *unarchive.registrations(Operation),
    Operation("cleanup retry", "/cleanup/retry/preview", "preview_cleanup_retry", "cleanup", cleanup.CleanupRetry,
              "Review one remaining source task. Removing a song affects every matching source copy. "
              "Never repeats the target save.", provider_read=True),
    Operation("workshop commit", "/workshop/commit/preview", "preview_workshop_commit", "draft_commit",
              drafts.DraftCommit, "Review the exact order, additions, removals and recovery limits. "
              "Show the draft, the warnings and archive_notice before asking the owner to approve.",
              provider_read=True),
    Operation("collection run", "/collections/run/preview", "preview_collection_run", "immediate",
              immediate.CollectionRunPreview,
              "Review one Collect, Add or Collect and Add with the get_setup revision. No timer changes. "
              "Direct Add overrides the automatic additions setting for this run only.", provider_read=True),
    Operation("operation restore", "/operations/restore/preview", "preview_operation_restore", "recovery",
              recovery.RestorePreview, "Review restoring the known unaccepted effects of one operation.",
              provider_read=True),
    Operation("playlist visibility", "/playlists/visibility/preview", "preview_playlist_visibility", "direct",
              direct.VisibilityPreview, "Review making one owned playlist public or private.", provider_read=True),
    Operation("playlist shuffle", "/playlists/shuffle/preview", "preview_playlist_shuffle", "direct",
              direct.ShufflePreview, "Review one shuffle and its exact position mapping, preserving pins.",
              provider_read=True),
    Operation("inbox dismiss", "/inbox/dismiss/preview", "preview_inbox_dismiss", "inbox", inbox.InboxDismiss,
              "Review dismissing the selected pending items, including any linked collection cleanup."),
    Operation("playlist undo", "/playlists/undo/preview", "preview_playlist_undo", "undo", undo.UndoPreview,
              "Review undoing the last saved order from this connection only.", provider_read=True),
    Operation("snapshot restore", "/snapshots/restore/preview", "preview_snapshot_restore", "snapshot_restore",
              snapshots.SnapshotRestore, "Review restoring one exact snapshot.", provider_read=True),
)

# Keep the original schemas for existing tools.
BINDINGS = (
    *READS, *CONFIGURATION, *QUEUED,
    Binding("starter visit", "/starter/visit", "record_starter_visit"),
    # Saved IDs and definition revisions survive grant rotation. The resulting preview does not.
    Binding("routine run", "/routines/run/preview", "preview_routine_run", continuation_fields=()),
    Binding("preview get", "/previews/get", "get_preview"),
    Binding("preview apply", "/previews/apply", "apply_preview"),
    Binding("preview cancel", "/previews/cancel", "cancel_preview"),
    Binding("playlist resolve", "/playlists/resolve", "resolve_playlist", discovery=True),
    Binding("playlist setup", "/playlists/setup/get", "get_playlist_setup"),
    Binding("playlist draft", "/playlists/setup/draft", "draft_playlist_setup"),
    Binding("playlist configure", "/playlists/setup/preview", "preview_playlist_setup"),
    Binding("playlist reorder", "/playlists/reorder/preview", "preview_reorder"),
    Binding("routine draft", "/routines/draft", "draft_routine"),
    Binding("graph draft", "/graphs/draft", "draft_routine_graph"),
    Binding("activity recent", "/activity/recent", "list_recent_activity"),
    Binding("setup status", "/setup/status", "get_setup_status"),
)


def manifest():
    from raccoon.services import agent_read, agent_writes

    inputs = {**agent_read._INPUT, **agent_writes._INPUT}
    descriptions = {**agent_read._DESCRIPTION, **agent_writes._DESCRIPTION}
    commands = {}
    for entry in BINDINGS:
        schema = inputs[entry.tool]
        # Preserve the current credential when the caller supplies a selection or a review revision.
        # A durable run reference can start a fresh restore review after rotation.
        continuations = [key for key in schema["properties"] if key in ("cursor", "expected_revision")
                         or (key.endswith(("_ref", "_refs")) and key != "run_ref")]
        if entry.continuation_fields is not None:
            continuations = list(entry.continuation_fields)
        commands[entry.command] = {
            "path": entry.path, "input": schema, "description": descriptions[entry.tool],
            "max_input_bytes": agent_read.input_limit(entry.tool),
            "refresh_before_discovery": entry.discovery or entry.tool.startswith("preview_"),
            "continuation_fields": sorted(continuations),
        }
    return commands
