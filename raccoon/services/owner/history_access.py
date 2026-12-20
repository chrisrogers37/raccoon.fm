"""Keep each owner history response on one fresh account and Spotify visibility snapshot."""

from raccoon.models.db import db
from raccoon.services import activity_feed
from raccoon.services.agent_read import ToolError


def snapshot(context):
    access = activity_feed.access_snapshot(db.session, context.workspace_id)
    if access is None:
        raise ToolError("scope_denied")
    return access


def checked(context, access, data):
    if snapshot(context) != access:
        raise ToolError("unavailable", retryable=True)
    return data.model_dump(mode="json")
