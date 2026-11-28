import hashlib
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg

from app.ingest import ARCHIVE, DISCOVER, discover_page
from app.ingest_archive import archive_item
from app.ingest_ops import reconcile_pending
from app.outbox import RetryableTaskError
from app.source_contract import Artifact, CapturePage, FileInfo
from app.source_schedule import Schedule, ScheduleError, enqueue_scheduled
from app.upload_worker import verify_upload
from app.uploads import UPLOAD_VERIFY
from app.web_auth import SESSION_COOKIE
from app.worker import OutboxWorker
from test_source_scopes import SourceFixture
from test_uploads import MemoryStore


DATE = datetime(2026, 5, 15, tzinfo=timezone.utc)


class SourcePages:
    def __init__(self):
        self.pages = {}
        self.artifacts = {}
        self.bytes = {}
        self.retry = Counter()

    def discover(self, scope, start, end, checkpoint):
        return self.pages[checkpoint["position"] if checkpoint else None]

    def refresh(self, scope, key, revision, kind, locator):
        return self.artifacts[key, revision]

    @contextmanager
    def read_file(self, scope, artifact):
        if self.retry[artifact.key] > 0:
            self.retry[artifact.key] -= 1
            raise RetryableTaskError("INGEST_SOURCE_READ_INTERRUPTED")
        yield iter([self.bytes[artifact.key]])


class IngestFixture(SourceFixture):
    def setUp(self):
        self.storage = MemoryStore()
        with patch("app.main.OSSStorage.from_env", return_value=self.storage):
            super().setUp()
        self.system = self.login_as(self.employee_id)
        self.manager = self.login_as("manager")

    def clean_database(self):
        scopes = self.db.execute("SELECT id FROM public.source_scope WHERE connection_id=ANY(%s::uuid[])", (self.connections,)).fetchall()
        values = [scope for (scope,) in scopes]
        runs = [run for (run,) in self.db.execute("SELECT id FROM public.ingest_run WHERE scope_id=ANY(%s::uuid[])", (values,)).fetchall()]
        records = [key for (key,) in self.db.execute("SELECT id FROM public.ingest_item WHERE run_id=ANY(%s::uuid[])", (runs,)).fetchall()]
        uploads = [key for (key,) in self.db.execute("SELECT id FROM public.upload_session WHERE import_item_id=ANY(%s::uuid[])", (records,)).fetchall()]
        self.db.execute("DELETE FROM public.outbox_event WHERE aggregate_id=ANY(%s::uuid[])", (uploads,))
        self.db.execute("DELETE FROM public.upload_session WHERE id=ANY(%s::uuid[])", (uploads,))
        blobs = self.db.execute(
            """SELECT DISTINCT v.blob_id FROM public.kb_version v JOIN public.kb_item i ON i.id=v.item_id
               JOIN public.source_object o ON o.id=i.source_object_id WHERE o.scope_id=ANY(%s::uuid[]) AND v.blob_id IS NOT NULL""", (values,),
        ).fetchall()
        new_items = self.db.execute("""SELECT i.id FROM public.kb_item i JOIN public.source_object s ON i.source_object_id=s.id
                                       WHERE s.scope_id=ANY(%s::uuid[])""", (values,)).fetchall()
        self.items.extend(item for (item,) in new_items if item not in self.items)
        self.db.execute("DELETE FROM public.outbox_event WHERE aggregate_id=ANY(%s::uuid[])", (runs + records,))
        self.db.execute("DELETE FROM public.audit_event WHERE resource_id=ANY(%s::uuid[])", (runs + records,))
        self.db.execute("DELETE FROM public.ingest_item WHERE id=ANY(%s::uuid[])", (records,))
        self.db.execute("DELETE FROM public.ingest_run WHERE id=ANY(%s::uuid[])", (runs,))
        super().clean_database()
        self.db.execute("DELETE FROM public.kb_blob WHERE id=ANY(%s::uuid[])", ([blob for (blob,) in blobs],))


class IngestTests(IngestFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        source = self.connection(self.system)
        self.selector = "fixture-document-folder"
        spec = self.scope_spec(kind="DOCUMENT_FOLDER", ids=[self.selector])
        status, _, body = self.mutate("POST", f"/api/v1/admin/sources/{source}/scopes", spec, self.system)
        self.assertEqual(status, 201, body)
        self.scope = UUID(body["data"]["id"])
        self.adapter = SourcePages()
        self.adapters = {"DINGTALK": self.adapter}
        self.discovery = OutboxWorker(self.db, {DISCOVER: lambda conn, task: discover_page(conn, task, self.adapters)})
        self.archive = OutboxWorker(self.db, {ARCHIVE: lambda conn, task: archive_item(conn, task, self.adapters, self.storage)})

    def test_scheduled_scope_resumes_from_committed_boundary_and_avoids_duplicate_runs(self):
        from psycopg.types.json import Jsonb

        self.db.execute("UPDATE public.source_scope SET cursor=%s WHERE id=%s",
                        (Jsonb({"complete": True, "through": DATE.isoformat()}), self.scope))
        schedule = Schedule(scope_id=self.scope, first_from=DATE - timedelta(hours=1), window_seconds=300)
        state, identity = enqueue_scheduled(self.db, schedule, "fixture-schedule")
        self.assertEqual(state, "QUEUED")
        self.assertEqual(enqueue_scheduled(self.db, schedule, "fixture-schedule-replay"), ("RUNNING", None))
        self.assertEqual(self.db.execute("SELECT window_start,window_end,requested_by FROM public.ingest_run WHERE id=%s", (identity,)).fetchone(),
                         (DATE, DATE + timedelta(minutes=5), None))
        self.assertEqual(self.db.execute("SELECT action FROM public.audit_event WHERE resource_id=%s", (identity,)).fetchone(),
                         ("INGEST_SCHEDULE_ENQUEUE",))
        with self.assertRaisesRegex(ScheduleError, "START_OUTSIDE_APPROVAL"):
            enqueue_scheduled(self.db, schedule.model_copy(update={"first_from": DATE - timedelta(days=9000)}), "fixture-invalid-schedule")

    def artifact(self, key, revision="1", *, declared=None, received=None, state="AVAILABLE", reason=None):
        file = None
        if declared is not None:
            file = FileInfo(len(declared), hashlib.sha256(declared).hexdigest(), "text/plain", {"fileId": key})
            self.adapter.bytes[key] = received if received is not None else declared
        entry = Artifact(key, revision, "DOCUMENT", self.selector, DATE, f"测试 {key}", state, {"documentId": key},
                         body="档案正文" if file is None else None, file=file, reason=reason)
        self.adapter.artifacts[key, revision] = entry
        return entry

    def start_run(self, *, kind="INCREMENTAL", actor=None, **override):
        spec = {"kind": kind, "from": "2026-05-01T00:00:00Z", "to": "2026-05-20T00:00:00Z", **override}
        return self.mutate("POST", f"/api/v1/admin/scopes/{self.scope}/runs", spec, actor or self.system)

    def data(self, run, actor=None):
        status, _, payload = self.request("GET", f"/api/v1/admin/runs/{run}", cookies={SESSION_COOKIE: (actor or self.system)[0]})
        self.assertEqual(status, 200, payload)
        return payload["data"]

    def test_incremental_persists_pending_items_and_retries_before_storage(self):
        ready = self.artifact("present", declared=b"actual archive bytes")
        waiting = self.artifact("late-minutes", state="WAITING_SOURCE", reason="PROVIDER_FILE_NOT_READY")
        wrong = self.artifact("hash-mismatch", declared=b"correct", received=b"invalid")
        self.adapter.retry[ready.key] = 1
        self.adapter.pages = {None: CapturePage((ready, waiting), {"position": "next"}, more=True),
                              "next": CapturePage((wrong,), {"position": "complete"})}
        status, _, response = self.start_run()
        self.assertEqual(status, 202, response)
        run = response["data"]["runId"]
        self.assertTrue(self.discovery.run_once())
        self.assertEqual(self.data(run)["cursorAfter"], {"position": "next"})
        self.assertEqual(self.db.execute("SELECT cursor FROM public.source_scope WHERE id=%s", (self.scope,)).fetchone()[0], None)
        self.assertTrue(self.discovery.run_once())
        self.assertEqual(self.db.execute("SELECT cursor FROM public.source_scope WHERE id=%s", (self.scope,)).fetchone()[0], {"position": "complete"})
        self.assertEqual(self.data(run)["counts"], {"PENDING": 2, "WAITING_SOURCE": 1})
        self.assertNotIn("cursorAfter", self.data(run, self.manager))
        self.assertTrue(self.archive.run_once())
        self.assertTrue(self.archive.run_once())
        retry, reason = self.db.execute(
            "SELECT id,error_code FROM public.outbox_event WHERE event_type=%s AND state='QUEUED' AND payload->>'runId'=%s", (ARCHIVE, run),
        ).fetchone()
        self.assertEqual(reason, "INGEST_SOURCE_READ_INTERRUPTED")
        self.db.execute("UPDATE public.outbox_event SET next_run_at=clock_timestamp() WHERE id=%s", (retry,))
        self.assertTrue(self.archive.run_once())
        records = self.data(run)
        self.assertEqual(records["state"], "NEEDS_ATTENTION")
        self.assertEqual(records["counts"], {"STORED": 1, "FAILED": 1, "WAITING_SOURCE": 1})
        stored = self.db.execute("""SELECT i.state,v.released_at,b.object_key,b.sha256 FROM public.ingest_item a
                                    JOIN public.kb_item i ON i.id=a.item_id JOIN public.kb_version v ON v.id=a.version_id
                                    JOIN public.kb_blob b ON v.blob_id=b.id WHERE a.run_id=%s AND a.state='STORED'""", (run,)).fetchone()
        self.assertEqual(stored[:2], ("PENDING", None))
        self.assertEqual(stored[3], ready.file.sha256)
        saved_key = stored[2]
        self.assertEqual(self.storage.objects[saved_key], b"actual archive bytes")
        self.assertEqual(self.db.execute("SELECT error_code FROM public.ingest_item WHERE run_id=%s AND discovered_key=%s", (run, wrong.key)).fetchone()[0],
                         "UPLOAD_SHA256_MISMATCH")

    def test_database_failure_and_lease_takeover_preserve_cursor_and_version_idempotency(self):
        first, second = self.artifact("same-doc", "1"), self.artifact("same-doc", "2")
        self.adapter.pages = {None: CapturePage((first, second), {"position": "finish"})}
        _, _, response = self.start_run(kind="BACKFILL")
        run = response["data"]["runId"]
        with patch("app.ingest.store_discovery", side_effect=lambda conn, *_: conn.execute("SELECT 1/0")), self.assertRaises(psycopg.errors.DivisionByZero):
            self.discovery.run_once()
        self.assertEqual(self.data(run)["counts"], {})
        self.assertIsNone(self.data(run)["cursorAfter"])
        self.db.execute("UPDATE public.outbox_event SET lease_until=clock_timestamp()-interval '1 second' WHERE aggregate_id=%s", (run,))
        self.assertTrue(self.discovery.run_once())
        self.assertTrue(self.archive.run_once())
        self.assertTrue(self.archive.run_once())
        self.assertEqual(self.data(run)["state"], "COMPLETED")
        self.assertEqual(self.data(run)["counts"], {"STORED": 2})
        self.assertIsNone(self.db.execute("SELECT cursor FROM public.source_scope WHERE id=%s", (self.scope,)).fetchone()[0])
        again = self.start_run(kind="BACKFILL")[2]["data"]["runId"]
        self.assertTrue(self.discovery.run_once())
        self.assertTrue(self.archive.run_once())
        self.assertTrue(self.archive.run_once())
        self.assertEqual(self.data(again)["counts"], {"STORED": 2})
        self.assertEqual(self.db.execute("""SELECT count(*) FROM public.kb_version v JOIN public.kb_item i ON i.id=v.item_id
                                           JOIN public.source_object o ON o.id=i.source_object_id WHERE o.scope_id=%s""", (self.scope,)).fetchone()[0], 2)

    def test_windows_authorization_and_concurrent_run_admission(self):
        self.assertEqual(self.start_run(**{"from": "2025-01-01T00:00:00Z"})[0], 422)
        self.assertEqual(self.start_run(actor=self.manager)[0], 403)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: self.start_run(), range(2)))
        self.assertEqual(sorted(status for status, _, _ in outcomes), [202, 409])
        entry = replace(self.artifact("unapproved"), selector_id="other-folder")
        self.adapter.pages = {None: CapturePage((entry,), {"position": "invalid"})}
        run = next(data["data"]["runId"] for status, _, data in outcomes if status == 202)
        self.assertTrue(self.discovery.run_once())
        self.assertEqual((self.data(run)["state"], self.data(run)["errorCode"]), ("FAILED", "INGEST_ARTIFACT_OUTSIDE_SCOPE"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.source_object WHERE scope_id=%s", (self.scope,)).fetchone()[0], 0)

    def test_recalled_object_cannot_be_restored_by_old_discovery(self):
        original = self.artifact("recall")
        recall = replace(original, state="RECALLED", modified_at=datetime(2026, 5, 16, tzinfo=timezone.utc))
        self.adapter.pages = {None: CapturePage((recall,), {"position": "r"}), "r": CapturePage((original,), {"position": "old"})}
        self.start_run()
        self.assertTrue(self.discovery.run_once())
        old = self.start_run()[2]["data"]["runId"]
        self.assertTrue(self.discovery.run_once())
        self.assertEqual(self.data(old)["counts"], {"BLOCKED": 1})
        self.assertFalse(self.archive.run_once())
        self.assertEqual(self.db.execute("SELECT source_state FROM public.source_object WHERE scope_id=%s", (self.scope,)).fetchone()[0], "RECALLED")

    def entry(self, source_id, revision, **data):
        return {"sourceId": source_id, "sourceRevision": revision, "selectorId": self.selector, "kind": "DOCUMENT",
                "sourceTime": DATE.isoformat(), "authorizationRef": f"authorized-{revision}", "title": "授权导入", **data}

    def import_entries(self, entries, actor=None):
        return self.mutate("POST", f"/api/v1/admin/scopes/{self.scope}/imports", {"items": entries}, actor or self.manager)

    def test_authorized_text_and_file_versions_are_private_until_approved(self):
        content = b"exported original bytes"
        declared = {"sha256": hashlib.sha256(content).hexdigest(), "sizeBytes": len(content), "contentType": "text/plain"}
        text = self.entry("src-revision", "01", bodyText="园区旧制度")
        file = self.entry("src-revision", "02", file=declared)
        denied = self.import_entries([text, file], self.system)
        self.assertEqual(denied[0], 404)
        status, _, registered = self.import_entries([text, file])
        self.assertEqual(status, 202, registered)
        run = registered["data"]["runId"]
        old, waiting = registered["data"]["items"]
        self.assertEqual((old["state"], waiting["state"]), ("STORED", "PENDING"))
        payload = {"spaceId": str(self.spaces["A"]), "fileName": "导出件.txt", "importItemId": waiting["importItemId"], **declared}
        wrong = self.mutate("POST", "/api/v1/uploads", {**payload, "sha256": "a" * 64}, self.manager)
        self.assertEqual(wrong[0], 422)
        status, _, signed = self.mutate("POST", "/api/v1/uploads", payload, self.manager)
        self.assertEqual(status, 201, signed)
        upload = signed["data"]["uploadId"]
        self.storage.objects[f"staging/uploads/{upload}"] = content
        self.assertEqual(self.mutate("POST", f"/api/v1/uploads/{upload}/complete", {}, self.manager)[0], 202)
        worker = OutboxWorker(self.db, {UPLOAD_VERIFY: lambda conn, task: verify_upload(conn, task, self.storage)})
        self.assertTrue(worker.run_once())
        state = self.data(run)
        self.assertEqual((state["state"], state["counts"]), ("COMPLETED", {"STORED": 2}))
        rows = self.db.execute("SELECT item_id,version_id FROM public.ingest_item WHERE run_id=%s ORDER BY source_revision_key", (run,)).fetchall()
        self.assertEqual(rows[0][0], rows[1][0])
        self.assertEqual(self.db.execute("SELECT sha256 FROM public.kb_blob b JOIN public.kb_version v ON v.blob_id=b.id WHERE v.id=%s",
                                         (rows[1][1],)).fetchone()[0], declared["sha256"])
        item_id, v1, v2 = rows[0][0], rows[0][1], rows[1][1]
        path = f"/api/v1/items/{item_id}"
        reader = self.login_as("reader")
        self.assertEqual(self.request("GET", path, cookies={SESSION_COOKIE: reader[0]})[0], 404)
        self.assertEqual(self.request("GET", path, cookies={SESSION_COOKIE: self.manager[0]})[0], 404)
        config = self.connections[0]
        for key in ("reader", "manager"):
            self.db.execute("""INSERT INTO public.source_user_link (connection_id,external_user_key,user_id,state,verification_ref,verified_at)
                               VALUES (%s,%s,%s,'VERIFIED','verified source identity',clock_timestamp())""", (config, key, self.users[key]))
        checked = datetime.now(timezone.utc) - timedelta(seconds=1)
        snapshot = {"authorizationRef": "reviewed source snapshot", "checkedAt": checked.isoformat(),
                    "validUntil": (checked + timedelta(seconds=120)).isoformat(), "versions": [
                        {"versionId": str(v1), "grants": [{"externalUserKey": "reader", "actions": ["VIEW", "PREVIEW"]}]},
                        {"versionId": str(v2), "grants": [{"externalUserKey": "manager", "actions": ["VIEW", "PREVIEW", "DOWNLOAD"]}]},
                    ]}
        revision = self.db.execute("SELECT revision FROM public.kb_item WHERE id=%s", (item_id,)).fetchone()[0]
        status, _, applied = self.request("PUT", f"{path}/source-acl", cookies={SESSION_COOKIE: self.manager[0]}, csrf=self.manager[1],
                                          headers={"If-Match": str(revision), "Idempotency-Key": uuid4().hex}, payload=snapshot)
        self.assertEqual(status, 200, applied)
        for actor, visible, hidden in ((reader, v1, v2), (self.manager, v2, v1)):
            cookies = {SESSION_COOKIE: actor[0]}
            self.assertEqual(self.request("GET", path, cookies=cookies)[2]["data"]["defaultVersionId"], str(visible))
            self.assertEqual(self.request("GET", f"{path}/versions/{hidden}", cookies=cookies)[0], 404)
        self.db.execute("UPDATE public.source_user_link SET state='REVOKED' WHERE user_id=%s", (self.users["reader"],))
        self.assertEqual(self.request("GET", path, cookies={SESSION_COOKIE: reader[0]})[0], 404)

    def test_exhausted_background_attempt_is_reconciled_and_retry_is_scoped(self):
        entry = self.artifact("retry-export", declared=b"stable authorized bytes")
        self.adapter.retry[entry.key] = 1
        self.adapter.pages = {None: CapturePage((entry,), {"position": "finished"})}
        run = self.start_run()[2]["data"]["runId"]
        one_try = OutboxWorker(self.db, {ARCHIVE: lambda conn, task: archive_item(conn, task, self.adapters, self.storage)}, max_attempts=1)
        self.assertTrue(self.discovery.run_once())
        self.assertTrue(one_try.run_once())
        with self.assertLogs("app.ingest_ops", level="WARNING") as logs:
            self.assertEqual(reconcile_pending(self.db)[0], 1)
        self.assertIn(run, logs.output[0])
        status = self.data(run)
        self.assertEqual((status["state"], status["counts"], status["archived"]), ("NEEDS_ATTENTION", {"FAILED": 1}, 0))
        endpoint = f"/api/v1/admin/runs/{run}/items"
        admin = self.request("GET", endpoint, cookies={SESSION_COOKIE: self.system[0]})[2]["data"]["items"][0]
        manager = self.request("GET", endpoint, cookies={SESSION_COOKIE: self.manager[0]})[2]["data"]["items"][0]
        self.assertTrue(admin["canRetry"])
        self.assertNotIn("canRetry", manager)
        self.assertEqual(admin["errorCode"], "INGEST_SOURCE_READ_INTERRUPTED")
        self.assertEqual(self.request("GET", f"/api/v1/admin/runs?spaceId={self.spaces['B']}", cookies={SESSION_COOKIE: self.manager[0]})[0], 403)
        retry = f"/api/v1/admin/runs/{run}/retry"
        params = {"itemIds": [admin["id"]]}
        self.assertEqual(self.mutate("POST", retry, params, self.manager)[0], 403)
        key = uuid4().hex
        code, _, replay = self.mutate("POST", retry, params, self.system, key=key)
        self.assertEqual(code, 202, replay)
        self.assertEqual(self.mutate("POST", retry, params, self.system, key=key)[2], replay)
        self.assertTrue(self.archive.run_once())
        self.assertEqual(self.data(run)["counts"], {"STORED": 1})
        attempts = self.db.execute("SELECT trace_id FROM public.outbox_event WHERE aggregate_id=%s AND event_type=%s ORDER BY created_at",
                                   (admin["id"], ARCHIVE)).fetchall()
        self.assertEqual(attempts, [(status["traceId"],), (replay["traceId"],)])

    def test_import_keeps_unavailable_states_and_rejects_scope_mismatch(self):
        states = ["WAITING_SOURCE", "NOT_GENERATED", "BLOCKED"]
        scoped = [self.entry(f"src-{state}", "1", state=state) for state in states]
        self.assertEqual(self.import_entries([{**scoped[0], "selectorId": "forbidden"}])[0], 422)
        status, _, result = self.import_entries(scoped)
        self.assertEqual(status, 202, result)
        run = result["data"]["runId"]
        self.assertEqual(self.data(run)["counts"], dict.fromkeys(states, 1))
        self.assertEqual([entry["state"] for entry in result["data"]["items"]], states)
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.kb_item i JOIN public.source_object o ON i.source_object_id=o.id WHERE o.scope_id=%s",
                                         (self.scope,)).fetchone()[0], 0)
