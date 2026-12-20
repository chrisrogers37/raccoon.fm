"""
User service for the people who sign in and the workspaces they own.

A person signs in with Google. Their first sign-in creates them and a first
workspace. A successful Spotify connect claims the app and binds the account.
"""

import logging
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Optional

from flask import current_app
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from raccoon.enums import ConnectionStatus
from raccoon.models.db import (
    AccountClosure,
    AccountErasureFence,
    SpotifyConnection,
    User,
    WaitlistInvitation,
    Workspace,
    db,
)
from raccoon.services import account_closure, invitations
from raccoon.services.auth_service import token_binding
from raccoon.services.base import commit_failure, lock_workspace_inventory
from raccoon.services.credential_refresher import bound_lock_wait, preserve_kept_rotation, serialize_refresh
from raccoon.services.google_oidc import GoogleIdentity
from raccoon.services.spotify_connection_health import SpotifyConnectionHealth
from raccoon.services.waitlist import verified_google_email
from raccoon.services.workspace_control import accept_connect

logger = logging.getLogger(__name__)


class UserServiceError(Exception):
    """Base exception for user service operations."""

    pass


class UserNotFoundError(UserServiceError):
    """Raised when a user cannot be found."""

    pass


class GoogleInvitationRequired(UserServiceError):
    """A first-time Google subject needs an invitation to create an account."""


class StaleGoogleReturn(UserServiceError):
    """The browser's sign-in started before an account lifecycle change."""


class SpotifyConnectionChanged(UserServiceError):
    """A connect the workspace's connection has moved on from: its app was
    replaced, or another connect finished first, since this one started.
    Nothing was changed."""


class WrongSpotifyAccount(UserServiceError):
    """A Spotify account the workspace can't connect: its connection holds
    another one. Nothing was changed."""


class SpotifyAccountInUse(UserServiceError):
    """A Spotify account the workspace can't connect: another workspace's
    connection holds it. Nothing was changed."""


class SpotifyAppInUse(UserServiceError):
    """A Spotify app the workspace can't claim: another workspace's connection
    has it. Nothing was changed."""


@dataclass
class SignInResult:
    """A saved sign-in: the workspace signed in to, and whether this sign-in created it."""

    workspace: Workspace
    is_new: bool
    # When the person signed in before this sign-in; None on their first.
    previous_login_at: Optional[datetime] = None
    account_epoch: Optional[str] = None
    paused: bool = False


def _encrypted(refresh_token: Optional[str]) -> Optional[str]:
    """The refresh token as it is stored, or None when there is none or encryption is not set up."""
    from raccoon.services.token_service import TokenService

    if not refresh_token or not TokenService.is_initialized():
        return None
    return TokenService.encrypt_token(refresh_token)


def _refuse_app_held_elsewhere(workspace: Workspace, client_id: str) -> None:
    """Raise ``SpotifyAppInUse`` when another workspace's connection has this app."""
    held = (
        db.session.query(SpotifyConnection.id)
        .filter(SpotifyConnection.client_id == client_id, SpotifyConnection.workspace_id != workspace.id)
        .first()
    )
    if held is not None:
        raise SpotifyAppInUse("Another workspace's Spotify connection has the app")


def _refuse_account_held_elsewhere(workspace: Workspace, spotify_id: str) -> None:
    """Raise ``SpotifyAccountInUse`` when another workspace's connection holds this account."""
    held = (
        db.session.query(SpotifyConnection.id)
        .filter(SpotifyConnection.spotify_id == spotify_id, SpotifyConnection.workspace_id != workspace.id)
        .first()
    )
    if held is not None:
        raise SpotifyAccountInUse("Another workspace's Spotify connection holds the account")


def verified_app_id(connection: Optional[SpotifyConnection]) -> Optional[str]:
    """Old unchecked IDs and failed replacements without a grant cannot start OAuth."""
    if (
        connection is not None
        and connection.status in (ConnectionStatus.OK, ConnectionStatus.BROKEN)
        and connection.spotify_id
        and connection.encrypted_refresh_token
    ):
        return connection.client_id
    return None


def connection_version(connection: Optional[SpotifyConnection]) -> tuple[Optional[str], Optional[int]]:
    """The durable app and generation a connect must still find when it finishes."""
    if connection is None:
        return None, None
    return verified_app_id(connection), connection.credential_generation


def _first_workspace(person: User) -> Optional[Workspace]:
    return Workspace.query.filter_by(user_id=person.id).order_by(Workspace.id).first()


def _google_sign_in_state(subject, oauth_return, started_at):
    bound_lock_wait(db.session)
    by_subject = select(User).where(User.google_sub == subject).with_for_update().execution_options(
        populate_existing=True,
    )
    person = db.session.scalar(by_subject)
    if person is None:
        # An existing account needs only its own row lock. Creation takes the
        # same global lock as purge, then rechecks for a concurrent signup.
        account_closure.lock_sign_in(db.session)
        person = db.session.scalar(by_subject)
    now = account_closure.utcnow()
    lifecycle = account_closure.lifecycle_for(db.session, person.id) if person else None
    if oauth_return and not account_closure.google_return_is_current(
        db.session, started_at, lifecycle=lifecycle, creating=person is None,
    ):
        db.session.rollback()
        raise StaleGoogleReturn()
    return person, lifecycle, now


def _commit_or_none(operation: str) -> bool:
    """Commit; False, rolled back, when a unique constraint refused it."""
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return False
    except Exception as error:
        db.session.rollback()
        logger.error("Failed to %s: %s", operation, type(error).__name__)
        raise commit_failure(UserServiceError, operation) from error
    return True


def _commit_connection(connection: SpotifyConnection, recheck: Callable[[], None]) -> dict:
    """Commit. When a unique constraint refuses it, roll back and run
    ``recheck``, which raises the refusal another workspace's row explains;
    else raise the database's error. The refusal is raised outside the
    handler, so it carries no database error. Any other database error is
    rolled back and raised.
    """
    try:
        # Flush to obtain a new row's ID. Capture the binding while we still
        # hold its lock, before a later connect can advance its generation.
        db.session.flush()
        binding = token_binding(connection)
        db.session.commit()
        return binding
    except IntegrityError as error:
        db.session.rollback()
        refused = error
    except SQLAlchemyError:
        db.session.rollback()
        raise
    recheck()
    raise refused


class UserService:
    """Service for the people who sign in and the workspaces they own."""

    @staticmethod
    def sign_in_with_google(
        identity: GoogleIdentity, *, invitation_token: Optional[str] = None, oauth_return=False, started_at=None,
    ) -> SignInResult:
        """
        Save a Google sign-in: the person, found by their Google subject, and their first workspace.

        In production, first sign-in requires an allowlisted owner subject or
        a valid verified-email invitation. Invited signup redeems the link,
        creates the person and saves a first workspace in one transaction.
        Default workspace settings are created afterwards (best effort).
        Every later sign-in counts the login and writes the name, picture and
        email address (with whether Google verified it) only when the token
        carries them, never clearing a stored one. Identity keys on the
        subject alone, never on the email address.

        Two first sign-ins of one person at once: the second loses on the
        unique subject and signs in the person the first created.

        Returns:
            SignInResult with the person's first workspace and whether it is new.

        Raises:
            UserServiceError: If the sign-in can't be saved.
        """
        person, lifecycle, now = _google_sign_in_state(identity.sub, oauth_return, started_at)
        if person is None:
            config = current_app.config
            owner = identity.sub in config.get("GOOGLE_SIGNUP_SUBJECTS", ())
            if config["CONFIG_NAME"] == "production" and not owner:
                try:
                    invitation = invitations.lock_for_signup(invitation_token, identity)
                except invitations.InvitationRefused:
                    db.session.rollback()
                    raise GoogleInvitationRequired() from None
                except SQLAlchemyError:
                    db.session.rollback()
                    raise commit_failure(UserServiceError, "check signup invitation") from None
                result = UserService._create(identity, now, invitation=invitation)
            else:
                result = UserService._create(identity, now)
            if result is not None:
                return result
            # A concurrent signup won. The failed insert rolled back our
            # locks, so recheck the account and lifecycle under fresh locks.
            person, lifecycle, now = _google_sign_in_state(identity.sub, oauth_return, started_at)
            if person is None:
                db.session.rollback()
                raise UserServiceError("Failed to save the sign-in")

        epoch = account_closure.epoch_of(lifecycle)
        if not person.is_active:
            workspace = _first_workspace(person)
            if workspace is None or lifecycle is None or (lifecycle.purge_at and now >= lifecycle.purge_at):
                db.session.rollback()
                raise StaleGoogleReturn()
            db.session.commit()
            return SignInResult(workspace, is_new=False, account_epoch=epoch, paused=True)
        previous_login_at = person.last_login_at
        UserService._update(person, identity, now)
        workspace = _first_workspace(person) or Workspace(user=person)
        db.session.add(workspace)
        if not _commit_or_none("save sign-in"):
            raise commit_failure(UserServiceError, "save sign-in")
        logger.info("Updated existing user %s: login #%d", person.id, person.login_count)
        return SignInResult(
            workspace=workspace, is_new=False, previous_login_at=previous_login_at, account_epoch=epoch,
        )

    @staticmethod
    def _create(
        identity: GoogleIdentity, now: datetime, *,
        invitation: Optional[WaitlistInvitation] = None,
    ) -> Optional[SignInResult]:
        """Create the person and their first workspace in one transaction.

        Returns None when another sign-in of the same person created them first.
        """
        person = User(
            google_sub=identity.sub,
            display_name=identity.name,
            profile_image_url=identity.picture,
            email=identity.email,
            email_verified=identity.email_verified,
            activity_email_claim_current=verified_google_email(identity) is not None,
            last_login_at=now,
            login_count=1,
        )
        workspace = Workspace(user=person)
        epoch = None
        if db.session.get(AccountErasureFence, 1) is not None:
            # An erased SQLite identity may have the same numeric IDs on
            # re-admission. Give post-erasure accounts a distinct session epoch.
            epoch = account_closure.new_epoch()
            db.session.add(AccountClosure(user=person, changed_at=now, session_epoch=epoch))
        db.session.add(workspace)
        if invitation is not None:
            try:
                invitations.consume_for_signup(invitation, person)
            except IntegrityError:
                db.session.rollback()
                return None
            except SQLAlchemyError:
                db.session.rollback()
                raise commit_failure(UserServiceError, "save sign-in") from None
        if not _commit_or_none("save sign-in"):
            return None
        logger.info("Success: save sign-in")
        logger.info("Created new user %s", person.id)

        # Default settings: a failure here does not block the sign-in.
        try:
            from raccoon.services.user_settings_service import (
                UserSettingsService,
            )

            UserSettingsService.get_or_create(workspace.id)
        except Exception as settings_err:
            db.session.rollback()
            logger.warning(
                "Failed to create default settings "
                "for workspace %s: %s",
                workspace.id,
                settings_err,
            )
        return SignInResult(workspace=workspace, is_new=True, account_epoch=epoch)

    @staticmethod
    def _update(person: User, identity: GoogleIdentity, now: datetime) -> None:
        if identity.name is not None:
            person.display_name = identity.name
        if identity.picture is not None:
            person.profile_image_url = identity.picture
        from raccoon.services.activity_email import invalidate_sign_in_recipient, verified_sign_in
        previous_recipient = verified_sign_in(person)
        person.activity_email_claim_current = verified_google_email(identity) is not None
        if identity.email is not None:
            person.email = identity.email
            person.email_verified = identity.email_verified
        if previous_recipient != verified_sign_in(person):
            invalidate_sign_in_recipient(db.session, person.id, now)
        person.last_login_at = now
        person.login_count = (person.login_count or 0) + 1
        person.updated_at = now

    @staticmethod
    def connect_spotify(
        workspace: Workspace,
        profile: Dict[str, Any],
        refresh_token: Optional[str],
        *,
        client_id: str,
        expected_version: tuple[Optional[str], Optional[int]],
        attempt_is_current: Optional[Callable[[], bool]] = None,
        control_generation: int | None = None,
    ) -> dict:
        """Claim an app and account after PKCE and /me succeed, in one transaction.

        Reserve refresh rotation before the workspace when keeping its token.
        Check the previously observed connection under the row lock. Database
        uniqueness arbitrates concurrent claims by different workspaces.
        Return the session token binding produced by this write.
        """
        if not client_id:
            raise UserServiceError("The verified grant must name a Spotify app")
        spotify_id = profile.get("id")
        if not isinstance(spotify_id, str) or not spotify_id:
            raise UserServiceError("Spotify user data missing 'id' field")
        stored_token = _encrypted(refresh_token)
        workspace_id = workspace.id

        def check_claims():
            _refuse_app_held_elsewhere(workspace, client_id)
            _refuse_account_held_elsewhere(workspace, spotify_id)

        def recheck_conflicts():
            current = SpotifyConnection.query.filter_by(workspace_id=workspace_id).first()
            if connection_version(current) != expected_version:
                raise SpotifyConnectionChanged("Another connect finished first")
            check_claims()

        retaining_token = stored_token is None and expected_version[0] == client_id
        connection_id = None
        locks = ExitStack()
        try:
            if retaining_token:
                connection_id = db.session.scalar(
                    select(SpotifyConnection.id).where(SpotifyConnection.workspace_id == workspace_id)
                )
                if connection_id is None:
                    raise SpotifyConnectionChanged("The Spotify connection changed since the connect started")
                locks.enter_context(serialize_refresh(db.engine, connection_id))
            bound_lock_wait(db.session)
            if (
                retaining_token or control_generation is not None or attempt_is_current is not None
                or expected_version == (None, None)
            ):
                lock_workspace_inventory(workspace_id)
            active = db.session.scalar(select(User.is_active).join(Workspace).where(Workspace.id == workspace_id))
            if not active:
                raise SpotifyConnectionChanged("The account is closed")
            connection = db.session.scalar(
                select(SpotifyConnection)
                .where(SpotifyConnection.workspace_id == workspace_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
            if connection_version(connection) != expected_version or (
                retaining_token and (connection is None or connection.id != connection_id)
            ):
                raise SpotifyConnectionChanged("The Spotify connection changed since the connect started")
            if attempt_is_current is not None and not attempt_is_current():
                raise SpotifyConnectionChanged("The Spotify authorization attempt was superseded or expired")
            if connection is not None and connection.spotify_id and connection.spotify_id != spotify_id:
                raise WrongSpotifyAccount("The workspace's Spotify connection holds another account")
            control = accept_connect(
                db.session, workspace_id, control_generation or 0, has_refresh_token=stored_token is not None,
            )
            check_claims()
            if stored_token is None and verified_app_id(connection) != client_id:
                raise UserServiceError("There is no refresh token for this app")
            if connection is None:
                connection = SpotifyConnection(workspace_id=workspace_id, credential_generation=0)
                db.session.add(connection)

            if connection.spotify_id is None:
                connection.cache_scope = account_closure.new_epoch()
            connection.spotify_id = spotify_id
            connection.spotify_display_name = profile.get("display_name")
            connection.spotify_uri = profile.get("uri")
            # GET /v1/me may omit country and product: keep what is stored then.
            if "country" in profile:
                connection.country = profile["country"]
            if "product" in profile:
                connection.spotify_product = profile["product"]
            if stored_token is not None:
                connection.encrypted_refresh_token = stored_token
            with preserve_kept_rotation(connection) if retaining_token else nullcontext():
                connection.control_generation = control.generation
                connection.client_id = client_id
                SpotifyConnectionHealth.mark_ok(connection)
                connection.credential_generation += 1
                return _commit_connection(connection, recheck_conflicts)
        except Exception:
            db.session.rollback()
            raise
        finally:
            locks.close()
