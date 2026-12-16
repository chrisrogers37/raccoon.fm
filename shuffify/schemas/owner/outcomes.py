"""Public lifecycle fields. Each operation adds its existing safe domain projection."""

from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from shuffify.schemas.owner.routines import Ref


class Outcome(BaseModel):
    # Validate an existing public projection. Never use this open type to redact a private command.
    model_config = ConfigDict(strict=True, extra="allow", frozen=True)


class ChangePreview(Outcome):
    status: Literal["preview"]
    preview_ref: Ref
    expires_at: str = Field(min_length=1)
    requires_confirmation: Literal[True]


class OwnerHandoff(Outcome):
    status: Literal["owner_review_required"]
    reason: str
    web_url: str | None


class NoChanges(Outcome):
    status: Literal["no_changes"]


class QueuedReceipt(Outcome):
    status: Literal["accepted"]
    run_ref: Ref


class SavedReceipt(Outcome):
    status: Literal["applied", "activated"]


class Cancelled(Outcome):
    status: Literal["cancelled"]


class VisitReceipt(Outcome):
    status: Literal["recorded"]


PREVIEW = (ChangePreview, OwnerHandoff, NoChanges)
APPLIED = (QueuedReceipt, SavedReceipt, NoChanges)
RECOVERED = (ChangePreview, *APPLIED, Cancelled)


def statuses(*models):
    return {status for model in models for status in get_args(model.model_fields["status"].annotation)}


# The CLI also understands older pending states during a rolling upgrade.
PENDING = statuses(QueuedReceipt) | {"queued", "running", "compensating", "delayed", "verifying"}
VERIFIED_EFFECTS = {"target_verified", "unchanged_verified", "inbox_verified"}
