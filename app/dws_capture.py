import hashlib
import json
import os
import re
import subprocess
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from app.outbox import PermanentTaskError, RetryableTaskError
from app.source_contract import Artifact, CapturePage, CaptureScope, FileInfo, MessageInfo
from app.upload_validation import FORMATS, content_type_for_filename, matches_format
from app.uploads import MAX_SIZE


MAX_JSON = 16 * 1024 * 1024
PROFILE_PART = re.compile(r"[A-Za-z0-9._-]{1,160}")
DOMESTIC_TIMEZONE = timezone(timedelta(hours=8))


def field(record: dict, name: str) -> str:
    value = record.get(name)
    if not isinstance(value, str) or not value or len(value) > 512 or not value.isprintable():
        raise PermanentTaskError("DINGTALK_RESPONSE_IDENTITY_INVALID")
    return value


def source_time(value) -> datetime:
    try:
        if type(value) is int or isinstance(value, str) and value.isdecimal():
            raw = int(value)
            if 1_000_000_000_000 <= raw < 10_000_000_000_000:
                return datetime.fromtimestamp(raw / 1000, timezone.utc)
            raise ValueError("Timestamp unit is not milliseconds")
        if not isinstance(value, str):
            raise ValueError("Timestamp missing")
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=DOMESTIC_TIMEZONE)
    except (ValueError, OverflowError, OSError):
        raise PermanentTaskError("DINGTALK_SOURCE_TIMESTAMP_INVALID") from None


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def read_json(data: bytes):
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        raise PermanentTaskError("DINGTALK_CLI_RESPONSE_INVALID") from None
    if not isinstance(value, dict):
        raise PermanentTaskError("DINGTALK_CLI_RESPONSE_INVALID")
    return value


def file_path(root: Path, relative: str) -> Path:
    local = Path(relative)
    candidate = (root / local).resolve()
    if local.is_absolute() or local.anchor or ".." in local.parts or not candidate.is_relative_to(root.resolve()) or not candidate.is_file():
        raise PermanentTaskError("DINGTALK_EXPORT_PATH_INVALID")
    return candidate


def file_metadata(path: Path, locator: dict, filename: str) -> FileInfo:
    size = path.stat().st_size
    if not 0 < size <= MAX_SIZE:
        raise PermanentTaskError("DINGTALK_EXPORT_SIZE_INVALID")
    guessed = content_type_for_filename(filename)
    with path.open("rb") as stream:
        if guessed not in FORMATS:
            candidates = ("application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp", "audio/mpeg", "audio/wav", "video/mp4", "video/webm")
            for kind in candidates:
                stream.seek(0)
                if matches_format(stream, kind, size):
                    guessed = kind
                    break
        stream.seek(0)
        if guessed is None or not matches_format(stream, guessed, size):
            raise PermanentTaskError("DINGTALK_EXPORT_FORMAT_UNVERIFIED")
        stream.seek(0)
        sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    return FileInfo(size, sha256, guessed, locator)


def read_file_chunks(path: Path):
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            yield chunk


class DwsRunner:
    def __init__(self, executable: Path):
        self.executable = executable

    def run(self, scope: CaptureScope, arguments: list[str], workspace: Path | None = None) -> dict:
        if not self.executable.is_absolute() or not self.executable.is_file():
            raise PermanentTaskError("DINGTALK_CLI_PATH_INVALID")
        prefix, _, ref = scope.credential_ref.partition(":")
        identity = os.environ.get(ref, "") if prefix == "env" else ""
        corp, separator, user = identity.partition(":")
        if not separator or corp != scope.tenant or not PROFILE_PART.fullmatch(corp) or not PROFILE_PART.fullmatch(user):
            raise PermanentTaskError("DINGTALK_CAPTURE_PROFILE_NOT_CONFIGURED")
        keys = ("PATH", "SystemRoot", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "DWS_CONFIG_DIR")
        environment = {key: os.environ[key] for key in keys if key in os.environ}
        environment["DWS_NO_SKILLS"] = "1"
        if workspace is None:
            with TemporaryDirectory(prefix="kb-dws-") as temporary:
                return self.execute(identity, arguments, Path(temporary), environment)
        return self.execute(identity, arguments, workspace, environment)

    def execute(self, profile: str, arguments: list[str], workspace: Path, environment: dict) -> dict:
        with TemporaryFile() as output, TemporaryFile() as errors:
            try:
                call = subprocess.run([str(self.executable), "--profile", profile, *arguments, "--format", "json"],
                                      input=b"", stdout=output, stderr=errors, cwd=workspace, env=environment,
                                      check=False, timeout=240)
            except subprocess.TimeoutExpired:
                raise RetryableTaskError("DINGTALK_CLI_TIMEOUT") from None
            except OSError:
                raise PermanentTaskError("DINGTALK_CLI_NOT_EXECUTABLE") from None
            if call.returncode:
                errors.seek(0)
                raw = errors.read(200_000)
                try:
                    error = read_json(raw).get("error")
                except PermanentTaskError:
                    raise PermanentTaskError("DINGTALK_CLI_UNCLASSIFIED_FAILURE") from None
                if isinstance(error, dict) and error.get("retryable") is True:
                    raise RetryableTaskError("DINGTALK_CLI_RETRYABLE")
                if isinstance(error, dict) and error.get("category") in {"auth", "permission", "authorization"}:
                    raise PermanentTaskError("DINGTALK_CLI_SCOPE_UNAUTHORIZED")
                raise PermanentTaskError("DINGTALK_CLI_REJECTED")
            output.seek(0)
            raw = output.read(MAX_JSON + 1)
            if len(raw) > MAX_JSON:
                raise PermanentTaskError("DINGTALK_CLI_RESPONSE_TOO_LARGE")
            return read_json(raw)


def checkpoint_for(scope: CaptureScope, start: datetime, end: datetime, checkpoint: dict | None) -> tuple[int, str | None]:
    if not checkpoint or checkpoint.get("complete") is True:
        return 0, None
    if checkpoint.get("start") != start.isoformat() or checkpoint.get("end") != end.isoformat():
        raise PermanentTaskError("DINGTALK_CURSOR_WINDOW_MISMATCH")
    index, token = checkpoint.get("scopeIndex"), checkpoint.get("token")
    if type(index) is not int or not 0 <= index < len(scope.selector.ids) or token is not None and not isinstance(token, str):
        raise PermanentTaskError("DINGTALK_CURSOR_INVALID")
    return index, token


def after_scope(scope: CaptureScope, start: datetime, end: datetime, index: int, next_token: str | None) -> tuple[dict, bool]:
    if not next_token:
        index += 1
    more = index < len(scope.selector.ids)
    if more:
        return {"start": start.isoformat(), "end": end.isoformat(), "scopeIndex": index, "token": next_token}, True
    return {"complete": True, "through": end.isoformat()}, False


class DwsChat:
    def __init__(self, runner: DwsRunner):
        self.runner = runner

    def discover(self, scope: CaptureScope, start: datetime, end: datetime, checkpoint: dict | None) -> CapturePage:
        index, token = checkpoint_for(scope, start, end, checkpoint)
        conversation = scope.selector.ids[index]
        if not conversation.startswith("cid") or len(conversation) <= 3:
            raise PermanentTaskError("DINGTALK_STABLE_CONVERSATION_ID_REQUIRED")
        args = ["chat", "+chat-messages", "--group", conversation, "--start", start.isoformat(), "--end", end.isoformat(),
                "--limit", "30", "--no-reactions"]
        if token:
            args += ["--page-token", token]
        response = self.runner.run(scope, args)
        rows, more = response.get("messages"), response.get("hasMore")
        if not isinstance(rows, list) or type(more) is not bool or response.get("failures") or response.get("partial") is True:
            raise PermanentTaskError("DINGTALK_CHAT_PAGE_INCOMPLETE")
        next_token = field(response, "nextPageToken") if more else None
        if not more and response.get("complete") is not True:
            raise PermanentTaskError("DINGTALK_CHAT_PAGE_INCOMPLETE")
        next_cursor, pending = after_scope(scope, start, end, index, next_token)
        artifacts = tuple(entry for row in rows for entry in self.project(row, conversation, from_list=True))
        return CapturePage(artifacts, next_cursor, pending)

    def project(self, row: dict, conversation: str, *, from_list=False) -> tuple[Artifact, ...]:
        if not isinstance(row, dict) or row.get("conversationId", conversation if from_list else None) != conversation:
            raise PermanentTaskError("DINGTALK_CONVERSATION_BOUNDARY_MISMATCH")
        key = field(row, "messageId")
        sent = source_time(row.get("createTime"))
        modified = source_time(row["updateTime"]) if row.get("updateTime") is not None else sent
        kind, body, refs = row.get("messageType"), row.get("text"), row.get("resourceRefs", [])
        if not isinstance(refs, list):
            raise PermanentTaskError("DINGTALK_RESOURCE_REFS_INVALID")
        state, code = "AVAILABLE", None
        if kind in {"recall", "recalled"}:
            state = "RECALLED"
        elif row.get("cryptoLayer") and row.get("contentDecrypted") is False:
            state, code = "BLOCKED", "DINGTALK_MESSAGE_ENCRYPTED"
        elif not isinstance(body, str) and not refs:
            state, code = "BLOCKED", "DINGTALK_MESSAGE_BODY_UNAVAILABLE"
        message_revision = digest([kind, body, modified.isoformat()])
        locator = {"conversationId": conversation, "messageId": key}
        metadata = MessageInfo(conversation, "GROUP", key, field(row, "senderId"), sent) if state == "AVAILABLE" else None
        records = [Artifact(key, message_revision, "CHAT_MESSAGE", conversation, sent, "钉钉群消息", state, locator,
                            modified_at=modified, body=body if isinstance(body, str) else "" if refs else None, reason=code, message=metadata)]
        if state != "AVAILABLE":
            return tuple(records)
        for ref in refs:
            resource, resource_type = field(ref, "resourceId"), field(ref, "type")
            identity = digest([conversation, key, resource_type, resource])
            ref_locator = {**locator, "resourceId": resource, "resourceType": resource_type}
            path_meta = ref.get("download", {}).get("arguments", {})
            if path_meta.get("message-id", key) != key or path_meta.get("open-conversation-id", conversation) != conversation:
                continue
            name = ref.get("name")
            records.append(Artifact(identity, digest([resource_type, resource]), "CHAT_ATTACHMENT", conversation, sent,
                                    name if isinstance(name, str) and name.isprintable() and len(name) <= 255 else "钉钉群附件",
                                    "AVAILABLE", ref_locator, modified_at=modified, attachment_of=key))
        return tuple({record.key: record for record in records}.values())

    def refresh(self, scope: CaptureScope, key: str, revision: str, kind, locator: dict) -> Artifact:
        message = field(locator, "messageId")
        conversation = field(locator, "conversationId")
        if conversation not in scope.selector.ids:
            raise PermanentTaskError("DINGTALK_CONVERSATION_BOUNDARY_MISMATCH")
        data = self.runner.run(scope, ["chat", "+messages-mget", "--msg-ids", message, "--no-reactions", "--no-threads"])
        messages = data.get("messages")
        if data.get("messagesComplete") is not True or not isinstance(messages, list) or len(messages) != 1 or data.get("failures"):
            raise PermanentTaskError("DINGTALK_MESSAGE_NO_LONGER_AVAILABLE")
        entries = self.project(messages[0], conversation)
        refreshed = next((entry for entry in entries if (entry.key, entry.kind) == (key, kind)), None)
        if refreshed is None:
            raise PermanentTaskError("DINGTALK_RESOURCE_NO_LONGER_AVAILABLE")
        if refreshed.kind == "CHAT_ATTACHMENT" and refreshed.state == "AVAILABLE":
            with TemporaryDirectory(prefix="kb-dws-media-") as temporary:
                path = self.download_attachment(scope, refreshed, Path(temporary))
                refreshed = replace(refreshed, file=file_metadata(path, refreshed.source_locator, refreshed.title))
        return refreshed

    def download_attachment(self, scope: CaptureScope, artifact: Artifact, workspace: Path) -> Path:
        locator = artifact.source_locator
        resource = field(locator, "resourceId")
        kind = field(locator, "resourceType").lower()
        if kind == "mediaid":
            args = ["chat", "message", "download-media", "--type", "mediaId", "--resource-id", resource,
                    "--message-id", field(locator, "messageId"), "--open-conversation-id", field(locator, "conversationId"), "--output", "payload"]
        elif kind == "fileid":
            args = ["drive", "+download", "--node", resource, "--output", "payload"]
        else:
            raise PermanentTaskError("DINGTALK_RESOURCE_TYPE_UNSUPPORTED")
        self.runner.run(scope, args, workspace)
        return file_path(workspace, "payload")

    @contextmanager
    def read_file(self, scope: CaptureScope, artifact: Artifact):
        with TemporaryDirectory(prefix="kb-dws-media-") as temporary:
            path = self.download_attachment(scope, artifact, Path(temporary))
            yield read_file_chunks(path)
