import json
import re
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Query, Request

from app.audit import append_audit
from app.authorized_imports import ImportRequest, register_imports
from app.catalog import CatalogRoute, folder_in_space, page, result
from app.dingtalk import DingTalkClient
from app.idempotency import complete_request, request_key_digest, reserve_request
from app.ingest import FAILED_INCREMENTAL_CHECKPOINTS, RunRequest, begin_run, lock_scope_for_run, run_record, validate_window
from app.ingest_ops import RetryRequest, retry_artifacts
from app.item_access import ItemAccess
from app.item_web_access import lock_item_web_actor, read_item_web_actor
from app.module_access import require_any_module, require_module
from app.policy_routes import expected_revision, key_digest, replay_response
from app.source_contract import CaptureScope
from app.source_maintenance import acknowledge_locked, validate_ack_reference
from app.source_scopes import (
    ConfigModel, check_config_revision, load_scope, require_system_admin, source_invalid, source_missing,
)
from app.space_access import list_accessible_spaces
from app.web_auth import SESSION_COOKIE, AuthError, auth_connection, digest_token


class AlertAck(ConfigModel):
    reference: str


def alert_request_key(request: Request, trace: str) -> str:
    key = request_key_digest(request)
    if key is None:
        raise source_invalid(trace, "INGEST_ALERT_ACK_KEY_INVALID")
    return key


def alert_replay_response(connection, slot, stored_trace: str, trace: str):
    row = connection.execute(
        """SELECT details -> 'response' FROM audit_event
           WHERE trace_id=%s AND actor_user_id=%s AND action=%s AND result IN ('SUCCESS','NO_CHANGE')""",
        (stored_trace, slot[0], slot[1]),
    ).fetchone()
    if row is None or not isinstance(row[0], dict):
        raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "INGEST_ALERT_IDEMPOTENCY_RESULT_MISSING", trace)
    return row[0]


def is_system_admin(connection, oauth, actor) -> bool:
    if oauth is None:
        return bool(actor.system_admin)
    return connection.execute("SELECT 1 FROM kb_system_admin WHERE user_id=%s", (actor.user_id,)).fetchone() is not None


def iso_or_none(value):
    return value.isoformat() if value is not None else None


def scope_submission(request: Request, oauth: DingTalkClient | None, identity: UUID, spec: RunRequest | ImportRequest, trace: str):
    fingerprint = [str(identity), spec.model_dump(mode="json")]
    revisions = None
    if oauth is None:
        values = request.headers.getlist("X-Source-Connection-Revision")
        if len(values) != 1 or not re.fullmatch(r"[0-9]{1,19}", values[0]) or int(values[0]) > 2**63 - 1:
            raise source_invalid(trace, "SOURCE_CONNECTION_REVISION_REQUIRED")
        revisions = (expected_revision(request, trace), int(values[0]))
        fingerprint.append(revisions)
    return revisions, digest_token(json.dumps(fingerprint, sort_keys=True))


def check_scope_submission(scope: CaptureScope, revisions: tuple[int, int] | None, trace: str) -> None:
    if revisions is not None:
        check_config_revision(scope.revision, revisions[0], trace)
        check_config_revision(scope.connection_revision, revisions[1], trace)


def authorize_run_read(connection, actor, corp, identity, trace):
    run = run_record(connection, identity)
    if run is None:
        raise source_missing(trace, "INGEST_RUN_NOT_FOUND")
    space, = connection.execute("SELECT space_id FROM source_scope WHERE id=%s", (run.scope_id,)).fetchone()
    query = "SELECT 1 FROM kb_system_admin WHERE user_id=%s"
    if corp is None:
        query += " AND revoked_at IS NULL"
    system = connection.execute(query, (actor,)).fetchone() is not None
    if not system and ItemAccess(connection, corp, actor, trace).space_role(space) != "SPACE_ADMIN":
        raise AuthError(403, "ACTION_FORBIDDEN", "INGEST_ADMIN_REQUIRED", trace)
    return run, space, system


def read_run_actor(connection, oauth, request, trace):
    actor = read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
    if oauth is None:
        require_any_module(connection, actor.user_id, ("source_tasks", "source_acl"), trace)
    return actor


def register_ingest(app: FastAPI, app_url: str, oauth: DingTalkClient | None) -> None:
    router = APIRouter(route_class=CatalogRoute)
    corp_id = oauth.config.corp_id if oauth is not None else None

    @router.get("/api/v1/admin/ingest-alerts")
    def list_alerts(request: Request, space: UUID | None = Query(None, alias="spaceId"),
                    scope: UUID | None = Query(None, alias="scopeId"), status: str | None = None,
                    cursor: UUID | None = None, limit: int = Query(50, ge=1, le=100)):
        trace = uuid4().hex
        with auth_connection(app_url, trace, failure_reason="INGEST_ALERT_DATABASE_ERROR") as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            actor = read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
            if oauth is None:
                require_module(connection, actor.user_id, "source_tasks", trace)
            normalized_status = status.upper() if status is not None else None
            if normalized_status is not None and normalized_status not in {"OPEN", "ACKNOWLEDGED", "RESOLVED"}:
                raise source_invalid(trace, "INGEST_ALERT_STATUS_INVALID")
            system = is_system_admin(connection, oauth, actor)
            spaces = [UUID(row["id"]) for row in list_accessible_spaces(connection, corp_id, actor.user_id)
                      if row["role"] == "SPACE_ADMIN"]
            if not system:
                if not spaces or (space is not None and space not in spaces):
                    raise AuthError(403, "ACTION_FORBIDDEN", "INGEST_ALERT_ADMIN_REQUIRED", trace)
                if scope is not None:
                    owner = connection.execute("SELECT space_id FROM source_scope WHERE id=%s", (scope,)).fetchone()
                    if owner is not None and owner[0] not in spaces:
                        raise AuthError(403, "ACTION_FORBIDDEN", "INGEST_ALERT_ADMIN_REQUIRED", trace)
            conditions = ["(%s OR s.space_id=ANY(%s::uuid[]))"]
            parameters: list[object] = [system, spaces]
            if space is not None:
                conditions.append("s.space_id=%s")
                parameters.append(space)
            if scope is not None:
                conditions.append("a.scope_id=%s")
                parameters.append(scope)
            if normalized_status == "OPEN":
                conditions.append("a.resolved_at IS NULL AND a.acknowledged_at IS NULL")
            elif normalized_status == "ACKNOWLEDGED":
                conditions.append("a.resolved_at IS NULL AND a.acknowledged_at IS NOT NULL")
            elif normalized_status == "RESOLVED":
                conditions.append("a.resolved_at IS NOT NULL")
            if cursor is not None:
                conditions.append("a.id>%s")
                parameters.append(cursor)
            parameters.append(limit + 1)
            rows = connection.execute(
                f"""SELECT a.id,a.scope_id,s.space_id,a.subject_id,a.code,a.opened_at,a.last_seen_at,
                           a.acknowledged_at,a.resolved_at,a.trace_id,
                           coalesce(ai.run_id,ri.id),
                           CASE WHEN ai.id IS NOT NULL THEN 'ARTIFACT' WHEN ri.id IS NOT NULL THEN 'RUN' ELSE 'SCOPE' END,
                           ai.acquisition_mode,ai.phase,ri.kind
                    FROM ingest_alert a JOIN source_scope s ON s.id=a.scope_id
                    LEFT JOIN ingest_item ai ON ai.id=a.subject_id
                    LEFT JOIN ingest_run ri ON ri.id=a.subject_id
                    WHERE {' AND '.join(conditions)}
                    ORDER BY a.id LIMIT %s""",
                parameters,
            ).fetchall()
            records = []
            for (identity, scope_id, space_id, subject_id, code, opened_at, last_seen_at, acknowledged_at,
                 resolved_at, alert_trace, run_id, subject_type, acquisition_mode, phase, run_kind) in rows[:limit]:
                record = {
                    "id": str(identity), "spaceId": str(space_id), "scopeId": str(scope_id),
                    "subjectId": str(subject_id), "code": code,
                    "openedAt": opened_at.isoformat(), "lastSeenAt": last_seen_at.isoformat(),
                    "acknowledgedAt": iso_or_none(acknowledged_at), "resolvedAt": iso_or_none(resolved_at),
                    "traceId": alert_trace, "runId": str(run_id) if run_id is not None else None,
                    "subjectType": subject_type, "acquisitionMode": acquisition_mode, "phase": phase,
                }
                if run_kind is not None:
                    record["runKind"] = run_kind
                records.append(record)
            body = page(records, str(rows[limit - 1][0]) if len(rows) > limit else None)
            if scope is not None:
                checked = connection.execute(
                    "SELECT checked_at FROM ingest_scope_check WHERE scope_id=%s", (scope,),
                ).fetchone()
                body["lastCheckedAt"] = checked[0].isoformat() if checked else None
            return result(trace, body)

    @router.post("/api/v1/admin/ingest-alerts/{identity}/ack")
    def acknowledge_alert(request: Request, identity: UUID, spec: AlertAck):
        trace = uuid4().hex
        key = alert_request_key(request, trace)
        with auth_connection(app_url, trace, failure_reason="INGEST_ALERT_DATABASE_ERROR") as connection, connection.transaction():
            actor = lock_item_web_actor(connection, oauth, request, trace, module="source_tasks")
            try:
                validate_ack_reference(spec.reference)
            except ValueError:
                raise source_invalid(trace, "INGEST_ALERT_ACK_REFERENCE_INVALID") from None
            row = connection.execute(
                """SELECT s.space_id,a.trace_id
                   FROM ingest_alert a JOIN source_scope s ON s.id=a.scope_id
                   WHERE a.id=%s FOR UPDATE OF a""", (identity,),
            ).fetchone()
            if row is None:
                raise source_missing(trace, "INGEST_ALERT_NOT_FOUND")
            space, source_trace = row
            if not is_system_admin(connection, oauth, actor):
                access = ItemAccess(connection, corp_id, actor.user_id, trace)
                if access.space_role(space) != "SPACE_ADMIN":
                    raise AuthError(403, "ACTION_FORBIDDEN", "INGEST_ALERT_ADMIN_REQUIRED", trace)
            slot = (actor.user_id, "INGEST_ALERT_ACKNOWLEDGE", key)
            fingerprint = digest_token(json.dumps({"alertId": str(identity), "reference": spec.reference}, sort_keys=True))
            replay = reserve_request(connection, slot, fingerprint, trace, "INGEST_ALERT")
            if replay:
                return result(replay, alert_replay_response(connection, slot, replay, trace))
            try:
                changed, body = acknowledge_locked(
                    connection, identity, spec.reference, trace, actor_kind="USER", actor_user_id=actor.user_id,
                )
            except ValueError as error:
                reason = str(error)
                if reason == "INGEST_ALERT_NOT_FOUND":
                    raise source_missing(trace, reason) from None
                if reason == "INGEST_ALERT_ACK_REFERENCE_INVALID":
                    raise source_invalid(trace, reason) from None
                if reason == "INGEST_ALERT_ALREADY_RESOLVED":
                    raise AuthError(409, "ITEM_STATE_CONFLICT", reason, trace,
                                    public_message="来源告警已恢复，不能首次确认。") from None
                raise
            if not changed:
                append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, space_id=space,
                             resource_id=identity, action=slot[1], result="NO_CHANGE", trace_id=trace,
                             details={"reference": spec.reference, "sourceTraceId": source_trace, "response": body})
            complete_request(connection, slot, trace)
        return result(trace, body)

    @router.get("/api/v1/admin/ingest-spaces")
    def ingest_spaces(request: Request):
        trace = uuid4().hex
        with auth_connection(app_url, trace, failure_reason="INGEST_SPACE_DATABASE_ERROR") as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            actor = read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
            system = actor.system_admin if oauth is None else connection.execute(
                "SELECT 1 FROM kb_system_admin WHERE user_id=%s", (actor.user_id,),
            ).fetchone() is not None
            if not system:
                raise AuthError(403, "ACTION_FORBIDDEN", "SYSTEM_ADMIN_REQUIRED", trace)
            if oauth is None:
                require_any_module(connection, actor.user_id, ("source_tasks", "source_acl", "source_config"), trace)
            spaces = connection.execute("""SELECT id,name FROM kb_space s WHERE kind<>'PERSONAL'
                AND (active OR EXISTS (SELECT FROM source_scope WHERE space_id=s.id)) ORDER BY name,id""")
            return result(trace, {"items": [{"id": str(key), "name": name} for key, name in spaces]})

    @router.get("/api/v1/admin/runs")
    def list_runs(request: Request, space: UUID | None = Query(None, alias="spaceId"), cursor: UUID | None = None,
                  limit: int = Query(30, ge=1, le=100), attention: bool = False):
        trace = uuid4().hex
        with auth_connection(app_url, trace, failure_reason="INGEST_RUN_DATABASE_ERROR") as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            actor = read_run_actor(connection, oauth, request, trace)
            system = actor.system_admin if oauth is None else connection.execute(
                "SELECT 1 FROM kb_system_admin WHERE user_id=%s", (actor.user_id,),
            ).fetchone() is not None
            spaces = [UUID(row["id"]) for row in list_accessible_spaces(connection, corp_id, actor.user_id) if row["role"] == "SPACE_ADMIN"]
            if not system and (not spaces or space is not None and space not in spaces):
                raise AuthError(403, "ACTION_FORBIDDEN", "INGEST_ADMIN_REQUIRED", trace)
            rows = connection.execute(
                """SELECT r.id,s.space_id,c.provider,r.kind,r.state,r.window_start,r.window_end,r.trace_id,r.error_code
                   FROM ingest_run r JOIN source_scope s ON s.id=r.scope_id
                   JOIN source_connection c ON c.id=s.connection_id
                   WHERE (%s OR s.space_id=ANY(%s::uuid[])) AND (%s::uuid IS NULL OR s.space_id=%s)
                     AND (NOT %s OR r.state IN ('FAILED','NEEDS_ATTENTION'))
                     AND (%s::uuid IS NULL OR r.id>%s) ORDER BY r.id LIMIT %s""",
                (system, spaces, space, space, attention, cursor, cursor, limit + 1),
            ).fetchall()
            records = [{"id": str(identity), "spaceId": str(space_id), "provider": provider, "kind": kind, "state": state,
                        "windowStart": start.isoformat() if start else None, "windowEnd": end.isoformat() if end else None,
                        "traceId": trace_id, "errorCode": reason} for identity, space_id, provider, kind, state, start, end, trace_id, reason in rows[:limit]]
            return result(trace, page(records, str(rows[limit - 1][0]) if len(rows) > limit else None))

    @router.post("/api/v1/admin/scopes/{identity}/runs", status_code=202)
    def start(request: Request, identity: UUID, spec: RunRequest):
        trace = uuid4().hex
        key = key_digest(request, trace)
        revisions, fingerprint = scope_submission(request, oauth, identity, spec, trace)
        with auth_connection(app_url, trace, failure_reason="INGEST_RUN_DATABASE_ERROR") as connection, connection.transaction():
            actor = lock_item_web_actor(connection, oauth, request, trace, module="source_tasks")
            require_system_admin(connection, actor.user_id, trace, local=oauth is None)
            scope = lock_scope_for_run(connection, identity, trace)
            check_scope_submission(scope, revisions, trace)
            validate_window(scope, spec, trace)
            read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
            slot = (actor.user_id, "INGEST_RUN_REQUEST", key)
            replay = reserve_request(connection, slot, fingerprint, trace, "INGEST_RUN", status_code=202)
            if replay:
                return result(replay, replay_response(connection, slot, replay, trace), status_code=202)
            run = begin_run(connection, scope, spec, actor.user_id, trace)
            body = {"runId": str(run), "state": "QUEUED"}
            append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, space_id=scope.space_id,
                         resource_id=run, action=slot[1], result="SUCCESS", trace_id=trace, details={"response": body, "kind": spec.kind})
            complete_request(connection, slot, trace, status_code=202)
        return result(trace, body, status_code=202)

    @router.post("/api/v1/admin/scopes/{identity}/imports", status_code=202)
    def import_sources(request: Request, identity: UUID, spec: ImportRequest):
        trace = uuid4().hex
        key = key_digest(request, trace)
        revisions, fingerprint = scope_submission(request, oauth, identity, spec, trace)
        with auth_connection(app_url, trace, failure_reason="INGEST_IMPORT_DATABASE_ERROR") as connection, connection.transaction():
            actor = lock_item_web_actor(connection, oauth, request, trace, module="source_tasks")
            target = load_scope(connection, identity, trace, require_active=False)
            if oauth is None and any(entry.file is not None for entry in spec.items):
                require_module(connection, actor.user_id, "upload", trace)
            access = ItemAccess(connection, corp_id, actor.user_id, trace)
            if access.space_role(target.space_id) != "SPACE_ADMIN":
                raise AuthError(403, "ACTION_FORBIDDEN", "INGEST_IMPORT_ADMIN_REQUIRED", trace)
            scope = lock_scope_for_run(connection, identity, trace)
            check_scope_submission(scope, revisions, trace)
            read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
            if scope.parent_id is not None:
                folder_in_space(access, scope.space_id, scope.parent_id)
                access.read(scope.parent_id)
            slot = (actor.user_id, "INGEST_IMPORT_REQUEST", key)
            replay = reserve_request(connection, slot, fingerprint, trace, "INGEST_IMPORT", status_code=202)
            if replay:
                return result(replay, replay_response(connection, slot, replay, trace), status_code=202)
            body = register_imports(connection, scope, spec, actor.user_id, trace)
            if oauth is None:
                body.update(spaceId=str(scope.space_id), parentId=str(scope.parent_id) if scope.parent_id else None)
            append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, space_id=scope.space_id,
                         resource_id=UUID(body["runId"]), action=slot[1], result="SUCCESS", trace_id=trace,
                         details={"response": body, "registeredCount": len(spec.items)})
            complete_request(connection, slot, trace, status_code=202)
        return result(trace, body, status_code=202)

    @router.get("/api/v1/admin/runs/{identity}")
    def details(request: Request, identity: UUID):
        trace = uuid4().hex
        with auth_connection(app_url, trace, failure_reason="INGEST_RUN_DATABASE_ERROR") as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            actor = read_run_actor(connection, oauth, request, trace)
            run, space, system = authorize_run_read(connection, actor.user_id, corp_id, identity, trace)
            row = connection.execute("SELECT started_at,finished_at,error_code FROM ingest_run WHERE id=%s", (identity,)).fetchone()
            counts = dict(connection.execute("SELECT state,count(*) FROM ingest_item WHERE run_id=%s GROUP BY state", (identity,)).fetchall())
            worker = connection.execute("""SELECT event_type,state,error_code,next_run_at FROM outbox_event
                                           WHERE aggregate_id=%s AND event_type='INGEST_DISCOVER'
                                           ORDER BY created_at DESC,id DESC LIMIT 1""", (identity,)).fetchone()
            payload = {"runId": str(identity), "scopeId": str(run.scope_id), "spaceId": str(space), "kind": run.kind,
                       "state": run.state, "traceId": run.trace, "counts": counts, "errorCode": row[2],
                       "seen": sum(counts.values()), "archived": counts.get("STORED", 0),
                       "startedAt": row[0].isoformat() if row[0] else None, "finishedAt": row[1].isoformat() if row[1] else None}
            if system:
                payload.update(cursorBefore=run.cursor_before, cursorAfter=run.cursor_after)
                if run.kind == "INCREMENTAL" and run.state == "FAILED" and run.start is not None and run.end is not None:
                    failed = connection.execute(FAILED_INCREMENTAL_CHECKPOINTS, ([run.scope_id],)).fetchone()
                    if failed is not None and failed[1] == identity:
                        config = load_scope(connection, run.scope_id, trace, require_active=False)
                        payload["replay"] = {"from": run.start.isoformat(), "to": run.end.isoformat(),
                                             "scopeRevision": config.revision, "connectionRevision": config.connection_revision}
            if worker:
                payload["worker"] = {"phase": worker[0], "state": worker[1], "errorCode": worker[2], "nextRunAt": worker[3].isoformat()}
            return result(trace, payload)

    @router.get("/api/v1/admin/runs/{identity}/items")
    def items(request: Request, identity: UUID, cursor: UUID | None = None, limit: int = Query(50, ge=1, le=100)):
        trace = uuid4().hex
        with auth_connection(app_url, trace, failure_reason="INGEST_RUN_DATABASE_ERROR") as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            actor = read_run_actor(connection, oauth, request, trace)
            run, space, system = authorize_run_read(connection, actor.user_id, corp_id, identity, trace)
            may_publish = any(spec["role"] == "SPACE_ADMIN" for spec in list_accessible_spaces(connection, corp_id, actor.user_id, space_id=space))
            parent, available = connection.execute(
                """SELECT s.parent_id,coalesce(c.state='ACTIVE' AND s.state='ACTIVE' AND p.active
                          AND (s.authorization_expires_at IS NULL OR s.authorization_expires_at>clock_timestamp())
                          AND c.revision=%s AND s.revision=%s,false)
                   FROM source_scope s JOIN source_connection c ON c.id=s.connection_id
                   JOIN kb_space p ON p.id=s.space_id WHERE s.id=%s""",
                (run.connection_revision, run.scope_revision, run.scope_id),
            ).fetchone()
            rows = connection.execute(
                """SELECT a.id,a.artifact_kind,a.state,a.acquisition_mode,a.error_code,a.phase,a.attempt_count,a.next_retry_at,a.updated_at,
                          a.item_id,a.version_id,d.revision,e.state,e.error_code,e.next_run_at,coalesce(u.trace_id,e.trace_id),o.source_state,
                          jsonb_typeof(a.source_locator->'export'->'file')='object'
                   FROM ingest_item a LEFT JOIN kb_item d ON d.id=a.item_id
                   LEFT JOIN source_object o ON o.id=a.source_object_id
                   LEFT JOIN LATERAL (SELECT state,error_code,next_run_at,trace_id FROM outbox_event e
                                      WHERE e.aggregate_id=a.id AND e.event_type='INGEST_ARCHIVE' ORDER BY created_at DESC,id DESC LIMIT 1) e ON true
                   LEFT JOIN LATERAL (
                       SELECT v.trace_id FROM upload_session x JOIN audit_event v ON v.resource_id=x.id
                       WHERE x.import_item_id=a.id AND v.action='UPLOAD_VERIFY'
                         AND ((a.state='STORED' AND v.result='SUCCESS' AND v.version_id=a.version_id)
                           OR (v.result='FAILED' AND v.reason_code=a.error_code))
                       ORDER BY v.created_at DESC,v.id DESC LIMIT 1
                   ) u ON a.acquisition_mode='AUTHORIZED_EXPORT' AND a.phase='UPLOAD_VERIFY'
                   WHERE a.run_id=%s AND (%s::uuid IS NULL OR a.id>%s) ORDER BY a.id LIMIT %s""",
                (identity, cursor, cursor, limit + 1),
            ).fetchall()
            records = []
            for key, kind, state, mode, code, phase, attempts, retry, changed, item, version, revision, worker, reason, next_run, worker_trace, source_state, export_file in rows[:limit]:
                planned = next_run if worker == "QUEUED" else retry
                record = {"id": str(key), "kind": kind, "state": state, "acquisitionMode": mode, "errorCode": code or reason,
                          "phase": phase, "attemptCount": attempts, "nextRetryAt": planned.isoformat() if planned else None,
                          "updatedAt": changed.isoformat(), "traceId": worker_trace or run.trace}
                if system:
                    record["canRetry"] = (available and mode == "API" and source_state == "ACTIVE" and run.discovery_finished_at is not None
                                          and state in {"FAILED", "WAITING_SOURCE", "NOT_GENERATED", "BLOCKED"})
                if may_publish and item is not None and version is not None:
                    record.update(itemId=str(item), versionId=str(version), itemRevision=revision)
                if may_publish and available and source_state == "ACTIVE" and mode == "AUTHORIZED_EXPORT" and state == "PENDING" and export_file:
                    record["uploadTarget"] = {"spaceId": str(space), "parentId": str(parent) if parent else None, "importItemId": str(key)}
                records.append(record)
            return result(trace, page(records, str(rows[limit - 1][0]) if len(rows) > limit else None))

    @router.post("/api/v1/admin/runs/{identity}/retry", status_code=202)
    def retry(request: Request, identity: UUID, spec: RetryRequest):
        trace = uuid4().hex
        key = key_digest(request, trace)
        fingerprint = digest_token(json.dumps([str(identity), sorted(str(key) for key in spec.ids)]))
        with auth_connection(app_url, trace, failure_reason="INGEST_RETRY_DATABASE_ERROR") as connection, connection.transaction():
            actor = lock_item_web_actor(connection, oauth, request, trace, module="source_tasks")
            require_system_admin(connection, actor.user_id, trace, local=oauth is None)
            run = run_record(connection, identity)
            if run is None:
                raise source_missing(trace, "INGEST_RUN_NOT_FOUND")
            scope = lock_scope_for_run(connection, run.scope_id, trace)
            read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
            slot = (actor.user_id, "INGEST_ARTIFACT_RETRY", key)
            replay = reserve_request(connection, slot, fingerprint, trace, "INGEST_RETRY", status_code=202)
            if replay:
                return result(replay, replay_response(connection, slot, replay, trace), status_code=202)
            body = retry_artifacts(connection, run, scope, spec, trace)
            append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, space_id=scope.space_id, resource_id=run.id,
                         action=slot[1], result="SUCCESS", trace_id=trace, details={"response": body, "previousTraceId": run.trace})
            complete_request(connection, slot, trace, status_code=202)
        return result(trace, body, status_code=202)

    app.include_router(router)
