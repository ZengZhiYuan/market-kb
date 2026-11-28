import json
import re
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from app.dingtalk import NoRedirect
from app.outbox import PermanentTaskError, RetryableTaskError
from app.wecom_sdk import configured_secret, json_object, settings_for


API = "https://qyapi.weixin.qq.com"
MAX_HTTP_JSON = 8 * 1024 * 1024
TOKEN = re.compile(r"[A-Za-z0-9_.~+/-]{1,4096}={0,2}")


class WeComAPI:
    def __init__(self, request=None):
        self.request = request or build_opener(NoRedirect()).open
        self.tokens = {}

    def json(self, path, query, body=None):
        headers = {"Accept-Encoding": "identity"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(f"{API}/cgi-bin/{path}?{urlencode(query)}", data=json.dumps(body).encode() if body is not None else None, headers=headers)
        try:
            with self.request(request, timeout=15) as response:
                raw = response.read(MAX_HTTP_JSON + 1)
        except HTTPError as error:
            error.close()
            if error.code in {408, 429} or 500 <= error.code < 600:
                raise RetryableTaskError(f"WECOM_HTTP_{error.code}") from None
            raise PermanentTaskError(f"WECOM_HTTP_{error.code}") from None
        except (URLError, TimeoutError, ConnectionError):
            raise RetryableTaskError("WECOM_NETWORK_ERROR") from None
        if len(raw) > MAX_HTTP_JSON:
            raise PermanentTaskError("WECOM_RESPONSE_TOO_LARGE")
        data = json_object(raw)
        code = data.get("errcode")
        if type(code) is int and code == 0:
            return data
        if type(code) is int and code in {-1, 42001, 45009, 45011}:
            raise RetryableTaskError(f"WECOM_API_{str(code).replace('-', 'NEG_')}")
        if type(code) is int and 0 < code < 10_000_000:
            raise PermanentTaskError(f"WECOM_API_{code}")
        raise PermanentTaskError("WECOM_API_RESPONSE_STATUS_INVALID")

    def post(self, scope, permission, path, body):
        settings = settings_for(scope)
        corp = configured_secret(settings, "corp_id")
        secret = configured_secret(settings, f"{permission}_secret")
        key = (scope.connection_id, scope.connection_revision, permission)
        current = self.tokens.get(key)
        if current is None or current[0] <= monotonic():
            token = self.json("gettoken", {"corpid": corp, "corpsecret": secret})
            value, ttl = token.get("access_token"), token.get("expires_in")
            if not isinstance(value, str) or not TOKEN.fullmatch(value) or type(ttl) is not int or ttl < 1:
                raise PermanentTaskError("WECOM_TOKEN_INVALID")
            current = self.tokens[key] = (monotonic() + max(0, ttl - 60), value)
        return self.json(path, {"access_token": current[1]}, body)
