"""
SQLAlchemy database models for raccoon.fm.

Supports PostgreSQL (production) and SQLite (development/testing).
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List
from uuid import uuid4

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event, types
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Engine
from sqlalchemy.ext.hybrid import hybrid_property

from raccoon.enums import (
    ConnectionStatus,
    IntervalValue,
    LockTier,
    PendingRaidStatus,
    ScheduleType,
    SnapshotType,
)
from raccoon.models.journal_storage import journal_json

logger = logging.getLogger(__name__)

# The SQLAlchemy instance. Initialized with the Flask app in create_app().
db = SQLAlchemy()


@event.listens_for(Engine, "handle_error")
def _keep_values_out_of_error_text(context):
    """Reduce a PostgreSQL error to the server's main message if the rest can quote a value.

    The detail names the key of a duplicate row or the whole rejected row, and
    the excerpt of a statement shows the values psycopg2 has written into it.
    ``hide_parameters`` covers only what SQLAlchemy adds. Log lines, stacks and
    reports all take their text from this error.
    """
    error = context.original_exception
    server = getattr(error, "diag", None)
    if server is None or (server.message_detail is None and server.statement_position is None):
        return
    error.args = (server.message_primary,)
    name = f"{type(error).__module__}.{type(error).__name__}"
    context.sqlalchemy_exception.args = (f"({name}) {server.message_primary}",)


class UTCDateTime(types.TypeDecorator):
    """A timestamp column that is always an aware instant in UTC.

    Every timestamp in this schema is an instant in UTC, and every default is
    ``datetime.now(timezone.utc)``. A plain ``DateTime`` column does not keep
    that true across a round trip: it accepts an aware value and hands back a
    naive one, so what comes out cannot be compared against an aware
    ``datetime.now(timezone.utc)`` without being re-tagged at the call site --
    a step every call site has to remember.

    ``DateTime(timezone=True)`` alone is not enough either. PostgreSQL honours
    it and stores ``timestamptz``, but SQLite has no timezone-aware type and
    drops the offset regardless, so the naive/aware split would simply move to
    a dev-versus-prod split -- comparisons behaving one way against SQLite and
    another against PostgreSQL, which is the harder bug to see.

    Normalizing in both directions is what makes the two backends agree:
    values are converted to UTC on the way in, and re-tagged as UTC on the way
    out when the driver returns them naive. A naive value on the way in is
    interpreted as UTC, which is what it always was.

    Use this for every timestamp column rather than ``db.DateTime``, so the
    guarantee holds for columns added later.
    """

    impl = types.DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class BlockingIncidentAlert(db.Model):
    """Durable operator email intent with a fixed incident code."""

    __tablename__ = "blocking_incident_alerts"
    __table_args__ = (
        db.Index("ix_blocking_incident_alert_group", "incident_code", "created_at"),
        db.Index("ix_blocking_incident_alert_pending", "state", "id"),
        db.CheckConstraint("state IN ('pending', 'unknown', 'sent')", name="ck_blocking_incident_alert_state"),
        {"sqlite_autoincrement": True},
    )

    id = db.Column(db.Integer, primary_key=True)
    incident_code = db.Column(db.String(40), nullable=False)
    created_at = db.Column(UTCDateTime, nullable=False)
    state = db.Column(db.String(10), nullable=False)


class User(db.Model):
    """
    A person: the one who signs in.

    Holds the person's own profile and login tracking. The person's
    workspaces own the product data, and each workspace's Spotify
    connection holds the Spotify account.
    """

    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    display_name = db.Column(db.String(255), nullable=True)
    email = db.Column(db.String(255), nullable=True)
    profile_image_url = db.Column(db.String(1024), nullable=True)

    # Login tracking
    last_login_at = db.Column(UTCDateTime, nullable=True)
    login_count = db.Column(db.Integer, nullable=False, default=0)

    # Account status
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    # Google's stable subject identifier: the person's identity. Sign-in finds
    # the person by it, never by the email address.
    google_sub = db.Column(db.String(255), nullable=False)
    # Whether the current Google sign-in attests ownership of this mailbox.
    activity_email_claim_current = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    # Whether Google has verified `email`.
    email_verified = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )

    created_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    updated_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    __table_args__ = (db.UniqueConstraint("google_sub", name="uq_users_google_sub"),)

    # Relationships
    workspaces = db.relationship(
        "Workspace",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    login_history = db.relationship(
        "LoginHistory",
        back_populates="user",
        cascade="all, delete-orphan",
        order_by="LoginHistory.logged_in_at.desc()",
    )

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the User to a dictionary."""
        return {
            "id": self.id,
            "display_name": self.display_name,
            "email": self.email,
            "profile_image_url": self.profile_image_url,
            "last_login_at": (
                self.last_login_at.isoformat() if self.last_login_at else None
            ),
            "login_count": self.login_count,
            "is_active": self.is_active,
            "created_at": (self.created_at.isoformat() if self.created_at else None),
            "updated_at": (self.updated_at.isoformat() if self.updated_at else None),
        }

    def __repr__(self) -> str:
        return f"<User {self.id} ({self.display_name})>"


# The snapshot limit a new settings row starts with.
DEFAULT_SNAPSHOTS_LIMIT = 10


class WorkspaceSettings(db.Model):
    """
    A workspace's preferences and configuration.

    One-to-one with Workspace. Created with the workspace at its first
    sign-in.
    """

    __tablename__ = "workspace_settings"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "workspaces.id",
            ondelete="CASCADE",
            name="fk_workspace_settings_workspace_id",
        ),
        unique=True,
        nullable=False,
        index=True,
    )

    # Shuffle defaults
    default_algorithm = db.Column(db.String(64), nullable=True)
    default_algorithm_params = db.Column(db.JSON, nullable=True)

    # UI preferences
    theme = db.Column(db.String(10), nullable=False, default="system")

    # Feature toggles
    notifications_enabled = db.Column(db.Boolean, nullable=False, default=False)
    auto_snapshot_enabled = db.Column(db.Boolean, nullable=False, default=True)
    max_snapshots_per_playlist = db.Column(db.Integer, nullable=False, default=DEFAULT_SNAPSHOTS_LIMIT)

    # Unused. The Settings answer still carries it, because a page loaded before an update may require it.
    dashboard_show_recent_activity = db.Column(db.Boolean, nullable=False, default=True)

    # Extensible JSON field for future preferences
    extra = db.Column(db.JSON, nullable=True)

    # Timestamps
    created_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    updated_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    # Relationships
    workspace = db.relationship("Workspace", back_populates="settings")

    # Valid theme choices (used by service layer for validation)
    VALID_THEMES = {"light", "dark", "system"}

    __table_args__ = (
        db.CheckConstraint(
            "theme IN ('light', 'dark', 'system')",
            name="ck_workspace_settings_theme",
        ),
        db.CheckConstraint(
            "max_snapshots_per_playlist >= 1 AND max_snapshots_per_playlist <= 50",
            name="ck_workspace_settings_max_snapshots",
        ),
    )

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the WorkspaceSettings to a dictionary."""
        return {
            "id": self.id,
            "default_algorithm": self.default_algorithm,
            "default_algorithm_params": (self.default_algorithm_params or {}),
            "theme": self.theme,
            "notifications_enabled": self.notifications_enabled,
            "auto_snapshot_enabled": (self.auto_snapshot_enabled),
            "max_snapshots_per_playlist": (self.max_snapshots_per_playlist),
            "dashboard_show_recent_activity": (self.dashboard_show_recent_activity),
            "extra": self.extra or {},
            "created_at": (self.created_at.isoformat() if self.created_at else None),
            "updated_at": (self.updated_at.isoformat() if self.updated_at else None),
        }

    def __repr__(self) -> str:
        return f"<WorkspaceSettings workspace_id={self.workspace_id} theme={self.theme}>"


class Workspace(db.Model):
    """
    A person's workspace: it owns the product data and holds at most one
    Spotify connection.

    A person may have many workspaces.
    """

    __tablename__ = "workspaces"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE", name="fk_workspaces_user_id"),
        nullable=False,
        index=True,
    )
    name = db.Column(db.String(255), nullable=False, default="My workspace")
    created_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    updated_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    # Relationships
    user = db.relationship("User", back_populates="workspaces")
    spotify_connection = db.relationship(
        "SpotifyConnection",
        back_populates="workspace",
        uselist=False,
        cascade="all, delete-orphan",
    )
    settings = db.relationship(
        "WorkspaceSettings",
        back_populates="workspace",
        uselist=False,
        cascade="all, delete-orphan",
    )
    workshop_sessions = db.relationship(
        "WorkshopSession",
        back_populates="workspace",
        cascade="all, delete-orphan",
    )
    upstream_sources = db.relationship(
        "UpstreamSource",
        back_populates="workspace",
        cascade="all, delete-orphan",
    )
    playlist_pairs = db.relationship(
        "PlaylistPair",
        back_populates="workspace",
        cascade="all, delete-orphan",
    )
    raid_playlist_links = db.relationship(
        "RaidPlaylistLink",
        back_populates="workspace",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        return f"<Workspace {self.id}: user_id={self.user_id} name={self.name}>"


class SpotifyConnection(db.Model):
    """
    A workspace's Spotify app and the Spotify account connected through it.

    One per workspace. `client_id` identifies the Spotify app the workspace
    verified, and no two workspaces share one. A legacy account binding can
    remain without a client ID until the person verifies their app. `status` is
    'broken' exactly when `broken_reason` is set. `credential_generation`
    increases whenever the credentials are replaced, so a failure from a
    client built under an older generation can be told from a current one.
    """

    __tablename__ = "spotify_connections"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "workspaces.id",
            ondelete="CASCADE",
            name="fk_spotify_connections_workspace_id",
        ),
        nullable=False,
    )
    client_id = db.Column(db.String(255), nullable=True)

    # The connected Spotify account.
    spotify_id = db.Column(db.String(255), nullable=True)
    spotify_display_name = db.Column(db.String(255), nullable=True)
    country = db.Column(db.String(10), nullable=True)
    spotify_product = db.Column(db.String(50), nullable=True)
    spotify_uri = db.Column(db.String(255), nullable=True)
    # Opaque namespace for Redis responses obtained under this consent.
    cache_scope = db.Column(db.String(32))
    # The Spotify refresh token's only home, for the web and the worker alike.
    # Encrypted with Fernet under TOKEN_ENCRYPTION_KEY (TokenService).
    # Set when the account connects, including through a replacement app;
    # every refresh reads it under a row lock, and stores a new one when
    # Spotify sends one (CredentialRefresher).
    encrypted_refresh_token = db.Column(db.Text, nullable=True)

    status = db.Column(
        db.String(20),
        nullable=False,
        default=ConnectionStatus.UNCHECKED,
    )
    broken_reason = db.Column(db.String(32), nullable=True)
    # When `status` last took its current value; the writer of a status
    # sets it.
    status_changed_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    grant_probe_at = db.Column(
        UTCDateTime, nullable=True, default=lambda: datetime.now(timezone.utc) + timedelta(hours=12),
    )
    control_generation = db.Column(db.Integer, nullable=False, default=0, server_default=db.text("0"))
    credential_generation = db.Column(
        db.Integer, nullable=False, default=0, server_default=db.text("0")
    )

    created_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    updated_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    __table_args__ = (
        db.Index(
            "ix_spotify_connections_grant_probe_at", "grant_probe_at", "id",
            postgresql_where=db.text("client_id IS NOT NULL AND encrypted_refresh_token IS NOT NULL"),
            sqlite_where=db.text("client_id IS NOT NULL AND encrypted_refresh_token IS NOT NULL"),
        ),
        db.UniqueConstraint("workspace_id", name="uq_spotify_connections_workspace_id"),
        db.UniqueConstraint("spotify_id", name="uq_spotify_connections_spotify_id"),
        db.UniqueConstraint("client_id", name="uq_spotify_connections_client_id"),
        db.CheckConstraint(
            "status IN ('unchecked', 'ok', 'broken')",
            name="ck_spotify_connections_status",
        ),
        db.CheckConstraint(
            "broken_reason IN ('app_rejected', 'access_revoked', 'user_not_allowed')",
            name="ck_spotify_connections_broken_reason",
        ),
        db.CheckConstraint(
            "(status = 'broken') = (broken_reason IS NOT NULL)",
            name="ck_spotify_connections_broken_has_reason",
        ),
        db.CheckConstraint(
            "client_id IS NULL OR (status IN ('ok', 'broken') "
            "AND spotify_id IS NOT NULL AND spotify_id <> '' "
            "AND encrypted_refresh_token IS NOT NULL AND encrypted_refresh_token <> '')",
            name="ck_spotify_connections_app_has_grant",
        ),
    )

    # Relationships
    workspace = db.relationship("Workspace", back_populates="spotify_connection")

    def __repr__(self) -> str:
        return (
            f"<SpotifyConnection {self.id}: "
            f"workspace_id={self.workspace_id} status={self.status}>"
        )


class WorkshopSession(db.Model):
    """
    Saved workshop state for a specific playlist.

    Stores the track URI ordering so users can save their workshop
    arrangement and resume later, even after the Flask session expires.
    """

    __tablename__ = "workshop_sessions"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "workspaces.id",
            ondelete="CASCADE",
            name="fk_workshop_sessions_workspace_id",
        ),
        nullable=False,
        index=True,
    )
    playlist_id = db.Column(db.String(255), nullable=False, index=True)
    session_name = db.Column(db.String(255), nullable=False)
    track_uris_json = db.Column(db.Text, nullable=False)
    occurrence_map = db.Column(db.JSON(none_as_null=True), nullable=True)
    draft_write_id = db.Column(db.String(36), nullable=True)
    revision = db.Column(db.String(36), default=lambda: str(uuid4()), nullable=True)
    created_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    updated_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    # Relationships
    workspace = db.relationship("Workspace", back_populates="workshop_sessions")

    # Composite index for efficient lookup
    __table_args__ = (db.Index("ix_workshop_workspace_playlist", "workspace_id", "playlist_id"),)

    @property
    def track_uris(self) -> List[str]:
        """Deserialize the stored JSON into a list of URI strings."""
        if not self.track_uris_json:
            return []
        try:
            return json.loads(self.track_uris_json)
        except (json.JSONDecodeError, TypeError):
            logger.warning(
                f"Failed to decode track_uris_json for WorkshopSession {self.id}"
            )
            return []

    @track_uris.setter
    def track_uris(self, uris: List[str]) -> None:
        """Serialize a list of URI strings to JSON for storage."""
        self.track_uris_json = json.dumps(uris)

    @property
    def version(self) -> str:
        """Use the stored write revision or the last update of a pre-migration row."""
        return self.revision or f"legacy:{self.updated_at.isoformat()}"

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the WorkshopSession to a dictionary."""
        return {
            "id": self.id,
            "playlist_id": self.playlist_id,
            "session_name": self.session_name,
            "revision": self.version,
            **({"draft_write_id": self.draft_write_id} if self.draft_write_id else {}),
            **({"occurrence_map": self.occurrence_map} if self.occurrence_map is not None else {}),
            "track_uris": self.track_uris,
            "track_count": len(self.track_uris),
            "created_at": (self.created_at.isoformat() if self.created_at else None),
            "updated_at": (self.updated_at.isoformat() if self.updated_at else None),
        }

    def __repr__(self) -> str:
        return (
            f"<WorkshopSession {self.id}: '{self.session_name}' "
            f"for playlist {self.playlist_id}>"
        )


class WorkshopDraftWrite(db.Model):
    """Compact idempotency receipt that outlives the saved draft it changed."""

    __tablename__ = "workshop_draft_writes"

    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey("workspaces.id", ondelete="CASCADE", name="fk_workshop_draft_writes_workspace_id"),
        primary_key=True,
    )
    write_id = db.Column(db.String(36), primary_key=True)
    playlist_id = db.Column(db.String(255), nullable=False)
    request_hash = db.Column(db.String(64), nullable=False)


class UpstreamSource(db.Model):
    """
    Persistent record of an external playlist source configuration.

    Links a source playlist to a target playlist for a specific workspace.
    """

    __tablename__ = "upstream_sources"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "workspaces.id",
            ondelete="CASCADE",
            name="fk_upstream_sources_workspace_id",
        ),
        nullable=False,
        index=True,
    )
    target_playlist_id = db.Column(db.String(255), nullable=False, index=True)
    source_playlist_id = db.Column(db.String(255), nullable=True)
    source_url = db.Column(db.String(1024), nullable=True)
    source_type = db.Column(db.String(20), nullable=False, default="external")
    source_name = db.Column(db.String(255), nullable=True)
    created_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    last_track_count = db.Column(db.Integer, nullable=True)
    search_query = db.Column(db.String(500), nullable=True)
    last_resolved_at = db.Column(UTCDateTime, nullable=True)
    last_resolve_pathway = db.Column(db.String(30), nullable=True)
    last_resolve_status = db.Column(
        db.String(20), nullable=True
    )  # "success", "partial", "failed"
    raid_count = db.Column(
        db.Integer, nullable=False, default=5, server_default=db.text("5")
    )

    # Relationships
    workspace = db.relationship("Workspace", back_populates="upstream_sources")

    __table_args__ = (
        db.Index(
            "ix_upstream_workspace_target",
            "workspace_id",
            "target_playlist_id",
        ),
        db.CheckConstraint(
            "source_type IN ('own', 'external', 'search_query')",
            name="ck_upstream_source_type",
        ),
        db.CheckConstraint(
            "raid_count >= 1 AND raid_count <= 100",
            name="ck_upstream_raid_count_range",
        ),
    )

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the UpstreamSource to a dictionary."""
        return {
            "id": self.id,
            "target_playlist_id": self.target_playlist_id,
            "source_playlist_id": self.source_playlist_id,
            "source_url": self.source_url,
            "source_type": self.source_type,
            "source_name": self.source_name,
            "search_query": self.search_query,
            "last_resolved_at": (
                self.last_resolved_at.isoformat() if self.last_resolved_at else None
            ),
            "last_resolve_pathway": self.last_resolve_pathway,
            "last_resolve_status": self.last_resolve_status,
            "last_track_count": self.last_track_count,
            "raid_count": self.raid_count,
            "created_at": (self.created_at.isoformat() if self.created_at else None),
        }

    def __repr__(self) -> str:
        return (
            f"<UpstreamSource {self.id}: {self.source_type} "
            f"'{self.source_playlist_id}' -> "
            f"'{self.target_playlist_id}'>"
        )


class Schedule(db.Model):
    """
    A configured scheduled operation for a workspace.

    Each schedule defines a recurring job that runs automatically:
    - raid: Pull new tracks from upstream sources into a target
    - shuffle: Run a shuffle algorithm on a target playlist
    - raid_and_shuffle: Pull new tracks then shuffle
    """

    __tablename__ = "schedules"

    id = db.Column(db.Integer, primary_key=True)
    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "workspaces.id",
            ondelete="CASCADE",
            name="fk_schedules_workspace_id",
        ),
        nullable=False,
        index=True,
    )
    job_type = db.Column(db.String(20), nullable=False)
    target_playlist_id = db.Column(db.String(255), nullable=False, index=True)
    target_playlist_name = db.Column(db.String(255), nullable=True)
    source_playlist_ids = db.Column(db.JSON, nullable=True, default=list)
    algorithm_name = db.Column(db.String(64), nullable=True)
    algorithm_params = db.Column(db.JSON, nullable=True, default=dict)
    schedule_type = db.Column(
        db.String(10),
        nullable=False,
        default=ScheduleType.INTERVAL,
    )
    schedule_value = db.Column(
        db.String(100),
        nullable=False,
        default=IntervalValue.DAILY,
    )
    advanced_cron = db.Column(db.Boolean, nullable=True)
    is_enabled = db.Column(db.Boolean, nullable=False, default=True)
    # A precise eligibility floor, independent of execution bookkeeping.
    definition_changed_at = db.Column(UTCDateTime, nullable=True)
    last_run_at = db.Column(UTCDateTime, nullable=True)
    last_status = db.Column(db.String(20), nullable=True)
    last_error = db.Column(db.Text, nullable=True)
    created_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    # Initial catch-up eligibility never moves with execution bookkeeping.
    recovery_start_at = db.Column(
        UTCDateTime,
        nullable=True,
        default=lambda context: context.get_current_parameters().get("created_at") or datetime.now(timezone.utc),
    )
    updated_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
    timezone = db.Column(db.String(128), nullable=True)
    # Opt-in calendar semantics. Existing routines keep their current policy.
    starter_policy_version = db.Column(db.Integer, nullable=True)
    starter_first_due_at = db.Column(UTCDateTime, nullable=True)

    # Relationships
    workspace = db.relationship(
        "Workspace",
        backref=db.backref("schedules", lazy="dynamic"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the Schedule to a dictionary."""
        return {
            "id": self.id,
            "job_type": self.job_type,
            "target_playlist_id": self.target_playlist_id,
            "target_playlist_name": self.target_playlist_name,
            "source_playlist_ids": self.source_playlist_ids or [],
            "algorithm_name": self.algorithm_name,
            "algorithm_params": self.algorithm_params or {},
            **({"advanced_cron": True} if self.advanced_cron else {}),
            "schedule_type": self.schedule_type,
            "schedule_value": self.schedule_value,
            "timezone": self.timezone,
            "is_enabled": self.is_enabled,
            "last_run_at": (self.last_run_at.isoformat() if self.last_run_at else None),
            "last_status": self.last_status,
            "last_error": self.last_error,
            "created_at": (self.created_at.isoformat() if self.created_at else None),
            "updated_at": (self.updated_at.isoformat() if self.updated_at else None),
        }

    __table_args__ = (
        db.Index(
            "ix_schedules_workspace_target_type",
            "workspace_id",
            "target_playlist_id",
            "job_type",
        ),
        # Scheduler startup and every reload filter the whole table on this,
        # and enabled rows are the minority once schedules accumulate.
        db.Index("ix_schedules_is_enabled", "is_enabled"),
        db.CheckConstraint(
            "job_type IN ('raid', 'shuffle', "
            "'raid_and_shuffle', 'raid_and_drip', "
            "'rotate', 'drip')",
            name="ck_schedules_job_type",
        ),
        db.CheckConstraint(
            "schedule_type IN ('interval', 'cron')",
            name="ck_schedules_schedule_type",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<Schedule {self.id}: {self.job_type} on "
            f"{self.target_playlist_name} "
            f"({self.schedule_value}, "
            f"{'enabled' if self.is_enabled else 'disabled'})>"
        )


class RoutineActivationReceipt(db.Model):
    """Immutable outcome of a reviewed activation request."""

    __tablename__ = "routine_activation_receipts"

    id = db.Column(db.Integer, primary_key=True)
    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "workspaces.id",
            ondelete="CASCADE",
            name="fk_routine_activation_receipts_workspace_id",
        ),
        nullable=False,
    )
    request_key = db.Column(db.String(128), nullable=False)
    payload_hash = db.Column(db.String(64), nullable=False)
    # The timestamp of the definitive outcome, including refusals.
    accepted_at = db.Column(
        UTCDateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    # Nullable for receipts written before exact, local lookup.
    target_playlist_id = db.Column(db.String(255), nullable=True)
    connection_id = db.Column(db.Integer, nullable=True)
    credential_generation = db.Column(db.Integer, nullable=True)
    control_generation = db.Column(db.Integer, nullable=True)
    # Deliberately no Schedule foreign key: deletion must retain acceptance.
    schedule_id = db.Column(db.Integer, nullable=True)
    schedule_created_at = db.Column(UTCDateTime, nullable=True)
    rejection_code = db.Column(db.String(32), nullable=True)

    __table_args__ = (
        db.UniqueConstraint("workspace_id", "request_key", name="uq_routine_receipt_workspace_key"),
        db.Index("ix_routine_receipts_accepted_at", "accepted_at"),
    )


class RoutineStarterVisit(db.Model):
    """First eligible starter offer under a retained workspace grant."""

    __tablename__ = "routine_starter_visits"

    id = db.Column(db.Integer, primary_key=True)
    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey("workspaces.id", ondelete="CASCADE", name="fk_routine_starter_visits_workspace_id"),
        nullable=False,
        unique=True,
    )
    eligible_at = db.Column(UTCDateTime, nullable=False)
    surface = db.Column(db.String(12), nullable=False)
    credential_generation = db.Column(db.Integer, nullable=False)
    control_generation = db.Column(db.Integer, nullable=False)

    __table_args__ = (db.Index("ix_routine_starter_visits_eligible", "eligible_at", "id"),)


class DeferredScheduleFire(db.Model):
    """An observed busy slot still eligible for admission by the scheduler leader."""

    __tablename__ = "deferred_schedule_fires"
    schedule_id = db.Column(db.Integer, db.ForeignKey("schedules.id", ondelete="CASCADE"), primary_key=True)
    scheduled_for = db.Column(UTCDateTime, primary_key=True)
    cadence = db.Column(db.String(64), nullable=False)
    blocking_operation_id = db.Column(db.Integer, nullable=False)


# Keep the index predicate literal so PostgreSQL can use the partial indexes
# for parameterized lookups, including when it chooses a generic plan.
STARTER_VERIFIED_EXECUTION = db.text(
    "starter_incarnation IS NOT NULL AND scheduled_for IS NOT NULL AND completed_at IS NOT NULL "
    "AND status = 'success' AND starter_outcome_version = 1 "
    "AND starter_outcome = 'verified' AND starter_changed_positions > 0"
)


class JobExecution(db.Model):
    """
    Record of a single job execution for audit/history.
    """

    __tablename__ = "job_executions"

    id = db.Column(db.Integer, primary_key=True)
    schedule_id = db.Column(
        db.Integer,
        db.ForeignKey("schedules.id"),
        nullable=True,
        index=True,
    )
    started_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    completed_at = db.Column(UTCDateTime, nullable=True)
    status = db.Column(db.String(20), nullable=False, default="running")
    tracks_added = db.Column(db.Integer, nullable=True, default=0)
    tracks_total = db.Column(db.Integer, nullable=True)
    error_message = db.Column(db.Text, nullable=True)
    result_json = db.Column(db.JSON, nullable=True)

    # Queue fields are optional so existing execution writers retain their
    # schema contract, all but the owner: every execution belongs to a
    # workspace, the queue's operations and the scheduler's skipped fires alike.
    kind = db.Column(db.String(80), nullable=True)
    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "workspaces.id",
            ondelete="CASCADE",
            name="fk_job_executions_workspace_id",
        ),
        nullable=False,
    )
    targets = db.Column(db.JSON, nullable=True)
    payload = db.Column(db.JSON, nullable=True)

    @hybrid_property
    def owner_action(self):
        """The product action may differ from the worker command used to execute it."""
        intent = self.payload.get("intent") if isinstance(self.payload, dict) else None
        return intent.get("action") if isinstance(intent, dict) else None

    @owner_action.expression
    def owner_action(cls):
        return cls.payload["intent"]["action"].as_string()

    state = db.Column(db.String(32), nullable=True)
    journal = db.Column(journal_json, nullable=True)
    lease_owner = db.Column(db.String(128), nullable=True)
    lease_expires_at = db.Column(UTCDateTime, nullable=True)
    heartbeat_at = db.Column(UTCDateTime, nullable=True)
    control_generation = db.Column(db.Integer, nullable=False, default=0, server_default=db.text("0"))
    last_claimed_at = db.Column(UTCDateTime, nullable=True)
    request_key = db.Column(db.String(128), nullable=True)
    scheduled_for = db.Column(UTCDateTime, nullable=True)
    # When the queue accepted the operation; started_at is rewritten at claim, so pages order by this.
    admitted_at = db.Column(UTCDateTime, nullable=True)
    # Scheduler-only identity and terminal proof survive schedule deletion and
    # private journal compaction. Legacy and manual rows leave them unset.
    starter_incarnation = db.Column(db.String(80), nullable=True)
    starter_outcome_version = db.Column(db.Integer, nullable=True)
    starter_outcome = db.Column(db.String(24), nullable=True)
    starter_changed_positions = db.Column(db.Integer, nullable=True)

    # Relationships
    schedule = db.relationship(
        "Schedule",
        backref=db.backref("executions", lazy="dynamic"),
    )

    __table_args__ = (
        db.Index("ix_job_executions_status", "status"),
        db.Index("ix_job_executions_started_at", "started_at"),
        db.Index("uq_job_executions_schedule_fire", "schedule_id", "scheduled_for", unique=True),
        db.Index("uq_job_executions_workspace_request", "workspace_id", "request_key", unique=True),
        db.Index("ix_job_executions_owner_turn", "workspace_id", "last_claimed_at",
                 postgresql_where=last_claimed_at.is_not(None), sqlite_where=last_claimed_at.is_not(None)),
        db.Index("ix_job_executions_queue_lease", "state", "lease_expires_at"),
        db.Index(
            "ix_job_executions_starter_first", "workspace_id", "starter_incarnation",
            db.func.coalesce(completed_at, started_at), "id",
            postgresql_where=STARTER_VERIFIED_EXECUTION, sqlite_where=STARTER_VERIFIED_EXECUTION,
        ),
        db.Index(
            "ix_job_executions_starter_cohort", "workspace_id", "completed_at", "id",
            postgresql_where=STARTER_VERIFIED_EXECUTION, sqlite_where=STARTER_VERIFIED_EXECUTION,
        ),
        db.Index(
            "ix_job_executions_starter_latest", "workspace_id", "starter_incarnation",
            db.func.coalesce(scheduled_for, started_at), "id",
            postgresql_where=starter_incarnation.is_not(None), sqlite_where=starter_incarnation.is_not(None),
        ),
        db.Index(
            "ix_job_executions_blocking_targets", db.cast(targets, JSONB), postgresql_using="gin",
            postgresql_where=kind.is_not(None) & state.in_(("queued", "running", "compensating", "needs_attention")),
        ).ddl_if(dialect="postgresql"),
        {"sqlite_autoincrement": True},
    )

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the JobExecution to a dictionary."""
        from raccoon.services.execution_result_service import scheduled_skip, serialize_execution_detail

        value = {
            "id": self.id,
            "schedule_id": self.schedule_id,
            "started_at": (self.started_at.isoformat() if self.started_at else None),
            "completed_at": (
                self.completed_at.isoformat() if self.completed_at else None
            ),
            "status": self.status,
            "tracks_added": self.tracks_added,
            "tracks_total": self.tracks_total,
            "error_message": self.error_message,
            "result_detail": serialize_execution_detail(self.result_json),
        }

        code = self.result_json.get("schedule_skip_code") if isinstance(self.result_json, dict) else None
        if skip := scheduled_skip(self.status, code, value["started_at"]):
            value["scheduled_skip"] = skip
        return value

    def __repr__(self) -> str:
        return (
            f"<JobExecution {self.id}: "
            f"schedule={self.schedule_id} "
            f"status={self.status}>"
        )


class LoginHistory(db.Model):
    """
    Record of a single user login event.

    Created on each OAuth callback. The logged_out_at field is updated
    when the user explicitly logs out or when the session expires.
    """

    __tablename__ = "login_history"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=False,
        index=True,
    )
    logged_in_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    logged_out_at = db.Column(UTCDateTime, nullable=True)
    ip_address = db.Column(db.String(45), nullable=True)
    user_agent = db.Column(db.String(512), nullable=True)
    # A keyed digest of the session id (LoginHistoryService), never the id
    # itself: the id is the session cookie's value.
    session_id = db.Column(db.String(255), nullable=True)
    login_type = db.Column(db.String(20), nullable=False)

    # Relationships
    user = db.relationship("User", back_populates="login_history")

    __table_args__ = (
        db.CheckConstraint(
            "login_type IN ('oauth_initial', 'oauth_refresh', 'session_resume')",
            name="ck_login_history_type",
        ),
        # User.login_history is ordered by this column, so every load of a
        # user's sign-in history sorts on it.
        db.Index("ix_login_history_logged_in_at", "logged_in_at"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the LoginHistory to a dictionary."""
        return {
            "id": self.id,
            "user_id": self.user_id,
            "logged_in_at": (
                self.logged_in_at.isoformat() if self.logged_in_at else None
            ),
            "logged_out_at": (
                self.logged_out_at.isoformat() if self.logged_out_at else None
            ),
            "ip_address": self.ip_address,
            "user_agent": self.user_agent,
            "login_type": self.login_type,
        }

    def __repr__(self) -> str:
        return (
            f"<LoginHistory {self.id}: user={self.user_id} "
            f"type={self.login_type} "
            f"at={self.logged_in_at}>"
        )


class PlaylistSnapshot(db.Model):
    """
    Point-in-time snapshot of a playlist's track ordering.

    Captured automatically before mutations (shuffle, raid, commit)
    or manually by the user. Enables restoring a playlist to any
    previous state, even across sessions.
    """

    __tablename__ = "playlist_snapshots"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "workspaces.id",
            ondelete="CASCADE",
            name="fk_playlist_snapshots_workspace_id",
        ),
        nullable=False,
        index=True,
    )
    playlist_id = db.Column(db.String(255), nullable=False, index=True)
    playlist_name = db.Column(db.String(255), nullable=False)
    track_uris_json = db.Column(db.Text, nullable=False)
    track_count = db.Column(db.Integer, nullable=False, default=0)
    snapshot_type = db.Column(
        db.String(30),
        nullable=False,
        default=SnapshotType.MANUAL,
    )
    trigger_description = db.Column(db.String(500), nullable=True)
    created_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    # Links an auto-snapshot to the JobExecution that created it, so rollback
    # restores only that job's snapshots rather than a time window.
    # Null when the snapshot has no recorded job execution, as for manual snapshots.
    job_execution_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "job_executions.id", name="fk_playlist_snapshots_job_execution_id"
        ),
        nullable=True,
        index=True,
    )

    # Relationships
    workspace = db.relationship(
        "Workspace",
        backref=db.backref("playlist_snapshots", lazy="dynamic"),
    )

    __table_args__ = (
        db.Index(
            "ix_snapshot_workspace_playlist_created",
            "workspace_id",
            "playlist_id",
            "created_at",
        ),
        db.CheckConstraint(
            "snapshot_type IN ("
            "'auto_pre_shuffle', 'auto_pre_raid', "
            "'auto_pre_commit', 'auto_pre_rotate', "
            "'auto_pre_drip', 'manual', "
            "'scheduled_pre_execution')",
            name="ck_snapshot_type",
        ),
    )

    @property
    def track_uris(self) -> List[str]:
        """Deserialize the stored JSON into a list of URI strings."""
        if not self.track_uris_json:
            return []
        try:
            return json.loads(self.track_uris_json)
        except (json.JSONDecodeError, TypeError):
            logger.warning(
                f"Failed to decode track_uris_json for PlaylistSnapshot {self.id}"
            )
            return []

    @track_uris.setter
    def track_uris(self, uris: List[str]) -> None:
        """Serialize a list of URI strings to JSON for storage."""
        self.track_uris_json = json.dumps(uris)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the PlaylistSnapshot to a dictionary."""
        return {
            "id": self.id,
            "playlist_id": self.playlist_id,
            "playlist_name": self.playlist_name,
            "track_uris": self.track_uris,
            "track_count": self.track_count,
            "snapshot_type": self.snapshot_type,
            "trigger_description": self.trigger_description,
            "created_at": (self.created_at.isoformat() if self.created_at else None),
        }

    def __repr__(self) -> str:
        return (
            f"<PlaylistSnapshot {self.id}: "
            f"{self.snapshot_type} "
            f"for playlist {self.playlist_id} "
            f"({self.track_count} tracks)>"
        )


class ActivityLog(db.Model):
    """
    Unified activity log for tracking all user actions.

    Every significant user action (shuffle, workshop commit, schedule
    change, etc.) is recorded here for audit and dashboard display.
    Logging is non-blocking: failures must never prevent the primary
    operation from succeeding.
    """

    __tablename__ = "activity_log"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "workspaces.id",
            ondelete="CASCADE",
            name="fk_activity_log_workspace_id",
        ),
        nullable=False,
        index=True,
    )
    activity_type = db.Column(db.String(50), nullable=False, index=True)
    description = db.Column(db.String(500), nullable=False)
    playlist_id = db.Column(db.String(255), nullable=True)
    playlist_name = db.Column(db.String(255), nullable=True)
    metadata_json = db.Column(db.JSON, nullable=True)
    created_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        index=True,
    )

    # Relationships
    workspace = db.relationship(
        "Workspace",
        backref=db.backref(
            "activities",
            lazy="dynamic",
            cascade="all, delete-orphan",
        ),
    )

    # Composite index for efficient recent activity queries
    __table_args__ = (
        db.Index(
            "ix_activity_workspace_created",
            "workspace_id",
            "created_at",
        ),
    )

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the ActivityLog to a dictionary."""
        return {
            "id": self.id,
            "activity_type": self.activity_type,
            "description": self.description,
            "playlist_id": self.playlist_id,
            "playlist_name": self.playlist_name,
            "metadata": self.metadata_json,
            "created_at": (self.created_at.isoformat() if self.created_at else None),
        }

    def __repr__(self) -> str:
        return f"<ActivityLog {self.id}: {self.activity_type} in workspace {self.workspace_id}>"


class PlaylistPair(db.Model):
    """
    Links a production playlist to an archive playlist.

    When tracks are removed from the production playlist in the workshop,
    they are automatically added to the archive playlist on commit.
    """

    __tablename__ = "playlist_pairs"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "workspaces.id",
            ondelete="CASCADE",
            name="fk_playlist_pairs_workspace_id",
        ),
        nullable=False,
        index=True,
    )
    production_playlist_id = db.Column(db.String(255), nullable=False)
    production_playlist_name = db.Column(db.String(255), nullable=True)
    archive_playlist_id = db.Column(db.String(255), nullable=False)
    archive_playlist_name = db.Column(db.String(255), nullable=True)
    auto_archive_on_remove = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    updated_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    # Relationships
    workspace = db.relationship("Workspace", back_populates="playlist_pairs")

    # Unique constraint: one pair per workspace per production playlist
    __table_args__ = (
        db.UniqueConstraint(
            "workspace_id",
            "production_playlist_id",
            name="uq_workspace_production_playlist",
        ),
    )

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the PlaylistPair to a dictionary."""
        return {
            "id": self.id,
            "production_playlist_id": (self.production_playlist_id),
            "production_playlist_name": (self.production_playlist_name),
            "archive_playlist_id": self.archive_playlist_id,
            "archive_playlist_name": (self.archive_playlist_name),
            "auto_archive_on_remove": (self.auto_archive_on_remove),
            "created_at": (self.created_at.isoformat() if self.created_at else None),
            "updated_at": (self.updated_at.isoformat() if self.updated_at else None),
        }

    def __repr__(self) -> str:
        return (
            f"<PlaylistPair {self.id}: "
            f"'{self.production_playlist_name}' -> "
            f"'{self.archive_playlist_name}'>"
        )


class RaidPlaylistLink(db.Model):
    """
    Links a target playlist to a raid staging playlist.

    Raid sources feed into the raid playlist, and tracks drip from
    the raid playlist into the target. Mirrors the PlaylistPair
    pattern (production/archive) for the upstream direction.
    """

    __tablename__ = "raid_playlist_links"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "workspaces.id",
            ondelete="CASCADE",
            name="fk_raid_playlist_links_workspace_id",
        ),
        nullable=False,
        index=True,
    )
    target_playlist_id = db.Column(db.String(255), nullable=False)
    target_playlist_name = db.Column(db.String(255), nullable=True)
    raid_playlist_id = db.Column(db.String(255), nullable=False)
    raid_playlist_name = db.Column(db.String(255), nullable=True)
    drip_count = db.Column(
        db.Integer, nullable=False, default=3, server_default=db.text("3")
    )
    drip_enabled = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    created_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    updated_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    # Relationships
    workspace = db.relationship("Workspace", back_populates="raid_playlist_links")

    __table_args__ = (
        db.UniqueConstraint(
            "workspace_id",
            "target_playlist_id",
            name="uq_raid_link_workspace_target",
        ),
        db.CheckConstraint(
            "drip_count >= 1 AND drip_count <= 50",
            name="ck_raid_link_drip_count",
        ),
    )

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the RaidPlaylistLink to a dictionary."""
        return {
            "id": self.id,
            "target_playlist_id": (self.target_playlist_id),
            "target_playlist_name": (self.target_playlist_name),
            "raid_playlist_id": self.raid_playlist_id,
            "raid_playlist_name": (self.raid_playlist_name),
            "drip_count": self.drip_count,
            "drip_enabled": self.drip_enabled,
            "created_at": (self.created_at.isoformat() if self.created_at else None),
            "updated_at": (self.updated_at.isoformat() if self.updated_at else None),
        }

    def __repr__(self) -> str:
        return (
            f"<RaidPlaylistLink {self.id}: "
            f"'{self.target_playlist_name}' <- "
            f"'{self.raid_playlist_name}'>"
        )


class PlaylistPreference(db.Model):
    """
    Per-workspace playlist display preferences.

    Controls the ordering, visibility, and pinning of playlists
    on the dashboard. Created on-demand when a user customizes
    their playlist arrangement.
    """

    __tablename__ = "playlist_preferences"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "workspaces.id",
            ondelete="CASCADE",
            name="fk_playlist_preferences_workspace_id",
        ),
        nullable=False,
        index=True,
    )
    spotify_playlist_id = db.Column(db.String(255), nullable=False)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_hidden = db.Column(db.Boolean, nullable=False, default=False)
    is_pinned = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    updated_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    workspace = db.relationship(
        "Workspace",
        backref=db.backref(
            "playlist_preferences",
            lazy="dynamic",
            cascade="all, delete-orphan",
        ),
    )

    __table_args__ = (
        db.UniqueConstraint(
            "workspace_id",
            "spotify_playlist_id",
            name="uq_workspace_spotify_playlist",
        ),
        db.Index(
            "ix_playlist_preferences_spotify_playlist_id",
            "spotify_playlist_id",
        ),
    )

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to dictionary."""
        return {
            "id": self.id,
            "spotify_playlist_id": self.spotify_playlist_id,
            "sort_order": self.sort_order,
            "is_hidden": self.is_hidden,
            "is_pinned": self.is_pinned,
            "created_at": (self.created_at.isoformat() if self.created_at else None),
            "updated_at": (self.updated_at.isoformat() if self.updated_at else None),
        }

    def __repr__(self) -> str:
        return (
            f"<PlaylistPreference {self.id}: "
            f"playlist={self.spotify_playlist_id} "
            f"order={self.sort_order} "
            f"{'hidden' if self.is_hidden else 'visible'} "
            f"{'pinned' if self.is_pinned else 'unpinned'}>"
        )


class PlaylistShuffleMethod(db.Model):
    """
    The shuffle method one playlist starts from, with its options.

    A playlist without a row starts from the workspace's default.
    """

    __tablename__ = "playlist_shuffle_methods"

    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey("workspaces.id", ondelete="CASCADE", name="fk_playlist_shuffle_methods_workspace_id"),
        primary_key=True,
    )
    spotify_playlist_id = db.Column(db.String(255), primary_key=True)
    algorithm = db.Column(db.String(64), nullable=False)
    params = db.Column(db.JSON, nullable=False)


class TrackLock(db.Model):
    """
    Per-track position lock within a playlist.

    Two lock tiers:
    - 'standard': auto-expires after 30 days.
    - 'super': permanent until manually removed.

    Locked tracks are excluded from shuffle reordering,
    rotation swap-outs, and cannot be dragged in the
    Workshop UI.
    """

    __tablename__ = "track_locks"

    STANDARD_EXPIRY_DAYS = 30

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "workspaces.id",
            ondelete="CASCADE",
            name="fk_track_locks_workspace_id",
        ),
        nullable=False,
        index=True,
    )
    spotify_playlist_id = db.Column(db.String(255), nullable=False)
    track_uri = db.Column(db.String(255), nullable=False)
    position = db.Column(db.Integer, nullable=False)
    lock_tier = db.Column(
        db.String(20),
        nullable=False,
        default=LockTier.STANDARD,
    )
    created_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    expires_at = db.Column(UTCDateTime, nullable=True)
    # Spotify's added_at of the pinned row; tells duplicate copies apart across
    # refreshes. Null for legacy pins and rows with no known added_at.
    occurrence_added_at = db.Column(UTCDateTime, nullable=True)
    # A specific Spotify revision can distinguish copies when their dates cannot.
    occurrence_snapshot_id = db.Column(db.Text, nullable=True)

    workspace = db.relationship(
        "Workspace",
        backref=db.backref(
            "track_locks",
            lazy="dynamic",
            cascade="all, delete-orphan",
        ),
    )

    __table_args__ = (
        db.UniqueConstraint(
            "workspace_id",
            "spotify_playlist_id",
            "track_uri",
            "position",
            name="uq_track_lock_workspace_playlist_track_slot",
        ),
        db.Index(
            "ix_track_lock_playlist",
            "workspace_id",
            "spotify_playlist_id",
        ),
        # A stale explicit lock ID must never address a newly created pin.
        {"sqlite_autoincrement": True},
    )

    @property
    def is_expired(self) -> bool:
        """Check if this lock has expired."""
        if self.expires_at is None:
            return False
        return datetime.now(timezone.utc) > self.expires_at

    @property
    def is_active(self) -> bool:
        """Check if this lock is currently active."""
        return not self.is_expired

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to dictionary."""
        return {
            "id": self.id,
            "spotify_playlist_id": self.spotify_playlist_id,
            "track_uri": self.track_uri,
            "position": self.position,
            "lock_tier": self.lock_tier,
            "created_at": (self.created_at.isoformat() if self.created_at else None),
            "expires_at": (self.expires_at.isoformat() if self.expires_at else None),
            "added_at": (
                self.occurrence_added_at.isoformat() if self.occurrence_added_at else None
            ),
            **({"occurrence_snapshot_id": self.occurrence_snapshot_id} if self.occurrence_snapshot_id else {}),
        }

    def __repr__(self) -> str:
        return (
            f"<TrackLock {self.id}: "
            f"playlist={self.spotify_playlist_id} "
            f"pos={self.position} "
            f"tier={self.lock_tier}>"
        )


class PendingRaidTrack(db.Model):
    """
    A track staged by a raid for user review before adding
    to the target playlist.

    Raids write here instead of directly to Spotify. The user
    then promotes (adds to playlist) or dismisses tracks from
    the workshop Track Inbox.
    """

    __tablename__ = "pending_raid_tracks"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    workspace_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "workspaces.id",
            ondelete="CASCADE",
            name="fk_pending_raid_tracks_workspace_id",
        ),
        nullable=False,
        index=True,
    )
    target_playlist_id = db.Column(db.String(255), nullable=False)
    track_uri = db.Column(db.String(255), nullable=False)
    track_name = db.Column(db.String(500), nullable=False)
    track_artists = db.Column(db.String(1000), nullable=True)
    track_artist_names = db.Column(db.JSON(none_as_null=True), nullable=True)
    track_album = db.Column(db.String(500), nullable=True)
    track_image_url = db.Column(db.String(1024), nullable=True)
    track_duration_ms = db.Column(db.Integer, nullable=True)
    source_playlist_id = db.Column(db.String(255), nullable=True)
    source_name = db.Column(db.String(255), nullable=True)
    status = db.Column(
        db.String(20),
        nullable=False,
        default=PendingRaidStatus.PENDING,
    )
    created_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    resolved_at = db.Column(UTCDateTime, nullable=True)

    # Relationships
    workspace = db.relationship(
        "Workspace",
        backref=db.backref(
            "pending_raid_tracks",
            lazy="dynamic",
            cascade="all, delete-orphan",
        ),
    )

    __table_args__ = (
        db.UniqueConstraint(
            "workspace_id",
            "target_playlist_id",
            "track_uri",
            name="uq_pending_raid_track",
        ),
        db.Index(
            "ix_pending_raid_workspace_playlist_status",
            "workspace_id",
            "target_playlist_id",
            "status",
        ),
        db.CheckConstraint(
            "status IN ('pending', 'promoted', 'dismissed')",
            name="ck_pending_raid_status",
        ),
    )

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to dictionary."""
        return {
            "id": self.id,
            "target_playlist_id": self.target_playlist_id,
            "track_uri": self.track_uri,
            "track_name": self.track_name,
            "track_artists": self.track_artists,
            "track_artist_names": self.track_artist_names,
            "track_album": self.track_album,
            "track_image_url": self.track_image_url,
            "track_duration_ms": self.track_duration_ms,
            "source_playlist_id": self.source_playlist_id,
            "source_name": self.source_name,
            "status": self.status,
            "created_at": (self.created_at.isoformat() if self.created_at else None),
            "resolved_at": (self.resolved_at.isoformat() if self.resolved_at else None),
        }

    def __repr__(self) -> str:
        return f"<PendingRaidTrack {self.id}: '{self.track_name}' status={self.status}>"


# =============================================================================
# Scraped Playlist Cache
# =============================================================================


class ScrapedPlaylistCache(db.Model):
    """
    Database-backed cache for tracks scraped from public
    Spotify playlist pages.

    Shared across workspaces (no owner FK) since scrape results
    are playlist-level. Persists across app restarts.
    """

    __tablename__ = "scraped_playlist_cache"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    playlist_id = db.Column(db.String(255), nullable=False)
    track_uris_json = db.Column(db.Text, nullable=False)
    # Not read by the app; declared so the models define the whole table.
    track_count = db.Column(
        db.Integer, nullable=False, default=0, server_default=db.text("0")
    )
    scraped_at = db.Column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=db.func.now(),
    )
    scrape_pathway = db.Column(db.String(50), nullable=True)
    expires_at = db.Column(UTCDateTime, nullable=False)

    __table_args__ = (
        db.Index("ix_scrape_cache_playlist_id", "playlist_id"),
        db.Index(
            "ix_scrape_cache_playlist_expires",
            "playlist_id",
            "expires_at",
        ),
        db.UniqueConstraint(
            "playlist_id",
            name="uq_scrape_cache_playlist_id",
        ),
    )

    @property
    def track_uris(self) -> List[str]:
        """Deserialize the stored JSON into a list of URIs."""
        if not self.track_uris_json:
            return []
        try:
            return json.loads(self.track_uris_json)
        except (json.JSONDecodeError, TypeError):
            logger.warning(
                "Failed to decode track_uris_json for ScrapedPlaylistCache %s",
                self.id,
            )
            return []

    @track_uris.setter
    def track_uris(self, uris: List[str]) -> None:
        """Serialize a list of URI strings to JSON."""
        self.track_uris_json = json.dumps(uris)

    def __repr__(self) -> str:
        return f"<ScrapedPlaylistCache playlist={self.playlist_id}>"


class WaitlistEntry(db.Model):
    __tablename__ = "waitlist_entries"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(254), nullable=False, unique=True)
    created_at = db.Column(UTCDateTime, nullable=False)
    # Older writers only set created_at, which records their public join.
    created_by_operator = db.Column(db.Boolean, nullable=False, server_default=db.false())
    joined_at = db.Column(UTCDateTime, nullable=True)


class WaitlistInvitation(db.Model):
    __tablename__ = "waitlist_invitations"

    id = db.Column(db.String(32), primary_key=True)
    entry_id = db.Column(
        db.Integer, db.ForeignKey("waitlist_entries.id", ondelete="CASCADE"), nullable=False, index=True
    )
    expires_at = db.Column(UTCDateTime, nullable=False)
    revoked_at = db.Column(UTCDateTime)
    consumed_at = db.Column(UTCDateTime)
    consumed_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), index=True)


class InvitationEmailOutbox(db.Model):
    __tablename__ = "invitation_email_outbox"

    invitation_id = db.Column(
        db.String(32), db.ForeignKey("waitlist_invitations.id", ondelete="CASCADE"), primary_key=True
    )
    status = db.Column(db.String(16), nullable=False)
    updated_at = db.Column(UTCDateTime, nullable=False)

    __table_args__ = (
        db.CheckConstraint(
            "status IN ('pending', 'sending', 'sent', 'uncertain', 'cancelled')",
            name="ck_invitation_email_outbox_status",
        ),
        db.Index("ix_invitation_email_outbox_status_updated_at", "status", "updated_at"),
    )


class WaitlistOperatorEmailOutbox(db.Model):
    __tablename__ = "waitlist_operator_email_outbox"

    id = db.Column(db.String(32), primary_key=True)
    entry_id = db.Column(
        db.Integer, db.ForeignKey("waitlist_entries.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    recipient = db.Column(db.String(254), nullable=False)
    status = db.Column(db.String(16), nullable=False)
    updated_at = db.Column(UTCDateTime, nullable=False)

    __table_args__ = (
        db.CheckConstraint(
            "status IN ('pending', 'sending', 'sent', 'uncertain', 'cancelled')",
            name="ck_waitlist_operator_email_outbox_status",
        ),
        db.Index("ix_waitlist_operator_email_outbox_status_updated_at", "status", "updated_at"),
    )


class AccountClosure(db.Model):
    """Account lifecycle fence and local erasure deadline."""

    __tablename__ = "account_closures"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    session_epoch = db.Column(db.String(32), nullable=False)
    changed_at = db.Column(UTCDateTime, nullable=False)
    requested_at = db.Column(UTCDateTime)
    settled_at = db.Column(UTCDateTime)
    purge_at = db.Column(UTCDateTime, index=True)
    user = db.relationship(User)

    __table_args__ = (
        db.CheckConstraint(
            "(settled_at IS NULL AND purge_at IS NULL) OR "
            "(requested_at IS NOT NULL AND settled_at >= requested_at AND purge_at > settled_at)",
            name="ck_account_closure_deadline",
        ),
    )


class AccountErasureFence(db.Model):
    """One site-wide watermark with no account identifiers."""

    __tablename__ = "account_erasure_fence"

    id = db.Column(db.Integer, primary_key=True)
    purged_at = db.Column(UTCDateTime, nullable=False)
    __table_args__ = (db.CheckConstraint("id = 1", name="ck_account_erasure_singleton"),)


class SpotifyGrantErasure(db.Model):
    """Progress through local erasure for a workspace's withdrawal generation."""

    __tablename__ = "spotify_grant_erasures"

    workspace_id = db.Column(db.Integer, db.ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True)
    generation = db.Column(db.Integer, primary_key=True)
    observed_at = db.Column(UTCDateTime, nullable=False)
    local_erased_at = db.Column(UTCDateTime)
    erased_at = db.Column(UTCDateTime)
    cache_scope = db.Column(db.String(32))
    legacy_cache_account = db.Column(db.String(255))
    cache_cursor = db.Column(db.String(20))
    outcome_unknown = db.Column(db.Boolean, nullable=False, server_default=db.false())
