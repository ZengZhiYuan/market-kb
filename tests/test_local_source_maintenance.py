import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

from app.ingest import DISCOVER, RunRequest, begin_run, discover_page, lock_scope_for_run
from app.migrate import MigrationError, migrate, verify_schema
from app.outbox import enqueue
from app.source_contract import CapturePage
from app.source_schedule import Schedule, enqueue_scheduled
from app.web_auth import AuthError
from app.worker import OutboxWorker
from test_local_identity_migration import IdentityMigrationFixture


class SourceMaintenanceMigrationTests(IdentityMigrationFixture):
    def test_upgrading_0018_preserves_approved_sources(self):
        for version in range(14, 19):
            self.add_migration(version)
        self.assertEqual(len(migrate(self.dsn, self.files)), 18)
        connection, = self.db.execute("""INSERT INTO public.source_connection(provider,provider_tenant_key,credential_ref)
                 VALUES ('FEISHU','approved-tenant','env:KB_FIXTURE') RETURNING id""").fetchone()
        filename = self.add_migration(19)
        self.assertEqual(migrate(self.dsn, self.files), [filename])
        self.assertEqual(migrate(self.dsn, self.files), [])
        verify_schema(self.db, self.migrations)
        self.assertEqual(self.db.execute("SELECT provider_tenant_key FROM public.source_connection WHERE id=%s", (connection,)).fetchone(),
                         ("approved-tenant",))
        with self.assertRaises(MigrationError):
            verify_schema(self.db, self.migrations[:18])


class LocalSourceMaintenanceTests(IdentityMigrationFixture):
    def setUp(self):
        super().setUp()
        migrate(self.dsn)
        self.assertIsNotNone(self.db.execute("SELECT to_regclass('public.ingest_alert')").fetchone()[0],
                             "source operations require a persistent alert ledger")
        self.connection, = self.db.execute("""INSERT INTO public.source_connection(provider,provider_tenant_key,credential_ref)
              VALUES ('DINGTALK','fixture-tenant','env:KB_TEST_PROFILE') RETURNING id""").fetchone()
        self.space, = self.db.execute("INSERT INTO public.kb_space(code,name,kind) VALUES ('A','Private park','PARK') RETURNING id").fetchone()
        self.now, = self.db.execute("SELECT clock_timestamp()").fetchone()

    def scope(self, key, *, expired=False):
        scope, = self.db.execute("""INSERT INTO public.source_scope(connection_id,space_id,selector,history_from,authorization_ref,
                                                                    authorization_expires_at)
               VALUES (%s,%s,%s::jsonb,%s,'approved confidential reference',%s) RETURNING id""",
            (self.connection, self.space, json.dumps({"kind": "CONVERSATION", "ids": [key]}), self.now - timedelta(hours=4),
             self.now - timedelta(seconds=1) if expired else None)).fetchone()
        return Schedule(scope_id=scope, first_from=self.now - timedelta(hours=3))

    def test_sweep_files_only_approved_scopes_and_reuses_alert_id_until_resolution(self):
        from app.source_maintenance import acknowledge, sweep

        due, expired, unlisted = self.scope("cid-due"), self.scope("cid-expired", expired=True), self.scope("cid-outside", expired=True)
        backlog = self.scope("cid-stalled")
        run, = self.db.execute("""INSERT INTO public.ingest_run(scope_id,kind,state,trace_id,started_at)
              VALUES (%s,'INCREMENTAL','QUEUED','run-backlog',%s) RETURNING id""",
              (backlog.scope_id, self.now - timedelta(hours=2))).fetchone()
        with self.db.transaction():
            enqueue(self.db, event_type="INGEST_DISCOVER", aggregate_id=run, dedupe_key="fixture-stalled",
                    trace_id="run-backlog", payload={"runId": str(run)})
        self.db.execute("UPDATE public.outbox_event SET created_at=%s,next_run_at=%s WHERE dedupe_key='fixture-stalled'",
                        (self.now - timedelta(hours=2), self.now - timedelta(hours=2)))
        settings = [due, expired, backlog]
        with self.assertLogs("app.source_maintenance", level="WARNING") as logs:
            first = sweep(self.db, settings, backlog_seconds=3600)
        self.assertNotIn("approved confidential reference", " ".join(logs.output))
        self.assertEqual({alert.code for alert in first}, {"SOURCE_AUTHORIZATION_EXPIRED", "INGEST_RUN_BACKLOG"})
        self.assertNotIn(unlisted.scope_id, {alert.scope_id for alert in first})
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.ingest_run WHERE scope_id=%s", (due.scope_id,)).fetchone(), (1,))
        expiry = next(alert for alert in first if alert.scope_id == expired.scope_id)
        self.assertEqual({alert.id for alert in sweep(self.db, settings, backlog_seconds=3600)}, {alert.id for alert in first})
        self.assertTrue(acknowledge(self.db, expiry.id, "ops-ticket-123", uuid4().hex))
        self.assertFalse(acknowledge(self.db, expiry.id, "ops-ticket-123", uuid4().hex))
        self.assertNotIn(expiry.id, {alert.id for alert in sweep(self.db, settings, backlog_seconds=3600)})
        audit = self.db.execute("SELECT count(*) FROM public.audit_event WHERE resource_id=%s AND action='INGEST_ALERT_ACKNOWLEDGE'", (expiry.id,)).fetchone()
        self.assertEqual(audit, (1,))
        self.db.execute("UPDATE public.source_scope SET authorization_expires_at=NULL WHERE id=%s", (expired.scope_id,))
        sweep(self.db, settings, backlog_seconds=3600)
        self.assertEqual(self.db.execute("SELECT resolved_at IS NOT NULL FROM public.ingest_alert WHERE id=%s", (expiry.id,)).fetchone(), (True,))
        self.db.execute("UPDATE public.source_scope SET authorization_expires_at=%s WHERE id=%s", (self.now, expired.scope_id))
        reopened = next(alert for alert in sweep(self.db, settings, backlog_seconds=3600) if alert.scope_id == expired.scope_id)
        self.assertNotEqual(expiry.id, reopened.id)
        self.db.execute("UPDATE public.outbox_event SET next_run_at=clock_timestamp() WHERE dedupe_key='fixture-stalled'")
        self.assertEqual([alert.id for alert in sweep(self.db, settings, backlog_seconds=3600)], [reopened.id])

    def test_archival_failures_keep_attempt_trace_and_resolve_after_recovery(self):
        from app.source_maintenance import acknowledge, sweep

        settings = self.scope("cid-media")
        run, = self.db.execute("""INSERT INTO public.ingest_run(scope_id,kind,state,trace_id)
              VALUES (%s,'BACKFILL','NEEDS_ATTENTION','run-original') RETURNING id""", (settings.scope_id,)).fetchone()
        for code, state in (("UPLOAD_SHA256_MISMATCH", "FAILED"), ("INGEST_SOURCE_READ_INTERRUPTED", "FAILED"),
                            ("MINUTES_NOT_GENERATED", "NOT_GENERATED")):
            item, = self.db.execute("""INSERT INTO public.ingest_item(run_id,discovered_key,artifact_kind,acquisition_mode,state,error_code)
                  VALUES (%s,%s,'CHAT_ATTACHMENT','API',%s,%s) RETURNING id""", (run, code, state, code)).fetchone()
            with self.db.transaction():
                enqueue(self.db, event_type="INGEST_ARCHIVE", aggregate_id=item, dedupe_key=f"fixture:{code}",
                        trace_id=f"attempt-{code}", payload={})
        alerts = sweep(self.db, [settings], backlog_seconds=3600)
        self.assertEqual({(alert.code, alert.trace_id) for alert in alerts}, {
            ("UPLOAD_SHA256_MISMATCH", "attempt-UPLOAD_SHA256_MISMATCH"),
            ("INGEST_SOURCE_READ_INTERRUPTED", "attempt-INGEST_SOURCE_READ_INTERRUPTED"),
        })
        interrupted = next(alert for alert in alerts if alert.code == "INGEST_SOURCE_READ_INTERRUPTED")
        self.assertTrue(acknowledge(self.db, interrupted.id, "ops-ticket-456", uuid4().hex))
        self.db.execute("UPDATE public.ingest_run SET state='RUNNING' WHERE id=%s", (run,))
        self.db.execute("UPDATE public.ingest_item SET state='PENDING',phase='RETRY',error_code=NULL WHERE run_id=%s AND error_code='UPLOAD_SHA256_MISMATCH'", (run,))
        self.assertEqual(sweep(self.db, [settings], backlog_seconds=3600), [])
        self.db.execute("UPDATE public.source_scope SET authorization_expires_at=%s WHERE id=%s", (self.now, settings.scope_id))
        self.assertEqual([alert.code for alert in sweep(self.db, [settings], backlog_seconds=3600)], ["SOURCE_AUTHORIZATION_EXPIRED"])
        self.assertEqual(self.db.execute("SELECT resolved_at FROM public.ingest_alert WHERE id=%s", (interrupted.id,)).fetchone(), (None,))
        self.db.execute("UPDATE public.source_scope SET authorization_expires_at=NULL WHERE id=%s", (settings.scope_id,))
        for artifact, name in self.db.execute("SELECT id,discovered_key FROM public.ingest_item WHERE run_id=%s AND state IN ('PENDING','FAILED')", (run,)):
            item, = self.db.execute("""INSERT INTO public.kb_item(space_id,kind,title,name_key)
                           VALUES (%s,'CHAT_ATTACHMENT',%s,%s) RETURNING id""", (self.space, name, name)).fetchone()
            version, = self.db.execute("INSERT INTO public.kb_version(item_id,version_no) VALUES (%s,1) RETURNING id", (item,)).fetchone()
            self.db.execute("UPDATE public.ingest_item SET state='STORED',error_code=NULL,item_id=%s,version_id=%s WHERE id=%s", (item, version, artifact))
        self.db.execute("UPDATE public.ingest_run SET state='NEEDS_ATTENTION' WHERE id=%s", (run,))
        self.assertEqual(sweep(self.db, [settings], backlog_seconds=3600), [])
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.ingest_alert WHERE resolved_at IS NOT NULL").fetchone(), (3,))

    def test_terminal_incremental_window_holds_schedule_until_explicit_replay(self):
        from app.source_maintenance import acknowledge, sweep

        settings = self.scope("cid-failed-checkpoint")
        self.assertEqual(sweep(self.db, [settings], backlog_seconds=3600), [])
        run, start, end = self.db.execute("SELECT id,window_start,window_end FROM public.ingest_run WHERE scope_id=%s", (settings.scope_id,)).fetchone()
        self.db.execute("UPDATE public.outbox_event SET state='FAILED',error_code='INGEST_SOURCE_READ_INTERRUPTED' WHERE aggregate_id=%s", (run,))
        self.assertEqual(enqueue_scheduled(self.db, settings, "one-shot"), ("CHECKPOINT_FAILED", run))
        alert, = sweep(self.db, [settings], backlog_seconds=3600)
        self.assertEqual((alert.subject_id, alert.code), (run, "INGEST_SOURCE_READ_INTERRUPTED"))
        self.assertTrue(acknowledge(self.db, alert.id, "ops-ticket-789", uuid4().hex))
        self.db.execute("UPDATE public.source_scope SET revision=revision+1 WHERE id=%s", (settings.scope_id,))
        self.db.execute("UPDATE public.source_connection SET revision=revision+1 WHERE id=%s", (self.connection,))
        self.assertEqual(sweep(self.db, [settings], backlog_seconds=3600), [])
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.ingest_run WHERE scope_id=%s", (settings.scope_id,)).fetchone(), (1,))
        self.assertEqual(self.db.execute("SELECT resolved_at FROM public.ingest_alert WHERE id=%s", (alert.id,)).fetchone(), (None,))

        def submit(window_start, window_end):
            with self.db.transaction():
                scope = lock_scope_for_run(self.db, settings.scope_id, "retry")
                spec = RunRequest(kind="INCREMENTAL", **{"from": window_start, "to": window_end})
                return begin_run(self.db, scope, spec, None, "retry")

        with self.assertRaises(AuthError) as skipped:
            submit(end, end + timedelta(minutes=30))
        self.assertEqual(skipped.exception.reason, "INGEST_INCREMENTAL_REPLAY_REQUIRED")
        replay = submit(start, end)
        self.db.execute("UPDATE public.outbox_event SET state='FAILED',error_code='UPSTREAM_UNAVAILABLE' WHERE aggregate_id=%s", (replay,))
        self.assertEqual(sweep(self.db, [settings], backlog_seconds=3600), [])
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.ingest_alert WHERE scope_id=%s", (settings.scope_id,)).fetchone(), (1,))
        recovered = submit(start, end)
        adapter = SimpleNamespace(discover=lambda _scope, _start, stop, _cursor: CapturePage((), {"complete": True, "through": stop.isoformat()}))
        worker = OutboxWorker(self.db, {DISCOVER: lambda db, task: discover_page(db, task, {"DINGTALK": adapter})})
        self.assertTrue(worker.run_once())
        self.assertEqual(self.db.execute("SELECT state FROM public.ingest_run WHERE id=%s", (recovered,)).fetchone(), ("COMPLETED",))
        self.assertEqual(sweep(self.db, [settings], backlog_seconds=3600), [])
        self.assertEqual(self.db.execute("SELECT resolved_at IS NOT NULL FROM public.ingest_alert WHERE id=%s", (alert.id,)).fetchone(), (True,))
        self.assertEqual(self.db.execute("SELECT window_start FROM public.ingest_run WHERE scope_id=%s AND state='QUEUED'", (settings.scope_id,)).fetchall(), [(end,)])
