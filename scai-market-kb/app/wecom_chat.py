import hashlib
import json
import re
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryFile

from app.outbox import PermanentTaskError
from app.source_contract import Artifact, CapturePage, FileInfo, MessageInfo
from app.upload_validation import content_type_for_filename, matches_format
from app.uploads import MAX_SIZE
from app.wecom_sdk import json_object, settings_for


PAGE_SIZE = 150
UINT64 = 2**64 - 1
PARTICIPANT = re.compile(r"[A-Za-z0-9_.@-]{1,128}")
MSG_ID = re.compile(r"[A-Za-z0-9_+./=-]{1,256}")
SDK_FILE = re.compile(r"[A-Za-z0-9_+./=-]{1,4096}")
MEDIA = {
    "image": ("image/png", "image/jpeg", "image/gif", "image/webp"),
    "emotion": ("image/png", "image/gif"),
    "video": ("video/mp4",), "voice": ("audio/amr", "audio/wav", "audio/mpeg"),
    "file": (), "voip_doc_share": (),
}


def external_key(value, pattern=PARTICIPANT):
    if not isinstance(value, str) or not pattern.fullmatch(value) or value in {".", ".."}:
        raise PermanentTaskError("WECOM_MESSAGE_ID_INVALID")
    return value


def sequence(value):
    if type(value) is not int or not 0 <= value <= UINT64:
        raise PermanentTaskError("WECOM_SEQUENCE_INVALID")
    return value


def source_time(value, *, millis=True):
    if type(value) not in {int, str} or not re.fullmatch(r"[0-9]{13}" if millis else r"[0-9]{10}", str(value)):
        raise PermanentTaskError("WECOM_TIMESTAMP_INVALID")
    return datetime.fromtimestamp(int(value) / (1000 if millis else 1), timezone.utc)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def participants(row, selected):
    room = row.get("roomid", "")
    if not isinstance(room, str):
        raise PermanentTaskError("WECOM_CONVERSATION_INVALID")
    if room and room not in selected:
        return None
    sender = external_key(row.get("from"))
    recipients = row.get("tolist")
    if not isinstance(recipients, list):
        raise PermanentTaskError("WECOM_PARTICIPANTS_INVALID")
    actors = {sender, *(external_key(value) for value in recipients)}
    if room:
        return external_key(room), "GROUP", sender, actors
    if len(actors) != 2:
        return None
    key = "direct:" + ":".join(sorted(actors))
    return (key, "DIRECT", sender, actors) if key in selected else None


def content_without_file_handles(value):
    if isinstance(value, list):
        return [content_without_file_handles(item) for item in value]
    if isinstance(value, dict):
        return {key: content_without_file_handles(item) for key, item in value.items() if key != "sdkfileid"}
    return value


def message_payload(row, kind):
    if kind == "mixed":
        mixed = row.get("mixed")
        items = mixed.get("item") if isinstance(mixed, dict) else None
        if not isinstance(items, list) or not 1 <= len(items) <= 100:
            raise PermanentTaskError("WECOM_MIXED_MESSAGE_INVALID")
        media = []
        for item in items:
            item_kind = item.get("type") if isinstance(item, dict) else None
            content = item.get("content") if isinstance(item, dict) else None
            if not isinstance(item_kind, str) or not isinstance(content, str):
                raise PermanentTaskError("WECOM_MIXED_MESSAGE_INVALID")
            media.append((item_kind, json_object(content)))
        return media
    if kind == "text" and not isinstance(row.get("text"), dict):
        raise PermanentTaskError("WECOM_MESSAGE_TEXT_INVALID")
    data = row.get(kind, row.get("info"))
    if data is None and kind not in MEDIA:
        payload = {key: value for key, value in row.items() if key not in {"msgid", "from", "tolist", "roomid", "msgtime", "action"}}
        return [(kind, payload)]
    if not isinstance(data, dict):
        raise PermanentTaskError("WECOM_MESSAGE_PAYLOAD_INVALID")
    return [(kind, data)]


def media_attributes(kind, data):
    handle = external_key(data.get("sdkfileid"), SDK_FILE)
    size = data.get("voice_size" if kind == "voice" else "filesize", data.get("imagesize") if kind == "emotion" else None)
    declared_md5 = data.get("md5sum")
    if type(size) is not int or not 0 < size <= MAX_SIZE:
        raise PermanentTaskError("WECOM_MEDIA_SIZE_INVALID")
    if not isinstance(declared_md5, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", declared_md5):
        raise PermanentTaskError("WECOM_MEDIA_MD5_MISSING")
    name = data.get("filename")
    if not isinstance(name, str) or not name.strip() or not name.isprintable() or len(name) > 255:
        name = "企业微信消息附件"
    hint = content_type_for_filename(name)
    formats = (hint,) if hint in MEDIA[kind] or (hint is not None and kind in {"file", "voip_doc_share"}) else MEDIA[kind]
    return handle, size, declared_md5.lower(), name, formats


def verify_attachment(chunks, size, declared_md5, formats, locator):
    length, upstream, canonical = 0, hashlib.md5(usedforsecurity=False), hashlib.sha256()
    with TemporaryFile() as stream:
        for chunk in chunks:
            length += len(chunk)
            if length > size:
                raise PermanentTaskError("WECOM_MEDIA_SIZE_MISMATCH")
            upstream.update(chunk)
            canonical.update(chunk)
            stream.write(chunk)
        if length != size or upstream.hexdigest() != declared_md5:
            raise PermanentTaskError("WECOM_MEDIA_FINGERPRINT_MISMATCH")
        for mime in formats:
            stream.seek(0)
            if matches_format(stream, mime, length):
                return FileInfo(length, canonical.hexdigest(), mime, locator)
    raise PermanentTaskError("WECOM_MEDIA_FORMAT_UNVERIFIED")


def cursor_for(checkpoint, start, end):
    if not checkpoint:
        return 0, 0, False
    safe = sequence(checkpoint.get("safeSeq"))
    if checkpoint.get("complete") is True:
        try:
            through = datetime.fromisoformat(checkpoint.get("through"))
        except (ValueError, TypeError):
            raise PermanentTaskError("WECOM_ARCHIVE_CURSOR_INVALID") from None
        if through.utcoffset() is None:
            raise PermanentTaskError("WECOM_ARCHIVE_CURSOR_INVALID")
        return (safe, safe, False) if through <= start else (0, 0, False)
    current, capped = sequence(checkpoint.get("scanSeq")), checkpoint.get("capped")
    if checkpoint.get("start") != start.isoformat() or checkpoint.get("end") != end.isoformat() or current < safe or type(capped) is not bool:
        raise PermanentTaskError("WECOM_ARCHIVE_CURSOR_INVALID")
    return current, safe, capped


class WeComChat:
    def __init__(self, sdk, api, *, clock=lambda: datetime.now(timezone.utc)):
        self.sdk = sdk
        self.api = api
        self.clock = clock

    def consent(self, scope, key, conv_type, actors, sent_at):
        external = {actor for actor in actors if actor.startswith(("wo", "wm"))}
        if conv_type == "GROUP":
            approved = settings_for(scope).get("internal_room_ids", [])
            if not isinstance(approved, list) or any(not isinstance(room, str) or not PARTICIPANT.fullmatch(room) for room in approved):
                raise PermanentTaskError("WECOM_INTERNAL_ROOM_CONFIGURATION_INVALID")
            if key in approved and not external:
                return "AGREED"
            params = {"roomid": key}
            reply = self.api.post(scope, "archive", "msgaudit/check_room_agree", params)
        else:
            if not external:
                return "AGREED"
            if len(external) != 1:
                return "UNVERIFIED"
            params = {"info": [{"userid": next(iter(actors - external)), "exteranalopenid": next(iter(external))}]}
            reply = self.api.post(scope, "archive", "msgaudit/check_single_agree", params)
        participants_info = reply.get("agreeinfo")
        if not isinstance(participants_info, list) or not participants_info:
            return "UNVERIFIED"
        proven = set()
        for entry in participants_info:
            if not isinstance(entry, dict) or entry.get("agree_status") not in ("Agree", "Disagree"):
                return "UNVERIFIED"
            identity = external_key(entry.get("exteranalopenid"))
            if conv_type == "DIRECT" and (entry.get("userid") not in actors - external or identity not in external):
                return "UNVERIFIED"
            if entry["agree_status"] == "Disagree":
                return "DENIED"
            if identity in proven or source_time(entry.get("status_change_time"), millis=False) > sent_at:
                return "UNVERIFIED"
            proven.add(identity)
        return "AGREED" if external <= proven else "UNVERIFIED"

    def row(self, session, wrapper):
        if not isinstance(wrapper, dict):
            raise PermanentTaskError("WECOM_ARCHIVE_RECORD_INVALID")
        identity = external_key(wrapper.get("msgid"), MSG_ID)
        clear = session.decrypt(wrapper)
        if clear.get("msgid") != identity:
            raise PermanentTaskError("WECOM_ENVELOPE_ID_MISMATCH")
        return clear

    def discover(self, scope, start, end, checkpoint):
        settings = settings_for(scope)
        history = settings.get("history_days", 3)
        if type(history) is not int or not 1 <= history <= 5:
            raise PermanentTaskError("WECOM_ARCHIVE_HISTORY_CONFIGURATION_INVALID")
        if start < self.clock() - timedelta(days=history):
            raise PermanentTaskError("WECOM_ARCHIVE_WINDOW_OUTSIDE_SOURCE_RETENTION")
        current, safe, capped = cursor_for(checkpoint, start, end)
        entries = []
        with self.sdk.open(scope) as session:
            rows = session.chat(current, PAGE_SIZE)
            for wrapper in rows:
                incoming = sequence(wrapper.get("seq") if isinstance(wrapper, dict) else None)
                if incoming <= current:
                    raise PermanentTaskError("WECOM_ARCHIVE_SEQUENCE_NOT_ADVANCING")
                current = incoming
                row = self.row(session, wrapper)
                boundary = participants(row, scope.selector.ids)
                if boundary is None:
                    if not capped:
                        safe = incoming
                    continue
                sent = source_time(row.get("msgtime"))
                if sent > end:
                    capped = True
                if not capped:
                    safe = incoming
                if start <= sent <= end:
                    entries.extend(artifact for artifact, _ in self.project(scope, incoming, row, boundary, sent))
        if not rows:
            return CapturePage((), {"complete": True, "through": end.isoformat(), "safeSeq": safe})
        cursor = {"scanSeq": current, "safeSeq": safe, "capped": capped, "start": start.isoformat(), "end": end.isoformat()}
        return CapturePage(tuple(entries), cursor, True)

    def project(self, scope, seq, row, boundary, sent):
        conversation, conv_type, author, actors = boundary
        incoming = external_key(row.get("msgid"), MSG_ID)
        action, kind = row.get("action"), row.get("msgtype")
        if not isinstance(kind, str) or not PARTICIPANT.fullmatch(kind):
            raise PermanentTaskError("WECOM_MESSAGE_TYPE_INVALID")
        locator = {"sequence": seq, "messageId": incoming}
        label = "企业微信消息"
        if action == "recall" and kind == "revoke":
            content = row.get("revoke")
            previous = external_key(content.get("pre_msgid") if isinstance(content, dict) else None, MSG_ID)
            return [(Artifact(previous, f"recall:{seq}", "CHAT_MESSAGE", conversation, sent, label, "RECALLED", locator), None)]
        if action == "switch" or kind in {"agree", "disagree"}:
            return []
        if action != "send":
            raise PermanentTaskError("WECOM_MESSAGE_TYPE_INVALID")
        revision = f"seq:{seq}"
        authorization = self.consent(scope, conversation, conv_type, actors, sent)
        if authorization != "AGREED":
            state = "REVOKED" if authorization == "DENIED" else "BLOCKED"
            return [(Artifact(incoming, revision, "CHAT_MESSAGE", conversation, sent, label, state, locator,
                              reason="WECOM_CONSENT_NOT_VERIFIED"), None)]
        blocks = message_payload(row, kind)
        if kind == "text":
            body = blocks[0][1].get("content")
            if not isinstance(body, str):
                raise PermanentTaskError("WECOM_MESSAGE_TEXT_INVALID")
        else:
            message = [{"type": group, "content": content_without_file_handles(payload)} for group, payload in blocks]
            body = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        metadata = MessageInfo(conversation, conv_type, incoming, author, sent)
        entries = [(Artifact(incoming, revision, "CHAT_MESSAGE", conversation, sent, label, "AVAILABLE", locator, body=body, message=metadata), None)]
        for index, (group, payload) in enumerate(blocks):
            if group not in MEDIA:
                continue
            attachment_key = fingerprint([incoming, index])
            media_locator = {**locator, "slot": index}
            try:
                attachment = media_attributes(group, payload)
                reason = None if attachment[4] else "WECOM_MEDIA_FORMAT_UNSUPPORTED"
            except PermanentTaskError as error:
                attachment, reason = None, error.code
            entries.append((Artifact(attachment_key, revision, "CHAT_ATTACHMENT", conversation, sent,
                                     attachment[3] if attachment else "企业微信消息附件", "BLOCKED" if reason else "AVAILABLE", media_locator,
                                     reason=reason, attachment_of=incoming), attachment))
        return entries

    def locate(self, scope, session, key, revision, kind, locator):
        target = sequence(locator.get("sequence"))
        if target == 0:
            raise PermanentTaskError("WECOM_ARCHIVE_SEQUENCE_INVALID")
        rows = session.chat(target - 1, 1)
        if len(rows) != 1 or not isinstance(rows[0], dict) or rows[0].get("seq") != target or rows[0].get("msgid") != locator.get("messageId"):
            raise PermanentTaskError("WECOM_ARCHIVE_RECORD_NO_LONGER_AVAILABLE")
        row = self.row(session, rows[0])
        boundary = participants(row, scope.selector.ids)
        sent = source_time(row.get("msgtime"))
        if boundary is None or not scope.allows(boundary[0], kind, sent):
            raise PermanentTaskError("WECOM_MESSAGE_SCOPE_MISMATCH")
        entries = self.project(scope, target, row, boundary, sent)
        entry = next(((item, content) for item, content in entries if (item.key, item.revision, item.kind, item.source_locator) == (key, revision, kind, locator)), None)
        if entry is None:
            if entries and entries[0][0].reason == "WECOM_CONSENT_NOT_VERIFIED":
                if entries[0][0].state == "REVOKED":
                    return replace(entries[0][0], key=key, kind=kind, revision=revision, source_locator=locator), None
                raise PermanentTaskError("WECOM_CONSENT_NOT_VERIFIED")
            raise PermanentTaskError("WECOM_ARCHIVE_ARTIFACT_ID_MISMATCH")
        return entry

    def refresh(self, scope, key, revision, kind, locator):
        with self.sdk.open(scope) as session:
            entry, describe = self.locate(scope, session, key, revision, kind, locator)
            if entry.kind != "CHAT_ATTACHMENT" or entry.state != "AVAILABLE":
                return entry
            handle, size, upstream, _, formats = describe
            info = verify_attachment(session.media(handle), size, upstream, formats, locator)
            return replace(entry, file=info)

    @contextmanager
    def read_file(self, scope, artifact):
        with self.sdk.open(scope) as session:
            entry, describe = self.locate(scope, session, artifact.key, artifact.revision, artifact.kind, artifact.source_locator)
            if entry.kind != "CHAT_ATTACHMENT" or entry.state != "AVAILABLE" or describe is None:
                raise PermanentTaskError("WECOM_MEDIA_NOT_AUTHORIZED")
            yield session.media(describe[0])
