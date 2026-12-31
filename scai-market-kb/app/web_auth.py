import hashlib
import hmac
import logging
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import psycopg
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from psycopg.types.json import Jsonb

from app.database import connect_database
from app.audit import append_audit
from app.config import ORG_SNAPSHOT_MAX_SECONDS
from app.dingtalk import CALLBACK_PATH, DingTalkClient, DingTalkConfig, DingTalkIdentity, DingTalkProviderError

LOGGER = logging.getLogger(__name__)
STATE_COOKIE = "kb_dingtalk_flow"
SESSION_COOKIE = "kb_session"
SESSION_PATH = "/api/v1/session"
KB_WEB_PATH = "/kb"
RETURN_PATHS = {SESSION_PATH, KB_WEB_PATH}
STATE_TTL_SECONDS = 5 * 60
SESSION_TTL_SECONDS = 8 * 60 * 60
TOKEN_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}")
MCP_CONTINUE_PATH = re.compile(r"/oauth/continue\?resume=[A-Za-z0-9_-]{43}")
PRIVATE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
PUBLIC_MESSAGES = {
    "INVALID_ARGUMENT": "登录请求无效，请重新发起钉钉授权。",
    "LOGIN_REQUIRED": "请先登录。",
    "SESSION_EXPIRED": "会话已失效，请重新登录。",
    "ACTION_FORBIDDEN": "当前操作未获授权。",
    "DINGTALK_UPSTREAM_ERROR": "钉钉授权服务暂不可用。",
    "AUTHORIZATION_UNAVAILABLE": "身份校验暂不可用。",
    "STORAGE_NOT_CONFIGURED": "尚未配置文件存储，请联系管理员配置后重试。",
    "STORAGE_UNAVAILABLE": "文件存储暂不可用，请稍后重试或联系管理员检查存储配置。",
    "RESOURCE_NOT_FOUND": "资源不存在或不可用。",
    "IDEMPOTENCY_CONFLICT": "同一个幂等键已用于其他请求。",
    "REVISION_CONFLICT": "资料已更新，请刷新后重试。",
    "FOLDER_NAME_CONFLICT": "同级目录已存在同名文件夹。",
    "VERSION_CONFLICT": "基准版本或归档状态已改变，请刷新后重试。",
    "UPLOAD_STATE_CONFLICT": "上传会话的当前状态不允许此操作。",
    "ITEM_STATE_CONFLICT": "资料的当前状态不允许此操作。",
    "FOLDER_NOT_EMPTY": "目录仍有活动或待处理的子项。",
    "SOURCE_AUTHORIZATION_REQUIRED": "需要有效的来源或发布授权依据。",
    "SOURCE_LINK_CONFLICT": "来源账号已核验给其他员工，请先撤销原映射。",
}


class AuthError(RuntimeError):
    def __init__(
        self,
        status: int,
        code: str,
        reason: str,
        trace_id: str,
        *,
        upstream_step: str | None = None,
        upstream_status: int | None = None,
        sqlstate: str | None = None,
        public_message: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.status = status
        self.code = code
        self.reason = reason
        self.trace_id = trace_id
        self.upstream_step = upstream_step
        self.upstream_status = upstream_status
        self.sqlstate = sqlstate
        self.public_message = public_message or PUBLIC_MESSAGES[code]


class CallbackAccessLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            path = args[2].split("?", 1)[0]
            if "/auth/dingtalk/" in path or "/oauth/" in path or path.endswith(f"{KB_WEB_PATH}/login"):
                record.args = (args[0], args[1], path, args[3], args[4])
        return True


def protect_auth_access_logs() -> None:
    access_log = logging.getLogger("uvicorn.access")
    if not any(isinstance(existing, CallbackAccessLogFilter) for existing in access_log.filters):
        access_log.addFilter(CallbackAccessLogFilter())


def auth_error_response(request: Request, error: AuthError) -> JSONResponse:
    LOGGER.log(
        logging.ERROR if error.status >= 500 else logging.WARNING,
        "web_auth_failed path=%r trace_id=%s reason=%s status=%d upstream_step=%s upstream_status=%s sqlstate=%s",
        request.url.path, error.trace_id, error.reason, error.status,
        error.upstream_step, error.upstream_status, error.sqlstate,
    )
    return JSONResponse(
        status_code=error.status,
        content={"error": {"code": error.code, "message": error.public_message}, "traceId": error.trace_id},
        headers={**PRIVATE_HEADERS, "X-Trace-Id": error.trace_id, "X-Error-Code": error.code},
    )


@contextmanager
def auth_connection(
    database_url: str, trace_id: str, *, failure_reason: str = "AUTH_DATABASE_ERROR"
) -> Iterator[psycopg.Connection]:
    try:
        with connect_database(
            database_url, autocommit=True, connect_timeout=3, options="-c statement_timeout=3000"
        ) as connection:
            yield connection
    except psycopg.Error as error:
        raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", failure_reason, trace_id, sqlstate=error.sqlstate) from None


def token_matches_format(token: str | None) -> bool:
    return token is not None and TOKEN_FORMAT.fullmatch(token) is not None


def digest_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def csrf_token(session_token: str) -> str:
    return hmac.new(session_token.encode("ascii"), b"kb-web-csrf-v1", "sha256").hexdigest()


def verify_web_csrf(request: Request, token: str, trace_id: str) -> None:
    supplied = request.headers.get("X-CSRF-Token", "")
    if not supplied.isascii() or not hmac.compare_digest(supplied, csrf_token(token)):
        raise AuthError(403, "ACTION_FORBIDDEN", "WEB_CSRF_INVALID", trace_id)


def require_oauth(oauth: DingTalkClient | None, trace_id: str) -> DingTalkClient:
    if oauth is None:
        raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "DINGTALK_OAUTH_NOT_CONFIGURED", trace_id)
    return oauth


def dingtalk_callback_code(request: Request) -> str | None:
    # 钉钉网页登录可能同时返回同一个临时码的两个别名，每个键只能出现一次。
    auth_codes = request.query_params.getlist("authCode")
    codes = request.query_params.getlist("code")
    if len(auth_codes) > 1 or len(codes) > 1 or (auth_codes and codes and auth_codes != codes):
        return None
    values = auth_codes or codes
    if not values:
        return None
    value = values[0]
    return value if 0 < len(value) <= 4096 and value.isascii() and value.isprintable() else None


def consume_state(
    database_url: str,
    config: DingTalkConfig,
    state: str,
    browser_token: str | None,
    authorization_code: str | None,
    trace_id: str,
    *,
    local_identity: bool = False,
) -> tuple[str, str]:
    if not token_matches_format(state):
        raise AuthError(400, "INVALID_ARGUMENT", "OAUTH_STATE_INVALID", trace_id)
    if browser_token is None or not token_matches_format(browser_token):
        raise AuthError(400, "INVALID_ARGUMENT", "OAUTH_BROWSER_MISMATCH", trace_id)

    with auth_connection(database_url, trace_id) as connection:
        try:
            with connection.transaction():
                record = connection.execute(
                    """
                    SELECT id, context ->> 'browser_digest', context ->> 'return_to', consumed_at
                    FROM auth_request
                    WHERE kind = 'DINGTALK_STATE' AND digest = %s AND client_id = %s AND redirect_uri = %s
                    """ + (" AND identity_source='LOCAL'" if local_identity else "") + " FOR UPDATE",
                    (digest_token(state), config.client_id, config.redirect_uri),
                ).fetchone()
                if record is None:
                    raise AuthError(400, "INVALID_ARGUMENT", "OAUTH_STATE_UNKNOWN", trace_id)
                request_id, browser_digest, return_to, consumed_at = record
                trace_id = request_id.hex
                if not browser_digest or not hmac.compare_digest(browser_digest, digest_token(browser_token)):
                    raise AuthError(400, "INVALID_ARGUMENT", "OAUTH_BROWSER_MISMATCH", trace_id)
                if consumed_at is not None:
                    raise AuthError(400, "INVALID_ARGUMENT", "OAUTH_STATE_REPLAY", trace_id)
                if not (valid_local_return_path(return_to) if local_identity else valid_return_path(return_to)):
                    raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "OAUTH_STORED_RETURN_PATH_INVALID", trace_id)
                context = {"authorization_code_digest": digest_token(authorization_code)} if authorization_code else {}
                consumed = connection.execute(
                    """
                    UPDATE auth_request
                    SET consumed_at = clock_timestamp(), context = context || %s
                    WHERE id = %s AND expires_at > clock_timestamp()
                    RETURNING id
                    """,
                    (Jsonb(context), request_id),
                ).fetchone()
                if consumed is None:
                    raise AuthError(400, "INVALID_ARGUMENT", "OAUTH_STATE_EXPIRED", trace_id)
        except psycopg.errors.UniqueViolation as error:
            if error.diag.constraint_name != "auth_request_dingtalk_code_unique":
                raise
            raise AuthError(400, "INVALID_ARGUMENT", "OAUTH_CODE_REPLAY", trace_id) from None
    return trace_id, return_to


def issue_session(
    database_url: str,
    config: DingTalkConfig,
    identity: DingTalkIdentity,
    previous_token: str | None,
    trace_id: str,
) -> str:
    session_token = secrets.token_urlsafe(32)
    with auth_connection(database_url, trace_id) as connection, connection.transaction():
        # Serialize with employee revocation without holding the shared snapshot row while rotating a session.
        employee = connection.execute(
            """
            SELECT u.id, u.status, o.status <> 'INITIALIZING'
                AND o.last_success_at > clock_timestamp() - make_interval(secs => %s)
            FROM org_user u
            JOIN org_sync_state o ON o.corp_id = u.corp_id
            WHERE u.corp_id = %s AND u.ding_user_id = %s
            FOR SHARE OF u
            """,
            (ORG_SNAPSHOT_MAX_SECONDS, config.corp_id, identity.employee_id),
        ).fetchone()
        if employee is None:
            raise AuthError(403, "ACTION_FORBIDDEN", "EMPLOYEE_NOT_FOUND", trace_id)
        user_id, employee_status, fresh_snapshot = employee
        if employee_status != "ACTIVE":
            raise AuthError(403, "ACTION_FORBIDDEN", "EMPLOYEE_DISABLED", trace_id)
        if not fresh_snapshot:
            raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "ORG_SNAPSHOT_STALE", trace_id)
        if previous_token is not None and token_matches_format(previous_token):
            connection.execute(
                """
                UPDATE auth_session SET revoked_at = clock_timestamp()
                WHERE client_id = %s AND client_kind = 'WEB' AND credential_digest = %s AND revoked_at IS NULL
                """,
                (config.client_id, digest_token(previous_token)),
            )
        session_id = connection.execute(
            """
            INSERT INTO auth_session (user_id, client_id, client_kind, credential_digest, expires_at)
            VALUES (%s, %s, 'WEB', %s, clock_timestamp() + make_interval(secs => %s))
            RETURNING id
            """,
            (user_id, config.client_id, digest_token(session_token), SESSION_TTL_SECONDS),
        ).fetchone()[0]
        append_audit(
            connection, actor_kind="USER", actor_user_id=user_id, action="WEB_LOGIN",
            result="SUCCESS", trace_id=trace_id, details={"sessionId": str(session_id)},
        )
    LOGGER.info("web_login_completed trace_id=%s user_id=%s session_id=%s", trace_id, user_id, session_id)
    return session_token


@dataclass(frozen=True)
class WebSession:
    id: UUID
    user_id: UUID
    display_name: str
    expires_at: datetime
    departments: tuple[str, ...]
    role_assignments: tuple[dict[str, object], ...]
    scopes: tuple[str, ...]


def lock_web_session(connection: psycopg.Connection, session: WebSession) -> None:
    # Directory publication locks employees before revoking their sessions.
    connection.execute("SELECT id FROM org_user WHERE id = %s FOR SHARE", (session.user_id,))
    connection.execute("SELECT id FROM auth_session WHERE id = %s FOR SHARE", (session.id,))


def lock_web_actor(connection: psycopg.Connection, config: DingTalkConfig, request: Request, trace_id: str) -> WebSession:
    token = request.cookies.get(SESSION_COOKIE)
    actor = read_web_session(connection, config, token, trace_id)
    verify_web_csrf(request, token, trace_id)
    lock_web_session(connection, actor)
    return actor


def read_web_session(
    connection: psycopg.Connection,
    config: DingTalkConfig,
    token: str | None,
    trace_id: str,
) -> WebSession:
    if token is None:
        raise AuthError(401, "LOGIN_REQUIRED", "WEB_SESSION_MISSING", trace_id)
    if not token_matches_format(token):
        raise AuthError(401, "SESSION_EXPIRED", "WEB_SESSION_INVALID", trace_id)
    record = connection.execute(
        """
        SELECT s.id, u.id, u.display_name, s.expires_at, s.revoked_at,
               s.expires_at <= clock_timestamp(), u.status, u.corp_id,
               o.status <> 'INITIALIZING'
                   AND o.last_success_at > clock_timestamp() - make_interval(secs => %s),
               directory.departments, directory.roles, s.scopes
        FROM auth_session s
        JOIN org_user u ON u.id = s.user_id
        JOIN org_sync_state o ON o.corp_id = u.corp_id
        CROSS JOIN LATERAL (
            SELECT COALESCE(
                       array_agg(ou.ding_unit_id ORDER BY ou.ding_unit_id) FILTER (WHERE ou.kind = 'DEPARTMENT'),
                       '{}'::text[]
                   ) AS departments,
                   COALESCE(
                       jsonb_agg(jsonb_build_object(
                           'roleId', ou.ding_unit_id, 'managementDepartmentIds', m.role_scope_department_ids
                       ) ORDER BY ou.ding_unit_id) FILTER (WHERE ou.kind = 'ROLE'),
                       '[]'::jsonb
                   ) AS roles
            FROM org_membership m
            JOIN org_unit ou ON ou.corp_id = m.corp_id AND ou.id = m.unit_id AND ou.active
            WHERE m.corp_id = u.corp_id AND m.user_id = u.id
        ) directory
        WHERE s.client_kind = 'WEB' AND s.client_id = %s AND s.credential_digest = %s
        """,
        (ORG_SNAPSHOT_MAX_SECONDS, config.client_id, digest_token(token)),
    ).fetchone()
    if record is None:
        raise AuthError(401, "SESSION_EXPIRED", "WEB_SESSION_UNKNOWN", trace_id)
    (
        sid, user_id, display_name, expiry, revoked, expired, status, corp_id,
        fresh_snapshot, departments, role_assignments, scopes,
    ) = record
    if revoked is not None:
        raise AuthError(401, "SESSION_EXPIRED", "WEB_SESSION_REVOKED", trace_id)
    if expired:
        raise AuthError(401, "SESSION_EXPIRED", "WEB_SESSION_EXPIRED", trace_id)
    if corp_id != config.corp_id or status != "ACTIVE":
        raise AuthError(401, "SESSION_EXPIRED", "WEB_SESSION_EMPLOYEE_INVALID", trace_id)
    if not fresh_snapshot:
        raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "ORG_SNAPSHOT_STALE", trace_id)
    return WebSession(sid, user_id, display_name, expiry, tuple(departments), tuple(role_assignments), tuple(scopes))


def valid_return_path(target: str | None) -> bool:
    return isinstance(target, str) and (target in RETURN_PATHS or MCP_CONTINUE_PATH.fullmatch(target) is not None)


def valid_local_return_path(target: str | None) -> bool:
    if not isinstance(target, str) or len(target) > 2048 or any(char.isspace() or char == "\\" for char in target):
        return False
    # 允许从钉钉工作台发起登录后回跳；授权员工和授权状态由知识库会话决定。
    if target == "/kb/dingtalk":
        return True
    if re.fullmatch(r"/(?:codex/)?oauth/continue\?resume=[A-Za-z0-9_-]{43}", target):
        return True
    path, _, _query = target.partition("?")
    return "#" not in target and (path in {"/kb", "/kb/workspace", "/kb/account", "/kb/admin/users"}
                                  or re.fullmatch(r"/kb/items/[0-9a-fA-F-]{36}", path) is not None)


def begin_dingtalk(request: Request, database_url: str, oauth: DingTalkClient | None, return_to: str, *,
                   local_identity: bool = False) -> RedirectResponse:
    request_id = uuid4()
    trace_id = request_id.hex
    if not (valid_local_return_path(return_to) if local_identity else valid_return_path(return_to)):
        raise ValueError("Invalid internal DingTalk return path")
    provider = require_oauth(oauth, trace_id)
    config = provider.config
    state = secrets.token_urlsafe(32)
    browser_token = request.cookies.get(STATE_COOKIE)
    if not token_matches_format(browser_token):
        browser_token = secrets.token_urlsafe(32)
    context = {"browser_digest": digest_token(browser_token), "return_to": return_to}
    with auth_connection(database_url, trace_id) as connection:
        identity_column, identity_value = (", identity_source", ", 'LOCAL'") if local_identity else ("", "")
        connection.execute(
            f"""
            INSERT INTO auth_request (id, kind, digest, client_id, redirect_uri, context, expires_at{identity_column})
            VALUES (%s, 'DINGTALK_STATE', %s, %s, %s, %s, clock_timestamp() + make_interval(secs => %s){identity_value})
            """,
            (request_id, digest_token(state), config.client_id, config.redirect_uri, Jsonb(context), STATE_TTL_SECONDS),
        )
    response = RedirectResponse(provider.authorization_url(state), status_code=302, headers=PRIVATE_HEADERS)
    response.set_cookie(
        STATE_COOKIE, browser_token, max_age=STATE_TTL_SECONDS, path=f"{request.app.state.public_prefix}/auth/dingtalk",
        secure=config.secure_cookies, httponly=True, samesite="lax",
    )
    LOGGER.info("web_oauth_started trace_id=%s", trace_id)
    return response


def register_web_auth(app: FastAPI, database_url: str, oauth: DingTalkClient | None) -> None:
    protect_auth_access_logs()
    app.add_exception_handler(AuthError, auth_error_response)
    router = APIRouter()
    prefix = app.state.public_prefix
    if oauth is not None and urlsplit(oauth.config.redirect_uri).path != prefix + CALLBACK_PATH:
        raise ValueError("DINGTALK_REDIRECT_URI must use the mounted DingTalk callback path")

    @router.get("/auth/dingtalk/login")
    def login(request: Request) -> RedirectResponse:
        targets = request.query_params.getlist("returnTo")
        if len(targets) > 1 or (targets and targets[0] not in RETURN_PATHS):
            raise AuthError(400, "INVALID_ARGUMENT", "OAUTH_RETURN_PATH_INVALID", uuid4().hex)
        return begin_dingtalk(request, database_url, oauth, targets[0] if targets else SESSION_PATH)

    @router.get(CALLBACK_PATH)
    def callback(request: Request) -> RedirectResponse:
        trace_id = uuid4().hex
        provider = require_oauth(oauth, trace_id)
        config = provider.config
        states = request.query_params.getlist("state")
        state = states[0] if len(states) == 1 else ""
        code = dingtalk_callback_code(request)
        trace_id, return_to = consume_state(database_url, config, state, request.cookies.get(STATE_COOKIE), code, trace_id)
        if request.query_params.get("error"):
            raise AuthError(403, "ACTION_FORBIDDEN", "OAUTH_PROVIDER_DENIED", trace_id)
        if code is None:
            raise AuthError(400, "INVALID_ARGUMENT", "OAUTH_CODE_INVALID", trace_id)
        try:
            identity = provider.exchange(code)
        except DingTalkProviderError as error:
            if error.reason == "CORP_MISMATCH":
                raise AuthError(403, "ACTION_FORBIDDEN", "DINGTALK_CORP_MISMATCH", trace_id) from None
            raise AuthError(
                502, "DINGTALK_UPSTREAM_ERROR", f"DINGTALK_{error.reason}", trace_id,
                upstream_step=error.step, upstream_status=error.status,
            ) from None
        if identity.corp_id != config.corp_id:
            raise AuthError(403, "ACTION_FORBIDDEN", "DINGTALK_CORP_MISMATCH", trace_id)
        token = issue_session(database_url, config, identity, request.cookies.get(SESSION_COOKIE), trace_id)
        response = RedirectResponse(prefix + return_to, status_code=303, headers=PRIVATE_HEADERS)
        response.set_cookie(
            SESSION_COOKIE, token, max_age=SESSION_TTL_SECONDS,
            path=f"{prefix}/", secure=config.secure_cookies, httponly=True, samesite="lax",
        )
        return response

    @router.get(SESSION_PATH)
    def session(request: Request) -> JSONResponse:
        trace_id = uuid4().hex
        config = require_oauth(oauth, trace_id).config
        token = request.cookies.get(SESSION_COOKIE)
        with auth_connection(database_url, trace_id) as connection:
            current = read_web_session(connection, config, token, trace_id)
        return JSONResponse(
            content={
                "data": {
                    "userId": str(current.user_id), "displayName": current.display_name,
                    "expiresAt": current.expires_at.isoformat(), "csrfToken": csrf_token(token),
                    "departmentIds": current.departments, "roleAssignments": current.role_assignments,
                },
                "traceId": trace_id,
            },
            headers=PRIVATE_HEADERS,
        )

    @router.post(f"{SESSION_PATH}/logout", status_code=204)
    def logout(request: Request) -> Response:
        trace_id = uuid4().hex
        config = require_oauth(oauth, trace_id).config
        token = request.cookies.get(SESSION_COOKIE)
        with auth_connection(database_url, trace_id) as connection, connection.transaction():
            current = read_web_session(connection, config, token, trace_id)
            verify_web_csrf(request, token, trace_id)
            changed = connection.execute(
                """
                UPDATE auth_session SET revoked_at = clock_timestamp()
                WHERE id = %s AND revoked_at IS NULL
                RETURNING id
                """,
                (current.id,),
            ).fetchone()
            if changed is None:
                raise AuthError(401, "SESSION_EXPIRED", "WEB_SESSION_REVOKED", trace_id)
            append_audit(
                connection, actor_kind="USER", actor_user_id=current.user_id, action="WEB_LOGOUT",
                result="SUCCESS", trace_id=trace_id, details={"sessionId": str(current.id)},
            )
        response = Response(status_code=204, headers=PRIVATE_HEADERS)
        response.delete_cookie(SESSION_COOKIE, path=f"{prefix}/", secure=config.secure_cookies, httponly=True, samesite="lax")
        LOGGER.info("web_logout_completed trace_id=%s user_id=%s session_id=%s", trace_id, current.user_id, current.id)
        return response

    app.include_router(router)
