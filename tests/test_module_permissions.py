import os
import unittest
from uuid import uuid4

from test_local_workbuddy_actions import LocalWorkBuddyActionsFixture


class ModulePermissionTests(LocalWorkBuddyActionsFixture):
    base = "/api/v1/admin/module-permissions"
    templates = "/api/v1/admin/module-templates"

    def policy(self, account):
        return f"/api/v1/admin/users/{account['userId']}/module-permissions"

    def assign(self, account, modules, revision):
        return self.write("PUT", self.policy(account), {"modules": modules, "reason": "验收配置"}, revision=revision)

    def test_custom_template_revision_snapshot_idempotency_and_atomic_audit(self):
        employee, cookie = self.role("module-employee", {"A": "VIEWER"})
        status, _, config = self.request("GET", self.base, cookie=self.admin)
        self.assertEqual(status, 200, config)
        self.assertEqual(len(config["data"]["modules"]), 19)
        self.assertEqual(len(config["data"]["templates"]), 4)
        self.assertEqual(self.request("GET", self.base, cookie=cookie)[0], 403)
        payload = {"name": "展演预览", "modules": ["browse", "preview"], "reason": "创建模板"}
        status, _, created = self.write("POST", self.templates, payload)
        self.assertEqual(status, 201, created)
        template = created["data"]
        self.assertEqual(self.write("POST", self.templates, payload)[0], 409)
        path = self.policy(employee)
        body = {"templateId": template["id"], "templateRevision": template["revision"], "reason": "套用模板"}
        key = uuid4().hex
        status, _, saved = self.write("PUT", path, body, revision=0, key=key)
        self.assertEqual(status, 200, saved)
        self.assertEqual(self.write("PUT", path, body, revision=0, key=key)[2], saved)
        self.assertEqual(self.assign(employee, ["download"], 0)[0], 409)
        update_path = self.templates + "/" + template["id"]
        status, _, update = self.write("PUT", update_path, {**payload, "modules": ["download"]}, revision=1)
        self.assertEqual(status, 200, update)
        self.assertEqual(self.me(cookie)["modules"], ["browse", "preview"])
        self.assertEqual(self.write("PUT", path, body, revision=1)[0], 409)
        self.assertEqual(self.assign(employee, ["unregistered"], 1)[0], 400)
        self.db.execute("ALTER TABLE public.audit_event ADD CONSTRAINT reject_module_audit CHECK (action<>'MODULE_POLICY_SET') NOT VALID")
        status, _, failed = self.assign(employee, [], 1)
        self.assertEqual(status, 503, failed)
        self.assertTrue(failed["traceId"])
        self.assertEqual(self.me(cookie)["modules"], ["browse", "preview"])

    def test_download_preview_search_and_agent_revoke_independently(self):
        employee, cookie = self.role("module-reader", {"A": "VIEWER"})
        _, _, path, _ = self.agent_file("A", "module fixture", "module test body")
        token = self.authorize_actor(cookie)
        self.assertEqual(self.request("HEAD", path + "/download", cookie=cookie, headers={"Range": "bytes=0-3"})[0], 206)
        status, _, assigned = self.assign(employee, ["browse", "preview", "workbuddy"], 0)
        self.assertEqual(status, 200, assigned)
        self.assertEqual(self.request("GET", path + "/preview", cookie=cookie)[0], 200)
        for method in ("HEAD", "GET"):
            status, _, denied = self.request(method, path + "/download", cookie=cookie, headers={"Range": "bytes=0-3"})
            self.assertEqual(status, 403)
            if method == "GET":
                self.assertEqual(denied["error"]["code"], "MODULE_FORBIDDEN")
        self.assertEqual(self.change(cookie, "/api/v1/search", {"q": "module"})[0], 403)
        self.tool(token["access_token"], "search_knowledge", query="module", denied="MODULE_FORBIDDEN")
        self.assertEqual(len(self.tool(token["access_token"], "list_knowledge_spaces")["items"]), 1)
        self.assertEqual(self.assign(employee, ["download"], 1)[0], 200)
        self.assertEqual(self.request("GET", path + "/download", cookie=cookie)[0], 200)
        self.assertEqual(self.request("GET", path + "/preview", cookie=cookie)[0], 403)
        self.assertEqual(self.mcp(token["access_token"], "list_knowledge_spaces")[0], 403)
        self.assertEqual(self.request("GET", f"/api/v1/spaces/{self.spaces['A']}/items", cookie=cookie)[0], 403)
        self.assertEqual(self.request("GET", "/api/v1/admin/runs", cookie=cookie)[0], 403)

    def test_search_with_preview_disabled_matches_only_titles(self):
        employee, cookie = self.role("module-title-reader", {"A": "VIEWER"})
        item, _, _, _ = self.agent_file("A", "lantern schedule", "exclusive lantern paragraph")
        token = self.authorize_actor(cookie)["access_token"]
        titled = {"q": "lantern"}
        content = {"q": "exclusive"}
        with_body = self.change(cookie, "/api/v1/search", content)[2]["data"]["items"]
        self.assertEqual(with_body[0]["itemId"], str(item))
        self.assertIsNotNone(with_body[0]["snippet"])
        self.assertEqual(self.assign(employee, ["search", "workbuddy"], 0)[0], 200)
        web = self.change(cookie, "/api/v1/search", titled)[2]["data"]["items"]
        agent = self.tool(token, "search_knowledge", query="lantern")["items"]
        for results in (web, agent):
            self.assertEqual([match["itemId"] for match in results], [str(item)])
            self.assertIsNone(results[0]["snippet"])
            self.assertNotIn("ordinal", results[0]["citation"])
        self.assertEqual(self.change(cookie, "/api/v1/search", content)[2]["data"]["items"], [])
        self.assertEqual(self.tool(token, "search_knowledge", query="exclusive")["items"], [])

    @unittest.skipUnless(os.environ.get("KB_BROWSER_BINARY"), "set KB_BROWSER_BINARY for the Chromium fixture")
    def test_browser_direct_preview_and_download_without_browse(self):
        employee, cookie = self.role("module-citation", {"A": "VIEWER"})
        item, version, _, _ = self.agent_file("A", "module citation", "module citation body")
        token = self.authorize_actor(cookie)["access_token"]
        self.assertEqual(self.assign(employee, ["preview", "download", "workbuddy"], 0)[0], 200)
        links = {action: self.tool(token, "open_knowledge_page", item_id=str(item), version_id=str(version), action=action)["path"]
                 for action in ("preview", "download")}
        self.run_browser({"moduleCitation": links})

    def test_upload_revocation_blocks_pending_worker_and_role_still_required(self):
        editor, cookie = self.role("module-uploader", {"A": "EDITOR"})
        body = b"module revoked before indexing"
        status, _, initiated = self.change(cookie, "/api/v1/uploads", self.upload_spec(body))
        self.assertEqual(status, 201, initiated)
        upload = initiated["data"]["uploadId"]
        self.storage.objects[f"staging/uploads/{upload}"] = body
        self.assertEqual(self.change(cookie, f"/api/v1/uploads/{upload}/complete", {})[0], 202)
        self.assertEqual(self.assign(editor, ["organize"], 0)[0], 200)
        self.assertTrue(self.worker(self.db).run_once())
        self.assertEqual(self.db.execute("SELECT state,error_code FROM public.upload_session WHERE id=%s", (upload,)).fetchone(),
                         ("FAILED", "MODULE_UPLOAD_FORBIDDEN"))
        self.assertEqual(self.change(cookie, f"/api/v1/spaces/{self.spaces['A']}/folders", {"title": "module folder"})[0], 201)
        self.assertEqual(self.change(cookie, f"/api/v1/spaces/{self.spaces['B']}/folders", {"title": "foreign folder"})[0], 404)

    def test_admin_modules_and_revoked_system_authority(self):
        admin = self.me(self.admin)
        employee, _ = self.employee("module-target")
        status, _, source = self.write("POST", "/api/v1/admin/sources", {
            "provider": "DINGTALK", "providerTenantKey": "module-test", "credentialRef": "env:KB_FIXTURE",
        })
        self.assertEqual(status, 201, source)
        self.assertEqual(self.assign(admin, ["space_roles", "source_identities"], 0)[0], 200)
        self.assertEqual(self.write("POST", "/api/v1/admin/users", {"loginName": "denied", "displayName": "Denied"})[0], 403)
        self.assertEqual(self.replace(employee, {"A": "EDITOR"})[0], 200)
        self.assertEqual(self.request("GET", "/api/v1/admin/runs", cookie=self.admin)[0], 403)
        data = self.request("GET", "/api/v1/admin/sources?includeConfiguration=true", cookie=self.admin)[2]["data"]
        self.assertEqual(data["items"][0]["providerTenantKey"], "module-test")
        self.assertNotIn("credentialRef", data["items"][0])
        self.assertEqual(self.request("GET", self.base, cookie=self.admin)[0], 200)
        self.assertEqual(self.assign(admin, ["source_config", "source_tasks"], 1)[0], 200)
        self.assertEqual(self.request("GET", "/api/v1/admin/spaces", cookie=self.admin)[0], 200)
        self.db.execute("UPDATE public.kb_system_admin SET revoked_at=clock_timestamp() WHERE user_id=%s", (admin["userId"],))
        self.assertEqual(self.request("GET", "/api/v1/admin/runs", cookie=self.admin)[0], 403)
        self.assertEqual(self.request("GET", "/api/v1/admin/sources", cookie=self.admin)[0], 403)
        self.assertEqual(self.request("GET", self.base, cookie=self.admin)[0], 403)
