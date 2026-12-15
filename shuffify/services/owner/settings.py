"""Workspace preferences and prospective Activity email choices for owner clients.

The public model contains only editable fields. Address enrollment, replacement and
verification stay in the signed-in Settings page. Neither operation calls a provider.
"""

import hmac
from types import SimpleNamespace

from flask import current_app
from sqlalchemy import select

from shuffify.enums import ConnectionStatus
from shuffify.models.activity_email import (
    ActivityEmailPreference,
    ActivityEmailRecipient,
    activity_email_available,
)
from shuffify.models.db import SpotifyConnection, Workspace, WorkspaceSettings, db
from shuffify.schemas.owner.settings import EmailGet, EmailPatch, EmailView, SettingsGet, SettingsPatch, SettingsView
from shuffify.services import activity_email, agent_grants, agent_read, signed_digest
from shuffify.services.activity_mail_fence import fence_account_mail
from shuffify.services.agent_read import ToolError
from shuffify.services.live_review_bindings import fingerprint
from shuffify.services.owner.routines import parse
from shuffify.services.user_settings_service import UserSettingsError, UserSettingsService
from shuffify.services.workspace_control import read_control
from shuffify.shuffle_algorithms.registry import ShuffleRegistry

SETTINGS = "preview_settings"
EMAIL = "preview_activity_email"


def _settings(workspace_id, *, row=None):
    control = read_control(db.session, workspace_id)
    connection = db.session.execute(select(
        SpotifyConnection.id, SpotifyConnection.credential_generation, SpotifyConnection.control_generation,
    ).where(
        SpotifyConnection.workspace_id == workspace_id, SpotifyConnection.status == ConnectionStatus.OK,
    )).one_or_none()
    if control.blocks_spotify or connection is None:
        raise ToolError("unavailable", web_path="/settings")
    if row is None:
        row = db.session.scalar(select(WorkspaceSettings).filter_by(workspace_id=workspace_id)
                                .execution_options(populate_existing=True))

    def saved(key):
        # A GET or a cancelled preview must not insert a settings row. Match the model's defaults.
        return getattr(row, key) if row else WorkspaceSettings.__table__.c[key].default.arg

    algorithms = list(ShuffleRegistry.get_available_algorithms())
    selected = row.default_algorithm if row else None
    params = UserSettingsService.valid_default_shuffle_settings(row)["params"] if row else {}
    values = {
        "default_algorithm_params": params,
        "theme": saved("theme"), "notifications_enabled": saved("notifications_enabled"),
        "default_algorithm": selected if selected in algorithms else None,
        "default_unavailable": selected is not None and selected not in algorithms,
        "algorithm_options": algorithms,
        "auto_snapshot_enabled": saved("auto_snapshot_enabled"),
        "max_snapshots_per_playlist": saved("max_snapshots_per_playlist"),
        "dashboard_show_recent_activity": saved("dashboard_show_recent_activity"),
    }
    revision = fingerprint({
        "workspace": workspace_id, "connection": list(connection), "generation": control.generation,
        "updated": agent_read.utc_text(row.updated_at) if row else None, "values": values,
    })
    return SettingsView(revision=revision, **values).model_dump(exclude_unset=True)


def web_revision(row):
    """Version the same preference row that supplies the browser DTO."""
    return _settings(row.workspace_id, row=row)["revision"]


def web_changes(workspace_id, values):
    """Legacy web writes and owner previews share this workspace lock through the update commit."""
    from shuffify.services.workspace_control import lock_control

    lock_control(db.session, workspace_id)
    return _review(workspace_id, SETTINGS, values)["changes"]


def get_settings(context, args):
    parse(SettingsGet, args)
    return _settings(context.workspace_id)


def _delivery(settings):
    if settings["pending"]:
        return "verification_pending", "verify_in_settings"
    if not settings["available"]:
        return "unavailable", "check_delivery"
    if not settings["recipient"]:
        return "recipient_required", "review_recipient"
    if any(option["enabled"] for option in settings["types"]):
        return "enabled", "none"
    return "off", "none"


def _email(workspace_id):
    workspace = agent_read._workspace(workspace_id)
    recipient = db.session.get(ActivityEmailRecipient, workspace_id, populate_existing=True)
    settings = activity_email.settings(db.session, workspace, activity_email_available(current_app.config))
    delivery, next_action = _delivery(settings)
    versions = db.session.execute(select(
        ActivityEmailPreference.activity_type, ActivityEmailPreference.version,
    ).filter_by(workspace_id=workspace_id)).all()
    # A change of recipient or a toggle off and back on invalidates a pending review.
    # Use an opaque keyed revision, never an address or a public hash of one.
    facts = fingerprint({"settings": settings, "recipient_version": recipient.version if recipient else None,
                         "preferences": dict(versions)})
    revision = hmac.digest(signed_digest.key("raccoon.owner.email.v1"), facts.encode("ascii"), "sha256").hex()
    return EmailView(
        revision=revision, delivery=delivery, available=settings["available"], next_action=next_action,
        manual_routine_failures=settings["manual_routine_failures"],
        scheduled_routine_alerts=settings["scheduled_routine_alerts"],
        types=settings["types"],
        web_url=agent_read.web_url("/settings") if agent_read.public_origin() else None,
    ).model_dump()


def get_activity_email(context, args):
    parse(EmailGet, args)
    return _email(context.workspace_id)


def _review(workspace_id, tool, args):
    if tool == SETTINGS:
        patch = parse(SettingsPatch, args)
        current = _settings(workspace_id)
        if current["revision"] != patch.expected_revision:
            raise ToolError("review_changed")
        values = patch.model_dump(exclude_unset=True, exclude={"expected_revision"})
        if values.keys() & {"default_algorithm", "default_algorithm_params"}:
            # Stored values may include options that only become active on the destination algorithm.
            # Never include the raw object in a review or overwrite it on an algorithm-only change.
            stored = db.session.scalar(select(WorkspaceSettings.default_algorithm_params).filter_by(
                workspace_id=workspace_id,
            ))
            candidate = SimpleNamespace(
                default_algorithm=values.get("default_algorithm", current["default_algorithm"]),
                default_algorithm_params=values.get("default_algorithm_params", stored),
            )
            effective = UserSettingsService.valid_default_shuffle_settings(candidate)["params"]
            if "default_algorithm_params" in values and effective != values["default_algorithm_params"]:
                raise ToolError("invalid_input")
        changed = {
            key: value for key, value in values.items()
            if current[key] != value or (key == "default_algorithm" and current["default_unavailable"])
        }
        if "default_algorithm_params" in values and "default_algorithm_params" not in changed:
            # An explicit replacement also clears retired options that are deliberately absent from the view.
            if (stored or {}) != values["default_algorithm_params"]:
                changed["default_algorithm_params"] = values["default_algorithm_params"]
        public = {"action": "settings.update", "before": {key: current[key] for key in changed},
                  "changes": changed, "default_unavailable": current["default_unavailable"]}
        if changed.keys() & {"default_algorithm", "default_algorithm_params"}:
            public["effective_algorithm_params"] = effective
            public["replaces_saved_options"] = "default_algorithm_params" in changed
        if changed.keys() & {"theme", "notifications_enabled"}:
            public.update(saved_only=sorted(changed.keys() & {"theme", "notifications_enabled"}),
                          changes_activity_email=False)
    elif tool == EMAIL:
        patch = parse(EmailPatch, args)
        current = _email(workspace_id)
        enabled = next(option["enabled"] for option in current["types"] if option["value"] == patch.type)
        changed = {"type": patch.type, "enabled": patch.enabled} if enabled != patch.enabled else {}
        public = {
            "action": "activity_email.update", "before": {"enabled": enabled}, "changes": changed,
            "current_delivery": current["delivery"], "next_action": current["next_action"],
            "web_url": current["web_url"], "future_events_only": True, "cancel_queued": not patch.enabled,
        }
    else:
        raise ToolError("invalid_input")
    if current["revision"] != patch.expected_revision:
        raise ToolError("review_changed")
    return {**public, "revision": current["revision"]}


def prepare(context, tool, args):
    agent_grants.require_write(db.session, context)
    review = _review(context.workspace_id, tool, args)
    if not review["changes"]:
        return None, {**review, "status": "no_changes"}
    return {"tool": tool, "args": args}, review


def apply(context, plan, *, prior_receipt=None):
    """Stage the reviewed change under the owner's locks. The caller persists its receipt and commits."""
    tool = plan["tool"]
    if tool == EMAIL:
        # As on the web, take the mail fence before locking the account and workspace.
        owner = db.session.scalar(select(Workspace.user_id).where(Workspace.id == context.workspace_id))
        if owner is None:
            raise ToolError("not_found")
        fence_account_mail(db.session, owner)
    agent_grants.require_write(db.session, context)
    if prior_receipt is not None:
        existing = prior_receipt()
        if existing is not None:
            return existing
    review = _review(context.workspace_id, tool, plan["args"])
    changes = review["changes"]
    if not changes:
        raise ToolError("review_changed")
    if tool == EMAIL:
        activity_email.set_preference(db.session, context.workspace_id, changes["type"], changes["enabled"],
                                      agent_grants.utcnow())
        db.session.flush()
        updated = _email(context.workspace_id)
    else:
        try:
            UserSettingsService.update(context.workspace_id, commit=False, **changes)
        except UserSettingsError:
            raise ToolError("invalid_input") from None
        updated = _settings(context.workspace_id)
    return {"status": "applied", "action": review["action"], "changes": changes, "revision": updated["revision"],
            **({"delivery": updated["delivery"], "next_action": updated["next_action"]} if tool == EMAIL else {})}
