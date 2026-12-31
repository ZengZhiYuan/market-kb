"""05 跨入口一致性回归：执行期撤权、读取间撤权、停用换号、发布与恢复。"""

import hashlib
import json
import secrets
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from app.database import connect_database
from app.item_access import ItemAccess
from app.mcp_api import ExcerptInput, Locator, SearchInput, excerpt_tool, search_tool
from app.search_terms import terms
from app.upload_worker import verify_upload
from app.web_auth import AuthError
from app.workbuddy_auth import WorkBuddyConfig
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available


@unittest.skipUnless(database_available(), SKIP_REASON)
class AccessLifecycleTests(unittest.TestCase):
    def new_app(self, **kwargs):
        app = KbTestApp(**kwargs)
        app.start()
        self.addCleanup(app.stop)
        return app

    def upload_pending(self, app, client, space_id, name, data, **extra):
        body = {
            "spaceId": space_id, "parentId": None, "fileName": name, "contentType": "text/plain",
            "sizeBytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), **extra,
        }
        initiated = client.idempotent("POST", "/api/v1/uploads", body, key=str(uuid4()))
        self.assertEqual(initiated.status, 201, initiated.body)
        upload_id = initiated.data["uploadId"]
        app.storage.write_staging(f"staging/uploads/{upload_id}", data)
        completed = client.idempotent(
            "POST", f"/api/v1/uploads/{upload_id}/complete", {"parts": []}, key=str(uuid4()),
        )
        self.assertEqual(completed.status, 202, completed.body)
        return upload_id

    def upload_and_verify(self, app, client, space_id, name, data, **extra):
        upload_id = self.upload_pending(app, client, space_id, name, data, **extra)
        app.run_worker({"UPLOAD_VERIFY": lambda connection, task: verify_upload(connection, task, app.storage)})
        status = client.get(f"/api/v1/uploads/{upload_id}")
        self.assertEqual(status.data["state"], "COMPLETED", status.body)
        return status.data

    def test_folders_first_across_spaces_children_and_page_boundaries(self):
        app = self.new_app()
        admin = app.admin_client()
        park = app.space_id("park-p")
        app.set_space_roles(admin, app.admin_user_id, {park: "SPACE_ADMIN"})
        personal = admin.post("/api/v1/me/personal-space").data["id"]

        def populate(space, parent=None):
            folder_ids = []
            for title in ("Z-folder", "Y-folder"):
                created = admin.idempotent(
                    "POST", f"/api/v1/spaces/{space}/folders", {"title": title, "parentId": parent},
                )
                self.assertEqual(created.status, 201, created.body)
                folder_ids.append(created.data["id"])
            for title in ("B.txt", "A.txt"):
                self.upload_and_verify(app, admin, space, title, b"sample", parentId=parent)
            return folder_ids[0]

        def pages(path, limit):
            rows = []
            cursor = None
            while True:
                url = path + ("&" if "?" in path else "?") + f"limit={limit}"
                response = admin.get(url + (f"&cursor={cursor}" if cursor else ""))
                self.assertEqual(response.status, 200, response.body)
                rows.extend(response.data["items"])
                self.assertEqual(len(rows), len({item["id"] for item in rows}))
                cursor = response.data["nextCursor"]
                if not cursor:
                    return [item["title"] for item in rows]

        expected = ["Y-folder", "Z-folder", "A.txt", "B.txt"]
        for space in (personal, park):
            parent = populate(space)
            populate(space, parent)
            path = f"/api/v1/spaces/{space}/items"
            self.assertEqual(pages(path, 2), expected)
            self.assertEqual(pages(f"{path}?parentId={parent}", 1), expected)
            self.assertEqual(pages(f"{path}?kinds=DOCUMENT", 1), expected[2:])
        self.assertEqual(pages("/api/v1/items?rootOnly=true", 3), [title for title in expected for _ in range(2)])

    def test_revoke_while_verifying(self):
        app = self.new_app()
        admin = app.admin_client()
        park = app.space_id("park-p")
        group = app.space_id("group-g")
        app.set_space_roles(admin, app.admin_user_id, {park: "SPACE_ADMIN", group: "SPACE_ADMIN"})
        handlers = {"UPLOAD_VERIFY": lambda connection, task: verify_upload(connection, task, app.storage)}

        worker, worker_me = app.create_user(
            admin, "worker_m", "上传管理员", modules=["upload", "browse", "preview"],
            roles={park: "SPACE_ADMIN"},
        )
        upload_id = self.upload_pending(app, worker, park, "revoked-module.txt", b"module revoke content")
        app.set_modules(admin, worker_me["userId"], ["browse", "preview"])
        app.run_worker(handlers)
        row = app.query(
            "SELECT state, error_code, result_version_id FROM upload_session WHERE id=%s", (upload_id,),
        )[0]
        self.assertEqual(row[0], "FAILED")
        self.assertEqual(row[1], "MODULE_UPLOAD_FORBIDDEN")
        self.assertIsNone(row[2])
        versions, = app.query("SELECT count(*) FROM kb_version")[0]
        self.assertEqual(versions, 0)
        audit = app.query(
            "SELECT result, reason_code FROM audit_event WHERE resource_id=%s AND action='UPLOAD_VERIFY'", (upload_id,),
        )
        self.assertEqual(audit, [("FAILED", "MODULE_UPLOAD_FORBIDDEN")])
        # 被撤权员工不能继续查询进度；运维可通过追踪号与 upload_session 核对失败原因。
        denied = worker.get(f"/api/v1/uploads/{upload_id}")
        self.assertEqual(denied.status, 403)

        # 撤销目标空间写权。
        manager, manager_me = app.create_user(
            admin, "worker_role", "空间管理员", modules=["upload", "browse"],
            roles={park: "SPACE_ADMIN"},
        )
        upload_id2 = self.upload_pending(app, manager, park, "revoked-role.txt", b"role revoke content")
        app.set_space_roles(admin, manager_me["userId"], {park: "VIEWER"})
        app.run_worker(handlers)
        row2 = app.query(
            "SELECT state, error_code, result_version_id FROM upload_session WHERE id=%s", (upload_id2,),
        )[0]
        self.assertEqual(row2[0], "FAILED")
        self.assertEqual(row2[1], "CATALOG_ROOT_WRITE_FORBIDDEN")
        self.assertIsNone(row2[2])
        self.assertEqual(app.query("SELECT count(*) FROM kb_version")[0][0], 0)

        # 允许对照：仍具权限的员工上传成功并产生唯一正式版本。
        allowed, _ = app.create_user(
            admin, "worker_ok", "正常上传者", modules=["upload", "browse", "preview"],
            roles={park: "SPACE_ADMIN"},
        )
        ok = self.upload_and_verify(app, allowed, park, "allowed.txt", b"allowed content")
        self.assertEqual(ok["state"], "COMPLETED")
        self.assertEqual(app.query("SELECT count(*) FROM kb_version")[0][0], 1)
        self.assertEqual(app.query("SELECT count(*) FROM kb_item WHERE state='ACTIVE'")[0][0], 1)

    def seed_source_world(self, app, admin):
        park = app.space_id("park-p")
        group = app.space_id("group-g")
        app.set_space_roles(admin, app.admin_user_id, {park: "SPACE_ADMIN", group: "SPACE_ADMIN"})
        client_a, me_a = app.create_user(
            admin, "source_a", "来源员工甲", modules=["browse", "search", "preview", "download"],
            roles={park: "VIEWER", group: "VIEWER"},
        )
        client_b, me_b = app.create_user(
            admin, "source_b", "来源员工乙", modules=["browse", "search", "preview", "download"],
            roles={park: "VIEWER"},
        )
        admin_id = app.admin_user_id
        scope_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        checked_at = datetime.now(timezone.utc) - timedelta(seconds=2)
        valid_until = datetime.now(timezone.utc) + timedelta(minutes=5)
        with connect_database(app.database_url, autocommit=True) as connection:
            connection_id, = connection.execute(
                """INSERT INTO source_connection (provider,provider_tenant_key,credential_ref)
                   VALUES ('DINGTALK','tenant-lifecycle','env:KB_TEST_SOURCE') RETURNING id""",
            ).fetchone()
            scope_id, = connection.execute(
                """INSERT INTO source_scope (connection_id,space_id,parent_id,selector,history_from,
                       authorization_ref,authorization_expires_at,acl_max_age_seconds,state)
                   VALUES (%s,%s,NULL,%s::jsonb,clock_timestamp()-interval '1 day',
                       'scope-proof',clock_timestamp()+interval '1 day',3600,'ACTIVE') RETURNING id""",
                (connection_id, park, json.dumps({"kind": "CONVERSATION", "ids": ["conv-1"]})),
            ).fetchone()
            run_id, = connection.execute(
                """INSERT INTO ingest_run (scope_id,kind,state,trace_id)
                   VALUES (%s,'IMPORT','COMPLETED','abcdefabcdefabcdefabcdefabcdefab') RETURNING id""",
                (scope_id,),
            ).fetchone()
            link_a, = connection.execute(
                """INSERT INTO source_user_link (connection_id,external_user_key,user_id,state,
                       verification_ref,verified_by,verified_at)
                   VALUES (%s,'A',%s,'VERIFIED','verify-a',%s,%s) RETURNING id""",
                (connection_id, me_a["userId"], admin_id, scope_at),
            ).fetchone()
            link_b, = connection.execute(
                """INSERT INTO source_user_link (connection_id,external_user_key,user_id,state,
                       verification_ref,verified_by,verified_at)
                   VALUES (%s,'B',%s,'VERIFIED','verify-b',%s,%s) RETURNING id""",
                (connection_id, me_b["userId"], admin_id, scope_at),
            ).fetchone()
        world = {
            "app": app, "admin": admin, "admin_id": admin_id, "park": park, "group": group,
            "connection_id": str(connection_id), "scope_id": str(scope_id), "run_id": str(run_id),
            "link_a": str(link_a), "link_b": str(link_b), "user_a": me_a["userId"], "user_b": me_b["userId"],
            "client_a": client_a, "client_b": client_b, "checked_at": checked_at, "valid_until": valid_until,
            "scope_at": scope_at,
        }
        return world

    def seed_source_item(self, world, key, title, body, grants, *, agent_allowed=False,
                         discovered_offset=0):
        app = world["app"]
        checked = datetime.now(timezone.utc) - timedelta(seconds=2)
        valid = datetime.now(timezone.utc) + timedelta(minutes=5)
        with connect_database(app.database_url, autocommit=True) as connection:
            object_id, = connection.execute(
                """INSERT INTO source_object (connection_id,scope_id,kind,external_key,source_state)
                   VALUES (%s,%s,'DOCUMENT',%s,'ACTIVE') RETURNING id""",
                (world["connection_id"], world["scope_id"], f"doc-{key}"),
            ).fetchone()
            item_id, = connection.execute(
                """INSERT INTO kb_item (space_id,parent_id,kind,title,name_key,state,access_mode,
                       policy_evidence_ref,source_object_id,allow_manual_write,revision)
                   VALUES (%s,NULL,'DOCUMENT',%s,%s,'PENDING','SOURCE','proof',%s,false,1) RETURNING id""",
                (world["park"], title, title.casefold(), object_id),
            ).fetchone()
            version_ids = []
            for version_no in range(1, len(grants) + 1):
                version_id, = connection.execute(
                    """INSERT INTO kb_version (item_id,version_no,body_text,content_at)
                       VALUES (%s,%s,%s,clock_timestamp()-make_interval(mins=>%s)) RETURNING id""",
                    (item_id, version_no, body, 60 + discovered_offset),
                ).fetchone()
                version_ids.append(version_id)
                connection.execute(
                    """INSERT INTO ingest_item (run_id,source_object_id,discovered_key,artifact_kind,
                           source_revision_key,acquisition_mode,state,item_id,version_id)
                       VALUES (%s,%s,%s,'DOCUMENT',%s,'API','STORED',%s,%s)""",
                    (world["run_id"], object_id, f"doc-{key}-v{version_no}", f"rev-{key}-{version_no}",
                     item_id, version_id),
                )
        body_payload = {
            "authorizationRef": "scope-proof",
            "checkedAt": checked.isoformat(),
            "validUntil": valid.isoformat(),
            "agentAllowed": agent_allowed,
            "versions": [
                {"versionId": str(version_ids[index]), "grants": [
                    {"externalUserKey": external_key, "actions": actions}
                    for external_key, actions in version_grants
                ]}
                for index, version_grants in enumerate(grants)
            ],
        }
        response = world["admin"].idempotent(
            "PUT", f"/api/v1/items/{item_id}/source-acl", body_payload, revision=1, key=str(uuid4()),
        )
        self.assertEqual(response.status, 200, response.body)
        for version_id in version_ids:
            token_text = " ".join(terms(title))
            app.execute(
                "UPDATE kb_version SET search_title_terms=to_tsvector('simple',%s) WHERE id=%s",
                (token_text, version_id),
            )
            chunk_text = "alpha snippet " + body
            app.execute(
                """INSERT INTO kb_search_chunk (version_id,ordinal,text,terms)
                   VALUES (%s,0,%s,to_tsvector('simple',%s))""",
                (version_id, chunk_text, " ".join(terms(chunk_text))),
            )
        return str(item_id), [str(version_id) for version_id in version_ids]

    def test_revoke_between_reads(self):
        app = self.new_app()
        world = self.seed_source_world(app, app.admin_client())
        admin = world["admin"]
        client_a, client_b = world["client_a"], world["client_b"]

        f1, (f1v1,) = self.seed_source_item(world, "f1", "alpha 资料一", "original body one", [
            [("A", ["VIEW", "PREVIEW", "DOWNLOAD", "AGENT_READ"]), ("B", ["VIEW", "PREVIEW", "DOWNLOAD"])],
        ], agent_allowed=True, discovered_offset=0)
        f2, (f2v1,) = self.seed_source_item(world, "f2", "alpha 资料二", "original body two", [
            [("A", ["VIEW", "PREVIEW"]), ("B", ["VIEW", "PREVIEW"])],
        ], discovered_offset=30)

        # 受来源限制的发布副本（位于集团 G，按用户授权开放）。
        with connect_database(app.database_url, autocommit=True) as connection:
            copy_item, = connection.execute(
                """INSERT INTO kb_item (space_id,parent_id,kind,title,name_key,state,access_mode,
                       policy_evidence_ref,agent_allowed,allow_manual_write,revision)
                   VALUES (%s,NULL,'DOCUMENT','alpha 发布副本','alpha 发布副本','PENDING','PUBLISHED',
                       'pub-proof',false,false,1) RETURNING id""",
                (world["group"],),
            ).fetchone()
            copy_version, = connection.execute(
                """INSERT INTO kb_version (item_id,version_no,body_text,derived_from_version_id,content_at,released_at)
                   VALUES (%s,1,'alpha published copy',%s,clock_timestamp(),clock_timestamp()) RETURNING id""",
                (copy_item, f1v1),
            ).fetchone()
            connection.execute(
                "UPDATE kb_item SET current_version_id=%s,state='ACTIVE' WHERE id=%s", (copy_version, copy_item),
            )
            for action in ("VIEW", "PREVIEW"):
                connection.execute(
                    """INSERT INTO kb_item_grant (item_id,user_id,action,version_id)
                       VALUES (%s,%s,%s,%s)""",
                    (copy_item, world["user_a"], action, copy_version),
                )

        # 撤权前：搜索第一页、版本、摘录、预览、下载 GET/HEAD/Range、发布副本均可用。
        first_page = client_a.post("/api/v1/search", {"q": "alpha", "limit": 1})
        self.assertEqual(first_page.status, 200, first_page.body)
        self.assertEqual(len(first_page.data["items"]), 1)
        self.assertEqual(first_page.data["items"][0]["itemId"], f1)
        self.assertIsNotNone(first_page.data["nextCursor"])
        self.assertEqual(client_a.get(f"/api/v1/items/{f1}/versions/{f1v1}").status, 200)
        excerpt_before = client_a.get(f"/api/v1/items/{f1}/versions/{f1v1}/excerpts/0")
        self.assertEqual(excerpt_before.status, 200, excerpt_before.body)
        self.assertIn("alpha snippet", excerpt_before.data["text"])
        self.assertEqual(client_a.get(f"/api/v1/items/{f1}/versions/{f1v1}/preview").status, 200)
        self.assertEqual(client_a.get(f"/api/v1/items/{f1}/versions/{f1v1}/download").status, 200)
        self.assertEqual(client_a.request("HEAD", f"/api/v1/items/{f1}/versions/{f1v1}/download").status, 200)
        ranged = client_a.request(
            "GET", f"/api/v1/items/{f1}/versions/{f1v1}/download", headers={"Range": "bytes=0-5"},
        )
        self.assertEqual(ranged.status, 206)
        self.assertEqual(client_a.get(f"/api/v1/items/{copy_item}/versions/{copy_version}").status, 200)
        self.assertEqual(client_a.get(f"/api/v1/items/{copy_item}/versions/{copy_version}/preview").status, 200)

        config = SimpleNamespace(client_secret="secret", mount_path="", issuer="http://kb.test")
        trace = uuid4().hex
        with connect_database(app.database_url) as connection, connection.transaction():
            access = ItemAccess(connection, None, world["user_a"], trace)
            tool_result = excerpt_tool(
                access, ExcerptInput(item_id=f1, version_id=f1v1, locator=Locator(ordinal=0)),
                SimpleNamespace(mount_path="", issuer="http://kb.test"),
            )
            self.assertIn("alpha snippet", tool_result["text"])
            search_result = search_tool(access, SearchInput(query="alpha"), config)
            self.assertTrue(any(item["itemId"] == f1 for item in search_result["items"]))

        # 撤销来源员工甲的绑定：local_source_links 直接删除相关授权。
        revoked = admin.idempotent(
            "PUT", f"/api/v1/admin/sources/{world['connection_id']}/user-links",
            {"externalUserKey": "A", "userId": world["user_a"], "provider": "DINGTALK",
             "providerTenantKey": "tenant-lifecycle", "state": "REVOKED"},
        )
        self.assertEqual(revoked.status, 200, revoked.body)
        self.assertEqual(revoked.data["state"], "REVOKED")

        # 旧游标下一页不再泄露被撤内容；旧版本链接、摘录、预览、原件、发布副本均拒绝。
        next_page = client_a.post(
            "/api/v1/search", {"q": "alpha", "limit": 1, "cursor": first_page.data["nextCursor"]},
        )
        self.assertEqual(next_page.status, 200, next_page.body)
        self.assertEqual(next_page.data["items"], [])
        self.assertEqual(client_a.get(f"/api/v1/items/{f1}/versions/{f1v1}").status, 404)
        self.assertEqual(client_a.get(f"/api/v1/items/{f1}/versions/{f1v1}/excerpts/0").status, 404)
        self.assertEqual(client_a.get(f"/api/v1/items/{f1}/versions/{f1v1}/preview").status, 404)
        self.assertEqual(client_a.get(f"/api/v1/items/{f1}/versions/{f1v1}/download").status, 404)
        self.assertEqual(client_a.request("HEAD", f"/api/v1/items/{f1}/versions/{f1v1}/download").status, 404)
        self.assertEqual(client_a.request(
            "GET", f"/api/v1/items/{f1}/versions/{f1v1}/download", headers={"Range": "bytes=0-5"},
        ).status, 404)
        self.assertEqual(client_a.get(f"/api/v1/items/{copy_item}/versions/{copy_version}").status, 404)
        self.assertEqual(client_a.get(f"/api/v1/items/{copy_item}/versions/{copy_version}/preview").status, 404)

        # MCP 工具调用同样在下次调用时重新判权。
        with connect_database(app.database_url) as connection, connection.transaction():
            access = ItemAccess(connection, None, world["user_a"], trace)
            with self.assertRaises(AuthError):
                excerpt_tool(
                    access, ExcerptInput(item_id=f1, version_id=f1v1, locator=Locator(ordinal=0)),
                    SimpleNamespace(mount_path="", issuer="http://kb.test"),
                )
            search_result = search_tool(access, SearchInput(query="alpha"), config)
            self.assertEqual(search_result["items"], [])

        # 允许对照：仍获授权的员工乙可继续读取资料一。
        self.assertEqual(client_b.get(f"/api/v1/items/{f1}/versions/{f1v1}").status, 200)
        self.assertEqual(client_b.get(f"/api/v1/items/{f1}/versions/{f1v1}/preview").status, 200)
        b_search = client_b.post("/api/v1/search", {"q": "alpha"})
        self.assertEqual(b_search.status, 200)
        self.assertTrue(any(item["itemId"] == f1 for item in b_search.data["items"]))
        self.assertFalse(any(item["itemId"] in {f1, f2} for item in next_page.data["items"]))
        _ = f2v1

    def test_disable_and_switch_account(self):
        config = WorkBuddyConfig(
            client_id="kb-test", client_secret="s" * 24,
            redirect_uri="http://127.0.0.1:9/callback", issuer="https://kb.test",
        )
        app = self.new_app(workbuddy=config)
        admin = app.admin_client()
        park = app.space_id("park-p")
        employee_a, me_a = app.create_user(
            admin, "staff_agent_a", "代理员工甲", modules=["browse", "search", "workbuddy"],
            roles={park: "VIEWER"},
        )
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        app.execute(
            """INSERT INTO auth_session (user_id,client_id,client_kind,identity_source,credential_digest,
                   scopes,audience,expires_at)
               VALUES (%s,%s,'MCP','LOCAL',%s,ARRAY['knowledge.read'],%s,clock_timestamp()+interval '1 hour')""",
            (me_a["userId"], config.client_id, digest, config.audience),
        )
        mcp_client = app.client()
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        before = mcp_client.request(
            "POST", "/mcp", rpc, headers={"Authorization": f"Bearer {token}"}, send_origin=False,
        )
        self.assertEqual(before.status, 200, before.body)
        self.assertEqual(len(before.body["result"]["tools"]), 4)
        self.assertEqual(employee_a.get("/api/v1/me").status, 200)

        # 停用甲：旧网页会话与 Agent 令牌都被拒绝。
        detail = admin.get(f"/api/v1/admin/users/{me_a['userId']}")
        disabled = admin.idempotent(
            "PATCH", f"/api/v1/admin/users/{me_a['userId']}", {"status": "DISABLED"},
            revision=detail.data["revision"],
        )
        self.assertEqual(disabled.status, 200, disabled.body)
        old_web = employee_a.get("/api/v1/me")
        self.assertEqual(old_web.status, 401)
        self.assertEqual(old_web.error["code"], "SESSION_EXPIRED")
        after_disable = mcp_client.request(
            "POST", "/mcp", rpc, headers={"Authorization": f"Bearer {token}"}, send_origin=False,
        )
        self.assertEqual(after_disable.status, 401, after_disable.body)
        self.assertEqual(after_disable.body["error"], "invalid_token")

        # 换号登录乙：同一浏览器客户端得到新身份，旧会话副本仍被拒绝。
        _employee_b, me_b = app.create_user(admin, "staff_agent_b", "代理员工乙", modules=["browse"])
        old_copy = employee_a.clone()
        relogin = employee_a.login("staff_agent_b", "EmployeeTest123!")
        self.assertEqual(relogin.status, 200, relogin.body)
        me_now = employee_a.get("/api/v1/me")
        self.assertEqual(me_now.status, 200)
        self.assertEqual(me_now.data["userId"], me_b["userId"])
        self.assertEqual(old_copy.get("/api/v1/me").status, 401)

    def policy_grants(self, user_ids):
        rows = []
        for user_id in user_ids:
            rows.append({"subjectType": "USER", "subjectId": user_id, "action": "VIEW"})
            rows.append({"subjectType": "USER", "subjectId": user_id, "action": "PREVIEW"})
        return rows

    def test_release_and_restore(self):
        app = self.new_app()
        admin = app.admin_client()
        park = app.space_id("park-p")
        group = app.space_id("group-g")
        app.set_space_roles(admin, app.admin_user_id, {park: "SPACE_ADMIN", group: "SPACE_ADMIN"})
        viewer, viewer_me = app.create_user(
            admin, "lifecycle_viewer", "查看员工", modules=["browse", "preview", "download"],
            roles={park: "VIEWER", group: "VIEWER"},
        )
        outsider, _ = app.create_user(
            admin, "lifecycle_outsider", "无权员工", modules=["browse", "preview"],
            roles={park: "VIEWER"},
        )
        admin_id = app.admin_user_id
        viewer_id = viewer_me["userId"]

        # R：手工文档先有正式版本，再设置为受控发布模式。
        first = self.upload_and_verify(app, admin, park, "R-doc.txt", b"R version one")
        document_id, version_one = first["itemId"], first["versionId"]
        policy = admin.idempotent(
            "PUT", f"/api/v1/items/{document_id}/policy",
            {"mode": "PUBLISHED", "authorizationRef": "pub-proof", "agentAllowed": False,
             "grants": self.policy_grants([admin_id, viewer_id])},
            revision=first["revision"], key=str(uuid4()),
        )
        self.assertEqual(policy.status, 200, policy.body)

        # 追加待发布版本：非获准员工不可见。
        draft = self.upload_and_verify(
            app, admin, park, "R-revision-2.txt", b"R version two",
            targetItemId=document_id, expectedVersionId=version_one,
        )
        version_two = draft["versionId"]
        self.assertEqual(draft["itemId"], document_id)
        draft_meta = app.query(
            "SELECT released_at FROM kb_version WHERE id=%s", (version_two,),
        )[0]
        self.assertIsNone(draft_meta[0])
        hidden = viewer.get(f"/api/v1/items/{document_id}/versions/{version_two}")
        self.assertEqual(hidden.status, 404)
        listed = viewer.get(f"/api/v1/items/{document_id}/versions")
        self.assertEqual(listed.status, 200)
        self.assertEqual([entry["id"] for entry in listed.data["items"]], [version_one])

        # 授权后发布待发布版本。
        release_body = {
            "authorizationRef": "release-proof",
            "grants": self.policy_grants([admin_id, viewer_id]),
        }
        released = admin.idempotent(
            "POST", f"/api/v1/items/{document_id}/versions/{version_two}/release", release_body,
            revision=draft["revision"], key=str(uuid4()),
        )
        self.assertEqual(released.status, 200, released.body)
        now_visible = viewer.get(f"/api/v1/items/{document_id}/versions/{version_two}")
        self.assertEqual(now_visible.status, 200, now_visible.body)
        self.assertEqual(viewer.get(f"/api/v1/items/{document_id}/versions/{version_two}/preview").status, 200)
        original_name, = app.query(
            "SELECT original_file_name FROM kb_version WHERE id=%s", (version_two,),
        )[0]
        self.assertEqual(original_name, "R-revision-2.txt")

        # 受控资料删除后恢复为待审核，不自动扩大可见范围。
        trashed = admin.idempotent(
            "POST", f"/api/v1/items/{document_id}/trash", {"reason": "生命周期用例"},
            revision=released.data["revision"], key=str(uuid4()),
        )
        self.assertEqual(trashed.status, 200, trashed.body)
        self.assertEqual(trashed.data["state"], "TRASHED")
        restored = admin.idempotent(
            "POST", f"/api/v1/items/{document_id}/restore", {"reason": "恢复验证"},
            revision=trashed.data["revision"], key=str(uuid4()),
        )
        self.assertEqual(restored.status, 200, restored.body)
        self.assertEqual(restored.data["state"], "PENDING")
        self.assertEqual(viewer.get(f"/api/v1/items/{document_id}/versions/{version_two}").status, 404)

        # 普通继承资料删除后恢复为已上架。
        normal = self.upload_and_verify(app, admin, park, "normal.txt", b"normal inherited")
        normal_trash = admin.idempotent(
            "POST", f"/api/v1/items/{normal['itemId']}/trash", {"reason": "删除普通资料"},
            revision=normal["revision"], key=str(uuid4()),
        )
        self.assertEqual(normal_trash.status, 200, normal_trash.body)
        normal_restore = admin.idempotent(
            "POST", f"/api/v1/items/{normal['itemId']}/restore", {"reason": "恢复普通资料"},
            revision=normal_trash.data["revision"], key=str(uuid4()),
        )
        self.assertEqual(normal_restore.status, 200, normal_restore.body)
        self.assertEqual(normal_restore.data["state"], "ACTIVE")

        # 个人文件发布到指定企业空间目录：副本保留原名与手工来源标注，按目标空间权限开放。
        personal = admin.post("/api/v1/me/personal-space")
        self.assertEqual(personal.status, 200, personal.body)
        personal_space = personal.data["id"]
        personal_result = self.upload_and_verify(
            app, admin, personal_space, "个人原件.txt", b"personal original bytes",
            normalizeName=False, declaredSourcePlatform="OTHER",
        )
        published = admin.idempotent(
            "POST", f"/api/v1/items/{personal_result['itemId']}/personal-publication",
            {"versionId": personal_result["versionId"], "targetSpaceId": group, "targetParentId": None},
            revision=personal_result["revision"], key=str(uuid4()),
        )
        self.assertEqual(published.status, 201, published.body)
        copy_item, copy_version = published.data["itemId"], published.data["versionId"]
        copy_row = app.query(
            """SELECT i.space_id, i.title, i.state, v.original_file_name, v.declared_source_platform,
                      v.released_at IS NOT NULL
               FROM kb_item i JOIN kb_version v ON v.item_id=i.id AND v.id=%s WHERE i.id=%s""",
            (copy_version, copy_item),
        )[0]
        self.assertEqual(str(copy_row[0]), group)
        self.assertEqual(copy_row[1], "个人原件.txt")
        self.assertEqual(copy_row[2], "ACTIVE")
        self.assertEqual(copy_row[3], "个人原件.txt")
        self.assertEqual(copy_row[4], "OTHER")
        self.assertTrue(copy_row[5])
        self.assertEqual(viewer.get(f"/api/v1/items/{copy_item}/versions/{copy_version}").status, 200)
        self.assertEqual(viewer.get(f"/api/v1/items/{copy_item}/versions/{copy_version}/preview").status, 200)
        self.assertEqual(outsider.get(f"/api/v1/items/{copy_item}/versions/{copy_version}").status, 404)


if __name__ == "__main__":
    unittest.main()
