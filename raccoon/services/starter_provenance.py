"""Stable scheduled starter identity across queueing and history retention."""

from datetime import datetime, timezone

from raccoon.services.starter_policy import STARTER_POLICY_VERSION

STARTER_OUTCOME_VERSION = 1


def starter_incarnation(schedule_id, created_at):
    return f"{schedule_id}/{created_at.astimezone(timezone.utc).isoformat()}"


def scheduled_starter_incarnation(kind, schedule_id, scheduled_for, payload):
    if kind != "schedule_run" or scheduled_for is None:
        return None
    command = payload.get("command")
    if not isinstance(command, dict) or command.get("triggered_by") != "scheduler":
        return None
    attribution = command.get("starter_attribution")
    if (
        not isinstance(attribution, dict)
        or attribution.get("policy_version") != STARTER_POLICY_VERSION
        or attribution.get("schedule_id") != schedule_id
    ):
        return None
    try:
        created = datetime.fromisoformat(attribution["schedule_created_at"])
    except (KeyError, TypeError, ValueError):
        return None
    return starter_incarnation(schedule_id, created) if created.tzinfo is not None else None
