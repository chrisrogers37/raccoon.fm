"""
raccoon.fm Services Package

This package provides a clean service layer with separation of concerns.
All services can be imported directly from this package.

Usage:
    from raccoon.services import AuthService, PlaylistService, ShuffleService, StateService

    # Or import specific exceptions
    from raccoon.services import AuthenticationError, PlaylistError, ShuffleError, StateError

Example:
    from raccoon.services import AuthService, PlaylistService
    from raccoon.spotify.credentials import credentials_for

    # A Spotify client for the workspace's connection
    connection = workspace.spotify_connection
    client = AuthService.get_authenticated_api(
        credentials_for(connection), session.get("spotify_token"), connection=connection
    )

    # Get playlists
    playlist_service = PlaylistService(client)
    playlists = playlist_service.get_user_playlists()
"""

# Activity Log Service
from raccoon.services.activity_log_service import (
    ActivityLogError,
    ActivityLogService,
)
from raccoon.services.auth_service import (
    AuthenticationError,
    AuthService,
    SpotifyAppBroken,
    SpotifyNotConnected,
    TokenValidationError,
)

# Dashboard Service
from raccoon.services.dashboard_service import (
    DashboardError,
    DashboardService,
)

# Job execution errors
from raccoon.services.executors import JobExecutionError

# Login History Service
from raccoon.services.login_history_service import (
    LoginHistoryError,
    LoginHistoryNotFoundError,
    LoginHistoryService,
)

# Pending Raid Service
from raccoon.services.pending_raid_service import (
    PendingRaidService,
)

# Playlist Pair Service
from raccoon.services.playlist_pair_service import (
    PlaylistPairError,
    PlaylistPairExistsError,
    PlaylistPairNotFoundError,
    PlaylistPairService,
)

# Playlist Preference Service
from raccoon.services.playlist_preference_service import (
    PlaylistPreferenceError,
    PlaylistPreferenceNotFoundError,
    PlaylistPreferenceService,
)

# Playlist Service
from raccoon.services.playlist_service import (
    PlaylistAccessError,
    PlaylistError,
    PlaylistNotFoundError,
    PlaylistService,
    PlaylistUpdateError,
)

# Playlist Snapshot Service
from raccoon.services.playlist_snapshot_service import (
    PlaylistSnapshotError,
    PlaylistSnapshotNotFoundError,
    PlaylistSnapshotService,
)

# Raid Sync Service
from raccoon.services.raid_sync_service import (
    RaidSyncError,
    RaidSyncService,
)

# Routine activation service
from raccoon.services.routine_activation_service import RoutineActivationService

# Scheduler Service
from raccoon.services.scheduler_service import (
    ScheduleError,
    ScheduleNotFoundError,
    SchedulerService,
)

# Shuffle Service
from raccoon.services.shuffle_service import (
    InvalidAlgorithmError,
    ParameterValidationError,
    ShuffleError,
    ShuffleExecutionError,
    ShuffleService,
)

# State Service
from raccoon.services.state_service import (
    PLAYLIST_STATES_KEY,
    AlreadyAtOriginalError,
    NoHistoryError,
    PlaylistState,
    StateError,
    StateService,
)

# Token Service
from raccoon.services.token_service import (
    TokenEncryptionError,
    TokenService,
)

# Upstream Source Service
from raccoon.services.upstream_source_service import (
    UpstreamSourceError,
    UpstreamSourceLimitError,
    UpstreamSourceNotFoundError,
    UpstreamSourceService,
)

# User Service
from raccoon.services.user_service import (
    SignInResult,
    UserNotFoundError,
    UserService,
    UserServiceError,
)

# User Settings Service
from raccoon.services.user_settings_service import (
    UserSettingsError,
    UserSettingsService,
)

# Workshop Session Service
from raccoon.services.workshop_session_service import (
    WorkshopSessionError,
    WorkshopSessionLimitError,
    WorkshopSessionNotFoundError,
    WorkshopSessionService,
)

__all__ = [
    # Services
    "AuthService",
    "PlaylistService",
    "ShuffleService",
    "StateService",
    # Auth Exceptions
    "AuthenticationError",
    "SpotifyAppBroken",
    "SpotifyNotConnected",
    "TokenValidationError",
    # Playlist Exceptions
    "PlaylistError",
    "PlaylistNotFoundError",
    "PlaylistUpdateError",
    "PlaylistAccessError",
    # Shuffle Exceptions
    "ShuffleError",
    "InvalidAlgorithmError",
    "ParameterValidationError",
    "ShuffleExecutionError",
    # State Exceptions
    "StateError",
    "NoHistoryError",
    "AlreadyAtOriginalError",
    # State Types
    "PlaylistState",
    "PLAYLIST_STATES_KEY",
    # User Service
    "UserService",
    "UserServiceError",
    "UserNotFoundError",
    "SignInResult",
    # Workshop Session Service
    "WorkshopSessionService",
    "WorkshopSessionError",
    "WorkshopSessionNotFoundError",
    "WorkshopSessionLimitError",
    # Upstream Source Service
    "UpstreamSourceService",
    "UpstreamSourceError",
    "UpstreamSourceNotFoundError",
    "UpstreamSourceLimitError",
    # Token Service
    "TokenService",
    "TokenEncryptionError",
    # Scheduler Service
    "SchedulerService",
    "RoutineActivationService",
    "ScheduleError",
    "ScheduleNotFoundError",
    # Job execution errors
    "JobExecutionError",
    # Login History Service
    "LoginHistoryService",
    "LoginHistoryError",
    "LoginHistoryNotFoundError",
    # User Settings Service
    "UserSettingsService",
    "UserSettingsError",
    # Playlist Snapshot Service
    "PlaylistSnapshotService",
    "PlaylistSnapshotError",
    "PlaylistSnapshotNotFoundError",
    # Activity Log Service
    "ActivityLogService",
    "ActivityLogError",
    # Dashboard Service
    "DashboardService",
    "DashboardError",
    # Playlist Pair Service
    "PlaylistPairService",
    "PlaylistPairError",
    "PlaylistPairNotFoundError",
    "PlaylistPairExistsError",
    # Raid Sync Service
    "RaidSyncService",
    "RaidSyncError",
    # Playlist Preference Service
    "PlaylistPreferenceService",
    "PlaylistPreferenceError",
    "PlaylistPreferenceNotFoundError",
    # Pending Raid Service
    "PendingRaidService",
]
