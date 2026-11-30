import hashlib
from http.client import HTTPConnection
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from app.file_gateway import PREVIEW_CONVERT
from app.preview_worker import produce_preview
from app.web_auth import SESSION_COOKIE
from app.worker import OutboxWorker
from test_item_access import ItemAccessFixture
from test_uploads import MemoryStore


class FileGatewayTests(ItemAccessFixture, TestCase):
    def setUp(self):
        self.storage = MemoryStore()
        self.blobs = []
        with patch("app.main.OSSStorage.from_env", return_value=self.storage):
            super().setUp()
        self.reader = self.login_as("reader")

    def clean_database(self):
        previews = self.db.execute(
            """SELECT p.id,p.blob_id FROM public.kb_preview p JOIN public.kb_version v ON v.id=p.version_id
               WHERE v.item_id=ANY(%s::uuid[])""", (self.items,),
        ).fetchall()
        ids = [preview_id for preview_id, _ in previews]
        self.blobs.extend(blob for _, blob in previews if blob)
        self.db.execute("DELETE FROM public.outbox_event WHERE aggregate_id=ANY(%s::uuid[])", (ids,))
        self.db.execute("DELETE FROM public.audit_event WHERE action='PREVIEW_CONVERT' AND resource_id=ANY(%s::uuid[])", (ids,))
        self.db.execute("DELETE FROM public.kb_preview WHERE id=ANY(%s::uuid[])", (ids,))
        super().clean_database()
        self.db.execute("DELETE FROM public.kb_blob WHERE id=ANY(%s::uuid[])", (self.blobs,))

    def file(self, mime, content, **fields):
        item = self.new_item(**fields)
        version = self.version(item)
        key = f"final/uploads/{uuid4()}"
        blob, = self.db.execute(
            "INSERT INTO public.kb_blob (bucket,object_key,sha256,size_bytes,content_type) VALUES (%s,%s,%s,%s,%s) RETURNING id",
            (self.storage.bucket, key, hashlib.sha256(content).hexdigest(), len(content), mime),
        ).fetchone()
        self.blobs.append(blob)
        self.storage.objects[key] = content
        self.db.execute("UPDATE public.kb_version SET blob_id=%s WHERE id=%s", (blob, version))
        return item, version, f"/api/v1/items/{item}/versions/{version}"

    def get(self, path, *, range_header=None, method="GET"):
        headers = {"Cookie": f"{SESSION_COOKIE}={self.reader[0]}"}
        if range_header:
            headers["Range"] = range_header
        connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, headers=headers)
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def preview(self, path):
        return self.request("GET", path + "/preview", cookies={SESSION_COOKIE: self.reader[0]})

    def test_renamed_and_moved_file_keeps_original_and_version_download(self):
        content = b"original file bytes"
        item, version, path = self.file("text/plain", content)
        parent = self.new_item(kind="FOLDER")
        self.db.execute("UPDATE public.kb_item SET allow_manual_write=true WHERE id IN (%s,%s)", (item, parent))
        manager, csrf = self.login_as("manager")
        before = self.get(path + "/download")
        status, _, response = self.request(
            "PATCH", f"/api/v1/items/{item}", cookies={SESSION_COOKIE: manager}, csrf=csrf,
            headers={"If-Match": '"0"', "Idempotency-Key": uuid4().hex},
            payload={"title": "renamed.txt", "parentId": str(parent)},
        )
        self.assertEqual(status, 200, response)
        after = self.get(path + "/download")
        self.assertEqual(after[0], 200)
        self.assertEqual(after[1]["Content-Disposition"], "attachment; filename*=UTF-8''renamed.txt")
        self.assertEqual(after[1]["ETag"], before[1]["ETag"])
        self.assertEqual(before[2], content)
        self.assertEqual(after[2], content)
        self.assertEqual(self.get(path + "/download", range_header="bytes=0-7")[2], content[:8])
        self.assertEqual(self.db.execute("SELECT id,blob_id FROM public.kb_version WHERE item_id=%s", (item,)).fetchall(),
                         [(version, self.blobs[0])])

    def test_download_range_head_and_preview_recheck_old_paths_after_revocation(self):
        content = b"%PDF-private"
        item, version, path = self.file("application/pdf", content, mode="PUBLISHED")
        for action in ("VIEW", "DOWNLOAD", "PREVIEW"):
            self.grant(item, action, user="reader", version=version)
        status, _, data = self.preview(path)
        self.assertEqual(status, 200, data)
        asset = data["data"]["path"]
        self.assertEqual(self.get(asset, range_header="bytes=-3")[2], content[-3:])
        status, headers, body = self.get(path + "/download", range_header="bytes=0-3")
        self.assertEqual((status, body), (206, content[:4]))
        self.assertEqual(headers["Content-Range"], f"bytes 0-3/{len(content)}")
        self.assertEqual(self.get(path + "/download", range_header="bytes=98-")[0], 416)
        self.assertEqual(self.get(path + "/download", method="HEAD")[1]["Content-Length"], str(len(content)))
        self.db.execute("DELETE FROM public.kb_item_grant WHERE item_id=%s AND action='DOWNLOAD'", (item,))
        self.assertEqual(self.get(path + "/download", range_header="bytes=0-1")[0], 403)
        self.db.execute("UPDATE public.kb_item SET state='TRASHED' WHERE id=%s", (item,))
        self.assertEqual(self.get(asset, range_header="bytes=0-1")[0], 404)

    def test_office_preview_transitions_pending_ready_and_keeps_files_private(self):
        book = BytesIO()
        with ZipFile(book, "w") as archive:
            archive.writestr("[Content_Types].xml", "fixture")
            archive.writestr("word/document.xml", "fixture")
        _, _, path = self.file("application/vnd.openxmlformats-officedocument.wordprocessingml.document", book.getvalue())
        for _ in range(2):
            status, _, body = self.preview(path)
            self.assertEqual((status, body["data"]["state"]), (202, "PENDING"))
        pdf = b"%PDF-fixture"
        worker = OutboxWorker(self.db, {PREVIEW_CONVERT: lambda conn, task: produce_preview(
            conn, task, self.storage, lambda source, output, work, mime: output.write_bytes(pdf),
        )})
        self.assertTrue(worker.run_once())
        self.assertFalse(worker.run_once())
        status, _, body = self.preview(path)
        self.assertEqual((status, body["data"]["state"]), (200, "READY"))
        self.assertEqual(self.get(body["data"]["path"])[2], pdf)
        self.assertNotIn("final/previews", str(body))
