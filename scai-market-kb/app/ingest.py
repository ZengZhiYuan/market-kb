import json
from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import Literal, NamedTuple
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import Field

from app.audit import append_audit
from app.outbox import ERROR_CODE, OutboxTask, PermanentTaskError, enqueue
from app.source_contract import Artifact, CapturePage, CaptureScope, SourceAdapter
from app.source_scopes import ConfigModel, load_scope, source_invalid, source_missing
from app.web_auth import AuthError


DISCOVER = "INGEST_DISCOVER"
ARCHIVE = "INGEST_ARCHIVE"
MAX_PAGE_ITEMS = 1000
MAX_CHECKPOINT_BYTES = 8192
EXTERNAL_STATES = {"RECALLED", "REMOVED", "REVOKED"}
FAILED_INCREMENTAL_CHECKPOINTS = """
    SELECT DISTINCT ON (r.scope_id) r.scope_id,r.id,r.error_code,r.trace_id,r.window_start,r.window_end
    FROM public.ingest_run r
    WHERE r.scope_id=ANY(%s::uuid[]) AND r.kind='INCREMENTAL' AND r.state='FAILED'
      AND r.error_code IS NOT NULL AND r.window_start IS NOT NULL AND r.window_end IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM public.ingest_run replay WHERE replay.scope_id=r.scope_id AND replay.kind='INCREMENTAL'
            AND replay.discovery_finished_at>=coalesce(r.finished_at,r.started_at,'-infinity'::timestamptz)
            AND replay.cursor_after @> '{"complete":true}'::jsonb
            AND replay.window_start<=r.window_start AND replay.window_end>=r.window_end
      )
    ORDER BY r.scope_id,r.finished_at NULLS LAST,r.id
"""


class Observation(StrEnum):
    CURRENT = "CURRENT"
    OLD = "OLD"
    OTHER_SCOPE = "OTHER_SCOPE"


class IncrementalCheckpointPaused(RuntimeError):
    def __init__(self, run_id: UUID):
        super().__init__("INGEST_INCREMENTAL_REPLAY_REQUIRED")
        self.run_id = run_id


class RunRequest(ConfigModel):
    kind: Literal["BACKFILL", "INCREMENTAL"]
    start: datetime = Field(alias="from")
    end: datetime = Field(alias="to")


class Run(NamedTuple):
    id: UUID
    scope_id: UUID
    kind: str
    state: str
    start: datetime
    end: datetime
    cursor_before: dict | None
    cursor_after: dict | None
    trace: str
    scope_revision: int
    connection_revision: int
    discovery_finished_at: datetime | None


def run_record(connection: Connection, identity: UUID) -> Run | None:
    row = connection.execute(
        """SELECT id,scope_id,kind,state,window_start,window_end,cursor_before,cursor_after,trace_id,
                  scope_revision,connection_revision,discovery_finished_at FROM public.ingest_run WHERE id=%s""", (identity,),
    ).fetchone()
    return Run(*row) if row else None


def validate_window(scope: CaptureScope, spec: RunRequest, trace: str) -> None:
    if scope.provider in {"DINGTALK_MEETING", "FEISHU_MEETING"} and scope.selector.kind != "MINUTES":
        raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "SOURCE_CAPTURE_SELECTOR_UNSUPPORTED", trace,
                        public_message="当前自动采集需要明确的听记或妙记 ID。已批准导出的产物可走授权导入。")
    if spec.start.utcoffset() is None or spec.end.utcoffset() is None or spec.end < spec.start:
        raise source_invalid(trace, "INGEST_WINDOW_INVALID")
    if spec.start < scope.starts_at or (scope.ends_at is not None and spec.end > scope.ends_at):
        raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "INGEST_WINDOW_OUTSIDE_SCOPE", trace)


def lock_scope_for_run(connection: Connection, identity: UUID, trace: str) -> CaptureScope:
    parent = connection.execute("SELECT connection_id FROM public.source_scope WHERE id=%s", (identity,)).fetchone()
    if parent is None:
        raise source_missing(trace, "SOURCE_SCOPE_NOT_FOUND")
    connection.execute("SELECT id FROM public.source_connection WHERE id=%s FOR SHARE", (parent[0],)).fetchone()
    connection.execute("SELECT id FROM public.source_scope WHERE id=%s FOR NO KEY UPDATE", (identity,)).fetchone()
    return load_scope(connection, identity, trace)


def begin_run(connection: Connection, scope: CaptureScope, spec: RunRequest, user: UUID | None, trace: str,
              *, allow_checkpoint_replay: bool = True) -> UUID:
    if scope.credential_ref.startswith("employee:"):
        raise AuthError(403, "ACTION_FORBIDDEN", "DWS_EMPLOYEE_SELECTION_REQUIRED", trace,
                        public_message="员工授权仅可在钉钉工作台按选中内容归档。")
    validate_window(scope, spec, trace)
    reconcile_scope(connection, scope.id)
    if connection.execute("SELECT 1 FROM public.ingest_run WHERE scope_id=%s AND state IN ('QUEUED','RUNNING') LIMIT 1", (scope.id,)).fetchone():
        raise AuthError(409, "ITEM_STATE_CONFLICT", "INGEST_SCOPE_ALREADY_RUNNING", trace)
    if spec.kind == "INCREMENTAL":
        failed = connection.execute(FAILED_INCREMENTAL_CHECKPOINTS, ([scope.id],)).fetchone()
        if failed is not None:
            _, failed_run, _, _, failed_start, failed_end = failed
            if not allow_checkpoint_replay:
                raise IncrementalCheckpointPaused(failed_run)
            if not (spec.start <= failed_start and spec.end >= failed_end):
                raise AuthError(409, "ITEM_STATE_CONFLICT", "INGEST_INCREMENTAL_REPLAY_REQUIRED", trace,
                                public_message="该范围有未完成的增量窗口，请先补跑失败的时间范围。")
    checkpoint, = connection.execute("SELECT cursor FROM public.source_scope WHERE id=%s", (scope.id,)).fetchone()
    run, = connection.execute(
        """INSERT INTO public.ingest_run (scope_id,kind,window_start,window_end,cursor_before,requested_by,trace_id,scope_revision,connection_revision)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (scope.id, spec.kind, spec.start, spec.end, Jsonb(checkpoint) if spec.kind == "INCREMENTAL" and checkpoint is not None else None,
         user, trace, scope.revision, scope.connection_revision),
    ).fetchone()
    queue_page(connection, run, 0, trace)
    return run


def queue_page(connection: Connection, run: UUID, number: int, trace: str) -> None:
    enqueue(connection, event_type=DISCOVER, aggregate_id=run, dedupe_key=f"ingest-discover:{run}:{number}",
            trace_id=trace, payload={"page": number})


def scope_is_current(scope: CaptureScope, run: Run) -> bool:
    return (scope.revision, scope.connection_revision) == (run.scope_revision, run.connection_revision)


def fail_run(connection: Connection, run: Run, reason: str, trace: str) -> None:
    changed = connection.execute(
        """UPDATE public.ingest_run SET state='FAILED',error_code=%s,finished_at=clock_timestamp()
           WHERE id=%s AND state IN ('QUEUED','RUNNING') RETURNING id""", (reason, run.id),
    ).fetchone()
    if changed is not None:
        append_audit(connection, actor_kind="SYSTEM", resource_id=run.id, action="INGEST_RUN", result="FAILED", reason_code=reason, trace_id=trace)


def advance_run_if_done(connection: Connection, run: UUID) -> bool:
    return connection.execute(
        """UPDATE public.ingest_run r SET state=CASE WHEN EXISTS(SELECT FROM public.ingest_item a WHERE a.run_id=r.id AND a.state<>'STORED')
                         THEN 'NEEDS_ATTENTION' ELSE 'COMPLETED' END,finished_at=clock_timestamp()
           WHERE r.id=%s AND (r.state='RUNNING' OR (r.kind='IMPORT' AND r.state='NEEDS_ATTENTION')) AND r.discovery_finished_at IS NOT NULL
             AND NOT EXISTS (SELECT FROM public.ingest_item a WHERE a.run_id=r.id AND a.state='PENDING')
           RETURNING id""", (run,),
    ).fetchone() is not None


def reconcile_scope(connection: Connection, identity: UUID) -> int:
    failed_discovery = connection.execute(
        """SELECT r.id,e.error_code,e.trace_id FROM public.ingest_run r
           JOIN LATERAL (SELECT state,error_code,trace_id FROM public.outbox_event e
                         WHERE e.aggregate_id=r.id AND e.event_type='INGEST_DISCOVER' ORDER BY e.created_at DESC,e.id DESC LIMIT 1) e ON true
           WHERE r.scope_id=%s AND r.state IN ('QUEUED','RUNNING') AND e.state='FAILED'""", (identity,),
    ).fetchall()
    for key, code, trace in failed_discovery:
        failed = run_record(connection, key)
        fail_run(connection, failed, code or "INGEST_DISCOVERY_FAILED", trace)
    records = connection.execute(
        """WITH failed AS (
             SELECT a.id,a.run_id,e.error_code,e.attempt_count FROM public.ingest_item a JOIN public.ingest_run r ON a.run_id=r.id
             JOIN LATERAL (SELECT state,error_code,attempt_count FROM public.outbox_event e
                           WHERE e.aggregate_id=a.id AND e.event_type='INGEST_ARCHIVE' ORDER BY e.created_at DESC,e.id DESC LIMIT 1) e ON true
             WHERE r.scope_id=%s AND a.state='PENDING' AND a.acquisition_mode='API' AND e.state='FAILED'
           ) UPDATE public.ingest_item a SET state='FAILED',phase='ARCHIVE',error_code=coalesce(f.error_code,'INGEST_ARCHIVE_FAILED'),
                     attempt_count=greatest(a.attempt_count,f.attempt_count),next_retry_at=NULL,updated_at=clock_timestamp()
             FROM failed f WHERE a.id=f.id AND a.state='PENDING' RETURNING a.run_id""", (identity,),
    ).fetchall()
    for run in {row[0] for row in records}:
        advance_run_if_done(connection, run)
    return len(failed_discovery) + len(records)


def validate_page(page: CapturePage, scope: CaptureScope, run: Run, checkpoint: dict | None) -> None:
    if (not isinstance(page.checkpoint, dict) or len(page.artifacts) > MAX_PAGE_ITEMS
            or len(json.dumps(page.checkpoint, allow_nan=False).encode()) > MAX_CHECKPOINT_BYTES):
        raise PermanentTaskError("INGEST_PAGE_INVALID")
    if page.more and checkpoint == page.checkpoint:
        raise PermanentTaskError("INGEST_CURSOR_NOT_ADVANCING")
    for entry in page.artifacts:
        if not scope.allows(entry.selector_id, entry.kind, entry.source_time) or not run.start <= entry.source_time <= run.end:
            raise PermanentTaskError("INGEST_ARTIFACT_OUTSIDE_SCOPE")
        if (not entry.key or not entry.key.isprintable() or len(entry.key) > 256 or not entry.revision
                or not entry.revision.isprintable() or len(entry.revision) > 256
                or len(json.dumps(entry.source_locator, allow_nan=False).encode()) > MAX_CHECKPOINT_BYTES
                or (entry.modified_at is not None and entry.modified_at.utcoffset() is None)):
            raise PermanentTaskError("INGEST_ARTIFACT_INVALID")


def observe_source(connection: Connection, scope: CaptureScope, entry: Artifact) -> tuple[UUID, Observation]:
    nominated = entry.state if entry.state in EXTERNAL_STATES else "ACTIVE"
    stamp = entry.modified_at or entry.source_time
    result = connection.execute(
        """INSERT INTO public.source_object (connection_id,scope_id,kind,external_key,source_state,source_updated_at)
           VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (connection_id,kind,external_key) DO NOTHING RETURNING id""",
        (scope.connection_id, scope.id, entry.kind, entry.key, nominated, stamp),
    ).fetchone()
    if result is not None:
        return result[0], Observation.CURRENT
    key, owner, state, observed = connection.execute(
        """SELECT id,scope_id,source_state,source_updated_at FROM public.source_object
           WHERE connection_id=%s AND kind=%s AND external_key=%s FOR NO KEY UPDATE""", (scope.connection_id, entry.kind, entry.key),
    ).fetchone()
    if owner != scope.id:
        return key, Observation.OTHER_SCOPE
    if state != "ACTIVE" and nominated == "ACTIVE":
        return key, Observation.OLD
    if observed is not None and observed > stamp:
        return key, Observation.CURRENT if (state, nominated) == ("ACTIVE", "ACTIVE") else Observation.OLD
    connection.execute("UPDATE public.source_object SET source_state=%s,source_updated_at=%s,last_seen_at=clock_timestamp() WHERE id=%s",
                       (nominated, stamp, key))
    return key, Observation.CURRENT


def store_discovery(connection: Connection, run: Run, scope: CaptureScope, entry: Artifact) -> None:
    source, observed = observe_source(connection, scope, entry)
    code = None
    if observed == Observation.OTHER_SCOPE:
        state, source, code = "BLOCKED", None, "INGEST_SOURCE_SCOPE_CONFLICT"
    elif observed == Observation.OLD:
        existing = connection.execute(
            """SELECT v.item_id,v.id FROM public.kb_version v JOIN public.kb_item i ON i.id=v.item_id
               WHERE i.source_object_id=%s AND i.space_id=%s AND v.source_revision_key=%s""",
            (source, scope.space_id, entry.revision),
        ).fetchone()
        if existing is None:
            state, code = "BLOCKED", "INGEST_SOURCE_OBSERVATION_SUPERSEDED"
        else:
            state = "STORED"
    elif entry.state in EXTERNAL_STATES:
        state, code = "BLOCKED", f"INGEST_SOURCE_{entry.state}"
    else:
        state = "PENDING" if entry.state == "AVAILABLE" else entry.state
        if state != "PENDING":
            code = entry.reason if entry.reason and ERROR_CODE.fullmatch(entry.reason) else "INGEST_SOURCE_UNAVAILABLE"
    item_id, version_id = existing if observed == Observation.OLD and state == "STORED" else (None, None)
    request_id = entry.provider_request_id
    if request_id is not None and (not request_id.isprintable() or len(request_id) > 128):
        request_id = None
    row = connection.execute(
        """INSERT INTO public.ingest_item (run_id,source_object_id,discovered_key,artifact_kind,source_revision_key,acquisition_mode,
                                             state,source_locator,observed_at,phase,item_id,version_id,error_code,provider_request_id)
           VALUES (%s,%s,%s,%s,%s,'API',%s,%s,%s,'DISCOVERY',%s,%s,%s,%s) ON CONFLICT ON CONSTRAINT ingest_item_artifact_unique
           DO NOTHING RETURNING id""",
        (run.id, source, entry.key, entry.kind, entry.revision, state, Jsonb({"selectorId": entry.selector_id, "locator": entry.source_locator}),
         entry.source_time, item_id, version_id, code, request_id),
    ).fetchone()
    if row is not None and state == "PENDING":
        ingest_id = row[0]
        enqueue(connection, event_type=ARCHIVE, aggregate_id=ingest_id, dedupe_key=f"ingest-archive:{ingest_id}:0", trace_id=run.trace,
                payload={"runId": str(run.id)})


def discover_page(connection: Connection, task: OutboxTask, adapters: Mapping[str, SourceAdapter]) -> None:
    run = run_record(connection, task.aggregate_id)
    if run is None:
        raise PermanentTaskError("INGEST_RUN_NOT_FOUND")
    if run.state not in {"QUEUED", "RUNNING"} or run.discovery_finished_at is not None:
        return
    try:
        scope = load_scope(connection, run.scope_id, task.trace_id)
    except AuthError as error:
        fail_run(connection, run, error.reason, task.trace_id)
        return
    if not scope_is_current(scope, run):
        fail_run(connection, run, "INGEST_SCOPE_CHANGED", task.trace_id)
        return
    adapter = adapters.get(scope.provider)
    if adapter is None:
        fail_run(connection, run, "INGEST_ADAPTER_NOT_CONFIGURED", task.trace_id)
        return
    checkpoint = run.cursor_after if run.cursor_after is not None else run.cursor_before
    try:
        found = adapter.discover(scope, run.start, run.end, checkpoint)
        validate_page(found, scope, run, checkpoint)
    except PermanentTaskError as error:
        fail_run(connection, run, error.code, task.trace_id)
        return
    try:
        checkpoint_scope = lock_scope_for_run(connection, scope.id, task.trace_id)
    except AuthError as error:
        fail_run(connection, run, error.reason, task.trace_id)
        return
    if not scope_is_current(checkpoint_scope, run):
        fail_run(connection, run, "INGEST_SCOPE_CHANGED", task.trace_id)
        return
    for item in found.artifacts:
        store_discovery(connection, run, scope, item)
    cursor = Jsonb(found.checkpoint)
    connection.execute(
        """UPDATE public.ingest_run SET state='RUNNING',started_at=coalesce(started_at,clock_timestamp()),
                  cursor_after=%s,discovery_finished_at=CASE WHEN %s THEN NULL ELSE clock_timestamp() END,
                  attempt_count=greatest(attempt_count,%s),error_code=NULL WHERE id=%s""",
        (cursor, found.more, task.attempt_count, run.id),
    )
    if found.more:
        queue_page(connection, run.id, task.payload["page"] + 1, run.trace)
    else:
        connection.execute("UPDATE public.source_scope SET cursor=CASE WHEN %s THEN %s ELSE cursor END,last_success_at=clock_timestamp() WHERE id=%s",
                           (run.kind == "INCREMENTAL", cursor, scope.id))
        advance_run_if_done(connection, run.id)
    append_audit(connection, actor_kind="SYSTEM", space_id=scope.space_id, resource_id=run.id,
                 action="INGEST_DISCOVERY_PAGE", result="SUCCESS", trace_id=run.trace,
                 details={"page": task.payload["page"], "discovered": len(found.artifacts), "more": found.more})
