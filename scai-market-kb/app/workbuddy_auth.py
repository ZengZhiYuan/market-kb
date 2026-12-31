import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
from dataclasses import dataclass, field
from html import escape
from typing import ClassVar
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from psycopg import Connection
from psycopg.types.json import Jsonb

from app.audit import append_audit
from app.config import ORG_SNAPSHOT_MAX_SECONDS
from app.dingtalk import DingTalkClient
from app.dingtalk.settings import setting
from app.item_web_access import read_item_web_actor
from app.module_access import require_module
from app.local_auth import LocalSession, lock_local_session, scan_only, secure_cookie, verify_local_origin
from app.web_auth import (
    KB_WEB_PATH, PRIVATE_HEADERS, SESSION_COOKIE, AuthError, auth_connection, begin_dingtalk, csrf_token, digest_token,
    lock_web_session, protect_auth_access_logs, token_matches_format,
)
from app.web_shell import identity_panel


LOGGER = logging.getLogger(__name__)
MCP_PATH = "/mcp"
RESOURCE_METADATA = "/.well-known/oauth-protected-resource/mcp"
SCOPE = "knowledge.read"
UPLOAD_SCOPE = "knowledge.upload"
MANAGE_SCOPE = "knowledge.manage"
UPLOAD_GRANT = SCOPE + " " + UPLOAD_SCOPE
MANAGE_GRANT = SCOPE + " " + MANAGE_SCOPE
ALL_GRANT = SCOPE + " " + UPLOAD_SCOPE + " " + MANAGE_SCOPE
MANAGE_PILOT_ENV = "KB_AGENT_KNOWLEDGE_MANAGE_PILOT"
GRANT_SCOPES = {
    frozenset({SCOPE}): SCOPE,
    frozenset({SCOPE, UPLOAD_SCOPE}): UPLOAD_GRANT,
    frozenset({SCOPE, MANAGE_SCOPE}): MANAGE_GRANT,
    frozenset({SCOPE, UPLOAD_SCOPE, MANAGE_SCOPE}): ALL_GRANT,
}
FLOW_COOKIE = "kb_mcp_flow"
FLOW_TTL = 900
CODE_TTL = 120
ACCESS_TTL = 900
REFRESH_TTL = 7 * 24 * 60 * 60
VERIFIER = re.compile(r"[a-zA-Z0-9._~-]{43,128}")
ORIGIN_AUTHORITY = re.compile(r"(?:[a-z0-9.-]+|\[[0-9a-f:]+\])(?::[0-9]+)?", re.IGNORECASE)


def manage_pilot_enabled() -> bool:
    return os.environ.get(MANAGE_PILOT_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def is_redirect(url: str) -> bool:
    address = urlsplit(url)
    return (bool(address.hostname) and address.username is None and not address.fragment
            and (address.scheme == "https" or address.scheme == "http" and address.hostname in {"127.0.0.1", "::1", "localhost"})
            and all(32 < ord(character) < 127 for character in url)
            and not any(key in {"code", "state", "error", "iss"} for key, _ in parse_qsl(address.query)))


@dataclass(frozen=True)
class WorkBuddyConfig:
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str
    issuer: str
    require_pkce: bool = True
    mount_path: str = ""
    path_prefix: ClassVar[str] = ""
    display_name: ClassVar[str] = "WorkBuddy"
    permission_module: ClassVar[str] = "workbuddy"
    resume_parameter: ClassVar[str] = "workbuddyResume"
    client_auth_methods: ClassVar[tuple[str, ...]] = ("client_secret_basic", "client_secret_post")

    def __post_init__(self):
        issuer = urlsplit(self.issuer)
        if (not self.client_id or len(self.client_secret) < 24 or not is_redirect(self.redirect_uri)
                or not is_redirect(self.issuer) or issuer.path or issuer.query or "\\" in self.redirect_uri
                or not ORIGIN_AUTHORITY.fullmatch(issuer.netloc) or not ORIGIN_AUTHORITY.fullmatch(urlsplit(self.redirect_uri).netloc)):
            raise ValueError(f"Invalid {self.display_name} OAuth configuration")

    @property
    def public_base(self) -> str:
        return self.issuer + self.mount_path

    @property
    def authorization_issuer(self) -> str:
        return self.public_base + self.path_prefix

    @property
    def mcp_path(self) -> str:
        return self.path_prefix + MCP_PATH

    @property
    def resource_metadata(self) -> str:
        return "/.well-known/oauth-protected-resource" + self.mcp_path

    @property
    def audience(self) -> str:
        return self.public_base + self.mcp_path

    @classmethod
    def from_env(cls):
        names = ("WORKBUDDY_CLIENT_ID", "WORKBUDDY_CLIENT_SECRET", "WORKBUDDY_REDIRECT_URI")
        values = tuple(os.environ.get(name, "").strip() for name in names)
        if not any(values):
            return None
        values += (setting("KB_PUBLIC_ORIGIN").strip(),)
        if not all(values):
            raise RuntimeError("Configure all WorkBuddy OAuth variables and the knowledge base public origin")
        pkce = os.environ.get("WORKBUDDY_REQUIRE_PKCE", "true").lower()
        if pkce not in {"true", "false"}:
            raise RuntimeError("WORKBUDDY_REQUIRE_PKCE must be true or false")
        return cls(*values, require_pkce=(pkce == "true"))


class CodexConfig(WorkBuddyConfig):
    path_prefix = "/codex"
    display_name = "Codex"
    permission_module = "codex"
    resume_parameter = "codexResume"
    client_auth_methods = ("none",)

    def __post_init__(self):
        super().__post_init__()
        callback = urlsplit(self.redirect_uri)
        if (not self.require_pkce or callback.scheme != "http" or not callback.port
                or callback.netloc != f"127.0.0.1:{callback.port}" or callback.path != "/callback" or callback.query):
            raise ValueError("Codex requires S256 PKCE and an exact http://127.0.0.1:<port>/callback URI")

    @classmethod
    def from_env(cls):
        names = ("CODEX_MCP_CLIENT_ID", "CODEX_MCP_CURSOR_SECRET", "CODEX_MCP_REDIRECT_URI")
        values = tuple(os.environ.get(name, "").strip() for name in names)
        if not any(values):
            return None
        values += (setting("KB_PUBLIC_ORIGIN").strip(),)
        if not all(values):
            raise RuntimeError("Configure all Codex MCP variables and the knowledge base public origin")
        return cls(*values)


class OAuthFailure(ValueError):
    def __init__(self, trace: str, error: str, reason: str, *, status: int = 400, bearer: str | None = None):
        super().__init__(reason)
        self.trace, self.error, self.reason, self.status, self.bearer = trace, error, reason, status, bearer


def oauth_error(request: Request, error: OAuthFailure) -> JSONResponse:
    LOGGER.log(logging.ERROR if error.status >= 500 else logging.WARNING,
               "agent_oauth_failed path=%r trace_id=%s error=%s reason=%s status=%s",
               request.url.path, error.trace, error.error, error.reason, error.status)
    headers = {**PRIVATE_HEADERS, "X-Trace-Id": error.trace}
    if error.bearer is not None:
        headers["WWW-Authenticate"] = error.bearer
    return JSONResponse({"error": error.error, "traceId": error.trace}, status_code=error.status, headers=headers)


def required(config: WorkBuddyConfig | None, trace: str) -> WorkBuddyConfig:
    if config is None:
        raise OAuthFailure(trace, "temporarily_unavailable", "WORKBUDDY_OAUTH_NOT_CONFIGURED", status=503)
    return config


def bearer_challenge(config: WorkBuddyConfig, error: str | None = None, *, scope: str = SCOPE) -> str:
    challenge = f'Bearer resource_metadata="{config.public_base}{config.resource_metadata}", scope="{scope}"'
    return challenge if error is None else f'{challenge}, error="{error}"'


def secure_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def invalid_client(trace: str) -> OAuthFailure:
    return OAuthFailure(trace, "invalid_client", "WORKBUDDY_CLIENT_AUTH_INVALID", status=401, bearer='Basic realm="workbuddy"')


def parameters(query, trace: str) -> dict[str, str]:
    result = {}
    for key, value in query:
        if key in result:
            raise OAuthFailure(trace, "invalid_request", "WORKBUDDY_PARAMETER_DUPLICATE")
        result[key] = value
    return result


@dataclass(frozen=True)
class Form:
    values: dict[str, str]
    trace: str


async def read_form(request: Request) -> Form:
    trace = uuid4().hex
    if request.headers.get("Content-Type", "").partition(";")[0].strip().lower() != "application/x-www-form-urlencoded":
        raise OAuthFailure(trace, "invalid_request", "WORKBUDDY_FORM_CONTENT_TYPE_INVALID")
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > 16384:
            raise OAuthFailure(trace, "invalid_request", "WORKBUDDY_FORM_TOO_LARGE", status=413)
        content.extend(chunk)
    try:
        fields = parse_qsl(content.decode("ascii"), keep_blank_values=True, errors="strict", max_num_fields=20)
    except (ValueError, UnicodeError):
        raise OAuthFailure(trace, "invalid_request", "WORKBUDDY_FORM_INVALID") from None
    return Form(parameters(fields, trace), trace)


def authenticate_client(request: Request, form: Form, config: WorkBuddyConfig) -> None:
    client, secret = form.values.get("client_id", ""), form.values.get("client_secret", "")
    values = request.headers.getlist("Authorization")
    if config.client_auth_methods == ("none",):
        if values or "client_secret" in form.values or client != config.client_id:
            raise invalid_client(form.trace)
        return
    if values:
        if len(values) != 1 or not values[0].lower().startswith("basic ") or client or secret or len(values[0]) > 8192:
            raise invalid_client(form.trace)
        try:
            decoded = base64.b64decode(values[0][6:], validate=True).decode("ascii")
            user, separator, password = decoded.partition(":")
            if not separator:
                raise ValueError("Missing separator")
            client, secret = unquote_plus(user, errors="strict"), unquote_plus(password, errors="strict")
        except (ValueError, UnicodeError):
            raise invalid_client(form.trace) from None
    secret_valid = secure_equals(secret, config.client_secret)
    if not secret_valid or client != config.client_id:
        raise invalid_client(form.trace)


def normalized_scope(value: str, trace: str) -> str:
    scopes = frozenset(value.split(" "))
    if MANAGE_SCOPE in scopes and not manage_pilot_enabled():
        raise OAuthFailure(trace, "invalid_scope", "WORKBUDDY_SCOPE_INVALID")
    canonical = GRANT_SCOPES.get(scopes)
    if canonical is None:
        raise OAuthFailure(trace, "invalid_scope", "WORKBUDDY_SCOPE_INVALID")
    return canonical


def validate_authorization(values: dict[str, str], config: WorkBuddyConfig, trace: str) -> tuple[str | None, str]:
    if values.get("client_id") != config.client_id or values.get("redirect_uri") != config.redirect_uri:
        raise OAuthFailure(trace, "invalid_request", "WORKBUDDY_CLIENT_REDIRECT_INVALID")
    if values.get("response_type") != "code":
        raise OAuthFailure(trace, "unsupported_response_type", "WORKBUDDY_GRANT_TYPE_INVALID")
    normalized_scope(values.get("scope", SCOPE), trace)
    if values.get("resource", config.audience) != config.audience:
        raise OAuthFailure(trace, "invalid_target", "WORKBUDDY_AUDIENCE_INVALID")
    state = values.get("state", "")
    if not 0 < len(state) <= 1024 or any(not 32 < ord(ch) < 127 for ch in state):
        raise OAuthFailure(trace, "invalid_request", "WORKBUDDY_STATE_INVALID")
    challenge = values.get("code_challenge")
    method = values.get("code_challenge_method")
    if (config.require_pkce or challenge is not None or method is not None) and (not token_matches_format(challenge) or method != "S256"):
        raise OAuthFailure(trace, "invalid_request", "WORKBUDDY_PKCE_REQUIRED")
    return challenge, state


def load_intent(connection: Connection, config: WorkBuddyConfig, resume: str, browser: str | None, trace: str, *,
                consume=False, local_identity=False):
    if not token_matches_format(resume) or not token_matches_format(browser):
        raise OAuthFailure(trace, "invalid_request", "WORKBUDDY_BROWSER_FLOW_INVALID")
    row = connection.execute(
        """SELECT id,pkce_challenge,context FROM auth_request
           WHERE kind='MCP_LOGIN' AND digest=%s AND client_id=%s AND redirect_uri=%s
             AND expires_at>clock_timestamp() AND consumed_at IS NULL"""
        + (" AND identity_source='LOCAL'" if local_identity else "") + (" FOR UPDATE" if consume else ""),
        (digest_token(resume), config.client_id, config.redirect_uri),
    ).fetchone()
    if row is None or not secure_equals(row[2]["browser"], digest_token(browser)) or row[2]["audience"] != config.audience:
        raise OAuthFailure(trace, "invalid_request", "WORKBUDDY_BROWSER_FLOW_INVALID")
    return row


def consent_page(resume: str, csrf: str, employee: str, config: WorkBuddyConfig, scope: str = SCOPE) -> HTMLResponse:
    title = f"授权 {config.display_name}"
    granted = set(scope.split(" "))
    uploads = "也可按你的指示向可写企业空间上传文件、追加版本，并在你确认后添加标签。" if UPLOAD_SCOPE in granted else ""
    manage = "也可在你每次于独立确认页面确认后创建目录、重命名或同空间移动你有权手工管理的资料。" if MANAGE_SCOPE in granted else ""
    form = f"""<p>当前员工 {escape(employee)}。授权后，{escape(config.display_name)} 可查找和引用你有权通过 Agent 使用的知识。{uploads}{manage}</p>
    <form class="actions" method="post" action="{escape(config.mount_path + config.path_prefix)}/oauth/continue">
      <input type="hidden" name="resume" value="{escape(resume)}">
      <input type="hidden" name="csrf" value="{escape(csrf)}">
      <button class="btn btn-primary" type="submit">确认授权</button>
    </form>"""
    return HTMLResponse(identity_panel(title, title, form, prefix=config.mount_path), headers={**PRIVATE_HEADERS, "Referrer-Policy": "strict-origin", "Content-Security-Policy":
                        "default-src 'none'; style-src 'self'; font-src 'self'; form-action 'self'; "
                        "frame-ancestors 'none'; base-uri 'none'"})


def redirect_result(config: WorkBuddyConfig, state: str, code: str) -> RedirectResponse:
    target = urlsplit(config.redirect_uri)
    suffix = urlencode({"code": code, "state": state, "iss": config.authorization_issuer})
    return RedirectResponse(urlunsplit(target._replace(query=f"{target.query}&{suffix}" if target.query else suffix)),
                            status_code=303, headers=PRIVATE_HEADERS)


def read_employee(connection: Connection, corp: str | None, user: UUID, trace: str, *, lock=False):
    if corp is None:
        account = connection.execute(
            "SELECT display_name FROM kb_user WHERE id=%s AND status='ACTIVE' AND (NOT %s OR login_method='DINGTALK')"
            + (" FOR SHARE" if lock else ""),
            (user, scan_only()),
        ).fetchone()
        return account[0] if account is not None else None
    employee = connection.execute(
        """SELECT u.display_name,u.status,o.status <> 'INITIALIZING'
               AND o.last_success_at > statement_timestamp() - make_interval(secs => %s)
           FROM org_user u JOIN org_sync_state o ON o.corp_id=u.corp_id
           WHERE u.corp_id=%s AND u.id=%s""" + (" FOR SHARE OF u" if lock else ""),
        (ORG_SNAPSHOT_MAX_SECONDS, corp, user),
    ).fetchone()
    if employee is not None and employee[1] == "ACTIVE" and not employee[2]:
        raise OAuthFailure(trace, "temporarily_unavailable", "ORG_SNAPSHOT_STALE", status=503)
    return employee[0] if employee is not None and employee[1] == "ACTIVE" else None


def require_agent_module(connection, user, config, corp, trace, *, token_request=False):
    if corp is None:
        try:
            require_module(connection, user, config.permission_module, trace)
        except AuthError as error:
            if token_request:
                raise OAuthFailure(trace, "invalid_grant", error.reason) from error
            raise OAuthFailure(trace, "insufficient_scope", error.reason, status=403,
                               bearer=bearer_challenge(config, "insufficient_scope")) from error


def read_agent_actor(connection: Connection, request: Request, config: WorkBuddyConfig, corp: str | None, trace: str,
                     *, required_scope: str = SCOPE) -> tuple[UUID, str]:
    headers = request.headers.getlist("Authorization")
    scheme, _, token = headers[0].partition(" ") if len(headers) == 1 else ("", "", "")
    if scheme.lower() != "bearer" or not token_matches_format(token):
        raise OAuthFailure(trace, "invalid_token", "WORKBUDDY_BEARER_REQUIRED", status=401, bearer=bearer_challenge(config))
    row = connection.execute(
        """SELECT user_id, scopes FROM auth_session
           WHERE client_kind='MCP' AND client_id=%s AND audience=%s AND credential_digest=%s
             AND revoked_at IS NULL AND expires_at>statement_timestamp()"""
        + (" AND identity_source='LOCAL'" if corp is None else ""),
        (config.client_id, config.audience, digest_token(token)),
    ).fetchone()
    employee = read_employee(connection, corp, row[0], trace) if row is not None else None
    if employee is None:
        raise OAuthFailure(trace, "invalid_token", "WORKBUDDY_TOKEN_INACTIVE", status=401, bearer=bearer_challenge(config, "invalid_token"))
    if required_scope not in row[1]:
        requested = (UPLOAD_GRANT if required_scope == UPLOAD_SCOPE
                     else MANAGE_GRANT if required_scope == MANAGE_SCOPE else SCOPE)
        raise OAuthFailure(trace, "insufficient_scope", "WORKBUDDY_TOKEN_SCOPE_DENIED", status=403,
                           bearer=bearer_challenge(config, "insufficient_scope", scope=requested))
    require_agent_module(connection, row[0], config, corp, trace)
    request.state.agent_upload_authorized = UPLOAD_SCOPE in row[1]
    request.state.agent_manage_authorized = MANAGE_SCOPE in row[1]
    return row[0], employee


def verify_pkce(challenge: str | None, verifier: str, config: WorkBuddyConfig) -> bool:
    if challenge is None:
        return not config.require_pkce and not verifier
    if not VERIFIER.fullmatch(verifier):
        return False
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return secure_equals(digest, challenge)


def exchange_code(connection: Connection, form: Form, config: WorkBuddyConfig, corp: str | None, access: str, refresh: str) -> str:
    request = form.values
    grant = OAuthFailure(form.trace, "invalid_grant", "WORKBUDDY_CODE_BINDING_INVALID")
    if not token_matches_format(request.get("code")) or request.get("redirect_uri") != config.redirect_uri:
        raise grant
    row = connection.execute(
        """SELECT id,user_id,pkce_challenge,context FROM auth_request
           WHERE kind='OAUTH_CODE' AND digest=%s AND client_id=%s AND redirect_uri=%s
             AND expires_at>clock_timestamp() AND consumed_at IS NULL"""
        + (" AND identity_source='LOCAL'" if corp is None else ""),
        (digest_token(request["code"]), config.client_id, config.redirect_uri),
    ).fetchone()
    if (row is None or row[3].get("audience") != config.audience
            or row[3].get("scope") not in set(GRANT_SCOPES.values())
            or (MANAGE_SCOPE in row[3].get("scope", "").split(" ") and not manage_pilot_enabled())
            or not verify_pkce(row[2], request.get("code_verifier", ""), config)):
        raise grant
    request_id, user, _, _ = row
    if read_employee(connection, corp, user, form.trace, lock=True) is None:
        raise OAuthFailure(form.trace, "invalid_grant", "WORKBUDDY_EMPLOYEE_INACTIVE")
    require_agent_module(connection, user, config, corp, form.trace, token_request=True)
    # Credential invalidation locks the account first, then consumes codes.
    changed = connection.execute(
        """UPDATE auth_request SET consumed_at=clock_timestamp()
           WHERE id=%s AND consumed_at IS NULL AND expires_at>clock_timestamp() RETURNING id""", (request_id,),
    ).fetchone()
    if changed is None:
        raise grant
    identity_column, identity_value = (",identity_source", ",'LOCAL'") if corp is None else ("", "")
    session, = connection.execute(
        f"""INSERT INTO auth_session (user_id,client_id,client_kind,credential_digest,scopes,audience,
                                            expires_at,refresh_digest,refresh_expires_at{identity_column})
            VALUES (%s,%s,'MCP',%s,%s,%s,clock_timestamp()+make_interval(secs=>%s),%s,
                    clock_timestamp()+make_interval(secs=>%s){identity_value}) RETURNING id""",
        (user, config.client_id, digest_token(access), row[3]["scope"].split(), config.audience, ACCESS_TTL, digest_token(refresh), REFRESH_TTL),
    ).fetchone()
    append_audit(connection, actor_kind="USER", actor_user_id=user, action="MCP_TOKEN_ISSUED", result="SUCCESS",
                 trace_id=form.trace, details={"sessionId": str(session)})
    return row[3]["scope"]


def rotate_refresh(connection: Connection, form: Form, config: WorkBuddyConfig, corp: str | None, access: str, refresh: str) -> str:
    token = form.values.get("refresh_token")
    invalid = OAuthFailure(form.trace, "invalid_grant", "WORKBUDDY_REFRESH_INVALID")
    if not token_matches_format(token):
        raise invalid
    digest = digest_token(token)
    row = connection.execute(
        """SELECT id,user_id,scopes FROM auth_session WHERE client_id=%s AND client_kind='MCP' AND refresh_digest=%s AND audience=%s
           AND revoked_at IS NULL AND refresh_expires_at>clock_timestamp()"""
        + (" AND identity_source='LOCAL'" if corp is None else ""),
        (config.client_id, digest, config.audience),
    ).fetchone()
    if row is None or read_employee(connection, corp, row[1], form.trace, lock=True) is None:
        raise invalid
    require_agent_module(connection, row[1], config, corp, form.trace, token_request=True)
    session = connection.execute(
        """UPDATE auth_session SET credential_digest=%s, refresh_digest=%s, expires_at=clock_timestamp()+make_interval(secs=>%s)
           WHERE id=%s AND refresh_digest=%s AND revoked_at IS NULL AND refresh_expires_at>clock_timestamp()
             AND client_kind='MCP' AND client_id=%s AND audience=%s AND scopes=%s::text[]"""
        + (" AND identity_source='LOCAL'" if corp is None else "") + " RETURNING id",
        (digest_token(access), digest_token(refresh), ACCESS_TTL, row[0], digest, config.client_id, config.audience, row[2]),
    ).fetchone()
    if session is None:
        raise invalid
    append_audit(connection, actor_kind="USER", actor_user_id=row[1], action="MCP_TOKEN_REFRESH", result="SUCCESS",
                 trace_id=form.trace, details={"sessionId": str(session[0])})
    return " ".join(row[2])


def register_workbuddy_auth(app: FastAPI, database_url: str, oauth: DingTalkClient | None, configured: WorkBuddyConfig | None) -> None:
    protect_auth_access_logs()
    app.add_exception_handler(OAuthFailure, oauth_error)
    router = APIRouter()
    local_identity = oauth is None
    corp = oauth.config.corp_id if oauth is not None else None
    identity_column, identity_value = (",identity_source", ",'LOCAL'") if local_identity else ("", "")
    prefix = configured.path_prefix if configured is not None else ""
    oauth_path = prefix + "/oauth"
    continue_path = oauth_path + "/continue"
    metadata_path = configured.resource_metadata if configured is not None else RESOURCE_METADATA

    def supported_scopes():
        scopes = [SCOPE, UPLOAD_SCOPE] if local_identity else [SCOPE]
        if local_identity and manage_pilot_enabled():
            scopes.append(MANAGE_SCOPE)
        return scopes

    @router.get("/.well-known/oauth-authorization-server" + prefix)
    def authorization_metadata():
        config = required(configured, uuid4().hex)
        return JSONResponse({"issuer": config.authorization_issuer, "authorization_endpoint": config.public_base + oauth_path + "/authorize",
                             "token_endpoint": config.public_base + oauth_path + "/token",
                             "revocation_endpoint": config.public_base + oauth_path + "/revoke",
                             "userinfo_endpoint": config.public_base + oauth_path + "/userinfo", "scopes_supported": supported_scopes(),
                             "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
                             "token_endpoint_auth_methods_supported": list(config.client_auth_methods),
                             "revocation_endpoint_auth_methods_supported": list(config.client_auth_methods),
                             "code_challenge_methods_supported": ["S256"], "authorization_response_iss_parameter_supported": True})

    @router.get(metadata_path)
    def protected_metadata():
        config = required(configured, uuid4().hex)
        return JSONResponse({"resource": config.audience, "authorization_servers": [config.authorization_issuer],
                             "bearer_methods_supported": ["header"], "scopes_supported": supported_scopes()})

    if not prefix:
        router.add_api_route("/.well-known/oauth-protected-resource", protected_metadata, methods=["GET"])

    @router.get(oauth_path + "/authorize")
    def authorize(request: Request):
        request_id = uuid4()
        trace = request_id.hex
        config = required(configured, trace)
        challenge, state = validate_authorization(parameters(request.query_params.multi_items(), trace), config, trace)
        resume = secrets.token_urlsafe(32)
        browser = request.cookies.get(FLOW_COOKIE)
        if not token_matches_format(browser):
            browser = secrets.token_urlsafe(32)
        scope = normalized_scope(request.query_params.get("scope", SCOPE), trace)
        if not local_identity and scope != SCOPE:
            raise OAuthFailure(trace, "invalid_scope", "WORKBUDDY_SCOPE_INVALID")
        context = {"browser": digest_token(browser), "state": state, "audience": config.audience, "scope": scope}
        with auth_connection(database_url, trace, failure_reason="WORKBUDDY_OAUTH_DATABASE_ERROR") as connection:
            connection.execute(
                f"""INSERT INTO auth_request (id,kind,digest,client_id,redirect_uri,pkce_challenge,context,expires_at{identity_column})
                    VALUES (%s,'MCP_LOGIN',%s,%s,%s,%s,%s,clock_timestamp()+make_interval(secs=>%s){identity_value})""",
                (request_id, digest_token(resume), config.client_id, config.redirect_uri, challenge, Jsonb(context), FLOW_TTL),
            )
        response = RedirectResponse(f"{config.mount_path}{continue_path}?resume={resume}", status_code=303, headers=PRIVATE_HEADERS)
        secure = secure_cookie(request) if oauth is None else oauth.config.secure_cookies
        response.set_cookie(FLOW_COOKIE, browser, max_age=FLOW_TTL, path=config.mount_path + oauth_path, secure=secure,
                            httponly=True, samesite="lax")
        LOGGER.info("agent_oauth_started trace_id=%s host=%s", trace, config.display_name)
        return response

    @router.get(continue_path)
    def show_consent(request: Request):
        trace = uuid4().hex
        config = required(configured, trace)
        resume = parameters(request.query_params.multi_items(), trace).get("resume", "")
        credential = request.cookies.get(SESSION_COOKIE)
        with auth_connection(database_url, trace, failure_reason="WORKBUDDY_OAUTH_DATABASE_ERROR") as connection:
            _, _, context = load_intent(connection, config, resume, request.cookies.get(FLOW_COOKIE), trace, local_identity=local_identity)
            try:
                employee = read_item_web_actor(connection, oauth, credential, trace)
            except AuthError as error:
                if error.status != 401:
                    raise
            else:
                require_agent_module(connection, employee.user_id, config, corp, trace)
                return consent_page(resume, csrf_token(credential), employee.display_name, config, context.get("scope", SCOPE))
        if local_identity:
            return RedirectResponse(f"{config.mount_path}{KB_WEB_PATH}/login?{config.resume_parameter}={resume}",
                                    status_code=303, headers=PRIVATE_HEADERS)
        return begin_dingtalk(request, database_url, oauth, f"/oauth/continue?resume={resume}")

    @router.post(continue_path)
    def consent(request: Request, form: Form = Depends(read_form)):
        trace = form.trace
        config = required(configured, trace)
        if local_identity:
            verify_local_origin(request, trace)
        credential = request.cookies.get(SESSION_COOKIE)
        if not token_matches_format(credential) or not secure_equals(form.values.get("csrf", ""), csrf_token(credential)):
            raise OAuthFailure(trace, "access_denied", "WORKBUDDY_CONSENT_CSRF_INVALID", status=403)
        browser = request.cookies.get(FLOW_COOKIE)
        resume = form.values.get("resume", "")
        code = secrets.token_urlsafe(32)
        with auth_connection(database_url, trace, failure_reason="WORKBUDDY_OAUTH_DATABASE_ERROR") as connection, connection.transaction():
            employee = read_item_web_actor(connection, oauth, credential, trace)
            if isinstance(employee, LocalSession):
                lock_local_session(connection, employee)
            else:
                lock_web_session(connection, employee)
            employee = read_item_web_actor(connection, oauth, credential, trace)
            require_agent_module(connection, employee.user_id, config, corp, trace)
            intent, challenge, context = load_intent(connection, config, resume, browser, trace, consume=True, local_identity=local_identity)
            changed = connection.execute("UPDATE auth_request SET consumed_at=clock_timestamp() WHERE id=%s AND expires_at>clock_timestamp() RETURNING id",
                                         (intent,)).fetchone()
            if changed is None:
                raise OAuthFailure(trace, "invalid_request", "WORKBUDDY_BROWSER_FLOW_EXPIRED")
            connection.execute(
                f"""INSERT INTO auth_request (kind,digest,client_id,redirect_uri,user_id,pkce_challenge,context,expires_at{identity_column})
                    VALUES ('OAUTH_CODE',%s,%s,%s,%s,%s,%s,clock_timestamp()+make_interval(secs=>%s){identity_value})""",
                (digest_token(code), config.client_id, config.redirect_uri, employee.user_id, challenge,
                 Jsonb({"audience": config.audience, "scope": context.get("scope", SCOPE)}), CODE_TTL),
            )
            append_audit(connection, actor_kind="USER", actor_user_id=employee.user_id, action="MCP_OAUTH_CONSENT",
                         result="SUCCESS", trace_id=trace, details={"requestId": str(intent)})
        return redirect_result(config, context["state"], code)

    @router.post(oauth_path + "/token")
    def token(request: Request, form: Form = Depends(read_form)):
        trace = form.trace
        config = required(configured, trace)
        authenticate_client(request, form, config)
        if form.values.get("resource", config.audience) != config.audience:
            raise OAuthFailure(trace, "invalid_target", "WORKBUDDY_AUDIENCE_INVALID")
        requested_scope = normalized_scope(form.values["scope"], trace) if "scope" in form.values else None
        grant = form.values.get("grant_type")
        if grant not in {"authorization_code", "refresh_token"}:
            raise OAuthFailure(trace, "unsupported_grant_type", "WORKBUDDY_GRANT_TYPE_INVALID")
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with auth_connection(database_url, trace, failure_reason="WORKBUDDY_OAUTH_DATABASE_ERROR") as connection, connection.transaction():
            if grant == "authorization_code":
                scope = exchange_code(connection, form, config, corp, access, refresh)
            else:
                scope = rotate_refresh(connection, form, config, corp, access, refresh)
            if requested_scope is not None and requested_scope != scope:
                raise OAuthFailure(trace, "invalid_scope", "WORKBUDDY_SCOPE_INVALID")
        return JSONResponse({"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_TTL,
                             "scope": scope, "refresh_token": refresh}, headers={**PRIVATE_HEADERS, "Pragma": "no-cache", "X-Trace-Id": trace})

    @router.post(oauth_path + "/revoke")
    def revoke(request: Request, form: Form = Depends(read_form)):
        trace = form.trace
        config = required(configured, trace)
        authenticate_client(request, form, config)
        token = form.values.get("token", "")
        if not token:
            raise OAuthFailure(trace, "invalid_request", "WORKBUDDY_REVOCATION_TOKEN_REQUIRED")
        if token_matches_format(token):
            with auth_connection(database_url, trace, failure_reason="WORKBUDDY_OAUTH_DATABASE_ERROR") as connection, connection.transaction():
                digest = digest_token(token)
                match = """client_kind='MCP' AND client_id=%s AND audience=%s AND revoked_at IS NULL
                           AND (credential_digest=%s OR refresh_digest=%s)"""
                if local_identity:
                    match += " AND identity_source='LOCAL'"
                params = (config.client_id, config.audience, digest, digest)
                # Match the account-before-credentials order used by password reset and deactivation.
                if local_identity:
                    connection.execute(
                        f"""SELECT id FROM kb_user WHERE id IN (SELECT user_id FROM auth_session WHERE {match})
                            ORDER BY id FOR SHARE""", params,
                    ).fetchall()
                for session, user in connection.execute(
                    f"""UPDATE auth_session SET revoked_at=clock_timestamp() WHERE {match} RETURNING id,user_id""", params,
                ).fetchall():
                    append_audit(connection, actor_kind="USER", actor_user_id=user, action="MCP_TOKEN_REVOKED", result="SUCCESS",
                                 trace_id=trace, details={"sessionId": str(session)})
        return JSONResponse({}, headers={**PRIVATE_HEADERS, "X-Trace-Id": trace})

    @router.get(oauth_path + "/userinfo")
    def userinfo(request: Request):
        trace = uuid4().hex
        config = required(configured, trace)
        with auth_connection(database_url, trace, failure_reason="WORKBUDDY_OAUTH_DATABASE_ERROR") as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            user, employee = read_agent_actor(connection, request, config, corp, trace)
        return JSONResponse({"sub": str(user), "name": employee}, headers={**PRIVATE_HEADERS, "X-Trace-Id": trace})

    app.include_router(router)
