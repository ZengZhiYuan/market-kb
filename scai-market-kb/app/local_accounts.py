import argparse
import json
import logging
import re
import secrets
from typing import Annotated, Callable, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from psycopg import Connection
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
from pydantic import Field, StringConstraints, ValidationError, field_validator, model_validator

from app.audit import append_audit
from app.module_access import effective_modules, require_module
from app.config import require_database_url
from app.dingtalk.employee.binding_state import cleanup_revoked_dws, revoke_employee_grant
from app.idempotency import complete_request, request_key_digest, reserve_request
from app.local_auth import (
    ENROLLMENT_SECONDS, AuthInput, LocalAuthRoute, LocalSession, NamedLoginInput, auth_result, login_key, read_local_session,
    require_password_login, scan_only,
)
from app.space_access import local_role_assignments
from app.web_auth import SESSION_COOKIE, AuthError, auth_connection, digest_token, verify_web_csrf


ADMIN_USERS_PATH = "/api/v1/admin/users"
USER_FIELDS = "id, login_name, display_name, status, revision, login_method"
REVISION_PATTERN = re.compile(r'(?:([0-9]{1,19})|"([0-9]{1,19})")')
DisplayName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Change = Callable[[Connection, UUID, str], tuple[dict, dict]]
LOGGER = logging.getLogger(__name__)


class UserCreate(NamedLoginInput):
    display_name: DisplayName = Field(alias="displayName")
    existing_user_id: UUID | None = Field(None, alias="existingUserId", strict=False)

    @field_validator("display_name")
    @classmethod
    def validate_display_name(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("Invalid display name")
        return value


class AdminChangeInput(AuthInput):
    reason: Reason | None = None

    @field_validator("reason")
    @classmethod
    def printable_reason(cls, value: str | None) -> str | None:
        if value is not None and not value.isprintable():
            raise ValueError("Invalid change reason")
        return value


class UserUpdate(AdminChangeInput):
    display_name: DisplayName | None = Field(None, alias="displayName")
    status: Literal["ACTIVE", "DISABLED"] | None = None

    @model_validator(mode="after")
    def valid_change(self):
        if ((self.display_name is None and self.status is None)
                or (self.display_name is not None and not self.display_name.isprintable())):
            raise ValueError("Invalid account change")
        return self


class EnrollmentIssue(AdminChangeInput):
    kind: Literal["ACTIVATE", "RESET"]


def account_conflict(trace: str, reason: str, message: str) -> AuthError:
    return AuthError(409, "ACCOUNT_STATE_CONFLICT", reason, trace, public_message=message)


def user_data(row: dict) -> dict:
    return {"userId": str(row["id"]), "loginName": row["login_name"], "displayName": row["display_name"],
            "status": row["status"], "revision": row["revision"], "loginMethod": row["login_method"]}


def get_user(connection: Connection, user: UUID, trace: str) -> dict:
    with connection.cursor(row_factory=dict_row) as cursor:
        target = cursor.execute(f"SELECT {USER_FIELDS} FROM kb_user WHERE id=%s", (user,)).fetchone()
    if target is None:
        raise AuthError(404, "RESOURCE_NOT_FOUND", "LOCAL_ACCOUNT_NOT_FOUND", trace)
    return target


def require_admin(connection: Connection, request: Request, trace: str, *, write: bool = False,
                  target: UUID | None = None, module: str | None = None) -> LocalSession:
    token = request.cookies.get(SESSION_COOKIE)
    actor = read_local_session(connection, token, trace)
    if not actor.system_admin:
        raise AuthError(403, "ACTION_FORBIDDEN", "SYSTEM_ADMIN_REQUIRED", trace)
    if write:
        verify_web_csrf(request, token, trace)
        # Credential transitions lock the user before touching sessions or enrollment rows.
        users = [actor.user_id] if target is None or target == actor.user_id else [actor.user_id, target]
        connection.execute("SELECT id FROM kb_user WHERE id=ANY(%s) ORDER BY id FOR UPDATE", (users,)).fetchall()
        actor = read_local_session(connection, token, trace)
        allowed = connection.execute("SELECT user_id FROM kb_system_admin WHERE user_id=%s AND revoked_at IS NULL FOR SHARE",
                                     (actor.user_id,)).fetchone()
        if allowed is None:
            raise AuthError(403, "ACTION_FORBIDDEN", "SYSTEM_ADMIN_REQUIRED", trace)
    if module is not None:
        require_module(connection, actor.user_id, module, trace)
    return actor


def revision_header(request: Request, trace: str) -> int:
    headers = request.headers.getlist("If-Match")
    match = REVISION_PATTERN.fullmatch(headers[0]) if len(headers) == 1 else None
    if match is None or int(match[1] or match[2]) > 2**63 - 1:
        raise AuthError(400, "INVALID_ARGUMENT", "LOCAL_ACCOUNT_REVISION_INVALID", trace,
                        public_message="请提供当前账号修订号。")
    return int(match[1] or match[2])


def require_revision(connection: Connection, target: UUID, revision: int, trace: str) -> dict:
    row = get_user(connection, target, trace)
    if row["revision"] != revision:
        raise AuthError(409, "REVISION_CONFLICT", "LOCAL_ACCOUNT_REVISION_CHANGED", trace, public_message="账号已更新，请刷新后重试。")
    return row


def create_account(connection: Connection, body: UserCreate, trace: str, *, new_user_id: UUID | None = None) -> UUID:
    values = (body.login_name, login_key(body.login_name), body.display_name)
    try:
        if body.existing_user_id is None:
            user, = connection.execute(
                """INSERT INTO kb_user (id,login_name,login_name_key,display_name)
                   VALUES (coalesce(%s::uuid,gen_random_uuid()),%s,%s,%s) RETURNING id""",
                (new_user_id, *values),
            ).fetchone()
            return user
        adopted = connection.execute(
            """
            UPDATE kb_user SET login_name=%s,login_name_key=%s,display_name=%s,status='PENDING',
                                      revision=revision+1,updated_at=clock_timestamp()
            WHERE id=%s AND status='DISABLED' AND login_name IS NULL RETURNING id
            """, (*values, body.existing_user_id),
        ).fetchone()
        if adopted is None:
            raise account_conflict(trace, "LOCAL_HISTORICAL_USER_NOT_ADOPTABLE", "该历史账号无法开通，请核对用户 ID 和状态。")
        return adopted[0]
    except UniqueViolation as error:
        if error.diag.constraint_name != "kb_user_login_name_key_key":
            raise
        raise AuthError(409, "LOGIN_NAME_CONFLICT", "LOCAL_LOGIN_NAME_EXISTS", trace, public_message="登录名已存在。") from None


def revoke_sessions_and_codes(connection: Connection, user: UUID) -> None:
    connection.execute("UPDATE auth_session SET revoked_at=clock_timestamp() WHERE user_id=%s AND revoked_at IS NULL", (user,))
    connection.execute("UPDATE auth_request SET consumed_at=clock_timestamp() WHERE user_id=%s AND consumed_at IS NULL", (user,))


def revoke_enrollment(connection: Connection, user: UUID) -> None:
    connection.execute(
        """
        UPDATE auth_enrollment SET revoked_at=clock_timestamp()
        WHERE user_id=%s AND revoked_at IS NULL AND consumed_at IS NULL
        """, (user,),
    )


def require_alternate_admin(connection: Connection, user: UUID, trace: str) -> None:
    connection.execute("SELECT pg_advisory_xact_lock(7011,23)")
    last_admin, = connection.execute(
        """SELECT EXISTS (SELECT FROM kb_system_admin WHERE user_id=%s AND revoked_at IS NULL)
                  AND NOT EXISTS (SELECT FROM kb_system_admin a JOIN kb_user u ON u.id=a.user_id
                                  WHERE a.user_id<>%s AND a.revoked_at IS NULL AND u.status='ACTIVE'
                                    AND (NOT %s OR u.login_method='DINGTALK'))""",
        (user, user, scan_only()),
    ).fetchone()
    if last_admin:
        raise account_conflict(trace, "LOCAL_LAST_ADMIN", "请先保留另一名有效的系统管理员。")


def update_account(connection: Connection, user: UUID, row: dict, body: UserUpdate, trace: str,
                   *, cleanup: list[tuple[UUID | None, tuple[UUID, str] | None]] | None = None) -> dict:
    status = row["status"]
    if body.status == "DISABLED" and status != "DISABLED":
        require_alternate_admin(connection, user, trace)
        revoke_sessions_and_codes(connection, user)
        revoke_enrollment(connection, user)
        revoked = revoke_employee_grant(connection, user)
        if cleanup is not None:
            cleanup.append(revoked)
        status = "DISABLED"
    if body.status == "ACTIVE" and status == "DISABLED":
        if row["login_name"] is None:
            raise account_conflict(trace, "LOCAL_ACCOUNT_LOGIN_REQUIRED", "请先为该历史账号配置登录名。")
        status = "PENDING"
    connection.execute(
        """
        UPDATE kb_user SET display_name=coalesce(%s,display_name),status=%s,
             password_hash=CASE WHEN %s='DISABLED' THEN NULL ELSE password_hash END,
             revision=revision+1,updated_at=clock_timestamp() WHERE id=%s
        """, (body.display_name, status, status, user),
    )
    return user_data(get_user(connection, user, trace))


def issue_credential(connection: Connection, user: UUID, issuer: UUID, kind: str) -> tuple[dict, str]:
    revoke_enrollment(connection, user)
    token = secrets.token_urlsafe(32)
    credential, expires = connection.execute(
        """
        INSERT INTO auth_enrollment (user_id,issued_by,kind,token_digest,expires_at)
        VALUES (%s,%s,%s,%s,clock_timestamp()+make_interval(secs => %s)) RETURNING id,expires_at
        """, (user, issuer, kind, digest_token(token), ENROLLMENT_SECONDS),
    ).fetchone()
    return {"credentialId": str(credential), "kind": kind, "expiresAt": expires.isoformat()}, token


def issue_for_account(connection: Connection, user: UUID, issuer: UUID, row: dict, body: EnrollmentIssue, trace: str) -> tuple[dict, dict]:
    require_password_login(trace)
    if row["login_method"] != "PASSWORD":
        raise account_conflict(trace, "LOCAL_PASSWORD_ENROLLMENT_DISABLED", "该员工使用钉钉扫码登录。")
    kind = body.kind
    status = row["status"]
    if kind == "RESET" and status == "PENDING":
        prior, = connection.execute("SELECT EXISTS (SELECT FROM auth_enrollment WHERE user_id=%s AND kind='RESET')", (user,)).fetchone()
        if not prior:
            raise account_conflict(trace, "LOCAL_RESET_BEFORE_ACTIVATION", "该账号需要先完成激活。")
    if not ((kind == "ACTIVATE" and status == "PENDING") or (kind == "RESET" and status in {"ACTIVE", "PENDING"})):
        raise account_conflict(trace, "LOCAL_ENROLLMENT_ACCOUNT_STATE", "当前账号状态无法签发此凭据。")
    if kind == "RESET":
        revoke_sessions_and_codes(connection, user)
    connection.execute(
        "UPDATE kb_user SET status='PENDING',password_hash=NULL,revision=revision+1,updated_at=clock_timestamp() WHERE id=%s",
        (user,),
    )
    metadata, token = issue_credential(connection, user, issuer, kind)
    return {**metadata, **user_data(get_user(connection, user, trace))}, {"token": token}


def admin_write(request: Request, database_url: str, action: str, body: AuthInput, change: Change, *,
                target: UUID | None = None, revision: int | None = None, status: int = 200) -> JSONResponse:
    trace = request.state.trace_id
    key = request_key_digest(request)
    if key is None:
        raise AuthError(400, "INVALID_ARGUMENT", "LOCAL_ACCOUNT_IDEMPOTENCY_KEY_INVALID", trace,
                        public_message="请提供有效的幂等键。")
    inputs = body.model_dump(mode="json")
    fingerprint = digest_token(json.dumps([str(target), revision, inputs], sort_keys=True))
    with auth_connection(database_url, trace, failure_reason="LOCAL_ACCOUNT_DATABASE_ERROR") as connection, connection.transaction():
        actor = require_admin(connection, request, trace, write=True, target=target, module="accounts")
        slot = (actor.user_id, action, key)
        replay = reserve_request(connection, slot, fingerprint, trace, "LOCAL_ACCOUNT", status_code=status)
        if replay is not None:
            recorded = connection.execute(
                "SELECT details->'response' FROM audit_event WHERE trace_id=%s AND actor_user_id=%s AND action=%s",
                (replay, actor.user_id, action),
            ).fetchone()
            if recorded is None or not isinstance(recorded[0], dict):
                raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "LOCAL_ACCOUNT_REPLAY_MISSING", trace)
            return auth_result(recorded[0], replay, status)
        data, transient = change(connection, actor.user_id, trace)
        details = {"response": data}
        if inputs.get("reason") is not None:
            details["reason"] = inputs["reason"]
        append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, action=action, result="SUCCESS",
                     resource_id=UUID(data["userId"]), trace_id=trace, details=details)
        complete_request(connection, slot, trace, status_code=status)
    return auth_result({**data, **transient}, trace, status)


def register_local_accounts(app: FastAPI, database_url: str) -> None:
    router = APIRouter(prefix=ADMIN_USERS_PATH, route_class=LocalAuthRoute)

    @router.get("")
    def list_users(request: Request, cursor: UUID | None = None, limit: int = Query(50, ge=1, le=100),
                   q: str = Query("", max_length=128), status: Literal["ACTIVE", "PENDING", "DISABLED"] | None = None) -> JSONResponse:
        trace = request.state.trace_id
        with auth_connection(database_url, trace) as connection:
            require_admin(connection, request, trace)
            with connection.cursor(row_factory=dict_row) as rows:
                data = rows.execute(f"""
                    SELECT {USER_FIELDS}, ARRAY(
                        SELECT t.name FROM kb_permission_role_member m
                        JOIN kb_permission_template t ON t.id=m.template_id
                        WHERE m.user_id=u.id ORDER BY t.name,t.id
                    ) AS roles FROM kb_user u
                    WHERE (%s::uuid IS NULL OR id>%s) AND (%s::text IS NULL OR status=%s)
                      AND (%s='' OR strpos(lower(display_name),lower(%s))>0 OR strpos(lower(login_name),lower(%s))>0)
                    ORDER BY id LIMIT %s
                """, (cursor, cursor, status, status, q.strip(), q.strip(), q.strip(), limit + 1)).fetchall()
        return auth_result({"items": [{**user_data(row), "roleNames": row["roles"]} for row in data[:limit]],
                            "nextCursor": str(data[limit - 1]["id"]) if len(data) > limit else None}, trace)

    @router.get("/{user_id}")
    def detail(user_id: UUID, request: Request) -> JSONResponse:
        trace = request.state.trace_id
        with auth_connection(database_url, trace) as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            actor = require_admin(connection, request, trace)
            modules = effective_modules(connection, actor.user_id)
            account = user_data(get_user(connection, user_id, trace))
            roles = local_role_assignments(connection, user_id) if "space_roles" in modules else []
            rows = connection.execute(
                """
                SELECT l.id,l.connection_id,c.provider,c.provider_tenant_key,l.external_user_key,l.state,l.verified_at,l.revoked_at
                FROM source_user_link l JOIN source_connection c ON c.id=l.connection_id
                WHERE l.user_id=%s ORDER BY c.provider,c.provider_tenant_key,l.external_user_key
                """, (user_id,),
            ).fetchall() if "source_identities" in modules else []
        links = [{"id": str(link), "connectionId": str(source), "provider": provider, "providerTenantKey": tenant,
                  "externalUserKey": key, "state": state, "verifiedAt": verified.isoformat() if verified else None,
                  "revokedAt": revoked.isoformat() if revoked else None}
                 for link, source, provider, tenant, key, state, verified, revoked in rows]
        return auth_result({**account, "sourceLinks": links, "spaceRoles": roles}, trace)

    @router.post("", status_code=201)
    def create(body: UserCreate, request: Request) -> JSONResponse:
        def change(connection: Connection, _actor: UUID, trace: str) -> tuple[dict, dict]:
            return user_data(get_user(connection, create_account(connection, body, trace), trace)), {}
        return admin_write(request, database_url, "ACCOUNT_CREATED", body, change, target=body.existing_user_id, status=201)

    @router.patch("/{user_id}")
    def update(user_id: UUID, body: UserUpdate, request: Request) -> JSONResponse:
        revision = revision_header(request, request.state.trace_id)
        cleanup: list[tuple[UUID | None, tuple[UUID, str] | None]] = []

        def change(connection: Connection, _actor: UUID, trace: str) -> tuple[dict, dict]:
            row = require_revision(connection, user_id, revision, trace)
            return update_account(connection, user_id, row, body, trace, cleanup=cleanup), {}

        response = admin_write(request, database_url, "ACCOUNT_UPDATED", body, change, target=user_id, revision=revision)
        for attempt, grant in cleanup:
            cleanup_revoked_dws(attempt, grant, owner=user_id, trace=request.state.trace_id, action_label="停用账号")
        return response

    @router.post("/{user_id}/enrollment", status_code=201)
    def issue(user_id: UUID, body: EnrollmentIssue, request: Request) -> JSONResponse:
        revision = revision_header(request, request.state.trace_id)

        def change(connection: Connection, actor: UUID, trace: str) -> tuple[dict, dict]:
            row = require_revision(connection, user_id, revision, trace)
            return issue_for_account(connection, user_id, actor, row, body, trace)
        return admin_write(request, database_url, "ACCOUNT_ENROLLMENT_ISSUED", body, change, target=user_id, revision=revision, status=201)

    app.include_router(router)


def bootstrap_admin(connection: Connection, body: UserCreate, trace: str) -> dict:
    with connection.transaction():
        connection.execute("LOCK TABLE kb_system_admin IN SHARE ROW EXCLUSIVE MODE")
        admins = connection.execute(
            """
            SELECT u.id,u.login_name_key,u.status FROM kb_system_admin a JOIN kb_user u ON u.id=a.user_id
            WHERE a.revoked_at IS NULL
            """,
        ).fetchall()
        if not admins:
            user = create_account(connection, body, trace)
            connection.execute(
                """
                INSERT INTO kb_system_admin (user_id) VALUES (%s)
                ON CONFLICT (user_id) DO UPDATE SET revoked_at=NULL,created_at=clock_timestamp(),granted_by=NULL
                """, (user,),
            )
        elif (len(admins) == 1 and admins[0][1:] == (login_key(body.login_name), "PENDING")
              and body.existing_user_id in (None, admins[0][0])):
            user = admins[0][0]
            connection.execute("SELECT id FROM kb_user WHERE id=%s FOR UPDATE", (user,)).fetchone()
            if get_user(connection, user, trace)["status"] != "PENDING":
                raise account_conflict(trace, "LOCAL_ADMIN_ALREADY_CONFIGURED", "首个管理员已开通。")
        else:
            raise account_conflict(trace, "LOCAL_ADMIN_ALREADY_CONFIGURED", "首个管理员已开通。")
        metadata, token = issue_credential(connection, user, user, "ACTIVATE")
        append_audit(connection, actor_kind="SYSTEM", resource_id=user, action="INITIAL_ADMIN_ENROLLMENT_ISSUED",
                     result="SUCCESS", trace_id=trace, details=metadata)
        return {**user_data(get_user(connection, user, trace)), **metadata, "token": token, "traceId": trace}


def main() -> None:
    parser = argparse.ArgumentParser(description="Open the first local knowledge-base administrator account.")
    parser.add_argument("--login-name", required=True)
    parser.add_argument("--display-name", required=True)
    parser.add_argument("--existing-user-id", type=UUID)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    trace = uuid4().hex
    try:
        body = UserCreate.model_validate({"loginName": args.login_name, "displayName": args.display_name,
                                         "existingUserId": args.existing_user_id})
        with auth_connection(require_database_url(), trace, failure_reason="LOCAL_ADMIN_BOOTSTRAP_DATABASE_ERROR") as connection:
            output = bootstrap_admin(connection, body, trace)
    except (AuthError, ValidationError) as error:
        LOGGER.error("local_admin_bootstrap_failed trace_id=%s reason=%s sqlstate=%s", trace,
                     error.reason if isinstance(error, AuthError) else "LOCAL_ADMIN_BOOTSTRAP_INPUT_INVALID",
                     error.sqlstate if isinstance(error, AuthError) else None)
        raise SystemExit(1) from None
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
