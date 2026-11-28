import hashlib
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import psycopg

from app.pilot_bootstrap import BootstrapError, PilotSpec, bootstrap
from app.pilot_restore import verify_objects
from app.object_storage import OSSStorage, StorageError
from test_uploads import MemoryStore


class PilotOpsTests(unittest.TestCase):
    def setUp(self):
        dsn = os.environ.get("TEST_DATABASE_URL")
        if not dsn:
            self.skipTest("TEST_DATABASE_URL is required")
        self.db = self.enterContext(psycopg.connect(dsn, autocommit=True))

    def test_bootstrap_validates_before_atomic_audited_grant_and_is_idempotent(self):
        if self.db.execute("SELECT EXISTS (SELECT FROM public.kb_system_admin)").fetchone()[0]:
            self.skipTest("Bootstrap verification requires an unconfigured test database")
        corp, trace = uuid4().hex, uuid4().hex
        code = f"park-{corp[:12]}"
        spec = PilotSpec(corp_id=corp, system_admin_ding_user_id="initial-admin", change_ref="FIXTURE-APPROVAL",
                         spaces=[{"code": code, "name": "测试景区", "kind": "PARK"}])
        with self.db.transaction(force_rollback=True):
            self.db.execute("INSERT INTO public.org_sync_state(corp_id,status,last_success_at) VALUES (%s,'READY',clock_timestamp())", (corp,))
            admin, = self.db.execute("""INSERT INTO public.org_user(corp_id,ding_user_id,display_name,status)
                                       VALUES (%s,'initial-admin','系统配置员','ACTIVE') RETURNING id""", (corp,)).fetchone()
            self.assertEqual(bootstrap(self.db, spec, trace, apply=False), (1, True))
            self.assertEqual(self.db.execute("SELECT count(*) FROM public.kb_space WHERE code=%s", (code,)).fetchone(), (0,))
            self.assertEqual(bootstrap(self.db, spec, trace, apply=True), (1, True))
            self.assertEqual(bootstrap(self.db, spec, trace, apply=True), (0, False))
            self.assertEqual(self.db.execute("SELECT count(*) FROM public.kb_space_role WHERE user_id=%s", (admin,)).fetchone(), (0,))
            self.assertEqual(self.db.execute("SELECT count(*) FROM public.audit_event WHERE trace_id=%s", (trace,)).fetchone(), (2,))
            amended = spec.model_copy(update={"spaces": [spec.spaces[0].model_copy(update={"kind": "GROUP"})]})
            with self.assertRaisesRegex(BootstrapError, "SPACE_CONFIGURATION_CONFLICT"):
                bootstrap(self.db, amended, trace, apply=True)
            self.db.execute("UPDATE public.org_sync_state SET last_success_at=clock_timestamp()-interval '16 minutes' WHERE corp_id=%s", (corp,))
            with self.assertRaisesRegex(BootstrapError, "ACTIVE_ADMIN_NOT_VERIFIED"):
                bootstrap(self.db, spec, trace, apply=True)

    def test_restored_object_verifier_checks_private_bytes_and_reports_mismatch(self):
        if self.db.execute("SELECT EXISTS (SELECT FROM public.kb_blob)").fetchone()[0]:
            self.skipTest("Restore verification requires an empty object catalog")
        storage = MemoryStore()
        content = b"restore-reference"
        path = f"test/{uuid4()}"
        blob, = self.db.execute("""INSERT INTO public.kb_blob(bucket,object_key,sha256,size_bytes,content_type)
                                   VALUES (%s,%s,%s,%s,'text/plain') RETURNING id""",
                                (storage.bucket, path, hashlib.sha256(content).hexdigest(), len(content))).fetchone()
        self.addCleanup(self.db.execute, "DELETE FROM public.kb_blob WHERE id=%s", (blob,))
        storage.objects[path] = content
        self.assertEqual(verify_objects(self.db, storage, "restore-good"), (1, 1, 0))
        storage.objects[path] = b"x" * len(content)
        with self.assertLogs("app.pilot_restore", level="ERROR") as log:
            self.assertEqual(verify_objects(self.db, storage, "restore-bad"), (1, 0, 1))
        self.assertIn("PILOT_RESTORE_FINGERPRINT_MISMATCH", log.output[0])
        self.assertNotIn(path, log.output[0])

    def test_final_inventory_reports_only_old_unregistered_objects_across_pages(self):
        from app.object_inventory import scan_final_objects

        client = Mock()
        bucket = 'fixture-inventory'
        cutoff = datetime(2026, 11, 27, tzinfo=timezone.utc)
        digest = hashlib.sha256(b'fixture').hexdigest()
        registered, unregistered, recent = [f'final/uploads/{uuid4()}/{digest}' for _ in range(3)]
        def entry(key, at):
            return SimpleNamespace(key=key, last_modified=at)
        client.list_objects_v2.side_effect = [
            SimpleNamespace(is_truncated=True, next_continuation_token='page-2', contents=[entry(registered, cutoff)]),
            SimpleNamespace(is_truncated=False, next_continuation_token=None, contents=[
                entry(unregistered, cutoff - timedelta(hours=2)), entry(recent, cutoff + timedelta(seconds=1)),
            ]),
        ]
        blob, = self.db.execute("""INSERT INTO public.kb_blob(bucket,object_key,sha256,size_bytes,content_type)
                                   VALUES (%s,%s,%s,7,'text/plain') RETURNING id""", (bucket, registered, digest)).fetchone()
        self.addCleanup(self.db.execute, 'DELETE FROM public.kb_blob WHERE id=%s', (blob,))
        with self.assertLogs('app.object_inventory', level='WARNING') as log:
            result = scan_final_objects(self.db, OSSStorage(client, bucket), 'inventory-fixture', cutoff)
        self.assertEqual(result, (3, 1, 1, 1))
        self.assertIn(unregistered, log.output[0])
        self.assertNotIn(recent, '\n'.join(log.output))
        self.assertEqual([call.args[0].continuation_token for call in client.list_objects_v2.call_args_list], [None, 'page-2'])
        self.assertEqual({call.args[0].prefix for call in client.list_objects_v2.call_args_list}, {'final/'})
        client.delete_object.assert_not_called()

    def test_final_inventory_rejects_incomplete_provider_pagination(self):
        from app.object_inventory import scan_final_objects

        client = Mock()
        client.list_objects_v2.return_value = SimpleNamespace(is_truncated=True, next_continuation_token=None, contents=[])
        with self.assertRaisesRegex(StorageError, 'OSS_LIST_PAGE_INVALID'):
            scan_final_objects(self.db, OSSStorage(client, 'fixture-inventory'), 'inventory-invalid', datetime(2026, 11, 27, tzinfo=timezone.utc))
