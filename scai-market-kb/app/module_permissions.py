import json
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, FastAPI, Query, Request
from psycopg.errors import UniqueViolation
from pydantic import Field, StringConstraints, model_validator

from app.audit import append_audit
from app.idempotency import complete_request, reserve_request
from app.local_accounts import Reason, get_user, require_admin, revision_header
from app.local_auth import AuthInput, LocalAuthRoute, auth_result
from app.module_access import effective_modules
from app.policy_routes import key_digest, replay_response
from app.web_auth import AuthError, auth_connection, digest_token


ModuleCode = Annotated[str, StringConstraints(min_length=1, max_length=48, pattern=r"^[a-z][a-z_]*$")]


class TemplateInput(AuthInput):
    name: str = Field(min_length=1, max_length=80)
    modules: list[ModuleCode] = Field(max_length=100)
    reason: Reason


class AssignmentInput(AuthInput):
    mode: Literal["PERSONAL", "ROLE", "EXTEND"] = "PERSONAL"
    modules: list[ModuleCode] | None = Field(default=None, max_length=100)
    template_id: UUID | None = Field(default=None, alias="templateId", strict=False)
    template_revision: int | None = Field(default=None, alias="templateRevision", ge=1, le=2**63 - 1)
    reason: Reason

    @model_validator(mode="after")
    def selection(self):
        if (self.modules is None) == (self.template_id is None) or (self.template_id is None) != (self.template_revision is None):
            raise ValueError("Provide a module selection or a template and its revision")
        return self


class MembershipInput(AuthInput):
    role_id: UUID = Field(alias="roleId", strict=False)
    role_revision: int = Field(alias="roleRevision", ge=1)
    member: bool
    reason: Reason


def invalid(trace, reason, message, status=400):
    code = "REVISION_CONFLICT" if status == 409 else "INVALID_ARGUMENT"
    return AuthError(status, code, reason, trace, public_message=message)


def catalog(connection):
    return [{"code": code, "label": label, "defaultEnabled": default} for code, label, default in connection.execute(
        "SELECT code,label,default_enabled FROM kb_permission_module ORDER BY display_order"
    )]


def validated_modules(connection, modules, trace):
    keys = {entry["code"] for entry in catalog(connection)}
    if "organize" in modules:
        modules = [leaf for code in modules for leaf in (["create_folder", "rename", "move"] if code == "organize" else [code])]
    if len(modules) != len(set(modules)) or not set(modules) <= keys:
        raise invalid(trace, "MODULE_SELECTION_INVALID", "权限模块未知或重复，请刷新配置。")
    return sorted(modules)


def templates(connection, template_id=None):
    return [{"id": str(key), "name": name, "builtIn": built_in, "revision": revision, "modules": modules}
            for key, name, built_in, revision, modules in connection.execute(
                """
                SELECT t.id,t.name,t.built_in,t.revision,
                       ARRAY(SELECT tm.module_code FROM kb_permission_template_module tm
                             WHERE tm.template_id=t.id ORDER BY tm.module_code)
                FROM kb_permission_template t WHERE (%s::uuid IS NULL OR t.id=%s)
                ORDER BY t.built_in DESC,t.name,t.id
                """, (template_id, template_id))]


def assignment(connection, user):
    row = connection.execute(
        "SELECT revision,template_id,template_revision,mode FROM kb_user_module_policy WHERE user_id=%s", (user,),
    ).fetchone()
    revision, template_id, template_revision, mode = row if row is not None else (0, None, None, "PERSONAL")
    roles = [{"id": str(key), "name": name} for key, name in connection.execute(
        """SELECT t.id,t.name FROM kb_permission_role_member r JOIN kb_permission_template t ON t.id=r.template_id
           WHERE r.user_id=%s ORDER BY t.name,t.id""", (user,))]
    effective = effective_modules(connection, user)
    direct = [code for (code,) in connection.execute(
        "SELECT module_code FROM kb_user_module WHERE user_id=%s ORDER BY module_code", (user,))] if row else effective
    return {"userId": str(user), "revision": revision, "templateId": str(template_id) if template_id else None,
            "templateRevision": template_revision, "mode": mode, "roles": roles, "personalModules": direct,
            "modules": effective}


def register_module_permissions(app: FastAPI, url: str) -> None:
    router = APIRouter(route_class=LocalAuthRoute)

    @router.get("/api/v1/admin/module-permissions")
    def choices(request: Request):
        trace = request.state.trace_id
        with auth_connection(url, trace, failure_reason="MODULE_CONFIG_DATABASE_ERROR") as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            require_admin(connection, request, trace)
            data = {"modules": catalog(connection), "templates": templates(connection)}
        return auth_result(data, trace)

    @router.get("/api/v1/admin/users/{user_id}/module-permissions")
    def user_modules(user_id: UUID, request: Request):
        trace = request.state.trace_id
        with auth_connection(url, trace, failure_reason="MODULE_CONFIG_DATABASE_ERROR") as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            require_admin(connection, request, trace)
            get_user(connection, user_id, trace)
            data = assignment(connection, user_id)
        return auth_result(data, trace)

    def mutate(request, body, action, target, status, change, *, user_target=None):
        trace = request.state.trace_id
        if not body.reason.isprintable():
            raise invalid(trace, "MODULE_CHANGE_REASON_INVALID", "请填写有效的变更原因。")
        revision = revision_header(request, trace) if target else None
        key = key_digest(request, trace)
        fingerprint = digest_token(json.dumps([str(target), revision, body.model_dump(mode="json")], sort_keys=True))
        with auth_connection(url, trace, failure_reason="MODULE_CONFIG_DATABASE_ERROR") as connection, connection.transaction():
            actor = require_admin(connection, request, trace, write=True, target=user_target)
            slot = (actor.user_id, action, key)
            replay = reserve_request(connection, slot, fingerprint, trace, "MODULE_CONFIG", status_code=status)
            if replay:
                return auth_result(replay_response(connection, slot, replay, trace), replay, status)
            before, data = change(connection, actor.user_id, revision, trace)
            append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, action=action, result="SUCCESS",
                         resource_id=UUID(data.get("userId") or data["id"]), trace_id=trace,
                         details={"before": before, "reason": body.reason, "response": data})
            complete_request(connection, slot, trace, status_code=status)
        return auth_result(data, trace, status)

    @router.put("/api/v1/admin/users/{user_id}/module-permissions")
    def save_user(user_id: UUID, body: AssignmentInput, request: Request):
        def change(connection, actor, revision, trace):
            get_user(connection, user_id, trace)
            before = assignment(connection, user_id)
            if before["revision"] != revision:
                raise invalid(trace, "MODULE_POLICY_REVISION_CHANGED", "模块权限已更新，请重新打开该账号。", 409)
            if body.template_id:
                connection.execute("SELECT id FROM kb_permission_template WHERE id=%s FOR SHARE", (body.template_id,)).fetchone()
                selected = templates(connection, body.template_id)
                if not selected or selected[0]["revision"] != body.template_revision:
                    raise invalid(trace, "MODULE_TEMPLATE_REVISION_CHANGED", "模板已更新，请重新选择。", 409)
                modules = selected[0]["modules"]
            else:
                modules = validated_modules(connection, body.modules, trace)
            connection.execute(
                """
                INSERT INTO kb_user_module_policy (user_id,template_id,template_revision,revision,updated_by,mode)
                VALUES (%s,%s,%s,1,%s,%s) ON CONFLICT (user_id) DO UPDATE SET template_id=EXCLUDED.template_id,
                    mode=EXCLUDED.mode,
                    template_revision=EXCLUDED.template_revision,revision=kb_user_module_policy.revision+1,
                    updated_at=clock_timestamp(),updated_by=EXCLUDED.updated_by
                """, (user_id, body.template_id, body.template_revision, actor, body.mode),
            )
            connection.execute("DELETE FROM kb_user_module WHERE user_id=%s", (user_id,))
            connection.execute("INSERT INTO kb_user_module SELECT %s,unnest(%s::text[])", (user_id, modules))
            return before, assignment(connection, user_id)
        return mutate(request, body, "MODULE_POLICY_SET", user_id, 200, change, user_target=user_id)

    @router.get("/api/v1/admin/module-templates/{role_id}/members")
    def members(role_id: UUID, request: Request, q: str = Query("", max_length=100),
                members_only: bool = True, cursor: UUID | None = None):
        trace = request.state.trace_id
        with auth_connection(url, trace) as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            require_admin(connection, request, trace)
            if not templates(connection, role_id):
                raise invalid(trace, "ROLE_UNKNOWN", "角色不存在，请刷新。")
            rows = connection.execute("""
                SELECT u.id,u.display_name,u.login_name,p.revision,r.user_id IS NOT NULL,p.mode
                FROM kb_user u LEFT JOIN kb_user_module_policy p ON p.user_id=u.id
                LEFT JOIN kb_permission_role_member r ON r.user_id=u.id AND r.template_id=%s
                WHERE u.login_name IS NOT NULL AND (NOT %s OR r.user_id IS NOT NULL)
                  AND (%s::uuid IS NULL OR u.id>%s)
                  AND (strpos(lower(u.display_name),lower(%s))>0 OR strpos(lower(u.login_name),lower(%s))>0)
                ORDER BY u.id LIMIT 51
            """, (role_id, members_only, cursor, cursor, q.strip(), q.strip())).fetchall()
            data = {"items": [{"userId": str(key), "name": name, "login": login, "revision": rev or 0,
                               "member": member, "mode": mode or "PERSONAL"}
                              for key, name, login, rev, member, mode in rows[:50]],
                    "nextCursor": str(rows[49][0]) if len(rows) > 50 else None}
        return auth_result(data, trace)

    @router.put("/api/v1/admin/users/{user_id}/role-membership")
    def membership(user_id: UUID, body: MembershipInput, request: Request):
        def change(connection, actor, revision, trace):
            get_user(connection, user_id, trace)
            before = assignment(connection, user_id)
            if before["revision"] != revision:
                raise invalid(trace, "MODULE_POLICY_REVISION_CHANGED", "员工权限已变更，请刷新成员列表。", 409)
            role = connection.execute("SELECT revision FROM kb_permission_template WHERE id=%s FOR SHARE",
                                      (body.role_id,)).fetchone()
            if not role or role[0] != body.role_revision:
                raise invalid(trace, "MODULE_TEMPLATE_REVISION_CHANGED", "角色权限已变更，请重新打开角色。", 409)
            present = any(member_role["id"] == str(body.role_id) for member_role in before["roles"])
            if body.member == present:
                raise invalid(trace, "ROLE_MEMBERSHIP_UNCHANGED", "成员状态已变更，请刷新列表。", 409)
            mode = "ROLE" if body.member and before["mode"] == "PERSONAL" else before["mode"]
            connection.execute("""
                INSERT INTO kb_user_module_policy (user_id,revision,mode,updated_by) VALUES (%s,1,%s,%s)
                ON CONFLICT (user_id) DO UPDATE SET revision=kb_user_module_policy.revision+1,
                    mode=EXCLUDED.mode,updated_by=EXCLUDED.updated_by,updated_at=clock_timestamp()
            """, (user_id, mode, actor))
            if body.member:
                connection.execute("INSERT INTO kb_permission_role_member(user_id,template_id) VALUES (%s,%s)",
                                   (user_id, body.role_id))
            else:
                connection.execute("DELETE FROM kb_permission_role_member WHERE user_id=%s AND template_id=%s",
                                   (user_id, body.role_id))
            return before, assignment(connection, user_id)
        return mutate(request, body, "MODULE_ROLE_MEMBERSHIP", user_id, 200, change, user_target=user_id)

    def save_template(request, body, template_id=None):
        def change(connection, _actor, revision, trace):
            modules = validated_modules(connection, body.modules, trace)
            name = body.name.strip()
            if not name or not name.isprintable() or not body.reason.isprintable():
                raise invalid(trace, "MODULE_TEMPLATE_NAME_INVALID", "请填写有效的模板名称及变更原因。")
            previous = None
            if template_id:
                row = connection.execute("SELECT revision,built_in FROM kb_permission_template WHERE id=%s FOR UPDATE", (template_id,)).fetchone()
                if row is None or row[0] != revision:
                    raise invalid(trace, "MODULE_TEMPLATE_REVISION_CHANGED", "模板已更新，请刷新后重试。", 409)
                if row[1]:
                    raise invalid(trace, "MODULE_TEMPLATE_BUILT_IN", "内置模板可套用，也可另存为自定义模板。")
                previous = templates(connection, template_id)[0]
                try:
                    connection.execute(
                        "UPDATE kb_permission_template SET name=%s,revision=revision+1,updated_at=clock_timestamp() WHERE id=%s",
                        (name, template_id),
                    )
                except UniqueViolation as error:
                    raise invalid(trace, "MODULE_TEMPLATE_NAME_CONFLICT", "已存在同名模板。", 409) from error
                saved = template_id
            else:
                row = connection.execute(
                    "INSERT INTO kb_permission_template (name) VALUES (%s) ON CONFLICT DO NOTHING RETURNING id", (name,),
                ).fetchone()
                if row is None:
                    raise invalid(trace, "MODULE_TEMPLATE_NAME_CONFLICT", "已存在同名模板。", 409)
                saved, = row
            connection.execute("DELETE FROM kb_permission_template_module WHERE template_id=%s", (saved,))
            connection.execute("INSERT INTO kb_permission_template_module SELECT %s,unnest(%s::text[])", (saved, modules))
            return previous, templates(connection, saved)[0]
        return mutate(request, body, "MODULE_TEMPLATE_UPDATE" if template_id else "MODULE_TEMPLATE_CREATE",
                      template_id, 200 if template_id else 201, change)

    @router.post("/api/v1/admin/module-templates", status_code=201)
    def create_template(body: TemplateInput, request: Request):
        return save_template(request, body)

    @router.put("/api/v1/admin/module-templates/{template_id}")
    def update_template(template_id: UUID, body: TemplateInput, request: Request):
        return save_template(request, body, template_id)

    app.include_router(router)
