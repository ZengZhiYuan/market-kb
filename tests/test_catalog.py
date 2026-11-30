import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import UUID, uuid4

from app.audit import append_audit
from app.catalog_mutations import update_item
from app.search_index import update_title_terms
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
            path += "?" + urlencode(query, doseq=True)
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

    def writable(self, name, **fields):
        item = self.named(name, **fields)
        self.db.execute("UPDATE public.kb_item SET allow_manual_write=true WHERE id=%s", (item,))
        if fields.get("kind") != "FOLDER":
            self.version(item)
        return item

    def organize(self, actor, item, body, *, revision=0, key=None):
        headers = {"If-Match": f'"{revision}"', "Idempotency-Key": key or uuid4().hex}
        return self.request("PATCH", f"/api/v1/items/{item}", cookies={SESSION_COOKIE: actor[0]},
                            csrf=actor[1], headers=headers, payload=body)

    def batch_move(self, actor, items, parent, *, key=None):
        payload = {"parentId": str(parent) if parent else None,
                   "items": [{"itemId": str(item), "revision": revision} for item, revision in items]}
        return self.request("POST", f"/api/v1/spaces/{self.spaces['A']}/items/batch-move",
                            cookies={SESSION_COOKIE: actor[0]}, csrf=actor[1],
                            headers={"Idempotency-Key": key or uuid4().hex}, payload=payload)

    def test_batch_conflict_rolls_back_earlier_move_and_retry_is_idempotent(self) -> None:
        target = self.writable("目标目录", kind="FOLDER")
        first, last = sorted([self.writable("文档甲"), self.writable("文档乙")])
        conflicting_title, = self.db.execute("SELECT title FROM public.kb_item WHERE id=%s", (last,)).fetchone()
        conflict = self.writable(conflicting_title, parent=target)
        manager = self.login_as("manager")
        key = uuid4().hex
        entries = [(first, 0), (last, 0)]
        with patch("app.catalog_mutations.update_item", wraps=update_item) as changes:
            status, _, body = self.batch_move(manager, entries, target, key=key)
        self.assertEqual((status, body["error"]["code"]), (409, "FILE_NAME_CONFLICT"))
        self.assertIn(conflicting_title, body["error"]["message"])
        self.assertIn("所有已选资料均留在原目录", body["error"]["message"])
        self.assertEqual([call.args[1].id for call in changes.call_args_list], [first, last])
        self.assertEqual(self.db.execute(
            "SELECT parent_id,revision FROM public.kb_item WHERE id=ANY(%s) ORDER BY id", ([first, last],),
        ).fetchall(), [(None, 0), (None, 0)])
        self.assertFalse(self.db.execute(
            "SELECT EXISTS(SELECT FROM public.audit_event WHERE trace_id=%s AND action='ITEM_BATCH_MOVE')", (body["traceId"],),
        ).fetchone()[0])
        self.assertEqual(self.organize(manager, conflict, {"title": "目标目录已有资料"})[0], 200)
        status, _, result = self.batch_move(manager, entries, target, key=key)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["data"]["movedCount"], 2)
        self.assertEqual(self.batch_move(manager, list(reversed(entries)), target, key=key)[2], result)
        self.assertEqual(self.db.execute(
            "SELECT parent_id,revision FROM public.kb_item WHERE id=ANY(%s) ORDER BY id", ([first, last],),
        ).fetchall(), [(target, 1), (target, 1)])

    def test_batch_rejects_folder_conflict_and_duplicate_names_within_selection(self) -> None:
        target = self.writable("目的地", kind="FOLDER")
        folder = self.writable("导览", kind="FOLDER")
        self.writable("导览", kind="FOLDER", parent=target)
        first = self.writable("重复文档")
        last = self.writable("重复文档")
        manager = self.login_as("manager")
        self.assertEqual(self.batch_move(manager, [(folder, 0), (first, 0)], target)[2]["error"]["code"],
                         "FOLDER_NAME_CONFLICT")
        self.assertEqual(self.batch_move(manager, [(first, 0), (last, 0)], target)[2]["error"]["code"],
                         "FILE_NAME_CONFLICT")
        self.assertEqual(self.db.execute(
            "SELECT parent_id,revision FROM public.kb_item WHERE id=ANY(%s)", ([first, last, folder],),
        ).fetchall(), [(None, 0)] * 3)

    def test_batch_respects_layout_revision_and_current_permissions(self) -> None:
        manager = self.login_as("manager")
        reader = self.login_as("reader")
        folder = self.writable("可移动目录", kind="FOLDER")
        target = self.writable("目标目录", kind="FOLDER")
        child = self.writable("目录下文件", parent=folder)
        document = self.writable("根目录文件")
        foreign = self.writable("其他景区", space="B")
        self.assertEqual(self.batch_move(reader, [(document, 0)], target)[0], 403)
        self.assertEqual(self.batch_move(manager, [(document, 0), (foreign, 0)], target)[0], 404)
        self.assertEqual(self.batch_move(manager, [(document, 0), (document, 0)], target)[0], 400)
        self.assertEqual(self.batch_move(manager, [(document, 0), (child, 0)], target)[0], 400)
        self.assertEqual(self.batch_move(manager, [(document, 0), (folder, 0)], child)[0], 404)
        self.assertEqual(self.batch_move(manager, [(document, 0), (folder, 0)], folder)[2]["error"]["code"], "ITEM_MOVE_CYCLE")
        self.assertEqual(self.batch_move(manager, [(document, 1), (folder, 0)], target)[2]["error"]["code"], "REVISION_CONFLICT")
        response = self.batch_move(manager, [(document, 0), (folder, 0)], target)
        self.assertEqual(response[0], 200, response[2])
        self.assertEqual(self.get(reader, f"/api/v1/items/{child}")[2]["data"]["parentId"], str(folder))
        response = self.batch_move(manager, [(document, 1), (folder, 1)], None)
        self.assertEqual(response[0], 200, response[2])
        self.assertIsNone(response[2]["data"]["parentId"])

    def test_batch_audit_failure_rolls_back_all_moves(self) -> None:
        manager = self.login_as("manager")
        target = self.writable("审计失败目标", kind="FOLDER")
        first = self.writable("资料一")
        second = self.writable("资料二")
        key = uuid4().hex
        entries = [(first, 0), (second, 0)]

        def invalid_audit(connection, **details):
            append_audit(connection, **{**details, "action": ""})

        with patch("app.catalog_mutations.append_audit", side_effect=invalid_audit), self.assertLogs(
            "app.web_auth", level="ERROR",
        ) as logs:
            status, _, body = self.batch_move(manager, entries, target, key=key)
        self.assertEqual(status, 503, body)
        self.assertIn(body["traceId"], logs.output[0])
        self.assertEqual(self.db.execute("SELECT parent_id,revision FROM public.kb_item WHERE id IN (%s,%s)", (first, second)).fetchall(),
                         [(None, 0), (None, 0)])
        self.assertEqual(self.batch_move(manager, entries, target, key=key)[0], 200)

    def test_rename_keeps_versions_and_updates_search_and_audit(self) -> None:
        item = self.writable("景区旧版方案")
        self.version(item, 2)
        versions = self.db.execute("SELECT id,blob_id,body_text FROM public.kb_version WHERE item_id=%s ORDER BY version_no",
                                   (item,)).fetchall()
        update_title_terms(self.db, item, "景区旧版方案")
        manager = self.login_as("manager")
        reader = self.login_as("reader")
        key = uuid4().hex
        path = f"/api/v1/items/{item}"
        def search(word):
            status, _, body = self.request("POST", "/api/v1/search", cookies={SESSION_COOKIE: reader[0]}, payload={"q": word})
            self.assertEqual(status, 200, body)
            return [hit["itemId"] for hit in body["data"]["items"]]
        self.assertEqual(search("旧版"), [str(item)])
        self.assertEqual(self.organize(reader, item, {"title": "景区新名方案"})[0], 403)
        self.assertNotIn("RENAME", self.get(reader, path)[2]["data"]["actions"])
        self.assertIn("MOVE", self.get(manager, path)[2]["data"]["actions"])
        status, _, response = self.organize(manager, item, {"title": " 景区新名方案 "}, key=key)
        self.assertEqual(status, 200, response)
        self.assertEqual(response["data"]["revision"], 1)
        self.assertEqual(self.organize(manager, item, {"title": "景区新名方案"}, key=key)[2], response)
        self.assertEqual(self.organize(manager, item, {"title": "两处同时保存"})[2]["error"]["code"], "REVISION_CONFLICT")
        self.assertEqual(self.get(reader, path)[2]["data"]["title"], "景区新名方案")
        self.assertEqual(search("旧版"), [])
        self.assertEqual(search("新名"), [str(item)])
        self.assertEqual(self.db.execute("SELECT id,blob_id,body_text FROM public.kb_version WHERE item_id=%s ORDER BY version_no",
                                         (item,)).fetchall(), versions)
        rows = self.db.execute("SELECT trace_id, details FROM public.audit_event WHERE action='ITEM_METADATA_UPDATE' AND resource_id=%s",
                               (item,)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], response["traceId"])
        self.assertTrue(rows[0][1]["renamed"])
        self.assertNotIn("景区新名方案", repr(rows))

    def test_rename_audit_failure_rolls_back_title_index_and_idempotency(self) -> None:
        item = self.writable("旧门票手册")
        version = self.db.execute("SELECT current_version_id FROM public.kb_item WHERE id=%s", (item,)).fetchone()[0]
        update_title_terms(self.db, item, "旧门票手册")
        indexed = self.db.execute("SELECT search_title_terms FROM public.kb_version WHERE id=%s", (version,)).fetchone()
        manager = self.login_as("manager")
        key = uuid4().hex

        def invalid_audit(connection, **details):
            append_audit(connection, **{**details, "action": ""})

        with patch("app.catalog_mutations.append_audit", side_effect=invalid_audit), self.assertLogs(
            "app.web_auth", level="ERROR",
        ) as logs:
            status, _, body = self.organize(manager, item, {"title": "新门票手册"}, key=key)
        self.assertEqual(status, 503, body)
        self.assertIn(body["traceId"], logs.output[0])
        self.assertEqual(self.db.execute("SELECT title,revision FROM public.kb_item WHERE id=%s", (item,)).fetchone(),
                         ("旧门票手册", 0))
        self.assertEqual(self.db.execute("SELECT search_title_terms FROM public.kb_version WHERE id=%s", (version,)).fetchone(),
                         indexed)
        self.assertEqual(self.organize(manager, item, {"title": "新门票手册"}, key=key)[0], 200)

    def test_move_folder_keeps_child_and_rejects_cycles_and_policy_boundaries(self) -> None:
        origin = self.writable("a-origin", kind="FOLDER")
        dest = self.writable("b-destination", kind="FOLDER")
        child = self.writable("nested", kind="FOLDER", parent=origin)
        file = self.writable("内部手册", parent=child)
        hidden = self.writable("仅管理员可见的资料", parent=child, mode="PUBLISHED")
        self.grant(hidden, "VIEW", user="manager")
        foreign = self.writable("其他景区", kind="FOLDER", space="B")
        restricted = self.writable("限制目录", kind="FOLDER", mode="PUBLISHED")
        self.grant(restricted, "VIEW", user="manager")
        restricted_file = self.writable("受保护目录的手册", parent=restricted)
        reader = self.login_as("reader")
        manager = self.login_as("manager")
        self.assertEqual(self.get(reader, f"/api/v1/items/{hidden}")[0], 404)
        for target in (origin, child):
            status, _, body = self.organize(manager, origin, {"parentId": str(target)})
            self.assertEqual(status, 409, body)
            self.assertEqual(body["error"]["code"], "ITEM_MOVE_CYCLE")
            self.assertTrue(body["traceId"])
        self.assertEqual(self.organize(manager, origin, {"parentId": str(foreign)})[0], 404)
        self.assertEqual(self.organize(manager, origin, {"parentId": str(restricted)})[0], 403)
        self.assertEqual(self.organize(manager, restricted_file, {"parentId": None})[0], 403)
        self.assertNotIn("MOVE", self.get(manager, f"/api/v1/items/{restricted_file}")[2]["data"]["actions"])
        current = self.list_items(reader, limit=1)[2]["data"]
        self.assertEqual(current["items"][0]["id"], str(origin))
        status, _, body = self.organize(manager, origin, {"parentId": str(dest), "title": "已移动目录"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["parentId"], str(dest))
        self.assertEqual(self.list_items(reader, cursor=current["nextCursor"])[0], 400)
        self.assertEqual(self.list_items(reader, parentId=str(dest))[2]["data"]["items"][0]["title"], "已移动目录")
        self.assertEqual(self.list_items(reader, parentId=str(origin))[2]["data"]["items"][0]["id"], str(child))
        self.assertEqual(self.get(reader, f"/api/v1/items/{file}")[2]["data"]["parentId"], str(child))
        self.assertEqual(self.get(reader, f"/api/v1/items/{hidden}")[0], 404)
        self.assertEqual(self.get(manager, f"/api/v1/items/{hidden}")[0], 200)
        self.assertEqual(self.organize(manager, file, {"parentId": None})[0], 200)
        self.assertIsNone(self.get(reader, f"/api/v1/items/{file}")[2]["data"]["parentId"])

    def test_conflicts_stale_sort_anchor_and_concurrent_cycle(self) -> None:
        first = self.writable("a", kind="FOLDER")
        second = self.writable("b", kind="FOLDER")
        document = self.writable("票务手册", parent=first)
        self.writable("票务手册", parent=second)
        manager = self.login_as("manager")
        status, _, body = self.organize(manager, first, {"title": " B "})
        self.assertEqual((status, body["error"]["code"]), (409, "FOLDER_NAME_CONFLICT"))
        status, _, body = self.organize(manager, document, {"parentId": str(second)})
        self.assertEqual((status, body["error"]["code"]), (409, "FILE_NAME_CONFLICT"))
        page = self.list_items(manager, limit=1)[2]["data"]
        self.assertEqual(page["items"][0]["id"], str(first))
        self.assertEqual(self.organize(manager, first, {"title": "c"})[0], 200)
        self.assertEqual(self.list_items(manager, cursor=page["nextCursor"])[0], 400)
        with ThreadPoolExecutor(max_workers=2) as executor:
            moves = [
                executor.submit(self.organize, manager, first, {"parentId": str(second)}, revision=1),
                executor.submit(self.organize, manager, second, {"parentId": str(first)}),
            ]
        statuses = sorted(move.result()[0] for move in moves)
        self.assertEqual(statuses, [200, 409])
        rejected = next(move.result()[2] for move in moves if move.result()[0] == 409)
        self.assertEqual(rejected["error"]["code"], "ITEM_MOVE_CYCLE")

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

    def test_kind_filter_paginates_authorized_entries_and_binds_cursor(self) -> None:
        folder = self.named("a-folder", kind="FOLDER")
        self.version(self.named("b-document"))
        hidden = self.named("c-restricted", kind="MEETING_MINUTES", mode="PUBLISHED")
        self.version(hidden)
        first = self.named("d-meeting", kind="MEETING_MINUTES")
        self.version(first)
        last = self.named("e-recording", kind="MEETING_RECORDING")
        self.version(last)
        self.version(self.named("f-child", kind="MEETING_MINUTES", parent=folder))
        self.version(self.named("g-other-park", kind="MEETING_MINUTES", space="B"))
        reader = self.login_as("reader")
        kinds = ["MEETING_RECORDING", "MEETING_MINUTES"]
        status, _, body = self.list_items(reader, kinds=kinds, limit=1)
        self.assertEqual(status, 200, body)
        self.assertEqual([item["id"] for item in body["data"]["items"]], [str(first)])
        cursor = body["data"]["nextCursor"]
        self.assertTrue(cursor)
        status, _, body = self.list_items(reader, kinds=[*reversed(kinds), kinds[0]], cursor=cursor, limit=1)
        self.assertEqual(status, 200, body)
        self.assertEqual([item["id"] for item in body["data"]["items"]], [str(last)])
        self.assertIsNone(body["data"]["nextCursor"])
        for filters in ({}, {"kinds": ["DOCUMENT"]}, {"kinds": kinds, "parentId": str(folder)}):
            status, _, body = self.list_items(reader, cursor=cursor, **filters)
            self.assertEqual(status, 400, body)
            self.assertEqual(body["error"]["code"], "INVALID_ARGUMENT")
            self.assertTrue(body["traceId"])
        status, _, body = self.list_items(reader, kinds=["NOT_A_KIND"])
        self.assertEqual(status, 400, body)
        self.assertTrue(body["traceId"])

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
