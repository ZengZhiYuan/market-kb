import json
import re
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Query, Request
from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints

from app.audit import append_audit
from app.catalog import CatalogRoute, page, result
from app.dingtalk import DingTalkClient
from app.idempotency import complete_request, reserve_request
from app.item_web_access import lock_item_web_actor, read_item_web_actor
from app.module_access import effective_modules, require_any_module
from app.outbox import enqueue
from app.policy_routes import expected_revision, key_digest, replay_response, validate_evidence
from app.source_contract import SELECTOR_KINDS, CaptureScope, ExternalID, Provider, Selector
from app.space_access import list_accessible_spaces
from app.web_auth import SESSION_COOKIE, AuthError, auth_connection, digest_token


CREDENTIAL_REF_PATTERN = r"^(env:[A-Z][A-Z0-9_]+|vault:[a-zA-Z0-9._/-]+)$"
CredentialRef = Annotated[str, StringConstraints(strict=True, max_length=250, pattern=CREDENTIAL_REF_PATTERN)]
Proof = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=512)]


class ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConnectionChange(ConfigModel):
    credential_ref: CredentialRef = Field(alias="credentialRef")
    state: Literal["ACTIVE", "PAUSED"] = "ACTIVE"


class ConnectionCreate(ConnectionChange):
    provider: Provider
    tenant: ExternalID = Field(alias="providerTenantKey")


class HistoryWindow(ConfigModel):
    start: datetime = Field(alias="from")
    end: datetime | None = Field(default=None, alias="to")


class ScopeChange(ConfigModel):
    authorization: Proof = Field(alias="authorizationRef")
    expires: datetime | None = Field(default=None, alias="authorizationExpiresAt")
    acl_max_age: StrictInt = Field(alias="aclMaxAgeSeconds", gt=0, le=2**31 - 1)
    state: Literal["ACTIVE", "PAUSED", "REVOKED"] = "ACTIVE"


class ScopeCreate(ScopeChange):
    space_id: UUID = Field(alias="spaceId")
    parent_id: UUID | None = Field(default=None, alias="parentId")
    selector: Selector
    window: HistoryWindow = Field(alias="historicalWindow")


def source_invalid(trace: str, reason: str) -> AuthError:
    return AuthError(400, "INVALID_ARGUMENT", reason, trace, public_message="来源连接或授权范围的配置无效。")


def source_missing(trace: str, reason: str) -> AuthError:
    return AuthError(404, "RESOURCE_NOT_FOUND", reason, trace)


def require_system_admin(connection: Connection, user: UUID, trace: str, *, local: bool) -> None:
    query = "SELECT user_id FROM kb_system_admin WHERE user_id=%s"
    if local:
        query += " AND revoked_at IS NULL"
    if connection.execute(query + " FOR SHARE", (user,)).fetchone() is None:
        raise AuthError(403, "ACTION_FORBIDDEN", "SYSTEM_ADMIN_REQUIRED", trace)


def load_scope(connection: Connection, scope: UUID, trace: str, *, require_active: bool = True, lock: bool = False) -> CaptureScope:
    row = connection.execute(
        """SELECT s.connection_id,c.provider,c.provider_tenant_key,c.credential_ref,s.space_id,s.parent_id,s.selector,
                  s.history_from,s.history_to,c.revision,s.revision,c.state,s.state,
                  (s.authorization_expires_at IS NULL OR s.authorization_expires_at>clock_timestamp()),p.active
           FROM source_scope s JOIN source_connection c ON s.connection_id=c.id
           JOIN kb_space p ON p.id=s.space_id WHERE s.id=%s""" + (" FOR SHARE OF c,s" if lock else ""), (scope,),
    ).fetchone()
    if row is None:
        raise source_missing(trace, "SOURCE_SCOPE_NOT_FOUND")
    if require_active and row[-4:] != ("ACTIVE", "ACTIVE", True, True):
        raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "SOURCE_SCOPE_AUTHORIZATION_INACTIVE", trace)
    return CaptureScope(scope, *row[:6], Selector.model_validate(row[6]), *row[7:-4])


def validate_scope(change: ScopeChange, trace: str) -> None:
    validate_evidence(change.authorization, trace)
    if change.expires is not None and change.expires.utcoffset() is None:
        raise source_invalid(trace, "SOURCE_AUTHORIZATION_TIMEZONE_REQUIRED")
    if isinstance(change, ScopeCreate):
        start, end = change.window.start, change.window.end
        if start.utcoffset() is None or (end is not None and (end.utcoffset() is None or end < start)):
            raise source_invalid(trace, "SOURCE_HISTORY_WINDOW_INVALID")
        if any(link.started_at < start or (end is not None and link.started_at > end)
               for link in (change.selector.meeting_links or {}).values()):
            raise source_invalid(trace, "SOURCE_MEETING_LINK_OUTSIDE_WINDOW")
        if change.state == "REVOKED":
            raise source_invalid(trace, "SOURCE_SCOPE_INITIAL_STATE_INVALID")


def scope_status(row, *, reveal_config: bool) -> dict:
    scope, space, parent, selector, start, end, status, age, expiry, last, revision, proof = row
    projection = {"id": str(scope), "spaceId": str(space), "state": status, "revision": revision,
                  "authorizationExpiresAt": expiry.isoformat() if expiry else None, "lastSuccessAt": last.isoformat() if last else None}
    if reveal_config:
        projection.update(parentId=str(parent) if parent else None, selector=selector, aclMaxAgeSeconds=age,
                          historicalWindow={"from": start.isoformat(), "to": end.isoformat() if end else None}, authorizationRef=proof)
    return projection


SCOPE_COLUMNS = "id,space_id,parent_id,selector,history_from,history_to,state,acl_max_age_seconds,authorization_expires_at,last_success_at,revision,authorization_ref"


def capture_config_write(app_url: str, oauth: DingTalkClient | None, request: Request, action: str, identity: UUID | None,
                         payload: ConfigModel, update: Callable, *, status: int = 200, modifying: bool = False):
    trace = uuid4().hex
    key = key_digest(request, trace)
    revision = expected_revision(request, trace) if modifying and oauth is None else None
    fingerprint = [str(identity) if identity else None, payload.model_dump(mode="json")]
    if revision is not None:
        fingerprint.append(revision)
    digest = digest_token(json.dumps(fingerprint, sort_keys=True))
    with auth_connection(app_url, trace, failure_reason="SOURCE_CONFIG_DATABASE_ERROR") as connection, connection.transaction():
        actor = lock_item_web_actor(connection, oauth, request, trace, module="source_config")
        require_system_admin(connection, actor.user_id, trace, local=oauth is None)
        read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
        slot = (actor.user_id, action, key)
        replay = reserve_request(connection, slot, digest, trace, "SOURCE_CONFIG", status_code=status)
        if replay:
            return result(replay, replay_response(connection, slot, replay, trace), status_code=status)
        arguments = {"expected": revision} if revision is not None else {}
        data, scope_space, before = update(connection, identity, payload, trace, **arguments)
        append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, space_id=scope_space,
                     resource_id=UUID(data["id"]), action=action, result="SUCCESS", trace_id=trace,
                     details={"previous": before, "response": data})
        complete_request(connection, slot, trace, status_code=status)
    return result(trace, data, status_code=status)


def create_connection(connection: Connection, _: UUID | None, spec: ConnectionCreate, trace: str):
    if not spec.tenant.isprintable():
        raise source_invalid(trace, "SOURCE_TENANT_INVALID")
    record = connection.execute(
        """INSERT INTO source_connection (provider,provider_tenant_key,credential_ref,state) VALUES (%s,%s,%s,%s)
           ON CONFLICT DO NOTHING RETURNING id,revision""",
        (spec.provider, spec.tenant, spec.credential_ref, spec.state),
    ).fetchone()
    if record is None:
        raise AuthError(409, "ITEM_STATE_CONFLICT", "SOURCE_CONNECTION_ALREADY_EXISTS", trace)
    key, revision = record
    return {"id": str(key), "provider": spec.provider, "state": spec.state, "revision": revision}, None, None


def check_config_revision(current: int, expected: int | None, trace: str) -> None:
    if expected is not None and current != expected:
        raise AuthError(409, "REVISION_CONFLICT", "SOURCE_CONFIG_REVISION_CHANGED", trace,
                        public_message="来源配置已变化，请刷新后重试。")


def update_connection(connection: Connection, identity: UUID, spec: ConnectionChange, trace: str, *, expected: int | None = None):
    record = connection.execute("SELECT provider,state,credential_ref,revision FROM source_connection WHERE id=%s AND credential_ref NOT LIKE 'employee:%%' FOR NO KEY UPDATE",
                                (identity,)).fetchone()
    if record is None:
        raise source_missing(trace, "SOURCE_CONNECTION_NOT_FOUND")
    provider, state, credential, revision = record
    check_config_revision(revision, expected, trace)
    before = {"state": state, "revision": revision, "credentialRefChanged": credential != spec.credential_ref}
    if (state, credential) != (spec.state, spec.credential_ref):
        revision, = connection.execute(
            """UPDATE source_connection SET credential_ref=%s,state=%s,revision=revision+1,updated_at=clock_timestamp()
               WHERE id=%s RETURNING revision""", (spec.credential_ref, spec.state, identity),
        ).fetchone()
        if spec.state == "ACTIVE":
            connection.execute(
                """UPDATE kb_item i SET state='PENDING',policy_checked_at=NULL,policy_valid_until=NULL,
                          revision=revision+1,updated_at=clock_timestamp()
                   FROM source_object o WHERE i.source_object_id=o.id AND o.connection_id=%s
                     AND i.state='ACTIVE' AND i.access_mode='SOURCE'""", (identity,),
            )
        enqueue(connection, event_type="SOURCE_CONNECTION_CHANGED", aggregate_id=identity,
                dedupe_key=f"source-connection:{identity}:{revision}", trace_id=trace, payload={"state": spec.state, "revision": revision})
    return {"id": str(identity), "provider": provider, "state": spec.state, "revision": revision}, None, before


def create_scope(connection: Connection, identity: UUID, spec: ScopeCreate, trace: str):
    validate_scope(spec, trace)
    record = connection.execute("SELECT provider FROM source_connection WHERE id=%s AND credential_ref NOT LIKE 'employee:%%' FOR NO KEY UPDATE", (identity,)).fetchone()
    if record is None:
        raise source_missing(trace, "SOURCE_CONNECTION_NOT_FOUND")
    if spec.selector.kind not in SELECTOR_KINDS[record[0]]:
        raise source_invalid(trace, "SOURCE_SELECTOR_KIND_UNSUPPORTED")
    if connection.execute("SELECT 1 FROM kb_space WHERE id=%s AND active AND kind<>'PERSONAL' FOR SHARE", (spec.space_id,)).fetchone() is None:
        raise source_missing(trace, "SOURCE_TARGET_SPACE_NOT_FOUND")
    if spec.parent_id is not None and connection.execute(
        "SELECT 1 FROM kb_item WHERE id=%s AND space_id=%s AND state='ACTIVE' AND kind='FOLDER' FOR SHARE",
        (spec.parent_id, spec.space_id),
    ).fetchone() is None:
        raise source_missing(trace, "SOURCE_TARGET_FOLDER_NOT_FOUND")
    clash = connection.execute(
        """SELECT 1 FROM source_scope WHERE connection_id=%s AND selector->>'kind'=%s
           AND (selector->'ids') ?| %s::text[] LIMIT 1""", (identity, spec.selector.kind, spec.selector.ids),
    ).fetchone()
    if clash is not None:
        raise AuthError(409, "ITEM_STATE_CONFLICT", "SOURCE_SELECTOR_ALREADY_ASSIGNED", trace)
    links = [link.meeting_id for link in (spec.selector.meeting_links or {}).values()]
    if links and connection.execute(
        """SELECT 1 FROM source_scope s, jsonb_each(coalesce(s.selector->'meetingLinks','{}'::jsonb)) AS link
           WHERE s.connection_id=%s AND link.value->>'meetingId'=ANY(%s) LIMIT 1""", (identity, links),
    ).fetchone() is not None:
        raise AuthError(409, "ITEM_STATE_CONFLICT", "SOURCE_MEETING_LINK_ALREADY_ASSIGNED", trace)
    row = connection.execute(
        """INSERT INTO source_scope (connection_id,space_id,parent_id,selector,history_from,history_to,authorization_ref,
                                            authorization_expires_at,acl_max_age_seconds,state)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id,revision""",
        (identity, spec.space_id, spec.parent_id, Jsonb(spec.selector.model_dump(mode="json", by_alias=True, exclude_none=True)), spec.window.start, spec.window.end,
         spec.authorization, spec.expires, spec.acl_max_age, spec.state),
    ).fetchone()
    key, revision = row
    return {"id": str(key), "connectionId": str(identity), "spaceId": str(spec.space_id), "state": spec.state, "revision": revision}, spec.space_id, None


def update_scope(connection: Connection, identity: UUID, spec: ScopeChange, trace: str, *, expected: int | None = None):
    validate_scope(spec, trace)
    row = connection.execute(
        """SELECT space_id,state,authorization_ref,authorization_expires_at,acl_max_age_seconds,revision
           FROM source_scope WHERE id=%s AND connection_id IN
           (SELECT id FROM source_connection WHERE credential_ref NOT LIKE 'employee:%%') FOR NO KEY UPDATE""",
        (identity,),
    ).fetchone()
    if row is None:
        raise source_missing(trace, "SOURCE_SCOPE_NOT_FOUND")
    space, state, proof, expiry, age, revision = row
    check_config_revision(revision, expected, trace)
    if state == "REVOKED" and spec.state != "REVOKED" and proof == spec.authorization:
        raise AuthError(409, "ITEM_STATE_CONFLICT", "SOURCE_SCOPE_REVOKED", trace)
    before = {"state": state, "revision": revision, "authorizationChanged": (proof, expiry, age) != (spec.authorization, spec.expires, spec.acl_max_age)}
    if (state, proof, expiry, age) != (spec.state, spec.authorization, spec.expires, spec.acl_max_age):
        revision, = connection.execute(
            """UPDATE source_scope SET state=%s,authorization_ref=%s,authorization_expires_at=%s,
                      acl_max_age_seconds=%s,revision=revision+1 WHERE id=%s RETURNING revision""",
            (spec.state, spec.authorization, spec.expires, spec.acl_max_age, identity),
        ).fetchone()
        if spec.state == "ACTIVE":
            connection.execute(
                """UPDATE kb_item i SET state='PENDING',policy_checked_at=NULL,policy_valid_until=NULL,
                          revision=revision+1,updated_at=clock_timestamp()
                   FROM source_object o WHERE i.source_object_id=o.id AND o.scope_id=%s
                     AND i.state='ACTIVE' AND i.access_mode='SOURCE'""", (identity,),
            )
        enqueue(connection, event_type="SOURCE_SCOPE_CHANGED", aggregate_id=identity, dedupe_key=f"source-scope:{identity}:{revision}",
                trace_id=trace, payload={"state": spec.state, "revision": revision})
    return {"id": str(identity), "spaceId": str(space), "state": spec.state, "revision": revision}, space, before


def register_source_scopes(app: FastAPI, database_url: str, oauth: DingTalkClient | None) -> None:
    router = APIRouter(route_class=CatalogRoute)
    corp_id = oauth.config.corp_id if oauth is not None else None

    @router.get("/api/v1/admin/sources")
    def list_sources(request: Request, cursor: UUID | None = None, limit: int | None = Query(None, ge=1, le=100),
                     include_configuration: bool = Query(False, alias="includeConfiguration"),
                     space: UUID | None = Query(None, alias="spaceId")):
        trace = uuid4().hex
        page_size = (limit or 50) if oauth is None or cursor is not None else limit
        legacy_order = page_size is None
        with auth_connection(database_url, trace, failure_reason="SOURCE_CONFIG_DATABASE_ERROR") as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            actor = read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
            administrator = actor.system_admin if oauth is None else connection.execute(
                "SELECT 1 FROM kb_system_admin WHERE user_id=%s", (actor.user_id,),
            ).fetchone() is not None
            modules = set()
            if oauth is None:
                allowed = ("source_config", "source_tasks", "source_identities", "source_acl") if administrator else ("source_tasks", "source_acl")
                require_any_module(connection, actor.user_id, allowed, trace)
                modules = set(effective_modules(connection, actor.user_id))
            show_configuration = oauth is not None or "source_config" in modules
            show_scopes = oauth is not None or bool({"source_tasks", "source_acl", "source_config"} & modules)
            show_scope_details = administrator and (show_configuration or "source_tasks" in modules)
            space_ids = [UUID(s["id"]) for s in list_accessible_spaces(connection, corp_id, actor.user_id) if s["role"] == "SPACE_ADMIN"]
            if not administrator and (not space_ids or space is not None and space not in space_ids):
                raise AuthError(403, "ACTION_FORBIDDEN", "SOURCE_ADMIN_REQUIRED", trace)
            rows = connection.execute(
                """SELECT c.id,c.provider,c.provider_tenant_key,c.credential_ref,c.state,c.revision FROM source_connection c
                   WHERE (%s OR EXISTS (SELECT FROM source_scope s WHERE s.connection_id=c.id AND s.space_id=ANY(%s::uuid[])))
                     AND (%s::uuid IS NULL OR EXISTS (SELECT FROM source_scope s WHERE s.connection_id=c.id AND s.space_id=%s))
                     AND (%s::uuid IS NULL OR c.id>%s)
                   ORDER BY CASE WHEN %s THEN c.provider END,c.id LIMIT %s""",
                (administrator, space_ids, space, space, cursor, cursor, legacy_order, page_size + 1 if page_size is not None else None),
            ).fetchall()
            items = []
            for key, provider, tenant, credential, state, revision in rows[:page_size]:
                scope_rows = connection.execute(
                    f"""SELECT {SCOPE_COLUMNS} FROM source_scope WHERE connection_id=%s AND (%s OR space_id=ANY(%s::uuid[]))
                        AND (%s::uuid IS NULL OR space_id=%s) ORDER BY id""", (key, administrator, space_ids, space, space),
                ).fetchall() if show_scopes else []
                item = {"id": str(key), "provider": provider, "state": state, "revision": revision,
                        "scopes": [scope_status(row, reveal_config=show_scope_details) for row in scope_rows]}
                if administrator:
                    item["providerTenantKey"] = tenant
                    if oauth is not None or include_configuration and show_configuration and re.fullmatch(CREDENTIAL_REF_PATTERN, credential):
                        item["credentialRef"] = credential
                items.append(item)
            next_cursor = items[-1]["id"] if page_size is not None and len(rows) > page_size else None
            return result(trace, page(items, next_cursor))

    @router.post("/api/v1/admin/sources", status_code=201)
    def open_connection(request: Request, spec: ConnectionCreate):
        return capture_config_write(database_url, oauth, request, "SOURCE_CONNECTION_CREATE", None, spec, create_connection, status=201)

    @router.put("/api/v1/admin/sources/{identity}")
    def change_connection(request: Request, identity: UUID, spec: ConnectionChange):
        return capture_config_write(database_url, oauth, request, "SOURCE_CONNECTION_UPDATE", identity, spec, update_connection, modifying=True)

    @router.post("/api/v1/admin/sources/{identity}/scopes", status_code=201)
    def open_scope(request: Request, identity: UUID, spec: ScopeCreate):
        return capture_config_write(database_url, oauth, request, "SOURCE_SCOPE_CREATE", identity, spec, create_scope, status=201)

    @router.put("/api/v1/admin/scopes/{identity}")
    def change_scope(request: Request, identity: UUID, spec: ScopeChange):
        return capture_config_write(database_url, oauth, request, "SOURCE_SCOPE_UPDATE", identity, spec, update_scope, modifying=True)

    app.include_router(router)
