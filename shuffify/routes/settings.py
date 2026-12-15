"""
Settings API: read and update workspace preferences.
"""

import logging

from flask import (
    request,
    session,
)
from pydantic import ValidationError
from sqlalchemy.exc import NoResultFound
from sqlalchemy.orm import Session

from shuffify.error_handlers import (
    format_validation_error,
)
from shuffify.models.db import db
from shuffify.routes import (
    api_bp,
    get_db_workspace,
    json_error,
    json_success,
    no_store,
    require_auth_and_db,
)
from shuffify.schemas import UserSettingsUpdateRequest
from shuffify.services import (
    ShuffleService,
    UserSettingsError,
    UserSettingsService,
)
from shuffify.services.base import is_commit_failure
from shuffify.services.workspace_control import disconnect_workspace, set_workspace_paused

logger = logging.getLogger(__name__)


@api_bp.route("/account/pause", methods=["POST"])
@no_store
def pause_account():
    workspace = get_db_workspace()
    if workspace is None:
        return json_error("Please log in first.", 401)
    body = request.get_json(silent=True) if request.is_json else {}
    if not isinstance(body, dict) or type(body.get("paused", True)) is not bool:
        return json_error("Use a boolean paused value.", 400)
    try:
        with Session(db.engine) as storage, storage.begin():
            status = set_workspace_paused(storage, workspace.id, body.get("paused", True))
    except NoResultFound:
        return json_error("Please log in first.", 401)
    if status.blocks_spotify:
        return json_error("Connect Spotify before resuming work.", 409)
    return json_success("Workspace controls saved.", **status.to_dict())


@api_bp.route("/account/disconnect", methods=["POST"])
@no_store
def disconnect_account():
    workspace = get_db_workspace()
    if workspace is None:
        return json_error("Please log in first.", 401)
    try:
        with Session(db.engine) as storage, storage.begin():
            status = disconnect_workspace(storage, workspace.id)
    except NoResultFound:
        return json_error("Please log in first.", 401)
    session.pop("spotify_token", None)
    return json_success("Spotify disconnected.", **status.to_dict())


@api_bp.route("/settings", methods=["GET"])
@require_auth_and_db
def get_settings(api=None, workspace=None):
    """Read saved settings and available algorithms."""
    return json_success("Settings loaded.", **_settings_context(workspace))


def _settings_context(workspace, settings=None):
    """The complete settings context returned after both reads and updates."""
    from shuffify.services.owner.settings import web_revision

    algorithms = ShuffleService.list_algorithms()
    row = settings if settings is not None else UserSettingsService.get_or_create(workspace.id)
    return {
        "revision": web_revision(row),
        "settings": row.to_dict(),
        "algorithms": algorithms,
        "algorithm_options": [{"value": "", "label": "No default (choose each time)"}] + [
            {"value": algorithm["class_name"], "label": algorithm["name"]} for algorithm in algorithms
        ],
    }


def _settings_body():
    """Parse and validate a JSON or native form update before Spotify authentication."""
    # Handle both JSON and form-encoded data
    if request.is_json:
        data = request.get_json()
        if not isinstance(data, dict):
            return None, json_error("Request body must be a JSON object.", 400)
        if "expected_revision" in data:
            # The updated browser uses the strict owner contract. Preserve the legacy form and JSON adapters.
            return data, None
    else:
        data = request.form.to_dict()

    # Convert checkbox values from form data
    # HTML forms send "on" for checked, nothing for unchecked
    bool_fields = [
        "notifications_enabled",
        "auto_snapshot_enabled",
        "dashboard_show_recent_activity",
    ]
    truthy_strings = ("true", "on", "1", "yes")
    for field in bool_fields:
        if field in data:
            if request.is_json:
                val = data[field]
                if isinstance(val, str):
                    data[field] = val.lower() in truthy_strings
            else:
                # Form encoding: a field may be submitted multiple
                # times (e.g. a sibling hidden default + a checkbox
                # carrying the user's actual choice). `to_dict()`
                # keeps only one of them, so read every value via
                # `getlist` and let any truthy value win: the
                # checkbox's `value="true"` is always honored when
                # checked, regardless of DOM order.
                vals = request.form.getlist(field)
                data[field] = any(
                    str(v).lower() in truthy_strings for v in vals
                )
        else:
            # Unchecked checkboxes are absent from form data
            if not request.is_json:
                data[field] = False

    # Convert max_snapshots_per_playlist to int
    if "max_snapshots_per_playlist" in data:
        try:
            data["max_snapshots_per_playlist"] = int(
                data["max_snapshots_per_playlist"]
            )
        except (ValueError, TypeError):
            return None, json_error("Invalid value for max snapshots.", 400)

    # Handle empty algorithm as None (no default)
    if data.get("default_algorithm") == "":
        data["default_algorithm"] = None

    try:
        return UserSettingsUpdateRequest(**data), None
    except ValidationError as e:
        return None, json_error(f"Validation error: {format_validation_error(e)}", 400)


@api_bp.route("/settings", methods=["POST"])
@require_auth_and_db(parse_body=_settings_body)
def update_settings(api=None, workspace=None, body=None):
    """Update user settings and return the saved values."""
    # Leave omitted values unchanged, but an explicitly cleared algorithm
    # means "choose each time" and must clear the stored default.
    if isinstance(body, dict):
        from shuffify.services.agent_read import ToolError
        from shuffify.services.owner.settings import web_changes

        try:
            update_kwargs = web_changes(workspace.id, body)
        except ToolError as error:
            if error.code == "invalid_input":
                return json_error("Check your settings and try again.", 400)
            return json_error("Your settings changed. Reload Settings before saving again.", 409)
        if not update_kwargs:
            return json_success("Your settings are already up to date.", **_settings_context(workspace))
    else:
        update_kwargs = {k: v for k, v in body.model_dump().items() if v is not None}
        if "default_algorithm" in body.model_fields_set:
            update_kwargs["default_algorithm"] = body.default_algorithm

    try:
        updated = UserSettingsService.update(
            workspace.id, **update_kwargs
        )
    except UserSettingsError as e:
        if is_commit_failure(e):
            logger.error("Settings write failed: %s", e)
            return json_error("Failed to save settings.", 500)
        return json_error(str(e), 400)

    return json_success("Settings saved successfully.", **_settings_context(workspace, updated))
