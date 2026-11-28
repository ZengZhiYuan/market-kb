import hashlib
import json
import os
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from zipfile import ZipFile

from app.feishu_capture import FeishuAPI, FeishuChat
from app.feishu_drive import FeishuDrive
from app.feishu_minutes import FeishuMinutes
from app.outbox import PermanentTaskError
from app.remote_media import RemoteMedia
from app.source_contract import CaptureScope, Selector


FROM = datetime(2026, 1, 1, tzinfo=timezone.utc)
TIME = FROM + timedelta(hours=1)
TO = FROM + timedelta(days=1)
STAMP = str(int(TIME.timestamp() * 1000))
RAW = b"%PDF-1.7\nflight-fixture"
CREDENTIAL = json.dumps({"tenant_key": "fixture", "app_id": "cli_fixture", "app_secret": "fixture-only"})
CHAT = "oc_fixture"
MINUTE = "obcnq3b9jl72l83w4f149w9c"


def scope(kind, ids, provider="FEISHU"):
    return CaptureScope(uuid4(), uuid4(), provider, "fixture", "env:KB_FEISHU_CAPTURE_FIXTURE", uuid4(), None,
                        Selector(kind=kind, ids=ids), FROM, TO, 0, 0)


class Response(BytesIO):
    def __init__(self, body, mime="application/json", disposition=None):
        super().__init__(body if isinstance(body, bytes) else json.dumps({"code": 0, "data": body}).encode())
        self.headers = {"Content-Type": mime}
        if disposition:
            self.headers["Content-Disposition"] = disposition


class FeishuCaptureTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"KB_FEISHU_CAPTURE_FIXTURE": CREDENTIAL}))

    def api(self, responses):
        calls = []
        expected = iter(responses)

        def request(req, timeout):
            parts = urlsplit(req.full_url)
            self.assertEqual(parts.netloc, "open.feishu.cn")
            calls.append((parts.path, parse_qs(parts.query), json.loads(req.data) if req.data else None))
            if parts.path.endswith("tenant_access_token/internal"):
                self.assertEqual(req.data and json.loads(req.data)["app_id"], "cli_fixture")
                return Response(b'{"code":0,"tenant_access_token":"t-fixture","expire":7200}')
            self.assertEqual(req.get_header("Authorization"), "Bearer t-fixture")
            path, result = next(expected)
            self.assertTrue(parts.path.endswith(path), parts.path)
            if isinstance(result, HTTPError):
                raise result
            return result if isinstance(result, Response) else Response(result)

        return FeishuAPI(request), calls

    def test_chat_pagination_attachment_original_and_recall(self):
        row = {"chat_id": CHAT, "message_id": "om_fixture", "create_time": STAMP, "deleted": False,
               "sender": {"id": "ou_employee"}, "msg_type": "file", "body": {"content": '{"file_key":"file_x","file_name":"资料.pdf"}'}}
        version_two = {**row, "deleted": True, "update_time": str(int(STAMP) + 1000)}
        api, calls = self.api([
            ("/messages", {"items": [row], "has_more": True, "page_token": "second"}),
            ("/messages", {"items": [], "has_more": False}),
            ("/messages/om_fixture", {"items": [row]}),
            ("/resources/file_x", Response(RAW, "application/pdf")),
            ("/resources/file_x", Response(RAW, "application/pdf")),
            ("/messages/om_fixture", {"items": [version_two]}),
        ])
        current = scope("CONVERSATION", [CHAT])
        chat = FeishuChat(api)
        page = chat.discover(current, FROM, TO, None)
        self.assertTrue(page.more)
        self.assertFalse(chat.discover(current, FROM, TO, page.checkpoint).more)
        self.assertEqual(calls[2][1]["page_token"], ["second"])
        msg, attachment = page.artifacts
        self.assertEqual((msg.message.sender_key, attachment.attachment_of), ("ou_employee", msg.key))
        saved = chat.refresh(current, attachment.key, attachment.revision, attachment.kind, attachment.source_locator)
        self.assertEqual(saved.file.sha256, hashlib.sha256(RAW).hexdigest())
        with chat.read_file(current, saved) as chunks:
            self.assertEqual(b"".join(chunks), RAW)
        recalled = chat.refresh(current, attachment.key, attachment.revision, attachment.kind, attachment.source_locator)
        self.assertEqual(recalled.state, "RECALLED")
        with self.assertRaisesRegex(PermanentTaskError, "SCOPE_MISMATCH"):
            chat.refresh(current, msg.key, msg.revision, msg.kind, {**msg.source_locator, "chatId": "oc_other"})

    def test_drive_cloud_export_and_stale_revision_guard(self):
        raw = BytesIO()
        with ZipFile(raw, "w") as doc:
            doc.writestr("word/document.xml", "<doc>景区排班</doc>")
            doc.writestr("[Content_Types].xml", "<Types/>")
        body = raw.getvalue()
        node = {"token": "doc_token", "type": "docx", "name": "值班表", "parent_token": "folder", "modified_time": int(TIME.timestamp())}
        payload = {"files": [node], "has_more": False}
        export = {"result": {"job_status": 0, "file_extension": "docx", "file_token": "exported", "file_size": len(body)}}
        api, calls = self.api([
            ("/files", {"files": [], "has_more": True, "next_page_token": "deeper"}), ("/files", payload), ("/files", payload),
            ("/export_tasks", {"ticket": "ticket"}), ("/export_tasks/ticket", {"result": {"job_status": 2}}),
            ("/export_tasks/ticket", export), ("/file/exported/download", Response(body, "application/octet-stream")),
            ("/files", payload), ("/files", payload), ("/file/exported/download", Response(body, "application/octet-stream")),
            ("/files", payload), ("/files", {"files": [{**node, "modified_time": int(TIME.timestamp()) + 1}], "has_more": False}),
        ])
        current = scope("DOCUMENT_FOLDER", ["folder"])
        waits = []
        drive = FeishuDrive(api, wait=waits.append)
        head = drive.discover(current, FROM, TO, None)
        self.assertTrue(head.more)
        doc, = drive.discover(current, FROM, TO, head.checkpoint).artifacts
        saved = drive.refresh(current, doc.key, doc.revision, doc.kind, doc.source_locator)
        self.assertEqual((waits, saved.file.sha256), ([1], hashlib.sha256(body).hexdigest()))
        self.assertTrue(any(record[2] == {"token": "doc_token", "type": "docx", "file_extension": "docx"} for record in calls))
        self.assertEqual(calls[2][1]["page_token"], ["deeper"])
        with drive.read_file(current, saved) as chunks:
            self.assertEqual(b"".join(chunks), body)
        with self.assertRaisesRegex(PermanentTaskError, "HISTORICAL_EXPORT_REQUIRED"):
            drive.refresh(current, doc.key, doc.revision, doc.kind, doc.source_locator)

    def test_minutes_independent_artifacts_media_host_and_srt_timestamp(self):
        meta = {"minute": {"token": MINUTE, "title": "周例会", "create_time": STAMP}}
        signed = {"download_url": "https://downloads.feishu.cn/media/recording?fixture=1"}
        not_ready = HTTPError("https://open.feishu.cn", 400, "bad request", {}, BytesIO(b'{"code":2091003}'))
        deleted = HTTPError("https://open.feishu.cn", 400, "bad request", {}, BytesIO(b'{"code":2091004}'))
        api, calls = self.api([
            (f"/{MINUTE}", meta),
            (f"/{MINUTE}", meta), ("/artifacts", not_ready),
            (f"/{MINUTE}", meta), ("/artifacts", {"summary": "发布审批通过"}),
            (f"/{MINUTE}", meta), ("/transcript", Response(b"1\r\n00:00:02,012 --> 00:01:03,001\r\nSpeaker: example", "application/octet-stream")),
            (f"/{MINUTE}", meta), ("/media", signed), ("/media", signed),
            (f"/{MINUTE}", deleted),
        ])
        movie = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00"

        def download(req, timeout):
            self.assertIsNone(req.get_header("Authorization"))
            self.assertEqual(req.full_url, signed["download_url"])
            return Response(movie, "application/octet-stream", 'attachment; filename="meeting.mp4"')

        media = RemoteMedia("downloads.feishu.cn", "FEISHU", download)
        minutes = FeishuMinutes(api, media)
        current = replace(scope("MINUTES", [MINUTE], "FEISHU_MEETING"), selector=Selector.model_validate({
            "kind": "MINUTES", "ids": [MINUTE], "meetingLinks": {MINUTE: {"meetingId": "feishu-vc-fixture", "startedAt": TIME - timedelta(minutes=3)}},
        }))
        recording, summary, transcript = minutes.discover(current, FROM, TO, None).artifacts
        self.assertEqual({entry.meeting.key for entry in (recording, summary, transcript)}, {"feishu-vc-fixture"})
        self.assertEqual((recording.source_time, recording.source_locator["minuteToken"]), (TIME - timedelta(minutes=3), MINUTE))
        def refresh(entry):
            return minutes.refresh(current, entry.key, entry.revision, entry.kind, entry.source_locator)
        self.assertEqual(refresh(summary).state, "WAITING_SOURCE")
        self.assertEqual(refresh(summary).body, "发布审批通过")
        cue, = refresh(transcript).transcript
        self.assertEqual((cue.start_ms, cue.end_ms), (2012, 63001))
        self.assertTrue(any(query.get("file_format") == ["srt"] for _, query, _ in calls))
        saved = refresh(recording)
        self.assertEqual(saved.file.mime, "video/mp4")
        with minutes.read_file(current, saved) as chunks:
            self.assertEqual(b"".join(chunks), movie)
        self.assertEqual(refresh(recording).state, "REMOVED")
        for url in ("http://downloads.feishu.cn/a", "https://downloads.feishu.cn@evil.example/a", "https://downloads.feishu.cn.evil.example/a"):
            with self.subTest(url=url), self.assertRaisesRegex(PermanentTaskError, "URL_UNAPPROVED"), media.download(url):
                pass
