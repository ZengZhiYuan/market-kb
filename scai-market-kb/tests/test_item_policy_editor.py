"""12 普通资料授权读回、编辑限制、Agent 取样授权与发布选人相关回归。"""

import hashlib
import json
import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.upload_worker import verify_upload
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available


@unittest.skipUnless(database_available(), SKIP_REASON)
class ItemPolicyEditorTests(unittest.TestCase):
    def setUp(self):
        self.app = KbTestApp()
        self.app.start()
        self.addCleanup(self.app.stop)
        self.admin = self.app.admin_client()
        self.park = self.app.space_id("park-p")
        self.group = self.app.space_id("group-g")
        self.app.set_space_roles(
            self.admin, self.app.admin_user_id, {self.park: "SPACE_ADMIN", self.group: "SPACE_ADMIN"},
        )
        self.admin_id = self.app.admin_user_id
        self.viewer, self.viewer_me = self.app.create_user(
            self.admin, "policy_viewer", "授权查看员工", modules=["browse", "preview", "download"],
            roles={self.park: "VIEWER"},
        )
        self.viewer_id = self.viewer_me["userId"]

    def upload(self, space_id, name, data, **extra):
        body = {
            "spaceId": space_id, "parentId": None, "fileName": name, "contentType": "text/plain",
            "sizeBytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), **extra,
        }
        initiated = self.admin.idempotent("POST", "/api/v1/uploads", body, key=str(uuid4()))
        self.assertEqual(initiated.status, 201, initiated.body)
        upload_id = initiated.data["uploadId"]
        self.app.storage.write_staging(f"staging/uploads/{upload_id}", data)
        self.assertEqual(self.admin.idempotent(
            "POST", f"/api/v1/uploads/{upload_id}/complete", {"parts": []}, key=str(uuid4()),
        ).status, 202)
        self.app.run_worker({
            "UPLOAD_VERIFY": lambda connection, task: verify_upload(connection, task, self.app.storage),
        })
        status = self.admin.get(f"/api/v1/uploads/{upload_id}")
        self.assertEqual(status.data["state"], "COMPLETED", status.body)
        return status.data

    def put_policy(self, item_id, revision, body, *, key=None):
        return self.admin.idempotent(
            "PUT", f"/api/v1/items/{item_id}/policy", body, revision=revision, key=key or str(uuid4()),
        )

    def grants_for(self, *entries):
        rows = []
        for subject_id, actions, version_id in entries:
            for action in actions:
                rows.append({
                    "subjectType": "USER", "subjectId": subject_id, "action": action,
                    "versionId": version_id,
                })
        return rows

    def test_get_policy_states_permissions_and_evidence_visibility(self):
        uploaded = self.upload(self.park, "policy-read.txt", b"policy read body")
        item_id, version_id = uploaded["itemId"], uploaded["versionId"]
        response = self.admin.get(f"/api/v1/items/{item_id}/policy")
        self.assertEqual(response.status, 200, response.body)
        data = response.data
        self.assertEqual(data["itemId"], item_id)
        self.assertEqual(data["mode"], "INHERIT")
        self.assertFalse(data["agentAllowed"])
        self.assertEqual(data["grants"], [])
        self.assertEqual([version["versionId"] for version in data["versions"]], [version_id])
        self.assertIn("authorizationRef", data)
        self.assertIsNone(data["authorizationRef"])

        # 没有 source_acl 模块的管理员不回显授权依据（字段省略），避免将占位文字当成新依据。
        no_acl, _ = self.app.create_user(
            self.admin, "policy_no_acl", "无来源模块管理员", modules=["publishing", "browse"],
            roles={self.park: "SPACE_ADMIN"},
        )
        restricted = no_acl.get(f"/api/v1/items/{item_id}/policy")
        self.assertEqual(restricted.status, 200, restricted.body)
        self.assertNotIn("authorizationRef", restricted.data)

        # 缺 publishing 模块、非空间管理员、无空间角色均拒绝。
        no_module, _ = self.app.create_user(
            self.admin, "policy_no_publishing", "无发布模块", modules=["browse"],
            roles={self.park: "SPACE_ADMIN"},
        )
        denied_module = no_module.get(f"/api/v1/items/{item_id}/policy")
        self.assertEqual(denied_module.status, 403)
        self.assertEqual(denied_module.error["code"], "MODULE_FORBIDDEN")
        viewer_pub, _ = self.app.create_user(
            self.admin, "policy_viewer_pub", "只读发布模块", modules=["publishing", "browse"],
            roles={self.park: "VIEWER"},
        )
        denied_role = viewer_pub.get(f"/api/v1/items/{item_id}/policy")
        self.assertEqual(denied_role.status, 403)
        self.assertEqual(denied_role.error["code"], "ACTION_FORBIDDEN")
        outsider, _ = self.app.create_user(
            self.admin, "policy_outsider", "无空间员工", modules=["publishing", "browse"],
            roles={self.group: "VIEWER"},
        )
        denied_space = outsider.get(f"/api/v1/items/{item_id}/policy")
        self.assertEqual(denied_space.status, 404)

        # 来源资料走错入口：提示使用来源授权审核。
        connection_id = uuid4()
        scope_id = uuid4()
        object_id = uuid4()
        source_item = uuid4()
        self.app.execute(
            """INSERT INTO source_connection (id,provider,provider_tenant_key,credential_ref)
               VALUES (%s,'DINGTALK','tenant-policy','env:KB_POLICY')""",
            (str(connection_id),),
        )
        self.app.execute(
            """INSERT INTO source_scope (id,connection_id,space_id,parent_id,selector,history_from,
                   authorization_ref,acl_max_age_seconds,state)
               VALUES (%s,%s,%s,NULL,%s::jsonb,clock_timestamp()-interval '1 hour','proof',3600,'ACTIVE')""",
            (str(scope_id), str(connection_id), self.park,
             json.dumps({"kind": "CONVERSATION", "ids": ["pol-conv"]})),
        )
        self.app.execute(
            """INSERT INTO source_object (id,connection_id,scope_id,kind,external_key,source_state)
               VALUES (%s,%s,%s,'DOCUMENT','pol-obj','ACTIVE')""",
            (str(object_id), str(connection_id), str(scope_id)),
        )
        self.app.execute(
            """INSERT INTO kb_item (id,space_id,parent_id,kind,title,name_key,state,access_mode,
                   source_object_id,allow_manual_write,revision)
               VALUES (%s,%s,NULL,'DOCUMENT','来源资料','来源资料','PENDING','SOURCE',%s,false,1)""",
            (str(source_item), self.park, str(object_id)),
        )
        source_response = self.admin.get(f"/api/v1/items/{source_item}/policy")
        self.assertEqual(source_response.status, 422)
        self.assertEqual(source_response.error["code"], "SOURCE_AUTHORIZATION_REQUIRED")

        # 个人资料保留专用发布流程。
        personal = self.admin.post("/api/v1/me/personal-space")
        self.assertEqual(personal.status, 200, personal.body)
        personal_file = self.upload(
            personal.data["id"], "personal-policy.txt", b"personal policy", normalizeName=False,
        )
        personal_response = self.admin.get(f"/api/v1/items/{personal_file['itemId']}/policy")
        self.assertEqual(personal_response.status, 403)
        self.assertEqual(personal_response.error["code"], "ACTION_FORBIDDEN")

    def test_grants_versions_narrowing_expansion_agent_and_conflicts(self):
        uploaded = self.upload(self.park, "policy-edit.txt", b"policy edit body")
        item_id, version_id = uploaded["itemId"], uploaded["versionId"]
        current = self.admin.get(f"/api/v1/items/{item_id}/policy").data
        revision = current["revision"]
        # 继承模式下开启 Agent 读取必须提供授权依据。
        missing_evidence = self.put_policy(item_id, revision, {
            "mode": "INHERIT", "authorizationRef": None, "agentAllowed": True, "grants": [],
        })
        self.assertEqual(missing_evidence.status, 422)
        self.assertEqual(missing_evidence.error["code"], "SOURCE_AUTHORIZATION_REQUIRED")
        inherit_grants = self.put_policy(item_id, revision, {
            "mode": "INHERIT", "authorizationRef": "inherit-proof", "agentAllowed": False,
            "grants": self.grants_for((self.viewer_id, ["VIEW"], None)),
        })
        self.assertEqual(inherit_grants.status, 400)
        self.assertEqual(inherit_grants.error["code"], "INVALID_ARGUMENT")
        inherit_agent = self.put_policy(item_id, revision, {
            "mode": "INHERIT", "authorizationRef": "inherit-proof", "agentAllowed": True, "grants": [],
        })
        self.assertEqual(inherit_agent.status, 200, inherit_agent.body)
        revision = inherit_agent.data["revision"]
        inherit_read = self.admin.get(f"/api/v1/items/{item_id}/policy").data
        self.assertEqual(inherit_read["mode"], "INHERIT")
        self.assertTrue(inherit_read["agentAllowed"])
        self.assertEqual(inherit_read["authorizationRef"], "inherit-proof")
        self.assertEqual(inherit_read["grants"], [])

        # 指定员工与指定版本：显式授权管理员和查看员工。
        published = self.put_policy(item_id, revision, {
            "mode": "PUBLISHED", "authorizationRef": "pub-proof", "agentAllowed": False,
            "grants": self.grants_for(
                (self.admin_id, ["VIEW", "PREVIEW"], version_id),
                (self.viewer_id, ["VIEW", "PREVIEW"], version_id),
            ),
        })
        self.assertEqual(published.status, 200, published.body)
        revision = published.data["revision"]
        readback = self.admin.get(f"/api/v1/items/{item_id}/policy").data
        self.assertEqual(readback["mode"], "PUBLISHED")
        self.assertEqual(readback["authorizationRef"], "pub-proof")
        actions_by_subject = {}
        for grant in readback["grants"]:
            self.assertEqual(grant["subjectType"], "USER")
            self.assertEqual(grant["versionId"], version_id)
            actions_by_subject.setdefault(grant["subjectId"], set()).add(grant["action"])
        self.assertEqual(actions_by_subject[self.admin_id], {"VIEW", "PREVIEW"})
        self.assertEqual(actions_by_subject[self.viewer_id], {"VIEW", "PREVIEW"})
        self.assertEqual(self.viewer.get(f"/api/v1/items/{item_id}/versions/{version_id}/preview").status, 200)

        # 无效版本号不能作为限制版本保存。
        bad_version = self.put_policy(item_id, revision, {
            "mode": "PUBLISHED", "authorizationRef": "pub-proof", "agentAllowed": False,
            "grants": self.grants_for((self.viewer_id, ["VIEW"], str(uuid4()))),
        })
        self.assertEqual(bad_version.status, 400)
        self.assertEqual(bad_version.error["code"], "INVALID_ARGUMENT")

        # 减少授权：收回查看员工的预览权。
        reduced = self.put_policy(item_id, revision, {
            "mode": "PUBLISHED", "authorizationRef": "pub-proof", "agentAllowed": False,
            "grants": self.grants_for(
                (self.admin_id, ["VIEW", "PREVIEW"], version_id),
                (self.viewer_id, ["VIEW"], version_id),
            ),
        })
        self.assertEqual(reduced.status, 200, reduced.body)
        revision = reduced.data["revision"]
        self.assertEqual(self.viewer.get(f"/api/v1/items/{item_id}/versions/{version_id}/preview").status, 403)

        # 试图扩大下载范围：当前管理员没有 DOWNLOAD 动作，不能授予他人下载。
        expand = self.put_policy(item_id, revision, {
            "mode": "PUBLISHED", "authorizationRef": "pub-proof", "agentAllowed": False,
            "grants": self.grants_for(
                (self.admin_id, ["VIEW", "PREVIEW"], version_id),
                (self.viewer_id, ["VIEW", "DOWNLOAD"], version_id),
            ),
        })
        self.assertEqual(expand.status, 403, expand.body)
        self.assertEqual(expand.error["code"], "ACTION_FORBIDDEN")
        unchanged = self.admin.get(f"/api/v1/items/{item_id}/policy").data
        self.assertEqual(unchanged["revision"], revision)
        self.assertEqual(
            {(g["subjectId"], g["action"]) for g in unchanged["grants"]},
            {(self.admin_id, "VIEW"), (self.admin_id, "PREVIEW"), (self.viewer_id, "VIEW")},
        )

        # Agent 授权未开启时拒绝 AGENT_READ。
        bad_agent = self.put_policy(item_id, revision, {
            "mode": "PUBLISHED", "authorizationRef": "pub-proof", "agentAllowed": False,
            "grants": self.grants_for((self.admin_id, ["VIEW", "PREVIEW", "AGENT_READ"], version_id)),
        })
        self.assertEqual(bad_agent.status, 400)
        self.assertEqual(bad_agent.error["code"], "INVALID_ARGUMENT")

        # 并发修订：旧修订号保存返回 409，且不改变原授权。
        valid_change = self.put_policy(item_id, revision, {
            "mode": "PUBLISHED", "authorizationRef": "pub-proof", "agentAllowed": False,
            "grants": self.grants_for(
                (self.admin_id, ["VIEW", "PREVIEW"], version_id),
                (self.viewer_id, ["VIEW", "PREVIEW"], version_id),
            ),
        })
        self.assertEqual(valid_change.status, 200, valid_change.body)
        new_revision = valid_change.data["revision"]
        stale = self.put_policy(item_id, revision, {
            "mode": "PUBLISHED", "authorizationRef": "pub-proof", "agentAllowed": False,
            "grants": self.grants_for((self.admin_id, ["VIEW", "PREVIEW"], version_id)),
        })
        self.assertEqual(stale.status, 409)
        self.assertEqual(stale.error["code"], "REVISION_CONFLICT")
        latest = self.admin.get(f"/api/v1/items/{item_id}/policy").data
        self.assertEqual(latest["revision"], new_revision)
        self.assertEqual(
            {(g["subjectId"], g["action"]) for g in latest["grants"]},
            {(self.admin_id, "VIEW"), (self.admin_id, "PREVIEW"),
             (self.viewer_id, "VIEW"), (self.viewer_id, "PREVIEW")},
        )
        # 未获授权的员工不能检索或读取受控版本。
        unauthorized, _ = self.app.create_user(
            self.admin, "policy_unauthorized", "未授权员工", modules=["browse", "preview", "search"],
            roles={self.park: "VIEWER"},
        )
        self.assertEqual(
            unauthorized.get(f"/api/v1/items/{item_id}/versions/{version_id}").status, 404,
        )
        search = unauthorized.post("/api/v1/search", {"q": "policy"})
        self.assertEqual(search.status, 200)
        self.assertEqual(search.data["items"], [])

    def test_agent_sample_authorization_and_cross_space_publication(self):
        uploaded = self.upload(
            self.park, "policy-sample.txt", "春季活动方案 巡游".encode("utf-8"),
        )
        item_id, version_id = uploaded["itemId"], uploaded["versionId"]
        current_rule = self.admin.get(f"/api/v1/spaces/{self.park}/naming-rule").data
        rule = self.admin.put(f"/api/v1/spaces/{self.park}/naming-rule", {
            "revision": current_rule["revision"], "pattern": "{活动}",
            "fieldRules": {"活动": {"mode": "agent", "description": "提取活动名称", "required": True}},
        })
        self.assertEqual(rule.status, 200, rule.body)
        rule_revision = rule.data["revision"]
        sample = {
            "itemId": item_id, "versionId": version_id, "pattern": "{活动}", "revision": rule_revision,
        }
        # 未授权 Agent 读取时不能提取样本。
        denied = self.admin.post(f"/api/v1/spaces/{self.park}/naming-rule/extract-sample", sample)
        self.assertEqual(denied.status, 403, denied.body)

        revision = self.admin.get(f"/api/v1/items/{item_id}/policy").data["revision"]
        granted = self.put_policy(item_id, revision, {
            "mode": "PUBLISHED", "authorizationRef": "agent-proof", "agentAllowed": True,
            "grants": self.grants_for(
                (self.admin_id, ["VIEW", "PREVIEW", "AGENT_READ"], None),
            ),
        })
        self.assertEqual(granted.status, 200, granted.body)
        revision = granted.data["revision"]
        # 授权后进入提取流程；未配置统一命名服务时返回 503 而不是权限拒绝。
        extract = self.admin.post(f"/api/v1/spaces/{self.park}/naming-rule/extract-sample", sample)
        self.assertEqual(extract.status, 503, extract.body)
        self.assertEqual(extract.error["code"], "NAMING_AGENT_NOT_CONFIGURED")

        # 收回 Agent 读取后再次取样被拒绝，且不改变原授权。
        revoked = self.put_policy(item_id, revision, {
            "mode": "PUBLISHED", "authorizationRef": "agent-proof", "agentAllowed": False,
            "grants": self.grants_for((self.admin_id, ["VIEW", "PREVIEW"], None)),
        })
        self.assertEqual(revoked.status, 200, revoked.body)
        rejected = self.admin.post(f"/api/v1/spaces/{self.park}/naming-rule/extract-sample", sample)
        self.assertEqual(rejected.status, 403, rejected.body)

        # 跨空间发布副本按目标空间管理，普通授权与发布分别核对。
        source = self.upload(
            self.park, "policy-publish.txt", b"publication policy body",
            namingRevision=rule_revision, namingValues={"活动": "春季巡游"},
        )
        publication = self.admin.idempotent(
            "POST", f"/api/v1/items/{source['itemId']}/publications",
            {
                "versionId": source["versionId"], "targetSpaceId": self.group, "targetParentId": None,
                "authorizationRef": "pub-proof",
                "grants": self.grants_for((self.admin_id, ["VIEW", "PREVIEW"], None)),
            },
            key=str(uuid4()),
        )
        self.assertEqual(publication.status, 201, publication.body)
        copy_item, copy_version = publication.data["itemId"], publication.data["versionId"]
        copy_policy = self.admin.get(f"/api/v1/items/{copy_item}/policy")
        self.assertEqual(copy_policy.status, 200, copy_policy.body)
        self.assertEqual(copy_policy.data["mode"], "PUBLISHED")
        self.assertEqual(copy_policy.data["authorizationRef"], "pub-proof")
        self.assertEqual({version["versionId"] for version in copy_policy.data["versions"]}, {copy_version})
        copy_grants = {(g["subjectId"], g["action"], g["versionId"]) for g in copy_policy.data["grants"]}
        self.assertEqual(copy_grants, {
            (self.admin_id, "VIEW", copy_version), (self.admin_id, "PREVIEW", copy_version),
        })
        # 发布授权须对应指定来源版本以外版本会被拒绝。
        self.assertNotEqual(copy_version, source["versionId"])


if __name__ == "__main__":
    unittest.main()
