import base64
import ctypes
import hashlib
import json
import os
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from Crypto.Cipher import PKCS1_v1_5
from Crypto.PublicKey import RSA

from app.outbox import PermanentTaskError
from app.remote_media import RemoteMedia
from app.source_contract import CaptureScope, Selector
from app.wecom_chat import WeComChat
from app.wecom_drive import WeComDrive
from app.wecom_http import WeComAPI
from app.wecom_sdk import WeComSDK


START = datetime(2026, 1, 1, tzinfo=timezone.utc)
END = START + timedelta(days=1)
NOW = END + timedelta(hours=1)
STAMP = int(START.timestamp() * 1000) + 1500
PDF = b"%PDF-1.7\n\0 fixture file"
MD5 = hashlib.md5(PDF, usedforsecurity=False).hexdigest()
BASE_CONFIG = {"corp_id": "corp-a", "archive_secret": "archive-secret", "drive_secret": "drive-secret", "drive_user_id": "drive-staff",
               "internal_room_ids": ["internal-a"]}


def scope(kind, ids):
    return CaptureScope(uuid4(), uuid4(), "WECOM", "corp-a", "env:KB_WECOM_FIXTURE", uuid4(), None, Selector(kind=kind, ids=ids), START, None, 0, 0)


def message(identity, room, stamp=STAMP, kind="text", body=None, *, sender="employee-a", to=None):
    return {"msgid": identity, "action": "send", "from": sender, "tolist": to or ["employee-b"], "roomid": room, "msgtime": stamp,
            "msgtype": kind, kind: body or {"content": "景区排班"}}


class FixtureArchive:
    def __init__(self, rows, media=PDF):
        self.rows = [(seq, row) for seq, row in rows]
        self.raw = media
        self.media_ids = []
        self.calls = []

    @contextmanager
    def open(self, scope):
        yield self

    def chat(self, cursor, limit):
        self.calls.append((cursor, limit))
        return [{"seq": seq, "msgid": row["msgid"], "clear": row} for seq, row in self.rows if seq > cursor][:limit]

    def decrypt(self, row):
        return row["clear"]

    def media(self, media_id):
        self.media_ids.append(media_id)
        yield self.raw[:9]
        yield self.raw[9:]


class WeComCaptureTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"KB_WECOM_FIXTURE": json.dumps(BASE_CONFIG)}))

    def api(self, replies):
        steps, calls = iter(replies), []

        def response(request, timeout):
            url = urlsplit(request.full_url)
            self.assertEqual(url.hostname, "qyapi.weixin.qq.com")
            query = parse_qs(url.query)
            if url.path.endswith("/gettoken"):
                self.assertEqual(query["corpid"], ["corp-a"])
                token = query["corpsecret"][0] + "-token"
                return BytesIO(json.dumps({"errcode": 0, "access_token": token, "expires_in": 7200}).encode())
            expected, token, body = next(steps)
            calls.append((url.path, json.loads(request.data)))
            self.assertTrue(url.path.endswith(expected), url.path)
            self.assertEqual(query["access_token"], [token + "-secret-token"])
            return BytesIO(json.dumps({"errcode": 0, **body}).encode())

        return WeComAPI(response), calls

    def test_sequence_scoping_attachment_fingerprint_and_forward_boundary(self):
        outside = message("outside", "foreign-room")
        inside = message("in", "internal-a", kind="file", body={"sdkfileid": "opaque-fixture/id=", "filesize": len(PDF), "md5sum": MD5, "filename": "排班.pdf"})
        future = message("future", "internal-a", stamp=STAMP + 86400 * 1000)
        recall = {**message("recall", "internal-a", STAMP + 15000, "revoke", {"pre_msgid": "old"}), "action": "recall"}
        archive = FixtureArchive([(3, outside), (4, inside), (5, future), (6, recall)])
        api, calls = self.api([])
        adapter = WeComChat(archive, api, clock=lambda: NOW)
        current = scope("CONVERSATION", ["internal-a"])
        first = adapter.discover(current, START, END, None)
        self.assertTrue(first.more)
        parent, attachment, recalled = first.artifacts
        self.assertEqual((parent.key, attachment.attachment_of, recalled.key, recalled.state), ("in", "in", "old", "RECALLED"))
        self.assertNotIn("opaque-fixture", parent.body)
        self.assertNotIn("opaque-fixture", json.dumps(attachment.source_locator))
        completed = adapter.discover(current, START, END, first.checkpoint)
        self.assertFalse(completed.more)
        self.assertEqual(completed.checkpoint["safeSeq"], 4)
        continued = adapter.discover(current, END, END + timedelta(days=1), completed.checkpoint)
        self.assertEqual([row.key for row in continued.artifacts], ["future"])
        self.assertEqual(archive.calls[-1][0], 4)
        stored = adapter.refresh(current, attachment.key, attachment.revision, attachment.kind, attachment.source_locator)
        self.assertEqual(stored.file.sha256, hashlib.sha256(PDF).hexdigest())
        with adapter.read_file(current, stored) as stream:
            self.assertEqual(b"".join(stream), PDF)
        archive.raw = PDF[:-1] + b"!"
        with self.assertRaisesRegex(PermanentTaskError, "FINGERPRINT_MISMATCH"):
            adapter.refresh(current, attachment.key, attachment.revision, attachment.kind, attachment.source_locator)
        self.assertEqual(calls, [])

    def test_external_direct_consent_checked_again_and_older_history_explicit(self):
        external = "wmContact"
        row = message("direct", "", sender=external, to=["employee-a"])
        archive = FixtureArchive([(44, row)])
        consent = {"userid": "employee-a", "exteranalopenid": external, "status_change_time": int(START.timestamp()), "agree_status": "Agree"}
        api, calls = self.api([("check_single_agree", "archive", {"agreeinfo": [consent]}),
                               ("check_single_agree", "archive", {"agreeinfo": [{**consent, "agree_status": "Disagree"}]})])
        adapter = WeComChat(archive, api, clock=lambda: NOW)
        current = scope("CONVERSATION", ["direct:employee-a:wmContact"])
        msg, = adapter.discover(current, START, END, None).artifacts
        self.assertEqual(msg.body, "景区排班")
        checked = adapter.refresh(current, msg.key, msg.revision, msg.kind, msg.source_locator)
        self.assertEqual((checked.state, checked.body), ("REVOKED", None))
        self.assertEqual(calls[0][1], {"info": [{"userid": "employee-a", "exteranalopenid": external}]})
        with self.assertRaisesRegex(PermanentTaskError, "OUTSIDE_SOURCE_RETENTION"):
            adapter.discover(current, START - timedelta(days=7), END, None)

    def test_drive_list_scope_download_cookie_and_source_version(self):
        row = {"fileid": "file-1", "file_name": "资料.pdf", "spaceid": "space-a", "fatherid": "folder-a",
               "file_size": len(PDF), "file_type": 2, "file_status": 1, "mtime": STAMP // 1000, "md5": MD5}
        online = {**row, "fileid": "doc-1", "file_name": "在线文档", "file_type": 3}
        secret = {"download_url": "https://download.example.test/raw?fixture=1", "cookie_name": "wedrive_key", "cookie_value": "ephemeral-cookie"}
        api, calls = self.api([
            ("file_list", "drive", {"has_more": True, "next_start": 2, "file_list": {"item": [row, online]}}),
            ("file_list", "drive", {"has_more": False, "file_list": {"item": []}}),
            ("file_info", "drive", {"file_info": row}), ("file_download", "drive", secret), ("file_info", "drive", {"file_info": row}),
            ("file_info", "drive", {"file_info": row}), ("file_download", "drive", secret), ("file_info", "drive", {"file_info": row}),
            ("file_info", "drive", {"file_info": {**row, "fatherid": "foreign"}}),
        ])

        def media(req, timeout):
            self.assertEqual(req.full_url, secret["download_url"])
            self.assertEqual(req.get_header("Cookie"), "wedrive_key=ephemeral-cookie")
            self.assertIsNone(req.get_header("Authorization"))
            return BytesIO(PDF)

        adapter = WeComDrive(api, RemoteMedia("download.example.test", "WECOM", media))
        current = scope("DOCUMENT_FOLDER", ["space-a/folder-a"])
        first = adapter.discover(current, START, END, None)
        raw, web = first.artifacts
        self.assertEqual(web.reason, "WECOM_DRIVE_APPROVED_EXPORT_REQUIRED")
        self.assertFalse(adapter.discover(current, START, END, first.checkpoint).more)
        self.assertEqual(calls[1][1]["start"], 2)
        saved = adapter.refresh(current, raw.key, raw.revision, raw.kind, raw.source_locator)
        self.assertNotIn("download_url", saved.file.locator)
        with adapter.read_file(current, saved) as stream:
            self.assertEqual(b"".join(stream), PDF)
        with self.assertRaisesRegex(PermanentTaskError, "BOUNDARY_MISMATCH"):
            adapter.refresh(current, raw.key, raw.revision, raw.kind, raw.source_locator)

    def test_official_sdk_binding_binary_lengths_and_rsa_key_version(self):
        temp = Path(self.enterContext(TemporaryDirectory()))
        library = temp / "stub-sdk.dll"
        library.touch()
        key_file = temp / "version-2.pem"
        key = RSA.generate(2048)
        key_file.write_bytes(key.export_key())
        wrapping = PKCS1_v1_5.new(key.public_key()).encrypt(b"fixture-random-key")
        message_blob = {"msgid": "native-msg", "publickey_ver": 2, "seq": 7, "encrypt_random_key": base64.b64encode(wrapping).decode(),
                        "encrypt_chat_msg": "opaque-cipher"}
        self.enterContext(patch.dict(os.environ, {"KB_WECOM_FIXTURE": json.dumps({**BASE_CONFIG, "archive_library": str(library),
                                                                               "private_key_files": {"2": str(key_file)}})}))
        native, released = SimpleNamespace(), []
        content = {}

        def set_content(name, raw):
            content[name] = ctypes.create_string_buffer(raw, len(raw))

        def chat(handle, cursor, limit, proxy, password, timeout, result):
            self.assertEqual((cursor, limit), (0, 10))
            set_content("slice", json.dumps({"errcode": 0, "chatdata": [message_blob]}).encode())
            return 0

        def decrypt(random_key, cipher, result):
            self.assertEqual((random_key, cipher), (b"fixture-random-key", b"opaque-cipher"))
            set_content("slice", b'{"msgid":"native-msg"}')
            return 0

        def chunk(handle, cursor, file_id, proxy, password, timeout, result):
            self.assertEqual(file_id, b"native-file")
            set_content("data", b"A\0C" if cursor else b"%PDF")
            set_content("cursor", b"last")
            content["finish"] = int(cursor == b"last")
            return 0

        methods = {"NewSdk": lambda: 123, "DestroySdk": lambda pointer: released.append("sdk"), "Init": lambda *values: 0,
                   "NewSlice": lambda: 11, "FreeSlice": lambda handle: released.append("slice"), "GetChatData": chat, "DecryptData": decrypt,
                   "GetContentFromSlice": lambda handle: ctypes.addressof(content["slice"]), "GetSliceLen": lambda handle: len(content["slice"]),
                   "NewMediaData": lambda: 22, "FreeMediaData": lambda handle: released.append("media"), "GetMediaData": chunk,
                   "GetData": lambda handle: ctypes.addressof(content["data"]), "GetDataLen": lambda handle: len(content["data"]),
                   "GetOutIndexBuf": lambda handle: ctypes.addressof(content["cursor"]), "GetIndexLen": lambda handle: len(content["cursor"]),
                   "IsMediaDataFinish": lambda handle: content["finish"]}
        for name, method in methods.items():
            setattr(native, name, method)
        sdk = WeComSDK(loader=lambda path: native)
        with sdk.open(scope("CONVERSATION", ["internal-a"])) as session:
            record, = session.chat(0, 10)
            self.assertEqual(session.decrypt(record)["msgid"], "native-msg")
            self.assertEqual(b"".join(session.media("native-file")), b"%PDFA\0C")
            with self.assertRaisesRegex(PermanentTaskError, "KEY_VERSION_NOT_CONFIGURED"):
                session.decrypt({**record, "publickey_ver": 9})
        self.assertEqual(released, ["slice", "slice", "media", "media", "sdk"])
