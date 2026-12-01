"""钉钉工作台内容服务：按同一份员工授权浏览、下载和准备所选归档原件。"""

from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from app.dingtalk.employee.chat import EmployeeChats
from app.dingtalk.employee.cli import DwsContentError, EmployeeCli
from app.dingtalk.employee.minutes import EmployeeMinutes
from app.dingtalk.payload import digest, file_metadata
from app.outbox import PermanentTaskError
from app.source_contract import Artifact, MeetingInfo, MessageInfo, TimedSegment


def selected_message(row):
    if row["state"] != "AVAILABLE":
        raise DwsContentError("DWS_MESSAGE_UNAVAILABLE", 409)
    if not row["sentAt"] or not isinstance(row["senderId"], str) or not row["senderId"]:
        raise DwsContentError("DWS_MESSAGE_IDENTITY_INCOMPLETE")
    sent = datetime.fromisoformat(row["sentAt"])
    modified = datetime.fromisoformat(row["updatedAt"]) if row["updatedAt"] else sent
    revision = digest([row["messageType"], row["text"], modified.isoformat()])
    locator = {"conversationId": row["conversationId"], "conversationKind": row["conversationKind"], "messageId": row["id"]}
    return Artifact(row["id"], revision, "CHAT_MESSAGE", row["conversationId"], sent,
                    "钉钉单聊消息" if row["conversationKind"] == "DIRECT" else "钉钉群消息", "AVAILABLE", locator,
                    modified_at=modified, body=row["text"],
                    message=MessageInfo(row["conversationId"], row["conversationKind"], row["id"], row["senderId"], sent))


class EmployeeContent(EmployeeChats):
    def __init__(self, grant):
        super().__init__(EmployeeCli(grant))

    def meetings(self):
        return EmployeeMinutes(self.call).meetings()

    def meeting_part(self, task_id, part):
        return EmployeeMinutes(self.call).meeting_part(task_id, part)

    @contextmanager
    def materialize(self, selection):
        """只从服务端回读的实体构造归档，原件在调用者完成校验和写入后清理。"""
        kind = selection["kind"]
        if kind in {"MEETING_MINUTES", "MEETING_TRANSCRIPT"}:
            part = "summary" if kind == "MEETING_MINUTES" else "transcript"
            task = selection["meetingId"]
            result = self.meeting_part(task, part)
            if result["state"] != "AVAILABLE":
                raise DwsContentError("DWS_MEETING_PART_UNAVAILABLE", 409)
            if not result["startedAt"]:
                raise DwsContentError("DWS_MEETING_START_UNAVAILABLE")
            start = datetime.fromisoformat(result["startedAt"])
            segments = tuple(TimedSegment(s["startMs"], s["endMs"], s["text"], s["speaker"]) for s in result["segments"]
                             if s["startMs"] is not None)
            title = result["title"] + (" · AI 纪要" if part == "summary" else " · 完整逐字稿")
            artifact = Artifact(f"{task}:{part}", digest([result["text"], result["segments"]]), kind, task, start, title,
                                "AVAILABLE", {"taskUuid": task}, body=result["text"], transcript=segments,
                                meeting=MeetingInfo(task, result["title"], start))
            yield [(artifact, None)]
            return
        if kind not in {"CHAT_MESSAGE", "CHAT_ATTACHMENT"}:
            raise DwsContentError("DWS_SELECTION_KIND_INVALID", 422)
        row = self.message(selection["conversationId"], selection["messageId"], conversation_kind=selection.get("conversationKind"))
        parent = selected_message(row)
        if kind == "CHAT_MESSAGE":
            yield [(parent, None)]
            return
        resource_id, resource_type = selection["resourceId"], selection["resourceType"]
        with TemporaryDirectory(prefix="kb-dws-selected-") as directory:
            path, name = self.download_verified(row, resource_id, Path(directory), resource_type)
            locator = {**parent.source_locator, "resourceType": resource_type, "resourceId": resource_id}
            try:
                metadata = file_metadata(path, locator, name)
            except PermanentTaskError as exc:
                raise DwsContentError(exc.code, 422) from exc
            key = digest([row["conversationId"], parent.key, resource_type, resource_id])
            child = Artifact(key, metadata.sha256, "CHAT_ATTACHMENT", row["conversationId"], parent.source_time,
                             name, "AVAILABLE", locator, file=metadata, attachment_of=parent.key)
            yield [(parent, None), (child, path)]
