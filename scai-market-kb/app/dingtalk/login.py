from html import escape
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from psycopg import Connection
from psycopg.errors import UniqueViolation
from pydantic import Field, StringConstraints, ValidationError, model_validator

from app.dingtalk import CALLBACK_PATH, DingTalkClient, DingTalkConfig, DingTalkIdentity, DingTalkProviderError
from app.dingtalk.directory_accounts import (
    DepartmentId, DirectoryAccountCreate, directory_employees, directory_errors, open_directory_account,
    set_initial_password,
)
from app.dingtalk.directory_search import DirectorySearch, DirectorySearchQuery
from app.dingtalk.live_directory import LiveDirectory
from app.dingtalk.employee.binding_state import (
    cancel_first_binding_attempt, cleanup_revoked_dws, revoke_employee_grant,
)
from app.dingtalk.settings import setting
from app.local_accounts import (
    ADMIN_USERS_PATH, AdminChangeInput, account_conflict, admin_write, get_user, require_admin, require_alternate_admin,
    require_revision, revision_header, revoke_enrollment, revoke_sessions_and_codes, user_data,
)
from app.local_auth import LocalAuthRoute, auth_result, issue_local_web_session, limit_attempts, scan_only
from app.web_shell import identity_panel
from app.web_auth import (
    PRIVATE_HEADERS, SESSION_COOKIE, SESSION_PATH, SESSION_TTL_SECONDS, STATE_COOKIE, AuthError, auth_connection,
    auth_error_response, begin_dingtalk, consume_state, dingtalk_callback_code, protect_auth_access_logs, valid_local_return_path,
    verify_web_csrf,
)


class DingTalkBindingChange(AdminChangeInput):
    action: Literal["BIND", "REVOKE"]
    external_user_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)] | None = Field(
        None, alias="externalUserId",
    )

    @model_validator(mode="after")
    def valid_change(self):
        if (self.action == "BIND") != (self.external_user_id is not None):
            raise ValueError("Invalid DingTalk login binding")
        if self.external_user_id is not None and not self.external_user_id.isprintable():
            raise ValueError("Invalid DingTalk employee ID")
        return self


def configured_scan_client() -> DingTalkClient | None:
    enabled = setting("KB_DINGTALK_SCAN_LOGIN", "false").strip().lower()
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
        """SELECT EXISTS (SELECT FROM kb_system_admin a JOIN kb_user u ON u.id=a.user_id
           JOIN kb_login_identity i ON i.user_id=u.id AND i.provider='DINGTALK'
           WHERE a.revoked_at IS NULL AND u.status='ACTIVE' AND u.login_method='DINGTALK'
             AND i.corp_id=%s AND i.revoked_at IS NULL AND i.scan_login_enabled)""", (corp,),
    ).fetchone()[0]


def binding(connection: Connection, user: UUID, corp: str) -> dict | None:
    row = connection.execute(
        """SELECT external_user_id,verified_at FROM kb_login_identity
           WHERE user_id=%s AND provider='DINGTALK' AND corp_id=%s AND revoked_at IS NULL AND scan_login_enabled""", (user, corp),
    ).fetchone()
    return {"externalUserId": row[0], "verifiedAt": row[1].isoformat()} if row else None


def change_binding(connection: Connection, user: UUID, issuer: UUID, corp: str, body: DingTalkBindingChange,
                   revision: int, trace: str,
                   *, cleanup: list[tuple[UUID | None, tuple[UUID, str] | None]] | None = None) -> dict:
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
        old_identity, = connection.execute(
            """UPDATE kb_login_identity SET revoked_at=clock_timestamp()
               WHERE user_id=%s AND provider='DINGTALK' AND corp_id=%s AND revoked_at IS NULL
               RETURNING id""", (user, corp),
        ).fetchone()
        revoked = revoke_employee_grant(connection, user, identity_id=old_identity)
        if cleanup is not None:
            cleanup.append(revoked)
    if external is not None:
        try:
            inserted = connection.execute(
                """INSERT INTO kb_login_identity (user_id,provider,corp_id,external_user_id,verified_by)
                   VALUES (%s,'DINGTALK',%s,%s,%s)
                   ON CONFLICT (user_id,provider,corp_id) WHERE revoked_at IS NULL DO NOTHING
                   RETURNING id""", (user, corp, external, issuer),
            ).fetchone()
            if inserted:
                cancelled = cancel_first_binding_attempt(connection, user)
                if cleanup is not None and cancelled is not None:
                    cleanup.append((cancelled, None))
            else:
                # 对同一工作台身份补开扫码登录，沿用原绑定、授权版本及其设备申请。
                upgraded = connection.execute(
                    """UPDATE kb_login_identity SET scan_login_enabled=true,verified_by=%s,verified_at=clock_timestamp()
                       WHERE user_id=%s AND provider='DINGTALK' AND corp_id=%s AND external_user_id=%s
                         AND revoked_at IS NULL AND NOT scan_login_enabled""", (issuer, user, corp, external),
                ).rowcount
                if not upgraded:
                    raise account_conflict(trace, "DINGTALK_LOGIN_IDENTITY_MISMATCH",
                                           "该员工已绑定其他钉钉身份，请在钉钉工作台核对后再开通扫码登录。")
        except UniqueViolation as error:
            if error.diag.constraint_name != "kb_login_identity_external_active":
                raise
            raise account_conflict(trace, "DINGTALK_LOGIN_ALREADY_BOUND", "该钉钉员工 ID 已绑定其他账号。") from None

    status = "PENDING" if current and account["login_method"] == "DINGTALK" and account["status"] == "ACTIVE" else account["status"]
    connection.execute("UPDATE kb_user SET status=%s,revision=revision+1,updated_at=clock_timestamp() WHERE id=%s",
                       (status, user))
    return {**user_data(get_user(connection, user, trace)), "dingTalkLogin": binding(connection, user, corp)}


def complete_scan(connection: Connection, request: Request, identity: DingTalkIdentity, trace: str) -> str:
    # Match the same user lock order as employee binding, disable and Agent token issuance.
    # 员工同意读取钉钉资料只产生 DWS 授权，只有已开通登录的身份才能换取知识库会话。
    predicate = "provider='DINGTALK' AND corp_id=%s AND external_user_id=%s AND revoked_at IS NULL AND scan_login_enabled"
    key = (identity.corp_id, identity.employee_id)
    match = connection.execute(f"SELECT user_id FROM kb_login_identity WHERE {predicate}", key).fetchone()
    denied = AuthError(403, "ACTION_FORBIDDEN", "DINGTALK_LOGIN_ACCOUNT_NOT_ENABLED", trace,
                       public_message="该钉钉员工账号尚未开通或已停用，请联系知识库管理员。")
    if match is None:
        raise denied
    user, = match
    account = connection.execute("SELECT status,login_method FROM kb_user WHERE id=%s FOR UPDATE", (user,)).fetchone()
    if (account is None or account[0] not in {"ACTIVE", "PENDING"}
            or connection.execute(f"SELECT user_id FROM kb_login_identity WHERE {predicate}", key).fetchone() != match):
        raise denied
    # 未开启仅扫码模式且账号已通过本地密码激活时，保留密码登录能力，使其同时支持账号密码与钉钉扫码登录。
    if account != ("ACTIVE", "DINGTALK") and not (account == ("ACTIVE", "PASSWORD") and not scan_only()):
        revoke_sessions_and_codes(connection, user)
        revoke_enrollment(connection, user)
        connection.execute(
            """UPDATE kb_user SET login_method='DINGTALK',status='ACTIVE',password_hash=NULL,
                      revision=revision+1,updated_at=clock_timestamp() WHERE id=%s""", (user,),
        )
    return issue_local_web_session(connection, request, user, "DINGTALK", trace)[0]


def scan_error(request: Request, error: AuthError) -> Response:
    api = auth_error_response(request, error)
    if "text/html" not in request.headers.get("Accept", ""):
        return api
    prefix = request.app.state.public_prefix
    message = escape(error.public_message or "钉钉扫码登录未完成，请重新发起或联系管理员。")
    body = (f'<p>{message}</p><p class="muted">追踪号 {escape(error.trace_id)}</p>'
            f'<div class="actions"><a class="btn btn-primary" href="{prefix}/kb/login">返回登录</a></div>')
    return HTMLResponse(identity_panel("钉钉扫码登录", "登录未完成", body, prefix=prefix), status_code=api.status_code, headers={
                            **PRIVATE_HEADERS, "X-Trace-Id": error.trace_id,
                            "Content-Security-Policy": "default-src 'none'; style-src 'self'; font-src 'self'; "
                                                       "frame-ancestors 'none'; base-uri 'none'",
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
    prefix = app.state.public_prefix
    if (origin or config.secure_cookies or prefix) and config.redirect_uri != f"{origin}{prefix}{CALLBACK_PATH}":
        raise ValueError("DINGTALK_REDIRECT_URI must match KB_PUBLIC_ORIGIN and the DingTalk callback path")
    protect_auth_access_logs()
    router = APIRouter(route_class=LocalAuthRoute)
    directory = LiveDirectory(client)
    directory_search = DirectorySearch(directory)

    @router.get("/auth/dingtalk/start")
    def start(request: Request) -> RedirectResponse:
        trace = request.state.trace_id
        targets = request.query_params.getlist("returnTo")
        # 未指定回跳地址时默认进入知识库首页（/kb 在本地模式下会重定向到 /kb/workspace）。
        target = targets[0] if targets else "/kb"
        if len(targets) > 1 or not valid_local_return_path(target):
            raise AuthError(400, "INVALID_ARGUMENT", "OAUTH_RETURN_PATH_INVALID", trace)
        with auth_connection(database_url, trace, failure_reason="DINGTALK_START_DATABASE_ERROR") as connection:
            limit_attempts(connection, request, trace, purpose="dingtalk")
            connection.execute(
                """DELETE FROM auth_request WHERE id IN (
                       SELECT id FROM auth_request WHERE kind='DINGTALK_STATE' AND identity_source='LOCAL'
                       AND expires_at < clock_timestamp() - interval '1 day'
                       ORDER BY expires_at LIMIT 32 FOR UPDATE SKIP LOCKED)""",
            )
        return begin_dingtalk(request, database_url, client, target, local_identity=True)

    @router.get(CALLBACK_PATH)
    def callback(request: Request) -> Response:
        trace = request.state.trace_id
        states = request.query_params.getlist("state")
        state = states[0] if len(states) == 1 else ""
        code = dingtalk_callback_code(request)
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
        response = RedirectResponse(prefix + target, status_code=303, headers={**PRIVATE_HEADERS, "X-Trace-Id": trace})
        response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL_SECONDS, path=f"{prefix}/", httponly=True,
                            secure=config.secure_cookies, samesite="lax")
        return response

    admin_path = ADMIN_USERS_PATH + "/{user_id}/dingtalk-login"

    @router.get("/api/v1/admin/dingtalk-directory/departments")
    def list_departments(request: Request, parent_id: DepartmentId = Query("1", alias="parentId")):
        trace = request.state.trace_id
        with auth_connection(database_url, trace) as connection:
            require_admin(connection, request, trace, module="accounts")
        with directory_errors(trace):
            children = directory.children(parent_id)
        return auth_result({"items": [{"id": child.id, "name": child.name} for child in children]}, trace)

    @router.get("/api/v1/admin/dingtalk-directory/employees")
    def list_directory(request: Request, department_id: DepartmentId = Query(alias="departmentId"),
                       cursor: int = Query(0, ge=0)):
        trace = request.state.trace_id
        with auth_connection(database_url, trace) as connection:
            require_admin(connection, request, trace, module="accounts")
            with directory_errors(trace):
                employees, next_cursor = directory.employees(department_id, cursor)
            data = directory_employees(connection, config.corp_id, employees, next_cursor)
        return auth_result(data, trace)

    @router.post("/api/v1/admin/dingtalk-directory/search")
    def search_directory(body: DirectorySearchQuery, request: Request, tasks: BackgroundTasks):
        trace = request.state.trace_id
        with auth_connection(database_url, trace) as connection:
            require_admin(connection, request, trace, module="accounts")
            verify_web_csrf(request, request.cookies[SESSION_COOKIE], trace)
            with directory_errors(trace):
                result = directory_search.find(body, tasks, trace)
            if result is None:
                return auth_result({"pending": True}, trace, status=202)
            data = directory_employees(connection, config.corp_id, [hit.employee for hit in result.items], None)
        for item, hit in zip(data["items"], result.items, strict=True):
            item["departmentId"] = hit.departments[0][0]
            item["departmentPaths"] = [path for _, path in hit.departments]
        next_offset = result.offset + len(result.items)
        return auth_result({"items": data["items"], "total": result.total, "offset": result.offset,
                            "indexRevision": result.index_revision,
                            "nextOffset": next_offset if next_offset < result.total else None}, trace)

    @router.post(ADMIN_USERS_PATH + "/from-dingtalk", status_code=201)
    def create_from_directory(body: DirectoryAccountCreate, request: Request):
        def change(connection: Connection, actor: UUID, trace: str) -> tuple[dict, dict]:
            # 只在确认时向当前企业重新核对员工，姓名、部门以及是否在用均以钉钉为准。
            with directory_errors(trace):
                try:
                    employee = directory.verify_employee(body.external_user_id, body.department_id)
                except DingTalkProviderError as error:
                    if error.reason == "EMPLOYEE_UNAVAILABLE":
                        directory_search.invalidate()
                    raise
            user = open_directory_account(connection, config.corp_id, body, employee, trace)
            transient: dict[str, str] = {}
            # 非仅扫码模式下同时设置初始密码并激活账号；明文密码只放入 transient 供本次返回，不写入审计表。
            if not scan_only():
                transient["initialPassword"] = set_initial_password(connection, user, body.initial_password, trace)
            try:
                selected = DingTalkBindingChange(action="BIND", externalUserId=employee.id)
            except ValidationError:
                raise account_conflict(trace, "DINGTALK_DIRECTORY_ID_INVALID", "通讯录中的钉钉员工标识不符合绑定要求，请核对。") from None
            # 使用与账号管理相同的绑定规则和审计事务，绑定失败会一并回滚本次开户与密码写入。
            revision = get_user(connection, user, trace)["revision"]
            return change_binding(connection, user, actor, config.corp_id, selected, revision, trace), transient

        return admin_write(request, database_url, "DINGTALK_DIRECTORY_ACCOUNT_CREATED", body, change, status=201)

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
        cleanup: list[tuple[UUID | None, tuple[UUID, str] | None]] = []

        def change(connection: Connection, actor: UUID, trace: str) -> tuple[dict, dict]:
            return change_binding(connection, user_id, actor, config.corp_id, body, revision, trace, cleanup=cleanup), {}

        response = admin_write(request, database_url, "DINGTALK_LOGIN_" + body.action, body, change, target=user_id, revision=revision)
        for attempt, grant in cleanup:
            cleanup_revoked_dws(attempt, grant, owner=user_id, trace=request.state.trace_id, action_label="变更扫码绑定")
        return response

    app.include_router(router)
