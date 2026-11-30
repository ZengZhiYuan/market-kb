import os
import socket
import unittest
from datetime import timedelta
from unittest.mock import patch
from uuid import UUID, uuid4

from app.audit import append_audit
from app.ingest import RunRequest, begin_run, lock_scope_for_run, run_record
from app.ingest_ops import RetryRequest, retry_artifacts
from app.main import create_app
from app.source_scopes import ConnectionCreate, ScopeCreate, create_connection, create_scope
from test_local_policy_writes import LocalPolicyFixture
from test_restore_drill import DATE, SELECTOR, SNAPSHOT_TABLES, RecoverySource, RestoreDrillFixture


@unittest.skipUnless(os.environ.get("KB_RESTORE_POSTGRES_CONTAINER"), "set KB_RESTORE_POSTGRES_CONTAINER for pg_dump/pg_restore")
class LocalRestoreDrillTests(RestoreDrillFixture, LocalPolicyFixture):
    snapshot_tables = SNAPSHOT_TABLES + (
        "schema_migrations", "kb_user", "kb_space", "kb_system_admin", "auth_enrollment", "auth_request",
        "source_connection", "source_object", "source_user_revocation", "api_idempotency",
    )

    def setUp(self):
        super().setUp()
        self.configure_backup(self.admin_dsn)
        self.source_db = self.db.info.dbname
        self.active_db = self.db
        self.operator_id = UUID(self.initial_admin["userId"])
        manager, self.manager = self.actor("restore-manager", "A", "SPACE_ADMIN")
        self.manager_id = UUID(manager["userId"])
        reader, self.reader = self.actor("restore-reader", "A", "VIEWER")
        self.reader_id = reader["userId"]
        _, self.unbound = self.actor("restore-unbound", "A", "VIEWER")
        _, self.other = self.actor("restore-neighbor", "B", "VIEWER")

        # The account and file APIs run over HTTP. Capture configuration and run control use production services.
        trace = uuid4().hex
        connection = ConnectionCreate.model_validate({
            "provider": "DINGTALK", "providerTenantKey": "restore-fixture", "credentialRef": "env:KB_RESTORE_FIXTURE",
        })
        scope = ScopeCreate.model_validate({
            "spaceId": self.spaces["A"], "selector": {"kind": "DOCUMENT_FOLDER", "ids": [SELECTOR]},
            "historicalWindow": {"from": DATE - timedelta(days=1), "to": DATE + timedelta(days=4)},
            "authorizationRef": "restore-fixture-window", "aclMaxAgeSeconds": 300,
        })
        with self.db.transaction():
            saved, _, _ = create_connection(self.db, self.operator_id, connection, trace)
            scope_saved, _, _ = create_scope(self.db, UUID(saved["id"]), scope, trace)
        self.scope = UUID(scope_saved["id"])
        status, _, result = self.write("PUT", f"/api/v1/admin/sources/{saved['id']}/user-links", {
            "provider": "DINGTALK", "providerTenantKey": "restore-fixture", "externalUserKey": "reader-restored",
            "userId": self.reader_id, "state": "VERIFIED", "verificationRef": "restore-fixture-binding",
        })
        self.assertEqual(status, 200, result)
        self.source = RecoverySource()
        self.adapters = {"DINGTALK": self.source}

    def launch(self, start, end):
        db, trace = self.active_db, uuid4().hex
        spec = RunRequest.model_validate({"kind": "INCREMENTAL", "from": start, "to": end})
        with db.transaction():
            scope = lock_scope_for_run(db, self.scope, trace)
            run = begin_run(db, scope, spec, self.operator_id, trace)
        self.assertEqual(db.execute("SELECT requested_by FROM public.ingest_run WHERE id=%s", (run,)).fetchone(),
                         (self.operator_id,))
        return run, trace

    def details(self, run, suffix=""):
        db = self.active_db
        record = run_record(db, run)
        self.assertIsNotNone(record)
        if suffix == "/items":
            rows = db.execute(
                """SELECT a.id,a.state,a.phase,coalesce(a.error_code,e.error_code),
                          coalesce(e.trace_id,%s),CASE WHEN e.state='QUEUED' THEN e.next_run_at ELSE a.next_retry_at END
                   FROM public.ingest_item a
                   LEFT JOIN LATERAL (
                       SELECT state,error_code,trace_id,next_run_at FROM public.outbox_event
                       WHERE aggregate_id=a.id AND event_type='INGEST_ARCHIVE'
                       ORDER BY created_at DESC,id DESC LIMIT 1
                   ) e ON true
                   WHERE a.run_id=%s ORDER BY a.id""",
                (record.trace, run),
            )
            return {"items": [
                {"id": str(key), "state": state, "phase": phase, "errorCode": error, "traceId": trace, "nextRetryAt": retry}
                for key, state, phase, error, trace, retry in rows
            ]}
        worker, = db.execute(
            """SELECT state FROM public.outbox_event WHERE aggregate_id=%s AND event_type='INGEST_DISCOVER'
               ORDER BY created_at DESC,id DESC LIMIT 1""", (run,),
        ).fetchone()
        counts = dict(db.execute("SELECT state,count(*) FROM public.ingest_item WHERE run_id=%s GROUP BY state", (run,)))
        return {"state": record.state, "traceId": record.trace, "cursorBefore": record.cursor_before,
                "cursorAfter": record.cursor_after, "counts": counts, "worker": {"state": worker}}

    def write_restore_acl(self, item, payload):
        status, _, response = self.put(self.manager, f"/api/v1/items/{item}/source-acl", payload)
        self.assertEqual(status, 200, response)
        self.assertEqual(self.db.execute(
            "SELECT actor_user_id,result FROM public.audit_event WHERE trace_id=%s AND action='SOURCE_ACL_SET'",
            (response["traceId"],),
        ).fetchone(), (self.manager_id, "SUCCESS"))

    def use_restored_app(self, db, storage):
        self.active_db = db
        listener = self.enterContext(socket.socket())
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        self.port = listener.getsockname()[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        with patch.dict(os.environ, {"KB_PUBLIC_ORIGIN": ""}):
            self.start_local_server(create_app(database_url=self.restore_url, storage=storage), listener)

    def request_as(self, method, path, actor, payload=None):
        return self.request(method, path, cookie=actor, body=payload)

    def check_restored_permissions(self, item, version, original):
        reader = self.me(self.reader)
        self.assertEqual(reader["userId"], self.reader_id)
        self.assertEqual(self.visible(self.reader), {"A": "VIEWER"})
        self.assertEqual(self.visible(self.other), {"B": "VIEWER"})
        self.assertEqual(self.visible(self.unbound), {"A": "VIEWER"})
        self.assertEqual(self.visible(self.admin), {})
        path = f"/api/v1/items/{item}/versions/{version}"
        preview = self.ready(self.reader, path)
        range_header = {"Range": "bytes=4-"}
        status, headers, content = self.request("GET", path + "/download", cookie=self.reader, headers=range_header)
        self.assertEqual((status, headers["Content-Range"], content), (206, f"bytes 4-{len(original)-1}/{len(original)}", original[4:]))
        status, _, content = self.request("GET", preview, cookie=self.reader)
        self.assertEqual((status, content), (200, original))
        for excluded in (self.other, self.unbound, self.admin):
            self.assert_denied(excluded, path + "/download", 404, headers=range_header)
            self.assert_denied(excluded, preview, 404)
            self.assertEqual(self.search(excluded, "fixture-current-v2")["items"], [])

    def retry_failed(self, run, item):
        db, trace = self.active_db, uuid4().hex
        spec = RetryRequest.model_validate({"itemIds": [item]})
        with db.transaction():
            record = run_record(db, run)
            self.assertIsNotNone(record)
            scope = lock_scope_for_run(db, record.scope_id, trace)
            result = retry_artifacts(db, record, scope, spec, trace)
            append_audit(db, actor_kind="USER", actor_user_id=self.operator_id, space_id=scope.space_id, resource_id=run,
                         action="INGEST_ARTIFACT_RETRY", result="SUCCESS", trace_id=trace,
                         details={"response": result, "previousTraceId": record.trace})
        self.assertEqual(result, {"runId": str(run), "state": "RUNNING", "queued": 1})
        self.note_audit(db, trace, run, "INGEST_ARTIFACT_RETRY", "SUCCESS")
        return trace

    def test_local_restore_preserves_fault_traces_permissions_and_source_cursor(self):
        self.exercise_restore()
