import json
import logging
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Request
from psycopg.errors import UniqueViolation
from pydantic import BaseModel, ConfigDict, Field

from app.audit import append_audit
from app.catalog import (
    CatalogRoute, folder_title, inherited_folder_path, invalid_request, lock_folder_destination,
    require_folder_creation, result,
)
from app.dingtalk import DingTalkClient
from app.idempotency import complete_request, request_key_digest, reserve_request
from app.item_access import Item, ItemAccess
from app.item_web_access import lock_item_web_actor, read_item_web_actor
from app.policy_routes import expected_revision, replay_response
from app.search_index import update_title_terms
from app.web_auth import SESSION_COOKIE, AuthError, auth_connection, digest_token

LOGGER = logging.getLogger(__name__)
ACTION = "ITEM_METADATA_UPDATE"
BATCH_MOVE = "ITEM_BATCH_MOVE"
BATCH_MOVE_LIMIT = 50


class ItemUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, strict=True, max_length=255)
    parent_id: UUID | None = Field(default=None, alias="parentId")


class MoveItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: UUID = Field(alias="itemId")
    revision: int = Field(strict=True, ge=0, le=2**63 - 1)


class BatchMove(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parent_id: UUID | None = Field(alias="parentId")
    items: list[MoveItem] = Field(min_length=1, max_length=BATCH_MOVE_LIMIT)


def validate_move(access: ItemAccess, item: Item, parent_id: UUID | None) -> None:
    require_folder_creation(access, item.space_id, parent_id)
    if item.parent_id == parent_id:
        return
    ancestor_id = parent_id
    while ancestor_id is not None:
        if ancestor_id == item.id:
            raise AuthError(409, "ITEM_MOVE_CYCLE", "CATALOG_MOVE_INTO_SUBTREE", access.trace_id,
                            public_message="文件夹不能移动到自身或其下级目录。")
        ancestor_id = access.item(ancestor_id).parent_id
    if item.mode != "INHERIT" or not inherited_folder_path(access, item.parent_id) or not inherited_folder_path(access, parent_id):
        raise AuthError(403, "ACTION_FORBIDDEN", "CATALOG_MOVE_POLICY_BOUNDARY", access.trace_id,
                        public_message="移动只支持同一空间内继承权限的可写目录。")


def update_item(access: ItemAccess, item: Item, title: str, name_key: str, parent_id: UUID | None) -> int:
    connection = access.connection
    if item.kind == "DOCUMENT" and item.mode == "INHERIT":
        # Names of protected and source-managed documents are not disclosed through conflict checks.
        duplicate, = connection.execute(
            """
            SELECT EXISTS (
                SELECT FROM public.kb_item WHERE space_id=%s AND parent_id IS NOT DISTINCT FROM %s
                AND id<>%s AND kind='DOCUMENT' AND state='ACTIVE' AND access_mode='INHERIT'
                AND source_object_id IS NULL AND message_source_object_id IS NULL AND meeting_id IS NULL AND name_key=%s
            )
            """, (item.space_id, parent_id, item.id, name_key),
        ).fetchone()
        if duplicate:
            raise AuthError(409, "FILE_NAME_CONFLICT", "CATALOG_SIBLING_FILE_EXISTS", access.trace_id,
                            public_message="目标目录已有同名文件。")
    try:
        with connection.transaction():
            revision, = connection.execute(
                """
                UPDATE public.kb_item SET parent_id=%s,title=%s,name_key=%s,revision=revision+1,updated_at=clock_timestamp()
                WHERE id=%s RETURNING revision
                """, (parent_id, title, name_key, item.id),
            ).fetchone()
    except UniqueViolation as error:
        if error.diag.constraint_name != "kb_folder_name_unique":
            raise
        raise AuthError(409, "FOLDER_NAME_CONFLICT", "CATALOG_SIBLING_FOLDER_EXISTS", access.trace_id) from None
    return revision


def move_items(access: ItemAccess, items: list[Item], parent_id: UUID | None) -> dict[str, object]:
    source = items[0].parent_id
    if any(item.parent_id != source for item in items):
        raise AuthError(400, "INVALID_ARGUMENT", "CATALOG_BATCH_MULTIPLE_DIRECTORIES", access.trace_id,
                        public_message="只能同时移动同一目录中的资料。")
    moved = source != parent_id
    results = []
    for item in items:
        revision = item.revision
        if moved:
            title, name_key = access.connection.execute(
                "SELECT title,name_key FROM public.kb_item WHERE id=%s", (item.id,),
            ).fetchone()
            try:
                revision = update_item(access, item, title, name_key, parent_id)
            except AuthError as error:
                if error.code not in {"FILE_NAME_CONFLICT", "FOLDER_NAME_CONFLICT"}:
                    raise
                raise AuthError(error.status, error.code, error.reason, access.trace_id,
                                public_message=f"「{title}」移入目标目录会发生同名冲突。所有已选资料均留在原目录。") from None
        results.append({"itemId": str(item.id), "revision": revision})
    return {"parentId": str(parent_id) if parent_id else None, "movedCount": len(items) if moved else 0, "items": results}


def register_catalog_mutations(app: FastAPI, database_url: str, oauth: DingTalkClient | None) -> None:
    router = APIRouter(route_class=CatalogRoute)
    corp_id = oauth.config.corp_id if oauth is not None else None

    @router.patch("/api/v1/items/{item_id}")
    def patch_item(request: Request, item_id: UUID, body: ItemUpdate):
        trace = uuid4().hex
        key = request_key_digest(request)
        if key is None:
            raise invalid_request("CATALOG_IDEMPOTENCY_KEY_INVALID", trace)
        revision = expected_revision(request, trace)
        fields = body.model_fields_set
        if not fields or ("title" in fields and body.title is None):
            raise invalid_request("CATALOG_ITEM_UPDATE_INVALID", trace)
        name = folder_title(body.title, trace) if body.title is not None else None
        changes = body.model_dump(mode="json", by_alias=True, exclude_unset=True)
        if name is not None:
            changes["title"] = name[0]
        fingerprint = digest_token(json.dumps([str(item_id), revision, changes], sort_keys=True))
        with auth_connection(database_url, trace, failure_reason="CATALOG_ITEM_WRITE_DATABASE_ERROR") as connection, connection.transaction():
            actor = lock_item_web_actor(connection, oauth, request, trace, module="organize")
            initial = ItemAccess(connection, corp_id, actor.user_id, trace)
            initial.require_manual_write(item_id)
            lock_folder_destination(initial, initial.item(item_id).space_id, None)
            connection.execute("SELECT id FROM public.kb_item WHERE id=%s FOR NO KEY UPDATE", (item_id,)).fetchone()
            read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
            access = ItemAccess(connection, corp_id, actor.user_id, trace)
            access.require_manual_write(item_id)
            item = access.item(item_id)
            parent = body.parent_id if "parent_id" in fields else item.parent_id
            if "parent_id" in fields:
                validate_move(access, item, parent)
            slot = (actor.user_id, ACTION, key)
            replay = reserve_request(connection, slot, fingerprint, trace, "CATALOG_ITEM")
            if replay is not None:
                data = replay_response(connection, slot, replay, trace)
            else:
                if item.revision != revision:
                    raise AuthError(409, "REVISION_CONFLICT", "CATALOG_ITEM_REVISION_CHANGED", trace)
                old_title, old_key = connection.execute("SELECT title,name_key FROM public.kb_item WHERE id=%s", (item.id,)).fetchone()
                title, name_key = name if name is not None else (old_title, old_key)
                renamed, moved = title != old_title, parent != item.parent_id
                updated = update_item(access, item, title, name_key, parent) if renamed or moved else revision
                if renamed and item.kind == "DOCUMENT":
                    update_title_terms(connection, item.id, title)
                data = {"itemId": str(item.id), "parentId": str(parent) if parent else None, "revision": updated}
                append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, space_id=item.space_id,
                             resource_id=item.id, action=ACTION, result="SUCCESS", trace_id=trace,
                             details={"previousParentId": str(item.parent_id) if item.parent_id else None,
                                      "renamed": renamed, "moved": moved, "response": data})
                complete_request(connection, slot, trace)
        LOGGER.info("catalog_item_update trace_id=%s result_trace_id=%s item_id=%s actor_user_id=%s",
                    trace, replay or trace, item.id, actor.user_id)
        return result(replay or trace, data)

    @router.post("/api/v1/spaces/{space_id}/items/batch-move")
    def batch_move(request: Request, space_id: UUID, body: BatchMove):
        trace = uuid4().hex
        key = request_key_digest(request)
        if key is None:
            raise invalid_request("CATALOG_IDEMPOTENCY_KEY_INVALID", trace)
        revisions = {entry.item_id: entry.revision for entry in body.items}
        if len(revisions) != len(body.items):
            raise invalid_request("CATALOG_BATCH_DUPLICATE_ITEM", trace)
        item_ids = sorted(revisions)
        parent = body.parent_id
        entries = [(str(item_id), revisions[item_id]) for item_id in item_ids]
        fingerprint = digest_token(json.dumps([str(space_id), str(parent), entries]))
        with auth_connection(database_url, trace, failure_reason="CATALOG_BATCH_WRITE_DATABASE_ERROR") as connection, connection.transaction():
            actor = lock_item_web_actor(connection, oauth, request, trace, module="organize")
            initial = ItemAccess(connection, corp_id, actor.user_id, trace)
            initial.space_role(space_id)
            lock_folder_destination(initial, space_id, None)
            locked = connection.execute(
                "SELECT id FROM public.kb_item WHERE space_id=%s AND id=ANY(%s) ORDER BY id FOR NO KEY UPDATE",
                (space_id, item_ids),
            ).fetchall()
            read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
            access = ItemAccess(connection, corp_id, actor.user_id, trace)
            if len(locked) != len(item_ids):
                raise access.denied("CATALOG_BATCH_ITEM_NOT_FOUND")
            items = []
            for item_id in item_ids:
                access.require_manual_write(item_id)
                item = access.item(item_id)
                validate_move(access, item, parent)
                items.append(item)
            slot = (actor.user_id, BATCH_MOVE, key)
            replay = reserve_request(connection, slot, fingerprint, trace, "CATALOG_BATCH")
            if replay is not None:
                data = replay_response(connection, slot, replay, trace)
            else:
                if any(item.revision != revisions[item.id] for item in items):
                    raise AuthError(409, "REVISION_CONFLICT", "CATALOG_BATCH_REVISION_CHANGED", trace,
                                    public_message="部分资料已更新。批量移动未执行，请刷新目录后重试。")
                data = move_items(access, items, parent)
                append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, space_id=space_id,
                             action=BATCH_MOVE, result="SUCCESS", trace_id=trace,
                             details={"previousParentId": str(items[0].parent_id) if items[0].parent_id else None,
                                      "response": data})
                complete_request(connection, slot, trace)
        LOGGER.info("catalog_batch_move trace_id=%s result_trace_id=%s space_id=%s actor_user_id=%s moved_count=%s",
                    trace, replay or trace, space_id, actor.user_id, data["movedCount"])
        return result(replay or trace, data)

    app.include_router(router)
