import hashlib
import json
import os
import subprocess
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
from fastapi import Request, Response

from app.search_index import update_title_terms
from app.upload_worker import verify_upload
from app.uploads import PART_SIZE, UPLOAD_VERIFY
from app.web_auth import csrf_token
from app.worker import OutboxWorker
from test_local_auth import PASSWORD, USERS
from test_local_workbuddy import LocalWorkBuddyFixture


class LocalWorkBuddyActionsFixture(LocalWorkBuddyFixture):
    def change(self, cookie, path, body, *, revision=None):
        headers = {"X-CSRF-Token": csrf_token(cookie), "Idempotency-Key": uuid4().hex}
        if revision is not None:
            headers["If-Match"] = str(revision)
        return self.request("POST", path, cookie=cookie, headers=headers, body=body)

    def upload_spec(self, body, *, size=None):
        return {"spaceId": self.spaces["A"], "fileName": "new.txt", "sizeBytes": size if size is not None else len(body),
                "contentType": "text/plain", "sha256": hashlib.sha256(body).hexdigest()}

    def worker(self, connection):
        return OutboxWorker(connection, {UPLOAD_VERIFY: lambda conn, task: verify_upload(conn, task, self.storage)})

    def action_path(self, cookie, **arguments):
        token = self.authorize_actor(cookie)["access_token"]
        return self.tool(token, "open_knowledge_page", **arguments)["path"]

    @contextmanager
    def signed_upload_worker(self, expected_uploads):
        signatures = {}

        def sign(key, length, seconds, **options):
            token = uuid4().hex
            signatures[token] = (key, length)
            return {"url": f"{self.origin}/_fixture/signed/{token}", "method": "PUT", "headers": {}, "bytes": length}

        @self.app.put("/_fixture/signed/{token}")
        async def put_signed(token: str, request: Request):
            key, length = signatures.pop(token)
            body = await request.body()
            if len(body) != length:
                return Response(status_code=400)
            self.storage.objects[key] = body
            return Response(status_code=200)

        stop = Event()

        def consume():
            completed = 0
            with psycopg.connect(self.dsn, autocommit=True) as connection:
                worker = self.worker(connection)
                while not stop.is_set():
                    if worker.run_once():
                        completed += 1
                    else:
                        stop.wait(0.05)
            return completed

        with patch.object(self.storage, "sign_put", side_effect=sign), ThreadPoolExecutor(max_workers=1) as executor:
            worker = executor.submit(consume)
            try:
                yield
            finally:
                stop.set()
            self.assertEqual(worker.result(timeout=5), expected_uploads)

    def run_browser(self, fixture):
        command = subprocess.run(
            ["node", str(Path(__file__).with_name("local_auth_browser.mjs"))],
            text=True, encoding="utf-8", input=json.dumps({"origin": self.origin, "password": PASSWORD, **fixture}),
            capture_output=True, timeout=90,
        )
        self.assertEqual(command.returncode, 0, command.stderr)
        return command.stdout


class WorkBuddyActionsTests(LocalWorkBuddyActionsFixture):
    @unittest.skipUnless(os.environ.get("KB_BROWSER_BINARY"), "set KB_BROWSER_BINARY for the Chromium fixture")
    def test_personal_files_upload_preview_and_access_boundaries(self):
        owner, cookie = self.employee("personal-owner")
        _, outsider = self.employee("personal-outsider")
        body = "personal document storage fixture"
        with self.signed_upload_worker(expected_uploads=1):
            self.run_browser({"personalFiles": {"body": body}})
        space = self.me(cookie)["personalSpace"]["id"]
        item, version, fingerprint = self.db.execute(
            """SELECT i.id,v.id,b.sha256 FROM public.kb_item i JOIN public.kb_version v ON v.id=i.current_version_id
               JOIN public.kb_blob b ON b.id=v.blob_id WHERE i.space_id=%s AND v.created_by=%s""",
            (space, owner["userId"]),
        ).fetchone()
        self.assertEqual(fingerprint, hashlib.sha256(body.encode()).hexdigest())
        update_title_terms(self.db, item, "personal-check.txt")
        directory = f"/api/v1/spaces/{space}/items"
        base = f"/api/v1/items/{item}/versions/{version}"
        self.assertEqual(self.request("GET", base + "/download", cookie=cookie)[2], body.encode())
        for unapproved in (outsider, self.admin):
            for path in (directory, base, base + "/preview", base + "/download"):
                self.assertEqual(self.request("GET", path, cookie=unapproved)[0], 404)
            self.assertEqual(self.request("GET", base + "/download", cookie=unapproved, headers={"Range": "bytes=0-3"})[0], 404)
            self.assertEqual(self.change(unapproved, f"/api/v1/spaces/{space}/folders", {"title": "Other folder"})[0], 404)
        for reader, scope, expected in ((cookie, [space], [str(item)]), (cookie, [], []), (outsider, [space], [])):
            status, _, result = self.change(reader, "/api/v1/search", {"q": "personal", "spaceIds": scope})
            self.assertEqual(status, 200, result)
            self.assertEqual([hit["itemId"] for hit in result["data"]["items"]], expected)
        token = self.authorize_actor(cookie)["access_token"]
        self.assertEqual(self.tool(token, "list_knowledge_spaces")["items"], [])
        self.assertEqual(self.tool(token, "search_knowledge", query="personal", space_ids=[space])["items"], [])
        self.tool(token, "open_knowledge_page", space_id=space, denied="RESOURCE_NOT_FOUND")
        self.tool(token, "get_knowledge_excerpt", item_id=str(item), version_id=str(version), denied="ACTION_FORBIDDEN")
        self.assertEqual(self.replace(owner, {"A": "SPACE_ADMIN"})[0], 200)
        publication = self.change(cookie, f"/api/v1/items/{item}/publications", {
            "versionId": str(version), "targetSpaceId": self.spaces["A"], "authorizationRef": "fixture",
            "grants": [{"subjectType": "USER", "subjectId": owner["userId"], "action": "VIEW"}],
        })
        self.assertEqual(publication[0], 403, publication[2])
        self.assertIn("个人资料空间", publication[2]["error"]["message"])
        source = self.change(self.admin, "/api/v1/admin/sources", {
            "provider": "DINGTALK", "providerTenantKey": "personal-fixture", "credentialRef": "env:KB_FIXTURE",
        })
        self.assertEqual(source[0], 201, source[2])
        connection = source[2]["data"]["id"]
        scope = self.change(self.admin, f"/api/v1/admin/sources/{connection}/scopes", {
            "spaceId": space, "selector": {"kind": "DOCUMENT_FOLDER", "ids": ["fixture"]},
            "historicalWindow": {"from": "2026-01-01T00:00:00Z", "to": "2026-01-02T00:00:00Z"},
            "authorizationRef": "fixture", "aclMaxAgeSeconds": 3600,
        })
        self.assertEqual(scope[0], 404, scope[2])

    def test_agent_roles_and_old_manage_or_multipart_urls_recheck_access(self):
        manager, manager_cookie = self.role("manager", {"A": "SPACE_ADMIN"})
        editor, editor_cookie = self.role("editor", {"A": "EDITOR"})
        _, viewer = self.role("viewer", {"A": "VIEWER"})
        _, other = self.role("other", {"B": "SPACE_ADMIN"})
        item, _, path, _ = self.file("A", "仅授权景区资料", "fixture")
        space_a = self.spaces["A"]
        admin_items = f"/api/v1/admin/spaces/{space_a}/items"
        audit = f"/api/v1/admin/spaces/{space_a}/audit"
        manager_token = self.authorize_actor(manager_cookie)["access_token"]
        editor_token = self.authorize_actor(editor_cookie)["access_token"]
        self.tool(editor_token, "open_knowledge_page", denied="ACTION_FORBIDDEN", space_id=space_a, action="manage")
        self.tool(manager_token, "open_knowledge_page", space_id=space_a, action="manage")
        for cookie, status in ((viewer, 403), (editor_cookie, 403), (other, 404), (self.admin, 404)):
            self.assert_denied(cookie, admin_items, status)
            self.assert_denied(cookie, audit, status)
            self.assertEqual(self.change(cookie, f"/api/v1/items/{item}/trash", {"reason": "Fixture"}, revision=0)[0], status)
        self.assertEqual(self.request("GET", admin_items, cookie=manager_cookie)[0], 200)

        self.tool(editor_token, "open_knowledge_page", space_id=space_a, action="upload")
        status, _, initiated = self.change(editor_cookie, "/api/v1/uploads", self.upload_spec(b"unused", size=PART_SIZE + 1))
        self.assertEqual(status, 201, initiated)
        session = f"/api/v1/uploads/{initiated['data']['uploadId']}"
        self.assertEqual(self.change(editor_cookie, session + "/parts", {"partNumbers": [1]})[0], 200)
        self.assert_denied(viewer, session, 404)
        self.assertEqual(self.change(viewer, "/api/v1/uploads", self.upload_spec(b"forbidden"))[0], 403)

        self.assertEqual(self.replace(editor, {"A": "VIEWER"})[0], 200)
        self.tool(editor_token, "open_knowledge_page", denied="ACTION_FORBIDDEN", space_id=space_a, action="upload")
        self.assert_denied(editor_cookie, session, 403)
        with patch.object(self.storage, "sign_put", wraps=self.storage.sign_put) as signing:
            self.assertEqual(self.change(editor_cookie, session + "/parts", {"partNumbers": [1]})[0], 403)
            self.assertEqual(self.change(editor_cookie, session + "/complete", {"parts": []})[0], 403)
            signing.assert_not_called()
        self.assertEqual(self.replace(manager, {"A": "EDITOR"})[0], 200)
        self.tool(manager_token, "open_knowledge_page", denied="ACTION_FORBIDDEN", space_id=space_a, action="manage")
        self.assert_denied(manager_cookie, admin_items, 403)
        self.assert_denied(manager_cookie, audit, 403)
        self.assertEqual(self.change(manager_cookie, f"/api/v1/items/{item}/trash", {"reason": "Stale page"}, revision=0)[0], 403)
        self.assertEqual(self.request("GET", path + "/download", cookie=manager_cookie)[0], 200)

    def test_upload_worker_rechecks_role_between_copy_and_database_commit(self):
        editor, cookie = self.role("uploader", {"A": "EDITOR"})
        body = b"queued upload bytes"
        status, _, created = self.change(cookie, "/api/v1/uploads", self.upload_spec(body))
        self.assertEqual(status, 201, created)
        upload = UUID(created["data"]["uploadId"])
        staging = f"staging/uploads/{upload}"
        self.storage.objects[staging] = body
        self.assertEqual(self.change(cookie, f"/api/v1/uploads/{upload}/complete", {})[0], 202)
        write_final = self.storage.put

        def copy_then_revoke(*args):
            write_final(*args)
            self.assertEqual(self.replace(editor, {"A": "VIEWER"})[0], 200)

        with patch.object(self.storage, "put", side_effect=copy_then_revoke):
            self.assertTrue(self.worker(self.db).run_once())
        self.assertEqual(self.db.execute("SELECT state,error_code,result_version_id FROM public.upload_session WHERE id=%s",
                                         (upload,)).fetchone(), ("FAILED", "CATALOG_ROOT_WRITE_FORBIDDEN", None))
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.kb_version").fetchone(), (0,))
        action, result, reason, actor = self.db.execute(
            "SELECT action,result,reason_code,actor_user_id FROM public.audit_event WHERE action='UPLOAD_VERIFY' AND resource_id=%s",
            (upload,),
        ).fetchone()
        self.assertEqual((action, result, reason, actor), ("UPLOAD_VERIFY", "FAILED", "CATALOG_ROOT_WRITE_FORBIDDEN", UUID(editor["userId"])))

    def test_queued_legacy_upload_cannot_use_old_roles_after_identity_cutover(self):
        _, cookie = self.role("legacy-queue-owner", {"A": "EDITOR"})
        status, _, created = self.change(cookie, "/api/v1/uploads", self.upload_spec(b"old accepted upload"))
        self.assertEqual(status, 201, created)
        upload = created["data"]["uploadId"]
        self.assertEqual(self.change(cookie, f"/api/v1/uploads/{upload}/complete", {})[0], 202)
        self.db.execute("UPDATE public.outbox_event SET payload=jsonb_build_object('corpId','legacy') WHERE aggregate_id=%s", (upload,))
        with patch.object(self.storage, "open", wraps=self.storage.open) as open_storage:
            self.assertTrue(self.worker(self.db).run_once())
            open_storage.assert_not_called()
        self.assertEqual(self.db.execute("SELECT state,error_code,result_version_id FROM public.upload_session WHERE id=%s",
                                         (upload,)).fetchone(), ("FAILED", "UPLOAD_LEGACY_IDENTITY_REVOKED", None))

    @unittest.skipUnless(os.environ.get("KB_BROWSER_BINARY"), "set KB_BROWSER_BINARY for the Chromium fixture")
    def test_browser_mcp_upload_append_trash_restore_and_revoked_old_links(self):
        manager, cookie = self.role("workspace-manager", {"A": "SPACE_ADMIN"})
        space = self.spaces["A"]
        folder_result = self.change(cookie, f"/api/v1/spaces/{space}/folders", {"title": "试点上传目录"})
        self.assertEqual(folder_result[0], 201, folder_result[2])
        folder = UUID(folder_result[2]["data"]["id"])
        item, version, _, _ = self.agent_file("A", "可追加资料", "initial version")
        self.db.execute("UPDATE public.kb_item SET allow_manual_write=true WHERE id=%s", (item,))
        actions = {
            "upload": self.action_path(cookie, space_id=space, parent_id=str(folder), action="upload"),
            "append": self.action_path(cookie, item_id=str(item), version_id=str(version), action="upload"),
            "manage": self.action_path(cookie, space_id=space, action="manage"),
        }
        initial, newer = "workbuddy browser upload", "workbuddy browser second version"
        fixture = {"actions": {
            **actions, "bytes": [initial, newer], "adminCookie": self.admin, "adminCsrf": self.admin_csrf,
            "revoke": {"path": f"{USERS}/{manager['userId']}/space-roles",
                       "body": {"roles": [{"spaceId": space, "role": "VIEWER"}], "reason": "Fixture downgrade"},
                       "revision": manager["revision"]},
        }}
        with self.signed_upload_worker(expected_uploads=2):
            self.run_browser(fixture)
        records = self.db.execute(
            """SELECT i.title,i.parent_id,i.state,v.version_no,b.sha256,v.created_by
               FROM public.kb_item i JOIN public.kb_version v ON v.item_id=i.id
               JOIN public.kb_blob b ON b.id=v.blob_id WHERE v.created_by=%s ORDER BY v.version_no""",
            (manager["userId"],),
        ).fetchall()
        self.assertEqual(records, [
            ("workbuddy.txt", folder, "ACTIVE", 1, hashlib.sha256(initial.encode()).hexdigest(), UUID(manager["userId"])),
            ("可追加资料", None, "ACTIVE", 2, hashlib.sha256(newer.encode()).hexdigest(), UUID(manager["userId"])),
        ])
        self.assertCountEqual(self.db.execute(
            "SELECT action FROM public.audit_event WHERE actor_user_id=%s AND action IN ('ITEM_TRASH','ITEM_RESTORE')",
            (manager["userId"],),
        ).fetchall(), [("ITEM_TRASH",), ("ITEM_RESTORE",)])
