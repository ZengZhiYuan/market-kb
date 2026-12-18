import json
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from psycopg import Connection
from pydantic import Field, model_validator

from app.audit import append_audit
from app.idempotency import complete_request, reserve_request
from app.local_accounts import AdminChangeInput, require_admin, require_revision, revision_header
from app.local_auth import AuthInput, LocalAuthRoute, auth_result, lock_local_web_actor, read_local_session
from app.policy_routes import key_digest, replay_response
from app.pilot_bootstrap import Identifier, SpaceSpec
from app.module_access import effective_modules, require_any_module, require_module
from app.space_access import SPACE_ROLE_PATH, binding_data, list_accessible_spaces, local_role_assignments, personal_space
from app.upload_validation import INDEXABLE_BLOBS, MAX_INDEX_BYTES
from app.web_auth import SESSION_COOKIE, AuthError, auth_connection, digest_token

Role = Literal["VIEWER", "EDITOR", "SPACE_ADMIN"]


class SpaceEdit(AuthInput):
    name: Identifier
    active: bool


def space_data(row):
    identity, code, name, kind, active, revision = row
    return {"id": str(identity), "code": code, "name": name, "kind": kind,
            "active": active, "revision": revision}


class LocalSpaceBinding(AuthInput):
    user_id: UUID = Field(alias="subjectId", strict=False)
    subject_type: Literal["USER"] = Field(alias="subjectType")
    role: Role


class SpaceRole(AuthInput):
    space_id: UUID = Field(alias="spaceId", strict=False)
    role: Role


class ReplaceSpaceRoles(AdminChangeInput):
    roles: list[SpaceRole] = Field(max_length=1000)

    @model_validator(mode="after")
    def validate_roles(self):
        if len({role.space_id for role in self.roles}) != len(self.roles):
            raise ValueError("Space IDs must be unique")
        return self


def lock_active_spaces(connection: Connection, spaces: list[UUID], trace: str) -> None:
    locked = connection.execute(
        "SELECT id FROM kb_space WHERE id=ANY(%s) AND active AND kind<>'PERSONAL' ORDER BY id FOR SHARE", (spaces,),
    ).fetchall()
    if len(locked) != len(spaces):
        raise AuthError(404, "RESOURCE_NOT_FOUND", "SPACE_ROLE_TARGET_NOT_ACTIVE", trace,
                        public_message="部分空间不存在或已停用，请刷新后重试。")


def put_role(connection: Connection, space: UUID, user: UUID, role: Role, actor: UUID) -> UUID:
    binding, = connection.execute(
        """
        INSERT INTO kb_space_role(space_id,user_id,role,granted_by) VALUES (%s,%s,%s,%s)
        ON CONFLICT (space_id,user_id) WHERE revoked_at IS NULL DO UPDATE
        SET role=EXCLUDED.role,
            granted_by=CASE WHEN kb_space_role.role=EXCLUDED.role THEN kb_space_role.granted_by ELSE EXCLUDED.granted_by END
        RETURNING id
        """, (space, user, role, actor),
    ).fetchone()
    return binding


def replace_roles(connection: Connection, user: UUID, body: ReplaceSpaceRoles, actor: UUID, trace: str) -> None:
    spaces = [entry.space_id for entry in body.roles]
    lock_active_spaces(connection, spaces, trace)
    connection.execute(
        """
        UPDATE kb_space_role SET revoked_at=clock_timestamp()
        WHERE user_id=%s AND revoked_at IS NULL AND NOT (space_id=ANY(%s::uuid[]))
          AND space_id IN (SELECT id FROM kb_space WHERE active AND kind<>'PERSONAL')
        """, (user, spaces),
    )
    for entry in sorted(body.roles, key=lambda value: value.space_id):
        put_role(connection, entry.space_id, user, entry.role, actor)


def register_local_spaces(app: FastAPI, database_url: str) -> None:
    router = APIRouter(route_class=LocalAuthRoute)

    @router.get("/api/v1/me")
    def me(request: Request) -> JSONResponse:
        trace = request.state.trace_id
        with auth_connection(database_url, trace, failure_reason="SPACE_PROFILE_DATABASE_ERROR") as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            session = read_local_session(connection, request.cookies.get(SESSION_COOKIE), trace)
            spaces = list_accessible_spaces(connection, None, session.user_id)
            modules = effective_modules(connection, session.user_id)
            owned = personal_space(connection, session.user_id) if "personal" in modules else None
        return auth_result({"userId": str(session.user_id), "displayName": session.display_name,
                            "systemAdmin": session.system_admin, "scopes": [], "spaces": spaces,
                            "personalSpace": owned, "modules": modules,
                            "autoTagLimits": {"contentTypes": sorted(INDEXABLE_BLOBS), "maxBytes": MAX_INDEX_BYTES}}, trace)

    @router.post("/api/v1/me/personal-space")
    def open_personal_space(request: Request) -> JSONResponse:
        trace = request.state.trace_id
        with auth_connection(database_url, trace, failure_reason="PERSONAL_SPACE_DATABASE_ERROR") as connection, connection.transaction():
            actor = lock_local_web_actor(connection, request, trace)
            require_module(connection, actor.user_id, "personal", trace)
            identity = uuid4()
            created = connection.execute(
                """
                INSERT INTO kb_space(id,code,name,kind,personal_owner_id)
                VALUES (%s,%s,'个人空间','PERSONAL',%s) ON CONFLICT (personal_owner_id) DO NOTHING RETURNING id
                """, (identity, f"personal-{identity.hex}", actor.user_id),
            ).fetchone()
            owned = personal_space(connection, actor.user_id)
            if owned is None:
                raise AuthError(404, "RESOURCE_NOT_FOUND", "PERSONAL_SPACE_INACTIVE", trace,
                                public_message="个人空间当前不可用。")
            if created:
                append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, space_id=identity,
                             resource_id=identity, action="PERSONAL_SPACE_CREATE", result="SUCCESS", trace_id=trace)
        return auth_result(owned, trace)

    @router.get("/api/v1/admin/spaces")
    def admin_spaces(request: Request, cursor: UUID | None = None, limit: int = Query(50, ge=1, le=100)) -> JSONResponse:
        trace = request.state.trace_id
        with auth_connection(database_url, trace, failure_reason="SPACE_CONFIG_LIST_DATABASE_ERROR") as connection:
            actor = require_admin(connection, request, trace)
            require_any_module(connection, actor.user_id, ("space_roles", "source_config"), trace)
            rows = connection.execute(
                """
                SELECT id,code,name,kind,active,xmin::text::bigint FROM kb_space WHERE kind<>'PERSONAL' AND (%s::uuid IS NULL OR id>%s)
                ORDER BY id LIMIT %s
                """, (cursor, cursor, limit + 1),
            ).fetchall()
        return auth_result({"items": [space_data(row) for row in rows[:limit]],
                            "nextCursor": str(rows[limit - 1][0]) if len(rows) > limit else None}, trace)

    def save_space(request: Request, body: SpaceSpec | SpaceEdit, space_id: UUID | None = None):
        trace = request.state.trace_id
        revision = revision_header(request, trace) if space_id else None
        action = "SPACE_UPDATE" if space_id else "SPACE_CREATE"
        key = key_digest(request, trace)
        fingerprint = digest_token(json.dumps([str(space_id), revision, body.model_dump()], sort_keys=True))
        with auth_connection(database_url, trace) as connection, connection.transaction():
            actor = require_admin(connection, request, trace, write=True, module="space_roles")
            slot = (actor.user_id, action, key)
            replay = reserve_request(connection, slot, fingerprint, trace, "SPACE")
            if replay:
                return auth_result(replay_response(connection, slot, replay, trace), replay)
            if not body.name.isprintable():
                raise AuthError(400, "INVALID_ARGUMENT", "SPACE_NAME_INVALID", trace, public_message="空间名称不能包含控制字符。")
            before = None
            if isinstance(body, SpaceSpec):
                row = connection.execute(
                    """INSERT INTO kb_space(code,name,kind) VALUES (%s,%s,%s) ON CONFLICT(code) DO NOTHING
                       RETURNING id,code,name,kind,active,xmin::text::bigint""",
                    (body.code, body.name, body.kind),
                ).fetchone()
                if not row:
                    raise AuthError(422, "INVALID_ARGUMENT", "SPACE_CODE_EXISTS", trace,
                                    public_message="空间编码已被使用，请换一个编码或重新启用已有空间。")
                space_id = row[0]
                put_role(connection, space_id, actor.user_id, "SPACE_ADMIN", actor.user_id)
                connection.execute("UPDATE kb_user SET revision=revision+1,updated_at=clock_timestamp() WHERE id=%s",
                                   (actor.user_id,))
            else:
                # PostgreSQL changes xmin on every row update, including concurrent naming changes.
                current = connection.execute(
                    """SELECT id,code,name,kind,active,xmin::text::bigint FROM kb_space
                       WHERE id=%s AND kind<>'PERSONAL' FOR UPDATE""", (space_id,),
                ).fetchone()
                if not current:
                    raise AuthError(404, "RESOURCE_NOT_FOUND", "SPACE_NOT_FOUND", trace)
                before = space_data(current)
                if before["revision"] != revision:
                    raise AuthError(409, "REVISION_CONFLICT", "SPACE_VERSION_CHANGED", trace,
                                    public_message="空间已被修改，请刷新后重试。")
                row = connection.execute(
                    """UPDATE kb_space SET name=%s,active=%s WHERE id=%s
                       RETURNING id,code,name,kind,active,xmin::text::bigint""",
                    (body.name, body.active, space_id),
                ).fetchone()
            data = space_data(row)
            append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, space_id=space_id,
                         resource_id=space_id, action=action, result="SUCCESS", trace_id=trace,
                         details={"before": before, "response": data})
            complete_request(connection, slot, trace)
        return auth_result(data, trace)

    @router.post("/api/v1/admin/spaces")
    def create_space(request: Request, body: SpaceSpec):
        return save_space(request, body)

    @router.patch("/api/v1/admin/spaces/{space_id}")
    def update_space(request: Request, space_id: UUID, body: SpaceEdit):
        return save_space(request, body, space_id)

    @router.get("/api/v1/admin/spaces/{space_id}/members")
    def members(request: Request, space_id: UUID, q: str = Query("", max_length=128),
                cursor: UUID | None = None, limit: int = Query(30, ge=1, le=100)):
        trace = request.state.trace_id
        with auth_connection(database_url, trace) as connection, connection.transaction():
            require_admin(connection, request, trace, module="space_roles")
            lock_active_spaces(connection, [space_id], trace)
            rows = connection.execute(
                """SELECT u.id,u.display_name,u.login_name,u.revision,r.id,r.role,u.status
                   FROM kb_user u LEFT JOIN kb_space_role r
                     ON r.user_id=u.id AND r.space_id=%s AND r.revoked_at IS NULL
                   WHERE (%s::uuid IS NULL OR u.id>%s)
                     AND (r.id IS NOT NULL OR u.status='ACTIVE')
                     AND (%s='' OR strpos(lower(u.display_name),lower(%s))>0 OR strpos(lower(u.login_name),lower(%s))>0)
                     AND (%s<>'' OR r.id IS NOT NULL)
                   ORDER BY u.id LIMIT %s""",
                (space_id, cursor, cursor, *([q.strip()] * 4), limit + 1),
            ).fetchall()
        return auth_result({"items": [{"userId": str(user), "displayName": name, "loginName": login,
                                       "revision": rev, "bindingId": str(binding) if binding else None,
                                       "role": role, "status": status}
                                      for user, name, login, rev, binding, role, status in rows[:limit]],
                            "nextCursor": str(rows[limit - 1][0]) if len(rows) > limit else None}, trace)

    def change(request: Request, action: str, *, user: UUID | None = None, space: UUID | None = None,
               body: ReplaceSpaceRoles | LocalSpaceBinding | None = None, binding: UUID | None = None) -> JSONResponse:
        trace = request.state.trace_id
        revision = revision_header(request, trace)
        key = key_digest(request, trace)
        fingerprint = digest_token(json.dumps([str(space), str(user), str(binding), revision,
                                              body.model_dump(mode="json") if body else None], sort_keys=True))
        with auth_connection(database_url, trace, failure_reason="SPACE_ROLE_DATABASE_ERROR") as connection, connection.transaction():
            if binding is not None:
                # Retain revoked rows so a DELETE replay can still resolve its original subject.
                require_admin(connection, request, trace, module="space_roles")
                owner = connection.execute(
                    "SELECT user_id FROM kb_space_role WHERE id=%s AND space_id=%s AND user_id IS NOT NULL",
                    (binding, space),
                ).fetchone()
                if owner is None:
                    raise AuthError(404, "RESOURCE_NOT_FOUND", "SPACE_ROLE_BINDING_NOT_FOUND", trace)
                user, = owner
            actor = require_admin(connection, request, trace, write=True, target=user, module="space_roles")
            slot = (actor.user_id, action, key)
            replay = reserve_request(connection, slot, fingerprint, trace, "SPACE_ROLE")
            if replay is not None:
                return auth_result(replay_response(connection, slot, replay, trace), replay)
            account = require_revision(connection, user, revision, trace)
            grants_roles = isinstance(body, LocalSpaceBinding) or isinstance(body, ReplaceSpaceRoles) and bool(body.roles)
            if account["status"] == "DISABLED" and grants_roles:
                raise AuthError(422, "ACTION_FORBIDDEN", "SPACE_ROLE_ACCOUNT_DISABLED", trace, public_message="请先启用该账号。")
            before = local_role_assignments(connection, user)
            resource = user
            if isinstance(body, ReplaceSpaceRoles):
                replace_roles(connection, user, body, actor.user_id, trace)
                data = {}
            elif isinstance(body, LocalSpaceBinding):
                lock_active_spaces(connection, [space], trace)
                resource = put_role(connection, space, user, body.role, actor.user_id)
                data = binding_data(space, resource, "USER", user, body.role, False)
            else:
                changed = connection.execute(
                    """
                    UPDATE kb_space_role SET revoked_at=clock_timestamp()
                    WHERE id=%s AND space_id=%s AND user_id=%s AND revoked_at IS NULL RETURNING id
                    """, (binding, space, user),
                ).fetchone()
                if changed is None:
                    raise AuthError(404, "RESOURCE_NOT_FOUND", "SPACE_ROLE_BINDING_NOT_FOUND", trace)
                resource = binding
                data = {"id": str(binding), "deleted": True}
            new_revision, = connection.execute(
                "UPDATE kb_user SET revision=revision+1,updated_at=clock_timestamp() WHERE id=%s RETURNING revision",
                (user,),
            ).fetchone()
            data.update(userId=str(user), revision=new_revision)
            after = local_role_assignments(connection, user)
            details = {"before": before, "after": after, "response": data}
            if isinstance(body, ReplaceSpaceRoles):
                data["roles"] = after
                if body.reason is not None:
                    details["reason"] = body.reason
            append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, action=action, result="SUCCESS",
                         space_id=space, resource_id=resource, trace_id=trace, details=details)
            complete_request(connection, slot, trace)
        return auth_result(data, trace)

    @router.put(SPACE_ROLE_PATH)
    def put_space_role(space_id: UUID, body: LocalSpaceBinding, request: Request) -> JSONResponse:
        return change(request, "SPACE_ROLE_SET", user=body.user_id, space=space_id, body=body)

    @router.delete(f"{SPACE_ROLE_PATH}/{{binding_id}}")
    def delete_space_role(space_id: UUID, binding_id: UUID, request: Request) -> JSONResponse:
        return change(request, "SPACE_ROLE_REVOKE", space=space_id, binding=binding_id)

    @router.put("/api/v1/admin/users/{user_id}/space-roles")
    def replace_space_roles(user_id: UUID, body: ReplaceSpaceRoles, request: Request) -> JSONResponse:
        return change(request, "SPACE_ROLES_REPLACE", user=user_id, body=body)

    app.include_router(router)
