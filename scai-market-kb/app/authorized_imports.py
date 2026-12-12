from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import Field, StrictInt, StringConstraints, model_validator

from app.ingest import Observation, Run, advance_run_if_done, observe_source
from app.ingest_archive import CaptureItem, store_version, validate_entry
from app.outbox import PermanentTaskError
from app.policy_routes import validate_evidence
from app.source_contract import Artifact, ArtifactKind, CaptureScope, ExternalID, FileInfo, MeetingInfo, MessageInfo, TimedSegment
from app.source_scopes import ConfigModel, Proof, source_invalid
from app.upload_validation import FORMATS, MAX_JSON_BYTES
from app.web_auth import AuthError


class FileDeclaration(ConfigModel):
    size: StrictInt = Field(alias="sizeBytes", ge=1, le=1024 * 1024 * 1024)
    sha256: Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]
    mime: Annotated[str, StringConstraints(strict=True, max_length=120)] = Field(alias="contentType")


class ImportEntry(ConfigModel):
    key: ExternalID = Field(alias="sourceId")
    revision: ExternalID = Field(alias="sourceRevision")
    selector: ExternalID = Field(alias="selectorId")
    kind: ArtifactKind
    source_time: datetime = Field(alias="sourceTime")
    proof: Proof = Field(alias="authorizationRef")
    title: Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=255)]
    state: Literal["AVAILABLE", "WAITING_SOURCE", "NOT_GENERATED", "BLOCKED"] = "AVAILABLE"
    body: Annotated[str, StringConstraints(strict=True, max_length=2_000_000)] | None = Field(default=None, alias="bodyText")
    file: FileDeclaration | None = None
    message: MessageInfo | None = None
    meeting: MeetingInfo | None = None
    attachment_of: ExternalID | None = Field(default=None, alias="attachmentOf")
    transcript: list[TimedSegment] = Field(default_factory=list, max_length=10_000)

    @model_validator(mode="after")
    def valid_content(self):
        has_content = self.body is not None or self.file is not None or bool(self.transcript)
        if (self.state == "AVAILABLE") != has_content:
            raise ValueError("Only available records have archive content")
        if self.file is not None and (self.file.mime not in FORMATS or self.body is not None or self.transcript):
            raise ValueError("Register the original file and text artifacts separately")
        if self.file is not None and self.file.mime == "application/json" and self.file.size > MAX_JSON_BYTES:
            raise ValueError("导入的 JSON 原件最多支持 16 MiB。")
        return self


class ImportRequest(ConfigModel):
    items: list[ImportEntry] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_revisions(self):
        ids = {(entry.key, entry.kind, entry.revision) for entry in self.items}
        text_length = sum(len(entry.body or "") + sum(len(segment.text) for segment in entry.transcript) for entry in self.items)
        if len(ids) != len(self.items) or text_length > 2_000_000:
            raise ValueError("Import contains duplicate revisions or exceeds the inline text limit")
        return self


def build_entry(spec: ImportEntry) -> Artifact:
    file = FileInfo(spec.file.size, spec.file.sha256, spec.file.mime, {}) if spec.file is not None else None
    return Artifact(spec.key, spec.revision, spec.kind, spec.selector, spec.source_time, spec.title, spec.state, {}, body=spec.body,
                    file=file, message=spec.message, meeting=spec.meeting, attachment_of=spec.attachment_of, transcript=tuple(spec.transcript))


def reconstructed_export(locator: dict, scope: CaptureScope, trace: str) -> Artifact:
    payload = locator["export"]
    spec = ImportEntry.model_validate(payload)
    validate_meeting_export(scope, spec, trace)
    return build_entry(spec)


def validate_meeting_export(scope: CaptureScope, entry: ImportEntry, trace: str) -> None:
    if not entry.kind.startswith("MEETING_") or entry.state != "AVAILABLE":
        return
    meeting = entry.meeting
    if (meeting is None or meeting.started_at.utcoffset() is None
            or not scope.allows(entry.selector, entry.kind, meeting.started_at)
            or (meeting.ended_at is not None and (meeting.ended_at.utcoffset() is None or meeting.ended_at < meeting.started_at))):
        raise source_invalid(trace, "INGEST_EXPORT_MEETING_METADATA_INVALID")
    if scope.selector.kind == "MEETING_HOST":
        matches = meeting.organizer_key == entry.selector
    else:
        link = (scope.selector.meeting_links or {}).get(entry.selector)
        matches = (meeting.key == link.meeting_id and meeting.started_at == link.started_at) if link else meeting.key == entry.selector
    if not matches:
        raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "INGEST_EXPORT_MEETING_SCOPE_MISMATCH", trace)


def register_imports(connection: Connection, scope: CaptureScope, spec: ImportRequest, user: UUID, trace: str) -> dict:
    if scope.credential_ref.startswith("employee:"):
        raise AuthError(403, "ACTION_FORBIDDEN", "DWS_EMPLOYEE_SELECTION_REQUIRED", trace)
    for candidate in spec.items:
        validate_evidence(candidate.proof, trace)
        if not scope.allows(candidate.selector, candidate.kind, candidate.source_time) or not all(
            value.isprintable() for value in (candidate.key, candidate.revision, candidate.title)
        ):
            raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "INGEST_IMPORT_OUTSIDE_SCOPE", trace)
        validate_meeting_export(scope, candidate, trace)
    start = min(entry.source_time for entry in spec.items)
    end = max(entry.source_time for entry in spec.items)
    run_id, = connection.execute(
        """INSERT INTO ingest_run (scope_id,kind,state,window_start,window_end,requested_by,trace_id,scope_revision,
                                         connection_revision,started_at,discovery_finished_at)
           VALUES (%s,'IMPORT','NEEDS_ATTENTION',%s,%s,%s,%s,%s,%s,clock_timestamp(),clock_timestamp()) RETURNING id""",
        (scope.id, start, end, user, trace, scope.revision, scope.connection_revision),
    ).fetchone()
    run = Run(run_id, scope.id, "IMPORT", "NEEDS_ATTENTION", start, end, None, None, trace, scope.revision, scope.connection_revision, start)
    result = []
    for candidate in spec.items:
        entry = build_entry(candidate)
        source, observation = observe_source(connection, scope, entry)
        if observation != Observation.CURRENT:
            raise AuthError(409, "ITEM_STATE_CONFLICT", "INGEST_IMPORT_SOURCE_NOT_ACTIVE", trace)
        payload = candidate.model_dump(mode="json", by_alias=True, exclude={"body", "transcript"})
        locator = {"selectorId": candidate.selector, "export": payload}
        state = "PENDING" if candidate.state == "AVAILABLE" else candidate.state
        reason = None if state == "PENDING" else f"INGEST_IMPORT_{state}"
        capture, = connection.execute(
            """INSERT INTO ingest_item (run_id,source_object_id,discovered_key,artifact_kind,source_revision_key,acquisition_mode,
                                                state,source_locator,observed_at,phase,error_code)
               VALUES (%s,%s,%s,%s,%s,'AUTHORIZED_EXPORT',%s,%s,%s,'IMPORT',%s) RETURNING id""",
            (run_id, source, entry.key, entry.kind, entry.revision, state, Jsonb(locator), candidate.source_time, reason),
        ).fetchone()
        if state == "PENDING" and candidate.file is None:
            row = CaptureItem(capture, source, entry.key, entry.revision, entry.kind, locator, state)
            try:
                validate_entry(entry, scope, row, run)
                item, version = store_version(connection, scope, row, entry, None, trace)
            except PermanentTaskError as error:
                raise source_invalid(trace, error.code) from None
            connection.execute("UPDATE ingest_item SET state='STORED',item_id=%s,version_id=%s WHERE id=%s", (item, version, capture))
            state = "STORED"
        result.append({"importItemId": str(capture), "kind": entry.kind, "state": state})
    advance_run_if_done(connection, run_id)
    # A manual upload still needs bytes. Keep its import run open for completion.
    if all(entry["state"] != "PENDING" for entry in result):
        connection.execute("UPDATE ingest_run SET finished_at=coalesce(finished_at,clock_timestamp()) WHERE id=%s", (run_id,))
    return {"runId": str(run_id), "items": result}
