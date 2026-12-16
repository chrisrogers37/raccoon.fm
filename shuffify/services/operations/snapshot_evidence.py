"""Proof that a snapshot-linked move can lose its private journal without losing any occurrence date."""

import json
from datetime import datetime

from shuffify.enums import SnapshotType
from shuffify.services.occurrence_moves import fingerprints, verify_occurrences
from shuffify.services.operations.commands.schemas import WorkshopCommitCommand


def _verified_move(document, command):
    """A replacement, mixed batch or incomplete finalization is never eligible by this policy."""
    if document.keys() - {
        "version", "status", "phase", "plans", "boundaries", "choices", "resources", "compensation",
        "runtime", "history", "result", "progress", "recovery",
    }:
        return False
    plan, = document["plans"]
    accepted, = document["boundaries"]["accepted"]
    result = document["result"]
    batches = plan["batches"]
    return (
        document["version"] == 1 and document["status"] == "succeeded" and document["phase"] == "forward"
        and document["compensation"] == [] and document["recovery"]["available"] is False
        and document["runtime"]["terminal_finalization"]["result"] == result
        and document["boundaries"]["current"] is None and accepted["state"] == "accepted"
        and accepted["name"] == "direct.publication.v1" and accepted["start"] == 0 and accepted["end"] == 1
        and plan["kind"] == "move" and plan["resource"] == command.playlist_id
        and plan["baseline"]["track_uris"] == command.baseline_track_uris
        and plan["baseline"]["track_added_at"] == command.baseline_added_at
        and plan["intent"]["sources"] == command.sources
        and plan["desired"]["track_uris"] == command.track_uris
        and plan["desired"]["track_added_at"] == [command.baseline_added_at[i] for i in command.sources]
        and 0 < len(batches) == plan["batches_done"] == result["confirmed_batches"] == result["total_batches"]
        and all(batch["state"] == "acknowledged" and batch["method"] == "PUT"
                and set(batch["body"]) == {"range_start", "range_length", "insert_before"} for batch in batches)
        and result["success"] is True and result["target_status"] == "saved" and result.get("error_code") is None
        and result["current_track_uris"] == result["saved_track_uris"] == command.track_uris
        and verify_occurrences(list(zip(command.baseline_track_uris, command.baseline_added_at, strict=True)),
                               command.sources, fingerprints(result["current_tracks"]))
    )


def independent_move(row, snapshot):
    """The keyed replay command retains every original date, and the public result retains the dated readback.

    Only one matching snapshot is supported. History ownership and all other retention holds are checked separately.
    No date transfer is needed for a proven in-place move. No other operation gets this exemption.
    """
    if (snapshot is None or row.kind != "workshop_commit" or row.state != "succeeded" or row.status != "success"
            or not row.request_key or row.schedule_id is not None or row.scheduled_for is not None
            or row.starter_outcome_version is not None or row.workspace_id != snapshot.workspace_id
            or row.id != snapshot.job_execution_id
            or snapshot.snapshot_type != SnapshotType.AUTO_PRE_COMMIT or row.targets != [snapshot.playlist_id]):
        return False
    try:
        command = WorkshopCommitCommand.model_validate(row.payload["command"], strict=True)
        if (type(row.payload["version"]) is not int or row.payload["version"] != 1
                or not isinstance(row.payload.get("intent"), dict) or not row.payload["intent"]
                or command.cleanup or snapshot.playlist_id != command.playlist_id
                or not (command.preserve_dated_order or command.agent_reorder_pin_revision
                        or command.reviewed_mode == "move")
                or not command.baseline_track_uris or snapshot.track_count != len(command.baseline_track_uris)
                or not all(datetime.fromisoformat(date).utcoffset() is not None for date in command.baseline_added_at)):
            return False
        saved = row.journal["runtime"]["local_steps"]["workshop.snapshot.v1"]
        return (
            saved["status"] == "completed" and saved["value"]["track_uris"] == command.baseline_track_uris
            and row.journal["history"]["scope"] == row.payload["history"]["scope"]
            and saved["value"]["id"] == snapshot.id and saved["value"]["playlist_id"] == snapshot.playlist_id
            and saved["value"]["snapshot_type"] == snapshot.snapshot_type
            and json.loads(snapshot.track_uris_json) == command.baseline_track_uris
            and _verified_move(row.journal, command)
        )
    except (KeyError, IndexError, AttributeError, TypeError, ValueError, OverflowError, RecursionError):
        # Unknown or damaged proof protects the entire row. Never log serialized owner content.
        return False
