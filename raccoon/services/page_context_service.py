"""Read-only projections shared by page context endpoints."""

from raccoon.services.execution_result_service import operation_available, run_outcome, serialize_starter_outcome
from raccoon.services.starter_policy import STARTER_POLICY_VERSION
from raccoon.services.state_service import StateService
from raccoon.spotify.api import playlist_item_count

RETURN_TARGETS = frozenset({"playlist", "routines", "routine", "library"})


def playlist_row(playlist, *, projection="summary", preference=None, session_state=None, shuffle_method=None,
                 has_automatic_snapshot=False):
    """Project one Spotify playlist into a picker summary or a library row."""
    images = playlist.get("images") or []
    external = playlist.get("external_urls") or {}
    row = {
        "id": playlist["id"],
        "name": playlist["name"],
        "image_url": images[0].get("url") if images else None,
        "track_count": playlist_item_count(playlist),
        "spotify_url": external.get("spotify") or f"https://open.spotify.com/playlist/{playlist['id']}",
    }
    if projection == "library":
        row.update(
            public=playlist.get("public"),
            pinned=bool(preference and preference.is_pinned),
            hidden=bool(preference and preference.is_hidden),
            can_undo=StateService.can_undo(session_state or {}, playlist["id"]),
        )
        if has_automatic_snapshot and StateService.get_playlist_state(session_state or {}, playlist["id"]) is None:
            # The session's own history comes first, also when Undo has stepped back to its start.
            row["can_restore"] = True
        if shuffle_method:
            row["shuffle_method"] = shuffle_method
    elif projection != "summary":
        raise ValueError("Unknown playlist projection")
    return row


def triggered_by(metadata):
    """Report a recorded origin; absent or unknown origins stay unknown."""
    value = metadata.get("triggered_by") if isinstance(metadata, dict) else None
    return value if value in ("manual", "scheduler") else None


def activity_row(activity):
    """Keep the full activity metadata and surface its recorded origin."""
    row = dict(activity) if isinstance(activity, dict) else activity.to_dict()
    row["triggered_by"] = triggered_by(row.get("metadata"))
    return row


def execution_row(execution):
    """Keep the complete durable execution detail without inferring its origin."""
    row = dict(execution)
    origin = row.get("triggered_by")
    row["triggered_by"] = origin if origin in ("manual", "scheduler") else triggered_by(row.get("metadata"))
    return row


def serialize_activity_execution(execution):
    """Project owned run history with its captured starter context, when present."""
    row = execution.to_dict()
    schedule = execution.schedule
    if schedule is not None and schedule.workspace_id != execution.workspace_id:
        schedule = None
        row["schedule_id"] = None
    metadata = execution.result_json.get("metadata") if isinstance(execution.result_json, dict) else None
    row.update(
        operation_available=operation_available(execution),
        outcome=run_outcome(execution.state, execution.status),
        triggered_by=triggered_by(metadata),
        schedule_name=schedule.target_playlist_name if schedule else None,
        job_type=schedule.job_type if schedule else "unknown",
    )
    command = execution.payload.get("command") if isinstance(execution.payload, dict) else None
    if (execution.kind == "schedule_run" or "scheduled_skip" in row) and isinstance(command, dict):
        row["triggered_by"] = triggered_by(command) or row["triggered_by"]
    captured = command.get("starter_attribution") if isinstance(command, dict) else None
    return add_starter_context(row, execution, captured)


def add_starter_context(row, execution, captured):
    """Use the same retained starter evidence in exact history and the owner feed."""
    if (execution.kind == "schedule_run" or "scheduled_skip" in row) and isinstance(captured, dict):
        if captured.get("policy_version") == STARTER_POLICY_VERSION:
            label, zone = captured.get("target_label"), captured.get("timezone")
            if isinstance(label, str) and label:
                row["schedule_name"] = label
            if isinstance(zone, str) and zone:
                row["starter_timezone"] = zone
            row["job_type"] = "shuffle"
    if row["triggered_by"] == "scheduler":
        row.update(serialize_starter_outcome(execution))
    return row


def dashboard_context(dashboard):
    """Use the same activity and execution projections inside the library dashboard."""
    return {
        **dashboard,
        "recent_activity": [activity_row(row) for row in dashboard["recent_activity"]],
        "activity_since_last_login": [activity_row(row) for row in dashboard["activity_since_last_login"]],
        "recent_job_executions": [execution_row(row) for row in dashboard["recent_job_executions"]],
    }


def recently_loaded(history):
    """Project the bounded external-playlist history stored by Workshop."""
    if not isinstance(history, list):
        return []
    return [
        {"id": row["id"], "name": row["name"], "owner_id": row.get("owner_id", ""),
         "track_count": row.get("track_count")}
        for row in history[:10]
        if isinstance(row, dict) and isinstance(row.get("id"), str) and isinstance(row.get("name"), str)
    ]
