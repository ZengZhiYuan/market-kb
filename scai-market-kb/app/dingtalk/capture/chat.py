from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from app.dingtalk.capture.runtime import DwsRunner, after_scope, checkpoint_for
from app.dingtalk.payload import digest, field, file_metadata, file_path, read_file_chunks, source_time
from app.outbox import PermanentTaskError
from app.source_contract import Artifact, CapturePage, CaptureScope, MessageInfo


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
