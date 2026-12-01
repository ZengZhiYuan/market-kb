from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from app.web_auth import csrf_token
from test_local_auth import LocalAuthFixture, USERS


class LocalSpaceFixture(LocalAuthFixture):
    def setUp(self) -> None:
        super().setUp()
        self.spaces = {code: str(space) for code, space in self.db.execute(
            """
            INSERT INTO public.kb_space(code,name,kind,active) VALUES
                ('A','景区 A','PARK',true),('B','景区 B','PARK',true),('GROUP','集团共享','GROUP',true),
                ('OLD','停用空间','PARK',false) RETURNING code,id
            """,
        )}

    def employee(self, login):
        code, _, created = self.write("POST", USERS, {"loginName": login, "displayName": login})
        self.assertEqual(code, 201, created)
        user = created["data"]["userId"]
        token = self.issue(created["data"])[2]["data"]["token"]
        self.assertEqual(self.activate(token)[0], 204)
        cookie, _ = self.sign_in(login)
        detail = self.request("GET", f"{USERS}/{user}", cookie=self.admin)[2]["data"]
        return detail, cookie

    def replace(self, target, roles, *, key=None, reason="Fixture assignment"):
        body = {"roles": [{"spaceId": self.spaces.get(code, code), "role": role} for code, role in roles.items()], "reason": reason}
        return self.write("PUT", f"{USERS}/{target['userId']}/space-roles", body, revision=target["revision"], key=key)

    def me(self, cookie):
        response = self.request("GET", "/api/v1/me", cookie=cookie)
        self.assertEqual(response[0], 200, response[2])
        return response[2]["data"]

    def visible(self, cookie):
        return {space["code"]: space["role"] for space in self.me(cookie)["spaces"]}

    def document(self, code, title):
        item, = self.db.execute(
            """
            INSERT INTO public.kb_item(space_id,kind,title,name_key) VALUES (%s,'DOCUMENT',%s,%s) RETURNING id
            """, (self.spaces[code], title, title.lower()),
        ).fetchone()
        version, = self.db.execute("INSERT INTO public.kb_version(item_id,version_no,body_text,released_at) VALUES (%s,1,'private body',now()) RETURNING id",
                                   (item,)).fetchone()
        self.db.execute("UPDATE public.kb_item SET current_version_id=%s,state='ACTIVE' WHERE id=%s", (version, item))
        return f"/api/v1/items/{item}", f"/api/v1/items/{item}/versions/{version}"

    def directory(self, space, cookie, query=""):
        return self.request("GET", f"/api/v1/spaces/{self.spaces[space]}/items{query}", cookie=cookie)


class LocalSpaceTests(LocalSpaceFixture):
    def test_personal_space_is_unique_and_not_assignable(self) -> None:
        _, owner = self.employee('owner')
        outsider, other = self.employee('other')
        path = '/api/v1/me/personal-space'
        self.assertIsNone(self.me(owner)['personalSpace'])
        self.assertEqual(self.request('POST', path, cookie=owner)[0], 403)
        headers = {'X-CSRF-Token': csrf_token(owner)}
        with ThreadPoolExecutor(max_workers=2) as executor:
            opened = list(executor.map(lambda _: self.request('POST', path, cookie=owner, headers=headers), range(2)))
        self.assertEqual([status for status, _, _ in opened], [200, 200])
        owned = opened[0][2]['data']
        self.assertEqual(owned, opened[1][2]['data'])
        self.assertEqual(self.me(owner)['personalSpace'], owned)
        self.assertEqual(self.me(owner)['spaces'], [])
        self.assertIsNone(self.me(other)['personalSpace'])
        self.assertEqual(self.replace(outsider, {owned['id']: 'VIEWER'})[0], 404)
        self.assertNotIn(owned['id'], [space['id'] for space in self.request('GET', '/api/v1/admin/spaces', cookie=self.admin)[2]['data']['items']])
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.audit_event WHERE action='PERSONAL_SPACE_CREATE'").fetchone(), (1,))

    def test_parks_group_and_configuration_admin_use_separate_authority(self) -> None:
        documents = {code: self.document(code, "Private fixture " + code) for code in ("A", "B", "GROUP")}
        expected = ({"A": "VIEWER"}, {"B": "SPACE_ADMIN"}, {"A": "EDITOR", "B": "VIEWER"}, {"GROUP": "VIEWER"})
        for index, roles in enumerate(expected):
            target, cookie = self.employee(f"employee-{index}")
            self.assertEqual(self.replace(target, roles)[0], 200)
            self.assertEqual(self.visible(cookie), roles)
            self.assertEqual(self.me(cookie)["systemAdmin"], False)
            ids = [row["id"] for row in self.request("GET", "/api/v1/spaces", cookie=cookie)[2]["data"]["items"]]
            self.assertCountEqual(ids, [self.spaces[code] for code in roles])
            for code, paths in documents.items():
                with self.subTest(role=roles, space=code):
                    expected_status = 200 if code in roles else 404
                    self.assertEqual(self.directory(code, cookie)[0], expected_status)
                    for path in paths:
                        status, _, result = self.request("GET", path, cookie=cookie)
                        self.assertEqual(status, expected_status, result)
                        if expected_status == 404:
                            self.assertNotIn("Private fixture", str(result))
        self.assertTrue(self.me(self.admin)["systemAdmin"])
        self.assertEqual(self.visible(self.admin), {})
        self.assertEqual(self.request("GET", "/api/v1/admin/spaces", cookie=self.admin)[0], 200)
        for code, (item, version) in documents.items():
            self.assertEqual(self.directory(code, self.admin)[0], 404)
            self.assertEqual(self.request("GET", item, cookie=self.admin)[0], 404)
            self.assertEqual(self.request("GET", version, cookie=self.admin)[0], 404)

    def test_transfer_revokes_old_space_and_cursor_with_same_cookie(self) -> None:
        item_a, version_a = self.document("A", "First A")
        self.document("A", "Second A")
        item_b, version_b = self.document("B", "Only B")
        self.document("GROUP", "Shared G")
        employee, cookie = self.employee("movable")
        before = self.replace(employee, {"A": "EDITOR", "GROUP": "VIEWER"})[2]["data"]
        next_page = self.directory("A", cookie, "?limit=1")[2]["data"]["nextCursor"]
        self.assertTrue(next_page)
        self.assertEqual(self.directory("A", cookie, f"?limit=1&cursor={next_page}")[0], 200)
        self.assertEqual(self.request("GET", version_a, cookie=cookie)[0], 200)
        self.assertEqual(self.request("GET", item_b, cookie=cookie)[0], 404)
        self.assertEqual(self.visible(cookie), {"A": "EDITOR", "GROUP": "VIEWER"})
        key = uuid4().hex
        status, _, change = self.replace(before, {"B": "VIEWER", "GROUP": "VIEWER"}, key=key, reason="Transfer A to B")
        self.assertEqual(status, 200, change)
        self.assertEqual(self.replace(before, {"B": "VIEWER", "GROUP": "VIEWER"}, key=key, reason="Transfer A to B")[2], change)
        self.assertEqual(self.replace(before, {"A": "VIEWER"})[2]["error"]["code"], "REVISION_CONFLICT")
        self.assertEqual(self.visible(cookie), {"B": "VIEWER", "GROUP": "VIEWER"})
        self.assertEqual(self.directory("A", cookie, f"?limit=1&cursor={next_page}")[0], 404)
        self.assertEqual(self.request("GET", item_a, cookie=cookie)[0], 404)
        self.assertEqual(self.request("GET", version_a, cookie=cookie)[0], 404)
        self.assertEqual(self.request("GET", item_b, cookie=cookie)[0], 200)
        self.assertEqual(self.request("GET", version_b, cookie=cookie)[0], 200)
        self.assertEqual(self.directory("GROUP", cookie)[0], 200)
        event, = self.db.execute("SELECT details FROM public.audit_event WHERE trace_id=%s", (change["traceId"],)).fetchone()
        self.assertEqual(event["reason"], "Transfer A to B")
        self.assertEqual({row["code"] for row in event["before"]}, {"A", "GROUP"})
        self.assertEqual({row["code"] for row in event["after"]}, {"B", "GROUP"})

    def test_single_and_bulk_configuration_share_revision_and_audit_transaction(self) -> None:
        user, cookie = self.employee("single-role")
        path = f"/api/v1/admin/spaces/{self.spaces['B']}/roles"
        subject = {"subjectId": user["userId"], "subjectType": "USER", "role": "EDITOR"}
        status, _, set_result = self.write("PUT", path, subject, revision=user["revision"])
        self.assertEqual(status, 200, set_result)
        binding = set_result["data"]
        self.assertEqual(self.visible(cookie), {"B": "EDITOR"})
        self.assertEqual(self.replace(user, {})[2]["error"]["code"], "REVISION_CONFLICT")
        self.assertEqual(self.replace(binding, {"A": "VIEWER", "OLD": "VIEWER"})[0], 404)
        self.assertEqual(self.visible(cookie), {"B": "EDITOR"})
        self.db.execute("ALTER TABLE public.audit_event ADD CONSTRAINT reject_role_audit CHECK (action <> 'SPACE_ROLES_REPLACE') NOT VALID")
        key = uuid4().hex
        status, _, failed = self.replace(binding, {"GROUP": "VIEWER"}, key=key)
        self.assertEqual(status, 503, failed)
        self.assertTrue(failed["traceId"])
        self.assertEqual(self.visible(cookie), {"B": "EDITOR"})
        self.assertIsNone(self.db.execute("SELECT id FROM public.audit_event WHERE trace_id=%s", (failed["traceId"],)).fetchone())
        self.db.execute("ALTER TABLE public.audit_event DROP CONSTRAINT reject_role_audit")

        deletion = f"{path}/{binding['id']}"
        delete_key = uuid4().hex
        status, _, removed = self.write("DELETE", deletion, None, revision=binding["revision"], key=delete_key)
        self.assertEqual(status, 200, removed)
        self.assertEqual(self.write("DELETE", deletion, None, revision=binding["revision"], key=delete_key)[2], removed)
        self.assertEqual(self.visible(cookie), {})
        self.assertEqual(self.replace(removed["data"], {"GROUP": "VIEWER"}, key=key)[0], 200)
        self.assertEqual(self.visible(cookie), {"GROUP": "VIEWER"})

    def test_concurrent_replacements_cannot_overwrite_each_other(self) -> None:
        account, cookie = self.employee("concurrent")
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda roles: self.replace(account, roles), [{"A": "EDITOR"}, {"B": "VIEWER"}]))
        self.assertCountEqual([status for status, _, _ in results], [200, 409])
        winner = next(data["data"] for status, _, data in results if status == 200)
        self.assertEqual(self.visible(cookie), {row["code"]: row["role"] for row in winner["roles"]})
