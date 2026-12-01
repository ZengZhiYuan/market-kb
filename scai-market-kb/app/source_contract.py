from collections.abc import Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal, Protocol
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator


Provider = Literal["DINGTALK", "WECOM", "FEISHU", "DINGTALK_MEETING", "TENCENT_MEETING", "FEISHU_MEETING"]
ArtifactKind = Literal["DOCUMENT", "CHAT_MESSAGE", "CHAT_ATTACHMENT", "MEETING_RECORDING", "MEETING_TRANSCRIPT",
                       "MEETING_MINUTES", "MEETING_ATTACHMENT"]
SelectorKind = Literal["CONVERSATION", "DOCUMENT_FOLDER", "MEETING", "MEETING_HOST", "MINUTES"]
ExternalID = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=256)]
SELECTOR_KINDS = {
    "DINGTALK": {"CONVERSATION", "DOCUMENT_FOLDER"},
    "WECOM": {"CONVERSATION", "DOCUMENT_FOLDER"},
    "FEISHU": {"CONVERSATION", "DOCUMENT_FOLDER"},
    "DINGTALK_MEETING": {"MEETING", "MEETING_HOST", "MINUTES"},
    "TENCENT_MEETING": {"MEETING", "MEETING_HOST"},
    "FEISHU_MEETING": {"MEETING", "MEETING_HOST", "MINUTES"},
}
ARTIFACT_KINDS = {
    "CONVERSATION": {"CHAT_MESSAGE", "CHAT_ATTACHMENT"},
    "DOCUMENT_FOLDER": {"DOCUMENT"},
    "MEETING": {"MEETING_RECORDING", "MEETING_TRANSCRIPT", "MEETING_MINUTES", "MEETING_ATTACHMENT"},
    "MEETING_HOST": {"MEETING_RECORDING", "MEETING_TRANSCRIPT", "MEETING_MINUTES", "MEETING_ATTACHMENT"},
    "MINUTES": {"MEETING_RECORDING", "MEETING_TRANSCRIPT", "MEETING_MINUTES", "MEETING_ATTACHMENT"},
}


class MeetingLink(BaseModel):
    model_config = ConfigDict(extra="forbid")
    meeting_id: ExternalID = Field(alias="meetingId")
    started_at: AwareDatetime = Field(alias="startedAt")
    ended_at: AwareDatetime | None = Field(default=None, alias="endedAt")

    @model_validator(mode="after")
    def valid_link(self):
        if (self.meeting_id == "*" or not self.meeting_id.isprintable()
                or (self.ended_at is not None and self.ended_at < self.started_at)):
            raise ValueError("Meeting link requires an actual meeting identity and ordered timestamps")
        return self


class Selector(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: SelectorKind
    ids: list[ExternalID] = Field(min_length=1, max_length=500)
    meeting_links: dict[ExternalID, MeetingLink] | None = Field(default=None, alias="meetingLinks")

    @model_validator(mode="after")
    def explicit_ids(self):
        if len(set(self.ids)) != len(self.ids) or any(key == "*" or not key.isprintable() for key in self.ids):
            raise ValueError("Scope requires distinct explicit identifiers")
        if self.meeting_links is not None:
            targets = {link.meeting_id for link in self.meeting_links.values()}
            if (self.kind != "MINUTES" or not self.meeting_links or not self.meeting_links.keys() <= set(self.ids)
                    or len(targets) != len(self.meeting_links)):
                raise ValueError("Meeting links require explicit Minutes IDs and distinct meeting identities")
        return self


@dataclass(frozen=True)
class CaptureScope:
    id: UUID
    connection_id: UUID
    provider: Provider
    tenant: str
    credential_ref: str
    space_id: UUID
    parent_id: UUID | None
    selector: Selector
    starts_at: datetime
    ends_at: datetime | None
    connection_revision: int
    revision: int

    def allows(self, matched_id: str, kind: ArtifactKind, observed_at: datetime) -> bool:
        return (matched_id in self.selector.ids and kind in ARTIFACT_KINDS[self.selector.kind]
                and observed_at.utcoffset() is not None and observed_at >= self.starts_at
                and (self.ends_at is None or observed_at <= self.ends_at))


@dataclass(frozen=True)
class FileInfo:
    size: int
    sha256: str
    mime: str
    locator: dict[str, Any]


@dataclass(frozen=True)
class MessageInfo:
    conversation_key: str
    conversation_kind: str
    message_key: str
    sender_key: str
    sent_at: datetime


@dataclass(frozen=True)
class MeetingInfo:
    key: str
    subject: str
    started_at: datetime
    ended_at: datetime | None = None
    organizer_key: str | None = None


def linked_meeting(scope: CaptureScope, minutes: str, title: str, started_at: datetime,
                   ended_at: datetime | None = None) -> MeetingInfo:
    link = (scope.selector.meeting_links or {}).get(minutes)
    if link is None:
        return MeetingInfo(minutes, title, started_at, ended_at)
    return MeetingInfo(link.meeting_id, title, link.started_at, link.ended_at)


@dataclass(frozen=True)
class TimedSegment:
    start_ms: int
    end_ms: int
    text: str
    speaker_key: str | None = None


@dataclass(frozen=True)
class Artifact:
    key: str
    revision: str
    kind: ArtifactKind
    selector_id: str
    source_time: datetime
    title: str
    state: Literal["AVAILABLE", "WAITING_SOURCE", "NOT_GENERATED", "BLOCKED", "RECALLED", "REMOVED", "REVOKED"]
    source_locator: dict[str, Any]
    modified_at: datetime | None = None
    body: str | None = None
    file: FileInfo | None = None
    reason: str | None = None
    provider_request_id: str | None = None
    message: MessageInfo | None = None
    attachment_of: str | None = None
    meeting: MeetingInfo | None = None
    transcript: tuple[TimedSegment, ...] = ()


@dataclass(frozen=True)
class CapturePage:
    artifacts: tuple[Artifact, ...]
    checkpoint: dict[str, Any]
    more: bool = False


class SourceAdapter(Protocol):
    def discover(self, scope: CaptureScope, start: datetime, end: datetime, checkpoint: dict | None) -> CapturePage: ...

    def refresh(self, scope: CaptureScope, key: str, revision: str, kind: ArtifactKind, locator: dict) -> Artifact: ...

    def read_file(self, scope: CaptureScope, artifact: Artifact) -> AbstractContextManager[Iterator[bytes]]: ...
