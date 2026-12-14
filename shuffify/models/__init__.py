"""
Shuffify Models Package.

Exports the SQLAlchemy database instance and the database models listed in
__all__; import any other model from shuffify.models.db.
Also exports the Playlist dataclass.

Usage:
    from shuffify.models import db, User, WorkshopSession, UpstreamSource
    from shuffify.models import Playlist  # dataclass
"""

from shuffify.models.activity_email import ActivityEmailDelivery, ActivityEmailPreference, ActivityEmailRecipient
from shuffify.models.activity_feed import WorkspaceFeedEvent
from shuffify.models.agent_grant import AgentCredential, AgentGrant, AgentHistory, AgentWorkspaceAccess
from shuffify.models.agent_oauth import AgentOAuthArtifact
from shuffify.models.agent_preview import AgentPreview
from shuffify.models.db import (
    ActivityLog,
    JobExecution,
    LoginHistory,
    PendingRaidTrack,
    PlaylistPair,
    PlaylistPreference,
    PlaylistSnapshot,
    RaidPlaylistLink,
    RoutineActivationReceipt,
    Schedule,
    ScrapedPlaylistCache,
    UpstreamSource,
    User,
    WorkshopSession,
    WorkspaceSettings,
    db,
)
from shuffify.models.playlist import Playlist
from shuffify.models.routine_graph import RoutineGraph, RoutineGraphMember, RoutineGraphNodeRun, RoutineGraphRun
from shuffify.models.routine_slot_fact import RoutineSlotFact
from shuffify.models.workspace_control import WorkspaceControl

__all__ = [
    "db",
    "User",
    "WorkspaceSettings",
    "WorkspaceControl",
    "RoutineSlotFact",
    "RoutineGraph",
    "RoutineGraphMember",
    "RoutineGraphRun",
    "RoutineGraphNodeRun",
    "WorkspaceFeedEvent",
    "ActivityEmailDelivery",
    "ActivityEmailPreference",
    "ActivityEmailRecipient",
    "WorkshopSession",
    "UpstreamSource",
    "Schedule",
    "RoutineActivationReceipt",
    "JobExecution",
    "LoginHistory",
    "PlaylistSnapshot",
    "ActivityLog",
    "PlaylistPair",
    "RaidPlaylistLink",
    "PlaylistPreference",
    "PendingRaidTrack",
    "ScrapedPlaylistCache",
    "Playlist",
    "AgentWorkspaceAccess",
    "AgentGrant",
    "AgentCredential",
    "AgentHistory",
    "AgentOAuthArtifact",
    "AgentPreview",
]
