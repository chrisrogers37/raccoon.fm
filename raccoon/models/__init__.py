"""
raccoon.fm Models Package.

Exports the SQLAlchemy database instance and the database models listed in
__all__; import any other model from raccoon.models.db.
Also exports the Playlist dataclass.

Usage:
    from raccoon.models import db, User, WorkshopSession, UpstreamSource
    from raccoon.models import Playlist  # dataclass
"""

from raccoon.models.activity_email import ActivityEmailDelivery, ActivityEmailPreference, ActivityEmailRecipient
from raccoon.models.activity_feed import WorkspaceFeedEvent
from raccoon.models.agent_grant import AgentCredential, AgentGrant, AgentHistory, AgentWorkspaceAccess
from raccoon.models.agent_oauth import AgentOAuthArtifact
from raccoon.models.agent_preview import AgentPreview
from raccoon.models.chat_spend import ChatSpend
from raccoon.models.db import (
    ActivityLog,
    JobExecution,
    LoginHistory,
    PendingRaidTrack,
    PlaylistPair,
    PlaylistPreference,
    PlaylistShuffleMethod,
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
from raccoon.models.playlist import Playlist
from raccoon.models.routine_graph import RoutineGraph, RoutineGraphMember, RoutineGraphNodeRun, RoutineGraphRun
from raccoon.models.routine_slot_fact import RoutineSlotFact
from raccoon.models.workspace_control import WorkspaceControl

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
    "PlaylistShuffleMethod",
    "PendingRaidTrack",
    "ScrapedPlaylistCache",
    "Playlist",
    "AgentWorkspaceAccess",
    "AgentGrant",
    "AgentCredential",
    "AgentHistory",
    "AgentOAuthArtifact",
    "AgentPreview",
    "ChatSpend",
]
