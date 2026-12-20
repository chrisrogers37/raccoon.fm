"""Stage a Spotify Developer Dashboard app URL for the signed-in workspace's PKCE flow."""

import logging
import re
import secrets
import time

from flask import request

from raccoon.error_handlers import json_error_response
from raccoon.routes import api_bp, get_db_workspace, json_error, json_success
from raccoon.services.spotify_connect_flow import ATTEMPT_TTL_SECONDS, SpotifyConnectFlow

logger = logging.getLogger(__name__)

# A bare client secret has the same shape as a client ID. Require the URL
# copied from the app's Dashboard page, and keep only its public ID.
_DASHBOARD_APP = re.compile(r"https://developer\.spotify\.com/dashboard/([0-9a-fA-F]{32})(?:/settings)?/?")


@api_bp.route("/workspace/spotify-app", methods=["PUT"])
def save_spotify_app():
    """Stage the dashboard app for PKCE. Only a completed connect claims it."""
    workspace = get_db_workspace()
    if workspace is None:
        return json_error("Please log in first.", 401)
    body = request.get_json(silent=True)
    url = body["dashboard_url"] if isinstance(body, dict) and body.keys() == {"dashboard_url"} else None
    match = _DASHBOARD_APP.fullmatch(url) if isinstance(url, str) else None
    if match is None:
        logger.info("Refused a Spotify Dashboard URL for workspace %s", workspace.id)
        return json_error_response(
            "Copy the app page URL from your browser's address bar in the Spotify Developer Dashboard.",
            400,
            error_code="invalid_dashboard_url",
            retryable=False,
        )
    workspace_id = workspace.id
    flow = SpotifyConnectFlow(workspace_id)
    try:
        with flow.locked():
            flow.write({
                "version": secrets.token_urlsafe(32),
                "candidate": {
                    "client_id": match[1].lower(),
                    "expires_at": time.time() + ATTEMPT_TTL_SECONDS,
                },
            })
    except Exception as error:
        logger.warning("Staging a Spotify app for workspace %s failed (%s)", workspace_id, type(error).__name__)
        return json_error_response("The Spotify app could not be prepared just now.", 503, retryable=True)
    logger.info("Staged a Spotify app for workspace %s", workspace_id)
    return json_success("Spotify app ready to connect.", status="unchecked")
