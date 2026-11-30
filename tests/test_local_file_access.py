import hashlib
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from app.file_gateway import PREVIEW_CONVERT
from app.preview_worker import produce_preview
from app.search_index import update_title_terms
from app.search_terms import terms
from app.worker import OutboxWorker
from test_local_auth import USERS
from test_local_spaces import LocalSpaceFixture
from test_uploads import MemoryStore


class LocalFileAccessFixture(LocalSpaceFixture):
    def setUp(self) -> None:
        self.storage = MemoryStore()
        with patch("app.main.OSSStorage.from_env", return_value=self.storage):
            super().setUp()

    def file(self, space, title, body, *, item=None, number=1, data=None, mime="text/plain"):
        if item is None:
            item, = self.db.execute(
                "INSERT INTO public.kb_item(space_id,kind,title,name_key) VALUES (%s,'DOCUMENT',%s,%s) RETURNING id",
                (self.spaces[space], title, title),
            ).fetchone()
        key = f"final/fixture/{uuid4()}"
        content = body.encode() if data is None else data
        blob, = self.db.execute(
            """INSERT INTO public.kb_blob(bucket,object_key,sha256,size_bytes,content_type)
               VALUES (%s,%s,%s,%s,%s) RETURNING id""",
            (self.storage.bucket, key, hashlib.sha256(content).hexdigest(), len(content), mime),
        ).fetchone()
        self.storage.objects[key] = content
        version, = self.db.execute(
            """INSERT INTO public.kb_version(item_id,version_no,blob_id,released_at)
               VALUES (%s,%s,%s,now()) RETURNING id""", (item, number, blob),
        ).fetchone()
        self.db.execute("UPDATE public.kb_item SET current_version_id=%s,state='ACTIVE' WHERE id=%s", (version, item))
        update_title_terms(self.db, item, title)
        self.db.execute(
            """INSERT INTO public.kb_search_chunk(version_id,ordinal,text,terms)
               VALUES (%s,0,%s,to_tsvector('simple',%s))""", (version, body, " ".join(terms(body))),
        )
        return item, version, f"/api/v1/items/{item}/versions/{version}", content

    def source(self, item):
        connection, = self.db.execute(
            """INSERT INTO public.source_connection(provider,provider_tenant_key,credential_ref)
               VALUES ('FEISHU',%s,'local-fixture') RETURNING id""", (uuid4().hex,),
        ).fetchone()
        scope, external = self.db.execute(
            """WITH scope AS (
                   INSERT INTO public.source_scope(connection_id,space_id,selector,history_from,authorization_ref)
                   VALUES (%s,%s,'{"kind":"DOCUMENT_FOLDER","ids":["folder"]}',now(),'fixture') RETURNING id
               )
               INSERT INTO public.source_object(connection_id,scope_id,kind,external_key)
               SELECT %s,id,'DOCUMENT','sample' FROM scope RETURNING scope_id,id""",
            (connection, self.spaces["A"], connection),
        ).fetchone()
        self.db.execute(
            """UPDATE public.kb_item SET access_mode='SOURCE',source_object_id=%s,policy_checked_at=now(),
               policy_valid_until=now()+interval '1 hour' WHERE id=%s""", (external, item),
        )
        return connection, scope

    def bind(self, connection, employee, state="VERIFIED"):
        tenant, = self.db.execute("SELECT provider_tenant_key FROM public.source_connection WHERE id=%s", (connection,)).fetchone()
        body = {"provider": "FEISHU", "providerTenantKey": tenant, "externalUserKey": "employee",
                "userId": employee["userId"], "state": state}
        if state == "VERIFIED":
            body["verificationRef"] = "fixture-proof"
        status, _, result = self.write("PUT", f"/api/v1/admin/sources/{connection}/user-links", body)
        self.assertEqual(status, 200, result)
        return result["data"]["id"]

    def grant(self, item, version, link, *actions):
        self.db.execute(
            """INSERT INTO public.kb_item_grant(item_id,version_id,source_user_link_id,action)
               SELECT %s,%s,%s,action FROM unnest(%s::text[]) AS action""", (item, version, link, list(actions)),
        )

    def search(self, cookie, query, **filters):
        status, _, result = self.request("POST", "/api/v1/search", body={"q": query, **filters}, cookie=cookie)
        self.assertEqual(status, 200, result)
        return result["data"]

    def ready(self, cookie, path):
        status, _, response = self.request("GET", path + "/preview", cookie=cookie)
        self.assertEqual(status, 200, response)
        self.assertEqual(response["data"]["state"], "READY")
        return response["data"]["path"]

    def assert_denied(self, cookie, path, expected, *, headers=None, method="GET"):
        status, response_headers, payload = self.request(method, path, cookie=cookie, headers=headers)
        self.assertEqual(status, expected, payload)
        self.assertTrue(response_headers["X-Trace-Id"])
        self.assertEqual(response_headers["Cache-Control"], "no-store")
        for header in ("Content-Range", "Content-Disposition", "ETag"):
            self.assertIsNone(response_headers.get(header))
        if method == "HEAD":
            self.assertEqual(payload, b"")
        else:
            self.assertEqual(payload["traceId"], response_headers["X-Trace-Id"])


class LocalFileAccessTests(LocalFileAccessFixture):
    def test_transfer_rechecks_search_cursor_and_range_with_same_session(self):
        employee, cookie = self.employee("transfer")
        status, _, result = self.replace(employee, {"A": "VIEWER", "GROUP": "VIEWER"})
        self.assertEqual(status, 200, result)
        employee = result["data"]
        _, _, path, content = self.file("A", "运营安排甲", "景区甲专用 operational alpha")
        self.file("A", "运营安排乙", "景区甲补充")
        _, new_version, new_path, new_content = self.file("B", "运营安排丙", "景区乙资料")
        _, group_version, _, _ = self.file("GROUP", "运营安排丁", "集团共享")
        filters = {"spaceIds": [self.spaces["A"]], "limit": 1}
        cursor = self.search(cookie, "运营安排", **filters)["nextCursor"]
        self.assertTrue(cursor)
        self.assertEqual(len(self.search(cookie, "运营安排", cursor=cursor, **filters)["items"]), 1)
        self.assertEqual(self.search(self.admin, "运营安排")["items"], [])
        self.assert_denied(self.admin, path + "/download", 404)
        self.assert_denied(cookie, new_path + "/download", 404)
        asset = self.ready(cookie, path)
        status, headers, downloaded = self.request("GET", path + "/download", cookie=cookie)
        self.assertEqual((status, downloaded), (200, content))
        ranges = {"Range": "bytes=0-5", "If-Range": headers["ETag"]}
        self.assertEqual(self.request("GET", asset, cookie=cookie, headers=ranges)[::2], (206, content[:6]))

        self.assertEqual(self.replace(employee, {"B": "VIEWER", "GROUP": "VIEWER"})[0], 200)
        self.assertEqual(self.search(cookie, "运营安排", cursor=cursor, **filters)["items"], [])
        self.assertCountEqual([row["versionId"] for row in self.search(cookie, "运营安排")["items"]],
                              [str(new_version), str(group_version)])
        with patch.object(self.storage, "open", wraps=self.storage.open) as read:
            self.assert_denied(cookie, path + "/download", 404, headers=ranges)
            self.assert_denied(cookie, path + "/download", 404, headers={"Range": "bytes=999999-"})
            self.assert_denied(cookie, path + "/download", 404, headers=ranges, method="HEAD")
            self.assert_denied(cookie, path + "/preview", 404)
            self.assert_denied(cookie, asset, 404, headers=ranges)
            self.assert_denied(cookie, path + "/excerpts/0", 404)
            read.assert_not_called()
        self.assertEqual(self.request("GET", new_path + "/download", cookie=cookie)[::2], (200, new_content))

    def test_source_binding_version_actions_and_revoke_recheck_every_endpoint(self):
        employee, cookie = self.employee("sourced")
        status, _, result = self.replace(employee, {"A": "VIEWER"})
        self.assertEqual(status, 200, result)
        employee = result["data"]
        item, old, old_path, content = self.file("A", "归档手册", "独有旧版 archived old")
        _, new, new_path, _ = self.file("A", "归档手册", "独有新版 archived new", item=item, number=2)
        connection, _ = self.source(item)
        link = self.bind(connection, employee)
        # A verified binding alone cannot disclose a document or open its storage object.
        self.assertEqual(self.search(cookie, "归档手册")["items"], [])
        self.assert_denied(cookie, old_path + "/download", 404)
        self.grant(item, old, link, "VIEW", "DOWNLOAD", "PREVIEW")
        self.assertEqual(self.search(cookie, "归档手册")["items"][0]["versionId"], str(old))
        self.assert_denied(cookie, new_path + "/download", 404)
        self.grant(item, new, link, "VIEW")
        match, = self.search(cookie, "归档手册")["items"]
        self.assertEqual((match["versionId"], match["snippet"]), (str(new), None))
        self.assertEqual(self.search(cookie, "独有新版")["items"], [])
        self.assert_denied(cookie, new_path + "/download", 403)
        self.assert_denied(cookie, new_path + "/preview", 403)
        self.assert_denied(cookie, new_path + "/excerpts/0", 403)
        asset = self.ready(cookie, old_path)
        status, headers, downloaded = self.request("GET", old_path + "/download", cookie=cookie)
        self.assertEqual((status, downloaded), (200, content))
        ranges = {"Range": "bytes=0-3", "If-Range": headers["ETag"]}
        status, preview_headers, preview_bytes = self.request("GET", asset, cookie=cookie, headers=ranges)
        self.assertEqual((status, preview_bytes), (206, content[:4]))
        self.assertEqual(preview_headers["Content-Range"], f"bytes 0-3/{len(content)}")
        self.assertEqual(self.request("GET", old_path + "/excerpts/0", cookie=cookie)[2]["data"]["text"], content.decode())

        status, _, result = self.replace(employee, {"B": "VIEWER"})
        self.assertEqual(status, 200, result)
        self.assert_denied(cookie, asset, 404, headers=ranges)
        self.assertEqual(self.search(cookie, "归档手册")["items"], [])
        self.assertEqual(self.replace(result["data"], {"A": "VIEWER"})[0], 200)
        self.assertEqual(self.request("GET", asset, cookie=cookie, headers=ranges)[0], 206)

        self.bind(connection, employee, "REVOKED")
        self.assertEqual(self.visible(cookie), {"A": "VIEWER"})
        self.assertEqual(self.search(cookie, "归档手册")["items"], [])
        with patch.object(self.storage, "open", wraps=self.storage.open) as read:
            with self.assertLogs("app.web_auth", level="WARNING") as logs:
                self.assert_denied(cookie, old_path + "/download", 404, headers=ranges)
            self.assertIn("ITEM_VIEW_FORBIDDEN", logs.output[0])
            self.assert_denied(cookie, old_path + "/preview", 404)
            self.assert_denied(cookie, old_path + "/excerpts/0", 404)
            self.assert_denied(cookie, asset, 404, headers=ranges)
            read.assert_not_called()
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.kb_search_chunk WHERE version_id IN (%s,%s)", (old, new)).fetchone(), (2,))
        self.bind(connection, employee)
        self.assert_denied(cookie, asset, 404, headers=ranges)

    def test_source_expiry_scope_revocation_and_account_stop(self):
        employee, cookie = self.employee("expiry")
        self.assertEqual(self.replace(employee, {"A": "EDITOR"})[0], 200)
        item, version, path, _ = self.file("A", "活动素材", "来源归档")
        connection, scope = self.source(item)
        self.grant(item, version, self.bind(connection, employee), "VIEW", "PREVIEW", "DOWNLOAD")
        asset = self.ready(cookie, path)
        self.assertEqual(len(self.search(cookie, "活动素材")["items"]), 1)
        ranges = {"Range": "bytes=0-3"}

        self.db.execute("UPDATE public.kb_item SET policy_checked_at=now()-interval '2 hours',policy_valid_until=now()-interval '1 hour' WHERE id=%s",
                        (item,))
        self.assertEqual(self.search(cookie, "活动素材")["items"], [])
        self.assert_denied(cookie, path + "/download", 503, headers=ranges)
        self.assert_denied(cookie, asset, 503, headers=ranges)
        self.db.execute("UPDATE public.kb_item SET policy_checked_at=now(),policy_valid_until=now()+interval '1 hour' WHERE id=%s", (item,))
        self.assertEqual(self.request("GET", asset, cookie=cookie, headers=ranges)[0], 206)

        self.db.execute("UPDATE public.source_scope SET state='REVOKED' WHERE id=%s", (scope,))
        self.assertEqual(self.search(cookie, "活动素材")["items"], [])
        self.assert_denied(cookie, path + "/download", 404, headers=ranges)
        self.assert_denied(cookie, asset, 404, headers=ranges)
        user_path = f"{USERS}/{employee['userId']}"
        detail = self.request("GET", user_path, cookie=self.admin)[2]["data"]
        self.assertEqual(self.write("PATCH", user_path, {"status": "DISABLED", "reason": "Fixture offboarding"},
                                    revision=detail["revision"])[0], 200)
        self.assert_denied(cookie, path + "/download", 401, headers=ranges)
        self.assert_denied(cookie, asset, 401, headers=ranges)
        self.assertEqual(self.request("POST", "/api/v1/search", cookie=cookie, body={"q": "活动素材"})[0], 401)

    def test_converted_preview_asset_rechecks_role_after_task_completion(self):
        employee, cookie = self.employee("preview")
        status, _, result = self.replace(employee, {"A": "VIEWER"})
        self.assertEqual(status, 200, result)
        employee = result["data"]
        document = BytesIO()
        with ZipFile(document, "w") as archive:
            archive.writestr("[Content_Types].xml", "fixture")
            archive.writestr("word/document.xml", "fixture")
        _, _, path, _ = self.file(
            "A", "景区文件.docx", "景区文件", data=document.getvalue(),
            mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        self.assert_denied(self.admin, path + "/preview", 404)
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.kb_preview").fetchone(), (0,))
        status, _, response = self.request("GET", path + "/preview", cookie=cookie)
        self.assertEqual((status, response["data"]["state"]), (202, "PENDING"))
        pdf = b"%PDF-fixture"
        worker = OutboxWorker(self.db, {PREVIEW_CONVERT: lambda connection, task: produce_preview(
            connection, task, self.storage, lambda source, output, work, mime: output.write_bytes(pdf),
        )})
        self.assertTrue(worker.run_once())
        asset = self.ready(cookie, path)
        ranges = {"Range": "bytes=0-3"}
        self.assertEqual(self.request("GET", asset, cookie=cookie, headers=ranges)[::2], (206, pdf[:4]))
        self.assertEqual(self.replace(employee, {})[0], 200)
        self.assert_denied(cookie, asset, 404, method="HEAD", headers=ranges)
        self.assert_denied(cookie, asset, 404, headers=ranges)
