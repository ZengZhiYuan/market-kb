"""从已授权员工的会话目录解析群聊、单聊及其消息资源。"""

from datetime import datetime
from pathlib import Path

from app.dingtalk.employee.cli import DwsContentError, identifier, objects, page_cursor, source_date
from app.dingtalk.employee.download_names import download_filename
from app.dingtalk.employee.shared_files import download_shared_file, verified_download_path


def conversation_row(row):
    identity = identifier(row.get("openConversationId") or row.get("conversationId"))
    single = next((row[key] for key in ("singleChat", "single_chat", "isSingleChat") if key in row), None)
    if isinstance(single, str):
        single = single.lower()
    kind = str(row.get("conversationType") or row.get("type") or row.get("chatMode") or "").lower()
    if single in (True, 1, "true", "1") or kind in {"direct", "single", "singlechat", "single_chat", "p2p"}:
        kind = "DIRECT"
    elif single in (False, 0, "false", "0") or kind in {"group", "groupchat", "group_chat"}:
        kind = "GROUP"
    else:
        raise DwsContentError("DWS_CONVERSATION_KIND_UNKNOWN")
    detail = {"id": identity, "title": row.get("title") or row.get("name") or row.get("conversationName") or identity,
              "kind": kind}
    # 原子会话目录保留对方的精确身份。群聊使用公开的 --group 参数；单聊若只给显示名则通过唯一名称解析并核对会话 ID。
    target = ("--group", identity)
    if kind == "DIRECT":
        target = ("--user-query", detail["title"]) if detail["title"] != identity else None
        for key, flag in (("peerOpenDingTalkId", "--open-dingtalk-id"), ("targetOpenDingTalkId", "--open-dingtalk-id"),
                          ("peerUserId", "--user"), ("targetUserId", "--user"), ("openDingTalkId", "--open-dingtalk-id"),
                          ("userId", "--user")):
            if row.get(key):
                target = (flag, identifier(row[key]))
                break
    return detail, target


def message_row(raw, conversation, *, in_list):
    mid = identifier(raw.get("messageId"))
    cid = raw.get("conversationId")
    if cid != conversation["id"] and (not in_list or cid is not None):
        raise DwsContentError("DWS_MESSAGE_CONVERSATION_MISMATCH", 403)
    refs = objects(raw.get("resourceRefs", []))
    body = raw.get("text")
    state = "AVAILABLE"
    if raw.get("messageType") in {"recall", "recalled"}:
        state = "RECALLED"
    elif (raw.get("cryptoLayer") and raw.get("contentDecrypted") is False) or (not isinstance(body, str) and not refs):
        state = "BLOCKED"
    attachments = []
    for ref in refs if state == "AVAILABLE" else ():
        identity, kind = identifier(ref.get("resourceId")), identifier(ref.get("type"))
        if kind not in {"mediaId", "fileId"}:
            raise DwsContentError("DWS_RESOURCE_TYPE_UNSUPPORTED")
        args = ref.get("download", {}).get("arguments", {})
        if args.get("message-id", mid) != mid or args.get("open-conversation-id", conversation["id"]) != conversation["id"]:
            # 上游可把被引用消息的媒体折叠到外层消息，原件只能在其所属消息下取得。
            continue
        name = ref.get("fileName") or ref.get("name")
        attachments.append({"id": identity, "type": kind, "name": name if isinstance(name, str) and name.isprintable() else "钉钉附件"})
    return {"id": mid, "conversationId": conversation["id"], "conversationKind": conversation["kind"],
            "senderId": raw.get("senderId"), "senderName": raw.get("sender"), "sentAt": source_date(raw.get("createTime")),
            "text": body if isinstance(body, str) and state == "AVAILABLE" else "", "state": state,
            "attachments": attachments, "messageType": raw.get("messageType"), "updatedAt": source_date(raw.get("updateTime"))}


class EmployeeChats:
    def __init__(self, call):
        self.call = call

    def _conversation_page(self, cursor):
        args = ["chat", "list-all-conversations"]
        if cursor is not None:
            args += ["--cursor", str(cursor)]
        raw = self.call(args)
        data = raw.get("result", raw)
        if isinstance(data, dict):
            data = data.get("result", data)
        if isinstance(data, list) and len(data) >= 3:
            entries, next_id, more = data[:3]
        elif isinstance(data, dict):
            entries = next((data[key] for key in ("conversationList", "conversations", "list") if key in data), None)
            more, next_id = data.get("hasMore"), data.get("nextCursor")
        else:
            raise DwsContentError("DWS_CONVERSATION_PAGE_INVALID")
        if type(more) is not bool:
            raise DwsContentError("DWS_CONVERSATION_PAGE_INCOMPLETE")
        return [conversation_row(row) for row in objects(entries)], page_cursor(next_id, {str(cursor)}) if more else None

    def conversations(self, cursor=None):
        rows, following = self._conversation_page(cursor)
        return {"items": [detail for detail, _ in rows], "nextCursor": following, "complete": following is None}

    def _resolve(self, cid, expected_kind):
        # 浏览器传入的会话或类型不能证明访问权；用当前 profile 的目录逐页证实，涵盖排队任务执行期间的变化。
        cursor, seen = None, set()
        while True:
            rows, following = self._conversation_page(cursor)
            for detail, target in rows:
                if detail["id"] == cid:
                    if expected_kind is not None and detail["kind"] != expected_kind:
                        raise DwsContentError("DWS_CONVERSATION_KIND_MISMATCH", 403)
                    return detail, target
            if following is None:
                raise DwsContentError("DWS_CONVERSATION_NOT_VISIBLE", 404)
            cursor = page_cursor(following, seen)

    def messages(self, conversation_id, start=None, end=None, cursor=None, *, conversation_kind=None):
        detail, target = self._resolve(conversation_id, conversation_kind)
        if target is None:
            raise DwsContentError("DWS_DIRECT_PEER_UNVERIFIED", 422)
        args = ["chat", "+chat-messages", target[0], target[1], "--no-reactions"]
        for option, value in (("--start", start), ("--end", end), ("--page-token", cursor)):
            if value is not None:
                args += [option, value.isoformat() if isinstance(value, datetime) else str(value)]
        page = self.call(args)
        if type(page.get("complete")) is not bool or type(page.get("hasMore")) is not bool:
            raise DwsContentError("DWS_MESSAGE_PAGE_INVALID")
        page_cid = page.get("conversationId") or page.get("openConversationId")
        from_verified_target = target[0] != "--user-query" or page_cid == detail["id"]
        rows = [message_row(row, detail, in_list=from_verified_target) for row in objects(page.get("messages"))]
        if not rows and not from_verified_target and start is None and end is None and cursor is None:
            raise DwsContentError("DWS_DIRECT_PEER_UNVERIFIED", 422)
        following = page_cursor(page.get("nextPageToken"), {str(cursor)}) if page["hasMore"] else None
        return {"items": rows, "nextCursor": following, "complete": page["complete"] and not page.get("partial") and not page.get("failures")}

    def message(self, conversation_id, message_id, *, conversation_kind=None):
        detail, _ = self._resolve(conversation_id, conversation_kind)
        data = self.call(["chat", "+messages-mget", "--msg-ids", message_id, "--no-reactions", "--no-threads"])
        rows = objects(data.get("messages"))
        if data.get("messagesComplete") is not True or len(rows) != 1 or rows[0].get("messageId") != message_id:
            raise DwsContentError("DWS_MESSAGE_NOT_VISIBLE", 404)
        return message_row(rows[0], detail, in_list=False)

    def download_verified(self, message, resource_id, workspace: Path, resource_type=None):
        refs = [ref for ref in message["attachments"] if ref["id"] == resource_id and (resource_type is None or ref["type"] == resource_type)]
        if len(refs) != 1:
            raise DwsContentError("DWS_MESSAGE_RESOURCE_NOT_VISIBLE", 404)
        ref = refs[0]
        ack = self.call(["chat", "+messages-resource-download", "--type", ref["type"], "--resource-id", ref["id"],
                         "--message-id", message["id"], "--open-conversation-id", message["conversationId"],
                         "--output", "."], workspace)
        # 输出到独立目录时 DWS 才会采用下载服务返回的原始文件名。回执需同时匹配消息、资源和实际字节数。
        if ack.get("resourceId") != resource_id or ack.get("messageId") != message["id"] or ack.get("resourceType") != ref["type"]:
            raise DwsContentError("DWS_DOWNLOAD_INCOMPLETE")
        path = verified_download_path(workspace, ack.get("localPath"), ack.get("sizeBytes"))
        name = Path(ref["name"].replace("\\", "/")).name
        voice = ref["type"] == "mediaId" and (
            str(message.get("messageType")).lower() in {"audio", "voice"}
            or f"[语音消息](mediaId={resource_id})" in message.get("text", "")
        )
        if name not in {"", ".", "..", "钉钉附件", resource_id}:
            if voice and not Path(name).suffix:
                return path, download_filename(name, path)
            return path, name
        # 无名媒体的 URL 末段可能只有资源标识；这时沿用按文件内容补全扩展名的交付方式。
        if voice and path.suffix.lower() in {"", ".bin", ".dat", ".tmp"}:
            displayed = "钉钉附件" if path.stem in {"download", resource_id} else path.name
            return path, download_filename(displayed, path)
        if path.name not in {"download", resource_id} and (ref["type"] == "fileId" or path.suffix):
            return path, path.name
        return path, download_filename("钉钉附件", path)

    def download(self, conversation_id, message_id, resource_id, workspace: Path, *, resource_type=None, conversation_kind=None):
        message = self.message(conversation_id, message_id, conversation_kind=conversation_kind)
        if resource_type == "documentNode":
            return download_shared_file(self.call, message, resource_id, workspace)
        return self.download_verified(message, resource_id, workspace, resource_type)
