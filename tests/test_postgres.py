import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from psycopg.errors import CheckViolation, ForeignKeyViolation, UniqueViolation

from app.config import require_database_url
from app.migrate import MIGRATIONS_DIRECTORY, MigrationError, load_migrations, migrate, verify_schema

SCHEMA_TABLES = {
    "api_idempotency",
    "audit_event",
    "auth_request",
    "auth_session",
    "ingest_item",
    "ingest_run",
    "kb_blob",
    "kb_conversation",
    "kb_item",
    "kb_item_grant",
    "kb_meeting",
    "kb_message",
    "kb_preview",
    "kb_search_chunk",
    "kb_space",
    "kb_space_role",
    "kb_system_admin",
    "kb_transcript_segment",
    "kb_version",
    "org_membership",
    "org_sync_state",
    "org_unit",
    "org_user",
    "outbox_event",
    "source_connection",
    "source_object",
    "source_scope",
    "source_user_link",
    "upload_session",
}


class PostgreSQLTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.database_url = require_database_url("TEST_DATABASE_URL")

    def setUp(self) -> None:
        self.db = self.enterContext(psycopg.connect(self.database_url, autocommit=True, connect_timeout=5))

    def insert_space(self) -> UUID:
        return self.db.execute(
            "INSERT INTO public.kb_space (code, name, kind) VALUES (%s, 'Test park', 'PARK') RETURNING id",
            (f"test-{uuid4().hex}",),
        ).fetchone()[0]

    def insert_item(self, space_id: UUID, kind: str, title: str) -> UUID:
        return self.db.execute(
            "INSERT INTO public.kb_item (space_id, kind, title, name_key) VALUES (%s, %s, %s, %s) RETURNING id",
            (space_id, kind, title, title.casefold()),
        ).fetchone()[0]

    def insert_source_connection(self) -> UUID:
        return self.db.execute(
            """
            INSERT INTO public.source_connection (provider, provider_tenant_key, credential_ref)
            VALUES ('DINGTALK', %s, 'test-fixture') RETURNING id
            """,
            (f"test-{uuid4().hex}",),
        ).fetchone()[0]

    def insert_source_scope(self, connection_id: UUID, space_id: UUID) -> UUID:
        return self.db.execute(
            """
            INSERT INTO public.source_scope (connection_id, space_id, selector, history_from, authorization_ref)
            VALUES (%s, %s, '{}'::jsonb, CURRENT_TIMESTAMP, 'test-fixture') RETURNING id
            """,
            (connection_id, space_id),
        ).fetchone()[0]

    def assert_constraint(
        self,
        error_type: type[psycopg.Error],
        constraint: str,
        query: str,
        parameters: tuple,
    ) -> None:
        with self.assertRaises(error_type) as raised, self.db.transaction():
            self.db.execute(query, parameters)
        self.assertEqual(raised.exception.diag.constraint_name, constraint)

    def test_migration_history_and_application_tables(self) -> None:
        migrations = load_migrations()
        verify_schema(self.db, migrations)
        tables = self.db.execute(
            "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public'"
        ).fetchall()
        self.assertEqual(SCHEMA_TABLES - {name for (name,) in tables}, set())
        self.assertEqual(len(SCHEMA_TABLES), 29)
        indexes = self.db.execute(
            "SELECT indexname FROM pg_catalog.pg_indexes WHERE schemaname = 'public'"
        ).fetchall()
        self.assertLessEqual(
            {
                "kb_folder_name_unique",
                "kb_search_chunk_terms_idx",
                "kb_source_version_unique",
                "ingest_running_scope_unique",
                "outbox_event_next_run_idx",
                "outbox_event_expired_lease_idx",
            },
            {name for (name,) in indexes},
        )

    def test_migrations_are_idempotent(self) -> None:
        self.assertEqual(migrate(self.database_url), [])

    def test_organization_membership_and_role_subjects(self) -> None:
        with self.db.transaction(force_rollback=True):
            corp_a, corp_b = uuid4().hex, uuid4().hex
            self.db.execute("INSERT INTO public.org_sync_state (corp_id) VALUES (%s), (%s)", (corp_a, corp_b))
            user = self.db.execute(
                """
                INSERT INTO public.org_user (corp_id, ding_user_id, display_name, status)
                VALUES (%s, 'test-user', 'Test user', 'ACTIVE') RETURNING id
                """,
                (corp_a,),
            ).fetchone()[0]
            unit = self.db.execute(
                """
                INSERT INTO public.org_unit (corp_id, kind, ding_unit_id, name)
                VALUES (%s, 'DEPARTMENT', 'test-org-unit', 'Test team') RETURNING id
                """,
                (corp_b,),
            ).fetchone()[0]
            self.assert_constraint(
                ForeignKeyViolation,
                "org_membership_user_fk",
                "INSERT INTO public.org_membership (corp_id, unit_id, user_id) VALUES (%s, %s, %s)",
                (corp_b, unit, user),
            )
            space = self.insert_space()
            self.assert_constraint(
                CheckViolation,
                "kb_space_role_subject_check",
                """
                INSERT INTO public.kb_space_role (space_id, user_id, unit_id, role)
                VALUES (%s, %s, %s, 'VIEWER')
                """,
                (space, user, unit),
            )
            grant = "INSERT INTO public.kb_space_role (space_id, user_id, role) VALUES (%s, %s, 'VIEWER')"
            self.db.execute(grant, (space, user))
            self.assert_constraint(UniqueViolation, "kb_space_role_unique", grant, (space, user))

    def test_catalog_rejects_foreign_parents_versions_and_duplicate_roots(self) -> None:
        with self.db.transaction(force_rollback=True):
            park_a, park_b = self.insert_space(), self.insert_space()
            folder = self.insert_item(park_a, "FOLDER", "Archive")
            item_a = self.insert_item(park_a, "DOCUMENT", "Document A")
            item_b = self.insert_item(park_b, "DOCUMENT", "Document B")
            self.assert_constraint(
                ForeignKeyViolation,
                "kb_item_parent_fk",
                "UPDATE public.kb_item SET parent_id = %s WHERE id = %s",
                (folder, item_b),
            )
            self.assert_constraint(
                UniqueViolation,
                "kb_folder_name_unique",
                """
                INSERT INTO public.kb_item (space_id, kind, title, name_key)
                VALUES (%s, 'FOLDER', 'Archive', 'archive')
                """,
                (park_a,),
            )
            blob = self.db.execute(
                """
                INSERT INTO public.kb_blob (bucket, object_key, sha256, size_bytes, content_type)
                VALUES ('test-fixture', %s, %s, 12, 'text/plain') RETURNING id
                """,
                (uuid4().hex, "a" * 64),
            ).fetchone()[0]
            version = self.db.execute(
                """
                INSERT INTO public.kb_version (item_id, version_no, blob_id, source_revision_key)
                VALUES (%s, 1, %s, 'source-revision-1') RETURNING id
                """,
                (item_a, blob),
            ).fetchone()[0]
            self.assert_constraint(
                ForeignKeyViolation,
                "kb_item_current_version_fk",
                "UPDATE public.kb_item SET current_version_id = %s WHERE id = %s",
                (version, item_b),
            )
            self.assert_constraint(
                UniqueViolation,
                "kb_source_version_unique",
                "INSERT INTO public.kb_version (item_id, version_no, blob_id, source_revision_key) VALUES (%s, 2, %s, %s)",
                (item_a, blob, "source-revision-1"),
            )

    def test_source_scope_and_stored_artifact_constraints(self) -> None:
        with self.db.transaction(force_rollback=True):
            connection_a, connection_b = self.insert_source_connection(), self.insert_source_connection()
            scope = self.insert_source_scope(connection_a, self.insert_space())
            self.assert_constraint(
                ForeignKeyViolation,
                "source_object_scope_fk",
                """
                INSERT INTO public.source_object (connection_id, scope_id, kind, external_key)
                VALUES (%s, %s, 'DOCUMENT', 'test-document')
                """,
                (connection_b, scope),
            )
            run = self.db.execute(
                """
                INSERT INTO public.ingest_run (scope_id, kind, trace_id)
                VALUES (%s, 'BACKFILL', 'test-trace') RETURNING id
                """,
                (scope,),
            ).fetchone()[0]
            self.assert_constraint(
                CheckViolation,
                "ingest_item_stored_version_check",
                """
                INSERT INTO public.ingest_item (run_id, discovered_key, artifact_kind, acquisition_mode, state)
                VALUES (%s, 'test-recording', 'MEETING_RECORDING', 'API', 'STORED')
                """,
                (run,),
            )

    def delete_running_scope_fixture(self, scope_id: UUID, connection_id: UUID, space_id: UUID) -> None:
        with self.db.transaction():
            self.db.execute("DELETE FROM public.ingest_run WHERE scope_id = %s", (scope_id,))
            self.db.execute("DELETE FROM public.source_scope WHERE id = %s", (scope_id,))
            self.db.execute("DELETE FROM public.source_connection WHERE id = %s", (connection_id,))
            self.db.execute("DELETE FROM public.kb_space WHERE id = %s", (space_id,))

    def test_only_one_running_ingest_run_per_scope_under_concurrency(self) -> None:
        with self.db.transaction():
            space = self.insert_space()
            source = self.insert_source_connection()
            scope = self.insert_source_scope(source, space)
        self.addCleanup(self.delete_running_scope_fixture, scope, source, space)

        insert_run = """
            INSERT INTO public.ingest_run (scope_id, kind, state, trace_id)
            VALUES (%s, 'INCREMENTAL', 'RUNNING', %s)
        """
        with (
            psycopg.connect(self.database_url, autocommit=True, connect_timeout=5) as first,
            psycopg.connect(self.database_url, autocommit=True, connect_timeout=5) as second,
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            second.execute("SET lock_timeout = '5s'")
            second_pid = second.info.backend_pid
            with first.transaction():
                first.execute(insert_run, (scope, "test-first"))
                concurrent_insert = executor.submit(second.execute, insert_run, (scope, "test-second"))
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    blockers = self.db.execute("SELECT pg_blocking_pids(%s)", (second_pid,)).fetchone()[0]
                    if first.info.backend_pid in blockers:
                        break
                    time.sleep(0.02)
                else:
                    self.fail("The second transaction did not reach the uniqueness check concurrently")

            with self.assertRaises(UniqueViolation) as raised:
                concurrent_insert.result(timeout=5)
            self.assertEqual(raised.exception.diag.constraint_name, "ingest_running_scope_unique")
        count = self.db.execute(
            "SELECT count(*) FROM public.ingest_run WHERE scope_id = %s AND state = 'RUNNING'",
            (scope,),
        ).fetchone()[0]
        self.assertEqual(count, 1)

    def copy_migrations(self, directory: Path) -> None:
        for path in MIGRATIONS_DIRECTORY.glob("*.sql"):
            (directory / path.name).write_bytes(path.read_bytes())

    def test_changed_applied_migration_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            self.copy_migrations(directory)
            first = directory / load_migrations()[0].filename
            with first.open("a", encoding="utf-8") as file:
                file.write("\n-- Edited after application.\n")
            with self.assertRaisesRegex(MigrationError, "Migration history differs"):
                migrate(self.database_url, directory)

    def test_failed_migration_rolls_back_schema_and_history(self) -> None:
        probe = f"test_migration_probe_{uuid4().hex}"
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            self.copy_migrations(directory)
            version = len(load_migrations()) + 1
            failing_file = directory / f"{version:04d}_failure_probe.sql"
            failing_file.write_text(
                f"CREATE TABLE public.{probe} (id integer PRIMARY KEY);\nSELECT 1 / 0;\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(MigrationError, "SQLSTATE 22012"):
                migrate(self.database_url, directory)
        table, history_exists = self.db.execute(
            """
            SELECT to_regclass(%s), EXISTS (SELECT 1 FROM public.schema_migrations WHERE version = %s)
            """,
            (f"public.{probe}", version),
        ).fetchone()
        self.assertIsNone(table)
        self.assertFalse(history_exists)
