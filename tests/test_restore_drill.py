import hashlib
import os
import shutil
import socket
import subprocess
import unittest
from contextlib import contextmanager
from datetime import timedelta
from http.client import HTTPConnection, IncompleteRead
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.dingtalk import DingTalkClient
from app.ingest import ARCHIVE, DISCOVER, discover_page, store_discovery
from app.ingest_archive import archive_item
from app.ingest_ops import reconcile_pending
from app.main import create_app
from app.migrate import MIGRATIONS_DIRECTORY, load_migrations, migrate
from app.object_storage import StorageError
from app.outbox import RetryableTaskError
from app.pilot_restore import verify_objects
from app.search_index import INDEX_CONTENT, index_content, index_title
from app.source_contract import Artifact, CapturePage, FileInfo
from app.web_auth import SESSION_COOKIE
from app.worker import OutboxWorker
from test_ingest import DATE, IngestFixture
from test_uploads import MemoryStore


SELECTOR = "fixture-recovery-folder"
SNAPSHOT_TABLES = (
    "kb_item", "kb_version", "kb_blob", "kb_space_role", "kb_item_grant", "source_user_link", "auth_session",
    "outbox_event", "audit_event", "source_scope", "ingest_run", "ingest_item", "kb_search_chunk",
)


class RecoverySource:
    def __init__(self):
        self.pages = {}
        self.entries = {}
        self.files = {}
        self.calls = []
        self.interrupted = False
        self.bad_fingerprint = True

    def artifact(self, key, revision, when, content):
        file = FileInfo(len(content), hashlib.sha256(content).hexdigest(), "text/plain", {"fileId": key})
        entry = Artifact(key, revision, "DOCUMENT", SELECTOR, when, key, "AVAILABLE", {"fileId": key}, file=file)
        self.entries[key, revision] = entry
        self.files[key, revision] = content
        return entry

    def discover(self, scope, start, end, checkpoint):
        self.calls.append(checkpoint)
        return self.pages[checkpoint["page"] if checkpoint else None]

    def refresh(self, scope, key, revision, kind, locator):
        return self.entries[key, revision]

    @contextmanager
    def read_file(self, scope, artifact):
        content = self.files[artifact.key, artifact.revision]

        def read():
            if artifact.key == "fingerprint" and self.bad_fingerprint:
                yield b"x" * len(content)
                return
            yield content[:4]
            if artifact.key == "interrupted" and not self.interrupted:
                self.interrupted = True
                raise RetryableTaskError("INGEST_SOURCE_READ_INTERRUPTED")
            yield content[4:]

        yield read()


class RestoreDrillFixture:
    snapshot_tables = SNAPSHOT_TABLES

    def configure_backup(self, admin_dsn):
        container = os.environ["KB_RESTORE_POSTGRES_CONTAINER"]
        self.docker = ["docker", "exec", container]
        self.pg_admin = self.enterContext(psycopg.connect(admin_dsn, autocommit=True, connect_timeout=5))
        self.assertEqual(self.pg_admin.info.host, "127.0.0.1")
        port = self.command(["docker", "port", container, "5432/tcp"])
        self.assertIn(f"127.0.0.1:{self.pg_admin.info.port}", port.splitlines())
        self.restored_db = "kb_drill_target_" + uuid4().hex
        self.create_database(self.restored_db)
        self.restore_url = make_conninfo(admin_dsn, dbname=self.restored_db)

    def create_database(self, name):
        database = sql.Identifier(name)
        self.pg_admin.execute(sql.SQL("CREATE DATABASE {}").format(database))
        self.addCleanup(self.pg_admin.execute, sql.SQL("DROP DATABASE {}").format(database))

    def command(self, argv):
        run = subprocess.run(argv, text=True, encoding="utf-8", capture_output=True, timeout=45, check=False)
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def workers(self, db, storage):
        return (
            OutboxWorker(db, {DISCOVER: lambda conn, task: discover_page(conn, task, self.adapters)}),
            OutboxWorker(db, {ARCHIVE: lambda conn, task: archive_item(conn, task, self.adapters, storage)}),
        )

    def cursor(self, db):
        return db.execute("SELECT cursor FROM public.source_scope WHERE id=%s", (self.scope,)).fetchone()[0]

    def note_audit(self, db, trace, key, action, status, reason=None, *, event=None):
        self.assertTrue(db.execute(
            """SELECT EXISTS(SELECT FROM public.audit_event WHERE trace_id=%s AND resource_id=%s AND action=%s
                             AND result=%s AND reason_code IS NOT DISTINCT FROM %s
                             AND (%s::text IS NULL OR details->>'outboxEventId'=%s))""",
            (trace, key, action, status, reason, str(event) if event else None, str(event) if event else None),
        ).fetchone()[0], (trace, key, action, status, reason, event))

    def download(self, path, actor):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request("GET", path + "/download", headers={"Cookie": f"{SESSION_COOKIE}={actor}"})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def check_gateway_interruption(self, storage, path):
        @contextmanager
        def interrupted_stream(bucket, key, *, byte_range=None):
            def stream():
                yield storage.objects[key][:4]
                raise StorageError("OSS_STREAM_INTERRUPTED", retryable=True)
            yield stream()

        connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
        with patch.object(storage, "open", side_effect=interrupted_stream), self.assertLogs("app.file_gateway", level="ERROR") as log:
            try:
                connection.request("GET", path + "/download", headers={"Cookie": f"{SESSION_COOKIE}={self.reader}"})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                trace = response.headers["X-Trace-Id"]
                with self.assertRaises(IncompleteRead) as broken:
                    response.read()
                self.assertEqual(len(broken.exception.partial), 4)
            finally:
                connection.close()
        self.assertIn(f"trace_id={trace} reason=OSS_STREAM_INTERRUPTED", log.output[0])
        return trace

    def baseline(self, discover, archive, boundary):
        one, two = b"fixture-original-v1", b"fixture-current-v2"
        versions = [self.source.artifact("versions", rev, DATE + timedelta(seconds=index), content)
                    for index, (rev, content) in enumerate((("1", one), ("2", two)))]
        self.source.pages[None] = CapturePage(tuple(versions), {"page": "baseline"})
        run, _ = self.launch(DATE - timedelta(days=1), boundary)
        self.assertTrue(discover.run_once())
        self.assertTrue(archive.run_once())
        self.assertTrue(archive.run_once())
        self.assertEqual(self.details(run)["counts"], {"STORED": 2})
        rows = self.db.execute("SELECT item_id,version_id FROM public.ingest_item WHERE run_id=%s ORDER BY source_revision_key", (run,)).fetchall()
        item = rows[0][0]
        self.assertEqual(rows[1][0], item)
        checked, = self.db.execute("SELECT clock_timestamp()").fetchone()
        self.write_restore_acl(item, {
            "authorizationRef": "recovery-approval",
            "checkedAt": checked.isoformat(),
            "validUntil": (checked + timedelta(seconds=280)).isoformat(),
            "versions": [
                {"versionId": str(version), "grants": [
                    {"externalUserKey": "reader-restored", "actions": ["VIEW", "PREVIEW", "DOWNLOAD"]},
                ]} for _, version in rows
            ],
        })
        self.db.execute("UPDATE public.kb_item SET retention_hold=true WHERE id=%s", (item,))
        indexer = OutboxWorker(self.db, {
            "ITEM_VERSION_STORED": index_title,
            "ITEM_VERSION_RELEASED": index_title,
            INDEX_CONTENT: lambda db, task: index_content(db, task, self.storage),
        })
        for _ in range(6):
            self.assertTrue(indexer.run_once())
        self.assertFalse(indexer.run_once())
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.kb_search_chunk").fetchone(), (2,))
        return item, [(version, content) for (_, version), content in zip(rows, (one, two), strict=True)]

    def table_snapshot(self, db, table):
        query = sql.SQL("SELECT to_jsonb(rows)::text FROM public.{} AS rows ORDER BY 1")
        rows = db.execute(query.format(sql.Identifier(table))).fetchall()
        digest = hashlib.sha256("\n".join(row for (row,) in rows).encode()).hexdigest()
        return len(rows), digest

    def backup_and_restore(self):
        snapshot = {table: self.table_snapshot(self.db, table) for table in self.snapshot_tables}
        archive_name = f"/tmp/{self.source_db}.dump"
        self.addCleanup(self.command, [*self.docker, "rm", "-f", "--", archive_name])
        user = self.pg_admin.info.user
        self.command([*self.docker, "pg_dump", "-U", user, "-d", self.source_db, "-Fc", "--no-owner", "--no-acl", "-f", archive_name])
        listing = self.command([*self.docker, "pg_restore", "--list", archive_name])
        self.assertIn("TABLE DATA public ingest_run", listing)
        storage = MemoryStore()
        with TemporaryDirectory(prefix="kb-restore-objects-") as tmp:
            for key, payload in self.storage.objects.items():
                target = Path(tmp, key)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(payload)
            self.command([*self.docker, "pg_restore", "-U", user, "-d", self.restored_db, "--single-transaction",
                          "--exit-on-error", "--no-owner", "--no-acl", archive_name])
            db = self.enterContext(psycopg.connect(self.restore_url, autocommit=True, connect_timeout=5))
            for (key,) in db.execute("SELECT object_key FROM public.kb_blob"):
                storage.objects[key] = Path(tmp, key).read_bytes()
        for table, expected in snapshot.items():
            with self.subTest(table=table):
                self.assertEqual(self.table_snapshot(db, table), expected)
        return db, storage

    def check_restored_permissions(self, item, version, original):
        path = f"/api/v1/items/{item}/versions/{version}"
        preview, _, _ = self.request_as("GET", path + "/preview", self.other)
        self.assertEqual(preview, 404)

    def exercise_restore(self):
        discover, archive = self.workers(self.db, self.storage)
        boundary = DATE + timedelta(days=1)
        end = boundary + timedelta(days=1)
        item, versions = self.baseline(discover, archive, boundary)
        interrupted = self.source.artifact("interrupted", "1", boundary, b"expected downloaded bytes")
        fingerprint = self.source.artifact("fingerprint", "1", boundary, b"fingerprint original")
        second_page = self.source.artifact("second-page", "1", boundary + timedelta(seconds=1), b"transaction rollback candidate")
        self.source.pages["baseline"] = CapturePage((interrupted, fingerprint), {"page": "first-committed"}, more=True)
        self.source.pages["first-committed"] = CapturePage((second_page,), {"page": "recovered"})
        run, trace = self.launch(boundary, end)
        self.assertTrue(discover.run_once())
        with self.assertLogs("app.worker", level="WARNING") as download_log:
            self.assertTrue(archive.run_once())
        self.assertIn(trace, "\n".join(download_log.output))
        self.assertIn("INGEST_SOURCE_READ_INTERRUPTED", "\n".join(download_log.output))
        self.assertTrue(archive.run_once())

        def fail_after_writing(db, context, scope, entry):
            store_discovery(db, context, scope, entry)
            db.execute("SELECT 1/0")

        with (patch("app.ingest.store_discovery", side_effect=fail_after_writing),
              self.assertLogs("app.worker", level="ERROR") as db_log, self.assertRaises(psycopg.errors.DivisionByZero)):
            discover.run_once()
        evidence = self.details(run)
        self.assertEqual((evidence["traceId"], evidence["cursorBefore"], evidence["cursorAfter"]),
                         (trace, {"page": "baseline"}, {"page": "first-committed"}))
        self.assertEqual(evidence["worker"]["state"], "RUNNING")
        self.assertEqual(self.cursor(self.db), {"page": "baseline"})
        self.assertEqual(evidence["counts"], {"PENDING": 1, "FAILED": 1})
        fault_items = {entry["errorCode"]: entry for entry in self.details(run, "/items")["items"]}
        retrying = fault_items["INGEST_SOURCE_READ_INTERRUPTED"]
        failed = fault_items["UPLOAD_SHA256_MISMATCH"]
        self.assertEqual((retrying["state"], retrying["traceId"]), ("PENDING", trace))
        self.assertTrue(retrying["nextRetryAt"])
        self.assertEqual((failed["state"], failed["phase"], failed["traceId"]), ("FAILED", "VERIFY", trace))
        retry_id, = self.db.execute("SELECT id FROM public.outbox_event WHERE aggregate_id=%s AND state='QUEUED'",
                                    (retrying["id"],)).fetchone()
        lease_id, = self.db.execute("SELECT id FROM public.outbox_event WHERE aggregate_id=%s AND state='RUNNING'", (run,)).fetchone()
        self.assertIn(f"event_id={lease_id} trace_id={trace}", "\n".join(db_log.output))
        self.assertIn("sqlstate=22012", "\n".join(db_log.output))
        self.note_audit(self.db, trace, retrying["id"], "OUTBOX_RETRY", "QUEUED", "INGEST_SOURCE_READ_INTERRUPTED", event=retry_id)
        self.note_audit(self.db, trace, failed["id"], "INGEST_ARCHIVE", "FAILED", "UPLOAD_SHA256_MISMATCH")
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM public.source_object WHERE scope_id=%s AND external_key='second-page'", (self.scope,),
        ).fetchone(), (0,))

        restored, storage = self.backup_and_restore()
        self.use_restored_app(restored, storage)
        self.assertEqual(self.details(run), evidence)
        self.assertEqual(self.details(run, "/items")["items"], list(sorted(fault_items.values(), key=lambda item: item["id"])))
        self.assertEqual(verify_objects(restored, storage, uuid4().hex), (2, 2, 0))
        blob_id, object_key = restored.execute("SELECT id,object_key FROM public.kb_blob ORDER BY id LIMIT 1").fetchone()
        correct = storage.objects[object_key]
        storage.objects[object_key] = b"x" * len(correct)
        check_trace = uuid4().hex
        with self.assertLogs("app.pilot_restore", level="ERROR") as mismatch:
            self.assertEqual(verify_objects(restored, storage, check_trace), (2, 1, 1))
        self.assertIn(f"trace_id={check_trace} blob_id={blob_id} code=PILOT_RESTORE_FINGERPRINT_MISMATCH", mismatch.output[0])
        storage.objects[object_key] = correct
        self.assertEqual(verify_objects(restored, storage, uuid4().hex), (2, 2, 0))
        gateway_trace = self.check_gateway_interruption(storage, f"/api/v1/items/{item}/versions/{versions[0][0]}")
        self.check_restored_permissions(item, *versions[0])
        for version, content in versions:
            path = f"/api/v1/items/{item}/versions/{version}"
            self.assertEqual(self.download(path, self.reader), (200, content))
            self.assertEqual(self.download(path, self.other)[0], 404)
        status, _, details = self.request_as("GET", f"/api/v1/items/{item}", self.reader)
        self.assertEqual(status, 200, details)
        self.assertEqual(details["data"]["defaultVersionId"], str(versions[-1][0]))
        status, _, hits = self.request_as("POST", "/api/v1/search", self.reader, {"q": "fixture-current-v2"})
        self.assertEqual(status, 200, hits)
        self.assertEqual([hit["versionId"] for hit in hits["data"]["items"]], [str(versions[-1][0])])

        discover, archive = self.workers(restored, storage)
        restored.execute("UPDATE public.outbox_event SET lease_until=clock_timestamp()-interval '1 second' WHERE id=%s", (lease_id,))
        restored.execute("UPDATE public.outbox_event SET next_run_at=clock_timestamp() WHERE id=%s", (retry_id,))
        self.assertTrue(discover.run_once())
        self.note_audit(restored, trace, run, "OUTBOX_TAKEOVER", "RUNNING", "LEASE_EXPIRED", event=lease_id)
        self.assertEqual(self.cursor(restored), {"page": "recovered"})
        self.assertTrue(archive.run_once())
        self.assertTrue(archive.run_once())
        pending = self.details(run)
        self.assertEqual((pending["state"], pending["counts"]), ("NEEDS_ATTENTION", {"STORED": 2, "FAILED": 1}))
        with self.assertLogs("app.ingest_ops", level="WARNING") as attention:
            self.assertEqual(reconcile_pending(restored), (0, 1))
        self.assertIn(f"trace_id={trace} code=UPLOAD_SHA256_MISMATCH affected_items=1", attention.output[0])
        self.source.bad_fingerprint = False
        retry_trace = self.retry_failed(run, failed["id"])
        self.assertNotEqual(trace, retry_trace)
        self.assertTrue(archive.run_once())
        self.assertEqual((self.details(run)["state"], self.details(run)["counts"]), ("COMPLETED", {"STORED": 3}))
        self.assertEqual(reconcile_pending(restored), (0, 0))
        self.note_audit(restored, trace, failed["id"], "INGEST_ARCHIVE", "FAILED", "UPLOAD_SHA256_MISMATCH")
        self.note_audit(restored, retry_trace, failed["id"], "INGEST_ARCHIVE", "STORED")

        final = self.source.artifact("next-window", "1", end, b"next incremental window")
        self.source.pages["recovered"] = CapturePage((final,), {"page": "next-window"})
        follow, _ = self.launch(end, end + timedelta(days=1))
        self.assertTrue(discover.run_once())
        self.assertTrue(archive.run_once())
        self.assertEqual(self.details(follow)["cursorBefore"], {"page": "recovered"})
        self.assertEqual(self.source.calls[-1], {"page": "recovered"})
        self.assertEqual(self.cursor(restored), {"page": "next-window"})
        self.assertEqual(verify_objects(restored, storage, uuid4().hex), (6, 6, 0))
        self.assertEqual(restored.execute("SELECT count(*) FROM public.kb_version").fetchone(), (6,))
        print(f"RESTORE_DRILL run_id={run} trace_id={trace} discovery_event={lease_id} retry_event={retry_id} "
              f"gateway_trace={gateway_trace} fingerprint_check_trace={check_trace} corrected_retry_trace={retry_trace} "
              f"tables={len(self.snapshot_tables)} versions=6 verified_objects=6", flush=True)


@unittest.skipUnless(os.environ.get("KB_RESTORE_POSTGRES_CONTAINER"), "set KB_RESTORE_POSTGRES_CONTAINER for pg_dump/pg_restore")
class RestoreDrillTests(RestoreDrillFixture, IngestFixture, unittest.TestCase):
    def setUp(self):
        self.configure_backup(self.database_url)
        self.source_db = "kb_drill_source_" + uuid4().hex
        self.create_database(self.source_db)
        self.database_url = make_conninfo(self.database_url, dbname=self.source_db)
        directory = Path(self.enterContext(TemporaryDirectory()))
        for migration in load_migrations()[:13]:
            shutil.copyfile(MIGRATIONS_DIRECTORY / migration.filename, directory / migration.filename)
        self.assertTrue(migrate(self.database_url, directory))
        self.legacy_migrations = load_migrations(directory)
        super().setUp()
        connection = self.connection(self.system)
        status, _, saved = self.mutate("POST", f"/api/v1/admin/sources/{connection}/scopes",
                                      self.scope_spec(kind="DOCUMENT_FOLDER", ids=[SELECTOR]), self.system)
        self.assertEqual(status, 201, saved)
        self.scope = saved["data"]["id"]
        status, _, saved = self.mutate("PUT", f"/api/v1/admin/sources/{connection}/user-links", {
            "externalUserKey": "reader-restored", "userId": str(self.users["reader"]), "state": "VERIFIED",
            "verificationRef": "fixture-reader-proof",
        }, self.system)
        self.assertEqual(status, 200, saved)
        self.reader = self.login_as("reader")[0]
        self.other = self.login_as("other")[0]
        self.source = RecoverySource()
        self.adapters = {"DINGTALK": self.source}

    def clean_database(self):
        self.db.execute("DELETE FROM public.kb_search_chunk")
        super().clean_database()

    def launch(self, start, end):
        status, _, response = self.mutate("POST", f"/api/v1/admin/scopes/{self.scope}/runs",
                                         {"kind": "INCREMENTAL", "from": start.isoformat(), "to": end.isoformat()}, self.system)
        self.assertEqual(status, 202, response)
        return response["data"]["runId"], response["traceId"]

    def details(self, run, suffix=""):
        status, _, result = self.request("GET", f"/api/v1/admin/runs/{run}{suffix}", cookies={SESSION_COOKIE: self.system[0]})
        self.assertEqual(status, 200, result)
        return result["data"]

    def use_restored_app(self, db, storage):
        listener = self.enterContext(socket.socket())
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        self.port = listener.getsockname()[1]
        with patch("app.main.OSSStorage.from_env", return_value=storage):
            app = create_app(database_url=self.restore_url, dingtalk=DingTalkClient(self.config, send=self.provider.send))
        self.start_app(app, listener)

    def write_restore_acl(self, item, payload):
        status, _, result = self.request(
            "PUT", f"/api/v1/items/{item}/source-acl", cookies={SESSION_COOKIE: self.manager[0]}, csrf=self.manager[1],
            headers={"If-Match": "0", "Idempotency-Key": "fixture-recovery-release"}, payload=payload,
        )
        self.assertEqual(status, 200, result)

    def request_as(self, method, path, actor, payload=None):
        return self.request(method, path, cookies={SESSION_COOKIE: actor}, payload=payload)

    def retry_failed(self, run, item):
        status, _, response = self.mutate("POST", f"/api/v1/admin/runs/{run}/retry", {"itemIds": [item]}, self.system)
        self.assertEqual(status, 202, response)
        return response["traceId"]

    def test_restore_preserves_fault_traces_permissions_and_incremental_progress(self):
        with patch("app.pilot_restore.load_migrations", return_value=self.legacy_migrations):
            self.exercise_restore()
