"""Owner Settings controls for Activity email; reads never confirm an address."""

from flask import current_app, jsonify, request, session
from sqlalchemy.exc import SQLAlchemyError

from raccoon.models.activity_email import activity_email_available
from raccoon.models.db import db
from raccoon.routes import api_bp, get_db_workspace, json_error, no_store
from raccoon.services import account_closure
from raccoon.services import activity_email as consent
from raccoon.services.activity_mail_fence import fence_account_mail


@api_bp.route("/activity/email", methods=["GET", "POST"])
@no_store
def activity_email_settings():
    workspace = get_db_workspace()
    if workspace is None:
        return json_error("Please sign in to an active account.", 401)
    available = activity_email_available(current_app.config)
    if request.method == "POST":
        payload = request.get_json(silent=True)
        requested_workspace = payload.get("workspace_id") if isinstance(payload, dict) else None
        if type(requested_workspace) is not int or requested_workspace != workspace.id:
            return json_error("Reload Settings for the current workspace.", 409)
        try:
            epoch = session.get(account_closure.SESSION_EPOCH_KEY)
            fence_account_mail(db.session, workspace.user_id)
            if not account_closure.lock_active_session(db.session, workspace.user_id, epoch):
                raise consent.ConsentError("This account cannot change Activity email settings.", 409)
            now = account_closure.utcnow()
            action = payload.get("action")
            if action == "preference":
                consent.set_preference(db.session, workspace.id, payload.get("type"), payload.get("enabled"), now)
            elif action == "replace":
                if not available:
                    raise consent.ConsentError("Verification email is currently unavailable.", 503)
                consent.request_replacement(db.session, workspace.id, payload.get("address"), now)
            else:
                consent.change_recipient(db.session, workspace.id, action, payload.get("token"), now)
            db.session.commit()
        except consent.ConsentError as error:
            db.session.rollback()
            return json_error(str(error), error.status)
        except SQLAlchemyError as error:
            db.session.rollback()
            current_app.logger.warning("Activity email change failed (%s)", type(error).__name__)
            return json_error("The change could not be confirmed. Reload Settings.", 503)
    return jsonify(consent.settings(db.session, workspace, available))
