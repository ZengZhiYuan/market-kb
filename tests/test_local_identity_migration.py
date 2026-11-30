import hashlib
import os
import secrets
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.errors import CheckViolation, ForeignKeyViolation, NotNullViolation, UniqueViolation
from psycopg.types.json import Jsonb
from starlette.requests import Request

from app.audit import append_audit
from app.dingtalk import DingTalkConfig
from app.ingest import RunRequest, begin_run, run_record
from app.item_access import ItemAccess
from app.migrate import MIGRATIONS_DIRECTORY, MigrationError, load_migrations, migrate, verify_schema
from app.policy_routes import SourceIdentityUpdate, update_identity
from app.source_acl import SourceACL, apply_snapshot
from app.source_scopes import load_scope
from app.web_auth import AuthError, digest_token, read_web_session
from app.workbuddy_auth import (
    SCOPE, Form, OAuthFailure, WorkBuddyConfig, exchange_code, load_intent, read_agent_actor, rotate_refresh,
)


class IdentityMigrationFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.admin_dsn = os.environ.get("TEST_IDENTITY_ADMIN_DATABASE_URL")
        if not cls.admin_dsn:
            raise unittest.SkipTest("TEST_IDENTITY_ADMIN_DATABASE_URL requires an isolated PostgreSQL fixture")

    def setUp(self) -> None:
        admin = self.enterContext(psycopg.connect(self.admin_dsn, autocommit=True, connect_timeout=5))
        name = f"kb_identity_{uuid4().hex}"
        database = sql.Identifier(name)
        admin.execute(sql.SQL("CREATE DATABASE {}").format(database))
        self.addCleanup(admin.execute, sql.SQL("DROP DATABASE {}").format(database))
        self.dsn = make_conninfo(self.admin_dsn, dbname=name)
        self.db = self.enterContext(psycopg.connect(self.dsn, autocommit=True, connect_timeout=5))
        self.files = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.migrations = load_migrations()
        for migration in self.migrations[:13]:
            shutil.copyfile(MIGRATIONS_DIRECTORY / migration.filename, self.files / migration.filename)

    def add_migration(self, version: int) -> str:
        filename = self.migrations[version - 1].filename
        shutil.copyfile(MIGRATIONS_DIRECTORY / filename, self.files / filename)
        return filename

    def legacy_user(self) -> UUID:
        self.db.execute(
            "INSERT INTO public.org_sync_state (corp_id, status, last_success_at) VALUES ('legacy', 'READY', now())"
        )
        return self.db.execute(
            """
            INSERT INTO public.org_user (corp_id, ding_user_id, display_name, status)
            VALUES ('legacy', 'legacy-operator', 'Historical user', 'ACTIVE') RETURNING id
            """
        ).fetchone()[0]

    def snapshot(self, table: str) -> list:
        query = sql.SQL("SELECT to_jsonb(row_data) FROM public.{} row_data ORDER BY 1").format(sql.Identifier(table))
        return self.db.execute(query).fetchall()


class LocalIdentityMigrationTests(IdentityMigrationFixture):
    def test_clean_install_enforces_local_subjects_and_credentials(self) -> None:
        self.add_migration(14)
        expected = self.migrations[:14]
        self.assertEqual(migrate(self.dsn, self.files), [migration.filename for migration in expected])
        verify_schema(self.db, expected)
        self.assertEqual(migrate(self.dsn, self.files), [])
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.kb_user").fetchone(), (0,))

        create_user = """
            INSERT INTO public.kb_user (login_name, login_name_key, display_name)
            VALUES (%s, %s, 'Fixture user') RETURNING id, status
        """
        user, state = self.db.execute(create_user, ("Test.User", "test.user")).fetchone()
        self.assertEqual(state, "PENDING")
        with self.assertRaises(UniqueViolation):
            self.db.execute(create_user, ("TEST.USER", "test.user"))
        with self.assertRaises(CheckViolation):
            self.db.execute("UPDATE public.kb_user SET status = 'ACTIVE' WHERE id = %s", (user,))

        space, = self.db.execute(
            "INSERT INTO public.kb_space (code, name, kind) VALUES ('A', 'Park A', 'PARK') RETURNING id"
        ).fetchone()
        assign_role = "INSERT INTO public.kb_space_role (space_id, user_id, role) VALUES (%s, %s, %s)"
        self.db.execute(assign_role, (space, user, "VIEWER"))
        with self.assertRaises(UniqueViolation):
            self.db.execute(assign_role, (space, user, "EDITOR"))
        with self.assertRaises(ForeignKeyViolation):
            self.db.execute(assign_role, (space, uuid4(), "VIEWER"))

        issue_enrollment = """
            INSERT INTO public.auth_enrollment (user_id, issued_by, kind, token_digest, expires_at)
            VALUES (%s, %s, 'ACTIVATE', %s, now() + interval '1 hour')
        """
        self.db.execute(issue_enrollment, (user, user, "a" * 64))
        with self.assertRaises(UniqueViolation):
            self.db.execute(issue_enrollment, (user, user, "b" * 64))
        self.db.execute("UPDATE public.auth_enrollment SET revoked_at = now() WHERE user_id = %s", (user,))
        self.db.execute(issue_enrollment, (user, user, "b" * 64))

        create_session = """
            INSERT INTO public.auth_session (user_id, client_id, client_kind, identity_source, credential_digest, expires_at)
            VALUES (%s, 'web-fixture', 'WEB', %s, %s, now() + interval '1 hour')
        """
        digest = "c" * 64
        self.db.execute(create_session, (user, "LOCAL", digest))
        with self.assertRaises(UniqueViolation):
            self.db.execute(create_session, (user, "LOCAL", digest))
        with self.assertRaises(CheckViolation):
            self.db.execute(create_session, (user, "DINGTALK", "d" * 64))

    def test_upgrade_preserves_uuid_and_revokes_legacy_authorization(self) -> None:
        self.assertEqual(len(migrate(self.dsn, self.files)), 13)
        self.db.execute(
            """
            INSERT INTO public.org_sync_state (corp_id, status, revision, last_success_at)
            VALUES ('legacy', 'READY', 1, now())
            """
        )
        users = dict(self.db.execute(
            """
            INSERT INTO public.org_user (corp_id, ding_user_id, display_name, status)
            VALUES ('legacy', 'operator', 'Same name', 'ACTIVE'), ('legacy', 'departed', 'Same name', 'DISABLED')
            RETURNING ding_user_id, id
            """
        ).fetchall())
        active, inactive = users["operator"], users["departed"]
        space, = self.db.execute(
            "INSERT INTO public.kb_space (code, name, kind) VALUES ('A', 'Park A', 'PARK') RETURNING id"
        ).fetchone()
        unit, = self.db.execute(
            """
            INSERT INTO public.org_unit (corp_id, kind, ding_unit_id, name)
            VALUES ('legacy', 'DEPARTMENT', 'legacy-unit', 'Legacy team') RETURNING id
            """
        ).fetchone()
        bindings = self.db.execute(
            """
            INSERT INTO public.kb_space_role (space_id, user_id, unit_id, include_descendants, role, granted_by)
            VALUES (%s, %s, NULL, false, 'VIEWER', %s), (%s, %s, NULL, false, 'EDITOR', %s),
                   (%s, NULL, %s, true, 'VIEWER', %s)
            RETURNING id, user_id, unit_id, include_descendants, role, granted_by
            """,
            (space, active, inactive, space, active, inactive, space, unit, inactive),
        ).fetchall()
        self.db.execute("INSERT INTO public.kb_system_admin (user_id, granted_by) VALUES (%s, %s)", (active, inactive))

        dingtalk = DingTalkConfig("legacy", "legacy-web", "fixture", "https://kb.test/auth/dingtalk/callback")
        workbuddy = WorkBuddyConfig("legacy-mcp", "fixture-secret-not-for-production", "https://workbuddy.test/callback",
                                    "https://kb.test", require_pkce=False)
        web, access, refresh, code, resume, browser, state = (secrets.token_urlsafe(32) for _ in range(7))
        self.db.execute(
            """
            INSERT INTO public.auth_session (user_id, client_id, client_kind, credential_digest, expires_at,
                                             scopes, audience, refresh_digest, refresh_expires_at)
            VALUES (%s, %s, 'WEB', %s, now() + interval '1 hour', '{}', NULL, NULL, NULL),
                   (%s, %s, 'MCP', %s, now() + interval '1 hour', %s, %s, %s, now() + interval '1 day')
            """,
            (active, dingtalk.client_id, digest_token(web), active, workbuddy.client_id, digest_token(access),
             [SCOPE], workbuddy.audience, digest_token(refresh)),
        )
        insert_request = """
            INSERT INTO public.auth_request (kind, digest, client_id, redirect_uri, user_id, context, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, now() + interval '1 hour')
        """
        self.db.execute(insert_request, ("DINGTALK_STATE", digest_token(state), dingtalk.client_id,
                                        dingtalk.redirect_uri, None, Jsonb({})))
        self.db.execute(insert_request, ("MCP_LOGIN", digest_token(resume), workbuddy.client_id,
                                        workbuddy.redirect_uri, None,
                                        Jsonb({"audience": workbuddy.audience, "browser": digest_token(browser)})))
        self.db.execute(insert_request, ("OAUTH_CODE", digest_token(code), workbuddy.client_id,
                                        workbuddy.redirect_uri, active, Jsonb({"audience": workbuddy.audience, "scope": SCOPE})))
        bearer = Request({"type": "http", "headers": [(b"authorization", f"Bearer {access}".encode())]})
        self.assertEqual(read_web_session(self.db, dingtalk, web, "fixture").user_id, active)
        self.assertEqual(read_agent_actor(self.db, bearer, workbuddy, "legacy", "fixture")[0], active)
        load_intent(self.db, workbuddy, resume, browser, "fixture")

        migration = self.add_migration(14)
        self.assertEqual(migrate(self.dsn, self.files), [migration])
        self.assertEqual(migrate(self.dsn, self.files), [])
        verify_schema(self.db, self.migrations[:14])
        subjects = self.db.execute("SELECT id, login_name, password_hash, status FROM public.kb_user").fetchall()
        self.assertCountEqual(subjects, [(active, None, None, "DISABLED"), (inactive, None, None, "DISABLED")])
        self.assertCountEqual(bindings, self.db.execute(
            """
            SELECT id, user_id, unit_id, include_descendants, role, granted_by
            FROM public.kb_space_role WHERE revoked_at IS NOT NULL
            """
        ).fetchall())
        self.assertEqual(self.db.execute("SELECT user_id, revoked_at IS NOT NULL FROM public.kb_system_admin").fetchall(),
                         [(active, True)])
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.auth_session WHERE revoked_at IS NOT NULL").fetchone(), (2,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.auth_request WHERE consumed_at IS NOT NULL").fetchone(), (3,))

        self.db.execute(
            """
            UPDATE public.kb_user SET login_name = 'operator', login_name_key = 'operator', status = 'PENDING'
            WHERE id = %s
            """,
            (active,),
        )
        self.db.execute(
            "INSERT INTO public.kb_space_role (space_id, user_id, role) VALUES (%s, %s, 'VIEWER')",
            (space, active),
        )
        self.assertEqual(self.db.execute(
            "SELECT user_id, role FROM public.kb_space_role WHERE revoked_at IS NULL"
        ).fetchall(), [(active, "VIEWER")])

        with self.assertRaisesRegex(AuthError, "WEB_SESSION_REVOKED"):
            read_web_session(self.db, dingtalk, web, "fixture")
        with self.assertRaisesRegex(OAuthFailure, "WORKBUDDY_TOKEN_INACTIVE"):
            read_agent_actor(self.db, bearer, workbuddy, "legacy", "fixture")
        with self.assertRaisesRegex(OAuthFailure, "WORKBUDDY_BROWSER_FLOW_INVALID"):
            load_intent(self.db, workbuddy, resume, browser, "fixture")
        with self.assertRaisesRegex(OAuthFailure, "WORKBUDDY_CODE_BINDING_INVALID"):
            exchange_code(self.db, Form({"code": code, "redirect_uri": workbuddy.redirect_uri}, "fixture"),
                          workbuddy, "legacy", access, refresh)
        with self.assertRaisesRegex(OAuthFailure, "WORKBUDDY_REFRESH_INVALID"):
            rotate_refresh(self.db, Form({"refresh_token": refresh}, "fixture"), workbuddy, "legacy", access, refresh)
        with self.assertRaises(NotNullViolation):
            self.db.execute(insert_request, ("DINGTALK_STATE", "f" * 64, dingtalk.client_id,
                                            dingtalk.redirect_uri, None, Jsonb({})))


class CatalogIdentityMigrationTests(IdentityMigrationFixture):
    user_refs = {
        "kb_item": "created_by",
        "kb_version": "created_by",
        "kb_item_grant": "user_id",
        "upload_session": "user_id",
        "api_idempotency": "user_id",
        "audit_event": "actor_user_id",
    }

    def add_document(self, space: UUID, parent: UUID | None, title: str, actor: UUID, mode: str) -> UUID:
        return self.db.execute(
            """
            INSERT INTO public.kb_item (space_id, parent_id, kind, title, name_key, created_by, access_mode,
                                        policy_evidence_ref)
            VALUES (%s, %s, 'DOCUMENT', %s, %s, %s, %s, 'fixture-approval') RETURNING id
            """,
            (space, parent, title, title.casefold(), actor, mode),
        ).fetchone()[0]

    def add_file_versions(self, document: UUID, count: int, actor: UUID) -> list[UUID]:
        versions = []
        for number in range(1, count + 1):
            key = f"{document.hex}-{number}.txt"
            content = f"fixture version {number}\n".encode()
            (self.files / key).write_bytes(content)
            blob, = self.db.execute(
                """
                INSERT INTO public.kb_blob (bucket, object_key, sha256, size_bytes, content_type)
                VALUES ('fixture', %s, %s, %s, 'text/plain') RETURNING id
                """,
                (key, hashlib.sha256(content).hexdigest(), len(content)),
            ).fetchone()
            version, = self.db.execute(
                """
                INSERT INTO public.kb_version (item_id, version_no, blob_id, created_by, released_at)
                VALUES (%s, %s, %s, %s, now()) RETURNING id
                """,
                (document, number, blob, actor),
            ).fetchone()
            versions.append(version)
        self.db.execute("UPDATE public.kb_item SET state='ACTIVE', current_version_id=%s WHERE id=%s",
                        (versions[-1], document))
        return versions

    def test_clean_install_through_catalog_identity_migration(self) -> None:
        self.add_migration(14)
        self.add_migration(15)
        self.assertEqual(len(migrate(self.dsn, self.files)), 15)
        verify_schema(self.db, self.migrations[:15])
        self.assertEqual(migrate(self.dsn, self.files), [])

    def test_upgrade_preserves_catalog_history_and_suspends_legacy_unit_grants(self) -> None:
        migrate(self.dsn, self.files)
        historical = self.legacy_user()
        self.add_migration(14)
        migrate(self.dsn, self.files)
        spaces = dict(self.db.execute(
            """
            INSERT INTO public.kb_space (code, name, kind) VALUES ('A', 'Park A', 'PARK'), ('B', 'Park B', 'PARK')
            RETURNING code, id
            """
        ).fetchall())
        space, foreign_space = spaces["A"], spaces["B"]
        self.db.execute("INSERT INTO public.kb_space_role (space_id, user_id, role) VALUES (%s, %s, 'VIEWER')",
                        (space, historical))
        unit, = self.db.execute(
            """
            INSERT INTO public.org_unit (corp_id, kind, ding_unit_id, name)
            VALUES ('legacy', 'DEPARTMENT', 'legacy-unit', 'Legacy team') RETURNING id
            """
        ).fetchone()
        self.db.execute("INSERT INTO public.org_membership (corp_id, unit_id, user_id) VALUES ('legacy', %s, %s)",
                        (unit, historical))
        folders = dict(self.db.execute(
            """
            INSERT INTO public.kb_item (space_id, kind, title, name_key, state, access_mode, policy_evidence_ref, created_by)
            VALUES (%s, 'FOLDER', 'Restricted', 'restricted', 'ACTIVE', 'PUBLISHED', 'fixture-approval', %s),
                   (%s, 'FOLDER', 'Foreign', 'foreign', 'ACTIVE', 'INHERIT', NULL, NULL) RETURNING name_key, id
            """,
            (space, historical, foreign_space),
        ).fetchall())
        restricted, foreign_folder = folders["restricted"], folders["foreign"]
        self.db.execute(
            """
            INSERT INTO public.kb_item_grant (item_id, unit_id, include_descendants, action)
            SELECT %s, %s, true, action FROM unnest(ARRAY['VIEW', 'PREVIEW', 'DOWNLOAD']) AS action
            """,
            (restricted, unit),
        )
        child = self.add_document(space, restricted, "Restricted file", historical, "INHERIT")
        child_version, = self.add_file_versions(child, 1, historical)
        document = self.add_document(space, None, "Published file", historical, "PUBLISHED")
        old_version, current_version = self.add_file_versions(document, 2, historical)
        self.db.execute("INSERT INTO public.kb_item_grant (item_id, user_id, version_id, action) VALUES (%s, %s, %s, 'VIEW')",
                        (document, historical, current_version))
        self.db.execute(
            """
            INSERT INTO public.upload_session (user_id, space_id, target_item_id, expected_version_id, file_name,
                declared_content_type, declared_size_bytes, declared_sha256, staging_key, staging_bucket,
                multipart_id, completion_parts, state, expires_at, result_version_id, trace_id)
            SELECT %s, %s, %s, %s, 'fixture.txt', b.content_type, b.size_bytes, b.sha256, 'staging/fixture.txt',
                'fixture-staging', 'upload-id', '[{"partNumber":1,"eTag":"fixture"}]'::jsonb,
                'COMPLETED', now() + interval '1 hour', v.id, 'legacy-upload-trace'
            FROM public.kb_version v JOIN public.kb_blob b ON b.id = v.blob_id WHERE v.id = %s
            """,
            (historical, space, document, old_version, current_version),
        )
        self.db.execute(
            """
            INSERT INTO public.api_idempotency (user_id, operation, request_key, request_digest, result_ref, status_code, expires_at)
            VALUES (%s, 'UPLOAD', 'legacy-key', %s, 'legacy-upload-trace', 200, now() + interval '1 hour')
            """,
            (historical, "a" * 64),
        )
        with self.db.transaction():
            append_audit(self.db, actor_kind="USER", actor_user_id=historical, space_id=space, resource_id=document,
                         version_id=current_version, action="UPLOAD", result="SUCCESS", trace_id="legacy-upload-trace",
                         details={"versionId": str(current_version)})
            append_audit(self.db, actor_kind="SYSTEM", action="UPLOAD_CHECK", result="FAILED",
                         trace_id="legacy-system-trace", reason_code="FIXTURE_FAILURE")
            access = ItemAccess(self.db, "legacy", historical, "fixture-before-migration")
            self.assertEqual(access.read(child, "DOWNLOAD").version_id, child_version)

        tables = ("kb_user", "kb_version", "kb_blob", "kb_item_grant", "upload_session", "api_idempotency")
        before = {table: self.snapshot(table) for table in tables}
        prior_audit = self.snapshot("audit_event")
        history = self.db.execute("SELECT * FROM public.schema_migrations ORDER BY version").fetchall()

        migration = self.add_migration(15)
        self.assertEqual(migrate(self.dsn, self.files), [migration])
        self.assertEqual(migrate(self.dsn, self.files), [])
        verify_schema(self.db, self.migrations[:15])
        self.assertEqual(self.db.execute("SELECT * FROM public.schema_migrations WHERE version <= 14 ORDER BY version").fetchall(), history)
        for table, snapshot in before.items():
            with self.subTest(table=table):
                self.assertEqual(self.snapshot(table), snapshot)
        self.assertEqual(self.db.execute("SELECT status FROM public.kb_user WHERE id=%s", (historical,)).fetchone(),
                         ("DISABLED",))
        for key, sha256, size in self.db.execute("SELECT object_key, sha256, size_bytes FROM public.kb_blob"):
            content = (self.files / key).read_bytes()
            self.assertEqual((hashlib.sha256(content).hexdigest(), len(content)), (sha256, size))
        self.assertEqual(self.db.execute("SELECT state, current_version_id FROM public.kb_item WHERE id=%s", (document,)).fetchone(),
                         ("ACTIVE", current_version))
        self.assertEqual(self.db.execute("SELECT state, revision FROM public.kb_item WHERE id=%s", (restricted,)).fetchone(),
                         ("PENDING", 1))
        event, = self.db.execute("SELECT to_jsonb(a) FROM public.audit_event a WHERE action='ITEM_POLICY_MIGRATION_REVIEW_REQUIRED'").fetchone()
        self.assertEqual((event["actor_user_id"], event["resource_id"], event["reason_code"]),
                         (None, str(restricted), "LEGACY_ORG_UNIT_GRANT"))
        self.assertTrue(event["trace_id"])
        self.assertCountEqual(self.snapshot("audit_event"), prior_audit + [(event,)])
        with self.db.transaction():
            access = ItemAccess(self.db, "legacy", historical, "fixture-after-migration")
            with self.assertRaisesRegex(AuthError, "ITEM_STATE_NOT_READABLE"):
                access.read(child, "DOWNLOAD", child_version)
        with self.assertRaises(ForeignKeyViolation):
            self.db.execute("UPDATE public.kb_item SET parent_id=%s WHERE id=%s", (foreign_folder, child))
        with self.assertRaises(ForeignKeyViolation):
            self.db.execute("UPDATE public.kb_item SET current_version_id=%s WHERE id=%s", (child_version, document))

        local, = self.db.execute(
            "INSERT INTO public.kb_user (login_name, login_name_key, display_name) VALUES ('local','local','Local') RETURNING id"
        ).fetchone()
        for table, column in self.user_refs.items():
            query = sql.SQL("UPDATE public.{} SET {} = %s WHERE {} = %s").format(
                sql.Identifier(table), sql.Identifier(column), sql.Identifier(column),
            )
            with self.subTest(table=table), self.db.transaction(force_rollback=True):
                self.assertGreater(self.db.execute(query, (local, historical)).rowcount, 0)
                with self.assertRaises(ForeignKeyViolation), self.db.transaction():
                    self.db.execute(query, (uuid4(), local))

    def test_upgrade_rolls_back_when_audit_actor_has_no_local_uuid(self) -> None:
        self.add_migration(14)
        migrate(self.dsn, self.files)
        legacy = self.legacy_user()
        with self.db.transaction():
            append_audit(self.db, actor_kind="USER", actor_user_id=legacy, action="UPLOAD", result="SUCCESS",
                         trace_id="unmapped-audit-actor")
        audit = self.snapshot("audit_event")
        migration = self.add_migration(15)
        with self.assertRaisesRegex(MigrationError, "SQLSTATE 23503") as raised:
            migrate(self.dsn, self.files)
        self.assertEqual(raised.exception.__cause__.diag.constraint_name, "audit_event_actor_user_id_fkey")
        verify_schema(self.db, self.migrations[:14])
        self.assertEqual(self.snapshot("audit_event"), audit)
        self.assertEqual(self.db.execute(
            "SELECT confrelid::regclass::text FROM pg_constraint WHERE conname = 'kb_item_created_by_fkey'"
        ).fetchone(), ("org_user",))
        self.db.execute("INSERT INTO public.kb_user (id, display_name, status) VALUES (%s, 'Verified UUID', 'DISABLED')", (legacy,))
        self.assertEqual(migrate(self.dsn, self.files), [migration])
        self.assertEqual(self.snapshot("audit_event"), audit)


class SourceIdentityMigrationTests(IdentityMigrationFixture):
    def add_source_baseline(self) -> None:
        self.add_migration(14)
        self.add_migration(15)
        migrate(self.dsn, self.files)

    def add_source(self) -> tuple[UUID, UUID, UUID, UUID]:
        space, = self.db.execute("INSERT INTO public.kb_space (code,name,kind) VALUES ('A','Park A','PARK') RETURNING id").fetchone()
        connections = dict(self.db.execute(
            """
            INSERT INTO public.source_connection (provider, provider_tenant_key, credential_ref, revision)
            VALUES ('FEISHU','tenant-a','fixture:a',5), ('FEISHU','tenant-b','fixture:b',8)
            RETURNING provider_tenant_key, id
            """
        ).fetchall())
        conn = connections["tenant-a"]
        scope, = self.db.execute(
            """
            INSERT INTO public.source_scope (connection_id,space_id,selector,history_from,authorization_ref,cursor,last_success_at,revision)
            VALUES (%s,%s,'{"kind":"DOCUMENT_FOLDER","ids":["folder-a"]}', now()-interval '3 hours', 'fixture-scope',
                    '{"pageToken":"next-page","seq":42}', now(), 9) RETURNING id
            """,
            (conn, space),
        ).fetchone()
        return space, conn, connections["tenant-b"], scope

    def test_clean_install_through_source_identity_migration(self) -> None:
        self.add_migration(14)
        self.add_migration(15)
        self.add_migration(16)
        self.assertEqual(len(migrate(self.dsn, self.files)), 16)
        verify_schema(self.db, self.migrations[:16])
        self.assertEqual(migrate(self.dsn, self.files), [])

    def test_upgrade_preserves_source_history_and_requires_fresh_authorization(self) -> None:
        migrate(self.dsn, self.files)
        user = self.legacy_user()
        self.add_source_baseline()
        space, conn, other_conn, scope_id = self.add_source()
        self.db.execute("INSERT INTO public.kb_space_role (space_id,user_id,role) VALUES (%s,%s,'SPACE_ADMIN')", (space, user))
        links = dict(self.db.execute(
            """
            INSERT INTO public.source_user_link (connection_id,external_user_key,user_id,state,verification_ref,verified_by,verified_at)
            VALUES (%s,'external-a',%s,'VERIFIED','old-proof',%s,now()), (%s,'old-pending',%s,'PENDING',NULL,NULL,NULL),
                   (%s,'unverified',%s,'PENDING',NULL,NULL,NULL) RETURNING external_user_key,id
            """,
            (conn, user, user, conn, user, conn, user),
        ).fetchall())
        other_link, = self.db.execute(
            """
            INSERT INTO public.source_user_link (connection_id,external_user_key,user_id,state)
            VALUES (%s,'external-a',%s,'REVOKED') RETURNING id
            """,
            (other_conn, user),
        ).fetchone()
        source, = self.db.execute(
            "INSERT INTO public.source_object (connection_id,scope_id,kind,external_key) VALUES (%s,%s,'DOCUMENT','doc-a') RETURNING id",
            (conn, scope_id),
        ).fetchone()
        item, = self.db.execute(
            """
            INSERT INTO public.kb_item (space_id,kind,title,name_key,source_object_id,access_mode,policy_checked_at,policy_valid_until)
            VALUES (%s,'DOCUMENT','Archived document','archived document',%s,'SOURCE',now()-interval '2 minutes',
                    now()+interval '1 hour') RETURNING id
            """,
            (space, source),
        ).fetchone()
        version, = self.db.execute(
            """
            INSERT INTO public.kb_version (item_id,version_no,body_text,source_revision_key,released_at)
            VALUES (%s,1,'fixture body','revision-one',now()) RETURNING id
            """,
            (item,),
        ).fetchone()
        self.db.execute("UPDATE public.kb_item SET state='ACTIVE',current_version_id=%s WHERE id=%s", (version, item))
        self.db.execute(
            """
            INSERT INTO public.kb_item_grant (item_id,source_user_link_id,version_id,action)
            SELECT %s,link_id,%s,action FROM unnest(%s::uuid[]) AS link_id CROSS JOIN unnest(ARRAY['VIEW','DOWNLOAD']) AS action
            """,
            (item, version, [links["external-a"], links["old-pending"]]),
        )
        run, = self.db.execute(
            """
            INSERT INTO public.ingest_run (scope_id,kind,state,requested_by,cursor_before,cursor_after,scope_revision,
                                          connection_revision,trace_id,discovery_finished_at,finished_at)
            VALUES (%s,'INCREMENTAL','COMPLETED',%s,'{"seq":41}','{"pageToken":"next-page","seq":42}',9,5,
                    'historical-run',now(),now()) RETURNING id
            """,
            (scope_id, user),
        ).fetchone()
        self.db.execute(
            """
            INSERT INTO public.ingest_run (scope_id,kind,state,cursor_after,scope_revision,connection_revision,trace_id)
            VALUES (%s,'BACKFILL','COMPLETED','{"offset":10}',9,5,'scheduled-run')
            """,
            (scope_id,),
        )
        self.db.execute(
            """
            INSERT INTO public.ingest_item (run_id,source_object_id,discovered_key,artifact_kind,source_revision_key,
                                           acquisition_mode,state,item_id,version_id)
            VALUES (%s,%s,'doc-a','DOCUMENT','revision-one','API','STORED',%s,%s)
            """,
            (run, source, item, version),
        )
        with self.db.transaction():
            self.assertEqual(ItemAccess(self.db, "legacy", user, "before").read(item, "DOWNLOAD", version).version_id, version)

        tables = ("kb_user", "source_connection", "source_scope", "source_object", "ingest_run", "ingest_item",
                  "kb_item", "kb_version", "kb_item_grant")
        previous = {table: self.snapshot(table) for table in tables}
        previous_links = {row[0]["id"]: row[0] for row in self.snapshot("source_user_link")}
        migration = self.add_migration(16)
        self.assertEqual(migrate(self.dsn, self.files), [migration])
        self.assertEqual(migrate(self.dsn, self.files), [])
        verify_schema(self.db, self.migrations[:16])
        for table, snapshot in previous.items():
            with self.subTest(table=table):
                self.assertEqual(self.snapshot(table), snapshot)
        review_links = {str(links["external-a"]), str(links["old-pending"])}
        for (mapping,) in self.snapshot("source_user_link"):
            self.assertEqual(bool(mapping.pop("revoked_at")), mapping["id"] in review_links)
            old = previous_links[mapping["id"]]
            expected = {**old, "state": "REVOKED"} if mapping["id"] in review_links else old
            self.assertEqual(mapping, expected)
        audits = self.db.execute(
            "SELECT resource_id,reason_code,trace_id FROM public.audit_event WHERE action='SOURCE_LINK_MIGRATION_REVIEW_REQUIRED'"
        ).fetchall()
        self.assertEqual({str(resource) for resource, _, _ in audits}, review_links)
        self.assertTrue(all(reason == "LEGACY_SOURCE_IDENTITY" and trace for _, reason, trace in audits))
        self.assertEqual(self.db.execute("SELECT state FROM public.source_user_link WHERE id=%s", (other_link,)).fetchone(), ("REVOKED",))

        now = datetime.now(timezone.utc)
        scope = load_scope(self.db, scope_id, "fixture")
        acl = SourceACL.model_validate({
            "authorizationRef": "fresh-source-acl", "checkedAt": now - timedelta(seconds=1),
            "validUntil": now + timedelta(minutes=10),
            "versions": [{"versionId": version, "grants": [{"externalUserKey": "unverified", "actions": ["VIEW", "DOWNLOAD"]}]}],
        })
        with self.db.transaction():
            access = ItemAccess(self.db, "legacy", user, "after")
            with self.assertRaisesRegex(AuthError, "ITEM_VIEW_FORBIDDEN"):
                access.read(item, "DOWNLOAD", version)
            with self.assertRaisesRegex(AuthError, "SOURCE_ACL_USER_NOT_VERIFIED"):
                apply_snapshot(access, item, 0, scope, acl, "after")
        for key in ("external-a", "old-pending"):
            update = SourceIdentityUpdate.model_validate({
                "externalUserKey": key, "userId": user, "state": "VERIFIED", "verificationRef": "local-review",
            })
            with self.db.transaction():
                self.assertEqual(update_identity(self.db, conn, "ACTIVE", "legacy", user, update, "reverify")[0], links[key])
                with self.assertRaisesRegex(AuthError, "ITEM_VIEW_FORBIDDEN"):
                    ItemAccess(self.db, "legacy", user, "reverify").read(item, "DOWNLOAD", version)
        self.assertEqual(self.snapshot("kb_item_grant"), [])
        approved = acl.model_dump(by_alias=True)
        approved["versions"][0]["grants"][0]["externalUserKey"] = "external-a"
        with self.db.transaction():
            apply_snapshot(ItemAccess(self.db, "legacy", user, "fresh"), item, 0, scope,
                           SourceACL.model_validate(approved), "fresh")
            self.assertEqual(ItemAccess(self.db, "legacy", user, "fresh").read(item, "DOWNLOAD", version).version_id, version)

        operator, = self.db.execute(
            "INSERT INTO public.kb_user (login_name,login_name_key,display_name) VALUES ('operator','operator','Local') RETURNING id"
        ).fetchone()
        with self.assertRaises(UniqueViolation):
            self.db.execute("INSERT INTO public.source_user_link (connection_id,external_user_key) VALUES (%s,'external-a')", (conn,))
        with self.assertRaises(CheckViolation):
            self.db.execute(
                """
                INSERT INTO public.source_user_link (connection_id,external_user_key,state,user_id,verification_ref,verified_at)
                VALUES (%s,'missing-verifier','VERIFIED',%s,'fixture',now())
                """,
                (conn, operator),
            )
        self.db.execute("UPDATE public.source_user_link SET user_id=%s,verified_by=%s WHERE id=%s", (operator, operator, other_link))
        with self.db.transaction():
            spec = RunRequest.model_validate({"kind": "INCREMENTAL", "from": now - timedelta(minutes=5), "to": now})
            next_run = begin_run(self.db, scope, spec, operator, "next-run")
            self.assertEqual(run_record(self.db, next_run).cursor_before, {"pageToken": "next-page", "seq": 42})
        self.assertEqual(self.db.execute("SELECT requested_by FROM public.ingest_run WHERE id=%s", (next_run,)).fetchone(), (operator,))

    def test_upgrade_rolls_back_when_run_actor_has_no_local_uuid(self) -> None:
        self.add_source_baseline()
        legacy = self.legacy_user()
        _, _, _, scope = self.add_source()
        self.db.execute(
            "INSERT INTO public.ingest_run (scope_id,kind,requested_by,trace_id) VALUES (%s,'INCREMENTAL',%s,'missing-actor')",
            (scope, legacy),
        )
        runs = self.snapshot("ingest_run")
        self.add_migration(16)
        with self.assertRaisesRegex(MigrationError, "SQLSTATE 23503") as raised:
            migrate(self.dsn, self.files)
        self.assertEqual(raised.exception.__cause__.diag.constraint_name, "ingest_run_requested_by_fkey")
        verify_schema(self.db, self.migrations[:15])
        self.assertEqual(self.snapshot("ingest_run"), runs)
        self.assertEqual(self.db.execute(
            "SELECT confrelid::regclass::text FROM pg_constraint WHERE conname = 'source_user_link_verified_by_fkey'"
        ).fetchone(), ("org_user",))
