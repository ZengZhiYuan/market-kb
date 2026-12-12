import json
import logging
import os
from datetime import datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from psycopg.errors import UniqueViolation

from app.audit import append_audit
from app.catalog import CatalogRoute, page, result
from app.dingtalk import DingTalkClient
from app.idempotency import complete_request, reserve_request
from app.item_access import Item, ItemAccess
from app.item_web_access import lock_item_web_actor, read_item_web_actor
from app.module_access import effective_modules, require_any_module, require_module
from app.outbox import enqueue
from app.policy_routes import expected_revision, key_digest, replay_response
from app.publications import manual_draft
from app.space_access import list_accessible_spaces
from app.web_auth import SESSION_COOKIE, AuthError, auth_connection, digest_token

PURGE_ITEM = "PURGE_ITEM"
LOGGER = logging.getLogger(__name__)


class ItemStateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=1, max_length=500)


def retention_days() -> int | None:
    raw = os.environ.get("KB_RETENTION_DAYS", "").strip()
    if not raw:
        return None
    if not raw.isascii() or not raw.isdecimal() or not 1 <= int(raw) <= 3650:
        raise RuntimeError("KB_RETENTION_DAYS must be an integer from 1 to 3650")
    return int(raw)


def item_for_lifecycle(access: ItemAccess, item_id: UUID) -> Item:
    item = access.item(item_id)
    if access.space_entry(item.space_id)["kind"] == "PERSONAL":
        return item  # space_entry verifies the active owner and personal module.
    item = access.item_for_management(item_id)
    if access.local_source_identity:
        require_module(access.connection, access.user_id, "lifecycle", access.trace_id)
    return item


def trash_item(access: ItemAccess, item, days: int | None):
    if item.state not in {"ACTIVE", "PENDING"}:
        raise AuthError(409, "ITEM_STATE_CONFLICT", "ITEM_NOT_TRASHABLE", access.trace_id)
    connection = access.connection
    if item.kind == "FOLDER" and connection.execute(
        "SELECT EXISTS (SELECT FROM kb_item WHERE parent_id=%s AND state IN ('ACTIVE','PENDING'))", (item.id,),
    ).fetchone()[0]:
        raise AuthError(409, "FOLDER_NOT_EMPTY", "TRASH_NONEMPTY_FOLDER", access.trace_id,
                        public_message="请先移走或删除文件夹中的资料，再删除文件夹。")
    if access.space_entry(item.space_id)["kind"] == "PERSONAL":
        days = 7
    return connection.execute(
        """
        UPDATE kb_item SET trashed_from_state=state,state='TRASHED',revision=revision+1,
            trashed_at=statement_timestamp(),retain_until=statement_timestamp()+make_interval(days=>%s),updated_at=clock_timestamp()
        WHERE id=%s RETURNING state,revision,retain_until
        """, (days, item.id),
    ).fetchone()


def restore_item(access: ItemAccess, item):
    if item.state != "TRASHED":
        raise AuthError(409, "ITEM_STATE_CONFLICT", "ITEM_NOT_RESTORABLE", access.trace_id)
    connection = access.connection
    previous, expired = connection.execute(
        """SELECT trashed_from_state,NOT retention_hold AND COALESCE(retain_until <= clock_timestamp(),false)
           FROM kb_item WHERE id=%s""", (item.id,),
    ).fetchone()
    if expired:
        raise AuthError(409, "ITEM_STATE_CONFLICT", "RESTORE_RETENTION_EXPIRED", access.trace_id)
    if item.parent_id is not None:
        parent = access.item(item.parent_id)
        if parent.kind != "FOLDER" or parent.space_id != item.space_id or parent.state != "ACTIVE":
            raise AuthError(409, "ITEM_STATE_CONFLICT", "RESTORE_PARENT_NOT_ACTIVE", access.trace_id)
    state = "PENDING"
    if previous == "ACTIVE" and item.mode == "INHERIT" and not item.has_source and not access.has_derived_versions(item.id):
        if item.kind == "FOLDER" or access.released_versions(item.id):
            state = "ACTIVE"
    try:
        with connection.transaction():
            return connection.execute(
                """UPDATE kb_item SET state=%s,revision=revision+1,trashed_at=NULL,retain_until=NULL,
                   trashed_from_state=NULL,updated_at=clock_timestamp() WHERE id=%s
                   RETURNING state,revision,retain_until""", (state, item.id),
            ).fetchone()
    except UniqueViolation as error:
        if error.diag.constraint_name != "kb_folder_name_unique":
            raise
        raise AuthError(409, "FOLDER_NAME_CONFLICT", "RESTORE_SIBLING_EXISTS", access.trace_id) from None


def register_item_lifecycle(app: FastAPI, database_url: str, oauth: DingTalkClient | None) -> None:
    router = APIRouter(route_class=CatalogRoute)
    corp_id = oauth.config.corp_id if oauth is not None else None
    days = retention_days()

    def change(request: Request, item_id: UUID, body: ItemStateRequest, *, restore: bool):
        trace = uuid4().hex
        key = key_digest(request, trace)
        revision = expected_revision(request, trace)
        action = "ITEM_RESTORE" if restore else "ITEM_TRASH"
        fingerprint = digest_token(json.dumps([str(item_id), revision, body.reason]))
        with auth_connection(database_url, trace, failure_reason="ITEM_LIFECYCLE_DATABASE_ERROR") as connection, connection.transaction():
            actor = lock_item_web_actor(connection, oauth, request, trace, module="restore" if restore else "trash")
            initial = item_for_lifecycle(ItemAccess(connection, corp_id, actor.user_id, trace), item_id)
            connection.execute("SELECT id FROM kb_space WHERE id=%s FOR NO KEY UPDATE", (initial.space_id,)).fetchone()
            connection.execute("SELECT id FROM kb_item WHERE id=%s FOR NO KEY UPDATE", (initial.id,)).fetchone()
            read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
            access = ItemAccess(connection, corp_id, actor.user_id, trace)
            item = item_for_lifecycle(access, item_id)
            slot = (actor.user_id, action, key)
            replay = reserve_request(connection, slot, fingerprint, trace, "ITEM_LIFECYCLE")
            if replay:
                return result(replay, replay_response(connection, slot, replay, trace))
            if revision != item.revision:
                raise AuthError(409, "REVISION_CONFLICT", "ITEM_LIFECYCLE_REVISION_CHANGED", trace)
            state, updated, deadline = restore_item(access, item) if restore else trash_item(access, item, days)
            data = {"itemId": str(item.id), "state": state, "revision": updated,
                    "retainUntil": deadline.isoformat() if deadline is not None else None}
            append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, space_id=item.space_id,
                         resource_id=item.id, action=action, result="SUCCESS", trace_id=trace,
                         details={"from": item.state, "reason": body.reason, "response": data})
            enqueue(connection, event_type="ITEM_POLICY_CHANGED", aggregate_id=item.id,
                    dedupe_key=f"item-state:{item.id}:{updated}", trace_id=trace, payload=data)
            if state == "TRASHED" and deadline is not None:
                enqueue(connection, event_type=PURGE_ITEM, aggregate_id=item.id,
                        dedupe_key=f"purge:{item.id}:{updated}", trace_id=trace, available_at=deadline,
                        payload={"revision": updated})
            complete_request(connection, slot, trace)
        return result(trace, data)

    @router.post("/api/v1/items/{item_id}/trash")
    def trash(request: Request, item_id: UUID, body: ItemStateRequest):
        return change(request, item_id, body, restore=False)

    @router.post("/api/v1/items/{item_id}/restore")
    def restore(request: Request, item_id: UUID, body: ItemStateRequest):
        return change(request, item_id, body, restore=True)

    def managed_ids(connection, user):
        return [UUID(s["id"]) for s in list_accessible_spaces(connection, corp_id, user) if s["role"] == "SPACE_ADMIN"]

    @router.get("/api/v1/admin/items")
    @router.get("/api/v1/admin/spaces/{space_id}/items")
    def admin_items(request: Request, space_id: UUID | None = None, state: str | None = None, item_id: UUID | None = Query(None, alias="itemId"),
                    source: UUID | None = Query(None, alias="sourceObjectId"), limit: int = Query(50, ge=1, le=100),
                    cursor: UUID | None = None):
        trace = uuid4().hex
        if state is not None and state not in {"PENDING", "ACTIVE", "TRASHED", "PURGING", "PURGED"}:
            raise AuthError(400, "INVALID_ARGUMENT", "ADMIN_ITEM_STATE_INVALID", trace, public_message="资料状态无效。")
        with auth_connection(database_url, trace, failure_reason="ITEM_ADMIN_DATABASE_ERROR") as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            actor = read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
            access = ItemAccess(connection, corp_id, actor.user_id, trace)
            space = access.space_entry(space_id) if space_id is not None else None
            personal_trash = bool(space and space["kind"] == "PERSONAL" and state == "TRASHED")
            if space and not personal_trash and space["role"] != "SPACE_ADMIN":
                raise AuthError(403, "ACTION_FORBIDDEN", "ITEM_SPACE_ADMIN_REQUIRED", trace)
            modules = set()
            if oauth is None and not personal_trash:
                require_any_module(connection, actor.user_id, ("lifecycle",) if state == "TRASHED" else ("lifecycle", "publishing"), trace)
                modules = set(effective_modules(connection, actor.user_id))
            lifecycle_enabled = personal_trash or oauth is not None or "lifecycle" in modules
            publishing_enabled = oauth is not None or "publishing" in modules
            rows = connection.execute(
                """SELECT id,trashed_from_state FROM kb_item WHERE space_id=ANY(%s::uuid[]) AND (%s OR state IN ('ACTIVE','PENDING'))
                   AND (%s::text IS NULL OR state=%s)
                   AND (NOT %s OR retention_hold OR retain_until > clock_timestamp())
                   AND (%s::uuid IS NULL OR id=%s) AND (%s::uuid IS NULL OR source_object_id=%s)
                   AND (%s::uuid IS NULL OR id>%s) ORDER BY id LIMIT %s""",
                ([space_id] if space else managed_ids(connection, actor.user_id), lifecycle_enabled, state, state,
                 personal_trash, item_id, item_id, source, source, cursor, cursor, limit + 1),
            ).fetchall()
            items = []
            for key, prior_state in rows[:limit]:
                metadata = access.management_metadata(key, personal_trash=personal_trash)
                if metadata["state"] == "TRASHED":
                    try:
                        visible = personal_trash or (prior_state == "ACTIVE" and access.can_view_trashed_title(access.item(key)))
                    except AuthError as error:
                        if error.status not in {403, 404, 503}:
                            raise
                        if error.status == 503:
                            LOGGER.warning("trash_title_unavailable trace_id=%s item_id=%s reason=%s", trace, key, error.reason)
                        visible = False
                    if visible:
                        metadata["title"], = connection.execute("SELECT title FROM kb_item WHERE id=%s", (key,)).fetchone()
                    items.append(metadata)
                    continue
                try:
                    access.read(key)
                except AuthError as error:
                    if error.status not in {403, 404, 503}:
                        raise
                else:
                    metadata["title"], = connection.execute("SELECT title FROM kb_item WHERE id=%s", (key,)).fetchone()
                    candidate = manual_draft(access, access.item(key)) if publishing_enabled else None
                    if candidate is not None:
                        current, draft, number = candidate
                        try:
                            decision = access.read(key, "PREVIEW", current)
                        except AuthError as error:
                            if error.status not in {403, 404}:
                                raise
                        else:
                            metadata["pendingRelease"] = {"id": str(draft), "versionNo": number, "actions": list(decision.actions)}
                items.append(metadata)
            return result(trace, page(items, str(rows[limit - 1][0]) if len(rows) > limit else None))

    @router.get("/api/v1/admin/audit")
    @router.get("/api/v1/admin/spaces/{space_id}/audit")
    def space_audit(request: Request, space_id: UUID | None = None, action: str | None = Query(None, max_length=64),
                    resource: UUID | None = Query(None, alias="resourceId"), before: datetime | None = None,
                    after: datetime | None = None, cursor: UUID | None = None, limit: int = Query(50, ge=1, le=100)):
        trace = uuid4().hex
        if any(date is not None and date.utcoffset() is None for date in (before, after)):
            raise AuthError(400, "INVALID_ARGUMENT", "AUDIT_DATE_ZONE_REQUIRED", trace, public_message="审计日期须提供时区。")
        with auth_connection(database_url, trace, failure_reason="ITEM_ADMIN_AUDIT_DATABASE_ERROR") as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            actor = read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace, module="audit")
            access = ItemAccess(connection, corp_id, actor.user_id, trace)
            if space_id is not None and access.space_role(space_id) != "SPACE_ADMIN":
                raise AuthError(403, "ACTION_FORBIDDEN", "ITEM_SPACE_ADMIN_REQUIRED", trace)
            spaces = [space_id] if space_id is not None else managed_ids(connection, actor.user_id)
            position = None
            if cursor is not None:
                position = connection.execute("SELECT created_at FROM audit_event WHERE id=%s AND space_id=ANY(%s::uuid[])",
                                              (cursor, spaces)).fetchone()
                if position is None:
                    raise AuthError(400, "INVALID_ARGUMENT", "AUDIT_CURSOR_INVALID", trace, public_message="审计游标无效。")
            actor_table = "kb_user" if access.local_source_identity else "org_user"
            rows = connection.execute(
                f"""SELECT id,created_at,action,result,reason_code,trace_id,actor_user_id,resource_id,version_id,space_id,
                          actor_kind,(SELECT u.display_name FROM {actor_table} u WHERE u.id=audit_event.actor_user_id)
                   FROM audit_event WHERE space_id=ANY(%s::uuid[]) AND (%s::text IS NULL OR action=%s)
                   AND (%s::uuid IS NULL OR resource_id=%s) AND (%s::timestamptz IS NULL OR created_at <%s)
                   AND (%s::timestamptz IS NULL OR created_at >=%s) AND (%s::uuid IS NULL OR (created_at,id)<(%s,%s))
                   ORDER BY created_at DESC,id DESC LIMIT %s""", (spaces, action, action, resource, resource, before, before,
                                                                    after, after, cursor, position[0] if position else None, cursor, limit + 1),
            ).fetchall()
            items = []
            for event, when, kind, outcome, code, event_trace, user, item, version, event_space, actor_kind, actor_name in rows[:limit]:
                metadata = {"id": str(event), "spaceId": str(event_space), "createdAt": when.isoformat(), "action": kind, "result": outcome,
                            "reasonCode": code, "traceId": event_trace, "actorUserId": str(user) if user else None,
                            "actorKind": actor_kind, "actorDisplayName": actor_name, "resourceId": str(item) if item else None}
                if item is not None and version is not None:
                    try:
                        access.read(item, "VIEW", version)
                    except AuthError:
                        pass  # The audit operation metadata is already authorized; gate the version reference separately.
                    else:
                        metadata["versionId"] = str(version)
                items.append(metadata)
            return result(trace, page(items, str(rows[limit - 1][0]) if len(rows) > limit else None))

    app.include_router(router)
