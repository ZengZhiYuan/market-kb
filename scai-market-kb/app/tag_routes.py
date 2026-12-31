import json
from contextlib import contextmanager
from uuid import UUID, uuid4

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.audit import append_audit
from app.catalog import CatalogRoute, result
from app.idempotency import complete_request, request_key_digest, reserve_request
from app.item_access import ItemAccess
from app.item_tags import active_tag_details, tag_item_counts
from app.local_auth import lock_local_web_actor, read_local_session
from app.module_access import effective_modules, require_module
from app.policy_routes import replay_response
from app.upload_classification import require_tag_creator, tag_key
from app.upload_validation import INDEXABLE_BLOBS, MAX_INDEX_BYTES
from app.web_auth import SESSION_COOKIE, AuthError, auth_connection, digest_token


class TagName(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    name: str = Field(min_length=1, max_length=48)

    @field_validator("name")
    @classmethod
    def valid_name(cls, name):
        if not name.isprintable() or not tag_key(name):
            raise ValueError("标签名称无效")
        return name


class TagInput(TagName):
    color: str = Field(default="#2563EB", pattern=r"^#[0-9a-fA-F]{6}$")
    category_id: UUID | None = Field(None, alias="categoryId")
    active: bool = Field(default=True, strict=True)


class SyncTargets(BaseModel):
    model_config = ConfigDict(extra="forbid")
    targets: list[UUID] = Field(alias="targetSpaceIds", min_length=1, max_length=100)

    @field_validator("targets")
    @classmethod
    def distinct(cls, values):
        if len(set(values)) != len(values):
            raise ValueError("目标空间重复")
        return values


class Decision(BaseModel):
    accept: bool = Field(strict=True)


class TagBindingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    add_tag_ids: list[UUID] = Field(default_factory=list, alias="addTagIds", max_length=100)
    remove_tag_ids: list[UUID] = Field(default_factory=list, alias="removeTagIds", max_length=100)
    expected_default_version_id: UUID | None = Field(default=None, alias="expectedDefaultVersionId")

    @model_validator(mode="after")
    def validate_changes(self):
        added, removed = self.add_tag_ids, self.remove_tag_ids
        if len(set(added)) != len(added) or len(set(removed)) != len(removed):
            raise ValueError("标签列表包含重复项")
        if set(added) & set(removed):
            raise ValueError("同一标签不能同时添加和移除")
        return self


class VersionTagRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: UUID = Field(alias="itemId")
    version_id: UUID = Field(alias="versionId")


class VersionTagBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[VersionTagRef] = Field(min_length=1, max_length=100)


def classifications(connection, versions, user):
    rows = connection.execute(
        """
        SELECT v.id, coalesce(e.state, CASE WHEN u.auto_tag AND u.agent_tags IS NULL AND
               (u.declared_content_type <> ALL(%s::text[]) OR u.declared_size_bytes > %s) THEN 'SKIPPED' ELSE 'OFF' END),
               e.error_code, CASE WHEN u.user_id=%s THEN u.id END,
               (SELECT jsonb_agg(jsonb_build_object('id',t.id,'name',t.name,'color',t.color,'categoryId',t.category_id)
                        ORDER BY t.name_key) FROM kb_version_tag vt JOIN kb_tag t ON t.id=vt.tag_id
                WHERE vt.version_id=v.id AND t.space_id=i.space_id AND t.active),
               CASE WHEN u.user_id=%s THEN (SELECT jsonb_agg(jsonb_build_object('id',s.id,'name',s.name,'reason',s.reason)
                    ORDER BY s.name_key) FROM kb_tag_suggestion s WHERE s.version_id=v.id AND s.decision IS NULL) END
        FROM kb_version v JOIN kb_item i ON i.id=v.item_id LEFT JOIN upload_session u ON u.result_version_id=v.id
        LEFT JOIN outbox_event e ON e.dedupe_key='classify:'||v.id::text WHERE v.id=ANY(%s::uuid[])
        """,
        (list(INDEXABLE_BLOBS), MAX_INDEX_BYTES, user, user, versions),
    )
    return {
        version: {
            "state": state,
            "errorCode": error,
            "tags": [tag["name"] for tag in details or []],
            "tagDetails": details or [],
            "suggestions": pending or [],
            "uploadId": str(upload) if upload else None,
        }
        for version, state, error, upload, details, pending in rows
    }


def decide(access, suggestion, accept):
    db = access.connection
    row = db.execute(
        """SELECT s.version_id,s.name,s.decision,v.item_id,i.space_id FROM kb_tag_suggestion s
        JOIN kb_version v ON v.id=s.version_id JOIN kb_item i ON i.id=v.item_id
        WHERE s.id=%s AND v.created_by=%s FOR UPDATE OF s""",
        (suggestion, access.user_id),
    ).fetchone()
    if not row:
        raise access.denied("TAG_SUGGESTION_NOT_FOUND")
    version, name, previous, item, space = row
    access.require_manual_write(item)
    access.read(item, version_id=version)
    if accept:
        require_tag_creator(db, access.user_id, access.trace_id)
    if previous is None:
        if accept:
            db.execute("SELECT id FROM kb_space WHERE id=%s FOR NO KEY UPDATE", (space,))
            tag, active = db.execute(
                """INSERT INTO kb_tag(space_id,name,name_key) VALUES (%s,%s,%s)
                   ON CONFLICT (space_id,name_key) DO UPDATE SET name_key=EXCLUDED.name_key RETURNING id,active""",
                (space, name, tag_key(name)),
            ).fetchone()
            if not active:
                raise AuthError(409, "TAG_DISABLED", "TAG_DISABLED", access.trace_id, public_message="该标签已停用。")
            db.execute("INSERT INTO kb_version_tag VALUES (%s,%s) ON CONFLICT DO NOTHING", (version, tag))
        db.execute("UPDATE kb_tag_suggestion SET decision=%s WHERE id=%s", (accept, suggestion))
        append_audit(
            db, actor_kind="USER", actor_user_id=access.user_id, space_id=space,
            resource_id=item, version_id=version, action="TAG_SUGGESTION_DECIDED",
            result="SUCCESS", trace_id=access.trace_id, details={"suggestionId": str(suggestion), "accepted": accept},
        )
    elif previous != accept:
        raise AuthError(409, "TAG_ALREADY_DECIDED", "TAG_DECISION_CONFLICT", access.trace_id)
    return classifications(db, [version], access.user_id)[version]


def tag_data(row):
    identity, name, category, color, active = row
    return {"id": str(identity), "name": name, "categoryId": str(category) if category else None,
            "color": color, "active": active}


def audit_change(access, action, space, identity=None, details=None):
    append_audit(access.connection, actor_kind="USER", actor_user_id=access.user_id,
                 space_id=space, resource_id=identity, action=action, result="SUCCESS",
                 trace_id=access.trace_id, details=details)


def name_conflict(trace):
    return AuthError(409, "NAME_CONFLICT", "TAG_LIBRARY_NAME_CONFLICT", trace,
                     public_message="当前空间已存在同名记录。")


def save_tag(access, space, body, identity=None):
    db, key = access.connection, tag_key(body.name)
    if body.category_id is not None and not db.execute(
        "SELECT 1 FROM kb_tag_category WHERE space_id=%s AND id=%s", (space, body.category_id)
    ).fetchone():
        raise access.denied("TAG_CATEGORY_NOT_FOUND")
    fields = (body.name, key, body.category_id, body.color.upper(), body.active)
    if identity is None:
        row = db.execute(
            """INSERT INTO kb_tag(name,name_key,category_id,color,active,space_id) VALUES (%s,%s,%s,%s,%s,%s)
               ON CONFLICT (space_id,name_key) DO NOTHING RETURNING id,name,category_id,color,active""",
            (*fields, space),
        ).fetchone()
        if not row:
            raise name_conflict(access.trace_id)
    else:
        if db.execute("SELECT 1 FROM kb_tag WHERE space_id=%s AND name_key=%s AND id<>%s",
                      (space, key, identity)).fetchone():
            raise name_conflict(access.trace_id)
        row = db.execute(
            """UPDATE kb_tag SET name=%s,name_key=%s,category_id=%s,color=%s,active=%s WHERE space_id=%s AND id=%s
               RETURNING id,name,category_id,color,active""", (*fields, space, identity),
        ).fetchone()
        if not row:
            raise access.denied("TAG_NOT_FOUND")
    data = tag_data(row)
    audit_change(access, "TAG_LIBRARY_ADD" if identity is None else "TAG_LIBRARY_UPDATE", space, row[0], data)
    return data


def sync_tags(connection, source, target):
    connection.execute(
        """INSERT INTO kb_tag_category(space_id,name,name_key)
           SELECT %s,name,name_key FROM kb_tag_category WHERE space_id=%s
           ON CONFLICT (space_id,name_key) DO NOTHING""", (target, source),
    )
    connection.execute(
        """INSERT INTO kb_tag(space_id,name,name_key,color,category_id,active)
           SELECT %s,t.name,t.name_key,t.color,dest.id,t.active FROM kb_tag t
           LEFT JOIN kb_tag_category c ON c.id=t.category_id
           LEFT JOIN kb_tag_category dest ON dest.space_id=%s AND dest.name_key=c.name_key
           WHERE t.space_id=%s
           ON CONFLICT (space_id,name_key) DO UPDATE SET color=EXCLUDED.color,category_id=EXCLUDED.category_id
           WHERE (kb_tag.color,kb_tag.category_id) IS DISTINCT FROM (EXCLUDED.color,EXCLUDED.category_id)""",
        (target, target, source),
    )


def require_item_in_space(access, space_id, item_id):
    item = access.item(item_id)
    if item.space_id != space_id:
        raise access.denied("ITEM_NOT_FOUND")
    return item


def version_tag_data(access, space_id, item_id, version_id):
    item = require_item_in_space(access, space_id, item_id)
    if item.kind == "FOLDER":
        raise access.denied("ITEM_VERSION_NOT_FOUND")
    access.read(item_id, version_id=version_id)
    default = access.read(item_id)
    try:
        access.require_manual_write(item_id)
        editable = item.kind == "DOCUMENT"
    except AuthError as error:
        if error.status != 403:
            raise
        editable = False
    version_no, = access.connection.execute("SELECT version_no FROM kb_version WHERE id=%s", (version_id,)).fetchone()
    return {
        "itemId": str(item_id), "versionId": str(version_id), "versionNo": version_no,
        "defaultVersionId": str(default.version_id) if default.version_id else None,
        "isDefault": default.version_id == version_id,
        "tags": active_tag_details(access.connection, [version_id]).get(version_id, []),
        "canEdit": editable,
    }


def tag_edit_target(access, space_id, item_id, version_id):
    item = require_item_in_space(access, space_id, item_id)
    if item.kind != "DOCUMENT":
        raise AuthError(403, "ACTION_FORBIDDEN", "ITEM_TAG_WRITE_FORBIDDEN", access.trace_id,
                        public_message="仅文档资料支持编辑标签。")
    decision = access.require_manual_write(item_id)
    access.read(item_id, version_id=version_id)
    return item, decision


def register_tag_settings(app, database_url):
    router = APIRouter(prefix="/api/v1/spaces/{space_id}", route_class=CatalogRoute)

    @contextmanager
    def manage(request, trace, spaces, *, create=False):
        with auth_connection(database_url, trace, failure_reason="TAG_LIBRARY_DATABASE_ERROR") as db, db.transaction():
            actor = lock_local_web_actor(db, request, trace)
            db.execute("SELECT id FROM kb_space WHERE id=ANY(%s::uuid[]) ORDER BY id FOR NO KEY UPDATE", (spaces,)).fetchall()
            access = ItemAccess(db, None, actor.user_id, trace)
            for space in spaces:
                if not access.can_write_space(space):
                    raise AuthError(403, "ACTION_FORBIDDEN", "TAG_SPACE_ADMIN_REQUIRED", trace,
                                    public_message="管理标签库需要该空间的管理权限。")
            if create:
                require_tag_creator(db, actor.user_id, trace)
            yield access

    @router.get("/tags")
    def library(request: Request, space_id: UUID, q: str = Query("", max_length=128)):
        trace = uuid4().hex
        with auth_connection(database_url, trace, failure_reason="TAG_LIBRARY_DATABASE_ERROR") as db, db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            actor = read_local_session(db, request.cookies.get(SESSION_COOKIE), trace)
            access = ItemAccess(db, None, actor.user_id, trace)
            manager = access.can_write_space(space_id)
            categories = [{"id": str(i), "name": n} for i, n in db.execute(
                "SELECT id,name FROM kb_tag_category WHERE space_id=%s ORDER BY name_key", (space_id,)
            )]
            term = tag_key(q)
            rows = db.execute(
                """SELECT t.id,t.name,t.category_id,t.color,t.active FROM kb_tag t
                   LEFT JOIN kb_tag_category c ON c.id=t.category_id
                   WHERE t.space_id=%s AND (t.active OR %s)
                   AND (strpos(t.name_key,%s)>0 OR strpos(c.name_key,%s)>0)
                   ORDER BY c.name_key NULLS LAST,t.name_key""", (space_id, manager, term, term)
            ).fetchall()
            counts = tag_item_counts(access, space_id) if rows else {}
            tags = []
            for row in rows:
                data = tag_data(row)
                data["itemCount"] = counts.get(row[0], 0)
                tags.append(data)
            return result(trace, {"categories": categories, "tags": tags, "canManage": manager,
                                  "canCreate": manager and "create_tag" in effective_modules(db, actor.user_id)})

    @router.post("/tag-categories")
    def add_category(request: Request, space_id: UUID, body: TagName):
        trace = uuid4().hex
        with manage(request, trace, [space_id]) as access:
            row = access.connection.execute(
                """INSERT INTO kb_tag_category(space_id,name,name_key) VALUES (%s,%s,%s)
                   ON CONFLICT (space_id,name_key) DO NOTHING RETURNING id""",
                (space_id, body.name, tag_key(body.name)),
            ).fetchone()
            if not row:
                raise name_conflict(trace)
            audit_change(access, "TAG_CATEGORY_ADD", space_id, row[0], {"name": body.name})
            return result(trace, {"id": str(row[0]), "name": body.name}, status_code=201)

    @router.post("/tags")
    def add(request: Request, space_id: UUID, body: TagInput):
        trace = uuid4().hex
        with manage(request, trace, [space_id], create=True) as access:
            return result(trace, save_tag(access, space_id, body), status_code=201)

    @router.put("/tags/{tag_id}")
    def edit(request: Request, space_id: UUID, tag_id: UUID, body: TagInput):
        trace = uuid4().hex
        with manage(request, trace, [space_id]) as access:
            return result(trace, save_tag(access, space_id, body, tag_id))

    @router.delete("/tags/{tag_id}")
    def remove(request: Request, space_id: UUID, tag_id: UUID):
        trace = uuid4().hex
        with manage(request, trace, [space_id]) as access:
            db = access.connection
            tag = db.execute("SELECT name FROM kb_tag WHERE space_id=%s AND id=%s FOR UPDATE",
                             (space_id, tag_id)).fetchone()
            if tag is None:
                raise access.denied("TAG_NOT_FOUND")
            detached = db.execute("DELETE FROM kb_version_tag WHERE tag_id=%s", (tag_id,)).rowcount
            db.execute("DELETE FROM kb_tag WHERE space_id=%s AND id=%s", (space_id, tag_id))
            audit_change(access, "TAG_LIBRARY_DELETE", space_id, tag_id, {"name": tag[0], "versionsDetached": detached})
            return result(trace, {"id": str(tag_id), "versionsDetached": detached})

    @router.post("/tags/sync")
    def sync(request: Request, space_id: UUID, body: SyncTargets):
        trace = uuid4().hex
        if space_id in body.targets:
            raise AuthError(400, "INVALID_ARGUMENT", "TAG_SYNC_SELF", trace, public_message="请选择其他空间作为同步目标。")
        with manage(request, trace, [space_id, *body.targets], create=True) as access:
            count, = access.connection.execute("SELECT count(*) FROM kb_tag WHERE space_id=%s", (space_id,)).fetchone()
            targets = []
            for target in body.targets:
                sync_tags(access.connection, space_id, target)
                audit_change(access, "TAG_LIBRARY_SYNC", target, details={"sourceSpaceId": str(space_id), "tagCount": count})
                targets.append({"spaceId": str(target), "tagCount": count})
            return result(trace, {"targets": targets})

    @router.get("/items/{item_id}/versions/{version_id}/tags")
    def item_version_tags(request: Request, space_id: UUID, item_id: UUID, version_id: UUID):
        trace = uuid4().hex
        with auth_connection(database_url, trace, failure_reason="ITEM_TAG_DATABASE_ERROR") as db, db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            actor = read_local_session(db, request.cookies.get(SESSION_COOKIE), trace)
            require_module(db, actor.user_id, "browse", trace)
            access = ItemAccess(db, None, actor.user_id, trace)
            return result(trace, version_tag_data(access, space_id, item_id, version_id))

    @router.post("/version-tags/batch")
    def batch_version_tags(request: Request, space_id: UUID, body: VersionTagBatch):
        trace = uuid4().hex
        with auth_connection(database_url, trace, failure_reason="ITEM_TAG_DATABASE_ERROR") as db, db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            actor = read_local_session(db, request.cookies.get(SESSION_COOKIE), trace)
            require_module(db, actor.user_id, "browse", trace)
            access = ItemAccess(db, None, actor.user_id, trace)
            access.space_role(space_id)
            for entry in body.items:
                item = require_item_in_space(access, space_id, entry.item_id)
                if item.kind == "FOLDER":
                    raise access.denied("ITEM_VERSION_NOT_FOUND")
                access.read(entry.item_id, version_id=entry.version_id)
            details = active_tag_details(db, [entry.version_id for entry in body.items])
            return result(trace, {"items": [{
                "itemId": str(entry.item_id), "versionId": str(entry.version_id),
                "tags": details.get(entry.version_id, []),
            } for entry in body.items]})

    @router.put("/items/{item_id}/versions/{version_id}/tags")
    def update_item_version_tags(request: Request, space_id: UUID, item_id: UUID, version_id: UUID, body: TagBindingInput):
        trace = uuid4().hex
        key = request_key_digest(request)
        if key is None:
            raise AuthError(400, "INVALID_ARGUMENT", "ITEM_TAG_IDEMPOTENCY_KEY_INVALID", trace,
                            public_message="标签更新请求参数无效。")
        add_ids = sorted(set(body.add_tag_ids), key=str)
        remove_ids = sorted(set(body.remove_tag_ids), key=str)
        expected_default = body.expected_default_version_id
        fingerprint = digest_token(json.dumps([
            str(space_id), str(item_id), str(version_id), [str(tag) for tag in add_ids],
            [str(tag) for tag in remove_ids], str(expected_default) if expected_default else None,
        ], sort_keys=True))
        with auth_connection(database_url, trace, failure_reason="ITEM_TAG_DATABASE_ERROR") as db, db.transaction():
            actor = lock_local_web_actor(db, request, trace)
            initial = ItemAccess(db, None, actor.user_id, trace)
            tag_edit_target(initial, space_id, item_id, version_id)
            db.execute("SELECT id FROM kb_item WHERE id=%s FOR NO KEY UPDATE", (item_id,)).fetchone()
            actor = read_local_session(db, request.cookies.get(SESSION_COOKIE), trace)
            access = ItemAccess(db, None, actor.user_id, trace)
            _, decision = tag_edit_target(access, space_id, item_id, version_id)
            slot = (actor.user_id, "ITEM_TAG_UPDATE", key)
            replay = reserve_request(db, slot, fingerprint, trace, "ITEM_TAG")
            if replay is not None:
                return result(replay, replay_response(db, slot, replay, trace))
            if expected_default is not None and decision.version_id != expected_default:
                raise AuthError(409, "VERSION_CONFLICT", "ITEM_TAG_VERSION_CHANGED", trace,
                                public_message="资料默认版本已更新，请刷新后重新编辑标签。")
            tag_rows = {}
            if add_ids or remove_ids:
                rows = db.execute(
                    "SELECT id, space_id, active FROM kb_tag WHERE id = ANY(%s::uuid[]) ORDER BY id FOR SHARE",
                    ([*add_ids, *remove_ids],),
                ).fetchall()
                for tag_id, tag_space, active in rows:
                    if tag_space != space_id:
                        raise AuthError(404, "RESOURCE_NOT_FOUND", "TAG_NOT_FOUND", trace,
                                        public_message="标签不存在或已删除，请刷新后重试。")
                    tag_rows[tag_id] = active
            for tag_id in add_ids:
                if tag_id not in tag_rows:
                    raise AuthError(404, "RESOURCE_NOT_FOUND", "TAG_NOT_FOUND", trace,
                                    public_message="标签不存在或已删除，请刷新后重试。")
                if not tag_rows[tag_id]:
                    raise AuthError(409, "TAG_DISABLED", "TAG_DISABLED", trace, public_message="该标签已停用，无法添加。")
            removed = []
            if remove_ids:
                removable = [tag_id for tag_id in remove_ids if tag_id in tag_rows]
                if removable:
                    removed = [row[0] for row in db.execute(
                        "DELETE FROM kb_version_tag WHERE version_id=%s AND tag_id=ANY(%s::uuid[]) RETURNING tag_id",
                        (version_id, removable),
                    ).fetchall()]
            added = []
            if add_ids:
                added = [row[0] for row in db.execute(
                    """INSERT INTO kb_version_tag(version_id, tag_id)
                       SELECT %s, unnest(%s::uuid[])
                       ON CONFLICT DO NOTHING
                       RETURNING tag_id""",
                    (version_id, add_ids),
                ).fetchall()]
            version_no, = db.execute("SELECT version_no FROM kb_version WHERE id=%s", (version_id,)).fetchone()
            default_id = decision.version_id
            data = {
                "itemId": str(item_id), "versionId": str(version_id), "versionNo": version_no,
                "defaultVersionId": str(default_id) if default_id else None,
                "isDefault": default_id == version_id,
                "tags": active_tag_details(db, [version_id]).get(version_id, []),
                "addedTagIds": [str(tag) for tag in sorted(added, key=str)],
                "removedTagIds": [str(tag) for tag in sorted(removed, key=str)],
            }
            append_audit(
                db, actor_kind="USER", actor_user_id=actor.user_id, space_id=space_id,
                resource_id=item_id, version_id=version_id, action="ITEM_TAG_UPDATE", result="SUCCESS",
                trace_id=trace, details={
                    "addedTagIds": data["addedTagIds"], "removedTagIds": data["removedTagIds"],
                    "defaultVersionId": data["defaultVersionId"], "response": data,
                },
            )
            complete_request(db, slot, trace)
        return result(replay or trace, data)

    app.include_router(router)
