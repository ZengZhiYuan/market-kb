import base64
import hashlib
import json
import logging
import os
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode

from Crypto.Cipher import AES

from app.naming_extraction import failure


HOST = "www.workbuddy.cn"
LOGGER = logging.getLogger(__name__)
SCOPES = "user.localassistant.readable user.localassistant.invokable"
CALLBACK = "/oauth/workbuddy-local/callback"
MESSAGES = "/openapi/v2/localassistant/message"


@dataclass(frozen=True)
class LocalAssistant:
    client_id: str
    secret: str = field(repr=False)
    key: bytes = field(repr=False)
    callback: str

    @classmethod
    def configured(cls, origin, prefix):
        names = ("KB_WORKBUDDY_LOCAL_CLIENT_ID", "KB_WORKBUDDY_LOCAL_CLIENT_SECRET", "KB_WORKBUDDY_LOCAL_KEY")
        client, secret, key = (os.environ.get(name, "").strip() for name in names)
        if not any((client, secret, key)):
            return None
        if not all((client, secret, key, origin)) or not origin.startswith("https://"):
            raise ValueError("WorkBuddy 本地助理需要完整的应用配置和 HTTPS KB_PUBLIC_ORIGIN")
        decoded = base64.b64decode(key, validate=True)
        if len(decoded) != 32:
            raise ValueError("KB_WORKBUDDY_LOCAL_KEY 须为 Base64 编码的 32 字节密钥")
        return cls(client, secret, decoded, origin + prefix + CALLBACK)

    def authorize(self, state):
        return "https://" + HOST + "/openapi/v2/authorize?" + urlencode({
            "response_type": "code", "client_id": self.client_id, "redirect_uri": self.callback,
            "scope": SCOPES, "state": state, "prompt": "consent",
        })

    def connection(self):
        return HTTPSConnection(HOST, timeout=10)

    def request(self, method, path, trace, *, token=None, form=None, payload=None):
        headers = {"Accept": "application/json"}
        body = None
        if token:
            headers["Authorization"] = "Bearer " + token
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body = urlencode(form)
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode()
        conn = self.connection()
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                raise failure(502, "WORKBUDDY_REJECTED", trace, "WorkBuddy 拒绝请求，请检查应用权限及员工授权。",
                              upstream_status=response.status)
            raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError
            if form is not None:
                return data
            code = data.get("code")
            if type(code) is int and code != 0:
                LOGGER.warning("workbuddy_upstream_rejected trace_id=%s provider_code=%d method=%s path=%s",
                               trace, code, method, path.split("?")[0])
                raise failure(502, "WORKBUDDY_REJECTED", trace, "WorkBuddy 拒绝请求，请检查员工授权及本地助理状态。")
            if type(code) is not int or not isinstance(data.get("data"), dict):
                raise ValueError
            return data["data"]
        except (HTTPException, OSError):
            raise failure(502, "WORKBUDDY_CONNECTION_FAILED", trace, "连接 WorkBuddy 失败，请检查网络及本地助理状态。") from None
        except (ValueError, RecursionError):
            raise failure(502, "WORKBUDDY_RESPONSE_INVALID", trace, "WorkBuddy 响应格式异常。") from None
        finally:
            conn.close()

    def exchange(self, code, trace):
        data = self.request("POST", "/openapi/v2/token", trace, form={
            "grant_type": "authorization_code", "client_id": self.client_id, "client_secret": self.secret,
            "redirect_uri": self.callback, "code": code,
        })
        token, ttl = data.get("access_token"), data.get("expires_in")
        if (not isinstance(token, str) or not token or not token.isascii() or not token.isprintable()
                or type(ttl) is not int or ttl <= 0 or not isinstance(data.get("scope"), str)
                or not set(SCOPES.split()).issubset(data["scope"].split())):
            raise failure(502, "WORKBUDDY_GRANT_INVALID", trace, "WorkBuddy 未返回有效令牌或所需的两项权限。")
        return token, min(ttl, 86400)

    def seal(self, token, session):
        cipher = AES.new(self.key, AES.MODE_GCM)
        cipher.update(session.bytes)
        encrypted, tag = cipher.encrypt_and_digest(token.encode())
        return cipher.nonce + tag + encrypted

    def unseal(self, value, session, trace):
        try:
            cipher = AES.new(self.key, AES.MODE_GCM, nonce=value[:16])
            cipher.update(session.bytes)
            return cipher.decrypt_and_verify(value[32:], value[16:32]).decode()
        except ValueError:
            raise failure(409, "WORKBUDDY_GRANT_INVALID", trace, "授权凭据校验失败，请重新连接 WorkBuddy。") from None

    def require_online(self, token, trace):
        status = self.request("GET", "/openapi/v2/localassistant", trace, token=token)
        if type(status.get("online")) is not bool:
            raise failure(502, "WORKBUDDY_STATUS_INVALID", trace, "WorkBuddy 响应缺少本地助理在线状态。")
        if not status["online"]:
            raise failure(409, "WORKBUDDY_OFFLINE", trace, "请在电脑上登录 WorkBuddy，并确认本地助理在线。")

    def send(self, token, prompt, trace):
        data = self.request("POST", MESSAGES, trace, token=token, payload={"msg_type": "text", "content": prompt})
        if not isinstance(data.get("message_id"), str) or not data["message_id"]:
            raise failure(502, "WORKBUDDY_RECEIPT_MISSING", trace, "WorkBuddy 未返回消息编号，请在客户端核对发送情况。")
        return data["message_id"]

    def reply(self, token, message, job, trace):
        data = self.request("GET", MESSAGES + "?" + urlencode({"message_id": message}), trace, token=token)
        if not isinstance(data.get("messages"), list):
            raise failure(502, "WORKBUDDY_HISTORY_INVALID", trace, "WorkBuddy 消息列表格式异常。")
        for entry in data["messages"]:
            if not isinstance(entry, dict) or entry.get("role") != "assistant" or entry.get("msg_type") != "text":
                continue
            parts = entry.get("content")
            if not isinstance(parts, list) or not all(isinstance(p, str) for p in parts):
                continue
            content = "".join(parts).strip()
            if content.startswith("```json") and content.endswith("```"):
                content = content[7:-3].strip()
            try:
                answer = json.loads(content)
            except (ValueError, RecursionError):
                continue
            if isinstance(answer, dict) and answer.get("jobId") == str(job):
                return {k: v for k, v in answer.items() if k != "jobId"}
        return None


def state_digest(state):
    return hashlib.sha256(state.encode()).hexdigest()
