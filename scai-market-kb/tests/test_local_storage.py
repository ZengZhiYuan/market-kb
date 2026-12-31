import hashlib
import http.client
import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from app.local_storage import LocalStorage
from app.object_storage import OSSStorage, StorageError, configured_storage
from app.upload_worker import handle_upload
from app.uploads import PART_SIZE, require_store, storage_api
from app.web_auth import AuthError
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available


class LocalStorageTests(unittest.TestCase):
    def test_only_explicit_local_mode_uses_disk(self):
        with TemporaryDirectory() as root, patch.dict(os.environ, {"KB_LOCAL_STORAGE_DIR": root}, clear=True):
            self.assertIsNone(configured_storage())
            with patch.object(OSSStorage, "from_env") as factory:
                self.assertIs(configured_storage(), factory.return_value)
                os.environ["KB_STORAGE_BACKEND"] = "oss"
                self.assertIs(configured_storage(), factory.return_value)
            os.environ["KB_STORAGE_BACKEND"] = "local"
            self.assertEqual(configured_storage().root, Path(root).resolve())
            os.environ["KB_STORAGE_BACKEND"] = "invalid"
            with self.assertRaises(ValueError):
                configured_storage()

    def test_errors_distinguish_missing_storage_from_io_failure(self):
        with self.assertRaises(AuthError) as missing:
            require_store(None, "test")
        self.assertEqual(missing.exception.code, "STORAGE_NOT_CONFIGURED")
        self.assertIn("尚未配置文件存储", missing.exception.public_message)
        with self.assertRaises(AuthError) as failed:
            with storage_api("test"):
                raise StorageError("LOCAL_STORAGE_IO_ERROR")
        self.assertEqual(failed.exception.code, "STORAGE_UNAVAILABLE")

    def test_scoped_atomic_objects(self):
        with TemporaryDirectory() as root, patch.dict(os.environ, {"OSS_OBJECT_PREFIX": ""}):
            store = LocalStorage(Path(root))
            key = "final/uploads/example"
            store.put(key, io.BytesIO(b"original"), "text/plain", 8)
            with self.assertRaises(StorageError):
                store.put(key, io.BytesIO(b"short"), "text/plain", 8)
            with store.open(store.bucket, key) as chunks:
                self.assertEqual(b"".join(chunks), b"original")
            for unsafe in ("final/../../secret", "final/..\\secret", "/absolute", "staging/other"):
                with self.assertRaises(StorageError):
                    store.put(unsafe, io.BytesIO(), "text/plain", 0)
            with self.assertRaises(StorageError):
                store.delete("other", key)
            store.delete(store.bucket, key)
            self.assertFalse((store.root / key).exists())


@unittest.skipUnless(database_available(), SKIP_REASON)
class LocalUploadTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.app = KbTestApp()
        self.app.storage = LocalStorage(Path(self.directory.name))
        self.app.start()
        self.addCleanup(self.app.stop)
        self.admin = self.app.admin_client()
        self.space = self.app.space_id("park-p")
        self.app.set_space_roles(self.admin, self.app.admin_user_id, {self.space: "SPACE_ADMIN"})

    def send(self, signature, body, status=200):
        conn = http.client.HTTPConnection(self.app.host, self.app.port, timeout=10)
        try:
            conn.request("PUT", signature["url"], body, signature["headers"])
            response = conn.getresponse()
            self.assertEqual(response.status, status, response.read())
            return response.getheader("ETag")
        finally:
            conn.close()

    def test_invalid_capabilities_and_wrong_length(self):
        store = self.app.storage
        key = f"staging/uploads/{uuid4()}"
        signed = store.sign_put(key, 4, 60)
        self.send({**signed, "headers": {}}, b"data", 403)
        self.send(store.sign_put(key, 4, -1), b"data", 403)
        self.send(signed, b"bad", 400)
        self.assertFalse((store.root / key).exists())

    def test_single_and_multipart_download(self):
        for content in (b"# small", b"x" * PART_SIZE + b"last"):
            with self.subTest(length=len(content)):
                start = self.admin.idempotent("POST", "/api/v1/uploads", {
                    "spaceId": self.space, "fileName": f"sample-{len(content)}.md", "contentType": "text/markdown",
                    "sizeBytes": len(content), "sha256": hashlib.sha256(content).hexdigest(),
                })
                self.assertEqual(start.status, 201, start.body)
                url = "/api/v1/uploads/" + start.data["uploadId"]
                manifest = []
                if len(content) > PART_SIZE:
                    signed = self.admin.post(url + "/parts", {"partNumbers": [1, 2]})
                    for part in signed.data["parts"]:
                        number = part["partNumber"]
                        etag = self.send(part, content[(number - 1) * PART_SIZE:number * PART_SIZE])
                        manifest.append({"partNumber": number, "eTag": etag})
                else:
                    self.send(start.data["upload"], content)
                complete = self.admin.idempotent("POST", url + "/complete", {"parts": manifest})
                self.assertEqual(complete.status, 202, complete.body)
                with patch.dict(os.environ, KB_STORAGE_BACKEND="local", KB_LOCAL_STORAGE_DIR=self.directory.name):
                    self.app.run_worker({"UPLOAD_VERIFY": handle_upload})
                status = self.admin.get(url).data
                self.assertEqual(status["state"], "COMPLETED", status)
                path = f"/api/v1/items/{status['itemId']}/versions/{status['versionId']}/download"
                self.assertEqual(self.app.client().get(path).status, 401)
                self.assertEqual(self.admin.get(path).raw, content)
                partial = self.admin.get(path, headers={"Range": "bytes=1-3"})
                self.assertEqual(partial.status, 206)
                self.assertEqual(partial.raw, content[1:4])
