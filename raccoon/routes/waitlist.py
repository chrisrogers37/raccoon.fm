"""Public waitlist and operator admission endpoints."""

import re
from secrets import compare_digest

from flask import abort, current_app, jsonify, request
from sqlalchemy.exc import SQLAlchemyError

from raccoon.models.db import InvitationEmailOutbox, WaitlistEntry, WaitlistInvitation, db
from raccoon.routes import api_bp, get_db_workspace, json_error, no_store
from raccoon.services import invitations, waitlist, waitlist_telegram
from raccoon.services.blocking_incidents import BlockingIncident, report_blocking_incident

MAX_WAITLIST_BODY = 1024
INVITATION_COOKIE = "shuffify_invitation"
INVITATION_COOKIE_PATH = "/login"
INVITATION_COOKIE_AGE = 600


def invitation_cookie_options():
    return {
        "path": INVITATION_COOKIE_PATH,
        "httponly": True,
        "secure": current_app.config["SESSION_COOKIE_SECURE"],
        "samesite": "Strict",
    }


def public_json():
    """Require JSON and refuse cross-origin browser requests."""
    public_origin = current_app.config.get("PUBLIC_ORIGIN") or request.host_url
    origin = request.headers.get("Origin")
    if request.headers.get("Sec-Fetch-Site") == "cross-site" or (
        origin is not None and origin != public_origin.rstrip("/")
    ):
        abort(403)
    if request.mimetype != "application/json":
        abort(415)
    if request.content_length is not None and request.content_length > MAX_WAITLIST_BODY:
        abort(413)
    # For chunked input, a capped read can end on a complete JSON object.
    # Read one extra byte to distinguish that prefix from a whole body.
    request.max_content_length = MAX_WAITLIST_BODY + 1
    data = request.get_data(cache=False)
    if len(data) > MAX_WAITLIST_BODY:
        abort(413)
    try:
        body = current_app.json.loads(data)
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _unavailable(message):
    """Report a storage failure and answer 503."""
    db.session.rollback()
    current_app.logger.warning(message)
    report_blocking_incident(BlockingIncident.WAITLIST_UNAVAILABLE)
    abort(503)


@api_bp.get("/waitlist")
def waitlist_status():
    return jsonify(open=True)


@api_bp.post("/waitlist")
def join_waitlist():
    email = waitlist.normalize_email(public_json().get("email"))
    if email is None:
        return jsonify(accepted=False), 400
    with current_app.extensions["waitlist_global_limit"]:
        try:
            entry_id = waitlist.join(email)
        except SQLAlchemyError:
            _unavailable("Waitlist insert failed")
    if entry_id is not None:
        waitlist_telegram.notify(current_app.config, entry_id, email)
    return jsonify(accepted=True), 202


@api_bp.post("/waitlist/claim")
@no_store
def claim_waitlist_invitation():
    token = public_json().get("token")
    try:
        valid = invitations.probe(token)
    except SQLAlchemyError:
        _unavailable("Invitation lookup failed")
    response = jsonify(accepted=valid)
    if valid:
        response.set_cookie(INVITATION_COOKIE, token, max_age=INVITATION_COOKIE_AGE, **invitation_cookie_options())
    else:
        response.delete_cookie(INVITATION_COOKIE, **invitation_cookie_options())
        response.status_code = 400
    return response


def _require_operator():
    workspace = get_db_workspace()
    if workspace is None:
        abort(401)
    if workspace.user.google_sub not in current_app.config["WAITLIST_OPERATOR_SUBJECTS"]:
        abort(403)


@api_bp.get("/ops/waitlist")
@no_store
def operator_waitlist():
    _require_operator()
    detailed = request.args.get("version") == "2"
    before = request.args.get("before", type=int)
    query = (
        db.select(
            WaitlistEntry,
            WaitlistInvitation,
            InvitationEmailOutbox.status,
            waitlist.signed_up(WaitlistEntry.email),
        )
        .outerjoin(
            WaitlistInvitation,
            (WaitlistInvitation.entry_id == WaitlistEntry.id) & WaitlistInvitation.revoked_at.is_(None),
        )
        .outerjoin(InvitationEmailOutbox, InvitationEmailOutbox.invitation_id == WaitlistInvitation.id)
        .order_by(WaitlistEntry.id.desc())
    )
    if before is not None:
        query = query.where(WaitlistEntry.id < before)
    try:
        rows = db.session.execute(query.limit(51)).all()
    except SQLAlchemyError:
        _unavailable("Operator waitlist read failed")

    entries = []
    now = invitations.now_utc()
    for entry, invitation, delivery, signed_up in rows[:50]:
        if signed_up or (invitation is not None and invitation.consumed_at is not None):
            state = "signed_up" if detailed else "redeemed"
        elif invitation is None:
            state = "waiting"
        elif detailed:
            state = "emailed" if delivery == "sent" else "admitted"
        else:
            state = invitations.invitation_state(invitation, now)
        row = {"id": entry.id, "email": entry.email, "state": state, "delivery": delivery}
        if detailed:
            joined_at = entry.joined_at if entry.created_by_operator else entry.created_at
            row.update(
                joined_at=joined_at.isoformat() if joined_at is not None else None,
                expired=invitation is not None and invitation.expires_at <= now and state != "signed_up",
            )
        entries.append(row)
    response = {
        "success": True,
        "enabled": bool(current_app.config["PUBLIC_ORIGIN"]),
        "next_before": entries[-1]["id"] if len(rows) > 50 else None,
        "entries": entries,
    }
    if detailed:
        response["version"] = 2
    return jsonify(response)


def _operator_issue(issue, *, resend=False, detailed=True):
    if not current_app.config["PUBLIC_ORIGIN"]:
        return json_error("The public site URL is required to send invitation links.", 409)
    try:
        invitation_id = issue()
    except invitations.AlreadySignedUp as exc:
        if detailed:
            return jsonify(success=True, outcome="signed_up")
        return json_error(str(exc), 409)
    except invitations.InvitationRefused as exc:
        return json_error(str(exc), 409)
    except SQLAlchemyError:
        _unavailable("Operator invitation write failed")
    if not detailed:
        # Previous operator tabs treat every HTTP success as a queued message.
        return jsonify(success=True)
    if invitation_id is None:
        outcome = "admitted_before"
    else:
        outcome = "resent" if resend else "admitted"
    return jsonify(success=True, outcome=outcome)


@api_bp.post("/ops/waitlist/admit")
@no_store
def operator_admit_address():
    _require_operator()
    email = waitlist.normalize_email(public_json().get("email"))
    if email is None:
        return json_error("Enter a valid email address.", 400)
    return _operator_issue(lambda: invitations.issue_address(email))


@api_bp.post("/ops/waitlist/<int:entry_id>/<action>")
@no_store
def operator_invitation(entry_id, action):
    _require_operator()
    if action not in ("admit", "resend"):
        abort(404)
    resend = action == "resend"
    detailed = request.args.get("version") == "2"
    return _operator_issue(
        lambda: invitations.issue(entry_id, resend=resend, idempotent=detailed),
        resend=resend,
        detailed=detailed,
    )


@api_bp.post("/ops/telegram/waitlist")
@no_store
def telegram_waitlist_callback():
    config = current_app.config
    secret = config.get("WAITLIST_TELEGRAM_WEBHOOK_SECRET")
    owner = config.get("WAITLIST_TELEGRAM_OPERATOR_ID")
    if not secret or not owner or not config.get("WAITLIST_TELEGRAM_BOT_TOKEN"):
        abort(404)
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not compare_digest(supplied.encode(), secret.encode()):
        abort(403)
    request.max_content_length = 16384
    update = request.get_json()
    callback = update.get("callback_query") if isinstance(update, dict) else None
    if not isinstance(callback, dict):
        return jsonify(ok=True)
    sender = callback.get("from")
    message = callback.get("message")
    chat = message.get("chat") if isinstance(message, dict) else None
    if (
        not isinstance(sender, dict)
        or str(sender.get("id")) != owner
        or not isinstance(chat, dict)
        or chat.get("type") != "private"
        or str(chat.get("id")) != owner
    ):
        abort(403)
    data = callback.get("data")
    match = re.fullmatch(r"raccoon-admit:([1-9][0-9]{0,9})", data) if isinstance(data, str) else None
    callback_id = callback.get("id")
    if not match or not isinstance(callback_id, str) or not callback_id:
        return jsonify(ok=True)
    message_id = message.get("message_id")
    if type(message_id) is not int or message_id <= 0:
        return jsonify(ok=True)
    status = None
    try:
        invitation = invitations.issue(int(match.group(1)), idempotent=True)
        result = "Invitation queued." if invitation is not None else "Already admitted."
        status = "Admitted"
    except invitations.AlreadySignedUp:
        result = "Already signed up."
        status = "Signed up"
    except invitations.InvitationRefused as exc:
        result = str(exc)
    waitlist_telegram.answer(config, callback_id, result)
    if status:
        waitlist_telegram.show_admission(config, message_id, status)
    return jsonify(ok=True)
