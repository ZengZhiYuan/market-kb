"""来源异常巡检、确认、恢复、权限裁剪和补跑流程回归。"""

import json
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from app.database import connect_database
from app.source_maintenance import acknowledge, update_alerts
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available


@unittest.skipUnless(database_available(), SKIP_REASON)
class IngestAlertFlowTests(unittest.TestCase):
    def setUp(self):
        self.app = KbTestApp()
        self.app.start()
        self.addCleanup(self.app.stop)
        self.admin = self.app.admin_client()
        self.admin_id = self.app.admin_user_id
        self.park = self.app.space_id("park-p")
        self.group = self.app.space_id("group-g")
        self.app.set_space_roles(self.admin, self.admin_id, {self.park: "SPACE_ADMIN", self.group: "SPACE_ADMIN"})
        self.now = datetime.now(timezone.utc)

    def new_connection(self, tenant, *, revision=0):
        identity = str(uuid4())
        self.app.execute(
            """INSERT INTO source_connection (id,provider,provider_tenant_key,credential_ref,revision)
               VALUES (%s,'DINGTALK',%s,'env:KB_TEST_SOURCE',%s)""",
            (identity, f"{tenant}-{identity[:8]}", revision),
        )
        return identity

    def new_scope(self, connection_id, space_id, *, expires=None, state="ACTIVE", revision=0,
                  selector=None, cursor=None):
        identity = str(uuid4())
        expires = expires if expires is not None else self.now + timedelta(days=1)
        selector = selector or {"kind": "DOCUMENT_FOLDER", "ids": ["folder-1"]}
        self.app.execute(
            """INSERT INTO source_scope (id,connection_id,space_id,parent_id,selector,history_from,
                   authorization_ref,authorization_expires_at,acl_max_age_seconds,state,revision,cursor)
               VALUES (%s,%s,%s,NULL,%s::jsonb,%s,'scope-proof',%s,3600,%s,%s,%s::jsonb)""",
            (identity, connection_id, space_id, json.dumps(selector), self.now - timedelta(days=1),
             expires, state, revision, json.dumps(cursor) if cursor is not None else None),
        )
        return identity

    def new_run(self, scope_id, *, kind="BACKFILL", state="FAILED", start=None, end=None,
                trace=None, error_code="INGEST_SOURCE_FAILED", scope_revision=0,
                connection_revision=0, discovery_finished_at=None, finished=True):
        identity = str(uuid4())
        start = start or (self.now - timedelta(hours=1))
        end = end or (self.now - timedelta(minutes=30))
        trace = trace or f"trace-{identity[:12]}"
        self.app.execute(
            """INSERT INTO ingest_run (id,scope_id,kind,state,window_start,window_end,trace_id,error_code,
                   scope_revision,connection_revision,discovery_finished_at,finished_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                       CASE WHEN %s THEN clock_timestamp() ELSE NULL END)""",
            (identity, scope_id, kind, state, start, end, trace, error_code,
             scope_revision, connection_revision, discovery_finished_at, finished),
        )
        return identity

    def new_object(self, connection_id, scope_id, external_key):
        identity = str(uuid4())
        self.app.execute(
            """INSERT INTO source_object (id,connection_id,scope_id,kind,external_key,source_state)
               VALUES (%s,%s,%s,'DOCUMENT',%s,'ACTIVE')""",
            (identity, connection_id, scope_id, external_key),
        )
        return identity

    def new_item(self, run_id, object_id=None, *, key=None, mode="API", state="FAILED",
                 phase="ARCHIVE", error_code="INGEST_ARTIFACT_FAILED"):
        identity = str(uuid4())
        self.app.execute(
            """INSERT INTO ingest_item (id,run_id,source_object_id,discovered_key,artifact_kind,
                   acquisition_mode,state,phase,error_code,attempt_count,updated_at)
               VALUES (%s,%s,%s,%s,'DOCUMENT',%s,%s,%s,%s,0,clock_timestamp())""",
            (identity, run_id, object_id, key or f"doc-{identity[:12]}", mode, state, phase, error_code),
        )
        return identity

    def insert_alert(self, scope_id, code, *, subject_id=None, trace="manual-trace",
                     acknowledged_at=None, resolved_at=None, opened_at=None):
        identity = str(uuid4())
        self.app.execute(
            """INSERT INTO ingest_alert (id,scope_id,subject_id,code,trace_id,opened_at,last_seen_at,
                   acknowledged_at,resolved_at)
               VALUES (%s,%s,%s,%s,%s,coalesce(%s::timestamptz,clock_timestamp()),clock_timestamp(),%s,%s)""",
            (identity, scope_id, subject_id or str(uuid4()), code, trace, opened_at,
             acknowledged_at, resolved_at),
        )
        return identity

    def sweep(self, *scope_ids, backlog=1800):
        with connect_database(self.app.database_url, autocommit=True, connect_timeout=5) as connection:
            return update_alerts(connection, [UUID(value) for value in scope_ids], backlog)

    def ack_audits(self, alert_id=None):
        query = """SELECT actor_kind,actor_user_id,result,trace_id,details FROM audit_event
                   WHERE action='INGEST_ALERT_ACKNOWLEDGE'"""
        parameters = None
        if alert_id is not None:
            query += " AND resource_id=%s"
            parameters = (alert_id,)
        query += " ORDER BY created_at,id"
        return self.app.query(query, parameters)

    def assert_auth_error(self, response, code, reason):
        # 内部原因只记入服务端日志，按本次请求的 traceId 核对，不能泄露给用户。
        self.assertEqual(response.error["code"], code)
        self.assertNotIn("reason", response.error)
        expected = f"trace_id={response.body['traceId']} reason={reason} "
        self.assertTrue(any(expected in line for line in self.auth_logs.output), expected)

    def test_alerts_sweep_ack_replay_and_recovery(self):
        self.auth_logs = self.enterContext(self.assertLogs("app.web_auth", level="WARNING"))
        connection_id = self.new_connection("tenant-lifecycle")
        scope = self.new_scope(connection_id, self.park, cursor={"checkpoint": "keep"})
        start = self.now - timedelta(hours=2)
        end = self.now - timedelta(hours=1)
        run = self.new_run(
            scope, kind="INCREMENTAL", state="FAILED", start=start, end=end,
            trace="trace-run-lifecycle", error_code="INGEST_SOURCE_TIMEOUT",
        )

        pending = self.sweep(scope)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].code, "INGEST_SOURCE_TIMEOUT")
        rows = self.app.query(
            """SELECT id,scope_id,subject_id,code,trace_id,opened_at,last_seen_at,acknowledged_at,resolved_at
               FROM ingest_alert WHERE scope_id=%s""", (scope,),
        )
        self.assertEqual(len(rows), 1)
        alert_id, _, subject_id, code, trace_id, opened_at, last_seen_at, acknowledged_at, resolved_at = rows[0]
        self.assertEqual(str(subject_id), run)
        self.assertEqual(trace_id, "trace-run-lifecycle")
        self.assertIsNone(acknowledged_at)
        self.assertIsNone(resolved_at)
        checked_at = self.app.query("SELECT checked_at FROM ingest_scope_check WHERE scope_id=%s", (scope,))[0][0]
        self.assertIsNotNone(checked_at)

        time.sleep(0.02)
        repeated = self.sweep(scope)
        self.assertEqual([alert.id for alert in repeated], [alert_id])
        repeated_row = self.app.query(
            "SELECT opened_at,last_seen_at FROM ingest_alert WHERE id=%s", (alert_id,),
        )[0]
        self.assertEqual(repeated_row[0], opened_at)
        self.assertGreater(repeated_row[1], last_seen_at)
        checked_again = self.app.query("SELECT checked_at FROM ingest_scope_check WHERE scope_id=%s", (scope,))[0][0]
        self.assertGreater(checked_again, checked_at)
        self.assertEqual(self.app.query("SELECT count(*) FROM ingest_alert")[0][0], 1)

        listed = self.admin.get(f"/api/v1/admin/ingest-alerts?scopeId={scope}")
        self.assertEqual(listed.status, 200)
        self.assertEqual(listed.data["items"][0]["id"], str(alert_id))
        self.assertEqual(listed.data["items"][0]["subjectId"], run)
        self.assertEqual(listed.data["items"][0]["scopeId"], scope)
        self.assertEqual(listed.data["items"][0]["spaceId"], self.park)
        self.assertEqual(listed.data["items"][0]["code"], "INGEST_SOURCE_TIMEOUT")
        self.assertEqual(listed.data["items"][0]["traceId"], "trace-run-lifecycle")
        self.assertEqual(listed.data["items"][0]["runId"], run)
        self.assertEqual(listed.data["items"][0]["subjectType"], "RUN")
        self.assertEqual(listed.data["items"][0]["runKind"], "INCREMENTAL")
        self.assertIsNone(listed.data["items"][0]["acknowledgedAt"])
        self.assertIsNone(listed.data["items"][0]["resolvedAt"])
        self.assertIsNotNone(listed.data["lastCheckedAt"])
        self.assertEqual(datetime.fromisoformat(listed.data["lastCheckedAt"]), checked_again)
        for field in ("openedAt", "lastSeenAt"):
            self.assertIn(field, listed.data["items"][0])
        self.assertEqual(len(self.admin.get(f"/api/v1/admin/ingest-alerts?scopeId={scope}&status=OPEN").data["items"]), 1)
        self.assertEqual(len(self.admin.get(f"/api/v1/admin/ingest-alerts?scopeId={scope}&status=ACKNOWLEDGED").data["items"]), 0)

        bad_status = self.admin.get(f"/api/v1/admin/ingest-alerts?status=UNKNOWN")
        self.assertEqual(bad_status.status, 400)
        self.assert_auth_error(bad_status, "INVALID_ARGUMENT", "INGEST_ALERT_STATUS_INVALID")
        for limit in (0, 101):
            invalid = self.admin.get(f"/api/v1/admin/ingest-alerts?limit={limit}")
            self.assertEqual(invalid.status, 400)
            self.assert_auth_error(invalid, "INVALID_ARGUMENT", "CATALOG_REQUEST_INVALID")

        ack_path = f"/api/v1/admin/ingest-alerts/{alert_id}/ack"
        missing_key = self.admin.post(ack_path, {"reference": "TEST-ACK-001"})
        self.assertEqual(missing_key.status, 400)
        for reference in ("", " leading", "trailing ", "x" * 161, "line\nbreak", "tab\tref"):
            response = self.admin.idempotent("POST", ack_path, {"reference": reference}, key=str(uuid4()))
            self.assertEqual(response.status, 400, (reference, response.body))
            self.assert_auth_error(response, "INVALID_ARGUMENT", "INGEST_ALERT_ACK_REFERENCE_INVALID")
        missing = self.admin.idempotent(
            "POST", f"/api/v1/admin/ingest-alerts/{uuid4()}/ack", {"reference": "TEST-ACK-001"}, key=str(uuid4()),
        )
        self.assertEqual(missing.status, 404)

        key_one = str(uuid4())
        first = self.admin.idempotent("POST", ack_path, {"reference": "TEST-ACK-001"}, key=key_one)
        self.assertEqual(first.status, 200, first.body)
        self.assertTrue(first.data["changed"])
        acknowledged_at = first.data["acknowledgedAt"]
        self.assertIsNotNone(acknowledged_at)
        audit_rows = self.ack_audits(alert_id)
        self.assertEqual(len(audit_rows), 1)
        self.assertEqual(audit_rows[0][0], "USER")
        self.assertEqual(str(audit_rows[0][1]), self.admin_id)
        self.assertEqual(audit_rows[0][2], "SUCCESS")
        self.assertEqual(audit_rows[0][4]["response"], first.data)
        self.assertEqual(audit_rows[0][4]["reference"], "TEST-ACK-001")

        replay = self.admin.idempotent("POST", ack_path, {"reference": "TEST-ACK-001"}, key=key_one)
        self.assertEqual(replay.status, 200)
        self.assertEqual(replay.data, first.data)
        self.assertEqual(replay.trace_id, first.trace_id)
        self.assertEqual(len([row for row in self.ack_audits(alert_id) if row[2] == "SUCCESS"]), 1)

        conflict = self.admin.idempotent("POST", ack_path, {"reference": "DIFFERENT-REF"}, key=key_one)
        self.assertEqual(conflict.status, 409)
        self.assertEqual(conflict.error["code"], "IDEMPOTENCY_CONFLICT")

        second_operation = self.admin.idempotent(
            "POST", ack_path, {"reference": "TEST-ACK-002"}, key=str(uuid4()),
        )
        self.assertEqual(second_operation.status, 200)
        self.assertFalse(second_operation.data["changed"])
        self.assertEqual(second_operation.data["acknowledgedAt"], acknowledged_at)
        audits = self.ack_audits(alert_id)
        self.assertEqual(len([row for row in audits if row[2] == "SUCCESS"]), 1)
        self.assertEqual(len([row for row in audits if row[2] == "NO_CHANGE"]), 1)

        self.assertEqual(len(self.admin.get(f"/api/v1/admin/ingest-alerts?scopeId={scope}&status=ACKNOWLEDGED").data["items"]), 1)
        self.assertEqual(len(self.admin.get(f"/api/v1/admin/ingest-alerts?scopeId={scope}&status=OPEN").data["items"]), 0)
        self.assertEqual(self.app.query("SELECT state FROM ingest_run WHERE id=%s", (run,))[0][0], "FAILED")
        self.assertEqual(self.app.query("SELECT cursor FROM source_scope WHERE id=%s", (scope,))[0][0], {"checkpoint": "keep"})

        time.sleep(0.02)
        self.assertEqual(self.sweep(scope), [])
        still_unresolved = self.app.query(
            "SELECT resolved_at,acknowledged_at,last_seen_at FROM ingest_alert WHERE id=%s", (alert_id,),
        )[0]
        self.assertIsNone(still_unresolved[0])
        self.assertIsNotNone(still_unresolved[1])
        self.assertEqual(self.app.query("SELECT count(*) FROM ingest_alert")[0][0], 1)

        self.app.execute(
            "UPDATE ingest_run SET state='COMPLETED',error_code=NULL,finished_at=clock_timestamp() WHERE id=%s", (run,),
        )
        self.assertEqual(self.sweep(scope), [])
        resolved_row = self.app.query("SELECT resolved_at FROM ingest_alert WHERE id=%s", (alert_id,))[0]
        self.assertIsNotNone(resolved_row[0])
        resolved_list = self.admin.get(f"/api/v1/admin/ingest-alerts?scopeId={scope}&status=RESOLVED")
        self.assertEqual(len(resolved_list.data["items"]), 1)
        self.assertIsNotNone(resolved_list.data["items"][0]["resolvedAt"])
        after_resolved = self.admin.idempotent(
            "POST", ack_path, {"reference": "TEST-ACK-003"}, key=str(uuid4()),
        )
        self.assertEqual(after_resolved.status, 200)
        self.assertFalse(after_resolved.data["changed"])

        # 命令行维持系统身份，且重复确认不追加成功审计。
        expired_connection = self.new_connection("tenant-cli")
        cli_scope = self.new_scope(expired_connection, self.group, expires=self.now - timedelta(minutes=5))
        cli_pending = self.sweep(cli_scope)
        self.assertEqual(len(cli_pending), 1)
        with connect_database(self.app.database_url, autocommit=True, connect_timeout=5) as connection:
            self.assertTrue(acknowledge(connection, cli_pending[0].id, "CLI-ACK-001", uuid4().hex))
            self.assertFalse(acknowledge(connection, cli_pending[0].id, "CLI-ACK-002", uuid4().hex))
        cli_audits = self.ack_audits(cli_pending[0].id)
        self.assertEqual(len(cli_audits), 1)
        self.assertEqual(cli_audits[0][0], "SYSTEM")
        self.assertIsNone(cli_audits[0][1])
        self.assertEqual(cli_audits[0][2], "SUCCESS")

    def test_resolved_first_ack_cross_space_permissions_and_pagination(self):
        self.auth_logs = self.enterContext(self.assertLogs("app.web_auth", level="WARNING"))
        connection_id = self.new_connection("tenant-permissions")
        park_scope = self.new_scope(connection_id, self.park, expires=self.now - timedelta(minutes=5))
        group_scope = self.new_scope(connection_id, self.group, expires=self.now - timedelta(minutes=5))
        self.sweep(park_scope, group_scope)
        park_alert = self.app.query(
            "SELECT id FROM ingest_alert WHERE scope_id=%s", (park_scope,),
        )[0][0]
        group_alert = self.app.query(
            "SELECT id FROM ingest_alert WHERE scope_id=%s", (group_scope,),
        )[0][0]

        self.app.execute(
            "UPDATE source_scope SET authorization_expires_at=clock_timestamp()+interval '1 day' WHERE id=%s",
            (park_scope,),
        )
        self.sweep(park_scope)
        self.assertIsNotNone(
            self.app.query("SELECT resolved_at FROM ingest_alert WHERE id=%s", (park_alert,))[0][0],
        )
        conflict = self.admin.idempotent(
            "POST", f"/api/v1/admin/ingest-alerts/{park_alert}/ack",
            {"reference": "AFTER-RESOLVED"}, key=str(uuid4()),
        )
        self.assertEqual(conflict.status, 409)
        self.assert_auth_error(conflict, "ITEM_STATE_CONFLICT", "INGEST_ALERT_ALREADY_RESOLVED")
        self.assertEqual(set(result[2] for result in self.ack_audits(park_alert)), set())

        park_admin, park_admin_me = self.app.create_user(
            self.admin, "park_alert_admin", "景区告警管理员", modules=["browse", "source_tasks"],
            roles={self.park: "SPACE_ADMIN"},
        )
        viewer_client, viewer_me = self.app.create_user(
            self.admin, "park_alert_viewer", "景区只读员工", modules=["browse", "source_tasks"],
            roles={self.park: "VIEWER"},
        )
        no_module, _ = self.app.create_user(
            self.admin, "alert_no_module", "无任务模块员工", modules=["browse"],
            roles={self.park: "SPACE_ADMIN"},
        )

        park_list = park_admin.get("/api/v1/admin/ingest-alerts")
        self.assertEqual(park_list.status, 200)
        self.assertEqual({entry["scopeId"] for entry in park_list.data["items"]}, {park_scope})
        self.assertEqual(park_admin.get(f"/api/v1/admin/ingest-alerts?spaceId={self.group}").status, 403)
        cross_scope_list = park_admin.get(f"/api/v1/admin/ingest-alerts?scopeId={group_scope}")
        self.assertEqual(cross_scope_list.status, 403)
        self.assert_auth_error(cross_scope_list, "ACTION_FORBIDDEN", "INGEST_ALERT_ADMIN_REQUIRED")
        cross_ack = park_admin.idempotent(
            "POST", f"/api/v1/admin/ingest-alerts/{group_alert}/ack",
            {"reference": "CROSS-SPACE"}, key=str(uuid4()),
        )
        # 无法进入目标空间时隐藏告警，空间内的只读用户则明确拒绝确认。
        self.assertEqual(cross_ack.status, 404)
        self.assert_auth_error(cross_ack, "RESOURCE_NOT_FOUND", "ITEM_SPACE_FORBIDDEN")
        viewer_ack = viewer_client.idempotent(
            "POST", f"/api/v1/admin/ingest-alerts/{park_alert}/ack",
            {"reference": "VIEWER-ACK"}, key=str(uuid4()),
        )
        self.assertEqual(viewer_ack.status, 403)
        self.assert_auth_error(viewer_ack, "ACTION_FORBIDDEN", "INGEST_ALERT_ADMIN_REQUIRED")
        self.assertIsNone(
            self.app.query("SELECT acknowledged_at FROM ingest_alert WHERE id=%s", (group_alert,))[0][0],
        )

        self.assertEqual(park_admin.get(f"/api/v1/admin/ingest-alerts?spaceId={self.park}").status, 200)
        viewer_list = viewer_client.get("/api/v1/admin/ingest-alerts")
        self.assertEqual(viewer_list.status, 403)
        self.assert_auth_error(viewer_list, "ACTION_FORBIDDEN", "INGEST_ALERT_ADMIN_REQUIRED")

        no_module_list = no_module.get("/api/v1/admin/ingest-alerts")
        self.assertEqual(no_module_list.status, 403)
        self.assertEqual(no_module_list.error["code"], "MODULE_FORBIDDEN")
        no_module_ack = no_module.idempotent(
            "POST", f"/api/v1/admin/ingest-alerts/{group_alert}/ack",
            {"reference": "NO-MODULE"}, key=str(uuid4()),
        )
        self.assertEqual(no_module_ack.status, 403)
        self.assertEqual(no_module_ack.error["code"], "MODULE_FORBIDDEN")

        open_park_alert = self.insert_alert(park_scope, "MANUAL_PARK_ALERT", trace="manual-park")
        park_ack = park_admin.idempotent(
            "POST", f"/api/v1/admin/ingest-alerts/{open_park_alert}/ack",
            {"reference": "PARK-ACK-001"}, key=str(uuid4()),
        )
        self.assertEqual(park_ack.status, 200, park_ack.body)
        self.assertTrue(park_ack.data["changed"])
        audit = self.ack_audits(open_park_alert)[0]
        self.assertEqual(audit[0], "USER")
        self.assertEqual(str(audit[1]), park_admin_me["userId"])
        self.assertEqual(audit[2], "SUCCESS")

        paged_connection = self.new_connection("tenant-paged")
        paged_scope = self.new_scope(paged_connection, self.park)
        now = datetime.now(timezone.utc)
        alert_open = self.insert_alert(paged_scope, "PAGED_OPEN", opened_at=now - timedelta(minutes=3))
        alert_acked = self.insert_alert(
            paged_scope, "PAGED_ACKED", opened_at=now - timedelta(minutes=2), acknowledged_at=now,
        )
        alert_resolved = self.insert_alert(
            paged_scope, "PAGED_RESOLVED", opened_at=now - timedelta(minutes=1), resolved_at=now,
        )
        never_checked = self.admin.get(f"/api/v1/admin/ingest-alerts?scopeId={paged_scope}")
        self.assertEqual(never_checked.status, 200)
        self.assertIn("lastCheckedAt", never_checked.data)
        self.assertIsNone(never_checked.data["lastCheckedAt"])
        self.assertEqual(
            {entry["id"] for entry in never_checked.data["items"]},
            {str(alert_open), str(alert_acked), str(alert_resolved)},
        )
        self.assertEqual(
            [entry["id"] for entry in self.admin.get(
                f"/api/v1/admin/ingest-alerts?scopeId={paged_scope}&status=OPEN",
            ).data["items"]], [str(alert_open)],
        )
        self.assertEqual(
            [entry["id"] for entry in self.admin.get(
                f"/api/v1/admin/ingest-alerts?scopeId={paged_scope}&status=ACKNOWLEDGED",
            ).data["items"]], [str(alert_acked)],
        )
        self.assertEqual(
            [entry["id"] for entry in self.admin.get(
                f"/api/v1/admin/ingest-alerts?scopeId={paged_scope}&status=RESOLVED",
            ).data["items"]], [str(alert_resolved)],
        )
        seen = []
        cursor = None
        for _ in range(5):
            query = f"/api/v1/admin/ingest-alerts?scopeId={paged_scope}&limit=1"
            if cursor:
                query += f"&cursor={cursor}"
            page = self.admin.get(query)
            self.assertEqual(page.status, 200)
            seen.extend(entry["id"] for entry in page.data["items"])
            cursor = page.data["nextCursor"]
            if not cursor:
                break
        self.assertEqual(len(seen), 3)
        self.assertEqual(set(seen), {str(alert_open), str(alert_acked), str(alert_resolved)})

    def test_concurrent_ack_writes_single_success_audit(self):
        connection_id = self.new_connection("tenant-concurrent")
        scope = self.new_scope(connection_id, self.park, expires=self.now - timedelta(minutes=5))
        pending = self.sweep(scope)
        self.assertEqual(len(pending), 1)
        alert_id = pending[0].id
        park_admin, _ = self.app.create_user(
            self.admin, "concurrent_ack_admin", "并发确认管理员", modules=["browse", "source_tasks"],
            roles={self.park: "SPACE_ADMIN"},
        )
        clients = [self.admin.clone(), park_admin.clone()]
        barrier = threading.Barrier(2)
        results = [None, None]

        def confirm(index):
            barrier.wait()
            try:
                results[index] = clients[index].idempotent(
                    "POST", f"/api/v1/admin/ingest-alerts/{alert_id}/ack",
                    {"reference": f"CONCURRENT-{index}"}, key=str(uuid4()),
                )
            except BaseException as error:  # pragma: no cover - reported through assertion
                results[index] = error

        threads = [threading.Thread(target=confirm, args=(index,)) for index in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        for result in results:
            self.assertNotIsInstance(result, BaseException, result)
            self.assertEqual(result.status, 200, getattr(result, "body", result))
        self.assertEqual(sorted(result.data["changed"] for result in results), [False, True])
        self.assertEqual(results[0].data["acknowledgedAt"], results[1].data["acknowledgedAt"])
        audits = self.ack_audits(alert_id)
        self.assertEqual(len([row for row in audits if row[2] == "SUCCESS"]), 1)
        self.assertEqual(len([row for row in audits if row[2] == "NO_CHANGE"]), 1)

    def test_retry_artifacts_permissions_and_incremental_replay(self):
        self.auth_logs = self.enterContext(self.assertLogs("app.web_auth", level="WARNING"))
        connection_id = self.new_connection("tenant-retry", revision=1)
        scope = self.new_scope(connection_id, self.park, revision=1)
        start = self.now - timedelta(hours=1)
        end = self.now - timedelta(minutes=30)
        run = self.new_run(
            scope, kind="BACKFILL", state="NEEDS_ATTENTION", start=start, end=end,
            trace="trace-retry-run", error_code=None, scope_revision=1, connection_revision=1,
            discovery_finished_at=self.now - timedelta(minutes=20),
        )
        object_api_failed = self.new_object(connection_id, scope, "obj-api-failed")
        object_api_not_generated = self.new_object(connection_id, scope, "obj-api-not-generated")
        object_export = self.new_object(connection_id, scope, "obj-export-failed")
        api_failed = self.new_item(run, object_api_failed, key="api-failed", state="FAILED")
        api_not_generated = self.new_item(
            run, object_api_not_generated, key="api-not-generated", state="NOT_GENERATED",
            phase="DISCOVER", error_code=None,
        )
        export_failed = self.new_item(
            run, object_export, key="export-failed", mode="AUTHORIZED_EXPORT", state="FAILED",
            phase="UPLOAD_VERIFY", error_code="UPLOAD_VERIFY_FAILED",
        )

        listed = self.admin.get(f"/api/v1/admin/runs/{run}/items?limit=100")
        self.assertEqual(listed.status, 200)
        by_id = {entry["id"]: entry for entry in listed.data["items"]}
        self.assertTrue(by_id[api_failed]["canRetry"])
        self.assertTrue(by_id[api_not_generated]["canRetry"])
        self.assertFalse(by_id[export_failed]["canRetry"])

        space_admin, _ = self.app.create_user(
            self.admin, "retry_space_admin", "空间运营管理员", modules=["browse", "source_tasks"],
            roles={self.park: "SPACE_ADMIN"},
        )
        retry_path = f"/api/v1/admin/runs/{run}/retry"
        denied = space_admin.idempotent("POST", retry_path, {"itemIds": [api_failed]}, key=str(uuid4()))
        self.assertEqual(denied.status, 403)
        self.assert_auth_error(denied, "ACTION_FORBIDDEN", "SYSTEM_ADMIN_REQUIRED")

        too_many = [str(uuid4()) for _ in range(101)]
        for ids in ([], [api_failed, api_failed], too_many):
            invalid = self.admin.idempotent("POST", retry_path, {"itemIds": ids}, key=str(uuid4()))
            self.assertEqual(invalid.status, 400)
            self.assert_auth_error(invalid, "INVALID_ARGUMENT", "CATALOG_REQUEST_INVALID")
        self.assertEqual(
            self.admin.post(retry_path, {"itemIds": [api_failed]}).status, 400,
        )
        not_retryable = self.admin.idempotent("POST", retry_path, {"itemIds": [export_failed]}, key=str(uuid4()))
        self.assertEqual(not_retryable.status, 409)
        self.assert_auth_error(not_retryable, "ITEM_STATE_CONFLICT", "INGEST_ARTIFACT_RETRY_UNAVAILABLE")
        unknown_run = self.admin.idempotent(
            "POST", f"/api/v1/admin/runs/{uuid4()}/retry", {"itemIds": [api_failed]}, key=str(uuid4()),
        )
        self.assertEqual(unknown_run.status, 404)

        retry_key = str(uuid4())
        retried = self.admin.idempotent(
            "POST", retry_path, {"itemIds": [api_failed, api_not_generated]}, key=retry_key,
        )
        self.assertEqual(retried.status, 202, retried.body)
        self.assertEqual(retried.data, {"runId": run, "state": "RUNNING", "queued": 2})
        item_rows = self.app.query(
            """SELECT id,state,phase,error_code,next_retry_at FROM ingest_item
               WHERE id=ANY(%s::uuid[]) ORDER BY id""", ([api_failed, api_not_generated],),
        )
        for _, state, phase, error_code, next_retry in item_rows:
            self.assertEqual(state, "PENDING")
            self.assertEqual(phase, "RETRY")
            self.assertIsNone(error_code)
            self.assertIsNotNone(next_retry)
        run_row = self.app.query("SELECT state,finished_at,error_code FROM ingest_run WHERE id=%s", (run,))[0]
        self.assertEqual(run_row, ("RUNNING", None, None))
        events = self.app.query(
            """SELECT aggregate_id,dedupe_key,state,payload FROM outbox_event
               WHERE aggregate_id=ANY(%s::uuid[]) AND event_type='INGEST_ARCHIVE' ORDER BY aggregate_id""",
            ([api_failed, api_not_generated],),
        )
        self.assertEqual(len(events), 2)
        for aggregate_id, dedupe_key, state, payload in events:
            self.assertIn(str(aggregate_id), dedupe_key)
            self.assertEqual(state, "QUEUED")
            self.assertEqual(payload["runId"], run)
            self.assertEqual(payload["previousTraceId"], "trace-retry-run")
        replay_retry = self.admin.idempotent(
            "POST", retry_path, {"itemIds": [api_failed, api_not_generated]}, key=retry_key,
        )
        self.assertEqual(replay_retry.status, 202)
        self.assertEqual(replay_retry.data, retried.data)
        self.assertEqual(replay_retry.trace_id, retried.trace_id)
        retry_audits = self.app.query(
            """SELECT count(*) FROM audit_event WHERE action='INGEST_ARTIFACT_RETRY'
               AND result='SUCCESS' AND resource_id=%s""", (run,),
        )
        self.assertEqual(retry_audits[0][0], 1)

        incremental_connection = self.new_connection("tenant-incremental", revision=2)
        cursor = {"complete": False, "page": 4}
        incremental_scope = self.new_scope(
            incremental_connection, self.park, revision=3, cursor=cursor,
        )
        inc_start = self.now - timedelta(hours=3)
        inc_end = self.now - timedelta(hours=2)
        failed_run = self.new_run(
            incremental_scope, kind="INCREMENTAL", state="FAILED", start=inc_start, end=inc_end,
            trace="trace-incremental-failed", error_code="INGEST_DISCOVERY_FAILED",
            scope_revision=3, connection_revision=2, discovery_finished_at=None,
        )
        pending = self.sweep(incremental_scope)
        self.assertEqual([alert.code for alert in pending], ["INGEST_DISCOVERY_FAILED"])
        self.assertEqual(
            self.app.query("SELECT cursor FROM source_scope WHERE id=%s", (incremental_scope,))[0][0], cursor,
        )

        detail = self.admin.get(f"/api/v1/admin/runs/{failed_run}")
        self.assertEqual(detail.status, 200)
        replay_info = detail.data["replay"]
        self.assertEqual(datetime.fromisoformat(replay_info["from"]), inc_start)
        self.assertEqual(datetime.fromisoformat(replay_info["to"]), inc_end)
        self.assertEqual(replay_info["scopeRevision"], 3)
        self.assertEqual(replay_info["connectionRevision"], 2)

        submit_path = f"/api/v1/admin/scopes/{incremental_scope}/runs"
        wrong_window = self.admin.idempotent(
            "POST", submit_path,
            {"kind": "INCREMENTAL", "from": inc_end.isoformat(), "to": (inc_end + timedelta(minutes=10)).isoformat()},
            key=str(uuid4()), revision=3, extra_headers={"X-Source-Connection-Revision": "2"},
        )
        self.assertEqual(wrong_window.status, 409)
        self.assert_auth_error(wrong_window, "ITEM_STATE_CONFLICT", "INGEST_INCREMENTAL_REPLAY_REQUIRED")
        stale_scope = self.admin.idempotent(
            "POST", submit_path, {"kind": "INCREMENTAL", "from": inc_start.isoformat(), "to": inc_end.isoformat()},
            key=str(uuid4()), revision=2, extra_headers={"X-Source-Connection-Revision": "2"},
        )
        self.assertEqual(stale_scope.status, 409)
        self.assert_auth_error(stale_scope, "REVISION_CONFLICT", "SOURCE_CONFIG_REVISION_CHANGED")
        stale_connection = self.admin.idempotent(
            "POST", submit_path, {"kind": "INCREMENTAL", "from": inc_start.isoformat(), "to": inc_end.isoformat()},
            key=str(uuid4()), revision=3, extra_headers={"X-Source-Connection-Revision": "1"},
        )
        self.assertEqual(stale_connection.status, 409)
        self.assert_auth_error(stale_connection, "REVISION_CONFLICT", "SOURCE_CONFIG_REVISION_CHANGED")
        self.assertEqual(
            self.app.query("SELECT count(*) FROM ingest_run WHERE scope_id=%s", (incremental_scope,))[0][0], 1,
        )
        self.assertEqual(
            self.app.query("SELECT cursor FROM source_scope WHERE id=%s", (incremental_scope,))[0][0], cursor,
        )

        replay_key = str(uuid4())
        replayed = self.admin.idempotent(
            "POST", submit_path, {"kind": "INCREMENTAL", "from": inc_start.isoformat(), "to": inc_end.isoformat()},
            key=replay_key, revision=3, extra_headers={"X-Source-Connection-Revision": "2"},
        )
        self.assertEqual(replayed.status, 202, replayed.body)
        new_run = replayed.data["runId"]
        self.assertNotEqual(new_run, failed_run)
        new_row = self.app.query(
            "SELECT kind,state,window_start,window_end,cursor_before,cursor_after FROM ingest_run WHERE id=%s",
            (new_run,),
        )[0]
        self.assertEqual(new_row[0], "INCREMENTAL")
        self.assertEqual(new_row[1], "QUEUED")
        self.assertEqual(new_row[2], inc_start)
        self.assertEqual(new_row[3], inc_end)
        self.assertEqual(new_row[4], cursor)
        self.assertIsNone(new_row[5])
        self.assertEqual(
            self.app.query("SELECT cursor FROM source_scope WHERE id=%s", (incremental_scope,))[0][0], cursor,
        )
        self.assertEqual(
            self.app.query(
                """SELECT count(*) FROM outbox_event WHERE event_type='INGEST_DISCOVER'
                   AND aggregate_id=%s AND state='QUEUED'""", (new_run,),
            )[0][0], 1,
        )
        replay_response = self.admin.idempotent(
            "POST", submit_path, {"kind": "INCREMENTAL", "from": inc_start.isoformat(), "to": inc_end.isoformat()},
            key=replay_key, revision=3, extra_headers={"X-Source-Connection-Revision": "2"},
        )
        self.assertEqual(replay_response.status, 202)
        self.assertEqual(replay_response.data, replayed.data)
        self.assertEqual(replay_response.trace_id, replayed.trace_id)


if __name__ == "__main__":
    unittest.main()
