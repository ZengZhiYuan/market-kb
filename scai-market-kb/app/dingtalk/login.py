import os
from html import escape
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from psycopg import Connection
from psycopg.errors import UniqueViolation
from pydantic import Field, StringConstraints, model_validator

from app.dingtalk import CALLBACK_PATH, DingTalkClient, DingTalkConfig, DingTalkIdentity, DingTalkProviderError
from app.local_accounts import (
    ADMIN_USERS_PATH, Reason, account_conflict, admin_write, get_user, require_admin, require_alternate_admin,
    require_revision, revision_header, revoke_enrollment, revoke_sessions_and_codes, user_data,
)
from app.local_auth import AuthInput, LocalAuthRoute, auth_result, issue_local_web_session, limit_attempts, scan_only
from app.web_auth import (
    PRIVATE_HEADERS, SESSION_COOKIE, SESSION_PATH, SESSION_TTL_SECONDS, STATE_COOKIE, AuthError, auth_connection,
    auth_error_response, begin_dingtalk, consume_state, protect_auth_access_logs, valid_local_return_path,
)


class DingTalkBindingChange(AuthInput):
    action: Literal["BIND", "REVOKE"]
    external_user_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)] | None = Field(
        None, alias="externalUserId",
    )
    reason: Reason

    @model_validator(mode="after")
    def valid_change(self):
        if (self.action == "BIND") != (self.external_user_id is not None) or not self.reason.isprintable():
            raise ValueError("Invalid DingTalk login binding")
        if self.external_user_id is not None and not self.external_user_id.isprintable():
            raise ValueError("Invalid DingTalk employee ID")
        return self


def configured_scan_client() -> DingTalkClient | None:
    enabled = os.environ.get("KB_DINGTALK_SCAN_LOGIN", "false").strip().lower()
    if enabled not in {"true", "false"}:
        raise ValueError("KB_DINGTALK_SCAN_LOGIN must be true or false")
    if enabled == "false":
        return None
    config = DingTalkConfig.from_env()
    if config is None:
        raise ValueError("DingTalk credentials are required when KB_DINGTALK_SCAN_LOGIN is enabled")
    return DingTalkClient(config)


def scan_admin_ready(connection: Connection, corp: str) -> bool:
    return connection.execute(
        """SELECT EXISTS (SELECT FROM public.kb_system_admin a JOIN public.kb_user u ON u.id=a.user_id
           JOIN public.kb_login_identity i ON i.user_id=u.id AND i.provider='DINGTALK'
           WHERE a.revoked_at IS NULL AND u.status='ACTIVE' AND u.login_method='DINGTALK'
             AND i.corp_id=%s AND i.revoked_at IS NULL AND i.scan_login_enabled)""", (corp,),
    ).fetchone()[0]


def binding(connection: Connection, user: UUID, corp: str) -> dict | None:
    row = connection.execute(
        """SELECT external_user_id,verified_at FROM public.kb_login_identity
           WHERE user_id=%s AND provider='DINGTALK' AND corp_id=%s AND revoked_at IS NULL AND scan_login_enabled""", (user, corp),
    ).fetchone()
    return {"externalUserId": row[0], "verifiedAt": row[1].isoformat()} if row else None


def change_binding(connection: Connection, user: UUID, issuer: UUID, corp: str, body: DingTalkBindingChange,
                   revision: int, trace: str) -> dict:
    account = require_revision(connection, user, revision, trace)
    current = binding(connection, user, corp)
    external = body.external_user_id
    if current and current["externalUserId"] == external:
        return {**user_data(account), "dingTalkLogin": current}
    if current is None and external is None:
        raise account_conflict(trace, "DINGTALK_LOGIN_BINDING_MISSING", "该员工没有可撤销的钉钉登录绑定。")
    if external is not None and (account["status"] == "DISABLED" or account["login_name"] is None):
        raise account_conflict(trace, "DINGTALK_LOGIN_ACCOUNT_UNAVAILABLE", "请先开通该员工账号。")

    if current and account["login_method"] == "DINGTALK":
        if account["status"] == "ACTIVE":
            require_alternate_admin(connection, user, trace)
        revoke_sessions_and_codes(connection, user)
    if current:
        connection.execute(
            """UPDATE public.kb_login_identity SET revoked_at=clock_timestamp()
               WHERE user_id=%s AND provider='DINGTALK' AND corp_id=%s AND revoked_at IS NULL""", (user, corp),
        )
    if external is not None:
        try:
            # 管理员显式开通扫码登录时，可以复用同一员工的 DWS 身份，保留已经生效的资料授权。
            linked = connection.execute(
                """INSERT INTO public.kb_login_identity AS i (user_id,provider,corp_id,external_user_id,verified_by)
                   VALUES (%s,'DINGTALK',%s,%s,%s)
                   ON CONFLICT (user_id,provider,corp_id) WHERE revoked_at IS NULL DO UPDATE
                   SET scan_login_enabled=true,verified_by=excluded.verified_by,verified_at=clock_timestamp()
                   WHERE NOT i.scan_login_enabled AND i.external_user_id=excluded.external_user_id
                   RETURNING id""", (user, corp, external, issuer),
            ).fetchone()
            if linked is None:
                raise account_conflict(trace, "DINGTALK_LOGIN_IDENTITY_MISMATCH",
                                       "该员工已绑定其他钉钉身份，请在钉钉工作台核对后再开通扫码登录。")
        except UniqueViolation as error:
            if error.diag.constraint_name != "kb_login_identity_external_active":
                raise
            raise account_conflict(trace, "DINGTALK_LOGIN_ALREADY_BOUND", "该钉钉员工 ID 已绑定其他账号。") from None

    status = "PENDING" if current and account["login_method"] == "DINGTALK" and account["status"] == "ACTIVE" else account["status"]
    connection.execute("UPDATE public.kb_user SET status=%s,revision=revision+1,updated_at=clock_timestamp() WHERE id=%s",
                       (status, user))
    return {**user_data(get_user(connection, user, trace)), "dingTalkLogin": binding(connection, user, corp)}


def complete_scan(connection: Connection, request: Request, identity: DingTalkIdentity, trace: str) -> str:
    # Match the same user lock order as employee binding, disable and Agent token issuance.
    # 员工同意读取钉钉资料只产生 DWS 授权，只有已开通登录的身份才能换取知识库会话。
    predicate = "provider='DINGTALK' AND corp_id=%s AND external_user_id=%s AND revoked_at IS NULL AND scan_login_enabled"
    key = (identity.corp_id, identity.employee_id)
    match = connection.execute(f"SELECT user_id FROM public.kb_login_identity WHERE {predicate}", key).fetchone()
    denied = AuthError(403, "ACTION_FORBIDDEN", "DINGTALK_LOGIN_ACCOUNT_NOT_ENABLED", trace,
                       public_message="该钉钉员工账号尚未开通或已停用，请联系知识库管理员。")
    if match is None:
        raise denied
    user, = match
    account = connection.execute("SELECT status,login_method FROM public.kb_user WHERE id=%s FOR UPDATE", (user,)).fetchone()
    if (account is None or account[0] not in {"ACTIVE", "PENDING"}
            or connection.execute(f"SELECT user_id FROM public.kb_login_identity WHERE {predicate}", key).fetchone() != match):
        raise denied
    if account != ("ACTIVE", "DINGTALK"):
        revoke_sessions_and_codes(connection, user)
        revoke_enrollment(connection, user)
        connection.execute(
            """UPDATE public.kb_user SET login_method='DINGTALK',status='ACTIVE',password_hash=NULL,
                      revision=revision+1,updated_at=clock_timestamp() WHERE id=%s""", (user,),
        )
    return issue_local_web_session(connection, request, user, "DINGTALK", trace)[0]


def scan_error(request: Request, error: AuthError) -> Response:
    api = auth_error_response(request, error)
    if "text/html" not in request.headers.get("Accept", ""):
        return api
    message = escape(error.public_message or "钉钉扫码登录未完成，请重新发起或联系管理员。")
    return HTMLResponse(f'<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>钉钉扫码登录</title>'
                        f'<main><h1>登录未完成</h1><p>{message}</p><p>追踪号 {error.trace_id}</p>'
                        '<a href="/kb/login">返回登录</a></main></html>', status_code=api.status_code, headers={
                            **PRIVATE_HEADERS, "X-Trace-Id": error.trace_id,
                            "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
                        })


def register_dingtalk_login(app: FastAPI, database_url: str, client: DingTalkClient | None) -> None:
    only = scan_only()
    if only and client is None:
        raise ValueError("KB_DINGTALK_SCAN_ONLY requires an enabled DingTalk login client")

    @app.get(f"{SESSION_PATH}/login-options")
    def login_options():
        return auth_result({"dingtalkScan": client is not None, "password": not only}, uuid4().hex)

    if client is None:
        return
    config = client.config
    origin = app.state.local_public_origin
    if (origin or config.secure_cookies) and config.redirect_uri != f"{origin}{CALLBACK_PATH}":
        raise ValueError("DINGTALK_REDIRECT_URI must match KB_PUBLIC_ORIGIN and the DingTalk callback path")
    protect_auth_access_logs()
    router = APIRouter(route_class=LocalAuthRoute)

    @router.get("/auth/dingtalk/start")
    def start(request: Request) -> RedirectResponse:
        trace = request.state.trace_id
        targets = request.query_params.getlist("returnTo")
        target = targets[0] if targets else "/kb/workspace"
        if len(targets) > 1 or not valid_local_return_path(target):
            raise AuthError(400, "INVALID_ARGUMENT", "OAUTH_RETURN_PATH_INVALID", trace)
        with auth_connection(database_url, trace, failure_reason="DINGTALK_START_DATABASE_ERROR") as connection:
            limit_attempts(connection, request, trace, purpose="dingtalk")
            connection.execute(
                """DELETE FROM public.auth_request WHERE id IN (
                       SELECT id FROM public.auth_request WHERE kind='DINGTALK_STATE' AND identity_source='LOCAL'
                       AND expires_at < clock_timestamp() - interval '1 day'
                       ORDER BY expires_at LIMIT 32 FOR UPDATE SKIP LOCKED)""",
            )
        return begin_dingtalk(request, database_url, client, target, local_identity=True)

    @router.get(CALLBACK_PATH)
    def callback(request: Request) -> Response:
        trace = request.state.trace_id
        states = request.query_params.getlist("state")
        codes = request.query_params.getlist("authCode") + request.query_params.getlist("code")
        state = states[0] if len(states) == 1 else ""
        code = codes[0] if len(codes) == 1 and 0 < len(codes[0]) <= 4096 and codes[0].isascii() and codes[0].isprintable() else None
        try:
            trace, target = consume_state(database_url, config, state, request.cookies.get(STATE_COOKIE), code, trace, local_identity=True)
            if request.query_params.getlist("error"):
                raise AuthError(403, "ACTION_FORBIDDEN", "OAUTH_PROVIDER_DENIED", trace)
            if code is None:
                raise AuthError(400, "INVALID_ARGUMENT", "OAUTH_CODE_INVALID", trace)
            identity = client.exchange(code)
            if identity.corp_id != config.corp_id:
                raise AuthError(403, "ACTION_FORBIDDEN", "DINGTALK_CORP_MISMATCH", trace)
            with auth_connection(database_url, trace, failure_reason="DINGTALK_LOGIN_DATABASE_ERROR") as connection, connection.transaction():
                token = complete_scan(connection, request, identity, trace)
        except DingTalkProviderError as error:
            if error.reason == "CORP_MISMATCH":
                return scan_error(request, AuthError(403, "ACTION_FORBIDDEN", "DINGTALK_CORP_MISMATCH", trace))
            return scan_error(request, AuthError(502, "DINGTALK_UPSTREAM_ERROR", f"DINGTALK_{error.reason}", trace,
                                                 upstream_step=error.step, upstream_status=error.status))
        except AuthError as error:
            return scan_error(request, error)
        response = RedirectResponse(target, status_code=303, headers={**PRIVATE_HEADERS, "X-Trace-Id": trace})
        response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL_SECONDS, path="/", httponly=True,
                            secure=config.secure_cookies, samesite="lax")
        return response

    admin_path = ADMIN_USERS_PATH + "/{user_id}/dingtalk-login"

    @router.get(admin_path)
    def read_binding(user_id: UUID, request: Request):
        trace = request.state.trace_id
        with auth_connection(database_url, trace) as connection:
            require_admin(connection, request, trace, module="accounts")
            get_user(connection, user_id, trace)
            return auth_result({"corpId": config.corp_id, "dingTalkLogin": binding(connection, user_id, config.corp_id)}, trace)

    @router.post(admin_path)
    def write_binding(user_id: UUID, body: DingTalkBindingChange, request: Request):
        revision = revision_header(request, request.state.trace_id)

        def change(connection: Connection, actor: UUID, trace: str) -> tuple[dict, dict]:
            return change_binding(connection, user_id, actor, config.corp_id, body, revision, trace), {}

        return admin_write(request, database_url, "DINGTALK_LOGIN_" + body.action, body, change, target=user_id, revision=revision)

    app.include_router(router)
