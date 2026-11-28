import hashlib
import json
import math
import os
import re
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from email.message import Message
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, build_opener

from app.dingtalk import NoRedirect
from app.outbox import PermanentTaskError, RetryableTaskError
from app.remote_media import verified_file_info
from app.source_contract import Artifact, CapturePage, CaptureScope, FileInfo, MessageInfo
from app.upload_validation import FORMATS, content_type_for_filename


FEISHU = "https://open.feishu.cn"
MAX_JSON = 16 * 1024 * 1024
REMOTE_KEY = re.compile(r"[A-Za-z0-9_-]{1,256}")


class FeishuNotReady(RetryableTaskError):
    pass


class FeishuDeleted(PermanentTaskError):
    pass


def stable_key(value, *, prefix: str | None = None) -> str:
    if not isinstance(value, str) or not REMOTE_KEY.fullmatch(value) or (prefix is not None and not value.startswith(prefix)):
        raise PermanentTaskError("FEISHU_RESPONSE_IDENTITY_INVALID")
    return value


def checked_timestamp(value, *, unit: str) -> datetime:
    if type(value) not in {int, str} or not str(value).isdigit() or len(str(value)) != {"seconds": 10, "milliseconds": 13}[unit]:
        raise PermanentTaskError("FEISHU_TIMESTAMP_INVALID")
    return datetime.fromtimestamp(int(value) / (1000 if unit == "milliseconds" else 1), timezone.utc)


def fingerprint(value) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def decode_object(content: bytes | str) -> dict:
    try:
        data = json.loads(content)
    except (ValueError, RecursionError):
        raise PermanentTaskError("FEISHU_RESPONSE_INVALID") from None
    if not isinstance(data, dict):
        raise PermanentTaskError("FEISHU_RESPONSE_INVALID")
    return data


def paged(scope: CaptureScope, start: datetime, end: datetime, checkpoint: dict | None) -> tuple[int, str | None]:
    if not checkpoint or checkpoint.get("complete") is True:
        return 0, None
    index, token = checkpoint.get("scopeIndex"), checkpoint.get("token")
    if (checkpoint.get("start") != start.isoformat() or checkpoint.get("end") != end.isoformat()
            or type(index) is not int or not 0 <= index < len(scope.selector.ids)
            or token is not None and (not isinstance(token, str) or not token or len(token) > 4096)):
        raise PermanentTaskError("FEISHU_CURSOR_INVALID")
    return index, token


def page_end(scope, start, end, index, after, artifacts):
    if after is None:
        index += 1
    if index >= len(scope.selector.ids):
        return CapturePage(tuple(artifacts), {"complete": True, "through": end.isoformat()})
    return CapturePage(tuple(artifacts), {"scopeIndex": index, "token": after, "start": start.isoformat(), "end": end.isoformat()}, True)


def next_page(data: dict) -> str | None:
    more, token = data.get("has_more"), data.get("page_token")
    if type(more) is not bool or (more and (not isinstance(token, str) or not token or len(token) > 4096)):
        raise PermanentTaskError("FEISHU_PAGINATION_INVALID")
    return token if more else None


class FeishuAPI:
    def __init__(self, open_request=None):
        self.open_request = open_request or build_opener(NoRedirect()).open
        self.tokens = {}

    def credential(self, scope: CaptureScope) -> tuple[str, str]:
        prefix, _, name = scope.credential_ref.partition(":")
        if prefix != "env" or not os.environ.get(name):
            raise PermanentTaskError("FEISHU_CREDENTIAL_NOT_CONFIGURED")
        config = decode_object(os.environ[name])
        if config.get("tenant_key") != scope.tenant or not isinstance(config.get("app_secret"), str) or not config["app_secret"].strip():
            raise PermanentTaskError("FEISHU_TENANT_CONFIGURATION_INVALID")
        return stable_key(config.get("app_id"), prefix="cli_"), config["app_secret"]

    @contextmanager
    def request(self, path: str, *, token: str | None = None, query: dict | None = None, body: dict | None = None):
        url = FEISHU + path + ("?" + urlencode(query) if query else "")
        headers = {"Accept-Encoding": "identity"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode() if body is not None else None
        request = Request(url, data=data, headers=headers)
        try:
            with self.open_request(request, timeout=20) as response:
                yield response
        except HTTPError as error:
            with error:
                if path.startswith("/open-apis/minutes/v1/minutes/") and error.code in {400, 404}:
                    raw = error.read(4097)
                    if len(raw) <= 4096 and raw.startswith(b"{"):
                        self.checked_envelope(decode_object(raw))
            if error.code == 429 or 500 <= error.code < 600:
                raise RetryableTaskError(f"FEISHU_HTTP_{error.code}") from None
            raise PermanentTaskError(f"FEISHU_HTTP_{error.code}") from None
        except (URLError, TimeoutError, ConnectionError):
            raise RetryableTaskError("FEISHU_NETWORK_ERROR") from None

    @staticmethod
    def envelope(response):
        raw = response.read(MAX_JSON + 1)
        if len(raw) > MAX_JSON:
            raise PermanentTaskError("FEISHU_RESPONSE_TOO_LARGE")
        return FeishuAPI.checked_envelope(decode_object(raw))

    @staticmethod
    def checked_envelope(data):
        code = data.get("code")
        if type(code) is int and code == 0:
            return data
        if code == 99991400:
            raise RetryableTaskError("FEISHU_RATE_LIMITED")
        if code == 2091003:
            raise FeishuNotReady("FEISHU_MINUTES_NOT_READY")
        if code == 2091004:
            raise FeishuDeleted("FEISHU_MINUTES_DELETED")
        if type(code) is int and 0 < code < 1_000_000_000:
            raise PermanentTaskError(f"FEISHU_API_{code}")
        raise PermanentTaskError("FEISHU_RESPONSE_STATUS_UNVERIFIED")

    def token(self, scope: CaptureScope) -> str:
        app, secret = self.credential(scope)
        key = scope.tenant, app
        current = self.tokens.get(key)
        if current is not None and current[0] > monotonic():
            return current[1]
        with self.request("/open-apis/auth/v3/tenant_access_token/internal", body={"app_id": app, "app_secret": secret}) as response:
            data = self.envelope(response)
        token, ttl = data.get("tenant_access_token"), data.get("expire")
        if not isinstance(token, str) or not REMOTE_KEY.fullmatch(token) or type(ttl) is not int or ttl < 1:
            raise PermanentTaskError("FEISHU_TOKEN_INVALID")
        self.tokens[key] = monotonic() + max(0, ttl - 60), token
        return token

    def json(self, scope: CaptureScope, path: str, *, query: dict | None = None, body: dict | None = None):
        with self.request(path, token=self.token(scope), query=query, body=body) as response:
            result = self.envelope(response).get("data")
        if not isinstance(result, dict):
            raise PermanentTaskError("FEISHU_RESPONSE_DATA_MISSING")
        return result

    @contextmanager
    def binary(self, scope, path, *, query=None):
        with self.request(path, token=self.token(scope), query=query) as response:
            yield response


def remote_mime(header: str, filename: str) -> str:
    provided = header.partition(";")[0].strip().lower()
    mime = provided if provided in FORMATS else content_type_for_filename(filename)
    if mime not in FORMATS:
        raise PermanentTaskError("FEISHU_DOWNLOAD_FORMAT_UNVERIFIED")
    return mime


def download_metadata(response, filename: str, locator: dict) -> FileInfo:
    header = response.headers.get("Content-Type", "")
    disposition = response.headers.get("Content-Disposition", "")
    if header.split(";")[0].strip().lower() == "application/json" and not disposition:
        FeishuAPI.envelope(response)
        raise PermanentTaskError("FEISHU_DOWNLOAD_NO_BYTES")
    if disposition and not content_type_for_filename(filename):
        metadata = Message()
        metadata["Content-Disposition"] = disposition
        filename = metadata.get_filename(filename)
    mime = remote_mime(header, filename)
    return verified_file_info(response, mime, locator, "FEISHU")


def file_refs(content: dict) -> list[tuple[str, str, str]]:
    pending = [content]
    refs = {}
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            for name, kind in (("file_key", "file"), ("image_key", "image")):
                if value.get(name):
                    identity = stable_key(value[name])
                    title = value.get("file_name")
                    refs[kind, identity] = title if isinstance(title, str) and title.isprintable() and 0 < len(title) <= 255 else "飞书消息附件"
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return [(kind, key, name) for (kind, key), name in refs.items()]


class FeishuChat:
    def __init__(self, api: FeishuAPI):
        self.api = api

    def discover(self, scope: CaptureScope, start: datetime, end: datetime, checkpoint: dict | None) -> CapturePage:
        index, token = paged(scope, start, end, checkpoint)
        chat = stable_key(scope.selector.ids[index], prefix="oc_")
        query = {"container_id_type": "chat", "container_id": chat, "start_time": math.floor(start.timestamp()),
                 "end_time": math.ceil(end.timestamp()), "sort_type": "ByCreateTimeAsc", "page_size": 30}
        if token:
            query["page_token"] = token
        result = self.api.json(scope, "/open-apis/im/v1/messages", query=query)
        messages = result.get("items", [])
        if not isinstance(messages, list):
            raise PermanentTaskError("FEISHU_MESSAGE_PAGE_INVALID")
        entries = [entry for row in messages for entry in self.project(row, chat) if start <= entry.source_time <= end]
        after = next_page(result)
        if after is not None and after == token:
            raise PermanentTaskError("FEISHU_CURSOR_REPEATED")
        return page_end(scope, start, end, index, after, entries)

    def project(self, row: dict, chat: str) -> tuple[Artifact, ...]:
        if not isinstance(row, dict) or row.get("chat_id") != chat or type(row.get("deleted")) is not bool:
            raise PermanentTaskError("FEISHU_MESSAGE_SCOPE_MISMATCH")
        key = stable_key(row.get("message_id"), prefix="om_")
        timestamp = checked_timestamp(row.get("create_time"), unit="milliseconds")
        updated = checked_timestamp(row.get("update_time", row.get("create_time")), unit="milliseconds")
        locator = {"chatId": chat, "messageId": key}
        if row["deleted"]:
            return (Artifact(key, fingerprint([key, updated.isoformat(), "deleted"]), "CHAT_MESSAGE", chat, timestamp, "飞书消息", "RECALLED", locator,
                             modified_at=updated),)
        sender, body = row.get("sender"), row.get("body")
        if not isinstance(sender, dict) or not isinstance(body, dict) or not isinstance(body.get("content"), str):
            raise PermanentTaskError("FEISHU_MESSAGE_SHAPE_UNVERIFIED")
        raw = body["content"]
        parsed = decode_object(raw)
        text = parsed.get("text") if row.get("msg_type") == "text" else raw
        if not isinstance(text, str):
            raise PermanentTaskError("FEISHU_MESSAGE_BODY_UNVERIFIED")
        sender_key = stable_key(sender.get("id"))
        metadata = MessageInfo(chat, "GROUP", key, sender_key, timestamp)
        message = Artifact(key, fingerprint([updated.isoformat(), parsed]), "CHAT_MESSAGE", chat, timestamp, "飞书消息", "AVAILABLE", locator,
                           modified_at=updated, body=text, message=metadata)
        attachments = [Artifact(fingerprint([key, kind, ref]), fingerprint([kind, ref]), "CHAT_ATTACHMENT", chat, timestamp, name,
                                "AVAILABLE", {**locator, "fileKey": ref, "type": kind}, modified_at=updated, attachment_of=key)
                       for kind, ref, name in file_refs(parsed)]
        return message, *attachments

    def refresh(self, scope, key, revision, kind, locator):
        msg = stable_key(locator.get("messageId"), prefix="om_")
        chat = stable_key(locator.get("chatId"), prefix="oc_")
        if chat not in scope.selector.ids:
            raise PermanentTaskError("FEISHU_MESSAGE_SCOPE_MISMATCH")
        data = self.api.json(scope, f"/open-apis/im/v1/messages/{quote(msg, safe='')}")
        items = data.get("items")
        if not isinstance(items, list) or len(items) != 1:
            raise PermanentTaskError("FEISHU_MESSAGE_NOT_AVAILABLE")
        entries = self.project(items[0], chat)
        if entries[0].key != msg:
            raise PermanentTaskError("FEISHU_MESSAGE_SCOPE_MISMATCH")
        if entries[0].state == "RECALLED":
            return replace(entries[0], key=key, revision=revision, kind=kind, source_locator=locator)
        entry = next((entry for entry in entries if (entry.key, entry.kind) == (key, kind)), None)
        if entry is None:
            raise PermanentTaskError("FEISHU_RESOURCE_NOT_AVAILABLE")
        if kind == "CHAT_ATTACHMENT":
            with self.download(scope, entry) as file:
                entry = replace(entry, file=download_metadata(file, entry.title, entry.source_locator))
        return entry

    def download(self, scope, entry):
        locator = entry.source_locator
        chat = stable_key(locator.get("chatId"), prefix="oc_")
        key = stable_key(locator.get("messageId"), prefix="om_")
        resource = stable_key(locator.get("fileKey"))
        if chat not in scope.selector.ids or locator.get("type") not in {"file", "image"}:
            raise PermanentTaskError("FEISHU_RESOURCE_SCOPE_MISMATCH")
        return self.api.binary(scope, f"/open-apis/im/v1/messages/{key}/resources/{resource}", query={"type": locator["type"]})

    @contextmanager
    def read_file(self, scope, artifact):
        with self.download(scope, artifact) as response:
            yield iter(lambda: response.read(1024 * 1024), b"")
