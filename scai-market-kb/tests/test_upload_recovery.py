"""03 上传断点与重放集成用例：创建、分片传输和完成提交的响应丢失恢复。"""

import hashlib
import unittest
from uuid import uuid4

from app.upload_worker import verify_upload
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available

PART_SIZE = 8 * 1024 * 1024


@unittest.skipUnless(database_available(), SKIP_REASON)
class UploadRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.app = KbTestApp()
        self.app.start()
        self.addCleanup(self.app.stop)
        self.admin = self.app.admin_client()
        self.park = self.app.space_id("park-p")
        self.app.set_space_roles(self.admin, self.app.admin_user_id, {self.park: "SPACE_ADMIN"})
        self.handlers = {"UPLOAD_VERIFY": lambda connection, task: verify_upload(connection, task, self.app.storage)}

    def upload_body(self, data: bytes, name: str = "说明.txt", **extra) -> dict:
        return {
            "spaceId": self.park, "parentId": None, "fileName": name, "contentType": "text/plain",
            "sizeBytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), **extra,
        }

    def query_upload(self, upload_id: str):
        return self.app.query(
            """
            SELECT u.id, u.state, u.error_code, u.result_version_id, u.completion_parts, u.staging_key, u.multipart_id,
                   v.item_id, v.released_at,
                   e.id, e.state, e.attempt_count, e.lease_revision, e.error_code, e.trace_id,
                   (SELECT count(*) FROM audit_event a
                     WHERE a.resource_id = u.id AND a.action = 'UPLOAD_VERIFY' AND a.result = 'SUCCESS')
            FROM upload_session u
            LEFT JOIN kb_version v ON v.id = u.result_version_id
            LEFT JOIN outbox_event e ON e.dedupe_key = 'upload:' || u.id::text
            WHERE u.id = %s
            """,
            (upload_id,),
        )

    def test_create_complete_replay_creates_single_version(self):
        data = "hello kb upload single".encode("utf-8")
        body = self.upload_body(data)
        key = str(uuid4())
        first = self.admin.idempotent("POST", "/api/v1/uploads", body, key=key)
        self.assertEqual(first.status, 201, first.body)
        upload_id = first.data["uploadId"]
        self.assertEqual(first.data["mode"], "SINGLE")
        self.assertIn("upload", first.data)
        # 第一次成功响应丢失后原样重提：同一会话、同一结果。
        replay = self.admin.idempotent("POST", "/api/v1/uploads", body, key=key)
        self.assertEqual(replay.status, 201, replay.body)
        self.assertEqual(replay.data["uploadId"], upload_id)
        self.assertEqual(replay.body["traceId"], first.body["traceId"])
        sessions = self.app.query(
            "SELECT count(*) FROM upload_session WHERE user_id=%s", (self.admin.user_id,),
        )[0][0]
        self.assertEqual(sessions, 1)

        self.app.storage.write_staging(f"staging/uploads/{upload_id}", data)
        complete_key = str(uuid4())
        complete_body = {"parts": []}
        completed = self.admin.idempotent(
            "POST", f"/api/v1/uploads/{upload_id}/complete", complete_body, key=complete_key,
        )
        self.assertEqual(completed.status, 202, completed.body)
        replay_complete = self.admin.idempotent(
            "POST", f"/api/v1/uploads/{upload_id}/complete", complete_body, key=complete_key,
        )
        self.assertEqual(replay_complete.status, 202, replay_complete.body)
        self.assertEqual(replay_complete.body["traceId"], completed.body["traceId"])
        events = self.app.query(
            "SELECT count(*) FROM outbox_event WHERE dedupe_key=%s", (f"upload:{upload_id}",),
        )[0][0]
        self.assertEqual(events, 1)

        steps = self.app.run_worker(self.handlers)
        self.assertGreaterEqual(steps, 1)
        status = self.admin.get(f"/api/v1/uploads/{upload_id}")
        self.assertEqual(status.status, 200, status.body)
        self.assertEqual(status.data["state"], "COMPLETED")
        self.assertEqual(status.data["errorCode"], None)
        self.assertIn("itemId", status.data)
        self.assertIn("versionId", status.data)

        row = self.query_upload(upload_id)
        self.assertEqual(len(row), 1)
        (_id, upload_state, upload_error, version_id, _parts, _key, _multipart, item_id, released_at,
         event_id, event_state, _attempts, _lease, event_error, _trace, success_count) = row[0]
        self.assertEqual(upload_state, "COMPLETED")
        self.assertIsNone(upload_error)
        self.assertIsNotNone(version_id)
        self.assertIsNotNone(item_id)
        self.assertIsNotNone(released_at)
        self.assertEqual(event_state, "COMPLETED")
        self.assertEqual(success_count, 1)
        version_count = self.app.query("SELECT count(*) FROM kb_version WHERE item_id=%s", (item_id,))[0][0]
        self.assertEqual(version_count, 1)
        blob = self.app.query(
            "SELECT b.sha256, b.size_bytes FROM kb_version v JOIN kb_blob b ON b.id=v.blob_id WHERE v.id=%s",
            (version_id,),
        )[0]
        self.assertEqual(blob, (hashlib.sha256(data).hexdigest(), len(data)))

    def test_multipart_partial_upload_resume_and_manifest_validation(self):
        size = PART_SIZE + 1
        data = b"a" * size
        body = self.upload_body(data, "大文件.txt")
        created = self.admin.idempotent("POST", "/api/v1/uploads", body, key=str(uuid4()))
        self.assertEqual(created.status, 201, created.body)
        upload_id = created.data["uploadId"]
        self.assertEqual(created.data["mode"], "MULTIPART")
        self.assertEqual(created.data["partSize"], PART_SIZE)
        self.assertEqual(created.data["partCount"], 2)
        path = f"/api/v1/uploads/{upload_id}"

        # 缺失 ETag 的回执被接口校验拒绝。
        bad_tag = self.admin.post(f"{path}/complete", {"parts": [{"partNumber": 1, "eTag": "not-an-etag"}]})
        self.assertEqual(bad_tag.status, 400)
        # 分片清单不完整时不能进入校验。
        missing_part = self.admin.post(f"{path}/complete", {"parts": [{"partNumber": 1, "eTag": "a" * 32}]})
        self.assertEqual(missing_part.status, 400)
        self.assertEqual(missing_part.error["code"], "INVALID_ARGUMENT")

        signatures = self.admin.post(f"{path}/parts", {"partNumbers": [1, 2]})
        self.assertEqual(signatures.status, 200, signatures.body)
        self.assertEqual([part["partNumber"] for part in signatures.data["parts"]], [1, 2])
        staging_key, multipart_id = self.app.query(
            "SELECT staging_key, multipart_id FROM upload_session WHERE id=%s", (upload_id,),
        )[0]

        # 仅上传第一片后模拟中断；恢复时只为缺失的第二片重新签名。
        first_part = data[:PART_SIZE]
        self.app.storage.part_objects[(staging_key, multipart_id, 1)] = first_part
        etag1 = hashlib.md5(first_part).hexdigest()
        second_signature = self.admin.post(f"{path}/parts", {"partNumbers": [2]})
        self.assertEqual(second_signature.status, 200, second_signature.body)
        self.assertEqual([part["partNumber"] for part in second_signature.data["parts"]], [2])
        second_part = data[PART_SIZE:]
        self.app.storage.part_objects[(staging_key, multipart_id, 2)] = second_part
        etag2 = hashlib.md5(second_part).hexdigest()

        manifest = {"parts": [{"partNumber": 1, "eTag": etag1}, {"partNumber": 2, "eTag": etag2}]}
        complete_key = str(uuid4())
        first = self.admin.idempotent("POST", f"{path}/complete", manifest, key=complete_key)
        self.assertEqual(first.status, 202, first.body)
        replay = self.admin.idempotent("POST", f"{path}/complete", manifest, key=complete_key)
        self.assertEqual(replay.status, 202, replay.body)
        self.assertEqual(replay.body["traceId"], first.body["traceId"])

        self.app.run_worker(self.handlers)
        status = self.admin.get(path)
        self.assertEqual(status.data["state"], "COMPLETED", status.body)
        row = self.query_upload(upload_id)
        (_id, upload_state, _error, version_id, _parts, _s_key, _mp, item_id, _released,
         _event, event_state, _attempts, _lease, _event_error, _trace, success_count) = row[0]
        self.assertEqual(upload_state, "COMPLETED")
        self.assertEqual(event_state, "COMPLETED")
        self.assertEqual(success_count, 1)
        storage_rows = self.app.query("SELECT count(*) FROM upload_session WHERE user_id=%s",
                                      (self.admin.user_id,))[0][0]
        self.assertEqual(storage_rows, 1)
        version_count = self.app.query("SELECT count(*) FROM kb_version WHERE item_id=%s", (item_id,))[0][0]
        self.assertEqual(version_count, 1)
        blob = self.app.query(
            "SELECT b.sha256, b.size_bytes FROM kb_version v JOIN kb_blob b ON b.id=v.blob_id WHERE v.id=%s",
            (version_id,),
        )[0]
        self.assertEqual(blob, (hashlib.sha256(data).hexdigest(), size))

    def test_size_and_json_limits_do_not_create_sessions(self):
        before = self.app.query("SELECT count(*) FROM upload_session")[0][0]
        huge_json = self.upload_body(b"{}", "data.json", )
        huge_json["contentType"] = "application/json"
        huge_json["sizeBytes"] = 16 * 1024 * 1024 + 1
        response = self.admin.idempotent("POST", "/api/v1/uploads", huge_json, key=str(uuid4()))
        self.assertEqual(response.status, 400, response.body)
        self.assertEqual(response.error["code"], "INVALID_ARGUMENT")

        too_big = self.upload_body(b"x")
        too_big["sizeBytes"] = 1024 * 1024 * 1024 + 1
        response = self.admin.idempotent("POST", "/api/v1/uploads", too_big, key=str(uuid4()))
        self.assertEqual(response.status, 400, response.body)
        self.assertEqual(response.error["code"], "INVALID_ARGUMENT")
        after = self.app.query("SELECT count(*) FROM upload_session")[0][0]
        self.assertEqual(after, before)

    def test_changed_base_version_does_not_create_extra_version(self):
        first_data = b"version one"
        first = self.admin.idempotent("POST", "/api/v1/uploads", self.upload_body(first_data, "v1.txt"),
                                      key=str(uuid4()))
        self.assertEqual(first.status, 201, first.body)
        upload1 = first.data["uploadId"]
        self.app.storage.write_staging(f"staging/uploads/{upload1}", first_data)
        self.assertEqual(self.admin.idempotent(
            "POST", f"/api/v1/uploads/{upload1}/complete", {"parts": []}, key=str(uuid4()),
        ).status, 202)
        self.app.run_worker(self.handlers)
        done = self.admin.get(f"/api/v1/uploads/{upload1}")
        self.assertEqual(done.data["state"], "COMPLETED", done.body)
        item_id = done.data["itemId"]
        base_version = done.data["versionId"]

        def start_append(data: bytes, name: str) -> str:
            body = self.upload_body(
                data, name, targetItemId=item_id, expectedVersionId=base_version,
            )
            response = self.admin.idempotent("POST", "/api/v1/uploads", body, key=str(uuid4()))
            self.assertEqual(response.status, 201, response.body)
            upload_id = response.data["uploadId"]
            self.app.storage.write_staging(f"staging/uploads/{upload_id}", data)
            completed = self.admin.idempotent(
                "POST", f"/api/v1/uploads/{upload_id}/complete", {"parts": []}, key=str(uuid4()),
            )
            self.assertEqual(completed.status, 202, completed.body)
            return upload_id

        upload_a = start_append(b"append a", "a.txt")
        upload_b = start_append(b"append b", "b.txt")
        self.app.run_worker(self.handlers)
        status_a = self.admin.get(f"/api/v1/uploads/{upload_a}")
        status_b = self.admin.get(f"/api/v1/uploads/{upload_b}")
        self.assertEqual(status_a.data["state"], "COMPLETED", status_a.body)
        self.assertEqual(status_b.data["state"], "FAILED", status_b.body)
        self.assertEqual(status_b.data["errorCode"], "VERSION_CONFLICT")
        versions = self.app.query(
            "SELECT count(*) FROM kb_version WHERE item_id=%s", (item_id,),
        )[0][0]
        self.assertEqual(versions, 2)
        rows = self.query_upload(upload_b)
        self.assertEqual(rows[0][1], "FAILED")
        self.assertEqual(rows[0][2], "VERSION_CONFLICT")
        self.assertEqual(rows[0][15], 0)


if __name__ == "__main__":
    unittest.main()
