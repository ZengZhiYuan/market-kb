"""11 钉钉共享归档审核列表、状态区分、回执权限与游标绑定用例。"""

import json
import unittest
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from app.database import connect_database
from tests.kb_fixture import KbTestApp, PROJECT_ROOT, SKIP_REASON, database_available


@unittest.skipUnless(database_available(), SKIP_REASON)
class DwsArchiveReviewTests(unittest.TestCase):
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
        self.owner, owner_me = self.app.create_user(
            self.admin, "archive_owner", "归档员工", modules=["browse", "preview"], roles={self.park: "VIEWER"},
        )
        self.owner_id = owner_me["userId"]
        self.connection_id = str(uuid4())
        self.scope_id = str(uuid4())
        self.run_id = str(uuid4())
        admin_id = self.app.admin_user_id
        self.app.execute(
            """INSERT INTO source_connection (id,provider,provider_tenant_key,credential_ref)
               VALUES (%s,'DINGTALK','tenant-review','env:KB_REVIEW')""",
            (self.connection_id,),
        )
        self.app.execute(
            """INSERT INTO source_scope (id,connection_id,space_id,parent_id,selector,history_from,
                   authorization_ref,authorization_expires_at,acl_max_age_seconds,state)
               VALUES (%s,%s,%s,NULL,%s::jsonb,clock_timestamp()-interval '1 day','scope-proof',
                       clock_timestamp()+interval '1 day',3600,'ACTIVE')""",
            (self.scope_id, self.connection_id, self.park,
             json.dumps({"kind": "CONVERSATION", "ids": ["review-conv"]})),
        )
        self.app.execute(
            """INSERT INTO ingest_run (id,scope_id,kind,state,trace_id)
               VALUES (%s,%s,'IMPORT','COMPLETED','review-run-trace')""",
            (self.run_id, self.scope_id),
        )
        self.link_id, = self.app.query(
            """INSERT INTO source_user_link (connection_id,external_user_key,user_id,state,
                   verification_ref,verified_by,verified_at)
               VALUES (%s,'owner-key',%s,'VERIFIED','verify-owner',%s,clock_timestamp()-interval '1 minute')
               RETURNING id""",
            (self.connection_id, self.owner_id, admin_id),
        )[0]

    def add_source_item(self, key, *, state="PENDING", released=False, checked=None, valid=None,
                        revision=1) -> dict:
        object_id = uuid4()
        item_id = uuid4()
        version_id = uuid4()
        self.app.execute(
            """INSERT INTO source_object (id,connection_id,scope_id,kind,external_key,source_state)
               VALUES (%s,%s,%s,'DOCUMENT',%s,'ACTIVE')""",
            (str(object_id), self.connection_id, self.scope_id, f"obj-{key}-{object_id.hex}"),
        )
        self.app.execute(
            """INSERT INTO kb_item (id,space_id,parent_id,kind,title,name_key,state,access_mode,
                   policy_evidence_ref,policy_checked_at,policy_valid_until,source_object_id,
                   allow_manual_write,revision)
               VALUES (%s,%s,NULL,'DOCUMENT',%s,%s,'PENDING','SOURCE','proof',%s,%s,%s,false,%s)""",
            (str(item_id), self.park, f"归档资料 {key}", f"归档资料-{key}-{item_id.hex}",
             checked, valid, str(object_id), revision),
        )
        self.app.execute(
            """INSERT INTO kb_version (id,item_id,version_no,body_text,released_at,content_at)
               VALUES (%s,%s,1,%s,CASE WHEN %s THEN clock_timestamp() END,clock_timestamp())""",
            (str(version_id), str(item_id), f"内容 {key}", released),
        )
        if state == "ACTIVE":
            self.app.execute(
                """UPDATE kb_item SET state='ACTIVE',current_version_id=%s WHERE id=%s""",
                (str(version_id), str(item_id)),
            )
        # 常规 ingest_item 已归档记录。
        self.app.execute(
            """INSERT INTO ingest_item (run_id,source_object_id,discovered_key,artifact_kind,
                   acquisition_mode,state,item_id,version_id)
               VALUES (%s,%s,%s,'DOCUMENT','API','STORED',%s,%s)""",
            (self.run_id, str(object_id), f"discovered-{key}-{uuid4().hex}", str(item_id), str(version_id)),
        )
        return {
            "itemId": str(item_id), "versionId": str(version_id), "objectId": str(object_id),
            "revision": revision, "key": key,
        }

    def grant_owner(self, item_id, version_id):
        for action in ("VIEW", "PREVIEW"):
            self.app.execute(
                """INSERT INTO kb_item_grant (item_id,source_user_link_id,version_id,action)
                   VALUES (%s,%s,%s,%s)""",
                (item_id, str(self.link_id), version_id, action),
            )

    def add_audit(self, item_id, version_ids, created_at):
        self.app.execute(
            """INSERT INTO audit_event (actor_kind,resource_id,action,result,trace_id,details,created_at)
               VALUES ('SYSTEM',%s,'SOURCE_ACL_SET','SUCCESS',%s,%s::jsonb,%s)""",
            (item_id, uuid4().hex, json.dumps({"versionIds": version_ids}), created_at),
        )

    def seed_archive(self, outputs):
        """outputs: [(item_id, version_id, is_selected)]"""
        archive_id = uuid4()
        selection_id = uuid4()
        self.app.execute(
            """INSERT INTO dws_archive (id,actor_id,owner_id,grant_version,space_id,request_key,request_digest)
               VALUES (%s,%s,%s,1,%s,%s,%s)""",
            (str(archive_id), self.owner_id, self.owner_id, self.park, uuid4().hex, "a" * 64),
        )
        event_id, = self.app.query(
            """INSERT INTO outbox_event (event_type,aggregate_id,dedupe_key,payload,state,trace_id)
               VALUES ('DWS_EMPLOYEE_ARCHIVE',%s,%s,'{}'::jsonb,'COMPLETED','archive-trace')
               RETURNING id""",
            (str(selection_id), f"dws-employee-archive:{selection_id}"),
        )[0]
        self.app.execute(
            """INSERT INTO dws_archive_selection (id,archive_id,position,selection,outbox_id)
               VALUES (%s,%s,0,%s::jsonb,%s)""",
            (str(selection_id), str(archive_id),
             json.dumps({"kind": "resource", "conversationId": "c", "conversationKind": "GROUP",
                         "messageId": "m", "resourceId": "r", "resourceType": "file"}),
             str(event_id)),
        )
        for item_id, version_id, selected in outputs:
            self.app.execute(
                """INSERT INTO dws_archive_output (selection_id,scope_id,item_id,version_id,is_selected)
                   VALUES (%s,%s,%s,%s,%s)""",
                (str(selection_id), self.scope_id, item_id, version_id, selected),
            )
        return str(archive_id)

    def test_review_list_states_dedupe_pagination_and_permissions(self):
        now = datetime.now(timezone.utc)
        pending = self.add_source_item("pending", revision=11)
        selected = self.add_source_item("selected", revision=12)
        associated = self.add_source_item("associated", revision=13)
        granted = self.add_source_item(
            "granted", state="ACTIVE", released=True, checked=now - timedelta(seconds=2),
            valid=now + timedelta(hours=1), revision=14,
        )
        self.grant_owner(granted["itemId"], granted["versionId"])
        expired = self.add_source_item(
            "expired", state="ACTIVE", released=True, checked=now - timedelta(hours=2),
            valid=now - timedelta(hours=1), revision=15,
        )
        self.grant_owner(expired["itemId"], expired["versionId"])
        revoked = self.add_source_item(
            "revoked", state="ACTIVE", released=True, checked=now - timedelta(seconds=2),
            valid=now + timedelta(hours=1), revision=16,
        )
        self.add_audit(revoked["itemId"], [revoked["versionId"]], now - timedelta(hours=2))
        self.add_audit(revoked["itemId"], [], now - timedelta(hours=1))
        recheck = self.add_source_item(
            "recheck", state="ACTIVE", released=True, checked=now - timedelta(seconds=2),
            valid=now + timedelta(hours=1), revision=17,
        )
        archive_id = self.seed_archive([
            (selected["itemId"], selected["versionId"], True),
            (associated["itemId"], associated["versionId"], False),
            # 与常规 ingest_item 重复的同一资料版本只出现一次。
            (pending["itemId"], pending["versionId"], False),
        ])

        response = self.admin.get(f"/api/v1/admin/source-reviews?spaceId={self.park}&limit=100")
        self.assertEqual(response.status, 200, response.body)
        items = response.data["items"]
        pairs = [(entry["itemId"], entry["versionId"]) for entry in items]
        self.assertEqual(len(pairs), len(set(pairs)))
        self.assertEqual(pairs, sorted(pairs))
        expected_pairs = {
            (entry["itemId"], entry["versionId"])
            for entry in (pending, selected, associated, granted, expired, revoked, recheck)
        }
        self.assertEqual(set(pairs), expected_pairs)
        by_item = {entry["itemId"]: entry for entry in items}
        for entry in items:
            self.assertEqual(
                set(entry), {"itemId", "versionId", "itemRevision", "reviewState", "canReview"},
            )
        self.assertEqual(by_item[pending["itemId"]]["reviewState"], "PENDING")
        self.assertEqual(by_item[pending["itemId"]]["itemRevision"], 11)
        self.assertEqual(by_item[selected["itemId"]]["reviewState"], "PENDING")
        self.assertEqual(by_item[associated["itemId"]]["reviewState"], "PENDING")
        self.assertEqual(by_item[granted["itemId"]]["reviewState"], "GRANTED")
        self.assertEqual(by_item[expired["itemId"]]["reviewState"], "EXPIRED")
        self.assertEqual(by_item[revoked["itemId"]]["reviewState"], "REVOKED")
        self.assertEqual(by_item[recheck["itemId"]]["reviewState"], "RECHECK")
        self.assertTrue(all(entry["canReview"] for entry in items))

        # 游标绑定员工、空间与筛选条件；逐页结果与一次性读取一致。
        first = self.admin.get(f"/api/v1/admin/source-reviews?spaceId={self.park}&limit=1")
        self.assertEqual(first.status, 200, first.body)
        self.assertEqual(len(first.data["items"]), 1)
        cursor = first.data["nextCursor"]
        self.assertIsNotNone(cursor)
        collected = [first.data["items"][0]]
        while cursor:
            page = self.admin.get(
                f"/api/v1/admin/source-reviews?spaceId={self.park}&limit=1&cursor={cursor}",
            )
            self.assertEqual(page.status, 200, page.body)
            collected.extend(page.data["items"])
            cursor = page.data["nextCursor"]
        self.assertEqual(
            [(entry["itemId"], entry["versionId"]) for entry in collected],
            sorted([(entry["itemId"], entry["versionId"]) for entry in items]),
        )
        # 换空间使用同一游标被拒绝。
        wrong_space = self.admin.get(
            f"/api/v1/admin/source-reviews?spaceId={self.group}&cursor={first.data['nextCursor']}",
        )
        self.assertEqual(wrong_space.status, 400)
        self.assertEqual(wrong_space.error["code"], "INVALID_ARGUMENT")
        # 其他空间管理员使用该游标也被拒绝。
        other_admin, _ = self.app.create_user(
            self.admin, "review_other_admin", "其他审核员", modules=["source_acl", "browse"],
            roles={self.park: "SPACE_ADMIN"},
        )
        other_cursor = other_admin.get(
            f"/api/v1/admin/source-reviews?spaceId={self.park}&cursor={first.data['nextCursor']}",
        )
        self.assertEqual(other_cursor.status, 400)
        tampered = first.data["nextCursor"][:-1] + ("0" if first.data["nextCursor"][-1] != "0" else "1")
        bad_cursor = self.admin.get(f"/api/v1/admin/source-reviews?spaceId={self.park}&cursor={tampered}")
        self.assertEqual(bad_cursor.status, 400)
        # 参数范围校验。
        self.assertEqual(
            self.admin.get(f"/api/v1/admin/source-reviews?spaceId={self.park}&limit=0").status, 400,
        )
        self.assertEqual(
            self.admin.get(f"/api/v1/admin/source-reviews?spaceId={self.park}&limit=101").status, 400,
        )

        # 权限：缺少模块或不是该空间管理员均被拒绝。
        no_module, _ = self.app.create_user(
            self.admin, "review_no_module", "无模块管理员", modules=["browse"],
            roles={self.park: "SPACE_ADMIN"},
        )
        self.assertEqual(
            no_module.get(f"/api/v1/admin/source-reviews?spaceId={self.park}").status, 403,
        )
        viewer, _ = self.app.create_user(
            self.admin, "review_viewer", "只读查看者", modules=["source_acl", "browse"],
            roles={self.park: "VIEWER"},
        )
        self.assertEqual(
            viewer.get(f"/api/v1/admin/source-reviews?spaceId={self.park}").status, 403,
        )
        cross, _ = self.app.create_user(
            self.admin, "review_cross", "跨空间管理员", modules=["source_acl", "browse"],
            roles={self.group: "SPACE_ADMIN"},
        )
        cross_response = cross.get(f"/api/v1/admin/source-reviews?spaceId={self.park}")
        self.assertIn(cross_response.status, {403, 404})
        personal = self.admin.post("/api/v1/me/personal-space")
        self.assertEqual(personal.status, 200, personal.body)
        personal_response = self.admin.get(
            f"/api/v1/admin/source-reviews?spaceId={personal.data['id']}",
        )
        self.assertEqual(personal_response.status, 403)
        self.assertEqual(personal_response.error["code"], "ACTION_FORBIDDEN")

        # 从审核列表进入 04 的来源授权读回，审核后变为 GRANTED，再撤权变为 PENDING/REVOKED。
        checked = now - timedelta(seconds=2)
        valid = now + timedelta(minutes=5)
        body = {
            "authorizationRef": "review-proof", "checkedAt": checked.isoformat(),
            "validUntil": valid.isoformat(), "agentAllowed": False,
            "versions": [{"versionId": selected["versionId"], "grants": [
                {"externalUserKey": "owner-key", "actions": ["VIEW", "PREVIEW"]},
            ]}],
        }
        # 调整 item revision 与审核列表一致（初始 revision 12，未更新前 apply_snapshot 需要匹配）。
        self.app.execute("UPDATE kb_item SET revision=12 WHERE id=%s", (selected["itemId"],))
        applied = self.admin.idempotent(
            "PUT", f"/api/v1/items/{selected['itemId']}/source-acl", body, revision=12, key=str(uuid4()),
        )
        self.assertEqual(applied.status, 200, applied.body)
        after_grant = self.admin.get(f"/api/v1/admin/source-reviews?spaceId={self.park}&limit=100").data
        selected_state = next(
            entry for entry in after_grant["items"]
            if entry["itemId"] == selected["itemId"] and entry["versionId"] == selected["versionId"]
        )
        self.assertEqual(selected_state["reviewState"], "GRANTED")
        self.assertEqual(selected_state["itemRevision"], applied.data["revision"])
        snapshot = self.admin.get(f"/api/v1/items/{selected['itemId']}/source-acl")
        self.assertEqual(snapshot.status, 200, snapshot.body)
        self.assertEqual(snapshot.data["versions"][0]["versionId"], selected["versionId"])

        cleared = self.admin.idempotent(
            "PUT", f"/api/v1/items/{selected['itemId']}/source-acl",
            {**body, "checkedAt": (now - timedelta(seconds=1)).isoformat(),
             "validUntil": (now + timedelta(minutes=6)).isoformat(), "versions": []},
            revision=applied.data["revision"], key=str(uuid4()),
        )
        self.assertEqual(cleared.status, 200, cleared.body)
        after_clear = self.admin.get(f"/api/v1/admin/source-reviews?spaceId={self.park}&limit=100").data
        cleared_state = next(
            entry for entry in after_clear["items"]
            if entry["itemId"] == selected["itemId"] and entry["versionId"] == selected["versionId"]
        )
        self.assertEqual(cleared_state["reviewState"], "REVOKED")
        _ = archive_id

    def test_receipt_recomputes_can_read_for_current_actor(self):
        item = self.add_source_item("receipt", revision=21)
        archive_id = self.seed_archive([(item["itemId"], item["versionId"], True)])
        job_url = f"/api/v1/dws/employees/{self.owner_id}/archives/{archive_id}"
        # 未获得来源授权前：不暴露资料/版本编号，也不据此推断为待审核。
        receipt = self.owner.get(job_url)
        self.assertEqual(receipt.status, 200, receipt.body)
        entry = receipt.data["items"][0]
        self.assertEqual(entry["state"], "COMPLETED")
        self.assertFalse(entry["canRead"])
        self.assertIsNone(entry["itemId"])
        self.assertIsNone(entry["versionId"])

        now = datetime.now(timezone.utc)
        body = {
            "authorizationRef": "receipt-proof",
            "checkedAt": (now - timedelta(seconds=2)).isoformat(),
            "validUntil": (now + timedelta(minutes=5)).isoformat(),
            "agentAllowed": False,
            "versions": [{"versionId": item["versionId"], "grants": [
                {"externalUserKey": "owner-key", "actions": ["VIEW", "PREVIEW"]},
            ]}],
        }
        self.app.execute("UPDATE kb_item SET revision=21 WHERE id=%s", (item["itemId"],))
        applied = self.admin.idempotent(
            "PUT", f"/api/v1/items/{item['itemId']}/source-acl", body, revision=21, key=str(uuid4()),
        )
        self.assertEqual(applied.status, 200, applied.body)
        granted = self.owner.get(job_url)
        self.assertEqual(granted.status, 200, granted.body)
        granted_entry = granted.data["items"][0]
        self.assertTrue(granted_entry["canRead"])
        self.assertEqual(granted_entry["itemId"], item["itemId"])
        self.assertEqual(granted_entry["versionId"], item["versionId"])
        self.assertEqual(self.owner.get(f"/api/v1/items/{item['itemId']}/versions/{item['versionId']}").status, 200)

        # 其他系统管理员未获授权时无法得到版本链接。
        admin_receipt = self.admin.get(job_url)
        self.assertEqual(admin_receipt.status, 200, admin_receipt.body)
        self.assertFalse(admin_receipt.data["items"][0]["canRead"])
        self.assertIsNone(admin_receipt.data["items"][0]["itemId"])

        # 无关员工不能查看他人归档回执。
        other, _ = self.app.create_user(self.admin, "archive_other", "无关员工", modules=["browse"])
        forbidden = other.get(job_url)
        self.assertEqual(forbidden.status, 403)
        self.assertEqual(forbidden.error["code"], "ACTION_FORBIDDEN")

        # 撤回授权后回执立即不再提供版本链接与原版本读取。
        revoked = self.admin.idempotent(
            "PUT", f"/api/v1/items/{item['itemId']}/source-acl",
            {**body, "checkedAt": (now - timedelta(seconds=1)).isoformat(),
             "validUntil": (now + timedelta(minutes=6)).isoformat(), "versions": []},
            revision=applied.data["revision"], key=str(uuid4()),
        )
        self.assertEqual(revoked.status, 200, revoked.body)
        after_revoke = self.owner.get(job_url)
        self.assertFalse(after_revoke.data["items"][0]["canRead"])
        self.assertIsNone(after_revoke.data["items"][0]["itemId"])
        self.assertIsNone(after_revoke.data["items"][0]["versionId"])
        self.assertEqual(
            self.owner.get(f"/api/v1/items/{item['itemId']}/versions/{item['versionId']}").status, 404,
        )

    def test_compose_and_manifest_share_private_dws_state(self):
        compose = (PROJECT_ROOT / "deploy" / "compose.pilot.yaml").read_text(encoding="utf-8")
        self.assertGreaterEqual(compose.count("DWS_EMPLOYEE_STATE_DIR: /var/lib/kb-employee-dws"), 2)
        self.assertGreaterEqual(compose.count("employee_dws:/var/lib/kb-employee-dws"), 2)


if __name__ == "__main__":
    unittest.main()
