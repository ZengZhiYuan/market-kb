import json
import logging
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Event
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import psycopg

from app.config import require_database_url
from app.dingtalk import DingTalkClient, DingTalkConfig
from app.org_directory import Department, DirectorySnapshot, DingTalkDirectory, Employee, Role, RoleAssignment
from app.org_sync import OrgSyncError, main, publish_snapshot, synchronize


class DirectoryFixture:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []
        self.lose_scope_at_end = False
        self.stall_employee_cursor = False
        self.mixed_employee_departments = False
        self.employee_disabled = False
        self.scope_reads = 0

    def send(self, step, request):
        url = urlsplit(request.full_url)
        body = json.loads(request.data) if request.data else {}
        self.calls.append((url.path, body.get("cursor", body.get("offset", 0))))
        if step == "app_token":
            return {"accessToken": "fixture-directory-token"}
        assert parse_qs(url.query)["access_token"] == ["fixture-directory-token"]
        if url.path == "/auth/scopes":
            assert request.get_method() == "GET"
            self.scope_reads += 1
            root = 11 if self.lose_scope_at_end and self.scope_reads % 2 == 0 else 1
            return {"errcode": 0, "auth_org_scopes": {"authed_dept": [root]}}
        if url.path == "/topapi/v2/department/get":
            return {"errcode": 0, "result": {"dept_id": 1, "name": "Group", "parent_id": 0}}
        if url.path == "/topapi/v2/department/listsub":
            departments = [
                {"dept_id": 11, "name": "Park A", "parent_id": 1},
                {"dept_id": 21, "name": "Park B", "parent_id": 1},
            ]
            return {"errcode": 0, "result": departments if body["dept_id"] == 1 else []}
        if url.path == "/topapi/v2/user/list":
            department, cursor = body["dept_id"], body["cursor"]
            assert body["contain_access_limit"] is True
            departments = [department] if self.mixed_employee_departments else [11, 21]
            employee = {
                "userid": "employee-1", "name": "Fixture Employee", "active": "true",
                "dept_id_list": departments, "disable_status": self.employee_disabled,
            }
            if department == 11 and cursor == 0:
                return {"errcode": 0, "result": {"list": [employee], "has_more": True, "next_cursor": 3}}
            if department == 11:
                return {"errcode": 0, "result": {
                    "list": [], "has_more": self.stall_employee_cursor, "next_cursor": 3,
                }}
            return {"errcode": 0, "result": {"list": [employee] if department == 21 else [], "has_more": False}}
        if url.path == "/topapi/role/list":
            if body["offset"] == 0:
                return {"errcode": 0, "result": {"list": [{"roles": [{"id": 81, "name": "Editor"}]}], "hasMore": True}}
            assert body["offset"] == 1
            return {"errcode": 0, "result": {"list": [{"roles": [{"id": 82, "name": "Viewer"}]}], "hasMore": False}}
        assert url.path == "/topapi/role/simplelist"
        if body["role_id"] == 81 and body["offset"] == 0:
            return {"errcode": 0, "result": {
                "list": [{"userid": "employee-1", "manageScopes": [{"dept_id": 11}]}],
                "hasMore": True, "nextCursor": 4,
            }}
        if body["role_id"] == 81:
            assert body["offset"] == 4
        return {"errcode": 0, "result": {"list": [], "hasMore": False}}


class OrganizationSyncPostgreSQLTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.database_url = require_database_url("TEST_DATABASE_URL")

    def setUp(self) -> None:
        self.db = self.enterContext(psycopg.connect(self.database_url, autocommit=True, connect_timeout=5))
        self.corp_id = f"org-fixture-{uuid4().hex}"
        self.addCleanup(self.clean_database)
        self.fixture = DirectoryFixture()
        config = DingTalkConfig(
            self.corp_id, "fixture-app", "synthetic-secret", "http://127.0.0.1/auth/dingtalk/callback"
        )
        self.directory = DingTalkDirectory(DingTalkClient(config, send=self.fixture.send))

    def clean_database(self) -> None:
        with self.db.transaction():
            self.db.execute("DELETE FROM public.audit_event WHERE details ->> 'corpId' = %s", (self.corp_id,))
            self.db.execute("DELETE FROM public.org_membership WHERE corp_id = %s", (self.corp_id,))
            self.db.execute("DELETE FROM public.org_user WHERE corp_id = %s", (self.corp_id,))
            self.db.execute("DELETE FROM public.org_unit WHERE corp_id = %s", (self.corp_id,))
            self.db.execute("DELETE FROM public.org_sync_state WHERE corp_id = %s", (self.corp_id,))

    def run_sync(self, read_snapshot=None):
        return synchronize(self.database_url, self.corp_id, read_snapshot or self.directory.read_snapshot)

    def checkpoint(self):
        return self.db.execute(
            """
            SELECT revision, cursor, last_success_at, last_full_at FROM public.org_sync_state WHERE corp_id = %s
            """,
            (self.corp_id,),
        ).fetchone()

    def test_full_bootstrap_walks_department_and_role_pages_and_keeps_roles_scoped(self) -> None:
        result = self.run_sync()
        self.assertEqual((result.mode, result.revision), ("FULL", 1))
        self.assertIn(("/topapi/v2/user/list", 3), self.fixture.calls)
        self.assertIn(("/topapi/role/list", 1), self.fixture.calls)
        self.assertIn(("/topapi/role/simplelist", 4), self.fixture.calls)
        self.assertEqual(self.fixture.calls.count(("/auth/scopes", 0)), 2)
        with self.db.cursor() as cursor:
            cursor.execute(
                """
                SELECT ou.kind, ou.ding_unit_id, m.role_scope_department_ids
                FROM public.org_membership m JOIN public.org_unit ou ON ou.id = m.unit_id
                WHERE m.corp_id = %s ORDER BY ou.kind, ou.ding_unit_id
                """,
                (self.corp_id,),
            )
            self.assertEqual(cursor.fetchall(), [
                ("DEPARTMENT", "11", []), ("DEPARTMENT", "21", []), ("ROLE", "81", ["11"]),
            ])

    def test_incremental_only_writes_differences_and_daily_full_repairs_local_drift(self) -> None:
        self.assertEqual(self.run_sync().mode, "FULL")
        first_checkpoint = self.checkpoint()
        stable = self.run_sync()
        self.assertEqual(stable.mode, "INCREMENTAL")
        self.assertTrue(all(value == 0 for value in stable.changes.values()))
        self.assertEqual(self.checkpoint()[1], first_checkpoint[1])
        self.assertGreater(self.checkpoint()[2], first_checkpoint[2])
        self.assertEqual(self.checkpoint()[3], first_checkpoint[3])

        self.db.execute(
            "UPDATE public.org_unit SET name = 'Drifted name' WHERE corp_id = %s AND ding_unit_id = '11'",
            (self.corp_id,),
        )
        self.db.execute(
            "UPDATE public.org_sync_state SET last_full_at = clock_timestamp() - interval '25 hours' WHERE corp_id = %s",
            (self.corp_id,),
        )
        result = self.run_sync()
        self.assertEqual(result.mode, "FULL")
        self.assertEqual(result.changes["units"], 1)
        self.assertEqual(self.db.execute(
            "SELECT name FROM public.org_unit WHERE corp_id = %s AND ding_unit_id = '11'", (self.corp_id,)
        ).fetchone()[0], "Park A")
        self.assertGreater(self.checkpoint()[3], first_checkpoint[3])

    def test_missing_department_or_role_is_inactivated_and_old_membership_is_removed(self) -> None:
        self.assertEqual(self.run_sync().mode, "FULL")
        reduced = DirectorySnapshot(
            self.corp_id,
            (Department("21", "Park B", "1"), Department("1", "Group", None)),
            (Role("82", "Viewer"),),
            (Employee("employee-1", "Fixture Employee", True, ("21",), (RoleAssignment("82"),)),),
        )
        result = self.run_sync(lambda: reduced)
        self.assertEqual(result.mode, "INCREMENTAL")
        self.assertEqual(result.changes["membershipsRemoved"], 2)
        self.assertEqual(self.db.execute(
            "SELECT ding_unit_id FROM public.org_unit WHERE corp_id = %s AND NOT active ORDER BY ding_unit_id",
            (self.corp_id,),
        ).fetchall(), [("11",), ("81",)])

    def test_failed_source_pages_or_reduced_scope_do_not_publish_partial_data(self) -> None:
        self.run_sync()
        previous = self.checkpoint()
        self.fixture.stall_employee_cursor = True
        with self.assertLogs("app.org_sync", level="ERROR") as logs, self.assertRaisesRegex(
            OrgSyncError, "DINGTALK_PAGINATION_STALLED"
        ):
            self.run_sync()
        self.assertIn("directory_employee", logs.output[0])
        self.assertNotIn("fixture-directory-token", " ".join(logs.output))
        self.assertEqual(self.checkpoint(), previous)
        self.fixture.stall_employee_cursor = False
        self.fixture.scope_reads = 0
        self.fixture.lose_scope_at_end = True
        with self.assertLogs("app.org_sync", level="ERROR"), self.assertRaisesRegex(
            OrgSyncError, "DINGTALK_ROOT_SCOPE_REQUIRED"
        ):
            self.run_sync()
        self.assertEqual(self.checkpoint(), previous)
        status = self.db.execute(
            "SELECT status, error_code FROM public.org_sync_state WHERE corp_id = %s", (self.corp_id,)
        ).fetchone()
        self.assertEqual(status, ("ERROR", "DINGTALK_ROOT_SCOPE_REQUIRED"))

    def test_inconsistent_department_pages_cannot_publish_a_false_dual_assignment(self) -> None:
        self.run_sync()
        previous = self.checkpoint()
        self.fixture.mixed_employee_departments = True
        with self.assertLogs("app.org_sync", level="ERROR"), self.assertRaisesRegex(
            OrgSyncError, "DINGTALK_EMPLOYEE_ROSTER_CHANGED"
        ):
            self.run_sync()
        self.assertEqual(self.checkpoint(), previous)

    def test_employee_account_disabled_by_provider_loses_memberships(self) -> None:
        self.run_sync()
        self.fixture.employee_disabled = True
        result = self.run_sync()
        self.assertEqual(result.changes["membershipsRemoved"], 3)
        self.assertEqual(self.db.execute(
            "SELECT status FROM public.org_user WHERE corp_id = %s", (self.corp_id,),
        ).fetchone()[0], "DISABLED")

    def test_late_observation_rolls_back_and_keeps_last_success(self) -> None:
        self.run_sync()
        previous = self.checkpoint()
        self.fixture.employee_disabled = True

        def delayed_publish(connection, snapshot, fingerprint, checkpoint, mode, observed_at, trace_id):
            return publish_snapshot(
                connection, snapshot, fingerprint, checkpoint, mode, observed_at - timedelta(minutes=16), trace_id
            )

        with patch("app.org_sync.publish_snapshot", side_effect=delayed_publish):
            with self.assertLogs("app.org_sync", level="ERROR"), self.assertRaisesRegex(
                OrgSyncError, "ORG_OBSERVATION_STALE"
            ):
                self.run_sync()
        self.assertEqual(self.checkpoint(), previous)
        self.assertEqual(self.db.execute(
            "SELECT status FROM public.org_user WHERE corp_id = %s", (self.corp_id,),
        ).fetchone()[0], "ACTIVE")

    def test_sync_entrypoint_returns_status_for_success_and_failed_scope(self) -> None:
        with (
            patch("app.org_sync.DingTalkConfig.from_env", return_value=self.directory.client.config),
            patch("app.org_sync.require_database_url", return_value=self.database_url),
            patch("app.org_sync.DingTalkDirectory", return_value=self.directory),
            patch("app.org_sync.logging.basicConfig"),
            patch("sys.argv", ["app.org_sync", "--full"]),
            self.assertLogs("app.org_sync", level="INFO"),
        ):
            with self.assertRaises(SystemExit) as success:
                main()
            self.assertEqual(success.exception.code, 0)
            self.assertEqual(self.checkpoint()[0], 1)
            self.fixture.lose_scope_at_end = True
            with self.assertRaises(SystemExit) as failure:
                main()
            self.assertEqual(failure.exception.code, 1)
            self.assertEqual(self.checkpoint()[0], 1)

    def test_database_write_failure_rolls_back_directory_and_records_reason(self) -> None:
        self.run_sync()
        previous = self.checkpoint()
        snapshot = self.directory.read_snapshot()
        malformed = replace(
            snapshot,
            departments=tuple(replace(department, name="Should roll back") for department in snapshot.departments),
            employees=(replace(snapshot.employees[0], name="Invalid\0Name"),),
        )
        with self.assertLogs("app.org_sync", level="ERROR") as logs, self.assertRaisesRegex(
            OrgSyncError, "ORG_DATABASE_ERROR"
        ):
            self.run_sync(lambda: malformed)
        self.assertIn("org_sync_sql_error", logs.output[0])
        self.assertEqual(self.checkpoint(), previous)
        self.assertEqual(self.db.execute(
            "SELECT name FROM public.org_unit WHERE corp_id = %s AND ding_unit_id = '11'", (self.corp_id,)
        ).fetchone()[0], "Park A")
        self.assertEqual(self.db.execute(
            """
            SELECT result, reason_code FROM public.audit_event
            WHERE details ->> 'corpId' = %s ORDER BY created_at DESC LIMIT 1
            """,
            (self.corp_id,),
        ).fetchone(), ("FAILED", "ORG_DATABASE_ERROR"))

    def test_concurrent_sync_skips_second_reader_of_same_organization(self) -> None:
        reading, release = Event(), Event()

        def wait_for_fixture():
            reading.set()
            if not release.wait(timeout=5):
                raise RuntimeError("Timed out waiting for test to release directory read")
            return self.directory.read_snapshot()

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.run_sync, wait_for_fixture)
            try:
                self.assertTrue(reading.wait(timeout=5))
                with self.assertLogs("app.org_sync", level="INFO") as logs:
                    self.assertIsNone(self.run_sync(lambda: self.fail("Concurrent source read")))
                self.assertIn("org_sync_busy", logs.output[0])
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=5).revision, 1)
