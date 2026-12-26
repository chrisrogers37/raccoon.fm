"""What the page may send to the raccoon."""

from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from raccoon.schemas.owner.library import PlaylistRef
from raccoon.schemas.playlist_setup_requests import PlaylistID

MAX_BODY = 32 * 1024
MAX_PERSON_TEXT = 1_000
MAX_ANSWER = 2_000  # The page sends an answer back with the next message.


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sender: Literal["person", "raccoon"] = Field(alias="from")
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_ANSWER)] = None
    # The reference of a playlist the person chose on the page. Its name stays there.
    picked: PlaylistRef = None

    @model_validator(mode="after")
    def says_or_picks(self):
        if len(self.model_fields_set) != 2 or (self.sender == "raccoon" and self.picked):
            raise ValueError("A message is either words or a choice")
        return self


class Here(BaseModel):
    """What the page shows while the person talks."""

    model_config = ConfigDict(extra="forbid", strict=True)

    playlist_id: PlaylistID


class ChatDecision(BaseModel):
    """A click on a prepared change."""

    model_config = ConfigDict(extra="forbid", strict=True)

    ref: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{32}$")]


class ChatRequest(BaseModel):
    """The conversation so far, ending with what the person just said."""

    model_config = ConfigDict(extra="forbid", strict=True)

    messages: Annotated[list[ChatMessage], Field(min_length=1, max_length=20)]
    time_zone: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    here: Here = None

    @field_validator("messages")
    @classmethod
    def ends_with_the_person(cls, messages):
        if messages[-1].sender != "person":
            raise ValueError("The last message comes from the person")
        if any(message.sender == "person" and len(message.text or "") > MAX_PERSON_TEXT for message in messages):
            raise ValueError("A message is too long")
        return messages

    @field_validator("time_zone")
    @classmethod
    def known_time_zone(cls, zone):
        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError, OSError) as error:
            raise ValueError("Unknown time zone") from error
        return zone
