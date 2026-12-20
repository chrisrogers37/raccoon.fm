"""Keep each owner history response on one fresh account and Spotify visibility snapshot."""

from raccoon.models.db import db
from raccoon.services import activity_feed, agent_grants
from raccoon.services.agent_read import ToolError


def snapshot(context):
    access = activity_feed.access_snapshot(db.session, context.workspace_id)
    if access is None:
        raise ToolError("scope_denied")
    return access


def checked(context, access, data):
    # Finish delegated reads under the same account/workspace locks as the audit.
    # A concurrent disconnect can leave the CLI or MCP credential itself valid.
    if isinstance(context, agent_grants.GrantContext):
        agent_grants.lock_current_grant(db.session, context)
    if snapshot(context) != access:
        raise ToolError("unavailable", retryable=True)
    return data if isinstance(data, dict) else data.model_dump(mode="json")
