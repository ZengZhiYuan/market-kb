"""04 来源授权快照读回、差异提交与并发保护集成用例。"""

import json
import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.database import connect_database
from app.source_acl import source_snapshot_digest
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available


@unittest.skipUnless(database_available(), SKIP_REASON)
class SourceAclSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.app = KbTestApp()
        self.app.start()
        self.addCleanup(self.app.stop)
        self.admin = self.app.admin_client()
        self.park = self.app.space_id("park-p")
        self.group = self.app.space_id("group-g")
        self.app.set_space_roles(self.admin, self.app.admin_user_id, {self.park: "SPACE_ADMIN"})
        self.fixture = self.seed_source_fixture()

    def seed_source_fixture(self):
        client_a, me_a = self.app.create_user(
            self.admin, "staff_a", "员工甲", modules=["browse", "preview", "download"],
            roles={self.park: "VIEWER"},
        )
        client_b, me_b = self.app.create_user(
            self.admin, "staff_b", "员工乙", modules=["browse", "preview", "download", "source_acl"],
            roles={self.park: "VIEWER"},
        )
        admin_id = self.app.admin_user_id
        with connect_database(self.app.database_url, autocommit=True) as connection:
            connection_id, = connection.execute(
                """INSERT INTO source_connection (provider,provider_tenant_key,credential_ref)
                   VALUES ('DINGTALK','tenant-acl','env:KB_TEST_SOURCE') RETURNING id""",
            ).fetchone()
            scope_id, = connection.execute(
                """INSERT INTO source_scope (connection_id,space_id,parent_id,selector,history_from,
                       authorization_ref,authorization_expires_at,acl_max_age_seconds,state)
                   VALUES (%s,%s,NULL,%s::jsonb,clock_timestamp()-interval '1 day',
                       'scope-proof',clock_timestamp()+interval '1 day',3600,'ACTIVE') RETURNING id""",
                (connection_id, self.park, json.dumps({"kind": "CONVERSATION", "ids": ["c1"]})),
            ).fetchone()
            object_id, = connection.execute(
                """INSERT INTO source_object (connection_id,scope_id,kind,external_key,source_state)
                   VALUES (%s,%s,'DOCUMENT','doc-1','ACTIVE') RETURNING id""",
                (connection_id, scope_id),
            ).fetchone()
            item_id, = connection.execute(
                """INSERT INTO kb_item (space_id,parent_id,kind,title,name_key,state,access_mode,
                       policy_evidence_ref,source_object_id,allow_manual_write,revision)
                   VALUES (%s,NULL,'DOCUMENT','来源资料 F','来源资料 f','PENDING','SOURCE','proof',%s,false,1)
                   RETURNING id""",
                (self.park, object_id),
            ).fetchone()
            v1, = connection.execute(
                """INSERT INTO kb_version (item_id,version_no,body_text,content_at)
                   VALUES (%s,1,'V1 body',clock_timestamp()) RETURNING id""", (item_id,),
            ).fetchone()
            v2, = connection.execute(
                """INSERT INTO kb_version (item_id,version_no,body_text,content_at)
                   VALUES (%s,2,'V2 body',clock_timestamp()) RETURNING id""", (item_id,),
            ).fetchone()
            run_id, = connection.execute(
                """INSERT INTO ingest_run (scope_id,kind,state,trace_id)
                   VALUES (%s,'IMPORT','COMPLETED','0123456789abcdef0123456789abcdef') RETURNING id""",
                (scope_id,),
            ).fetchone()
            for version_id, discovered_key, revision_key in ((v1, "doc-1-v1", "rev-1"), (v2, "doc-1-v2", "rev-2")):
                connection.execute(
                    """INSERT INTO ingest_item (run_id,source_object_id,discovered_key,artifact_kind,
                           source_revision_key,acquisition_mode,state,item_id,version_id)
                       VALUES (%s,%s,%s,'DOCUMENT',%s,'API','STORED',%s,%s)""",
                    (run_id, object_id, discovered_key, revision_key, item_id, version_id),
                )
            link_a, = connection.execute(
                """INSERT INTO source_user_link (connection_id,external_user_key,user_id,state,
                       verification_ref,verified_by,verified_at)
                   VALUES (%s,'A',%s,'VERIFIED','verify-a',%s,clock_timestamp()-interval '1 minute') RETURNING id""",
                (connection_id, me_a["userId"], admin_id),
            ).fetchone()
            link_b, = connection.execute(
                """INSERT INTO source_user_link (connection_id,external_user_key,user_id,state,
                       verification_ref,verified_by,verified_at)
                   VALUES (%s,'B',%s,'VERIFIED','verify-b',%s,clock_timestamp()-interval '1 minute') RETURNING id""",
                (connection_id, me_b["userId"], admin_id),
            ).fetchone()
        return {
            "connection_id": str(connection_id), "scope_id": str(scope_id), "object_id": str(object_id),
            "item_id": str(item_id), "v1": str(v1), "v2": str(v2), "run_id": str(run_id),
            "link_a": str(link_a), "link_b": str(link_b), "user_a": me_a["userId"], "user_b": me_b["userId"],
            "client_a": client_a, "client_b": client_b,
        }

    def snapshot_body(self, versions, *, agent_allowed=False):
        now = datetime.now(timezone.utc)
        return {
            "authorizationRef": "re-verified-proof",
            "checkedAt": (now - timedelta(seconds=2)).isoformat(),
            "validUntil": (now + timedelta(minutes=5)).isoformat(),
            "agentAllowed": agent_allowed,
            "versions": versions,
        }

    def put_acl(self, body, *, revision, key=None, digest=None):
        headers = {"Idempotency-Key": key or str(uuid4())}
        if revision is not None:
            headers["If-Match"] = f'"{revision}"'
        if digest is not None:
            headers["X-Source-ACL-Digest"] = digest
        return self.admin.request(
            "PUT", f"/api/v1/items/{self.fixture['item_id']}/source-acl", body, headers=headers,
        )

    def get_acl(self, client=None):
        return (client or self.admin).get(f"/api/v1/items/{self.fixture['item_id']}/source-acl")

    def baseline_body(self):
        return self.snapshot_body([
            {"versionId": self.fixture["v1"], "grants": [
                {"externalUserKey": "A", "actions": ["VIEW", "PREVIEW"]},
            ]},
            {"versionId": self.fixture["v2"], "grants": [
                {"externalUserKey": "B", "actions": ["VIEW", "PREVIEW", "DOWNLOAD"]},
            ]},
        ])

    def apply_baseline(self):
        body = self.baseline_body()
        response = self.put_acl(body, revision=1)
        self.assertEqual(response.status, 200, response.body)
        snapshot = self.get_acl()
        self.assertEqual(snapshot.status, 200, snapshot.body)
        return body, response, snapshot.data

    def test_edit_one_keeps_other_version(self):
        _, applied, snapshot = self.apply_baseline()
        self.assertEqual(applied.data["state"], "ACTIVE")
        self.assertEqual(applied.data["revision"], 2)
        self.assertEqual(snapshot["revision"], 2)
        self.assertTrue(snapshot["editable"])
        self.assertFalse(snapshot["agentAllowed"])
        self.assertEqual(len(snapshot["snapshotDigest"]), 64)
        versions = {entry["versionId"]: entry["grants"] for entry in snapshot["versions"]}
        self.assertEqual(versions[self.fixture["v1"]], [
            {"externalUserKey": "A", "actions": ["VIEW", "PREVIEW"]},
        ])
        self.assertEqual(versions[self.fixture["v2"]], [
            {"externalUserKey": "B", "actions": ["VIEW", "PREVIEW", "DOWNLOAD"]},
        ])
        # 只读接口只返回审核所需字段，不包含正文、凭据或无关信息。
        raw_snapshot = json.dumps(snapshot, ensure_ascii=False)
        for forbidden in ("V1 body", "V2 body", "env:KB_TEST_SOURCE", "authorizationRef", "verify-a"):
            self.assertNotIn(forbidden, raw_snapshot)

        client_a, client_b = self.fixture["client_a"], self.fixture["client_b"]
        self.assertEqual(client_b.get(f"/api/v1/items/{self.fixture['item_id']}/versions/{self.fixture['v2']}/download").status, 200)

        # 删除乙对 V2 的下载权，甲对 V1 的授权保持不变。
        updated = self.snapshot_body([
            {"versionId": self.fixture["v1"], "grants": [
                {"externalUserKey": "A", "actions": ["VIEW", "PREVIEW"]},
            ]},
            {"versionId": self.fixture["v2"], "grants": [
                {"externalUserKey": "B", "actions": ["VIEW", "PREVIEW"]},
            ]},
        ])
        response = self.put_acl(updated, revision=snapshot["revision"], digest=snapshot["snapshotDigest"])
        self.assertEqual(response.status, 200, response.body)
        self.assertEqual(response.data["revision"], 3)
        fresh = self.get_acl().data
        fresh_versions = {entry["versionId"]: entry["grants"] for entry in fresh["versions"]}
        self.assertEqual(fresh_versions[self.fixture["v1"]], [
            {"externalUserKey": "A", "actions": ["VIEW", "PREVIEW"]},
        ])
        self.assertEqual(fresh_versions[self.fixture["v2"]], [
            {"externalUserKey": "B", "actions": ["VIEW", "PREVIEW"]},
        ])
        # 实际接口对照：甲仍可预览 V1，乙仍可预览 V2 但下载被拒绝。
        item, v1, v2 = self.fixture["item_id"], self.fixture["v1"], self.fixture["v2"]
        self.assertEqual(client_a.get(f"/api/v1/items/{item}/versions/{v1}").status, 200)
        self.assertEqual(client_a.get(f"/api/v1/items/{item}/versions/{v1}/preview").status, 200)
        self.assertEqual(client_a.get(f"/api/v1/items/{item}/versions/{v1}/download").status, 403)
        b_version = client_b.get(f"/api/v1/items/{item}/versions/{v2}")
        self.assertEqual(b_version.status, 200, b_version.body)
        self.assertNotIn("DOWNLOAD", b_version.data["actions"])
        self.assertEqual(client_b.get(f"/api/v1/items/{item}/versions/{v2}/preview").status, 200)
        denied = client_b.get(f"/api/v1/items/{item}/versions/{v2}/download")
        self.assertEqual(denied.status, 403)
        self.assertEqual(denied.error["code"], "ACTION_FORBIDDEN")

    def test_rebind_without_item_revision_change(self):
        _, _, snapshot = self.apply_baseline()
        revision = snapshot["revision"]
        digest = snapshot["snapshotDigest"]
        with connect_database(self.app.database_url, autocommit=True) as connection:
            connection.execute(
                "UPDATE source_user_link SET state='REVOKED', revoked_at=clock_timestamp() WHERE id=%s",
                (self.fixture["link_b"],),
            )
        # 重新绑定后资料修订号不变，但绑定核验时间与状态已变化。
        with connect_database(self.app.database_url, autocommit=True) as connection:
            connection.execute(
                """UPDATE source_user_link SET state='VERIFIED', verified_at=clock_timestamp(),
                       verification_ref='verify-b-2' WHERE id=%s""",
                (self.fixture["link_b"],),
            )
        changed = self.snapshot_body([
            {"versionId": self.fixture["v1"], "grants": [
                {"externalUserKey": "A", "actions": ["VIEW", "PREVIEW"]},
            ]},
            {"versionId": self.fixture["v2"], "grants": [
                {"externalUserKey": "B", "actions": ["VIEW", "PREVIEW"]},
            ]},
        ])
        stale = self.put_acl(changed, revision=revision, digest=digest)
        self.assertEqual(stale.status, 409)
        self.assertEqual(stale.error["code"], "REVISION_CONFLICT")
        # 旧客户端不带摘要头时仍受修订号与绑定时效保护。
        legacy_body = self.snapshot_body([
            {"versionId": self.fixture["v1"], "grants": [
                {"externalUserKey": "A", "actions": ["VIEW", "PREVIEW"]},
            ]},
            {"versionId": self.fixture["v2"], "grants": [
                {"externalUserKey": "B", "actions": ["VIEW", "PREVIEW"]},
            ]},
        ])
        legacy = self.put_acl(legacy_body, revision=revision)
        self.assertEqual(legacy.status, 409)
        # 快照摘要会随绑定状态变化。
        latest = self.get_acl().data
        self.assertTrue(latest["editable"])
        self.assertEqual(latest["revision"], revision)
        self.assertNotEqual(latest["snapshotDigest"], digest)
        grants = self.app.query(
            "SELECT action, version_id FROM kb_item_grant WHERE item_id=%s ORDER BY version_id, action",
            (self.fixture["item_id"],),
        )
        self.assertEqual(len(grants), 5)

    def test_replay_after_snapshot_applied(self):
        # 首次提交成功后，同键同内容重放（即使资料修订号已前进）返回原响应且只写一次。
        key = str(uuid4())
        body = self.baseline_body()
        created = self.put_acl(body, revision=1, key=key)
        self.assertEqual(created.status, 200, created.body)
        replay = self.put_acl(body, revision=1, key=key)
        self.assertEqual(replay.status, 200, replay.body)
        self.assertEqual(replay.data, created.data)
        self.assertEqual(replay.body["traceId"], created.body["traceId"])
        audit_count = self.app.query(
            "SELECT count(*) FROM audit_event WHERE action='SOURCE_ACL_SET' AND result='SUCCESS' AND resource_id=%s",
            (self.fixture["item_id"],),
        )[0][0]
        self.assertEqual(audit_count, 1)

        # 带快照摘要头的写入同样支持同键同内容重放。
        current = self.get_acl().data
        updated = self.snapshot_body([
            {"versionId": self.fixture["v1"], "grants": [
                {"externalUserKey": "A", "actions": ["VIEW", "PREVIEW"]},
            ]},
            {"versionId": self.fixture["v2"], "grants": [
                {"externalUserKey": "B", "actions": ["VIEW", "PREVIEW"]},
            ]},
        ])
        key2 = str(uuid4())
        first_write = self.put_acl(
            updated, revision=current["revision"], key=key2, digest=current["snapshotDigest"],
        )
        self.assertEqual(first_write.status, 200, first_write.body)
        replay2 = self.put_acl(
            updated, revision=current["revision"], key=key2, digest=current["snapshotDigest"],
        )
        self.assertEqual(replay2.status, 200, replay2.body)
        self.assertEqual(replay2.data, first_write.data)
        self.assertEqual(replay2.body["traceId"], first_write.body["traceId"])
        audit_count = self.app.query(
            "SELECT count(*) FROM audit_event WHERE action='SOURCE_ACL_SET' AND result='SUCCESS' AND resource_id=%s",
            (self.fixture["item_id"],),
        )[0][0]
        self.assertEqual(audit_count, 2)

    def test_no_partial_snapshot_on_denial(self):
        # 缺少 source_acl 模块：空间管理员也不能读出来源员工编号。
        no_module, _ = self.app.create_user(
            self.admin, "staff_no_module", "无模块员工", modules=["browse"],
            roles={self.park: "SPACE_ADMIN"},
        )
        denied = self.get_acl(no_module)
        self.assertEqual(denied.status, 403)
        self.assertEqual(denied.error["code"], "MODULE_FORBIDDEN")
        self.assertNotIn("externalUserKey", json.dumps(denied.body))
        denied_put = no_module.request(
            "PUT", f"/api/v1/items/{self.fixture['item_id']}/source-acl", self.baseline_body(),
            headers={"Idempotency-Key": str(uuid4()), "If-Match": '"1"'},
        )
        self.assertEqual(denied_put.status, 403)

        # 有模块但无资料读取权时，不能通过审核接口探测待授权资料。
        viewer, _ = self.app.create_user(
            self.admin, "staff_acl_viewer", "授权查看者", modules=["source_acl", "browse"],
            roles={self.park: "VIEWER"},
        )
        hidden = self.get_acl(viewer)
        self.assertEqual(hidden.status, 404)
        self.assertEqual(hidden.error["code"], "RESOURCE_NOT_FOUND")
        self.assertNotIn("externalUserKey", json.dumps(hidden.body))

        # 其他空间管理员不能跨空间读取。
        other_space, _ = self.app.create_user(
            self.admin, "staff_group_admin", "集团管理员", modules=["source_acl", "browse"],
            roles={self.group: "SPACE_ADMIN"},
        )
        cross = self.get_acl(other_space)
        self.assertIn(cross.status, {403, 404})
        self.assertNotIn("externalUserKey", json.dumps(cross.body))

        _, _, snapshot = self.apply_baseline()
        # 乙可以读取当前版本，但没有空间管理权。
        not_admin = self.get_acl(self.fixture["client_b"])
        self.assertEqual(not_admin.status, 403)
        self.assertEqual(not_admin.error["code"], "ACTION_FORBIDDEN")
        self.assertNotIn("externalUserKey", json.dumps(not_admin.body))

        # 保存失败不得部分更新授权：未核验员工被拒绝。
        before = self.app.query(
            "SELECT version_id, action FROM kb_item_grant WHERE item_id=%s ORDER BY version_id, action",
            (self.fixture["item_id"],),
        )
        bad = self.snapshot_body([
            {"versionId": self.fixture["v1"], "grants": [
                {"externalUserKey": "A", "actions": ["VIEW", "PREVIEW"]},
            ]},
            {"versionId": self.fixture["v2"], "grants": [
                {"externalUserKey": "UNKNOWN", "actions": ["VIEW"]},
            ]},
        ])
        rejected = self.put_acl(bad, revision=snapshot["revision"], digest=snapshot["snapshotDigest"])
        self.assertEqual(rejected.status, 422, rejected.body)
        self.assertEqual(rejected.error["code"], "SOURCE_AUTHORIZATION_REQUIRED")
        after = self.app.query(
            "SELECT version_id, action FROM kb_item_grant WHERE item_id=%s ORDER BY version_id, action",
            (self.fixture["item_id"],),
        )
        self.assertEqual(after, before)
        # 无效摘要头格式返回 400，且不改动授权。
        invalid_header = self.put_acl(
            self.baseline_body(), revision=snapshot["revision"], digest="not-a-digest",
        )
        self.assertEqual(invalid_header.status, 400)
        self.assertEqual(invalid_header.error["code"], "INVALID_ARGUMENT")
        self.assertEqual(self.app.query(
            "SELECT version_id, action FROM kb_item_grant WHERE item_id=%s ORDER BY version_id, action",
            (self.fixture["item_id"],),
        ), before)

    def test_clear_all_returns_item_to_pending_and_old_links_fail(self):
        _, _, snapshot = self.apply_baseline()
        clearing = self.snapshot_body([])
        cleared = self.put_acl(clearing, revision=snapshot["revision"], digest=snapshot["snapshotDigest"])
        self.assertEqual(cleared.status, 200, cleared.body)
        self.assertEqual(cleared.data["state"], "PENDING")
        self.assertIsNone(cleared.data["versionId"])
        fresh = self.get_acl().data
        self.assertEqual(fresh["versions"], [])
        self.assertFalse(fresh["agentAllowed"])
        # 旧引用和文件网关均不再提供内容。
        item, v1 = self.fixture["item_id"], self.fixture["v1"]
        client_a = self.fixture["client_a"]
        self.assertEqual(client_a.get(f"/api/v1/items/{item}/versions/{v1}/preview").status, 404)
        self.assertEqual(client_a.get(f"/api/v1/items/{item}/versions/{v1}/download").status, 404)

    def test_invalid_binding_and_limits_block_editing(self):
        _, _, snapshot = self.apply_baseline()
        with connect_database(self.app.database_url, autocommit=True) as connection:
            connection.execute(
                "UPDATE source_user_link SET state='REVOKED', revoked_at=clock_timestamp() WHERE id=%s",
                (self.fixture["link_b"],),
            )
        broken = self.get_acl().data
        self.assertFalse(broken["editable"])
        self.assertIn(
            {"externalUserKey": "B", "reason": "LINK_REVOKED"},
            broken["invalidLinks"],
        )

    def test_snapshot_digest_is_stable_and_sensitive(self):
        class FakeItem:
            id = uuid4()
            revision = 5

        scope = {
            "scopeId": uuid4(), "scopeRevision": 3, "connectionRevision": 2,
        }
        grants = [
            {"versionId": str(uuid4()), "action": "VIEW", "linkId": str(uuid4()), "externalUserKey": "A",
             "userId": str(uuid4()), "verifiedAt": "2026-12-16T10:00:00+08:00", "linkState": "VERIFIED",
             "accountStatus": "ACTIVE"},
        ]
        first = source_snapshot_digest(FakeItem(), scope, grants)
        self.assertEqual(first, source_snapshot_digest(FakeItem(), scope, list(grants)))
        changed = [{**grants[0], "verifiedAt": "2026-12-16T10:01:00+08:00"}]
        self.assertNotEqual(first, source_snapshot_digest(FakeItem(), scope, changed))
        changed_scope = {**scope, "connectionRevision": 4}
        self.assertNotEqual(first, source_snapshot_digest(FakeItem(), changed_scope, grants))


if __name__ == "__main__":
    unittest.main()
