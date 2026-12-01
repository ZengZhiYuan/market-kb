import json
import logging
from collections.abc import Awaitable, Callable
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from psycopg import Connection
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.audit import append_audit
from app.dingtalk import DingTalkClient, DingTalkConfig
from app.idempotency import complete_request, request_key_digest, reserve_request
from app.web_auth import (
    PRIVATE_HEADERS,
    SESSION_COOKIE,
    AuthError,
    auth_connection,
    digest_token,
    lock_web_session,
    read_web_session,
    require_oauth,
    verify_web_csrf,
)

LOGGER = logging.getLogger(__name__)
SPACE_ROLES = ("VIEWER", "EDITOR", "SPACE_ADMIN")
SPACE_ROLE_PATH = "/api/v1/admin/spaces/{space_id}/roles"


class SpaceBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_type: Literal["USER", "DEPARTMENT", "ROLE"] = Field(alias="subjectType")
    subject_id: UUID = Field(alias="subjectId")
    include_descendants: StrictBool = Field(default=False, alias="includeDescendants")
    role: Literal["VIEWER", "EDITOR", "SPACE_ADMIN"]


ORGANIZATION_MEMBERSHIP_CTES = """
        memberships AS (
            SELECT u.id, u.kind, u.parent_id, m.role_scope_department_ids
            FROM public.org_membership m
            JOIN public.org_unit u ON u.id = m.unit_id AND u.corp_id = m.corp_id
            WHERE m.corp_id = %(corp_id)s AND m.user_id = %(user_id)s AND u.active
        ), department_ancestors (id, parent_id) AS (
            SELECT id, parent_id FROM memberships WHERE kind = 'DEPARTMENT'
            UNION
            SELECT u.id, u.parent_id FROM department_ancestors a
            JOIN public.org_unit u ON u.id = a.parent_id
            WHERE u.corp_id = %(corp_id)s AND u.kind = 'DEPARTMENT' AND u.active
        ), role_department_scope (role_id, department_id) AS (
            SELECT m.id, u.id FROM memberships m JOIN public.org_unit u
              ON u.ding_unit_id = ANY(m.role_scope_department_ids)
            WHERE m.kind = 'ROLE' AND u.corp_id = %(corp_id)s AND u.kind = 'DEPARTMENT' AND u.active
            UNION
            SELECT r.role_id, u.id FROM role_department_scope r JOIN public.org_unit u
              ON u.parent_id = r.department_id
            WHERE u.corp_id = %(corp_id)s AND u.kind = 'DEPARTMENT' AND u.active
        ), mapped_departments AS (
            SELECT DISTINCT b.space_id, b.unit_id
            FROM public.kb_space_role b JOIN public.org_unit u ON u.id = b.unit_id
            WHERE u.corp_id = %(corp_id)s AND u.kind = 'DEPARTMENT'
        )
"""

SPACE_UNIT_MATCH = """
    (b.include_descendants AND b.unit_id IN (SELECT id FROM department_ancestors))
    OR EXISTS (
        SELECT FROM memberships m WHERE m.id = b.unit_id AND (
            m.kind = 'DEPARTMENT' OR cardinality(m.role_scope_department_ids) = 0 OR (
                EXISTS (SELECT FROM mapped_departments a WHERE a.space_id = b.space_id)
                AND NOT EXISTS (
                    SELECT FROM mapped_departments a WHERE a.space_id = b.space_id AND NOT EXISTS (
                        SELECT FROM role_department_scope r
                        WHERE r.role_id = m.id AND r.department_id = a.unit_id
                    )
                )
            )
        )
    )
"""


def list_accessible_spaces(
    connection: Connection, corp_id: str | None, user_id: UUID, *, space_id: UUID | None = None,
) -> list[dict[str, str]]:
    if corp_id is None:
        return [
            {"id": str(identity), "code": code, "name": name, "kind": kind, "role": role}
            for identity, code, name, kind, role in connection.execute(
                """
                SELECT s.id,s.code,s.name,s.kind,r.role FROM public.kb_space_role r
                JOIN public.kb_space s ON s.id=r.space_id JOIN public.kb_user u ON u.id=r.user_id
                WHERE r.user_id=%s AND r.revoked_at IS NULL AND s.active AND u.status='ACTIVE' AND s.kind<>'PERSONAL'
                  AND (%s::uuid IS NULL OR s.id=%s) ORDER BY s.code
                """, (user_id, space_id, space_id),
            )
        ]
    rows = connection.execute(
        f"""
        WITH RECURSIVE {ORGANIZATION_MEMBERSHIP_CTES}, effective_roles AS (
            SELECT b.space_id, max(CASE b.role WHEN 'VIEWER' THEN 1 WHEN 'EDITOR' THEN 2 WHEN 'SPACE_ADMIN' THEN 3 END) AS rank
            FROM public.kb_space_role b
            WHERE (%(space_id)s::uuid IS NULL OR b.space_id = %(space_id)s::uuid)
              AND (b.user_id = %(user_id)s OR {SPACE_UNIT_MATCH})
            GROUP BY b.space_id
        )
        SELECT s.id, s.code, s.name, s.kind, r.rank
        FROM public.kb_space s JOIN effective_roles r ON r.space_id = s.id
        WHERE s.active AND s.kind<>'PERSONAL' ORDER BY s.code
        """,
        {"corp_id": corp_id, "user_id": user_id, "space_id": space_id},
    )
    return [
        {"id": str(space_id), "code": code, "name": name, "kind": kind, "role": SPACE_ROLES[rank - 1]}
        for space_id, code, name, kind, rank in rows
    ]


def personal_space(connection: Connection, user: UUID) -> dict[str, str] | None:
    row = connection.execute(
        """
        SELECT s.id,s.code,s.name FROM public.kb_space s JOIN public.kb_user u ON u.id=s.personal_owner_id
        WHERE s.personal_owner_id=%s AND s.kind='PERSONAL' AND s.active AND u.status='ACTIVE'
        """, (user,),
    ).fetchone()
    if row is None:
        return None
    identity, code, name = row
    return {"id": str(identity), "code": code, "name": name, "kind": "PERSONAL", "role": "EDITOR"}


def local_role_assignments(connection: Connection, user: UUID) -> list[dict]:
    return [
        {"id": str(binding), "spaceId": str(space), "code": code, "name": name, "kind": kind, "active": active, "role": role}
        for binding, space, code, name, kind, active, role in connection.execute(
            """
            SELECT r.id,s.id,s.code,s.name,s.kind,s.active,r.role FROM public.kb_space_role r
            JOIN public.kb_space s ON s.id=r.space_id WHERE r.user_id=%s AND r.revoked_at IS NULL ORDER BY s.code
            """, (user,),
        )
    ]


def matching_space_units(
    connection: Connection, corp_id: str, user_id: UUID, space_id: UUID,
) -> set[tuple[UUID, bool]]:
    return set(connection.execute(
        f"""
        WITH RECURSIVE {ORGANIZATION_MEMBERSHIP_CTES}
        SELECT b.unit_id, b.include_descendants FROM (
            SELECT %(space_id)s::uuid AS space_id, id AS unit_id, false AS include_descendants FROM memberships
            UNION
            SELECT %(space_id)s::uuid, id, true FROM department_ancestors
        ) AS b WHERE {SPACE_UNIT_MATCH}
        """,
        {"corp_id": corp_id, "user_id": user_id, "space_id": space_id},
    ).fetchall())


def invalid_request(reason: str, trace_id: str) -> AuthError:
    return AuthError(400, "INVALID_ARGUMENT", reason, trace_id, public_message="空间绑定请求参数无效。")


def binding_data(
    space_id: UUID, binding_id: UUID, subject_type: str, subject_id: UUID, role: str, descendants: bool
) -> dict[str, object]:
    return {
        "id": str(binding_id), "spaceId": str(space_id), "subjectType": subject_type, "subjectId": str(subject_id),
        "role": role, "includeDescendants": descendants,
    }


def upsert_binding(
    connection: Connection, space_id: UUID, actor_id: UUID, corp_id: str, binding: SpaceBinding, trace_id: str
) -> tuple[UUID, dict[str, object] | None, dict[str, object]]:
    subject_id = binding.subject_id
    if binding.subject_type == "USER":
        subject = connection.execute(
            "SELECT id FROM public.org_user WHERE id = %s AND corp_id = %s AND status = 'ACTIVE'",
            (subject_id, corp_id),
        ).fetchone()
        user_id, unit_id = subject_id, None
    else:
        subject = connection.execute(
            "SELECT id FROM public.org_unit WHERE id = %s AND corp_id = %s AND kind = %s AND active",
            (subject_id, corp_id, binding.subject_type),
        ).fetchone()
        user_id, unit_id = None, subject_id
    if subject is None:
        raise AuthError(404, "RESOURCE_NOT_FOUND", "SPACE_ROLE_SUBJECT_NOT_FOUND", trace_id)

    existing = connection.execute(
        """
        SELECT id, include_descendants FROM public.kb_space_role
        WHERE space_id = %s AND user_id IS NOT DISTINCT FROM %s AND unit_id IS NOT DISTINCT FROM %s AND role = %s
        """,
        (space_id, user_id, unit_id, binding.role),
    ).fetchone()
    before = None
    if existing is not None:
        existing_id, existing_descendants = existing
        before = binding_data(space_id, existing_id, binding.subject_type, subject_id, binding.role, existing_descendants)
        if existing_descendants == binding.include_descendants:
            return existing_id, before, before

    (binding_id,) = connection.execute(
        """
        INSERT INTO public.kb_space_role (space_id, user_id, unit_id, include_descendants, role, granted_by)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT ON CONSTRAINT kb_space_role_unique DO UPDATE
            SET include_descendants = EXCLUDED.include_descendants, granted_by = EXCLUDED.granted_by
        RETURNING id
        """,
        (space_id, user_id, unit_id, binding.include_descendants, binding.role, actor_id),
    ).fetchone()
    return binding_id, before, binding_data(
        space_id, binding_id, binding.subject_type, subject_id, binding.role, binding.include_descendants
    )


def revoke_binding(
    connection: Connection, space_id: UUID, binding_id: UUID, corp_id: str, trace_id: str
) -> dict[str, object]:
    row = connection.execute(
        """
        WITH target AS (
            SELECT b.id, coalesce(u.kind, 'USER') AS subject_type, coalesce(b.user_id, b.unit_id) AS subject_id,
                   b.role, b.include_descendants
            FROM public.kb_space_role b
            LEFT JOIN public.org_unit u ON u.id = b.unit_id AND u.corp_id = %s
            LEFT JOIN public.org_user e ON e.id = b.user_id AND e.corp_id = %s
            WHERE b.space_id = %s AND b.id = %s AND (u.id IS NOT NULL OR e.id IS NOT NULL)
        )
        DELETE FROM public.kb_space_role b USING target t WHERE b.id = t.id
        RETURNING t.subject_type, t.subject_id, t.role, t.include_descendants
        """,
        (corp_id, corp_id, space_id, binding_id),
    ).fetchone()
    if row is None:
        raise AuthError(404, "RESOURCE_NOT_FOUND", "SPACE_ROLE_BINDING_NOT_FOUND", trace_id)
    return binding_data(space_id, binding_id, *row)


def require_space_admin_configuration(
    connection: Connection, config: DingTalkConfig, request: Request, space_id: UUID, trace_id: str
) -> UUID:
    token = request.cookies.get(SESSION_COOKIE)
    current = read_web_session(connection, config, token, trace_id)
    verify_web_csrf(request, token, trace_id)

    lock_web_session(connection, current)
    admin = connection.execute(
        "SELECT user_id FROM public.kb_system_admin WHERE user_id = %s FOR SHARE", (current.user_id,),
    ).fetchone()
    if admin is None:
        raise AuthError(403, "ACTION_FORBIDDEN", "SYSTEM_ADMIN_REQUIRED", trace_id)
    space = connection.execute(
        "SELECT id FROM public.kb_space WHERE id = %s AND active FOR NO KEY UPDATE", (space_id,),
    ).fetchone()
    if space is None:
        raise AuthError(404, "RESOURCE_NOT_FOUND", "SPACE_NOT_FOUND", trace_id)
    read_web_session(connection, config, token, trace_id)
    return current.user_id


class SpaceAccessRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle = super().get_route_handler()

        async def validate(request: Request) -> Response:
            try:
                return await handle(request)
            except RequestValidationError:
                raise invalid_request("SPACE_ROLE_REQUEST_INVALID", uuid4().hex) from None

        return validate


def register_space_access(app: FastAPI, database_url: str, oauth: DingTalkClient | None) -> None:
    router = APIRouter(route_class=SpaceAccessRoute)

    @router.get("/api/v1/me")
    def me(request: Request) -> JSONResponse:
        trace_id = uuid4().hex
        config = require_oauth(oauth, trace_id).config
        with auth_connection(database_url, trace_id, failure_reason="SPACE_PROFILE_DATABASE_ERROR") as connection:
            with connection.transaction():
                connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                current = read_web_session(connection, config, request.cookies.get(SESSION_COOKIE), trace_id)
                spaces = list_accessible_spaces(connection, config.corp_id, current.user_id)
                system_admin = connection.execute(
                    "SELECT EXISTS (SELECT FROM public.kb_system_admin WHERE user_id = %s)", (current.user_id,),
                ).fetchone()[0]
        return JSONResponse(
            {"traceId": trace_id, "data": {
                "userId": str(current.user_id), "displayName": current.display_name, "scopes": current.scopes,
                "systemAdmin": system_admin, "spaces": spaces,
            }},
            headers=PRIVATE_HEADERS,
        )

    def change_role(
        request: Request, space_id: UUID, *, binding: SpaceBinding | None = None, binding_id: UUID | None = None
    ) -> JSONResponse:
        trace_id = uuid4().hex
        config = require_oauth(oauth, trace_id).config
        key_digest = request_key_digest(request)
        if key_digest is None:
            raise invalid_request("SPACE_ROLE_IDEMPOTENCY_KEY_INVALID", trace_id)
        if binding is not None and binding.include_descendants and binding.subject_type != "DEPARTMENT":
            raise invalid_request("SPACE_ROLE_DESCENDANTS_INVALID", trace_id)
        action = "SPACE_ROLE_SET" if binding is not None else "SPACE_ROLE_REVOKE"
        digest_input = [str(space_id), binding.model_dump(mode="json") if binding is not None else str(binding_id)]
        request_digest = digest_token(json.dumps(digest_input, sort_keys=True, separators=(",", ":")))

        with (
            auth_connection(database_url, trace_id, failure_reason="SPACE_ROLE_DATABASE_ERROR") as connection,
            connection.transaction(),
        ):
            actor_id = require_space_admin_configuration(connection, config, request, space_id, trace_id)
            slot = (actor_id, action, key_digest)
            replay_trace = reserve_request(connection, slot, request_digest, trace_id, "SPACE_ROLE")
            if replay_trace is not None:
                result = connection.execute(
                    """
                    SELECT resource_id, details -> 'after' FROM public.audit_event
                    WHERE trace_id = %s AND actor_user_id = %s AND space_id = %s AND action = %s
                      AND result = 'SUCCESS' AND resource_id IS NOT NULL AND details ? 'after'
                    """,
                    (replay_trace, actor_id, space_id, action),
                ).fetchone()
                if (
                    result is None
                    or (binding is None and result[1] is not None)
                    or (binding is not None and not isinstance(result[1], dict))
                ):
                    raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "SPACE_ROLE_IDEMPOTENCY_RESULT_MISSING", trace_id)
                binding_id, after = result
            else:
                if binding is not None:
                    binding_id, before, after = upsert_binding(
                        connection, space_id, actor_id, config.corp_id, binding, trace_id
                    )
                else:
                    before, after = revoke_binding(connection, space_id, binding_id, config.corp_id, trace_id), None
                append_audit(
                    connection, actor_kind="USER", actor_user_id=actor_id, action=action, result="SUCCESS",
                    trace_id=trace_id, space_id=space_id, resource_id=binding_id, details={"before": before, "after": after},
                )
                complete_request(connection, slot, trace_id)

        result_trace = replay_trace or trace_id
        LOGGER.info(
            "space_role_configured trace_id=%s result_trace_id=%s actor_user_id=%s space_id=%s binding_id=%s action=%s",
            trace_id, result_trace, actor_id, space_id, binding_id, action,
        )
        data = {"id": str(binding_id), "deleted": True} if after is None else after
        return JSONResponse({"traceId": result_trace, "data": data}, headers=PRIVATE_HEADERS)

    @router.put(SPACE_ROLE_PATH)
    def put_role(request: Request, space_id: UUID, binding: SpaceBinding) -> JSONResponse:
        return change_role(request, space_id, binding=binding)

    @router.delete(f"{SPACE_ROLE_PATH}/{{binding_id}}")
    def delete_role(request: Request, space_id: UUID, binding_id: UUID) -> JSONResponse:
        return change_role(request, space_id, binding_id=binding_id)

    app.include_router(router)
