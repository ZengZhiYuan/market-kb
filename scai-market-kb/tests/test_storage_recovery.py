"""07 过期暂存清理、共享引用、到期回收与保留策略集成用例。"""

import hashlib
import os
import unittest
from uuid import uuid4

from app.database import connect_database
from app.purge_worker import delete_private_blob, purge_item
from app.upload_cleanup import clean_staging, enqueue_expired_uploads
from app.upload_worker import verify_upload
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available


@unittest.skipUnless(database_available(), SKIP_REASON)
class StorageRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.app = KbTestApp()
        self.app.start()
        self.addCleanup(self.app.stop)
        self.admin = self.app.admin_client()
        self.park = self.app.space_id("park-p")
        self.group = self.app.space_id("group-g")
        self.app.set_space_roles(
            self.admin, self.app.admin_user_id, {self.park: "SPACE_ADMIN", self.group: "SPACE_ADMIN"},
        )
        self.verify_handlers = {
            "UPLOAD_VERIFY": lambda connection, task: verify_upload(connection, task, self.app.storage),
        }
        self.purge_handlers = {
            "PURGE_ITEM": purge_item,
            "DELETE_PRIVATE_BLOB": lambda connection, task: delete_private_blob(connection, task, self.app.storage),
        }

    def raw_session(self, *, state="FAILED", expires_interval="-11 minutes", multipart_id=None,
                    result_version_id=None, error_code=None) -> tuple[str, str]:
        session_id = uuid4()
        staging_key = f"staging/uploads/{session_id}"
        self.app.query(
            """INSERT INTO upload_session (id,user_id,space_id,file_name,declared_content_type,
                   declared_size_bytes,declared_sha256,staging_key,staging_bucket,multipart_id,state,
                   expires_at,result_version_id,trace_id,error_code)
               VALUES (%s,%s,%s,'expired.txt','text/plain',5,%s,%s,%s,%s,%s,
                       clock_timestamp() + %s::interval,%s,%s,%s) RETURNING id""",
            (str(session_id), self.app.admin_user_id, self.park, "a" * 64, staging_key,
             self.app.storage.bucket, multipart_id, state, expires_interval, result_version_id,
             uuid4().hex, error_code),
        )
        return str(session_id), staging_key

    def add_event(self, event_type, aggregate_id, dedupe_key, *, state="QUEUED",
                  next_interval="-1 minute", error_code=None, payload="{}") -> str:
        event_id, = self.app.query(
            """INSERT INTO outbox_event (event_type,aggregate_id,dedupe_key,payload,state,
                   next_run_at,error_code,trace_id)
               VALUES (%s,%s,%s,%s::jsonb,%s,clock_timestamp() + %s::interval,%s,%s) RETURNING id""",
            (event_type, aggregate_id, dedupe_key, payload, state, next_interval, error_code, uuid4().hex),
        )[0]
        return str(event_id)

    def upload_and_verify(self, client, space_id, name, data, **extra) -> dict:
        body = {
            "spaceId": space_id, "parentId": None, "fileName": name, "contentType": "text/plain",
            "sizeBytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), **extra,
        }
        initiated = client.idempotent("POST", "/api/v1/uploads", body, key=str(uuid4()))
        self.assertEqual(initiated.status, 201, initiated.body)
        upload_id = initiated.data["uploadId"]
        self.app.storage.write_staging(f"staging/uploads/{upload_id}", data)
        completed = client.idempotent(
            "POST", f"/api/v1/uploads/{upload_id}/complete", {"parts": []}, key=str(uuid4()),
        )
        self.assertEqual(completed.status, 202, completed.body)
        self.app.run_worker(self.verify_handlers)
        status = client.get(f"/api/v1/uploads/{upload_id}")
        self.assertEqual(status.data["state"], "COMPLETED", status.body)
        return {**status.data, "uploadId": upload_id}

    def trash_item(self, item_id, revision, reason="到期回收用例"):
        response = self.admin.idempotent(
            "POST", f"/api/v1/items/{item_id}/trash", {"reason": reason}, revision=revision, key=str(uuid4()),
        )
        self.assertEqual(response.status, 200, response.body)
        return response

    def test_cleanup_scan_selects_only_eligible_sessions_and_is_idempotent(self):
        # 正常手工上传完成后已有清理事件，扫描不应重复补建。
        normal = self.upload_and_verify(self.admin, self.park, "normal.txt", b"normal cleanup")
        normal_upload = normal["uploadId"]
        self.app.execute(
            "DELETE FROM outbox_event WHERE dedupe_key=%s", (f"upload-cleanup:{normal_upload}",),
        )
        self.app.execute(
            "UPDATE upload_session SET expires_at=clock_timestamp()-interval '11 minutes' WHERE id=%s",
            (normal_upload,),
        )

        created_id, _ = self.raw_session(state="CREATED", expires_interval="-11 minutes")
        failed_id, _ = self.raw_session(state="FAILED", expires_interval="-12 minutes", error_code="X")
        verifying_failed_id, _ = self.raw_session(state="VERIFYING", expires_interval="-13 minutes")
        self.add_event("UPLOAD_VERIFY", verifying_failed_id, f"upload:{verifying_failed_id}", state="FAILED",
                       next_interval="-10 minutes", error_code="UPLOAD_SHA256_MISMATCH")
        # 仍在校验且有有效校验任务：不能清理。
        verifying_active_id, _ = self.raw_session(state="VERIFYING", expires_interval="-14 minutes")
        self.add_event("UPLOAD_VERIFY", verifying_active_id, f"upload:{verifying_active_id}", state="QUEUED",
                       next_interval="1 hour")
        # 已有清理事件：不重复入队。
        existing_id, _ = self.raw_session(state="FAILED", expires_interval="-15 minutes", error_code="X")
        self.add_event("UPLOAD_STAGING_CLEANUP", existing_id, f"upload-cleanup:{existing_id}")

        with connect_database(self.app.database_url, autocommit=True) as connection:
            first = enqueue_expired_uploads(connection, limit=100)
            second = enqueue_expired_uploads(connection, limit=100)
        self.assertEqual(first, 4)
        self.assertEqual(second, 0)

        eligible = {created_id, failed_id, verifying_failed_id, normal_upload}
        for session_id in eligible:
            count = self.app.query(
                "SELECT count(*) FROM outbox_event WHERE dedupe_key=%s", (f"upload-cleanup:{session_id}",),
            )[0][0]
            self.assertEqual(count, 1, session_id)
        # 仍在校验的会话没有清理事件；已有清理事件的会话只保留原有 1 条。
        self.assertEqual(self.app.query(
            "SELECT count(*) FROM outbox_event WHERE dedupe_key=%s", (f"upload-cleanup:{verifying_active_id}",),
        )[0][0], 0)
        self.assertEqual(self.app.query(
            "SELECT count(*) FROM outbox_event WHERE dedupe_key=%s", (f"upload-cleanup:{existing_id}",),
        )[0][0], 1)
        created_state = self.app.query(
            "SELECT state, error_code FROM upload_session WHERE id=%s", (created_id,),
        )[0]
        self.assertEqual(created_state, ("EXPIRED", "UPLOAD_EXPIRED"))
        failed_state = self.app.query(
            "SELECT state FROM upload_session WHERE id=%s", (failed_id,),
        )[0][0]
        self.assertEqual(failed_state, "FAILED")

    def test_cleanup_worker_deletes_only_unreferenced_staging_objects(self):
        storage = self.app.storage
        plain_id, plain_key = self.raw_session(state="FAILED", expires_interval="-11 minutes", error_code="X")
        storage.write_staging(plain_key, b"plain")

        multipart_id, multipart_key = self.raw_session(state="FAILED", expires_interval="-11 minutes", error_code="X")
        mp_upload = storage.start_multipart(multipart_key, "text/plain")
        self.app.execute("UPDATE upload_session SET multipart_id=%s WHERE id=%s", (mp_upload, multipart_id))
        storage.write_staging(multipart_key, b"multipart")

        referenced_id, referenced_key = self.raw_session(state="FAILED", expires_interval="-11 minutes", error_code="X")
        storage.write_staging(referenced_key, b"referenced")
        self.app.query(
            """INSERT INTO kb_blob (bucket,object_key,sha256,size_bytes,content_type)
               VALUES (%s,%s,%s,10,'text/plain') RETURNING id""",
            (storage.bucket, referenced_key, "b" * 64),
        )

        missing_id, missing_key = self.raw_session(state="FAILED", expires_interval="-11 minutes", error_code="X")

        with connect_database(self.app.database_url, autocommit=True) as connection:
            self.assertEqual(enqueue_expired_uploads(connection, limit=100), 4)
        self.app.run_worker(
            {"UPLOAD_STAGING_CLEANUP": lambda connection, task: clean_staging(connection, task, storage)},
            max_steps=50,
        )
        self.assertNotIn((storage.bucket, plain_key), storage.objects)
        self.assertNotIn((storage.bucket, multipart_key), storage.objects)
        self.assertNotIn((multipart_key, mp_upload), storage.multiparts)
        self.assertIn((storage.bucket, referenced_key), storage.objects)
        self.assertNotIn((storage.bucket, missing_key), storage.objects)

        events = {
            str(row[0]): row[1:]
            for row in self.app.query(
                """SELECT aggregate_id, state, error_code FROM outbox_event
                   WHERE event_type='UPLOAD_STAGING_CLEANUP' AND dedupe_key LIKE 'upload-cleanup:%%'""",
            )
        }
        self.assertEqual(events[plain_id], ("COMPLETED", None))
        self.assertEqual(events[multipart_id], ("COMPLETED", None))
        self.assertEqual(events[missing_id], ("COMPLETED", None))
        self.assertEqual(events[referenced_id], ("FAILED", "UPLOAD_CLEANUP_OBJECT_REFERENCED"))
        audits = self.app.query(
            "SELECT resource_id, result, details->>'multipart' FROM audit_event WHERE action='UPLOAD_STAGING_CLEANUP'",
        )
        self.assertEqual(len(audits), 3)
        by_id = {str(row[0]): row[1:] for row in audits}
        self.assertEqual(by_id[multipart_id], ("SUCCESS", "true"))
        self.assertEqual(by_id[plain_id], ("SUCCESS", "false"))
        self.assertNotIn(referenced_id, by_id)

    def test_personal_retention_hold_revision_restore_and_preview_reference(self):
        personal = self.admin.post("/api/v1/me/personal-space")
        self.assertEqual(personal.status, 200, personal.body)
        personal_space = personal.data["id"]

        # 个人资料删除后保留 7 天。
        first = self.upload_and_verify(
            self.admin, personal_space, "personal-1.txt", b"personal purge payload", normalizeName=False,
        )
        trashed = self.trash_item(first["itemId"], first["revision"])
        row = self.app.query(
            """SELECT state, EXTRACT(EPOCH FROM (retain_until - trashed_at))::bigint
               FROM kb_item WHERE id=%s""", (first["itemId"],),
        )[0]
        self.assertEqual(row[0], "TRASHED")
        self.assertAlmostEqual(row[1], 7 * 24 * 3600, delta=10)
        purge_event = self.app.query(
            "SELECT id, state, next_run_at, payload FROM outbox_event WHERE dedupe_key LIKE %s",
            (f"purge:{first['itemId']}:%",),
        )[0]
        self.assertEqual(purge_event[1], "QUEUED")
        self.assertAlmostEqual(
            (purge_event[2] - self.app.query(
                "SELECT retain_until FROM kb_item WHERE id=%s", (first["itemId"],),
            )[0][0]).total_seconds(), 0, delta=2,
        )
        # 在隔离样本上模拟到期并运行回收。
        self.app.execute(
            "UPDATE kb_item SET retain_until=clock_timestamp()-interval '1 minute' WHERE id=%s",
            (first["itemId"],),
        )
        self.app.execute(
            "UPDATE outbox_event SET next_run_at=clock_timestamp()-interval '1 minute' WHERE id=%s",
            (purge_event[0],),
        )
        self.app.run_worker(self.purge_handlers, max_steps=50)
        purged = self.app.query(
            "SELECT state, title FROM kb_item WHERE id=%s", (first["itemId"],),
        )[0]
        self.assertEqual(purged, ("PURGED", "已清理"))
        self.assertEqual(self.app.query(
            "SELECT count(*) FROM kb_blob b WHERE NOT EXISTS (SELECT FROM kb_version v WHERE v.blob_id=b.id)",
        )[0][0], 0)

        # 保留锁阻止回收。
        held = self.upload_and_verify(
            self.admin, personal_space, "held.txt", b"retention hold", normalizeName=False,
        )
        held_trash = self.trash_item(held["itemId"], held["revision"])
        self.app.execute(
            "UPDATE kb_item SET retention_hold=true, retain_until=clock_timestamp()-interval '1 minute' WHERE id=%s",
            (held["itemId"],),
        )
        self.app.execute(
            """UPDATE outbox_event SET next_run_at=clock_timestamp()-interval '1 minute'
               WHERE dedupe_key LIKE %s""", (f"purge:{held['itemId']}:%",),
        )
        self.app.run_worker(self.purge_handlers, max_steps=50)
        held_row = self.app.query(
            "SELECT state FROM kb_item WHERE id=%s", (held["itemId"],),
        )[0][0]
        self.assertEqual(held_row, "TRASHED")
        held_audit = self.app.query(
            """SELECT result, reason_code FROM audit_event
               WHERE resource_id=%s AND action='ITEM_PURGE'""", (held["itemId"],),
        )
        self.assertEqual(held_audit, [("REJECTED", "RETENTION_HOLD")])
        self.assertGreaterEqual(held_trash.data["revision"], 1)

        # 旧修订号的回收事件不能清理已更新数据。
        stale = self.upload_and_verify(
            self.admin, personal_space, "stale.txt", b"stale revision", normalizeName=False,
        )
        self.trash_item(stale["itemId"], stale["revision"])
        self.app.execute(
            "UPDATE kb_item SET retain_until=clock_timestamp()-interval '1 minute' WHERE id=%s",
            (stale["itemId"],),
        )
        self.app.execute(
            "UPDATE outbox_event SET next_run_at=clock_timestamp()-interval '1 minute', payload=jsonb_set(payload,'{revision}','0'::jsonb) "
            "WHERE dedupe_key LIKE %s", (f"purge:{stale['itemId']}:%",),
        )
        self.app.run_worker(self.purge_handlers, max_steps=50)
        stale_state = self.app.query("SELECT state FROM kb_item WHERE id=%s", (stale["itemId"],))[0][0]
        self.assertEqual(stale_state, "TRASHED")
        self.assertEqual(self.app.query(
            """SELECT count(*) FROM audit_event WHERE resource_id=%s AND action='ITEM_PURGE'""",
            (stale["itemId"],),
        )[0][0], 0)

        # 恢复后的资料不会被旧的到期回收事件清理。
        restored_item = self.upload_and_verify(
            self.admin, personal_space, "restored.txt", b"restored payload", normalizeName=False,
        )
        restore_trash = self.trash_item(restored_item["itemId"], restored_item["revision"])
        restored = self.admin.idempotent(
            "POST", f"/api/v1/items/{restored_item['itemId']}/restore", {"reason": "恢复样本"},
            revision=restore_trash.data["revision"], key=str(uuid4()),
        )
        self.assertEqual(restored.status, 200, restored.body)
        self.assertEqual(restored.data["state"], "ACTIVE")
        self.app.execute(
            "UPDATE outbox_event SET next_run_at=clock_timestamp()-interval '1 minute' "
            "WHERE dedupe_key LIKE %s", (f"purge:{restored_item['itemId']}:%",),
        )
        self.app.run_worker(self.purge_handlers, max_steps=50)
        self.assertEqual(self.app.query(
            "SELECT state FROM kb_item WHERE id=%s", (restored_item["itemId"],),
        )[0][0], "ACTIVE")

        # 预览记录仍引用原件时，回收不能删除该对象。
        preview_source = self.upload_and_verify(
            self.admin, personal_space, "preview-source.txt", b"preview referenced bytes", normalizeName=False,
        )
        other = self.upload_and_verify(self.admin, self.park, "other.txt", b"other original")
        source_blob, source_key = self.app.query(
            "SELECT b.id, b.object_key FROM kb_version v JOIN kb_blob b ON b.id=v.blob_id WHERE v.id=%s",
            (preview_source["versionId"],),
        )[0]
        self.app.execute(
            """INSERT INTO kb_preview (version_id,format,part_no,blob_id,state)
               VALUES (%s,'application/pdf',0,%s,'PENDING')""",
            (other["versionId"], source_blob),
        )
        self.trash_item(preview_source["itemId"], preview_source["revision"])
        self.app.execute(
            "UPDATE kb_item SET retain_until=clock_timestamp()-interval '1 minute' WHERE id=%s",
            (preview_source["itemId"],),
        )
        self.app.execute(
            "UPDATE outbox_event SET next_run_at=clock_timestamp()-interval '1 minute' "
            "WHERE dedupe_key LIKE %s", (f"purge:{preview_source['itemId']}:%",),
        )
        self.app.run_worker(self.purge_handlers, max_steps=50)
        self.assertEqual(self.app.query(
            "SELECT state FROM kb_item WHERE id=%s", (preview_source["itemId"],),
        )[0][0], "PURGED")
        self.assertEqual(self.app.query(
            "SELECT count(*) FROM kb_blob WHERE id=%s", (source_blob,),
        )[0][0], 1)
        self.assertIn((self.app.storage.bucket, source_key), self.app.storage.objects)
        self.assertEqual(self.app.query(
            """SELECT count(*) FROM outbox_event WHERE event_type='DELETE_PRIVATE_BLOB'
               AND dedupe_key=%s""", (f"delete-blob:{source_blob}",),
        )[0][0], 0)

        # 企业空间未配置 KB_RETENTION_DAYS 时不能套用个人 7 天规则。
        enterprise = self.upload_and_verify(self.admin, self.park, "enterprise.txt", b"enterprise content")
        enterprise_trash = self.trash_item(enterprise["itemId"], enterprise["revision"])
        enterprise_row = self.app.query(
            "SELECT retain_until FROM kb_item WHERE id=%s", (enterprise["itemId"],),
        )[0][0]
        self.assertIsNone(enterprise_row)
        self.assertEqual(self.app.query(
            """SELECT count(*) FROM outbox_event WHERE event_type='PURGE_ITEM'
               AND aggregate_id=%s""", (enterprise["itemId"],),
        )[0][0], 0)
        self.add_event("PURGE_ITEM", enterprise["itemId"], f"purge:{enterprise['itemId']}:manual",
                       payload='{"revision": %d}' % enterprise_trash.data["revision"])
        self.app.run_worker(self.purge_handlers, max_steps=50)
        self.assertEqual(self.app.query(
            "SELECT state FROM kb_item WHERE id=%s", (enterprise["itemId"],),
        )[0][0], "TRASHED")

    def test_enterprise_retention_days_from_environment(self):
        previous = os.environ.get("KB_RETENTION_DAYS")
        os.environ["KB_RETENTION_DAYS"] = "30"
        try:
            app = KbTestApp()
            app.start()
            self.addCleanup(app.stop)
            admin = app.admin_client()
            park = app.space_id("park-p")
            app.set_space_roles(admin, app.admin_user_id, {park: "SPACE_ADMIN"})
            data = b"enterprise retention thirty"
            body = {
                "spaceId": park, "parentId": None, "fileName": "retention.txt", "contentType": "text/plain",
                "sizeBytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            }
            initiated = admin.idempotent("POST", "/api/v1/uploads", body, key=str(uuid4()))
            upload_id = initiated.data["uploadId"]
            app.storage.write_staging(f"staging/uploads/{upload_id}", data)
            admin.idempotent("POST", f"/api/v1/uploads/{upload_id}/complete", {"parts": []}, key=str(uuid4()))
            app.run_worker({"UPLOAD_VERIFY": lambda c, t: verify_upload(c, t, app.storage)})
            status = admin.get(f"/api/v1/uploads/{upload_id}")
            trashed = admin.idempotent(
                "POST", f"/api/v1/items/{status.data['itemId']}/trash", {"reason": "企业保留"},
                revision=status.data["revision"], key=str(uuid4()),
            )
            self.assertEqual(trashed.status, 200, trashed.body)
            seconds = app.query(
                """SELECT EXTRACT(EPOCH FROM (retain_until - trashed_at))::bigint
                   FROM kb_item WHERE id=%s""", (status.data["itemId"],),
            )[0][0]
            self.assertAlmostEqual(seconds, 30 * 24 * 3600, delta=10)
        finally:
            if previous is None:
                os.environ.pop("KB_RETENTION_DAYS", None)
            else:
                os.environ["KB_RETENTION_DAYS"] = previous

    def test_shared_blob_retained_until_last_reference_purged(self):
        previous = os.environ.get("KB_RETENTION_DAYS")
        os.environ["KB_RETENTION_DAYS"] = "1"
        try:
            app = KbTestApp()
            app.start()
            self.addCleanup(app.stop)
            admin = app.admin_client()
            park = app.space_id("park-p")
            group = app.space_id("group-g")
            app.set_space_roles(admin, app.admin_user_id, {park: "SPACE_ADMIN", group: "SPACE_ADMIN"})
            data = b"shared original bytes"
            sha = hashlib.sha256(data).hexdigest()

            def complete(space_id, name):
                body = {
                    "spaceId": space_id, "parentId": None, "fileName": name, "contentType": "text/plain",
                    "sizeBytes": len(data), "sha256": sha,
                }
                initiated = admin.idempotent("POST", "/api/v1/uploads", body, key=str(uuid4()))
                upload_id = initiated.data["uploadId"]
                app.storage.write_staging(f"staging/uploads/{upload_id}", data)
                admin.idempotent("POST", f"/api/v1/uploads/{upload_id}/complete", {"parts": []}, key=str(uuid4()))
                app.run_worker({"UPLOAD_VERIFY": lambda c, t: verify_upload(c, t, app.storage)})
                result = admin.get(f"/api/v1/uploads/{upload_id}")
                self.assertEqual(result.data["state"], "COMPLETED", result.body)
                return result.data

            in_group = complete(group, "shared-g.txt")
            in_park = complete(park, "shared-p.txt")
            versions = app.query(
                """SELECT v.id, v.blob_id, b.object_key FROM kb_version v JOIN kb_blob b ON b.id=v.blob_id
                   WHERE v.id = ANY(%s::uuid[])""",
                ([in_group["versionId"], in_park["versionId"]],),
            )
            self.assertEqual(len(versions), 2)
            self.assertEqual(versions[0][1], versions[1][1])
            blob_id = versions[0][1]
            final_key = versions[0][2]
            self.assertEqual(app.query("SELECT count(*) FROM kb_blob")[0][0], 1)
            self.assertIn((app.storage.bucket, final_key), app.storage.objects)

            group_trash = admin.idempotent(
                "POST", f"/api/v1/items/{in_group['itemId']}/trash", {"reason": "删除集团副本"},
                revision=in_group["revision"], key=str(uuid4()),
            )
            park_trash = admin.idempotent(
                "POST", f"/api/v1/items/{in_park['itemId']}/trash", {"reason": "删除景区副本"},
                revision=in_park["revision"], key=str(uuid4()),
            )
            app.execute(
                "UPDATE kb_item SET retain_until=clock_timestamp()-interval '1 minute' WHERE id=ANY(%s::uuid[])",
                ([in_group["itemId"], in_park["itemId"]],),
            )
            app.execute(
                """UPDATE outbox_event SET next_run_at=clock_timestamp()-interval '1 minute'
                   WHERE event_type='PURGE_ITEM' AND aggregate_id=ANY(%s::uuid[])""",
                ([in_group["itemId"], in_park["itemId"]],),
            )
            app.run_worker({
                "PURGE_ITEM": purge_item,
                "DELETE_PRIVATE_BLOB": lambda c, t: delete_private_blob(c, t, app.storage),
            }, max_steps=50)
            # 两个资料都已清理，但共用对象在最后一个引用消失后才删除。
            self.assertEqual(app.query(
                "SELECT count(*) FROM kb_item WHERE state='PURGED' AND id=ANY(%s::uuid[])",
                ([in_group["itemId"], in_park["itemId"]],),
            )[0][0], 2)
            self.assertEqual(app.query("SELECT count(*) FROM kb_blob WHERE id=%s", (blob_id,))[0][0], 0)
            self.assertNotIn((app.storage.bucket, final_key), app.storage.objects)
            self.assertGreaterEqual(group_trash.data["revision"], 1)
            self.assertGreaterEqual(park_trash.data["revision"], 1)
        finally:
            if previous is None:
                os.environ.pop("KB_RETENTION_DAYS", None)
            else:
                os.environ["KB_RETENTION_DAYS"] = previous


if __name__ == "__main__":
    unittest.main()
