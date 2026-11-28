import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import UUID, uuid4

from app.audit import append_audit
from app.web_auth import SESSION_COOKIE
from test_item_access import ItemAccessFixture


class CatalogIntegrationTests(ItemAccessFixture, unittest.TestCase):
    def setUp(self) -> None:
        self.blobs = []
        super().setUp()

    def clean_database(self) -> None:
        super().clean_database()
        self.db.execute("DELETE FROM public.kb_blob WHERE id = ANY(%s::uuid[])", (self.blobs,))

    def get(self, actor, path, **query):
        if query:
            path += "?" + urlencode(query)
        return self.request("GET", path, cookies={SESSION_COOKIE: actor[0]})

    def list_items(self, actor, space="A", **query):
        return self.get(actor, f"/api/v1/spaces/{self.spaces[space]}/items", **query)

    def create_folder(self, actor, title, *, space="A", parent=None, key=None, verify_csrf=True):
        result = self.request(
            "POST", f"/api/v1/spaces/{self.spaces[space]}/folders", cookies={SESSION_COOKIE: actor[0]},
            csrf=actor[1] if verify_csrf else None, headers={"Idempotency-Key": key or uuid4().hex},
            payload={"parentId": str(parent) if parent else None, "title": title},
        )
        if result[0] == 201:
            self.items.append(UUID(result[2]["data"]["id"]))
        return result

    def named(self, name, **fields):
        item = self.new_item(**fields)
        self.db.execute("UPDATE public.kb_item SET title = %s, name_key = %s WHERE id = %s", (name, name.casefold(), item))
        return item

    def test_authorizes_all_list_candidates_before_applying_page_size(self) -> None:
        nested = self.named("a-hidden", kind="FOLDER", mode="PUBLISHED")
        self.grant(nested, "VIEW", user="manager")
        first = self.named("b-visible", kind="FOLDER")
        middle = self.named("c-hidden", mode="PUBLISHED")
        self.version(middle)
        second = self.named("d-visible", kind="FOLDER")
        other = self.named("e-other park", kind="FOLDER", space="B")
        reader = self.login_as("reader")
        status, headers, body = self.list_items(reader, parentId="", limit=1)
        self.assertEqual(status, 200, body)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual([item["id"] for item in body["data"]["items"]], [str(first)])
        cursor = body["data"]["nextCursor"]
        self.assertTrue(cursor)
        status, _, body = self.list_items(reader, limit=1, cursor=cursor)
        self.assertEqual(status, 200, body)
        self.assertEqual([item["id"] for item in body["data"]["items"]], [str(second)])
        self.assertIsNone(body["data"]["nextCursor"])
        self.assertEqual(self.list_items(reader, parentId=str(nested))[0], 404)
        self.assertEqual(self.list_items(reader, parentId=str(other))[0], 404)
        self.assertEqual(self.list_items(reader, space="B")[0], 404)

    def test_space_list_does_not_implicitly_grant_system_admin_access(self) -> None:
        reader = self.login_as("reader")
        status, _, body = self.get(reader, "/api/v1/spaces")
        self.assertEqual(status, 200, body)
        self.assertEqual({item["id"]: item["role"] for item in body["data"]["items"]}, {
            str(self.spaces["A"]): "VIEWER", str(self.spaces["GROUP"]): "VIEWER",
        })
        admin = self.login_as(self.employee_id)
        self.assertEqual(self.get(admin, "/api/v1/spaces")[2]["data"]["items"], [])
        self.assertEqual(self.request("GET", "/api/v1/spaces")[0], 401)

    def test_cursor_is_scoped_and_rechecks_access_when_a_grant_is_revoked(self) -> None:
        first = self.named("a", kind="FOLDER")
        soon_hidden = self.named("b", kind="FOLDER", mode="PUBLISHED")
        self.grant(soon_hidden, "VIEW", user="reader")
        last = self.named("c", kind="FOLDER")
        reader = self.login_as("reader")
        status, _, body = self.list_items(reader, limit=1)
        self.assertEqual(status, 200, body)
        cursor = body["data"]["nextCursor"]
        self.assertTrue(cursor)
        changed = ("a" if cursor[0] != "a" else "b") + cursor[1:]
        self.assertEqual(self.list_items(reader, limit=1, cursor=changed)[0], 400)
        self.assertEqual(self.list_items(reader, limit=1, cursor=cursor, parentId=str(first))[0], 400)
        manager = self.login_as("manager")
        self.assertEqual(self.list_items(manager, limit=1, cursor=cursor)[0], 400)
        self.db.execute("DELETE FROM public.kb_item_grant WHERE item_id = %s", (soon_hidden,))
        status, _, body = self.list_items(reader, limit=1, cursor=cursor)
        self.assertEqual(status, 200, body)
        self.assertEqual([item["id"] for item in body["data"]["items"]], [str(last)])
        self.assertIsNone(body["data"]["nextCursor"])

    def test_item_and_history_use_only_authorized_releases_and_safe_metadata(self) -> None:
        item = self.named("设备手册", mode="PUBLISHED", agent=True)
        first = self.version(item)
        newest = self.version(item, 2)
        draft = self.version(item, 3, released=False)
        foreign = self.version(self.named("另一份文档"))
        self.db.execute("UPDATE public.kb_version SET body_text = '票务' WHERE id = %s", (first,))
        for version in (first, draft):
            for action in ("VIEW", "DOWNLOAD", "AGENT_READ"):
                self.grant(item, action, user="reader", version=version)
        reader = self.login_as("reader")
        path = f"/api/v1/items/{item}"
        status, _, response = self.get(reader, path)
        self.assertEqual(status, 200, response)
        self.assertEqual(response["data"]["defaultVersionId"], str(first))
        self.assertEqual(response["data"]["actions"], ["VIEW", "DOWNLOAD"])
        status, _, response = self.get(reader, f"{path}/versions")
        self.assertEqual(status, 200, response)
        self.assertEqual([version["id"] for version in response["data"]["items"]], [str(first)])
        version = response["data"]["items"][0]
        self.assertEqual((version["versionNo"], version["contentType"], version["sizeBytes"]), (1, "text/plain", 6))
        self.assertEqual(version["actions"], ["VIEW", "DOWNLOAD"])
        self.assertNotIn("票务", repr(response))
        self.assertNotIn("objectKey", version)
        self.assertEqual(self.get(reader, f"{path}/versions/{first}")[2]["data"], version)
        for unavailable in (newest, draft, foreign, uuid4()):
            self.assertEqual(self.get(reader, f"{path}/versions/{unavailable}")[0], 404)
        self.assertEqual(self.get(self.login_as("other"), path)[0], 404)
        self.db.execute("DELETE FROM public.kb_item_grant WHERE item_id = %s", (item,))
        self.assertEqual(self.get(reader, f"{path}/versions/{first}")[0], 404)

    def test_file_version_reports_blob_type_and_size_without_storage_keys(self) -> None:
        item = self.named("手册附件")
        version = self.version(item)
        blob = self.db.execute(
            """
            INSERT INTO public.kb_blob (bucket, object_key, sha256, size_bytes, content_type)
            VALUES ('fixture-private-bucket', %s, %s, 12345, 'application/pdf') RETURNING id
            """, (f"fixture-private-key/{uuid4().hex}", "a" * 64),
        ).fetchone()[0]
        self.blobs.append(blob)
        self.db.execute("UPDATE public.kb_version SET blob_id = %s WHERE id = %s", (blob, version))
        status, _, body = self.get(self.login_as("reader"), f"/api/v1/items/{item}/versions/{version}")
        self.assertEqual(status, 200, body)
        self.assertEqual((body["data"]["contentType"], body["data"]["sizeBytes"]), ("application/pdf", 12345))
        self.assertNotIn("fixture-private", repr(body))

    def test_directory_reports_a_stale_source_snapshot_instead_of_an_empty_page(self) -> None:
        connection, scope, source = self.source()
        item = self.named("来源受限资料", mode="SOURCE", source=source)
        self.version(item)
        link = self.pending_link(connection)
        self.grant(item, "VIEW", link=link)
        self.db.execute(
            """
            UPDATE public.source_user_link SET state = 'VERIFIED', user_id = %s, verification_ref = 'fixture-proof',
                verified_at = clock_timestamp() WHERE id = %s
            """, (self.users["reader"], link),
        )
        reader = self.login_as("reader")
        status, _, body = self.list_items(reader)
        self.assertEqual(status, 200, body)
        self.assertEqual([row["id"] for row in body["data"]["items"]], [str(item)])
        self.db.execute("UPDATE public.source_scope SET acl_max_age_seconds = 30 WHERE id = %s", (scope,))
        with self.assertLogs("app.web_auth", level="ERROR") as logs:
            status, _, body = self.list_items(reader)
        self.assertEqual((status, body["error"]["code"]), (503, "AUTHORIZATION_UNAVAILABLE"))
        self.assertIn(body["traceId"], logs.output[0])
        self.assertIn("SOURCE_ACL_STALE", logs.output[0])

    def test_folder_creation_normalizes_sibling_names_and_replays_created_response(self) -> None:
        manager = self.login_as("manager")
        self.db.execute("UPDATE public.kb_space_role SET role = 'EDITOR' WHERE space_id = %s AND user_id = %s",
                        (self.spaces["A"], self.users["manager"]))
        key = uuid4().hex
        status, _, created = self.create_folder(manager, "  Cafe\u0301  ", key=key)
        self.assertEqual(status, 201, created)
        folder_id = created["data"]["id"]
        self.assertEqual(created["data"]["revision"], 0)
        self.assertEqual(self.create_folder(manager, "Café", key=key)[2], created)
        status, _, conflict = self.create_folder(manager, "CAFÉ")
        self.assertEqual((status, conflict["error"]["code"]), (409, "FOLDER_NAME_CONFLICT"))
        self.assertEqual(self.create_folder(manager, "other title", key=key)[2]["error"]["code"], "IDEMPOTENCY_CONFLICT")
        self.assertEqual(self.create_folder(manager, "CAFÉ", parent=folder_id)[0], 201)
        self.assertEqual(self.get(manager, f"/api/v1/items/{folder_id}")[2]["data"]["title"], "Café")
        self.assertEqual(self.db.execute(
            "SELECT trace_id FROM public.audit_event WHERE resource_id = %s AND action = 'FOLDER_CREATE'", (folder_id,),
        ).fetchall(), [(created["traceId"],)])

    def test_folder_creation_rejects_non_writable_paths_and_missing_csrf(self) -> None:
        manager, reader = self.login_as("manager"), self.login_as("reader")
        readonly = self.named("read only", kind="FOLDER")
        item = self.named("a document")
        self.version(item)
        foreign = self.named("foreign parent", kind="FOLDER", space="B")
        self.assertEqual(self.create_folder(manager, "new", parent=readonly)[0], 403)
        self.assertEqual(self.create_folder(manager, "new", parent=item)[0], 404)
        self.assertEqual(self.create_folder(manager, "new", parent=foreign)[0], 404)
        self.assertEqual(self.create_folder(reader, "new")[0], 403)
        self.assertEqual(self.create_folder(manager, "new", verify_csrf=False)[0], 403)
        self.assertEqual(self.create_folder(manager, "  \n  ")[0], 400)

    def test_concurrent_sibling_creation_enforces_database_uniqueness(self) -> None:
        manager = self.login_as("manager")
        with ThreadPoolExecutor(max_workers=2) as workers:
            futures = [workers.submit(self.create_folder, manager, title) for title in ("Folder", " folder ")]
            results = [request.result(timeout=6) for request in futures]
        self.assertEqual(sorted(result[0] for result in results), [201, 409])
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM public.kb_item WHERE space_id = %s AND name_key = 'folder'", (self.spaces["A"],),
        ).fetchone()[0], 1)

    def test_audit_failure_rolls_back_folder_and_idempotency_slot(self) -> None:
        manager = self.login_as("manager")
        key = uuid4().hex

        def invalid_audit(connection, **details):
            append_audit(connection, **{**details, "action": ""})

        with patch("app.catalog.append_audit", side_effect=invalid_audit), self.assertLogs(
            "app.web_auth", level="ERROR",
        ) as logs:
            status, _, body = self.create_folder(manager, "folder", key=key)
        self.assertEqual(status, 503, body)
        self.assertIn(body["traceId"], logs.output[0])
        self.assertIn("sqlstate=23514", logs.output[0])
        self.assertEqual(self.list_items(manager)[2]["data"]["items"], [])
        self.assertEqual(self.create_folder(manager, "folder", key=key)[0], 201)
