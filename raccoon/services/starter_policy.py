"""Scheduling policy for starter routines."""

from flask import current_app

STARTER_POLICY_VERSION = 1


def starter_offer_enabled():
    return current_app.config.get("SCHEDULER_ENABLED", True)


def starter_unavailable():
    return {
        "success": False,
        "error_code": "starter_unavailable",
        "message": "Scheduled shuffle setup is temporarily unavailable.",
    }, 409
