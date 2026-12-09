from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.audit import append_audit
from app.catalog import CatalogRoute, result
from app.local_accounts import require_admin
from app.local_auth import lock_local_web_actor, read_local_session
from app.upload_classification import require_tag_creator, tag_key, validate_pattern
from app.web_auth import SESSION_COOKIE, AuthError, auth_connection


class Rule(BaseModel):
    pattern: str = Field(min_length=1, max_length=160)
    revision: int = Field(ge=1)

    @field_validator("pattern")
    @classmethod
    def check_pattern(cls, value):
        validate_pattern(value)
        return value


class TagName(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=48)

    @field_validator("name")
    @classmethod
    def valid_name(cls, name):
        if not name.isprintable() or not tag_key(name):
            raise ValueError("标签名称无效")
        return name


class Decision(BaseModel):
    accept: bool = Field(strict=True)


class TagStatus(BaseModel):
    active: bool = Field(strict=True)


def create_tag(connection, name, trace):
    row = connection.execute(
        """
        INSERT INTO kb_tag(name,name_key) VALUES (%s,%s) ON CONFLICT (name_key)
        DO UPDATE SET name_key=EXCLUDED.name_key RETURNING id,active
    """,
        (name, tag_key(name)),
    ).fetchone()
    if not row[1]:
        raise AuthError(409, "TAG_DISABLED", "TAG_DISABLED", trace, public_message="该标签已停用。")
    return row[0]


def classifications(connection, versions, user):
    rows = connection.execute(
        """
        SELECT v.id, e.state, e.error_code, CASE WHEN u.user_id=%s THEN u.id END,
               ARRAY(SELECT t.name FROM kb_version_tag vt JOIN kb_tag t ON t.id=vt.tag_id
                     WHERE vt.version_id=v.id AND t.active ORDER BY t.name_key),
               CASE WHEN u.user_id=%s THEN (SELECT jsonb_agg(jsonb_build_object('id',s.id,'name',s.name,'reason',s.reason)
                    ORDER BY s.name_key) FROM kb_tag_suggestion s WHERE s.version_id=v.id AND s.decision IS NULL) END
        FROM kb_version v LEFT JOIN upload_session u ON u.result_version_id=v.id
        LEFT JOIN outbox_event e ON e.dedupe_key='classify:'||v.id::text WHERE v.id=ANY(%s::uuid[])
    """,
        (user, user, versions),
    )
    return {
        v: {
            "state": state or "OFF",
            "errorCode": error,
            "tags": tags,
            "suggestions": pending or [],
            "uploadId": str(upload) if upload else None,
        }
        for v, state, error, upload, tags, pending in rows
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
            tag = create_tag(db, name, access.trace_id)
            db.execute("INSERT INTO kb_version_tag VALUES (%s,%s) ON CONFLICT DO NOTHING", (version, tag))
        db.execute("UPDATE kb_tag_suggestion SET decision=%s WHERE id=%s", (accept, suggestion))
        append_audit(
            db,
            actor_kind="USER",
            actor_user_id=access.user_id,
            space_id=space,
            resource_id=item,
            version_id=version,
            action="TAG_SUGGESTION_DECIDED",
            result="SUCCESS",
            trace_id=access.trace_id,
            details={"suggestionId": str(suggestion), "accepted": accept},
        )
    elif previous != accept:
        raise AuthError(409, "TAG_ALREADY_DECIDED", "TAG_DECISION_CONFLICT", access.trace_id)
    return classifications(db, [version], access.user_id)[version]


def register_tag_settings(app, database_url):
    router = APIRouter(route_class=CatalogRoute)

    @router.get("/api/v1/upload-settings")
    def settings(request: Request):
        trace = uuid4().hex
        with auth_connection(database_url, trace, failure_reason="TAG_LIBRARY_DATABASE_ERROR") as db:
            actor = read_local_session(db, request.cookies.get(SESSION_COOKIE), trace)
            pattern, revision = db.execute("SELECT pattern,revision FROM kb_naming_rule").fetchone()
            tags = [
                dict(id=str(i), name=n, active=a)
                for i, n, a in db.execute(
                    "SELECT id,name,active FROM kb_tag WHERE active OR %s ORDER BY name_key", (actor.system_admin,)
                )
            ]
            return result(trace, {"pattern": pattern, "revision": revision, "tags": tags})

    @router.put("/api/v1/upload-settings/naming")
    def save_rule(request: Request, body: Rule):
        trace = uuid4().hex
        with (
            auth_connection(database_url, trace, failure_reason="NAMING_RULE_DATABASE_ERROR") as db,
            db.transaction(),
        ):
            actor = require_admin(db, request, trace, write=True)
            row = db.execute(
                "UPDATE kb_naming_rule SET pattern=%s,revision=revision+1 WHERE revision=%s RETURNING revision",
                (body.pattern, body.revision),
            ).fetchone()
            if not row:
                raise AuthError(
                    409,
                    "REVISION_CONFLICT",
                    "NAMING_RULE_CHANGED",
                    trace,
                    public_message="命名规则已更新，请重新打开。",
                )
            append_audit(
                db,
                actor_kind="USER",
                actor_user_id=actor.user_id,
                action="NAMING_RULE_SAVED",
                result="SUCCESS",
                trace_id=trace,
                details={"revision": row[0], "pattern": body.pattern},
            )
            return result(trace, {"revision": row[0]})

    @router.post("/api/v1/upload-settings/tags")
    def add(request: Request, body: TagName):
        trace = uuid4().hex
        with (
            auth_connection(database_url, trace, failure_reason="TAG_LIBRARY_DATABASE_ERROR") as db,
            db.transaction(),
        ):
            actor = lock_local_web_actor(db, request, trace)
            require_tag_creator(db, actor.user_id, trace)
            tag = create_tag(db, body.name, trace)
            append_audit(
                db,
                actor_kind="USER",
                actor_user_id=actor.user_id,
                action="TAG_LIBRARY_ADD",
                resource_id=tag,
                result="SUCCESS",
                trace_id=trace,
            )
            return result(trace, {"id": str(tag)})

    @router.put("/api/v1/upload-settings/tags/{tag}")
    def set_active(tag: UUID, request: Request, body: TagStatus):
        trace = uuid4().hex
        with (
            auth_connection(database_url, trace, failure_reason="TAG_LIBRARY_DATABASE_ERROR") as db,
            db.transaction(),
        ):
            actor = require_admin(db, request, trace, write=True)
            if not db.execute(
                "UPDATE kb_tag SET active=%s WHERE id=%s RETURNING id", (body.active, tag)
            ).fetchone():
                raise AuthError(404, "RESOURCE_NOT_FOUND", "TAG_NOT_FOUND", trace)
            append_audit(
                db,
                actor_kind="USER",
                actor_user_id=actor.user_id,
                action="TAG_LIBRARY_STATUS",
                resource_id=tag,
                result="SUCCESS",
                trace_id=trace,
                details={"active": body.active},
            )
            return result(trace, {"active": body.active})

    app.include_router(router)
