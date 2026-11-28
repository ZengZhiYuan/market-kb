"""Approved provider responses for the six-source archival integration test."""

import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO
from urllib.error import HTTPError
from zipfile import ZipFile

from app.dws_capture import DwsChat
from app.dws_drive import DwsDrive
from app.dws_minutes import DwsMinutes
from app.feishu_capture import FeishuChat
from app.feishu_drive import EXPORT, FILES, FeishuDrive
from app.feishu_minutes import MINUTES as FEISHU_MINUTES, FeishuMinutes
from app.outbox import PermanentTaskError
from app.remote_media import RemoteMedia
from app.source_worker import CollaborationAdapter
from app.tencent_meeting import ADDRESS, MINUTES as TENCENT_MINUTES, RECORDS, TRANSCRIPT, TencentMeeting
from app.wecom_chat import WeComChat
from app.wecom_drive import WeComDrive
from test_feishu_capture import CHAT, MINUTE, Response
from test_tencent_meeting import DETAIL, RECORD, VIDEO
from test_wecom_capture import BASE_CONFIG, FixtureArchive, message

START = datetime(2026, 1, 1, tzinfo=timezone.utc)
OBSERVED = START + timedelta(seconds=1)
STAMP = int(OBSERVED.timestamp() * 1000)
END = START + timedelta(hours=1)
DING_CHAT, DING_DOC, DING_TASK = "cid-archive", "ding-doc", "ding-minutes"
WE_CHAT, WE_FOLDER, WE_DOC = "internal-a", "space-a/folder-a", "we-doc"
FE_CHAT_MSG, FE_FOLDER, FE_DOC = "om_archive", "fe-folder", "fe-doc"
SUMMARY = {"DINGTALK_MEETING": "钉钉源纪要", "TENCENT_MEETING": "腾讯会议源纪要", "FEISHU_MEETING": "飞书源纪要"}
SEGMENTS = {"DINGTALK_MEETING": (500, 840, "钉钉逐字稿"), "TENCENT_MEETING": (1800, 2100, "腾讯逐字稿"),
            "FEISHU_MEETING": (2012, 3001, "飞书逐字稿")}
MEETINGS = {"DINGTALK_MEETING": "ding-meeting", "TENCENT_MEETING": "meeting-a", "FEISHU_MEETING": "fe-meeting"}
ATTACHMENTS = {"DINGTALK": b"%PDF-1.7\nding-attachment", "WECOM": b"%PDF-1.7\nwecom-attachment",
               "FEISHU": b"%PDF-1.7\nfeishu-attachment"}
DOCUMENTS = {"DINGTALK": (b"%PDF-1.7\nding-old", b"%PDF-1.7\nding-new"), "WECOM": (b"%PDF-1.7\nwecom-document",)}
RECORDINGS = {"DINGTALK_MEETING": b"RIFF0000WAVEding-recording", "TENCENT_MEETING": VIDEO + b"tencent",
              "FEISHU_MEETING": VIDEO + b"feishu"}
MESSAGE_IDS = {"DINGTALK": "ding-msg", "WECOM": "we-msg", "FEISHU": FE_CHAT_MSG}
MESSAGE_TEXT = {"DINGTALK": "钉钉归档消息", "WECOM": "企业微信归档消息", "FEISHU": "飞书归档消息"}
HOST = "archive-download.fixture.test"
WECOM_CREDENTIAL = json.dumps(BASE_CONFIG)


def docx():
    buffer = BytesIO()
    with ZipFile(buffer, "w") as document:
        for name, value in (("[Content_Types].xml", b"<Types/>"), ("word/document.xml", b"<document>fixture</document>")):
            document.writestr(name, value)
    return buffer.getvalue()


class SixSources:
    def __init__(self):
        self.expired = False
        self.calls = 0
        self.documents = {**DOCUMENTS, "FEISHU": (docx(),)}
        self.links = {f"https://{HOST}/{provider}?ticket=short-lived-fixture": data for provider, data in {
            "WECOM": self.documents["WECOM"][0], "FEISHU_MEETING": RECORDINGS["FEISHU_MEETING"],
            "TENCENT_MEETING": RECORDINGS["TENCENT_MEETING"],
        }.items()}

    def link(self, provider):
        return f"https://{HOST}/{provider}?ticket=short-lived-fixture"

    def check_origin(self):
        self.calls += 1
        if self.expired:
            raise PermanentTaskError("FIXTURE_SOURCE_ACCESS_EXPIRED")

    def read_link(self, request, *, timeout):
        self.calls += 1
        data = self.links[request.full_url]
        if self.expired:
            raise HTTPError(request.full_url, 403, "fixture ticket expired", {}, BytesIO(b"expired"))
        if "/WECOM?" in request.full_url:
            if request.get_header("Cookie") != "wecom_ticket=short-lived-cookie":
                raise AssertionError("WeCom download omitted its short-lived cookie")
            mime = "application/pdf"
        else:
            mime = "video/mp4"
        return Response(data, mime)

    def media(self, provider):
        return RemoteMedia(HOST, provider, self.read_link)

    def run(self, scope, args, workspace=None):
        self.check_origin()
        if args[0] == "chat":
            row = {"messageId": MESSAGE_IDS["DINGTALK"], "conversationId": DING_CHAT, "senderId": "ding-user",
                   "text": MESSAGE_TEXT["DINGTALK"], "messageType": "file", "createTime": OBSERVED.isoformat(),
                   "resourceRefs": [{"resourceId": "ding-media", "type": "mediaId", "name": "ding-attachment.pdf"}]}
            if args[1] == "+chat-messages":
                return {"messages": [row], "hasMore": False, "complete": True}
            if args[1] == "+messages-mget":
                return {"messages": [row], "messagesComplete": True}
            if args[1:3] == ["message", "download-media"]:
                (workspace / "payload").write_bytes(ATTACHMENTS["DINGTALK"])
                return {"success": True}
        if args[0] == "drive":
            if args[1] == "+list":
                return {"files": [{"nodeId": DING_DOC, "name": "ding-document.pdf", "type": "FILE"}], "hasMore": False}
            versions = {number: {"version": number, "createTime": (OBSERVED + timedelta(seconds=number)).isoformat()}
                        for number in (1, 2)}
            if args[1] == "+version-history":
                return {"versions": list(versions.values()), "hasMore": False}
            version = int(args[args.index("--version") + 1])
            if args[1] == "+version-get":
                return {"nodeId": DING_DOC, "version": versions[version]}
            if args[1] == "+version-download":
                data = self.documents["DINGTALK"][version - 1]
                (workspace / "payload").write_bytes(data)
                return {"success": True, "nodeId": DING_DOC, "version": version, "sizeBytes": len(data), "savedPath": "payload"}
        if args[:3] == ["minutes", "get", "info"]:
            return {"success": True, "result": {"taskUuid": DING_TASK, "title": "钉钉例会", "startTime": OBSERVED.isoformat()}}
        if args[:2] == ["minutes", "+export-pack"]:
            start, end, text = SEGMENTS["DINGTALK_MEETING"]
            transcript = {"taskUuid": DING_TASK, "complete": True, "paragraphList": [{"startMs": start, "endMs": end, "text": text}]}
            pack = {"basic": ("media", "recording.wav", RECORDINGS["DINGTALK_MEETING"]),
                    "summary": ("summary", "summary.md", SUMMARY["DINGTALK_MEETING"].encode()),
                    "transcript": ("transcript", "transcript.json", json.dumps(transcript).encode())}
            name, filename, data = pack[args[args.index("--artifacts") + 1]]
            output = workspace / "export"
            output.mkdir()
            (output / filename).write_bytes(data)
            manifest = {"taskUuid": DING_TASK, "complete": True, "files": {name: {
                "file": filename, "complete": True, "sizeBytes": len(data),
            }}}
            (output / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            return {**manifest, "published": True, "manifest": "export/manifest.json"}
        raise AssertionError(f"Unexpected DWS operation {args[:3]}")

    def json(self, scope, path, *, query=None, body=None):
        self.check_origin()
        fe_chat = {"chat_id": CHAT, "message_id": FE_CHAT_MSG, "create_time": str(STAMP), "deleted": False, "sender": {"id": "ou_source"}}
        rows = [
            {**fe_chat, "msg_type": "text", "body": {"content": json.dumps({"text": MESSAGE_TEXT["FEISHU"]})}},
            {**fe_chat, "message_id": "om_archive_file", "msg_type": "file",
             "body": {"content": json.dumps({"file_key": "fe-media", "file_name": "fe-attachment.pdf"})}},
        ]
        base = "/open-apis/im/v1/messages"
        minutes = f"{FEISHU_MINUTES}/{MINUTE}"
        return {
            base: {"items": rows, "has_more": False}, f"{base}/{FE_CHAT_MSG}": {"items": rows[:1]},
            f"{base}/om_archive_file": {"items": rows[1:]},
            FILES: {"files": [{"token": FE_DOC, "type": "docx", "name": "fe-document", "parent_token": FE_FOLDER,
                               "modified_time": STAMP // 1000}], "has_more": False},
            EXPORT: {"ticket": "fe-ticket"},
            f"{EXPORT}/fe-ticket": {"result": {"job_status": 0, "file_extension": "docx", "file_token": "fe-export",
                                              "file_size": len(self.documents["FEISHU"][0])}},
            minutes: {"minute": {"token": MINUTE, "title": "飞书例会", "create_time": str(STAMP)}},
            f"{minutes}/artifacts": {"summary": SUMMARY["FEISHU_MEETING"]},
            f"{minutes}/media": {"download_url": self.link("FEISHU_MEETING")},
        }[path]

    @contextmanager
    def binary(self, scope, path, *, query=None):
        self.check_origin()
        _, _, text = SEGMENTS["FEISHU_MEETING"]
        binary = {
            "/open-apis/im/v1/messages/om_archive_file/resources/fe-media": (ATTACHMENTS["FEISHU"], "application/pdf"),
            f"{EXPORT}/file/fe-export/download": (self.documents["FEISHU"][0], "application/octet-stream"),
            f"{FEISHU_MINUTES}/{MINUTE}/transcript": (f"1\r\n00:00:02,012 --> 00:00:03,001\r\n{text}".encode(), "application/octet-stream"),
        }
        with Response(*binary[path]) as response:
            yield response

    def post(self, scope, purpose, endpoint, data):
        self.check_origin()
        raw = self.documents["WECOM"][0]
        file = {"fileid": WE_DOC, "file_name": "we-document.pdf", "spaceid": "space-a", "fatherid": "folder-a",
                "file_size": len(raw), "file_type": 2, "file_status": 1, "mtime": STAMP // 1000,
                "md5": hashlib.md5(raw, usedforsecurity=False).hexdigest()}
        return {"wedrive/file_list": {"file_list": {"item": [file]}, "has_more": False},
                "wedrive/file_info": {"file_info": file},
                "wedrive/file_download": {"download_url": self.link("WECOM"), "cookie_name": "wecom_ticket",
                                         "cookie_value": "short-lived-cookie"}}[endpoint]

    def get(self, scope, path, selector, query=None):
        self.check_origin()
        start, end, text = SEGMENTS["TENCENT_MEETING"]
        return {
            RECORDS: {"record_meetings": [RECORD], "total_page": 1, "current_page": 1},
            f"{ADDRESS}/file-a": {**DETAIL, "download_address": self.link("TENCENT_MEETING")},
            f"{TENCENT_MINUTES}/file-a": {"meeting_minute": {"minute": SUMMARY["TENCENT_MEETING"]}},
            TRANSCRIPT: {"more": False, "minutes": {"paragraphs": [
                {"start_time": start, "end_time": end, "sentences": [{"words": [{"text": text}]}]},
            ]}},
        }[path]

    @contextmanager
    def open(self, scope):
        self.check_origin()
        raw = ATTACHMENTS["WECOM"]
        pad = {"sdkfileid": "we-archive-media", "filesize": len(raw),
               "md5sum": hashlib.md5(raw, usedforsecurity=False).hexdigest(), "filename": "we-attachment.pdf"}
        archive = FixtureArchive([
            (1, message(MESSAGE_IDS["WECOM"], WE_CHAT, STAMP, body={"content": MESSAGE_TEXT["WECOM"]})),
            (2, message("we-msg-file", WE_CHAT, STAMP, kind="file", body=pad)),
        ], media=raw)
        yield archive

    def adapters(self):
        return {
            "DINGTALK": CollaborationAdapter(DwsChat(self), DwsDrive(self)),
            "WECOM": CollaborationAdapter(WeComChat(self, self, clock=lambda: END), WeComDrive(self, self.media("WECOM"))),
            "FEISHU": CollaborationAdapter(FeishuChat(self), FeishuDrive(self)),
            "DINGTALK_MEETING": DwsMinutes(self),
            "TENCENT_MEETING": TencentMeeting(self, self.media("TENCENT_MEETING")),
            "FEISHU_MEETING": FeishuMinutes(self, self.media("FEISHU_MEETING")),
        }
