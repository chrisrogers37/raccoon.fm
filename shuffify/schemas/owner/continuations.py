"""Private owner actions. These requests never contain an address, verification code or credential."""

from typing import Annotated, Literal

from pydantic import Field

from shuffify.schemas.owner.routines import PublicModel, Ref
from shuffify.services import agent_grants

GrantRef = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{22}$")]
Lifetime = Annotated[int, Field(ge=1, le=agent_grants.MAX_LIFETIME_DAYS)]


class EmptyRequest(PublicModel):
    pass


class RecipientRequest(PublicModel):
    action: Literal["replace", "confirm", "cancel", "use_sign_in"]


class SpotifyIntent(PublicModel):
    intent: Literal["connect", "repair", "reconnect"]


class AccountChange(PublicModel):
    action: Literal["close", "restore"]


class ConnectionAccess(PublicModel):
    enabled: bool


class ConnectionCreate(PublicModel):
    label: Annotated[str, Field(min_length=1, max_length=agent_grants.MAX_LABEL)] = None
    expires_in_days: Lifetime = agent_grants.DEFAULT_LIFETIME_DAYS


class SelectedConnection(PublicModel):
    grant_ref: GrantRef


class ConnectionRotate(SelectedConnection):
    expires_in_days: Lifetime = agent_grants.DEFAULT_LIFETIME_DAYS


class ConnectionPermission(SelectedConnection):
    enabled: bool


class ConnectionHistory(PublicModel):
    limit: Annotated[int, Field(ge=1, le=100)] = 25
    cursor: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,17}$")] = None


class ConnectionConsent(PublicModel):
    request_ref: GrantRef


class OwnerReview(PublicModel):
    status: Literal["owner_review_required"]
    workspace_ref: Ref
    action: str
    expires_at: str | None
    web_url: str
    check_status_with: Literal["get_account_status", "get_activity_email", "owner_only"]
    changes_applied: Literal[False]
