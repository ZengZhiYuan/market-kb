from collections.abc import Mapping
from tempfile import TemporaryFile
from typing import NamedTuple
from unicodedata import normalize
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb

from app.audit import append_audit
from app.ingest import EXTERNAL_STATES, Observation, Run, advance_run_if_done, lock_scope_for_run, observe_source, run_record, scope_is_current
from app.object_storage import ObjectStore, StorageError
from app.outbox import ERROR_CODE, OutboxTask, PermanentTaskError, RetryableTaskError, enqueue
from app.source_contract import Artifact, CaptureScope, SourceAdapter
from app.source_scopes import load_scope
from app.upload_validation import FORMATS, InvalidUpload, validate_bytes
from app.uploads import MAX_SIZE
from app.web_auth import AuthError


class CaptureItem(NamedTuple):
    id: UUID
    source_id: UUID
    key: str
    revision: str
    kind: str
    locator: dict
    state: str


class StagedBlob(NamedTuple):
    bucket: str
    key: str
    sha256: str
    size: int
    mime: str


def fetch_and_verify(scope: CaptureScope, entry: Artifact, adapter: SourceAdapter, storage: ObjectStore | None, source_id: UUID) -> StagedBlob | None:
    declaration = entry.file
    if declaration is None:
        return None
    if storage is None:
        raise RetryableTaskError("INGEST_OSS_NOT_CONFIGURED")
    if not 0 < declaration.size <= MAX_SIZE or declaration.mime not in FORMATS:
        raise PermanentTaskError("INGEST_FILE_DECLARATION_INVALID")
    if len(declaration.sha256) != 64 or any(character not in "0123456789abcdef" for character in declaration.sha256):
        raise PermanentTaskError("INGEST_FILE_DECLARATION_INVALID")
    key = f"final/ingest/{scope.connection_id}/{source_id}/{declaration.sha256}"
    with TemporaryFile() as file:
        with adapter.read_file(scope, entry) as source:
            validate_bytes(source, file, declaration.size, declaration.sha256, declaration.mime)
        storage.put(key, file, declaration.mime, declaration.size)
    with storage.open(storage.bucket, key) as original, TemporaryFile() as verify:
        validate_bytes(original, verify, declaration.size, declaration.sha256, declaration.mime)
    return StagedBlob(storage.bucket, key, declaration.sha256, declaration.size, declaration.mime)


def persist_blob(connection: Connection, blob: StagedBlob | None) -> UUID | None:
    if blob is None:
        return None
    inserted = connection.execute(
        """INSERT INTO public.kb_blob (bucket,object_key,sha256,size_bytes,content_type) VALUES (%s,%s,%s,%s,%s)
           ON CONFLICT (bucket,object_key) DO NOTHING RETURNING id""", tuple(blob),
    ).fetchone()
    if inserted is not None:
        return inserted[0]
    ref, digest, length, mime = connection.execute(
        """SELECT id,sha256,size_bytes,content_type FROM public.kb_blob WHERE bucket=%s AND object_key=%s FOR UPDATE""",
        (blob.bucket, blob.key),
    ).fetchone()
    if (digest, length, mime) != (blob.sha256, blob.size, blob.mime):
        raise PermanentTaskError("INGEST_OBJECT_FINGERPRINT_CONFLICT")
    return ref


def attach_metadata(connection: Connection, scope: CaptureScope, entry: Artifact, source: UUID) -> tuple[UUID | None, UUID | None]:
    meeting, parent_message = None, None
    if entry.message is not None:
        detail = entry.message
        if entry.kind != "CHAT_MESSAGE" or detail.sent_at.utcoffset() is None or not all(
            field and field.isprintable() for field in (detail.conversation_key, detail.conversation_kind, detail.message_key, detail.sender_key)
        ):
            raise PermanentTaskError("INGEST_MESSAGE_METADATA_INVALID")
        conversation, = connection.execute(
            """INSERT INTO public.kb_conversation (connection_id,external_conversation_id,kind) VALUES (%s,%s,%s)
               ON CONFLICT (connection_id,external_conversation_id) DO UPDATE SET kind=excluded.kind RETURNING id""",
            (scope.connection_id, detail.conversation_key, detail.conversation_kind),
        ).fetchone()
        linked = connection.execute("""INSERT INTO public.kb_message (source_object_id,conversation_id,external_message_id,sender_external_key,sent_at)
                                      VALUES (%s,%s,%s,%s,%s) ON CONFLICT (source_object_id) DO NOTHING RETURNING source_object_id""",
                                    (source, conversation, detail.message_key, detail.sender_key, detail.sent_at)).fetchone()
        if linked is None:
            existing = connection.execute("""SELECT conversation_id,external_message_id,sender_external_key,sent_at
                                              FROM public.kb_message WHERE source_object_id=%s""", (source,)).fetchone()
            if existing != (conversation, detail.message_key, detail.sender_key, detail.sent_at):
                raise PermanentTaskError("INGEST_MESSAGE_IDENTITY_CONFLICT")
    elif entry.kind == "CHAT_MESSAGE":
        raise PermanentTaskError("INGEST_MESSAGE_METADATA_REQUIRED")
    if entry.kind == "CHAT_ATTACHMENT":
        if not entry.attachment_of:
            raise PermanentTaskError("INGEST_ATTACHMENT_PARENT_REQUIRED")
        row = connection.execute(
            """SELECT o.id FROM public.source_object o JOIN public.kb_message m ON o.id=m.source_object_id
               WHERE o.connection_id=%s AND o.scope_id=%s AND o.kind='CHAT_MESSAGE' AND o.external_key=%s AND o.source_state='ACTIVE'""",
            (scope.connection_id, scope.id, entry.attachment_of),
        ).fetchone()
        if row is None:
            raise RetryableTaskError("INGEST_ATTACHMENT_PARENT_UNAVAILABLE")
        parent_message = row[0]
    if entry.kind.startswith("MEETING_"):
        detail = entry.meeting
        if detail is None or not detail.key or not detail.key.isprintable() or len(detail.key) > 256 or not detail.subject.strip() or detail.started_at.utcoffset() is None:
            raise PermanentTaskError("INGEST_MEETING_METADATA_REQUIRED")
        if detail.ended_at is not None and (detail.ended_at.utcoffset() is None or detail.ended_at < detail.started_at):
            raise PermanentTaskError("INGEST_MEETING_WINDOW_INVALID")
        meeting, = connection.execute(
            """INSERT INTO public.kb_meeting (connection_id,external_meeting_key,subject,organizer_external_key,started_at,ended_at)
               VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (connection_id,external_meeting_key) DO UPDATE
               SET ended_at=coalesce(excluded.ended_at,kb_meeting.ended_at) RETURNING id""",
            (scope.connection_id, detail.key, detail.subject, detail.organizer_key, detail.started_at, detail.ended_at),
        ).fetchone()
        actual, = connection.execute("SELECT started_at FROM public.kb_meeting WHERE id=%s", (meeting,)).fetchone()
        if actual != detail.started_at:
            raise PermanentTaskError("INGEST_MEETING_INSTANCE_CONFLICT")
    return meeting, parent_message


def version_matches(connection: Connection, item: UUID, version: UUID, body: str | None, blob: StagedBlob | None, entry: Artifact) -> bool:
    saved = connection.execute(
        """SELECT v.body_text,b.bucket,b.object_key,b.sha256,b.size_bytes,b.content_type FROM public.kb_version v
           LEFT JOIN public.kb_blob b ON v.blob_id=b.id WHERE v.item_id=%s AND v.id=%s""", (item, version),
    ).fetchone()
    segments = connection.execute(
        "SELECT start_ms,end_ms,body_text,speaker_external_key FROM public.kb_transcript_segment WHERE version_id=%s ORDER BY segment_no",
        (version,),
    ).fetchall()
    return saved == (body, *(blob or (None,) * 5)) and segments == [tuple(segment) for segment in normalized_segments(entry)]


def normalized_segments(entry: Artifact):
    return [(segment.start_ms, segment.end_ms, segment.text, segment.speaker_key) for segment in entry.transcript]


def store_version(connection: Connection, scope: CaptureScope, capture: CaptureItem, entry: Artifact, blob: StagedBlob | None, trace: str) -> tuple[UUID, UUID]:
    meeting, parent_message = attach_metadata(connection, scope, entry, capture.source_id)
    normalized = normalize("NFC", entry.title.strip())
    item_row = connection.execute(
        """INSERT INTO public.kb_item (space_id,parent_id,title,name_key,kind,access_mode,source_object_id,meeting_id,message_source_object_id)
           VALUES (%s,%s,%s,%s,%s,'SOURCE',%s,%s,%s) ON CONFLICT (space_id,source_object_id) DO NOTHING RETURNING id,state""",
        (scope.space_id, scope.parent_id, normalized, normalized.casefold(), entry.kind, capture.source_id, meeting, parent_message),
    ).fetchone()
    if item_row is None:
        item_row = connection.execute("SELECT id,state FROM public.kb_item WHERE space_id=%s AND source_object_id=%s FOR NO KEY UPDATE",
                                      (scope.space_id, capture.source_id)).fetchone()
    item, state = item_row
    if state in {"TRASHED", "PURGING", "PURGED"}:
        raise PermanentTaskError("INGEST_ITEM_NOT_ARCHIVABLE")
    previous = connection.execute("SELECT id FROM public.kb_version WHERE item_id=%s AND source_revision_key=%s", (item, capture.revision)).fetchone()
    if previous is not None:
        if not version_matches(connection, item, previous[0], entry.body, blob, entry):
            raise PermanentTaskError("INGEST_SOURCE_REVISION_CONTENT_CHANGED")
        return item, previous[0]
    stored_blob = persist_blob(connection, blob)
    version, = connection.execute(
        """INSERT INTO public.kb_version (item_id,version_no,blob_id,body_text,source_revision_key,content_at)
           SELECT %s,coalesce(max(version_no),0)+1,%s,%s,%s,%s FROM public.kb_version WHERE item_id=%s RETURNING id""",
        (item, stored_blob, entry.body, capture.revision, entry.source_time, item),
    ).fetchone()
    if entry.transcript:
        with connection.cursor() as cursor:
            cursor.executemany(
                """INSERT INTO public.kb_transcript_segment (version_id,segment_no,start_ms,end_ms,body_text,speaker_external_key)
                   VALUES (%s,%s,%s,%s,%s,%s)""", [(version, index, *fields) for index, fields in enumerate(normalized_segments(entry))],
            )
    enqueue(connection, event_type="ITEM_VERSION_STORED", aggregate_id=item, dedupe_key=f"version:{version}", trace_id=trace,
            payload={"itemId": str(item), "versionId": str(version), "released": False})
    return item, version


def finish_capture(connection: Connection, task: OutboxTask, run: Run, *, state: str, reason: str | None,
                   item: UUID | None = None, version: UUID | None = None, phase: str = "ARCHIVE") -> None:
    connection.execute(
        """UPDATE public.ingest_item SET state=%s,error_code=%s,item_id=%s,version_id=%s,phase=%s,
                   attempt_count=greatest(attempt_count,%s),next_retry_at=NULL,updated_at=clock_timestamp()
           WHERE id=%s AND state='PENDING'""", (state, reason, item, version, phase, task.attempt_count, task.aggregate_id),
    )
    append_audit(connection, actor_kind="SYSTEM", resource_id=task.aggregate_id, version_id=version, action="INGEST_ARCHIVE",
                 result=state, reason_code=reason, trace_id=task.trace_id, details={"runId": str(run.id), "phase": phase})
    advance_run_if_done(connection, run.id)


def validate_entry(entry: Artifact, scope: CaptureScope, capture: CaptureItem, run: Run) -> None:
    if (entry.key, entry.kind, entry.revision, entry.selector_id) != (capture.key, capture.kind, capture.revision, capture.locator["selectorId"]):
        raise PermanentTaskError("INGEST_SOURCE_REVISION_CHANGED")
    if not scope.allows(entry.selector_id, entry.kind, entry.source_time) or not run.start <= entry.source_time <= run.end:
        raise PermanentTaskError("INGEST_ARTIFACT_OUTSIDE_SCOPE")
    if not entry.title.strip() or not entry.title.strip().isprintable() or len(entry.title) > 512:
        raise PermanentTaskError("INGEST_SOURCE_TITLE_INVALID")
    if entry.state == "AVAILABLE" and entry.body is None and entry.file is None and not entry.transcript:
        raise PermanentTaskError("INGEST_SOURCE_CONTENT_MISSING")
    if any(not 0 <= segment.start_ms <= segment.end_ms or "\0" in segment.text for segment in entry.transcript):
        raise PermanentTaskError("INGEST_TRANSCRIPT_SEGMENT_INVALID")
    if entry.body is not None and "\0" in entry.body:
        raise PermanentTaskError("INGEST_TEXT_INVALID")


def archive_item(connection: Connection, task: OutboxTask, adapters: Mapping[str, SourceAdapter], storage: ObjectStore | None) -> None:
    run = run_record(connection, UUID(task.payload["runId"]))
    if run is None:
        raise PermanentTaskError("INGEST_RUN_NOT_FOUND")
    row = connection.execute(
        """SELECT id,source_object_id,discovered_key,source_revision_key,artifact_kind,source_locator,state
           FROM public.ingest_item WHERE id=%s AND run_id=%s AND acquisition_mode='API'""", (task.aggregate_id, run.id),
    ).fetchone()
    if row is None:
        raise PermanentTaskError("INGEST_ARTIFACT_NOT_FOUND")
    capture = CaptureItem(*row)
    if capture.state != "PENDING":
        return
    try:
        scope = load_scope(connection, run.scope_id, task.trace_id)
        if not scope_is_current(scope, run) or run.state == "FAILED":
            raise PermanentTaskError("INGEST_SCOPE_CHANGED")
        adapter = adapters.get(scope.provider)
        if adapter is None:
            raise PermanentTaskError("INGEST_ADAPTER_NOT_CONFIGURED")
        entry = adapter.refresh(scope, capture.key, capture.revision, capture.kind, capture.locator["locator"])
        original_revision = capture.revision
        if original_revision.startswith("pending:") and entry.state == "AVAILABLE":
            if not entry.revision or entry.revision.startswith("pending:") or not entry.revision.isprintable() or len(entry.revision) > 256:
                raise PermanentTaskError("INGEST_SOURCE_REVISION_UNVERIFIED")
            capture = capture._replace(revision=entry.revision)
        validate_entry(entry, scope, capture, run)
        blob = fetch_and_verify(scope, entry, adapter, storage, capture.source_id) if entry.state == "AVAILABLE" else None
        scope = lock_scope_for_run(connection, scope.id, task.trace_id)
        if not scope_is_current(scope, run):
            raise PermanentTaskError("INGEST_SCOPE_CHANGED")
        _, observation = observe_source(connection, scope, entry)
        if observation != Observation.CURRENT:
            raise PermanentTaskError("INGEST_SOURCE_OBSERVATION_SUPERSEDED")
        if entry.state in EXTERNAL_STATES:
            finish_capture(connection, task, run, state="BLOCKED", reason=f"INGEST_SOURCE_{entry.state}")
        elif entry.state != "AVAILABLE":
            code = entry.reason if entry.reason and ERROR_CODE.fullmatch(entry.reason) else "INGEST_SOURCE_UNAVAILABLE"
            finish_capture(connection, task, run, state=entry.state, reason=code)
        else:
            with connection.transaction():
                if capture.revision != original_revision:
                    duplicate = connection.execute(
                        """SELECT item_id,version_id,state FROM public.ingest_item WHERE run_id=%s AND discovered_key=%s
                           AND artifact_kind=%s AND source_revision_key=%s AND id<>%s""",
                        (run.id, capture.key, capture.kind, capture.revision, capture.id),
                    ).fetchone()
                    if duplicate is not None:
                        if duplicate[2] != "STORED":
                            raise PermanentTaskError("INGEST_ARTIFACT_RETRY_ALREADY_EXISTS")
                        finish_capture(connection, task, run, state="STORED", reason=None, item=duplicate[0], version=duplicate[1], phase="RESOLVED_EXISTING")
                        return
                    connection.execute("UPDATE public.ingest_item SET source_revision_key=%s WHERE id=%s", (capture.revision, capture.id))
                item, version = store_version(connection, scope, capture, entry, blob, task.trace_id)
            finish_capture(connection, task, run, state="STORED", reason=None, item=item, version=version)
    except AuthError as error:
        finish_capture(connection, task, run, state="BLOCKED", reason=error.reason, phase="AUTHORIZATION")
    except InvalidUpload as error:
        finish_capture(connection, task, run, state="FAILED", reason=error.code, phase="VERIFY")
    except StorageError as error:
        if error.retryable:
            raise RetryableTaskError(error.code) from None
        finish_capture(connection, task, run, state="FAILED", reason=error.code, phase="STORE")
    except PermanentTaskError as error:
        finish_capture(connection, task, run, state="FAILED", reason=error.code)
