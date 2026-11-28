import hashlib
import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.dws_capture import DwsChat
from app.dws_drive import DwsDrive
from app.dws_minutes import DwsMinutes
from app.outbox import PermanentTaskError
from app.source_contract import CaptureScope, Selector


FROM = datetime(2026, 1, 1, tzinfo=timezone.utc)
TO = FROM + timedelta(days=3)
DATE = (FROM + timedelta(days=1)).isoformat()
RAW = b"%PDF-1.7\nfixture-original"


def scope(kind, ids, provider="DINGTALK"):
    return CaptureScope(uuid4(), uuid4(), provider, "fixture", "env:DWS_FIXTURE_PROFILE", uuid4(), None,
                        Selector(kind=kind, ids=ids), FROM, TO, 0, 0)


class FakeRunner:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def run(self, _scope, args, workspace=None):
        self.calls.append(args)
        output = next(self.responses)
        return output(args, workspace) if callable(output) else output


class DwsCaptureTests(unittest.TestCase):
    def test_chat_pages_and_attachments_require_source_message_identity(self):
        group = "cid-fixture-a"
        selected = scope("CONVERSATION", [group])
        row = {"messageId": "msg-x", "conversationId": group, "senderId": "person-a", "text": "资料附件",
               "createTime": DATE, "messageType": "file", "resourceRefs": [
                   {"resourceId": "media-x", "type": "mediaId", "name": "制度.pdf",
                    "download": {"arguments": {"message-id": "msg-x", "open-conversation-id": group}}},
                   {"resourceId": "forwarded-secret", "type": "mediaId", "name": "转发源.pdf",
                    "download": {"arguments": {"message-id": "msg-other", "open-conversation-id": "cid-foreign"}}},
               ]}

        def download(args, directory):
            self.assertEqual(args[:3], ["chat", "message", "download-media"])
            self.assertEqual(args[args.index("--open-conversation-id") + 1], group)
            (directory / "payload").write_bytes(RAW)
            return {"success": True}

        fixture = FakeRunner([{"messages": [row], "hasMore": True, "complete": False, "nextPageToken": "p2"},
                              {"messages": [], "hasMore": False, "complete": True},
                              {"messages": [row], "messagesComplete": True}, download, download,
                              {"messages": [{**row, "conversationId": "cid-unapproved"}], "messagesComplete": True}])
        adapter = DwsChat(fixture)
        first = adapter.discover(selected, FROM, TO, None)
        self.assertTrue(first.more)
        message, attachment = first.artifacts
        self.assertEqual(message.message.sender_key, "person-a")
        self.assertEqual(attachment.attachment_of, message.key)
        self.assertFalse(adapter.discover(selected, FROM, TO, first.checkpoint).more)
        self.assertIn("p2", fixture.calls[1])
        saved = adapter.refresh(selected, attachment.key, attachment.revision, attachment.kind, attachment.source_locator)
        self.assertEqual(saved.file.sha256, hashlib.sha256(RAW).hexdigest())
        with adapter.read_file(selected, saved) as stream:
            self.assertEqual(b"".join(stream), RAW)
        with self.assertRaisesRegex(PermanentTaskError, "BOUNDARY_MISMATCH"):
            adapter.refresh(selected, attachment.key, attachment.revision, attachment.kind, attachment.source_locator)

    def test_partial_dingtalk_page_is_not_success(self):
        selected = scope("CONVERSATION", ["cid-fixture"])
        adapter = DwsChat(FakeRunner([{"messages": [], "hasMore": False, "complete": False}]))
        with self.assertRaisesRegex(PermanentTaskError, "DINGTALK_CHAT_PAGE_INCOMPLETE"):
            adapter.discover(selected, FROM, TO, None)

    def test_drive_keeps_two_version_ids_and_downloads_the_requested_version(self):
        selected = scope("DOCUMENT_FOLDER", ["folder-x"])
        node = {"nodeId": "doc-x", "name": "原文件.pdf", "type": "FILE"}
        versions = [{"version": 1, "createTime": DATE}, {"version": 2, "createTime": DATE}]

        def transfer(args, directory):
            self.assertEqual(args[args.index("--version") + 1], "2")
            path = directory / "payload"
            path.write_bytes(RAW)
            return {"success": True, "nodeId": "doc-x", "version": 2, "savedPath": "payload", "sizeBytes": len(RAW)}

        fixture = FakeRunner([{"files": [node], "hasMore": False}, {"versions": [versions[0]], "hasMore": True, "nextCursor": "v-2"},
                              {"versions": [versions[1]], "hasMore": False}, {"files": [node], "hasMore": False},
                              {"nodeId": "doc-x", "version": versions[1]}, transfer, transfer])
        adapter = DwsDrive(fixture)
        first = adapter.discover(selected, FROM, TO, None)
        second = adapter.discover(selected, FROM, TO, first.checkpoint)
        self.assertEqual([entry.revision for entry in (*first.artifacts, *second.artifacts)], ["1", "2"])
        second_version, = second.artifacts
        record = adapter.refresh(selected, second_version.key, second_version.revision, second_version.kind, second_version.source_locator)
        self.assertEqual(record.file.mime, "application/pdf")
        with adapter.read_file(selected, record) as stream:
            self.assertEqual(b"".join(stream), RAW)

    def test_minutes_keeps_recording_transcript_and_late_summary_separate(self):
        selected = scope("MINUTES", ["minutes-x"], "DINGTALK_MEETING")
        selected = replace(selected, selector=Selector.model_validate({
            "kind":"MINUTES", "ids":["minutes-x"], "meetingLinks":{"minutes-x":{"meetingId":"dingtalk-meeting", "startedAt":DATE}},
        }))
        info = {"success": True, "result": {"taskUuid": "minutes-x", "title": "夜场运营", "startTime": DATE}}

        def part(name, filename, content):
            def write(_args, directory):
                folder = directory / "export"
                folder.mkdir()
                (folder / filename).write_bytes(content)
                manifest = {"taskUuid": "minutes-x", "complete": True, "files": {
                    name: {"file": filename, "complete": True, "sizeBytes": len(content)},
                }}
                (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                return {**manifest, "published": True, "manifest": "export/manifest.json"}
            return write

        wav = b"RIFF0000WAVEfixture-audio"
        transcript = {"taskUuid": "minutes-x", "complete": True, "paragraphList": [{"startMs": 500, "endMs": 840, "text": "刻度夹具"}]}
        fixture = FakeRunner([info, part("media", "recording.wav", wav), part("transcript", "transcript.json", json.dumps(transcript).encode()),
                              part("summary", "summary.md", b""), info, part("summary", "summary.md", "源纪要已生成".encode())])
        adapter = DwsMinutes(fixture)
        media, speech, summary = adapter.discover(selected, FROM, TO, None).artifacts
        self.assertEqual({entry.meeting.key for entry in (media, speech, summary)}, {"dingtalk-meeting"})
        self.assertEqual(media.selector_id, "minutes-x")
        self.assertEqual(media.file.sha256, hashlib.sha256(wav).hexdigest())
        self.assertEqual((speech.transcript[0].start_ms, speech.transcript[0].end_ms), (500, 840))
        self.assertEqual(summary.state, "WAITING_SOURCE")
        recovered = adapter.refresh(selected, summary.key, summary.revision, summary.kind, summary.source_locator)
        self.assertEqual((recovered.state, recovered.body), ("AVAILABLE", "源纪要已生成"))
