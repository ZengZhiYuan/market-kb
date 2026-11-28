import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch
from uuid import UUID, uuid4

from app.audit import append_audit
from app.org_directory import Department, DirectorySnapshot, Employee, Role, RoleAssignment
from app.org_sync import synchronize
from app.web_auth import SESSION_COOKIE
from test_web_auth import WebAuthFixture


class SpaceAccessIntegrationTests(WebAuthFixture, unittest.TestCase):
    def setUp(self) -> None:
        self.spaces = {}
        self.foreign_corp = f"fixture-foreign-{uuid4().hex}"
        super().setUp()
        self.directory = DirectorySnapshot(
            self.corp_id,
            (
                Department("1", "Group", None), Department("11", "Park A", "1"),
                Department("12", "Park A Operations", "11"), Department("13", "Park A Team", "12"),
                Department("21", "Park B", "1"), Department("22", "Park B Team", "21"),
                Department("31", "Head Office", "1"),
            ),
            (Role("81", "Park Editor"), Role("82", "Group Admin")),
            (
                Employee(self.employee_id, "Fixture Employee", True, ("31",)),
                Employee("park-a", "Park A Employee", True, ("13",), (RoleAssignment("81", ("13",)),)),
                Employee("park-b", "Park B Employee", True, ("22",), (RoleAssignment("81", ("21",)),)),
                Employee("dual", "Dual Assignment", True, ("13", "22")),
                Employee("named", "Named Employee", True, ("31",)),
                Employee("scoped-a", "Park A Role from Head Office", True, ("31",), (RoleAssignment("81", ("11",)),)),
                Employee("group", "Group Employee", True, ("31",), (RoleAssignment("82"),)),
            ),
        )
        synchronize(self.database_url, self.corp_id, lambda: self.directory)
        self.units = dict(self.db.execute(
            "SELECT ding_unit_id, id FROM public.org_unit WHERE corp_id = %s", (self.corp_id,)
        ).fetchall())
        self.users = dict(self.db.execute(
            "SELECT ding_user_id, id FROM public.org_user WHERE corp_id = %s", (self.corp_id,)
        ).fetchall())
        for code, name, kind in [("A", "Park A", "PARK"), ("B", "Park B", "PARK"), ("GROUP", "Group", "GROUP")]:
            self.spaces[code] = self.db.execute(
                "INSERT INTO public.kb_space (code, name, kind) VALUES (%s, %s, %s) RETURNING id",
                (f"fixture-{self.corp_id}-{code}", name, kind),
            ).fetchone()[0]
        self.db.execute("INSERT INTO public.kb_system_admin (user_id) VALUES (%s)", (self.user_pk,))
        self.admin, self.admin_csrf = self.login_as(self.employee_id)

    def clean_database(self) -> None:
        self.db.execute("DELETE FROM public.audit_event WHERE space_id = ANY(%s::uuid[])", (list(self.spaces.values()),))
        self.db.execute("DELETE FROM public.kb_space_role WHERE space_id = ANY(%s::uuid[])", (list(self.spaces.values()),))
        self.db.execute("DELETE FROM public.kb_space WHERE id = ANY(%s::uuid[])", (list(self.spaces.values()),))
        for table in ("api_idempotency", "kb_system_admin"):
            self.db.execute(
                f"DELETE FROM public.{table} WHERE user_id IN (SELECT id FROM public.org_user WHERE corp_id = %s)",
                (self.corp_id,),
            )
        self.db.execute("DELETE FROM public.org_user WHERE corp_id = %s", (self.foreign_corp,))
        self.db.execute("DELETE FROM public.org_sync_state WHERE corp_id = %s", (self.foreign_corp,))
        super().clean_database()

    def login_as(self, employee_id):
        self.provider.user_id = employee_id
        token = self.sign_in()
        return token, self.session(token)[2]["data"]["csrfToken"]

    def profile(self, token):
        status, headers, body = self.request("GET", "/api/v1/me", cookies={SESSION_COOKIE: token})
        self.assertEqual(status, 200, body)
        self.assertEqual(headers["Cache-Control"], "no-store")
        return body["data"]

    def space_roles(self, token):
        return {space["id"]: space["role"] for space in self.profile(token)["spaces"]}

    def change_binding(self, space, method, *, payload=None, binding_id=None, credentials=None, key=None):
        token, csrf = credentials or (self.admin, self.admin_csrf)
        path = f"/api/v1/admin/spaces/{space}/roles"
        if binding_id is not None:
            path = f"{path}/{binding_id}"
        return self.request(
            method, path, cookies={SESSION_COOKIE: token}, csrf=csrf, payload=payload,
            headers={"Idempotency-Key": key or uuid4().hex},
        )

    def set_binding(self, space, subject_type, subject, role="VIEWER", *, descendants=False, key=None):
        status, _, body = self.change_binding(
            space, "PUT", key=key, payload={
                "subjectType": subject_type, "subjectId": str(subject), "includeDescendants": descendants, "role": role,
            },
        )
        self.assertEqual(status, 200, body)
        return body

    def test_department_inheritance_uses_the_latest_tree_and_keeps_parks_isolated(self) -> None:
        park_a, park_b = self.spaces["A"], self.spaces["B"]
        self.set_binding(park_a, "DEPARTMENT", self.units["11"])
        self.set_binding(park_b, "DEPARTMENT", self.units["21"], descendants=True)
        a, _ = self.login_as("park-a")
        b, _ = self.login_as("park-b")
        dual, _ = self.login_as("dual")
        self.assertEqual(self.space_roles(a), {})
        self.set_binding(park_a, "DEPARTMENT", self.units["11"], descendants=True)
        self.assertEqual(self.space_roles(a), {str(park_a): "VIEWER"})
        self.assertEqual(self.space_roles(b), {str(park_b): "VIEWER"})
        self.assertEqual(self.space_roles(dual), {str(park_a): "VIEWER", str(park_b): "VIEWER"})

        moved = replace(self.directory, employees=tuple(
            replace(employee, department_ids=("22",)) if employee.id == "park-a" else employee
            for employee in self.directory.employees
        ))
        synchronize(self.database_url, self.corp_id, lambda: moved)
        self.assertEqual(self.space_roles(a), {str(park_b): "VIEWER"})
        self.db.execute("UPDATE public.kb_space SET active = false WHERE id = %s", (park_b,))
        self.assertEqual(self.space_roles(b), {})
        self.assertEqual(self.space_roles(dual), {str(park_a): "VIEWER"})

    def test_named_user_and_group_role_take_highest_approved_role(self) -> None:
        park_a, group_space = self.spaces["A"], self.spaces["GROUP"]
        named, _ = self.login_as("named")
        group, _ = self.login_as("group")
        self.assertEqual(self.space_roles(group), {})
        self.set_binding(park_a, "USER", self.users["named"])
        editor = self.set_binding(park_a, "USER", self.users["named"], "EDITOR")["data"]
        self.set_binding(group_space, "ROLE", self.units["82"], "SPACE_ADMIN")
        self.assertEqual(self.space_roles(named), {str(park_a): "EDITOR"})
        self.assertEqual(self.space_roles(group), {str(group_space): "SPACE_ADMIN"})

        key = uuid4().hex
        self.assertEqual(self.change_binding(group_space, "DELETE", binding_id=editor["id"], key=key)[0], 404)
        status, _, removal = self.change_binding(park_a, "DELETE", binding_id=editor["id"], key=key)
        self.assertEqual((status, removal["data"]), (200, {"id": editor["id"], "deleted": True}))
        self.assertEqual(self.change_binding(park_a, "DELETE", binding_id=editor["id"], key=key)[2], removal)
        self.assertEqual(self.space_roles(named), {str(park_a): "VIEWER"})
        self.assertEqual(self.db.execute(
            "SELECT details FROM public.audit_event WHERE trace_id = %s AND action = 'SPACE_ROLE_REVOKE'",
            (removal["traceId"],),
        ).fetchone()[0], {"before": editor, "after": None})

    def test_department_scoped_dingtalk_roles_cannot_cross_the_mapped_park(self) -> None:
        park_a, park_b = self.spaces["A"], self.spaces["B"]
        self.set_binding(park_a, "DEPARTMENT", self.units["11"], descendants=True)
        self.set_binding(park_b, "DEPARTMENT", self.units["21"], descendants=True)
        for space in (park_a, park_b, self.spaces["GROUP"]):
            self.set_binding(space, "ROLE", self.units["81"], "EDITOR")
        scoped_a, _ = self.login_as("scoped-a")
        b, _ = self.login_as("park-b")
        a, _ = self.login_as("park-a")
        self.assertEqual(self.space_roles(scoped_a), {str(park_a): "EDITOR"})
        self.assertEqual(self.space_roles(b), {str(park_b): "EDITOR"})
        self.assertEqual(self.space_roles(a), {str(park_a): "VIEWER"})
        self.set_binding(park_a, "DEPARTMENT", self.units["21"])
        self.assertEqual(self.space_roles(scoped_a), {})
        self.assertEqual(self.space_roles(b), {str(park_b): "EDITOR"})

    def test_system_admin_configuration_does_not_grant_space_access(self) -> None:
        park_a = self.spaces["A"]
        self.set_binding(park_a, "USER", self.users["named"], "SPACE_ADMIN")
        profile = self.profile(self.admin)
        self.assertEqual(profile["userId"], str(self.user_pk))
        self.assertEqual(profile["scopes"], [])
        self.assertIs(profile["systemAdmin"], True)
        self.assertEqual(profile["spaces"], [])
        named_credentials = self.login_as("named")
        self.assertIs(self.profile(named_credentials[0])["systemAdmin"], False)
        payload = {"subjectType": "USER", "subjectId": str(self.users["named"]), "role": "VIEWER"}
        with self.assertLogs("app.web_auth", level="WARNING") as logs:
            status, _, response = self.change_binding(park_a, "PUT", payload=payload, credentials=named_credentials)
        self.assertEqual((status, response["error"]["code"]), (403, "ACTION_FORBIDDEN"))
        self.assertIn(response["traceId"], logs.output[0])
        self.assertIn("SYSTEM_ADMIN_REQUIRED", logs.output[0])
        self.set_binding(park_a, "USER", self.user_pk)
        self.assertEqual(self.space_roles(self.admin), {str(park_a): "VIEWER"})

    def test_concurrent_replay_and_conflict_preserve_the_original_binding_and_audit(self) -> None:
        park_a, key = self.spaces["A"], uuid4().hex
        subject = {"subjectType": "DEPARTMENT", "subjectId": str(self.units["11"]), "role": "VIEWER"}
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = [pool.submit(self.change_binding, park_a, "PUT", payload=subject, key=key) for _ in range(2)]
            results = [request.result(timeout=6) for request in pending]
        self.assertTrue(all(result[0] == 200 for result in results), results)
        initial = results[0][2]
        self.assertEqual(results[1][2], initial)
        status, _, response = self.change_binding(park_a, "PUT", payload={**subject, "includeDescendants": True}, key=key)
        self.assertEqual((status, response["error"]["code"]), (409, "IDEMPOTENCY_CONFLICT"))
        changed = self.set_binding(park_a, "DEPARTMENT", self.units["11"], descendants=True)
        self.assertEqual(changed["data"]["id"], initial["data"]["id"])
        self.assertEqual(self.change_binding(park_a, "PUT", payload=subject, key=key)[2], initial)
        self.assertEqual(self.db.execute(
            """
            SELECT actor_user_id, resource_id, details FROM public.audit_event
            WHERE space_id = %s AND action = 'SPACE_ROLE_SET' ORDER BY created_at, id
            """,
            (park_a,),
        ).fetchall(), [
            (self.user_pk, UUID(initial["data"]["id"]), {"before": None, "after": initial["data"]}),
            (self.user_pk, UUID(changed["data"]["id"]), {"before": initial["data"], "after": changed["data"]}),
        ])

    def test_validation_csrf_and_cross_tenant_subject_fail_with_trace_and_without_a_write(self) -> None:
        park_a = self.spaces["A"]
        self.db.execute("INSERT INTO public.org_sync_state (corp_id) VALUES (%s)", (self.foreign_corp,))
        foreign = self.db.execute(
            """
            INSERT INTO public.org_user (corp_id, ding_user_id, display_name, status)
            VALUES (%s, 'external', 'Foreign Fixture', 'ACTIVE') RETURNING id
            """,
            (self.foreign_corp,),
        ).fetchone()[0]
        payload = {"subjectType": "USER", "subjectId": str(self.user_pk), "role": "VIEWER"}
        cases = (
            (400, "SPACE_ROLE_DESCENDANTS_INVALID", self.admin_csrf, {**payload, "includeDescendants": True}),
            (403, "WEB_CSRF_INVALID", "synthetic-invalid-csrf", payload),
            (404, "SPACE_ROLE_SUBJECT_NOT_FOUND", self.admin_csrf, {**payload, "subjectId": str(foreign)}),
            (400, "SPACE_ROLE_REQUEST_INVALID", self.admin_csrf, {**payload, "role": "SYSTEM_ADMIN"}),
        )
        for expected, reason, csrf, body in cases:
            with self.subTest(reason=reason), self.assertLogs("app.web_auth", level="WARNING") as logs:
                status, _, response = self.change_binding(park_a, "PUT", credentials=(self.admin, csrf), payload=body)
                self.assertEqual(status, expected)
                self.assertIn(reason, logs.output[0])
                self.assertIn(response["traceId"], logs.output[0])
                self.assertNotIn("synthetic-invalid-csrf", logs.output[0])
        with self.assertLogs("app.web_auth", level="WARNING") as logs:
            status, _, response = self.request(
                "PUT", f"/api/v1/admin/spaces/{park_a}/roles", cookies={SESSION_COOKIE: self.admin},
                csrf=self.admin_csrf, payload=payload,
            )
        self.assertEqual((status, response["error"]["code"]), (400, "INVALID_ARGUMENT"))
        self.assertIn("SPACE_ROLE_IDEMPOTENCY_KEY_INVALID", logs.output[0])
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM public.kb_space_role WHERE space_id = %s", (park_a,),
        ).fetchone()[0], 0)

    def test_stale_or_revoked_identity_cannot_list_spaces_or_replay_a_binding_write(self) -> None:
        park_a, key = self.spaces["A"], uuid4().hex
        self.set_binding(park_a, "USER", self.user_pk, key=key)
        payload = {"subjectType": "USER", "subjectId": str(self.user_pk), "role": "VIEWER"}
        self.db.execute("DELETE FROM public.kb_system_admin WHERE user_id = %s", (self.user_pk,))
        self.assertEqual(self.change_binding(park_a, "PUT", key=key, payload=payload)[0], 403)
        self.assertEqual(self.space_roles(self.admin), {str(park_a): "VIEWER"})
        self.db.execute(
            """UPDATE public.org_sync_state SET last_success_at = clock_timestamp() - interval '16 minutes' WHERE corp_id = %s""",
            (self.corp_id,),
        )
        self.assertEqual(self.request("GET", "/api/v1/me", cookies={SESSION_COOKIE: self.admin})[0], 503)
        self.assertEqual(self.change_binding(park_a, "PUT", key=key, payload=payload)[0], 503)
        self.db.execute("UPDATE public.auth_session SET revoked_at = clock_timestamp() WHERE user_id = %s", (self.user_pk,))
        self.assertEqual(self.request("GET", "/api/v1/me", cookies={SESSION_COOKIE: self.admin})[0], 401)

    def test_audit_failure_rolls_back_the_grant_and_the_replay_slot(self) -> None:
        park_a, key = self.spaces["A"], uuid4().hex
        payload = {"subjectType": "USER", "subjectId": str(self.user_pk), "role": "VIEWER"}

        def corrupt_audit(connection, **fields):
            append_audit(connection, **{**fields, "action": ""})

        with patch("app.space_access.append_audit", side_effect=corrupt_audit), self.assertLogs(
            "app.web_auth", level="ERROR"
        ) as logs:
            status, _, body = self.change_binding(park_a, "PUT", payload=payload, key=key)
        self.assertEqual(status, 503)
        self.assertIn(body["traceId"], logs.output[0])
        self.assertIn("sqlstate=23514", logs.output[0])
        self.assertEqual(self.space_roles(self.admin), {})
        self.set_binding(park_a, "USER", self.user_pk, key=key)
        self.assertEqual(self.space_roles(self.admin), {str(park_a): "VIEWER"})
