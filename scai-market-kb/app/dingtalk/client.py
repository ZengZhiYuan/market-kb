import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from app.dingtalk.settings import setting
from app.public_paths import public_prefix

LOGGER = logging.getLogger("uvicorn.error")
AUTHORIZATION_URL = "https://login.dingtalk.com/oauth2/auth"
API_URL = "https://api.dingtalk.com"
EMPLOYEE_URL = "https://oapi.dingtalk.com/topapi/user/getbyunionid"
CALLBACK_PATH = "/auth/dingtalk/callback"
MAX_RESPONSE_BYTES = 65536
APP_TOKEN_REFRESH_MARGIN_SECONDS = 300


@dataclass(frozen=True)
class DingTalkConfig:
    corp_id: str
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str
    callback_path: str = CALLBACK_PATH

    def __post_init__(self) -> None:
        try:
            parts = urlsplit(self.redirect_uri)
            port = parts.port
        except ValueError:
            raise ValueError("DINGTALK_REDIRECT_URI must be a valid URL") from None
        loopback = parts.hostname in {"127.0.0.1", "::1", "localhost"}
        if (
            not parts.hostname
            or port == 0
            or any(character.isspace() for character in self.redirect_uri)
            or parts.path != self.callback_path
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or not (parts.scheme == "https" or (parts.scheme == "http" and loopback))
        ):
            raise ValueError("DINGTALK_REDIRECT_URI must use the configured callback path and HTTPS or loopback HTTP")
        if not all(value.strip() for value in (self.corp_id, self.client_id, self.client_secret)):
            raise ValueError("DingTalk CorpId, app key and app secret are required")

    @property
    def secure_cookies(self) -> bool:
        return urlsplit(self.redirect_uri).scheme == "https"

    @classmethod
    def from_env(cls) -> "DingTalkConfig | None":
        names = ("DINGTALK_CORP_ID", "DINGTALK_CLIENT_ID", "DINGTALK_CLIENT_SECRET", "DINGTALK_REDIRECT_URI")
        values = [setting(name).strip() for name in names]
        if not any(values):
            return None
        missing = [name for name, value in zip(names, values, strict=True) if not value]
        if missing:
            raise ValueError(f"Missing DingTalk OAuth configuration: {', '.join(missing)}")
        return cls(*values, callback_path=public_prefix() + CALLBACK_PATH)


@dataclass(frozen=True)
class DingTalkIdentity:
    corp_id: str
    employee_id: str


class DingTalkProviderError(RuntimeError):
    def __init__(self, step: str, reason: str, status: int | None = None) -> None:
        super().__init__(f"DingTalk {step}: {reason}")
        self.step = step
        self.reason = reason
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def send_json(step: str, request: Request) -> dict[str, Any]:
    try:
        with build_opener(NoRedirect()).open(request, timeout=5) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        upstream_code = None
        try:
            body = error.read(4096)
            parsed = json.loads(body) if body else None
            if isinstance(parsed, dict):
                candidate = parsed.get("code") or parsed.get("errcode")
                if isinstance(candidate, (str, int)) and len(str(candidate)) <= 128:
                    upstream_code = str(candidate)
        except (OSError, ValueError, UnicodeError):
            upstream_code = None
        finally:
            error.close()
        LOGGER.warning("dingtalk_http_error step=%s status=%s upstream_code=%s", step, error.code, upstream_code)
        raise DingTalkProviderError(step, "HTTP_ERROR", error.code) from None
    except (URLError, OSError, HTTPException):
        raise DingTalkProviderError(step, "CONNECTION_ERROR") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise DingTalkProviderError(step, "RESPONSE_TOO_LARGE")
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise DingTalkProviderError(step, "INVALID_JSON") from None
    if not isinstance(value, dict):
        raise DingTalkProviderError(step, "INVALID_RESPONSE")
    return value


def required_text(step: str, payload: dict[str, Any], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise DingTalkProviderError(step, "INVALID_RESPONSE")
    return value


class DingTalkClient:
    def __init__(
        self,
        config: DingTalkConfig,
        *,
        send: Callable[[str, Request], dict[str, Any]] = send_json,
    ) -> None:
        self.config = config
        self.send = send
        self._token_lock = threading.Lock()
        self._cached_app_token: tuple[str, float] | None = None

    def authorization_url(self, state: str) -> str:
        parameters = {
            "client_id": self.config.client_id,
            "redirect_uri": self.config.redirect_uri,
            "response_type": "code",
            "scope": "openid corpid",
            "state": state,
            "prompt": "consent",
            "corpId": self.config.corp_id,
        }
        return f"{AUTHORIZATION_URL}?{urlencode(parameters, quote_via=quote)}"

    def exchange(self, code: str) -> DingTalkIdentity:
        user_token = self.post(
            "user_token",
            f"{API_URL}/v1.0/oauth2/userAccessToken",
            {
                "clientId": self.config.client_id,
                "clientSecret": self.config.client_secret,
                "grantType": "authorization_code",
                "code": code,
            },
        )
        corp_id = required_text("user_token", user_token, "corpId")
        if corp_id != self.config.corp_id:
            raise DingTalkProviderError("user_token", "CORP_MISMATCH")
        access_token = required_text("user_token", user_token, "accessToken")
        profile = self.send(
            "profile",
            Request(
                f"{API_URL}/v1.0/contact/users/me",
                headers={"x-acs-dingtalk-access-token": access_token},
            ),
        )
        union_id = required_text("profile", profile, "unionId")
        app_token = self.application_access_token()
        employee = self.post(
            "employee",
            f"{EMPLOYEE_URL}?{urlencode({'access_token': app_token})}",
            {"unionid": union_id},
        )
        error_code = employee.get("errcode")
        if type(error_code) is not int:
            raise DingTalkProviderError("employee", "INVALID_RESPONSE")
        if error_code != 0:
            raise DingTalkProviderError("employee", "API_ERROR", error_code)
        result = employee.get("result")
        if not isinstance(result, dict):
            raise DingTalkProviderError("employee", "INVALID_RESPONSE")
        return DingTalkIdentity(corp_id, required_text("employee", result, "userid"))

    def application_access_token(self) -> str:
        # 按钉钉返回的 expireIn 提前刷新并缓存应用令牌，避免通讯录连续分页触发限流。
        now = time.monotonic()
        with self._token_lock:
            if self._cached_app_token is not None and now < self._cached_app_token[1]:
                return self._cached_app_token[0]
            payload = self.post(
                "app_token",
                f"{API_URL}/v1.0/oauth2/accessToken",
                {"appKey": self.config.client_id, "appSecret": self.config.client_secret},
            )
            token = required_text("app_token", payload, "accessToken")
            expire_in = payload.get("expireIn")
            if type(expire_in) is int and expire_in > APP_TOKEN_REFRESH_MARGIN_SECONDS:
                self._cached_app_token = (token, time.monotonic() + expire_in - APP_TOKEN_REFRESH_MARGIN_SECONDS)
            return token

    def post(self, step: str, url: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.send(
            step,
            Request(url, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"}),
        )
