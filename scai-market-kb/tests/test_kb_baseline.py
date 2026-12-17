"""01 基线集成用例：迁移历史、账号停用和模块/空间角色读回。

需要 TEST_IDENTITY_ADMIN_DATABASE_URL 指向可创建临时库的隔离 PostgreSQL。
"""

import unittest

from app.migrate import load_migrations, migrate
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available


@unittest.skipUnless(database_available(), SKIP_REASON)
class BaselineTests(unittest.TestCase):
    def setUp(self):
        self.app = KbTestApp()
        self.app.start()
        self.addCleanup(self.app.stop)
        self.admin = self.app.admin_client()

    def test_migration_history(self):
        migrations = load_migrations()
        applied = self.app.query("SELECT version, filename, checksum FROM schema_migrations ORDER BY version")
        self.assertEqual(len(applied), len(migrations))
        self.assertEqual(applied, [migration.ledger_entry for migration in migrations])
        self.assertEqual(applied[0][0], 1)
        self.assertEqual(applied[-1][0], len(migrations))
        # 再次迁移不应新增版本。
        self.assertEqual(migrate(self.app.database_url, expected_database=self.app.database_name), [])
        health = self.app.client().get("/healthz")
        self.assertEqual(health.status, 200)
        self.assertEqual(health.body["status"], "ok")
        self.assertEqual(health.body["database"], "ready")
        self.assertEqual(health.body["schemaVersion"], migrations[-1].version)

    def test_overview_root_paging_keeps_nested_items_in_flat_catalog(self):
        park = self.app.space_id("park-p")
        group = self.app.space_id("group-g")
        self.app.set_space_roles(self.admin, self.app.admin_user_id, {park: "SPACE_ADMIN", group: "SPACE_ADMIN"})

        def folder(space, title, parent=None):
            response = self.admin.idempotent(
                "POST", f"/api/v1/spaces/{space}/folders", {"title": title, "parentId": parent},
            )
            self.assertEqual(response.status, 201, response.body)
            return response.data["id"]

        roots = {folder(park, "共享目录"), folder(group, "共享目录")}
        parent = folder(park, "活动")
        nested = folder(park, "子目录", parent)
        roots.add(parent)
        first = self.admin.get("/api/v1/items?rootOnly=true&limit=2").data
        cursor = first["nextCursor"]
        self.assertTrue(cursor)
        last = self.admin.get(f"/api/v1/items?rootOnly=true&limit=2&cursor={cursor}").data
        self.assertIsNone(last["nextCursor"])
        rows = first["items"] + last["items"]
        self.assertEqual(len(rows), len(roots))
        self.assertEqual({row["id"] for row in rows}, roots)
        self.assertEqual({row["space"]["id"] for row in rows}, {park, group})
        self.assertEqual(self.admin.get(f"/api/v1/items?cursor={cursor}").status, 400)
        flat = self.admin.get("/api/v1/items").data["items"]
        self.assertEqual({row["id"] for row in flat}, roots | {nested})
        children = self.admin.get(f"/api/v1/spaces/{park}/items?parentId={parent}").data["items"]
        self.assertEqual([row["id"] for row in children], [nested])

    def test_login_disable(self):
        employee, me = self.app.create_user(self.admin, "staff_disable", "停用测试员工")
        self.assertEqual(employee.get("/api/v1/me").status, 200)
        user_id = me["userId"]
        detail = self.admin.get(f"/api/v1/admin/users/{user_id}")
        self.assertEqual(detail.status, 200)
        disabled = self.admin.idempotent(
            "PATCH", f"/api/v1/admin/users/{user_id}", {"status": "DISABLED", "reason": "基线用例"},
            revision=detail.data["revision"],
        )
        self.assertEqual(disabled.status, 200, disabled.body)
        self.assertEqual(disabled.data["status"], "DISABLED")
        # 旧网页会话立即失效，受保护请求被拒绝。
        old_session = employee.get("/api/v1/me")
        self.assertEqual(old_session.status, 401)
        self.assertEqual(old_session.error["code"], "SESSION_EXPIRED")
        # 停用账号不能重新登录。
        login = self.app.client().login("staff_disable", "EmployeeTest123!")
        self.assertEqual(login.status, 401)
        self.assertEqual(login.error["code"], "INVALID_CREDENTIALS")

    def test_module_role_readback(self):
        modules = ["browse", "create_folder", "search", "upload"]
        park = self.app.space_id("park-p")
        group = self.app.space_id("group-g")
        employee, me = self.app.create_user(
            self.admin, "staff_roles", "权限读回员工", modules=modules,
            roles={park: "VIEWER", group: "SPACE_ADMIN"},
        )
        user_id = me["userId"]

        saved = self.admin.get(f"/api/v1/admin/users/{user_id}/module-permissions")
        self.assertEqual(saved.status, 200)
        self.assertEqual(set(saved.data["modules"]), set(modules))
        self.assertEqual(set(saved.data["personalModules"]), set(modules))
        self.assertEqual(saved.data["mode"], "PERSONAL")
        self.assertIn("browse", me["modules"])
        # 权限实际效果：当前模块可访问目录。
        self.assertEqual(employee.get("/api/v1/spaces").status, 200)

        # 收回 browse 后实际接口立即拒绝。
        self.app.set_modules(self.admin, user_id, ["search", "upload"])
        forbidden = employee.get("/api/v1/spaces")
        self.assertEqual(forbidden.status, 403)
        self.assertEqual(forbidden.error["code"], "MODULE_FORBIDDEN")
        self.app.set_modules(self.admin, user_id, modules)

        user_detail = self.admin.get(f"/api/v1/admin/users/{user_id}")
        self.assertEqual(user_detail.status, 200)
        roles = {entry["spaceId"]: entry["role"] for entry in user_detail.data["spaceRoles"]}
        self.assertEqual(roles, {park: "VIEWER", group: "SPACE_ADMIN"})
        profile = employee.get("/api/v1/me")
        self.assertEqual(profile.status, 200)
        spaces = {entry["id"]: entry["role"] for entry in profile.data["spaces"]}
        self.assertEqual(spaces, {park: "VIEWER", group: "SPACE_ADMIN"})
        self.assertEqual(profile.data["systemAdmin"], False)

        # 重新登录后读回保持一致。
        re_login = employee.clone()
        login = re_login.login("staff_roles", "EmployeeTest123!")
        self.assertEqual(login.status, 200)
        again = re_login.get(f"/api/v1/admin/users/{user_id}/module-permissions")
        self.assertEqual(again.status, 403)  # 非系统管理员不能读取账号模块配置
        self.assertEqual(set(re_login.get("/api/v1/me").data["modules"]), set(modules))


if __name__ == "__main__":
    unittest.main()
