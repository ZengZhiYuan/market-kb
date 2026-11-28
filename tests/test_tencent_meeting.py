import base64
import hashlib
import hmac
import json
import os
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from app.outbox import PermanentTaskError, RetryableTaskError
from app.remote_media import RemoteMedia
from app.source_contract import CaptureScope, Selector
from app.tencent_meeting import TencentAPI, TencentMeeting


START = datetime(2026, 1, 1, tzinfo=timezone.utc)
END = START + timedelta(days=1)
STAMP = int(START.timestamp() * 1000) + 1000
URL = "https://record.example.test/media?private=fixture"
VIDEO = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00"
RECORD = {"meeting_id": "meeting-a", "meeting_record_id": "record-a", "host_user_id": "employee-a", "record_type": 0,
          "subject": "景区例会", "media_start_time": STAMP, "state": 3, "record_files": [
              {"record_file_id": "file-a", "record_start_time": STAMP, "record_end_time": STAMP + 60000, "allow_download": True},
          ]}
DETAIL = {"meeting_id": "meeting-a", "meeting_record_id": "record-a", "record_file_id": "file-a", "record_type": 0,
          "download_address": URL, "download_address_file_type": "mp4"}


def scope(kind="MEETING", identity="meeting-a"):
    return CaptureScope(uuid4(), uuid4(), "TENCENT_MEETING", "tenant", "env:KB_TENCENT_MEETING_FIXTURE", uuid4(), None,
                        Selector(kind=kind, ids=[identity]), START, START + timedelta(days=90), 0, 0)


class TencentMeetingTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.ticket = Path(directory) / "ticket.txt"
        self.ticket.write_text("fixture-sts", encoding="ascii")
        settings = {"app_id": "tenant", "sdk_id": "application", "operator_id": "employee-a", "secret_id": "fixture-key",
                    "secret_key": "fixture-signing-secret", "sts_token_file": str(self.ticket)}
        self.enterContext(patch.dict(os.environ, {"KB_TENCENT_MEETING_FIXTURE": json.dumps(settings)}))

    def api(self, expected):
        queue, calls = iter(expected), []

        @contextmanager
        def responder(uri, headers):
            path, query = urlsplit(uri).path, parse_qs(urlsplit(uri).query)
            canonical = f"GET\nX-TC-Key=fixture-key&X-TC-Nonce=98765&X-TC-Timestamp=1767225600\n{uri}\n".encode()
            signed = base64.b64encode(hmac.new(b"fixture-signing-secret", canonical, hashlib.sha256).hexdigest().encode()).decode()
            self.assertEqual(headers["X-TC-Signature"], signed)
            self.assertEqual(query["operator_id"], ["employee-a"])
            self.assertEqual(query["operator_id_type"], ["1"])
            self.assertEqual(headers.get("STS-Token"), self.ticket.read_text(encoding="ascii") if (path.startswith("/v1/addresses/") or path.endswith("/details")) else None)
            calls.append((path, query, headers))
            want, status, payload = next(queue)
            self.assertEqual(path, want)
            response = BytesIO(json.dumps(payload).encode())
            response.status = status
            with response:
                yield response

        return TencentAPI(responder, clock=lambda: START.timestamp(), nonce=lambda: 98765), calls

    def test_native_recording_minutes_transcript_and_sts_rotation(self):
        api, calls = self.api([
            ("/v1/records", 200, {"record_meetings": [RECORD], "current_page": 1, "total_page": 1}),
            ("/v1/addresses/file-a", 200, DETAIL), ("/v1/addresses/file-a", 200, DETAIL),
            ("/v1/addresses/file-a", 200, DETAIL), ("/v1/smart/minutes/file-a", 200, {"meeting_minute": {"minute": "## 源纪要"}}),
            ("/v1/addresses/file-a", 200, DETAIL), ("/v1/records/transcripts/details", 500, {"error_info": {"error_code": 30003}}),
            ("/v1/addresses/file-a", 200, DETAIL), ("/v1/records/transcripts/details", 200, {"more": False, "minutes": {"paragraphs": [
                {"start_time": 1800, "end_time": 2100, "speaker_info": {"userid": "staff-a"}, "sentences": [
                    {"words": [{"text": "现场"}, {"text": "复核"}]},
                ]},
            ]}}),
            ("/v1/addresses/file-a", 500, {"error_info": {"error_code": 4051}}),
        ])

        def media(request, timeout):
            self.assertEqual(request.full_url, URL)
            self.assertIsNone(request.get_header("Sts-token"))
            return BytesIO(VIDEO)

        current = scope()
        adapter = TencentMeeting(api, RemoteMedia("record.example.test", "TENCENT_MEETING", media))
        page = adapter.discover(current, START, END, None)
        self.assertFalse(page.more)
        recording, summary, transcript = page.artifacts
        self.assertEqual(calls[0][1]["meeting_id"], ["meeting-a"])
        self.assertNotIn("download_address", recording.source_locator)

        def refresh(entry):
            return adapter.refresh(current, entry.key, entry.revision, entry.kind, entry.source_locator)

        original = refresh(recording)
        self.assertEqual(original.file.sha256, hashlib.sha256(VIDEO).hexdigest())
        self.ticket.write_text("rotated-fixture-sts", encoding="ascii")
        with adapter.read_file(current, original) as chunks:
            self.assertEqual(b"".join(chunks), VIDEO)
        self.assertEqual(calls[2][2]["STS-Token"], "rotated-fixture-sts")
        self.assertEqual(refresh(summary).body, "## 源纪要")
        self.assertEqual(calls[4][1]["minute_type"], ["2"])
        self.assertEqual(refresh(transcript).state, "WAITING_SOURCE")
        cue, = refresh(transcript).transcript
        self.assertEqual((cue.start_ms, cue.end_ms, cue.text, cue.speaker_key), (1800, 2100, "现场复核", "staff-a"))
        self.assertEqual(refresh(recording).state, "REMOVED")

    def test_host_window_paging_rejects_foreign_rows_and_unprocessed_record(self):
        api, calls = self.api([
            ("/v1/records", 200, {"record_meetings": [RECORD], "current_page": 1, "total_page": 2}),
            ("/v1/records", 200, {"record_meetings": [], "current_page": 2, "total_page": 2}),
            ("/v1/records", 200, {"record_meetings": [{**RECORD, "host_user_id": "employee-other"}], "current_page": 1, "total_page": 1}),
            ("/v1/records", 200, {"record_meetings": [{**RECORD, "state": 2}], "current_page": 1, "total_page": 1}),
        ])
        adapter = TencentMeeting(api, RemoteMedia("", "TENCENT_MEETING"))
        current = scope("MEETING_HOST", "employee-a")
        end = START + timedelta(days=35)
        first = adapter.discover(current, START, end, None)
        second = adapter.discover(current, START, end, first.checkpoint)
        self.assertEqual(calls[1][1]["page"], ["2"])
        self.assertEqual(calls[0][1]["end_time"], [str(int((START + timedelta(days=30)).timestamp()))])
        self.assertNotIn("meeting_id", calls[0][1])
        with self.assertRaisesRegex(PermanentTaskError, "SCOPE_MISMATCH"):
            adapter.discover(current, START, end, second.checkpoint)
        self.assertEqual(calls[2][1]["start_time"], calls[0][1]["end_time"])
        with self.assertRaisesRegex(RetryableTaskError, "CLOUD_RECORD_PROCESSING"):
            adapter.discover(current, START, END, None)
        with self.assertRaisesRegex(PermanentTaskError, "HOST_OPERATOR_MISMATCH"):
            adapter.discover(scope("MEETING_HOST", "wrong-operator"), START, END, None)

    def test_mismatched_file_and_restricted_transcript_fail_before_release(self):
        api, _ = self.api([
            ("/v1/records", 200, {"record_meetings": [RECORD], "current_page": 1, "total_page": 1}),
            ("/v1/addresses/file-a", 200, {**DETAIL, "meeting_id": "foreign"}),
            ("/v1/addresses/file-a", 200, DETAIL),
            ("/v1/records/transcripts/details", 200, {"more": False, "minutes": {"paragraphs": [], "no_permission_ranges": ["0:400"]}}),
        ])
        adapter = TencentMeeting(api, RemoteMedia("", "TENCENT_MEETING"))
        current = scope()
        recording, _, transcript = adapter.discover(current, START, END, None).artifacts
        for entry, error in ((recording, "BOUNDARY_MISMATCH"), (transcript, "TRANSCRIPT_RESTRICTED")):
            with self.assertRaisesRegex(PermanentTaskError, error):
                adapter.refresh(current, entry.key, entry.revision, entry.kind, entry.source_locator)
