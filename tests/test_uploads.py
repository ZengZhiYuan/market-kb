import hashlib
import json
import os
import random
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import psycopg
from fastapi import Request, Response

from app.object_storage import OSSStorage, StorageError
from app.upload_worker import verify_upload
from app.uploads import PART_SIZE, UPLOAD_VERIFY
from app.web_auth import SESSION_COOKIE
from app.worker import OutboxWorker
from browser_memory import resident_bytes
from test_item_access import ItemAccessFixture
from upload_disk_fixture import DiskMultipartStore


def receipt(number, data):
    return {"partNumber": number, "eTag": '"' + hashlib.md5(data, usedforsecurity=False).hexdigest() + '"'}


class MemoryStore:
    bucket = "fixture-uploads"

    def __init__(self):
        self.objects = {}
        self.parts = {}

    def start_multipart(self, key, content_type):
        self.parts[key] = {}
        return key + "/parts"

    def sign_put(self, key, length, seconds, **options):
        return {"url": f"https://fixture.invalid/{key}", "method": "PUT", "headers": {}, "bytes": length}

    def complete_multipart(self, key, upload_id, parts):
        if key not in self.parts:
            raise StorageError("OSS_MULTIPART_NOT_FOUND")
        uploaded = self.parts[key]
        if any(part["partNumber"] not in uploaded
               or part != receipt(part["partNumber"], uploaded[part["partNumber"]]) for part in parts):
            raise StorageError("OSS_MULTIPART_INVALID")
        self.objects[key] = b"".join(uploaded[part["partNumber"]] for part in parts)
        del self.parts[key]

    def abort_multipart(self, bucket, key, upload_id):
        if key not in self.parts:
            raise StorageError("OSS_MULTIPART_NOT_FOUND")
        del self.parts[key]

    @contextmanager
    def open(self, bucket, key, *, byte_range=None):
        if key not in self.objects:
            raise StorageError("OSS_OBJECT_NOT_FOUND", retryable=True)
        value = self.objects[key]
        if byte_range:
            start, end = (int(part) for part in byte_range[6:].split("-"))
            value = value[start:end + 1]
        yield (value[start:start + 65536] for start in range(0, len(value), 65536))

    def put(self, key, body, content_type, size):
        self.objects[key] = body.read()

    def delete(self, bucket, key):
        self.objects.pop(key, None)


class UploadFixture(ItemAccessFixture):
    def make_store(self):
        return MemoryStore()

    def setUp(self):
        self.storage = self.make_store()
        with patch("app.main.OSSStorage.from_env", return_value=self.storage):
            super().setUp()
        self.actor = self.login_as("manager")
        self.worker = OutboxWorker(self.db, {UPLOAD_VERIFY: lambda conn, task: verify_upload(conn, task, self.storage)})

    def clean_database(self):
        spaces = list(self.spaces.values())
        ids = [row[0] for row in self.db.execute(
            "SELECT id FROM public.upload_session WHERE space_id=ANY(%s::uuid[])", (spaces,),
        ).fetchall()]
        self.db.execute("DELETE FROM public.outbox_event WHERE aggregate_id=ANY(%s::uuid[])", (ids,))
        self.db.execute("DELETE FROM public.audit_event WHERE resource_id=ANY(%s::uuid[])", (ids,))
        self.db.execute("DELETE FROM public.upload_session WHERE id=ANY(%s::uuid[])", (ids,))
        for table, predicate in (
            ("ingest_item", "run_id IN (SELECT r.id FROM public.ingest_run r JOIN public.source_scope s ON s.id=r.scope_id WHERE s.space_id=ANY(%s::uuid[]))"),
            ("ingest_run", "scope_id IN (SELECT id FROM public.source_scope WHERE space_id=ANY(%s::uuid[]))"),
        ):
            self.db.execute(f"DELETE FROM public.{table} WHERE {predicate}", (spaces,))
        rows = self.db.execute("SELECT id FROM public.kb_item WHERE space_id=ANY(%s::uuid[])", (spaces,)).fetchall()
        self.items = [row[0] for row in rows]
        blobs = self.db.execute("SELECT DISTINCT blob_id FROM public.kb_version WHERE item_id=ANY(%s::uuid[])", (self.items,)).fetchall()
        super().clean_database()
        self.db.execute("DELETE FROM public.kb_blob WHERE id=ANY(%s::uuid[])", ([blob for (blob,) in blobs if blob],))

    def post(self, route, payload, key="start", actor=None):
        token, csrf = actor or self.actor
        status, _, body = self.request("POST", route, cookies={SESSION_COOKIE: token}, csrf=csrf, payload=payload,
                                       headers={"Idempotency-Key": key})
        return status, body

    def start(self, content, key="start", **fields):
        code, body = self.post("/api/v1/uploads", {"spaceId": str(self.spaces["A"]), "fileName": "guide.txt",
                              "contentType": "text/plain", "sizeBytes": len(content),
                              "sha256": hashlib.sha256(content).hexdigest(), **fields}, key=key)
        self.assertEqual(code, 201, body)
        return body["data"]

    def status(self, upload):
        return self.request("GET", f"/api/v1/uploads/{upload}", cookies={SESSION_COOKIE: self.actor[0]})[2]["data"]

    def finish(self, upload, key="finish", manifest=None):
        code, body = self.post(f"/api/v1/uploads/{upload}/complete", manifest or {}, key=key)
        self.assertEqual(code, 202, body)
        return body

    def register_browser_memory_probe(self):
        @self.app.post("/_fixture/browser-memory")
        def browser_memory(pids: list[int]):
            return {"workingSet": sum(resident_bytes(pid) for pid in pids), "backendWorkingSet": resident_bytes(os.getpid())}


class UploadTests(UploadFixture, TestCase):
    def test_cleanup_expires_abandoned_uploads_and_preserves_final_objects(self):
        from app.upload_cleanup import CLEANUP_UPLOAD, clean_staging, enqueue_expired_uploads

        abandoned = self.start(b"abandoned", key="abandoned")["uploadId"]
        retained = self.start(b"keep open", key="retained")["uploadId"]
        finished = self.start(b"published", key="published")["uploadId"]
        for upload in (abandoned, retained, finished):
            self.storage.objects[f"staging/uploads/{upload}"] = b"published" if upload == finished else b"staging"
        self.finish(finished)
        self.assertTrue(self.worker.run_once())
        final_key = f"final/uploads/{finished}/{hashlib.sha256(b'published').hexdigest()}"
        self.db.execute("UPDATE public.upload_session SET expires_at=clock_timestamp()-interval '20 minutes' WHERE id IN (%s,%s)",
                        (abandoned, finished))
        self.db.execute("UPDATE public.upload_session SET expires_at=clock_timestamp()-interval '5 minutes' WHERE id=%s", (retained,))
        self.assertEqual(enqueue_expired_uploads(self.db, limit=20), 2)
        self.assertEqual(enqueue_expired_uploads(self.db, limit=20), 0)
        cleaner = OutboxWorker(self.db, {CLEANUP_UPLOAD: lambda connection, task: clean_staging(connection, task, self.storage)})
        self.assertTrue(cleaner.run_once())
        self.assertTrue(cleaner.run_once())
        self.assertFalse(cleaner.run_once())
        self.assertEqual(self.status(abandoned)["state"], "EXPIRED")
        self.assertEqual(self.status(finished)["state"], "COMPLETED")
        self.assertNotIn(f"staging/uploads/{abandoned}", self.storage.objects)
        self.assertNotIn(f"staging/uploads/{finished}", self.storage.objects)
        self.assertIn(f"staging/uploads/{retained}", self.storage.objects)
        self.assertEqual(self.storage.objects[final_key], b"published")
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.audit_event WHERE action='UPLOAD_STAGING_CLEANUP' AND resource_id IN (%s,%s)",
                                         (abandoned, finished)).fetchone(), (2,))

    def test_cleanup_retries_temporary_failure_after_aborting_multipart(self):
        from app.upload_cleanup import CLEANUP_UPLOAD, clean_staging, enqueue_expired_uploads

        raw = b"x" * (PART_SIZE + 1)
        upload = self.start(raw, key="cleanup-multipart")["uploadId"]
        path = f"staging/uploads/{upload}"
        self.storage.objects[path] = b"fixture staged file"
        self.db.execute("UPDATE public.upload_session SET expires_at=clock_timestamp()-interval '20 minutes' WHERE id=%s", (upload,))
        self.assertEqual(enqueue_expired_uploads(self.db), 1)
        cleaner = OutboxWorker(self.db, {CLEANUP_UPLOAD: lambda connection, task: clean_staging(connection, task, self.storage)})
        with patch.object(self.storage, "delete", side_effect=StorageError("OSS_STREAM_INTERRUPTED", retryable=True)):
            self.assertTrue(cleaner.run_once())
        self.assertNotIn(path, self.storage.parts)
        row = self.db.execute("SELECT state,error_code FROM public.outbox_event WHERE event_type=%s AND aggregate_id=%s", (CLEANUP_UPLOAD, upload)).fetchone()
        self.assertEqual(row, ("QUEUED", "OSS_STREAM_INTERRUPTED"))
        self.db.execute("UPDATE public.outbox_event SET next_run_at=clock_timestamp() WHERE event_type=%s AND aggregate_id=%s", (CLEANUP_UPLOAD, upload))
        self.assertTrue(cleaner.run_once())
        self.assertNotIn(path, self.storage.objects)

    def test_cleanup_keeps_active_verification_and_rejects_an_unexpected_staging_key(self):
        from app.upload_cleanup import CLEANUP_UPLOAD, clean_staging, enqueue_expired_uploads

        verifying = self.start(b"active", key="verifying")["uploadId"]
        invalid = self.start(b"invalid", key="invalid-key")["uploadId"]
        self.finish(verifying)
        self.db.execute("UPDATE public.upload_session SET expires_at=clock_timestamp()-interval '20 minutes' WHERE id IN (%s,%s)",
                        (invalid, verifying))
        self.assertEqual(enqueue_expired_uploads(self.db), 1)
        final_key = "final/uploads/fixture"
        self.storage.objects[final_key] = b"leave untouched"
        self.db.execute("UPDATE public.upload_session SET staging_key=%s WHERE id=%s", (final_key, invalid))
        cleaner = OutboxWorker(self.db, {CLEANUP_UPLOAD: lambda connection, task: clean_staging(connection, task, self.storage)})
        self.assertTrue(cleaner.run_once())
        self.assertEqual(self.storage.objects[final_key], b"leave untouched")
        self.assertEqual(self.status(verifying)["state"], "VERIFYING")
        self.assertEqual(self.db.execute("SELECT state,error_code FROM public.outbox_event WHERE event_type=%s AND aggregate_id=%s",
                                         (CLEANUP_UPLOAD, invalid)).fetchone(), ("FAILED", "UPLOAD_CLEANUP_KEY_MISMATCH"))

    def test_cleanup_reclaims_staging_after_verification_attempts_are_exhausted(self):
        from app.upload_cleanup import CLEANUP_UPLOAD, clean_staging, enqueue_expired_uploads

        upload = self.start(b"unavailable", key="verification-exhausted")["uploadId"]
        path = f"staging/uploads/{upload}"
        self.storage.objects[path] = b"unavailable"
        self.finish(upload)
        failing = OutboxWorker(self.db, {UPLOAD_VERIFY: lambda connection, task: verify_upload(connection, task, self.storage)}, max_attempts=1)
        with patch.object(self.storage, "open", side_effect=StorageError("OSS_STREAM_INTERRUPTED", retryable=True)):
            self.assertTrue(failing.run_once())
        self.assertEqual(self.status(upload)["state"], "FAILED")
        self.db.execute("UPDATE public.upload_session SET expires_at=clock_timestamp()-interval '20 minutes' WHERE id=%s", (upload,))
        self.assertEqual(enqueue_expired_uploads(self.db), 1)
        cleaner = OutboxWorker(self.db, {CLEANUP_UPLOAD: lambda connection, task: clean_staging(connection, task, self.storage)})
        self.assertTrue(cleaner.run_once())
        self.assertNotIn(path, self.storage.objects)
        self.assertEqual(self.status(upload)["errorCode"], "OSS_STREAM_INTERRUPTED")

    def test_upload_replay_validation_and_separate_final_bytes(self):
        content = b"handbook"
        begun = self.start(content)
        upload = begun["uploadId"]
        self.assertEqual(upload, self.start(content)["uploadId"])
        staging = urlsplit(begun["upload"]["url"]).path.lstrip("/")
        self.storage.objects[staging] = content
        self.assertEqual(self.finish(upload), self.finish(upload))
        self.assertTrue(self.worker.run_once())
        status = self.status(upload)
        self.assertEqual(status["state"], "COMPLETED")
        final, = self.db.execute(
            "SELECT b.object_key FROM public.kb_version v JOIN public.kb_blob b ON b.id=v.blob_id WHERE v.id=%s",
            (status["versionId"],),
        ).fetchone()
        self.storage.objects[staging] = b"overwritten"
        self.assertEqual(self.storage.objects[final], content)
        self.assertTrue(final.startswith("final/"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.kb_version WHERE item_id=%s", (status["itemId"],)).fetchone()[0], 1)

    def test_multipart_finalization_and_wrong_hash_leave_no_version_on_failure(self):
        content = b"a" * PART_SIZE + b"b"
        begun = self.start(content)
        upload = begun["uploadId"]
        code, body = self.post(f"/api/v1/uploads/{upload}/parts", {"partNumbers": [1, 2]})
        self.assertEqual(code, 200, body)
        self.assertEqual([record["bytes"] for record in body["data"]["parts"]], [PART_SIZE, 1])
        stage = f"staging/uploads/{upload}"
        self.storage.parts[stage].update({1: content[:PART_SIZE], 2: b"X"})
        completed = self.finish(upload, manifest={"parts": [receipt(1, content[:PART_SIZE]), receipt(2, b"X")]})
        self.assertTrue(self.worker.run_once())
        self.assertEqual(self.status(upload)["errorCode"], "UPLOAD_SHA256_MISMATCH")
        self.assertEqual(self.status(upload)["state"], "FAILED")
        self.assertFalse(any(key.startswith("final/") for key in self.storage.objects))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM public.kb_item WHERE space_id = %s", (self.spaces["A"],),
        ).fetchone()[0], 0)
        self.assertEqual(self.db.execute(
            "SELECT result, reason_code, trace_id FROM public.audit_event WHERE resource_id = %s AND action = 'UPLOAD_VERIFY'",
            (upload,),
        ).fetchone(), ("FAILED", "UPLOAD_SHA256_MISMATCH", completed["traceId"]))
        # Retry with a second admitted multipart session and the correct complete manifest.
        upload = self.start(content, key="second")["uploadId"]
        self.storage.parts[f"staging/uploads/{upload}"].update({1: content[:PART_SIZE], 2: b"b"})
        self.finish(upload, key="second", manifest={"parts": [receipt(1, content[:PART_SIZE]), receipt(2, b"b")]})
        self.assertTrue(self.worker.run_once())
        self.assertEqual(self.status(upload)["state"], "COMPLETED")

    @skipUnless(os.environ.get("KB_BROWSER_BINARY") and os.environ.get("KB_HASH_BENCHMARK") == "1",
                "set KB_BROWSER_BINARY and KB_HASH_BENCHMARK=1 for the 1 GiB Chromium benchmark")
    def test_browser_sha256_of_one_gib_disk_file(self):
        origin = f"http://127.0.0.1:{self.port}"
        self.register_browser_memory_probe()

        expected_size = 1 << 30
        chunk_size = 4 * 1024 * 1024
        data = random.Random(20261128).randbytes(chunk_size - 8)
        with TemporaryDirectory(prefix="kb-hash-") as directory:
            file = Path(directory) / "hash-fixture.txt"
            with file.open("wb") as target:
                for index in range(expected_size // chunk_size):
                    target.write(index.to_bytes(8, "little"))
                    target.write(data)
            with file.open("rb") as source:
                expected_hash = hashlib.file_digest(source, "sha256").hexdigest()
            command = subprocess.run(
                ["node", str(Path(__file__).with_name("web_pages_browser.mjs"))],
                input=json.dumps({"origin": origin, "manager": self.actor[0], "hashBenchmark": str(file)}),
                text=True, encoding="utf-8", capture_output=True, timeout=85, check=False,
            )
        self.assertEqual(command.returncode, 0, command.stderr)
        result = json.loads(command.stdout)
        self.assertEqual(result["sizeBytes"], expected_size)
        self.assertEqual(result["sha256"], expected_hash)
        self.assertGreater(result["samples"], 2)
        mib = 1024 * 1024
        added = (result["peak"] - result["baseline"]) / mib
        self.assertLess(added, 256, result)
        print(f'HASH_BENCHMARK {result["browserVersion"]} {result["sizeBytes"]} bytes, {result["elapsedMs"]:.0f} ms, '
              f'renderer baseline {result["baseline"] / mib:.1f} MiB, peak {result["peak"] / mib:.1f} MiB, '
              f'delta {added:.1f} MiB, {result["samples"]} samples, SHA-256 {expected_hash}', flush=True)

    @skipUnless(os.environ.get("KB_BROWSER_BINARY"), "set KB_BROWSER_BINARY for the Chromium fixture")
    def test_browser_upload_download_and_append_version(self):
        origin = f"http://127.0.0.1:{self.port}"
        signatures = {}
        originals = [b"original browser payload", b"second browser payload"]

        def sign(key, length, seconds, **options):
            token = uuid4().hex
            signatures[token] = (key, length)
            return {"url": f"{origin}/_fixture/put-object/{token}", "method": "PUT", "headers": {}, "sizeBytes": length}

        @self.app.put("/_fixture/put-object/{token}")
        async def put_object(token: str, request: Request):
            key, expected_size = signatures.pop(token)
            body = await request.body()
            if len(body) != expected_size:
                return Response(status_code=400)
            self.storage.objects[key] = body
            return Response(status_code=200)

        stop = Event()

        def consume_uploads():
            processed = 0
            with psycopg.connect(self.database_url, autocommit=True) as connection:
                worker = OutboxWorker(connection, {UPLOAD_VERIFY: lambda conn, task: verify_upload(conn, task, self.storage)})
                while not stop.is_set():
                    if worker.run_once():
                        processed += 1
                    else:
                        stop.wait(0.10)
            return processed

        with patch.object(self.storage, "sign_put", side_effect=sign), ThreadPoolExecutor(max_workers=1) as executor:
            worker = executor.submit(consume_uploads)
            try:
                command = subprocess.run(
                    ["node", str(Path(__file__).with_name("web_pages_browser.mjs"))],
                    input=json.dumps({"origin": origin, "manager": self.actor[0],
                                      "versions": [body.decode("ascii") for body in originals]}),
                    text=True, encoding="utf-8", capture_output=True, timeout=55, check=False,
                )
            finally:
                stop.set()
            self.assertEqual(command.returncode, 0, command.stderr)
            self.assertEqual(worker.result(timeout=5), 2)
        records = self.db.execute(
            """SELECT v.version_no, b.sha256, i.current_version_id=v.id
               FROM public.kb_item i JOIN public.kb_version v ON v.item_id=i.id
               JOIN public.kb_blob b ON b.id=v.blob_id WHERE i.space_id=%s ORDER BY v.version_no""",
            (self.spaces["A"],),
        ).fetchall()
        self.assertEqual(records, [(index, hashlib.sha256(body).hexdigest(), index == 2)
                                   for index, body in enumerate(originals, start=1)])

    @skipUnless(os.environ.get("KB_BROWSER_BINARY"), "set KB_BROWSER_BINARY for the Chromium fixture")
    def test_browser_retries_and_resumes_multipart_after_reload(self):
        origin = f"http://127.0.0.1:{self.port}"
        signs = []
        attempts = []
        signatures = {}

        def sign(key, length, seconds, *, upload_id, part_number):
            signature = uuid4().hex
            signatures[signature] = (key, part_number, length)
            signs.append(part_number)
            return {"url": f"{origin}/_fixture/put/{signature}", "method": "PUT", "headers": {}, "sizeBytes": length}

        @self.app.put("/_fixture/put/{signature}")
        async def put_part(signature: str, request: Request):
            key, part_number, size = signatures.pop(signature)
            body = await request.body()
            if len(body) != size:
                return Response(status_code=400)
            attempts.append(part_number)
            if attempts == [1, 2]:
                # OSS can receive the bytes even when the browser has no successful receipt.
                self.storage.parts[key][part_number] = body
                return Response(status_code=503)
            if attempts == [1, 2, 2]:
                return Response(status_code=403)
            self.storage.parts[key][part_number] = body
            return Response(headers={"ETag": receipt(part_number, body)["eTag"]})

        with patch.object(self.storage, "sign_put", side_effect=sign):
            command = subprocess.run(
                ["node", str(Path(__file__).with_name("web_pages_browser.mjs"))],
                input=json.dumps({"origin": origin, "manager": self.actor[0], "multipart": PART_SIZE}),
                text=True, encoding="utf-8", capture_output=True, timeout=55, check=False,
            )
        self.assertEqual(command.returncode, 0, command.stderr)
        self.assertEqual(attempts, [1, 2, 2, 2])
        self.assertEqual(signs, attempts)
        uploads = self.db.execute(
            "SELECT id, state FROM public.upload_session WHERE space_id=%s", (self.spaces["A"],),
        ).fetchall()
        self.assertEqual(len(uploads), 1)
        upload, state = uploads[0]
        self.assertEqual(state, "VERIFYING")
        self.assertTrue(self.worker.run_once())
        status = self.status(upload)
        self.assertEqual(status["state"], "COMPLETED")
        expected = b"a" * PART_SIZE + b"b" * 65537
        digest = hashlib.sha256(expected).hexdigest()
        self.assertEqual(self.storage.objects[f"final/uploads/{upload}/{digest}"], expected)
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM public.kb_version WHERE item_id=%s", (status["itemId"],),
        ).fetchone()[0], 1)

    def test_two_accepted_append_sessions_cannot_both_publish_from_same_base(self):
        item = self.new_item()
        base = self.version(item)
        self.db.execute("UPDATE public.kb_item SET allow_manual_write=true WHERE id=%s", (item,))
        uploads = []
        for name in ("a", "b"):
            content = name.encode()
            upload = self.start(content, key=name, targetItemId=str(item), expectedVersionId=str(base))["uploadId"]
            self.storage.objects[f"staging/uploads/{upload}"] = content
            self.finish(upload, key=name)
            uploads.append(upload)
        self.assertTrue(self.worker.run_once())
        self.assertTrue(self.worker.run_once())
        states = [self.status(upload) for upload in uploads]
        self.assertEqual({state["state"] for state in states}, {"COMPLETED", "FAILED"})
        self.assertIn("VERSION_CONFLICT", [state["errorCode"] for state in states])
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.kb_version WHERE item_id=%s", (item,)).fetchone()[0], 2)

    def test_revoked_role_after_admission_prevents_commit(self):
        begun = self.start(b"doc")
        upload = begun["uploadId"]
        self.storage.objects[f"staging/uploads/{upload}"] = b"doc"
        self.finish(upload)
        self.db.execute("DELETE FROM public.kb_space_role WHERE user_id=%s", (self.users["manager"],))
        self.assertTrue(self.worker.run_once())
        self.assertEqual(self.db.execute("SELECT state FROM public.upload_session WHERE id=%s", (upload,)).fetchone()[0], "FAILED")
        self.assertFalse(any(key.startswith("final/") for key in self.storage.objects))

    def test_authorized_import_is_linked_and_stays_pending_until_source_acl(self):
        _, scope, source = self.source()
        run, = self.db.execute(
            "INSERT INTO public.ingest_run (scope_id,kind,trace_id) VALUES (%s,'IMPORT','fixture') RETURNING id", (scope,),
        ).fetchone()
        ingest, = self.db.execute(
            """
            INSERT INTO public.ingest_item (run_id,source_object_id,discovered_key,artifact_kind,source_revision_key,acquisition_mode)
            VALUES (%s,%s,'fixture-key','DOCUMENT','rev-1','AUTHORIZED_EXPORT') RETURNING id
            """, (run, source),
        ).fetchone()
        upload = self.start(b"authorized bytes", importItemId=str(ingest))["uploadId"]
        self.storage.objects[f"staging/uploads/{upload}"] = b"authorized bytes"
        self.finish(upload)
        self.assertTrue(self.worker.run_once())
        status = self.status(upload)
        self.assertEqual(status["state"], "COMPLETED")
        self.assertEqual(self.db.execute(
            """
            SELECT a.state,i.state,i.access_mode,i.source_object_id,v.released_at FROM public.ingest_item a
            JOIN public.kb_item i ON i.id=a.item_id JOIN public.kb_version v ON v.id=a.version_id WHERE a.id=%s
            """, (ingest,),
        ).fetchone(), ("STORED", "PENDING", "SOURCE", source, None))


@skipUnless(os.environ.get("KB_BROWSER_BINARY") and os.environ.get("KB_UPLOAD_1GIB") == "1",
            "set KB_BROWSER_BINARY and KB_UPLOAD_1GIB=1 for the 1 GiB upload and download fixture")
class LargeUploadTests(UploadFixture, TestCase):
    def make_store(self):
        self.temp = Path(self.enterContext(TemporaryDirectory(prefix="kb-upload-1gib-")))
        return DiskMultipartStore(self.temp / "objects")

    def test_one_gib_upload_publish_download_and_range_resume(self):
        self.storage.origin = origin = f"http://127.0.0.1:{self.port}"
        self.register_browser_memory_probe()
        file = self.temp / "local-upload-1gib.txt"
        part_count = 128
        failure_part = part_count // 2 + 1
        size = part_count * PART_SIZE
        self.assertEqual(size, 1 << 30)
        sample = b"Songcheng local multipart upload fixture\n"
        body = (sample * (PART_SIZE // len(sample) + 1))[:PART_SIZE - 5]
        with file.open("wb") as output:
            for number in range(1, part_count + 1):
                output.write(f"{number:04d}\n".encode("ascii"))
                output.write(body)
        with file.open("rb") as source:
            expected_sha = hashlib.file_digest(source, "sha256").hexdigest()
        self.assertEqual(expected_sha, "f3e9723d70bcc7450faa8a79c936757169c03472888eb50c795deef53fead027")
        del body

        attempts = []

        @self.app.put("/_fixture/put/{signature}")
        async def put_part(signature: str, request: Request):
            key, part_number, length = self.storage.signatures.pop(signature)
            attempts.append(part_number)
            failure_attempt = attempts.count(failure_part)
            if part_number == failure_part and failure_attempt == 2:
                async for _ in request.stream():
                    pass
                return Response(status_code=403)
            etag = await self.storage.write_part(key, part_number, length, request.stream())
            if part_number == failure_part and failure_attempt == 1:
                return Response(status_code=503)
            return Response(headers={"ETag": etag})

        stop = Event()

        def run_worker():
            with psycopg.connect(self.database_url, autocommit=True) as connection:
                worker = OutboxWorker(connection, {UPLOAD_VERIFY: lambda conn, task: verify_upload(conn, task, self.storage)})
                while not stop.is_set():
                    if worker.run_once():
                        return True
                    stop.wait(0.15)
            return False

        with ThreadPoolExecutor(max_workers=1) as executor:
            worker = executor.submit(run_worker)
            try:
                command = subprocess.run(
                    ["node", str(Path(__file__).with_name("web_pages_browser.mjs"))],
                    input=json.dumps({"origin": origin, "manager": self.actor[0], "multipart": PART_SIZE,
                                      "multipartFile": str(file)}),
                    text=True, encoding="utf-8", capture_output=True, timeout=250, check=False,
                )
            finally:
                stop.set()
            self.assertEqual(command.returncode, 0, command.stderr)
            self.assertTrue(worker.result(timeout=10))
        result = json.loads(command.stdout)
        self.assertEqual(attempts, [*range(1, failure_part), failure_part, failure_part, *range(failure_part, part_count + 1)])
        self.assertEqual(self.storage.signed_parts, attempts)
        sessions = self.db.execute(
            "SELECT id, state, declared_size_bytes, declared_sha256, result_version_id FROM public.upload_session WHERE space_id=%s",
            (self.spaces["A"],),
        ).fetchall()
        self.assertEqual(len(sessions), 1)
        upload, state, declared_size, declared_sha, version = sessions[0]
        self.assertEqual((state, declared_size, declared_sha), ("COMPLETED", size, expected_sha))
        key = f"final/uploads/{upload}/{expected_sha}"
        versions = self.db.execute(
            """SELECT v.id, b.object_key, b.size_bytes, b.sha256 FROM public.kb_version v
               JOIN public.kb_item i ON i.id=v.item_id JOIN public.kb_blob b ON b.id=v.blob_id WHERE i.space_id=%s""",
            (self.spaces["A"],),
        ).fetchall()
        self.assertEqual(versions, [(version, key, size, expected_sha)])
        final = self.storage.root / key
        self.assertEqual(final.stat().st_size, size)
        with final.open("rb") as source:
            self.assertEqual(hashlib.file_digest(source, "sha256").hexdigest(), expected_sha)
        self.assertEqual(self.db.execute(
            "SELECT result,version_id FROM public.audit_event WHERE resource_id=%s AND action='UPLOAD_VERIFY'", (upload,),
        ).fetchall(), [("SUCCESS", version)])
        published = self.status(upload)
        self.assertEqual(published["versionId"], str(version))
        self.assertGreater(result["samples"], 2)
        mib = 1024 * 1024
        print(f'UPLOAD_1GIB {result["browserVersion"]} {size} bytes, {result["elapsedMs"]:.0f} ms, '
              f'renderer baseline {result["baseline"] / mib:.1f} MiB, peak {result["peak"] / mib:.1f} MiB, '
              f'backend baseline {result["backendBaseline"] / mib:.1f} MiB, peak {result["backendPeak"] / mib:.1f} MiB, '
              f'{result["samples"]} samples, {len(attempts)} PUTs, SHA-256 {expected_sha}', flush=True)
        self.check_downloads(published, key, size, expected_sha)

    def check_downloads(self, published, key, size, expected_sha):
        route = f'/api/v1/items/{published["itemId"]}/versions/{published["versionId"]}/download'
        interruption = size // 2 + 12345
        expected_reads = {"full": [(key, None)], "resume": [(key, None), (key, f"bytes={interruption}-{size - 1}")]}
        for mode, offset in (("full", None), ("resume", interruption)):
            with self.subTest(download=mode):
                reads = len(self.storage.reads)
                destination = self.temp / f"download-{mode}.txt"
                fixture = {
                    "port": self.port, "route": route, "cookie": f"{SESSION_COOKIE}={self.actor[0]}",
                    "size": size, "sha256": expected_sha, "destination": str(destination), "resumeAt": offset,
                    "backendPid": os.getpid(),
                }
                command = subprocess.run(
                    [sys.executable, str(Path(__file__).with_name("download_disk_client.py"))],
                    input=json.dumps(fixture), text=True, encoding="utf-8", capture_output=True, timeout=120, check=False,
                )
                self.assertEqual(command.returncode, 0, command.stderr)
                result = json.loads(command.stdout)
                self.assertGreater(result["samples"], 2)
                self.assertEqual(self.storage.reads[reads:], expected_reads[mode])
                self.assertEqual(destination.stat().st_size, size)
                with destination.open("rb") as source:
                    self.assertEqual(hashlib.file_digest(source, "sha256").hexdigest(), expected_sha)
                mib = 1024 * 1024
                print(f'DOWNLOAD_1GIB {mode} {size} bytes, offset {offset}, {result["elapsedMs"]:.0f} ms, '
                      f'client peak {result["clientPeak"] / mib:.1f} MiB, backend peak {result["backendPeak"] / mib:.1f} MiB, '
                      f'{result["samples"]} samples, SHA-256 {expected_sha}', flush=True)


class OssSigningTests(TestCase):
    def test_alibaba_sdk_aborts_exact_multipart_upload_in_configured_bucket(self):
        client = Mock()
        store = OSSStorage(client, "fixture-upload")
        with self.assertRaisesRegex(StorageError, "OSS_BUCKET_MISMATCH"):
            store.abort_multipart("another-bucket", "staging/uploads/abc", "upload-a")
        store.abort_multipart("fixture-upload", "staging/uploads/abc", "upload-a")
        client.abort_multipart_upload.assert_called_once()
        request, = client.abort_multipart_upload.call_args.args
        self.assertEqual((request.bucket, request.key, request.upload_id), ("fixture-upload", "staging/uploads/abc", "upload-a"))

    def test_alibaba_sdk_presigns_staging_and_parts_with_short_expiry(self):
        env = {"OSS_REGION": "cn-hangzhou", "OSS_BUCKET": "fixture-upload", "OSS_ENDPOINT": "https://oss-cn-hangzhou.aliyuncs.com",
               "OSS_ACCESS_KEY_ID": "fixture-key", "OSS_ACCESS_KEY_SECRET": "fixture-secret"}
        with patch.dict("os.environ", env, clear=True):
            store = OSSStorage.from_env()
            single = store.sign_put("staging/uploads/abc", 123, 60, content_type="text/plain")
            part = store.sign_put("staging/uploads/abc", 321, 60, upload_id="fixture", part_number=2)
        for signed in (single, part):
            query = parse_qs(urlsplit(signed["url"]).query)
            self.assertGreaterEqual(int(query["x-oss-expires"][0]), 59)
            self.assertLessEqual(int(query["x-oss-expires"][0]), 60)
            self.assertTrue(urlsplit(signed["url"]).path.endswith("/staging/uploads/abc"))
            self.assertEqual(signed["method"], "PUT")
        self.assertEqual(single["headers"]["Content-Type"], "text/plain")
        part_query = parse_qs(urlsplit(part["url"]).query)
        self.assertEqual((part_query["partNumber"], part_query["uploadId"]), (["2"], ["fixture"]))
