import hmac
import secrets
import unicodedata
from datetime import datetime
from threading import BoundedSemaphore
from typing import Annotated, NamedTuple
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from argon2 import PasswordHasher
from argon2.exceptions import HashingError, InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from psycopg import Connection
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, field_validator

from app.audit import append_audit
from app.dingtalk.settings import setting
from app.web_auth import (
    PRIVATE_HEADERS, SESSION_COOKIE, SESSION_PATH, SESSION_TTL_SECONDS, AuthError, auth_connection,
    auth_error_response, csrf_token, digest_token, token_matches_format, verify_web_csrf,
)

LOCAL_WEB_CLIENT = "kb-web"
ENROLLMENT_SECONDS = 30 * 60
RATE_SECONDS = 60
LOGIN_ACCOUNT_LIMIT = 8
LOGIN_CLIENT_LIMIT = 30
ENROLL_CLIENT_LIMIT = 20
PASSWORD_HASHER = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4)
PASSWORD_SLOTS = BoundedSemaphore(4)


class AuthInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


LoginName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]


def login_key(name: str) -> str:
    return unicodedata.normalize("NFKC", name).casefold().strip()


class NamedLoginInput(AuthInput):
    login_name: LoginName = Field(alias="loginName")

    @field_validator("login_name")
    @classmethod
    def validate_login_name(cls, value: str) -> str:
        key = login_key(value)
        if not 1 <= len(key) <= 128 or not key.isprintable() or any(char.isspace() for char in key):
            raise ValueError("Invalid login name")
        return value


class LoginInput(NamedLoginInput):
    password: SecretStr = Field(min_length=1, max_length=128)


class EnrollmentInput(AuthInput):
    token: SecretStr = Field(min_length=1, max_length=128)
    password: SecretStr = Field(alias="newPassword", min_length=8, max_length=128)


class LocalSession(NamedTuple):
    id: UUID
    user_id: UUID
    display_name: str
    expires_at: datetime
    system_admin: bool

    def data(self, token: str) -> dict:
        return {"userId": str(self.user_id), "displayName": self.display_name,
                "expiresAt": self.expires_at.isoformat(), "csrfToken": csrf_token(token), "systemAdmin": self.system_admin}


def auth_result(data: dict, trace: str, status: int = 200) -> JSONResponse:
    return JSONResponse({"data": data, "traceId": trace}, status_code=status, headers={**PRIVATE_HEADERS, "X-Trace-Id": trace})


def public_origin() -> str | None:
    value = setting("KB_PUBLIC_ORIGIN").strip()
    if not value:
        return None
    parsed = urlsplit(value)
    if (not parsed.hostname or parsed.username is not None or parsed.path or parsed.query or parsed.fragment
            or parsed.port == 0 or not (parsed.scheme == "https" or loopback_http(parsed.scheme, parsed.hostname))
            or any(char.isspace() or char == "\\" for char in value)):
        raise ValueError("KB_PUBLIC_ORIGIN must be an HTTPS origin or a loopback HTTP origin")
    return value


def loopback_http(scheme: str, host: str | None) -> bool:
    return scheme == "http" and host in {"127.0.0.1", "::1", "localhost"}


def verify_local_origin(request: Request, trace: str) -> None:
    origin = request.app.state.local_public_origin
    if origin is None and loopback_http(request.url.scheme, request.url.hostname):
        origin = f"{request.url.scheme}://{request.url.netloc}"
    if origin is None or request.headers.getlist("Origin") != [origin]:
        raise AuthError(403, "ACTION_FORBIDDEN", "LOCAL_AUTH_ORIGIN_INVALID", trace)


def scan_only() -> bool:
    value = setting("KB_DINGTALK_SCAN_ONLY", "false").strip().lower()
    if value not in {"true", "false"}:
        raise ValueError("KB_DINGTALK_SCAN_ONLY must be true or false")
    return value == "true"


def require_password_login(trace: str) -> None:
    if scan_only():
        raise AuthError(403, "ACTION_FORBIDDEN", "LOCAL_PASSWORD_LOGIN_DISABLED", trace, public_message="请使用钉钉扫码登录。")


class LocalAuthRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def authenticated_request(request: Request):
            trace = uuid4().hex
            request.state.trace_id = trace
            try:
                if request.method != "GET":
                    verify_local_origin(request, trace)
                return await handle(request)
            except RequestValidationError:
                if request.method == "POST" and request.url.path.rstrip("/").endswith("/admin/spaces"):
                    return auth_error_response(request, AuthError(
                        400, "INVALID_ARGUMENT", "SPACE_INPUT_INVALID", trace,
                        public_message="请检查空间信息。编码限 1 至 64 位小写字母、数字、下划线或短横线，首位须为字母或数字。"))
                if "/admin/spaces/" in request.url.path:
                    return auth_error_response(request, AuthError(
                        400, "INVALID_ARGUMENT", "SPACE_INPUT_INVALID", trace,
                        public_message="请检查空间名称、成员或角色信息。"))
                error = AuthError(400, "INVALID_ARGUMENT", "LOCAL_AUTH_INPUT_INVALID", trace,
                                  public_message="请核对账号、密码或激活信息。")
                return auth_error_response(request, error)
            except AuthError as error:
                response = auth_error_response(request, error)
                if error.code == "RATE_LIMITED":
                    response.headers["Retry-After"] = str(RATE_SECONDS)
                return response

        return authenticated_request


def read_local_session(connection: Connection, token: str | None, trace: str) -> LocalSession:
    if token is None:
        raise AuthError(401, "LOGIN_REQUIRED", "LOCAL_WEB_SESSION_MISSING", trace)
    if not token_matches_format(token):
        raise AuthError(401, "SESSION_EXPIRED", "LOCAL_WEB_SESSION_INVALID", trace)
    session = connection.execute(
        """
        SELECT s.id, u.id, u.display_name, s.expires_at,
               EXISTS (SELECT FROM kb_system_admin a WHERE a.user_id = u.id AND a.revoked_at IS NULL)
        FROM auth_session s JOIN kb_user u ON s.user_id = u.id
        WHERE s.client_kind = 'WEB' AND s.identity_source = 'LOCAL' AND s.client_id = %s
          AND s.credential_digest = %s AND s.revoked_at IS NULL AND s.expires_at > clock_timestamp()
          AND u.status = 'ACTIVE' AND (NOT %s OR (u.login_method='DINGTALK' AND s.web_auth_method='DINGTALK'))
        """,
        (LOCAL_WEB_CLIENT, digest_token(token), scan_only()),
    ).fetchone()
    if session is None:
        raise AuthError(401, "SESSION_EXPIRED", "LOCAL_WEB_SESSION_INACTIVE", trace)
    return LocalSession(*session)


def lock_local_web_actor(connection: Connection, request: Request, trace: str) -> LocalSession:
    verify_local_origin(request, trace)
    token = request.cookies.get(SESSION_COOKIE)
    actor = read_local_session(connection, token, trace)
    verify_web_csrf(request, token, trace)
    lock_local_session(connection, actor)
    return read_local_session(connection, token, trace)


def lock_local_session(connection: Connection, session: LocalSession) -> None:
    # Account and role mutations lock the user first. Logout locks the session.
    connection.execute("SELECT id FROM kb_user WHERE id=%s FOR SHARE", (session.user_id,)).fetchone()
    connection.execute("SELECT id FROM auth_session WHERE id=%s FOR SHARE", (session.id,)).fetchone()


def issue_local_web_session(connection: Connection, request: Request, user: UUID, method: str, trace: str) -> tuple[str, LocalSession]:
    previous = request.cookies.get(SESSION_COOKIE)
    if token_matches_format(previous):
        connection.execute(
            """UPDATE auth_session SET revoked_at=clock_timestamp()
               WHERE client_kind='WEB' AND identity_source='LOCAL' AND client_id=%s
                 AND credential_digest=%s AND revoked_at IS NULL""",
            (LOCAL_WEB_CLIENT, digest_token(previous)),
        )
    token = secrets.token_urlsafe(32)
    session = connection.execute(
        """INSERT INTO auth_session (user_id,client_id,client_kind,identity_source,credential_digest,expires_at,web_auth_method)
           VALUES (%s,%s,'WEB','LOCAL',%s,clock_timestamp()+make_interval(secs=>%s),%s) RETURNING id""",
        (user, LOCAL_WEB_CLIENT, digest_token(token), SESSION_TTL_SECONDS, method),
    ).fetchone()[0]
    active = read_local_session(connection, token, trace)
    append_audit(connection, actor_kind="USER", actor_user_id=user, action="WEB_LOGIN",
                 result="SUCCESS", trace_id=trace, details={"sessionId": str(session), "authMethod": method})
    return token, active


def consume_attempt(connection: Connection, key: str, limit: int) -> bool:
    attempts, = connection.execute(
        """
        INSERT INTO auth_attempt_bucket AS bucket (key_digest, attempts, expires_at)
        VALUES (%s, 1, clock_timestamp() + make_interval(secs => %s))
        ON CONFLICT (key_digest) DO UPDATE
        SET attempts = CASE WHEN bucket.expires_at <= clock_timestamp() THEN 1 ELSE least(bucket.attempts + 1, %s) END,
            expires_at = CASE WHEN bucket.expires_at <= clock_timestamp() THEN EXCLUDED.expires_at ELSE bucket.expires_at END
        RETURNING attempts
        """, (digest_token(key), RATE_SECONDS, limit + 1),
    ).fetchone()
    return attempts <= limit


def limit_attempts(connection: Connection, request: Request, trace: str, *, username: str | None = None,
                   purpose: str | None = None) -> None:
    client = request.client.host if request.client is not None else "unknown"
    flow = purpose or ("login" if username is not None else "enrollment")
    limit = LOGIN_CLIENT_LIMIT if username is not None else ENROLL_CLIENT_LIMIT
    with connection.transaction():
        allowed = consume_attempt(connection, f"{flow}:client:{client}", limit)
        if allowed and username is not None:
            allowed = consume_attempt(connection, f"login:account:{username}", LOGIN_ACCOUNT_LIMIT)
    connection.execute(
        """
        DELETE FROM auth_attempt_bucket WHERE key_digest IN (
            SELECT key_digest FROM auth_attempt_bucket WHERE expires_at <= statement_timestamp()
            ORDER BY expires_at LIMIT 32 FOR UPDATE SKIP LOCKED
        )
        """,
    )
    if not allowed:
        raise AuthError(429, "RATE_LIMITED", "LOCAL_AUTH_RATE_LIMITED", trace, public_message="请求过于频繁，请稍后重试。")


def password_bytes(password: SecretStr, trace: str) -> bytes:
    try:
        return password.get_secret_value().encode("utf-8")
    except UnicodeEncodeError:
        raise AuthError(400, "INVALID_ARGUMENT", "LOCAL_PASSWORD_ENCODING_INVALID", trace,
                        public_message="密码包含无效字符。") from None


def check_password(password: bytes, password_hash: str, trace: str) -> bool:
    try:
        with PASSWORD_SLOTS:
            return PASSWORD_HASHER.verify(password_hash, password)
    except VerifyMismatchError:
        return False
    except (InvalidHashError, VerificationError):
        raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "LOCAL_PASSWORD_HASH_INVALID", trace) from None


def enrollment_error(trace: str) -> AuthError:
    return AuthError(400, "ENROLLMENT_INVALID", "LOCAL_ENROLLMENT_INACTIVE", trace, public_message="激活或重置凭据无效或已过期。")


def complete_enrollment(connection: Connection, body: EnrollmentInput, trace: str) -> None:
    token = body.token.get_secret_value()
    if not token_matches_format(token):
        raise enrollment_error(trace)
    target = connection.execute(
        """
        SELECT e.id, e.user_id, e.kind FROM auth_enrollment e JOIN kb_user u ON u.id = e.user_id
        WHERE e.token_digest = %s AND e.consumed_at IS NULL AND e.revoked_at IS NULL
          AND e.expires_at > clock_timestamp() AND u.status = 'PENDING' AND u.login_method='PASSWORD'
        """, (digest_token(token),),
    ).fetchone()
    if target is None:
        raise enrollment_error(trace)
    password = password_bytes(body.password, trace)
    try:
        with PASSWORD_SLOTS:
            password_hash = PASSWORD_HASHER.hash(password)
    except HashingError:
        raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "LOCAL_PASSWORD_HASH_FAILED", trace) from None
    credential, user, kind = target
    with connection.transaction():
        eligibility = connection.execute("SELECT status,login_method FROM kb_user WHERE id=%s FOR UPDATE", (user,)).fetchone()
        if eligibility != ("PENDING", "PASSWORD"):
            raise enrollment_error(trace)
        consumed = connection.execute(
            """
            UPDATE auth_enrollment SET consumed_at = clock_timestamp()
            WHERE id = %s AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at > clock_timestamp()
            RETURNING id
            """, (credential,),
        ).fetchone()
        if consumed is None:
            raise enrollment_error(trace)
        connection.execute(
            "UPDATE kb_user SET status='ACTIVE', password_hash=%s, revision=revision+1, updated_at=clock_timestamp() WHERE id=%s",
            (password_hash, user),
        )
        append_audit(connection, actor_kind="USER", actor_user_id=user, action="ACCOUNT_ENROLLMENT_COMPLETED",
                     resource_id=user, result="SUCCESS", trace_id=trace, details={"credentialId": str(credential), "kind": kind})


def register_local_auth(app: FastAPI, database_url: str) -> None:
    app.state.local_public_origin = public_origin()
    app.add_exception_handler(AuthError, auth_error_response)
    dummy_hash = PASSWORD_HASHER.hash(secrets.token_urlsafe(32))
    router = APIRouter(route_class=LocalAuthRoute)

    @router.post(f"{SESSION_PATH}/login")
    def login(body: LoginInput, request: Request) -> JSONResponse:
        trace = request.state.trace_id
        require_password_login(trace)
        key = login_key(body.login_name)
        with auth_connection(database_url, trace, failure_reason="LOCAL_LOGIN_DATABASE_ERROR") as connection:
            limit_attempts(connection, request, trace, username=key)
            candidate = connection.execute(
                "SELECT id, password_hash FROM kb_user WHERE login_name_key=%s AND status='ACTIVE' AND login_method='PASSWORD'", (key,),
            ).fetchone()
            valid = check_password(password_bytes(body.password, trace), candidate[1] if candidate else dummy_hash, trace)
            invalid = AuthError(401, "INVALID_CREDENTIALS", "LOCAL_LOGIN_REJECTED", trace, public_message="账号或密码错误。")
            if candidate is None or not valid:
                raise invalid
            user, expected_hash = candidate
            with connection.transaction():
                current = connection.execute(
                    "SELECT password_hash FROM kb_user WHERE id=%s AND status='ACTIVE' AND login_method='PASSWORD' FOR UPDATE", (user,),
                ).fetchone()
                if current is None or not hmac.compare_digest(current[0], expected_hash):
                    raise invalid
                token, active = issue_local_web_session(connection, request, user, "PASSWORD", trace)
        response = auth_result(active.data(token), trace)
        response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL_SECONDS, path=f"{app.state.public_prefix}/", httponly=True,
                            secure=secure_cookie(request), samesite="lax")
        return response

    @router.post(f"{SESSION_PATH}/enrollment/complete", status_code=204)
    def enroll(body: EnrollmentInput, request: Request) -> Response:
        trace = request.state.trace_id
        require_password_login(trace)
        with auth_connection(database_url, trace, failure_reason="LOCAL_ENROLLMENT_DATABASE_ERROR") as connection:
            limit_attempts(connection, request, trace)
            complete_enrollment(connection, body, trace)
        return Response(status_code=204, headers={**PRIVATE_HEADERS, "X-Trace-Id": trace})

    @router.get(SESSION_PATH)
    def session(request: Request) -> JSONResponse:
        trace = request.state.trace_id
        token = request.cookies.get(SESSION_COOKIE)
        with auth_connection(database_url, trace) as connection:
            current = read_local_session(connection, token, trace)
        return auth_result(current.data(token), trace)

    @router.post(f"{SESSION_PATH}/logout", status_code=204)
    def logout(request: Request) -> Response:
        trace = request.state.trace_id
        token = request.cookies.get(SESSION_COOKIE)
        with auth_connection(database_url, trace) as connection, connection.transaction():
            current = read_local_session(connection, token, trace)
            verify_web_csrf(request, token, trace)
            changed = connection.execute(
                "UPDATE auth_session SET revoked_at=clock_timestamp() WHERE id=%s AND revoked_at IS NULL RETURNING id",
                (current.id,),
            ).fetchone()
            if changed is None:
                raise AuthError(401, "SESSION_EXPIRED", "LOCAL_WEB_SESSION_INACTIVE", trace)
            append_audit(connection, actor_kind="USER", actor_user_id=current.user_id, action="WEB_LOGOUT",
                         result="SUCCESS", trace_id=trace, details={"sessionId": str(current.id)})
        response = Response(status_code=204, headers={**PRIVATE_HEADERS, "X-Trace-Id": trace})
        response.delete_cookie(SESSION_COOKIE, path=f"{app.state.public_prefix}/", httponly=True,
                               secure=secure_cookie(request), samesite="lax")
        return response

    app.include_router(router)


def secure_cookie(request: Request) -> bool:
    origin = request.app.state.local_public_origin
    return origin.startswith("https://") if origin else request.url.scheme == "https"
