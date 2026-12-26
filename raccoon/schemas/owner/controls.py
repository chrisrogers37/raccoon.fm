"""Read one connection's workspace status and explicitly pause or resume that workspace."""

from typing import Literal

from raccoon.schemas.owner.routines import PublicModel, Ref, Revision


class AccountGet(PublicModel):
    pass


class WorkspacePause(PublicModel):
    paused: bool
    expected_revision: Revision


class ConnectionView(PublicModel):
    audience: Literal["mcp", "cli", "raccoon"]
    kind: Literal["manual", "oauth"]
    grant_ref: str
    write_enabled: bool
    expires_at: str
    first_read_at: str | None
    last_used_at: str | None
    management_url: str | None


class AccountStatus(PublicModel):
    account_state: Literal["active"]
    workspace_ref: Ref
    workspace_state: Literal["active", "paused", "withdrawn", "disconnected"]
    paused: bool
    connected: bool
    reconnect_ready: bool
    spotify_status: Literal["connected", "not_connected", "broken", "cleanup_pending"]
    setup_step: Literal["ready", "app_setup", "reconnect_spotify", "paused", "withdrawal_cleanup"]
    enabled_routines: int
    queued_count: int
    running_count: int
    can_pause: bool
    can_resume: bool
    revision: Revision
    connection: ConnectionView
    web_url: str | None
