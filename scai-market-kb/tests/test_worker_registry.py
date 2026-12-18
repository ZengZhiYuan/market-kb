"""06 后台任务归属清单、只读汇总与租约/重试回归。"""

import hashlib
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from uuid import UUID, uuid4

from app.database import connect_database
from app.outbox import LeaseLost, RetryableTaskError, claim_next, finish_task
from app.upload_worker import verify_upload
from app.worker import OutboxWorker, load_handlers
from app.worker_report import (
    build_report, collect_upload_failures, collect_worker_report, load_registry,
)
from tests.kb_fixture import KbTestApp, PROJECT_ROOT, SKIP_REASON, database_available

HANDLER_PATTERN = re.compile(r"-\s+--handler\s*\n\s*-\s+(\S+)")


def compose_handlers(text: str, service: str) -> list[str]:
    match = re.search(rf"^  {re.escape(service)}:\n(.*?)(?=^  [a-z-]+:|\Z)", text, re.MULTILINE | re.DOTALL)
    if match is None:
        raise AssertionError(f"service {service} not found")
    return HANDLER_PATTERN.findall(match.group(1))


class RegistryStaticTests(unittest.TestCase):
    def test_compose_registry_matches_load_handlers_and_deployment_draft(self):
        compose = (PROJECT_ROOT / "deploy" / "compose.pilot.yaml").read_text(encoding="utf-8")
        file_specs = compose_handlers(compose, "file-worker")
        source_specs = compose_handlers(compose, "source-worker")
        self.assertEqual(len(file_specs), 10, file_specs)
        self.assertEqual(len(source_specs), 5, source_specs)
        combined = file_specs + source_specs
        handlers = load_handlers(combined)
        self.assertEqual(set(handlers), {spec.partition("=")[0] for spec in combined})
        self.assertTrue(all(callable(handler) for handler in handlers.values()))
        self.assertIn("CONSOLIDATE_UPLOAD", handlers)

        registry = load_registry()
        assigned = {key: entry for key, entry in registry.items() if entry["assigned"]}
        self.assertEqual(set(assigned), set(handlers))
        for spec in file_specs:
            event_type, _, path = spec.partition("=")
            self.assertEqual(registry[event_type]["owner"], "file-worker")
            self.assertEqual(registry[event_type]["handler"], path)
        for spec in source_specs:
            event_type, _, path = spec.partition("=")
            self.assertEqual(registry[event_type]["owner"], "source-worker")
            self.assertEqual(registry[event_type]["handler"], path)
        exceptions = {key for key, entry in registry.items() if not entry["assigned"]}
        self.assertEqual(exceptions, {"ITEM_POLICY_CHANGED", "SOURCE_USER_LINK_CHANGED"})
        for event_type in exceptions:
            self.assertEqual(registry[event_type]["owner"], "UNASSIGNED")
            self.assertIsNone(registry[event_type]["handler"])
            self.assertTrue(registry[event_type]["purpose"])
            self.assertTrue(registry[event_type]["failureDisposition"])
        # 迁移 0031 投递 CONSOLIDATE_UPLOAD，已登记处理器。
        migration = (PROJECT_ROOT / "db" / "migrations" / "0031_upload_classification.sql").read_text(encoding="utf-8")
        self.assertIn("CONSOLIDATE_UPLOAD", migration)
        self.assertIn("CONSOLIDATE_UPLOAD", registry)

        # 本地未跟踪的 K8s 草案与 Compose 清单一致；仅作核对，不作为已上线证据。
        draft_path = PROJECT_ROOT / "deploy" / "k8s" / "scai-market-kb.yaml"
        if draft_path.exists():
            draft = draft_path.read_text(encoding="utf-8")
            self.assertEqual(set(HANDLER_PATTERN.findall(draft)), set(combined))

    def test_image_includes_registry_manifest(self):
        dockerignore = (PROJECT_ROOT / ".dockerignore").read_text(encoding="utf-8")
        dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("!deploy/worker-events.json", dockerignore)
        self.assertIn("COPY deploy/worker-events.json ./deploy/worker-events.json", dockerfile)


@unittest.skipUnless(database_available(), SKIP_REASON)
class WorkerReportTests(unittest.TestCase):
    def setUp(self):
        self.app = KbTestApp()
        self.app.start()
        self.addCleanup(self.app.stop)
        self.admin = self.app.admin_client()
        self.park = self.app.space_id("park-p")
        self.app.set_space_roles(self.admin, self.app.admin_user_id, {self.park: "SPACE_ADMIN"})
        self.registry = load_registry()

    def add_event(self, event_type, aggregate_id=None, dedupe=None, *, state="QUEUED",
                  next_interval="0 seconds", lease_interval=None, error_code=None,
                  attempt_count=0, trace_id=None) -> str:
        event_id, = self.app.query(
            """INSERT INTO outbox_event (event_type,aggregate_id,dedupe_key,payload,state,
                   attempt_count,lease_revision,next_run_at,lease_until,error_code,trace_id)
               VALUES (%s,%s,%s,'{}'::jsonb,%s,%s,0,
                       clock_timestamp() + %s::interval,
                       CASE WHEN %s::interval IS NULL THEN NULL ELSE clock_timestamp() + %s::interval END,
                       %s,%s)
               RETURNING id""",
            (event_type, aggregate_id or str(uuid4()), dedupe or f"dedupe-{uuid4()}",
             state, attempt_count, next_interval, lease_interval, lease_interval,
             error_code, trace_id or uuid4().hex),
        )[0]
        return str(event_id)

    def add_upload_session(self, *, state="VERIFYING", error_code=None) -> str:
        upload_id, = self.app.query(
            """INSERT INTO upload_session (id,user_id,space_id,file_name,declared_content_type,
                   declared_size_bytes,declared_sha256,staging_key,state,expires_at,trace_id,error_code)
               VALUES (gen_random_uuid(),%s,%s,'x.txt','text/plain',1,%s,%s,%s,
                       clock_timestamp()+interval '1 hour',%s,%s) RETURNING id""",
            (self.app.admin_user_id, self.park, "0" * 64, f"staging/uploads/{uuid4()}",
             state, uuid4().hex, error_code),
        )[0]
        return str(upload_id)

    def test_report_collects_due_expired_failed_unassigned_and_upload_failures(self):
        self.add_event("CLASSIFY_UPLOAD", next_interval="1 hour", trace_id="trace-future")
        self.add_event("PURGE_ITEM", next_interval="-10 minutes", trace_id="trace-due")
        self.add_event("PREVIEW_CONVERT", state="RUNNING", lease_interval="-5 minutes",
                       trace_id="trace-lease")
        self.add_event("DELETE_PRIVATE_BLOB", state="FAILED", error_code="OSS_TEST_FAILED",
                       trace_id="trace-failed")
        self.add_event("ITEM_POLICY_CHANGED", next_interval="-1 minute", trace_id="trace-unassigned")
        self.add_event("LEGACY_EVENT", next_interval="-2 minutes", trace_id="trace-legacy")

        failed_upload = self.add_upload_session(state="FAILED", error_code="UPLOAD_SHA256_MISMATCH")
        self.add_event("UPLOAD_VERIFY", aggregate_id=failed_upload, state="COMPLETED",
                       next_interval="-30 minutes", trace_id="trace-verify-failed")
        verifying_upload = self.add_upload_session(state="VERIFYING")
        self.add_event("UPLOAD_VERIFY", aggregate_id=verifying_upload, state="FAILED",
                       error_code="UPLOAD_OSS_ACCESS_DENIED", next_interval="-20 minutes",
                       trace_id="trace-verify-event-failed")

        with connect_database(self.app.database_url, autocommit=True) as connection:
            report = build_report(connection, self.registry)
        events = {row["eventType"]: row for row in report["events"]}
        # 未来才执行的回收任务只计入 scheduled，不算到期积压。
        self.assertEqual(events["CLASSIFY_UPLOAD"]["scheduled"], 1)
        self.assertEqual(events["CLASSIFY_UPLOAD"]["due"], 0)
        self.assertIsNone(events["CLASSIFY_UPLOAD"]["oldestDue"])
        # 到期任务和最老延迟按数据库时钟统计。
        self.assertEqual(events["PURGE_ITEM"]["due"], 1)
        self.assertGreaterEqual(events["PURGE_ITEM"]["oldestDelaySeconds"], 590)
        self.assertLess(events["PURGE_ITEM"]["oldestDelaySeconds"], 700)
        self.assertIsNotNone(events["PURGE_ITEM"]["oldestDue"])
        # 停止进程导致的过期租约与耗尽失败。
        self.assertEqual(events["PREVIEW_CONVERT"]["expiredLease"], 1)
        self.assertEqual(events["DELETE_PRIVATE_BLOB"]["failed"], 1)
        # 登记但暂无任务的类型仍保留在报告中。
        self.assertIn("UPLOAD_STAGING_CLEANUP", events)
        self.assertEqual(events["UPLOAD_STAGING_CLEANUP"]["due"], 0)
        self.assertTrue(events["UPLOAD_STAGING_CLEANUP"]["assigned"])
        # 没有消费归属的事件单列，未登记类型明确标记。
        self.assertFalse(events["ITEM_POLICY_CHANGED"]["assigned"])
        self.assertEqual(events["ITEM_POLICY_CHANGED"]["owner"], "UNASSIGNED")
        self.assertEqual(events["ITEM_POLICY_CHANGED"]["due"], 1)
        self.assertFalse(events["LEGACY_EVENT"]["registered"])
        self.assertFalse(events["LEGACY_EVENT"]["assigned"])
        self.assertIn("ITEM_POLICY_CHANGED", report["unassignedEvents"])
        self.assertIn("SOURCE_USER_LINK_CHANGED", report["unassignedEvents"])
        self.assertIn("LEGACY_EVENT", report["unassignedEvents"])
        self.assertNotIn("UPLOAD_VERIFY", report["unassignedEvents"])

        failures = report["businessFailures"]["uploadVerification"]
        executed = failures["executedButUploadFailed"]
        self.assertEqual(executed["count"], 1)
        self.assertEqual(executed["items"][0]["uploadId"], failed_upload)
        self.assertEqual(executed["items"][0]["eventState"], "COMPLETED")
        self.assertEqual(executed["items"][0]["status"], "FAILED")
        self.assertEqual(executed["items"][0]["errorCode"], "UPLOAD_SHA256_MISMATCH")
        self.assertEqual(executed["items"][0]["traceId"], "trace-verify-failed")
        failed = failures["eventFailedUploadVerifying"]
        self.assertEqual(failed["count"], 1)
        self.assertEqual(failed["items"][0]["uploadId"], verifying_upload)
        self.assertEqual(failed["items"][0]["uploadState"], "VERIFYING")
        self.assertEqual(failed["items"][0]["status"], "FAILED")
        self.assertEqual(failed["items"][0]["errorCode"], "UPLOAD_OSS_ACCESS_DENIED")
        self.assertEqual(failed["items"][0]["traceId"], "trace-verify-event-failed")
        self.assertNotIn("payload", json.dumps(failures))

    def test_lease_expiry_takeover_single_result_and_retry_exhaustion(self):
        data = b"lease takeover upload"
        body = {
            # 只让下方手工加入的分类任务参与重试耗尽测试。
            "autoTag": False,
            "spaceId": self.park, "parentId": None, "fileName": "lease.txt", "contentType": "text/plain",
            "sizeBytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        }
        initiated = self.admin.idempotent("POST", "/api/v1/uploads", body, key=str(uuid4()))
        self.assertEqual(initiated.status, 201, initiated.body)
        upload_id = initiated.data["uploadId"]
        self.app.storage.write_staging(f"staging/uploads/{upload_id}", data)
        completed = self.admin.idempotent(
            "POST", f"/api/v1/uploads/{upload_id}/complete", {"parts": []}, key=str(uuid4()),
        )
        self.assertEqual(completed.status, 202, completed.body)

        # 文件进程领取后中断，模拟过期租约。
        with connect_database(self.app.database_url, autocommit=True) as connection:
            stale = claim_next(connection, ["UPLOAD_VERIFY"], lease_seconds=60, max_attempts=5)
            self.assertIsNotNone(stale)
            self.assertEqual(str(stale.aggregate_id), upload_id)
            self.assertEqual(stale.lease_revision, 1)
            self.assertEqual(stale.attempt_count, 1)
            connection.execute(
                "UPDATE outbox_event SET lease_until=clock_timestamp()-interval '1 minute' WHERE id=%s",
                (stale.id,),
            )

        # 恢复进程后重新领取同一任务并完成；只产生一个版本和一条成功审计。
        steps = self.app.run_worker(
            {"UPLOAD_VERIFY": lambda connection, task: verify_upload(connection, task, self.app.storage)},
        )
        self.assertGreaterEqual(steps, 1)
        event = self.app.query(
            """SELECT state, attempt_count, lease_revision, error_code
               FROM outbox_event WHERE dedupe_key=%s""", (f"upload:{upload_id}",),
        )[0]
        self.assertEqual(event, ("COMPLETED", 2, 2, None))
        self.assertEqual(self.app.query("SELECT count(*) FROM kb_version")[0][0], 1)
        self.assertEqual(self.app.query(
            "SELECT count(*) FROM audit_event WHERE action='UPLOAD_VERIFY' AND result='SUCCESS'",
        )[0][0], 1)

        # 旧执行轮次持旧租约提交被拒绝，不会重复写业务结果。
        with connect_database(self.app.database_url, autocommit=True) as connection:
            with self.assertRaises(LeaseLost):
                with connection.transaction():
                    finish_task(connection, stale)
            report = collect_upload_failures(connection)
        self.assertEqual(report["executedButUploadFailed"]["count"], 0)
        self.assertEqual(report["eventFailedUploadVerifying"]["count"], 0)
        self.assertEqual(self.app.query("SELECT count(*) FROM kb_version")[0][0], 1)
        self.assertEqual(self.app.query(
            "SELECT count(*) FROM audit_event WHERE action='UPLOAD_VERIFY' AND result='SUCCESS'",
        )[0][0], 1)

        # 重试耗尽进入 FAILED 并在报告中列出。
        self.add_event("CLASSIFY_UPLOAD", next_interval="-1 minute", trace_id="trace-exhaust")
        with connect_database(self.app.database_url, autocommit=True) as connection:
            def failing_handler(_connection, _task):
                raise RetryableTaskError("TEST_RETRYABLE_FAILURE")

            worker = OutboxWorker(
                connection, {"CLASSIFY_UPLOAD": failing_handler}, lease_seconds=60,
                max_attempts=1, retry_delay_seconds=1,
            )
            self.assertTrue(worker.run_once())
            self.assertFalse(worker.run_once())
            events = {row["eventType"]: row for row in collect_worker_report(connection, self.registry)}
        self.assertEqual(events["CLASSIFY_UPLOAD"]["failed"], 1)
        failed_row = self.app.query(
            "SELECT state, attempt_count, error_code FROM outbox_event WHERE trace_id='trace-exhaust'",
        )[0]
        self.assertEqual(failed_row, ("FAILED", 1, "TEST_RETRYABLE_FAILURE"))

    def test_worker_report_cli_outputs_json(self):
        self.add_event("ITEM_POLICY_CHANGED", next_interval="-1 minute", trace_id="trace-cli")
        env = {**os.environ, "DATABASE_URL": self.app.database_url, "PYTHONIOENCODING": "utf-8"}
        env.pop("KB_DATABASE_SCHEMA", None)
        result = subprocess.run(
            [sys.executable, "-m", "app.worker_report"], cwd=PROJECT_ROOT, env=env,
            capture_output=True, encoding="utf-8", timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertIn("generatedAt", payload)
        self.assertIn("events", payload)
        self.assertIn("unassignedEvents", payload)
        self.assertIn("businessFailures", payload)
        self.assertIn("ITEM_POLICY_CHANGED", payload["unassignedEvents"])
        self.assertNotIn("payload", result.stdout)


if __name__ == "__main__":
    unittest.main()
