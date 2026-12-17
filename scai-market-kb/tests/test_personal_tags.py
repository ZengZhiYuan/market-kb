"""Personal-space tag display, counts, filtering and manual tag editing regression tests."""

import hashlib
import unittest
from urllib.parse import urlencode
from uuid import uuid4

from app.search_terms import terms
from app.upload_classification import classify
from app.upload_worker import verify_upload
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available


@unittest.skipUnless(database_available(), SKIP_REASON)
class PersonalTagTests(unittest.TestCase):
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
        self.all_modules = [
            row[0] for row in self.app.query("SELECT code FROM kb_permission_module ORDER BY display_order")
        ]
        self.app.set_modules(self.admin, self.app.admin_user_id, self.all_modules)
        self.owner, self.owner_me = self.app.create_user(
            self.admin, "tag_owner", "标签所有者", modules=self.all_modules,
        )
        created = self.owner.post("/api/v1/me/personal-space")
        self.assertEqual(created.status, 200, created.body)
        self.personal = created.data["id"]
        self.handlers = {
            "UPLOAD_VERIFY": lambda connection, task: verify_upload(connection, task, self.app.storage),
            "CLASSIFY_UPLOAD": lambda connection, task: classify(connection, task, self.app.storage),
        }

    def create_category(self, space, name, client=None):
        response = (client or self.owner).post(f"/api/v1/spaces/{space}/tag-categories", {"name": name})
        self.assertEqual(response.status, 201, response.body)
        return response.data

    def create_tag(self, space, name, category_id=None, color="#2563EB", active=True, client=None):
        response = (client or self.owner).post(f"/api/v1/spaces/{space}/tags", {
            "name": name, "categoryId": category_id, "color": color, "active": active,
        })
        self.assertEqual(response.status, 201, response.body)
        return response.data

    def edit_tag(self, space, tag, **changes):
        body = {
            "name": tag["name"],
            "categoryId": tag.get("categoryId"),
            "color": tag.get("color", "#2563EB"),
            "active": tag.get("active", True),
            **changes,
        }
        response = self.owner.put(f"/api/v1/spaces/{space}/tags/{tag['id']}", body)
        self.assertEqual(response.status, 200, response.body)
        return response.data

    def create_folder(self, space, title, parent_id=None, client=None):
        client = client or self.owner
        response = client.idempotent(
            "POST", f"/api/v1/spaces/{space}/folders", {"parentId": parent_id, "title": title}, key=str(uuid4()),
        )
        self.assertEqual(response.status, 201, response.body)
        return response.data["id"]

    def upload(self, client, space, name, content="资料正文", *, parent_id=None, auto_tag=False,
               analysis=None, target=None):
        data = content.encode("utf-8")
        body = {
            "spaceId": space, "parentId": parent_id, "fileName": name, "contentType": "text/plain",
            "sizeBytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "autoTag": auto_tag,
        }
        if analysis is not None:
            body["analysis"] = analysis
        if target is not None:
            body["targetItemId"] = target["itemId"]
            body["expectedVersionId"] = target["versionId"]
        initiated = client.idempotent("POST", "/api/v1/uploads", body, key=str(uuid4()))
        self.assertEqual(initiated.status, 201, initiated.body)
        upload_id = initiated.data["uploadId"]
        self.app.storage.write_staging(f"staging/uploads/{upload_id}", data)
        completed = client.idempotent(
            "POST", f"/api/v1/uploads/{upload_id}/complete", {"parts": []}, key=str(uuid4()),
        )
        self.assertEqual(completed.status, 202, completed.body)
        self.app.run_worker(self.handlers, max_steps=100)
        status = client.get(f"/api/v1/uploads/{upload_id}")
        self.assertEqual(status.data["state"], "COMPLETED", status.body)
        return status.data

    def library(self, space, client=None, q=""):
        client = client or self.owner
        suffix = ("?" + urlencode({"q": q})) if q else ""
        response = client.get(f"/api/v1/spaces/{space}/tags{suffix}")
        self.assertEqual(response.status, 200, response.body)
        return response.data

    def tags_by_name(self, space, client=None):
        return {tag["name"]: tag for tag in self.library(space, client)["tags"]}

    def put_tags(self, client, space, item_id, version_id, *, add=(), remove=(), expected_default=None,
                 key=None):
        body = {"addTagIds": list(add), "removeTagIds": list(remove)}
        if expected_default is not None:
            body["expectedDefaultVersionId"] = expected_default
        return client.idempotent(
            "PUT", f"/api/v1/spaces/{space}/items/{item_id}/versions/{version_id}/tags",
            body, key=key or str(uuid4()),
        )

    def list_items(self, space, client=None, *, tag_ids=(), match="ANY", limit=50, cursor=None, kinds=()):
        client = client or self.owner
        params = []
        for tag_id in tag_ids:
            params.append(("tagIds", tag_id))
        if tag_ids:
            params.append(("tagMatch", match))
        for kind in kinds:
            params.append(("kinds", kind))
        params.append(("limit", str(limit)))
        if cursor:
            params.append(("cursor", cursor))
        response = client.get(f"/api/v1/spaces/{space}/items?{urlencode(params)}")
        self.assertEqual(response.status, 200, response.body)
        return response.data

    def set_title_terms(self, version_id, title):
        self.app.execute(
            "UPDATE kb_version SET search_title_terms=to_tsvector('simple',%s) WHERE id=%s",
            (" ".join(terms(title)), version_id),
        )

    def test_library_lists_empty_categories_unused_tags_and_counts(self):
        c1 = self.create_category(self.personal, "test")
        c2 = self.create_category(self.personal, "test1")
        c3 = self.create_category(self.personal, "empty")
        t1 = self.create_tag(self.personal, "test2026121701", c1["id"], "#2563EB")
        t2 = self.create_tag(self.personal, "test2026121702", c2["id"], "#0F766E")
        unused = self.create_tag(self.personal, "未归类标签", None, "#BE123C")
        folder = self.create_folder(self.personal, "资料夹")
        doc_a = self.upload(self.owner, self.personal, "资料A.txt")
        doc_b = self.upload(self.owner, self.personal, "资料B.txt")
        self.assertEqual(self.put_tags(self.owner, self.personal, doc_a["itemId"], doc_a["versionId"], add=[t1["id"]]).status, 200)
        self.assertEqual(self.put_tags(self.owner, self.personal, doc_b["itemId"], doc_b["versionId"], add=[t2["id"]]).status, 200)

        library = self.library(self.personal)
        self.assertEqual({category["name"] for category in library["categories"]}, {"test", "test1", "empty"})
        tags = {tag["name"]: tag for tag in library["tags"]}
        self.assertEqual(set(tags), {"test2026121701", "test2026121702", "未归类标签"})
        self.assertEqual(tags["test2026121701"]["categoryId"], c1["id"])
        self.assertEqual(tags["test2026121701"]["color"], "#2563EB")
        self.assertEqual(tags["test2026121701"]["itemCount"], 1)
        self.assertEqual(tags["test2026121702"]["itemCount"], 1)
        self.assertEqual(tags["未归类标签"]["itemCount"], 0)
        self.assertEqual(tags["未归类标签"]["categoryId"], None)
        self.assertIn(c3["id"], {category["id"] for category in library["categories"]})

        listed = self.list_items(self.personal)
        items = {item["id"]: item for item in listed["items"]}
        self.assertEqual(items[folder]["tags"], [])
        self.assertEqual([tag["id"] for tag in items[doc_a["itemId"]]["tags"]], [t1["id"]])
        self.assertEqual([tag["id"] for tag in items[doc_b["itemId"]]["tags"]], [t2["id"]])

        version_tags = self.owner.get(
            f"/api/v1/spaces/{self.personal}/items/{doc_a['itemId']}/versions/{doc_a['versionId']}/tags",
        )
        self.assertEqual(version_tags.status, 200, version_tags.body)
        self.assertTrue(version_tags.data["isDefault"])
        self.assertTrue(version_tags.data["canEdit"])
        self.assertEqual(version_tags.data["versionNo"], 1)
        self.assertEqual([tag["id"] for tag in version_tags.data["tags"]], [t1["id"]])

        batch = self.owner.post(f"/api/v1/spaces/{self.personal}/version-tags/batch", {
            "items": [
                {"itemId": doc_a["itemId"], "versionId": doc_a["versionId"]},
                {"itemId": doc_b["itemId"], "versionId": doc_b["versionId"]},
            ],
        })
        self.assertEqual(batch.status, 200, batch.body)
        batch_tags = {entry["itemId"]: [tag["id"] for tag in entry["tags"]] for entry in batch.data["items"]}
        self.assertEqual(batch_tags, {doc_a["itemId"]: [t1["id"]], doc_b["itemId"]: [t2["id"]]})

        # 停用标签不计入数量也不出现在资料列表；删除标签后关联清空。
        self.edit_tag(self.personal, t1, active=False)
        self.assertEqual(self.tags_by_name(self.personal)["test2026121701"]["itemCount"], 0)
        listed = {item["id"]: item for item in self.list_items(self.personal)["items"]}
        self.assertEqual(listed[doc_a["itemId"]]["tags"], [])
        self.assertEqual(self.list_items(self.personal, tag_ids=[t1["id"]])["items"], [])

    def test_manual_tag_edit_incremental_idempotent_and_audit(self):
        t1 = self.create_tag(self.personal, "标签一")
        t2 = self.create_tag(self.personal, "标签二")
        doc = self.upload(self.owner, self.personal, "资料.txt")
        item_id, version_id = doc["itemId"], doc["versionId"]
        initial_item = self.owner.get(f"/api/v1/items/{item_id}").data
        initial_revision = initial_item["revision"]

        key = str(uuid4())
        first = self.put_tags(self.owner, self.personal, item_id, version_id, add=[t1["id"]], key=key)
        self.assertEqual(first.status, 200, first.body)
        self.assertEqual([tag["id"] for tag in first.data["tags"]], [t1["id"]])
        self.assertEqual(first.data["addedTagIds"], [t1["id"]])
        self.assertEqual(first.data["removedTagIds"], [])
        self.assertTrue(first.data["isDefault"])

        replay = self.put_tags(self.owner, self.personal, item_id, version_id, add=[t1["id"]], key=key)
        self.assertEqual(replay.status, 200, replay.body)
        self.assertEqual(replay.data, first.data)
        audit_count = self.app.query(
            "SELECT count(*) FROM audit_event WHERE resource_id=%s AND action='ITEM_TAG_UPDATE'", (item_id,),
        )[0][0]
        self.assertEqual(audit_count, 1)

        duplicate = self.put_tags(self.owner, self.personal, item_id, version_id, add=[t1["id"]])
        self.assertEqual(duplicate.status, 200, duplicate.body)
        self.assertEqual(duplicate.data["addedTagIds"], [])
        self.assertEqual(self.app.query(
            "SELECT count(*) FROM kb_version_tag vt JOIN kb_version v ON v.id=vt.version_id WHERE v.item_id=%s",
            (item_id,),
        )[0][0], 1)

        # 增量替换：添加标签二、移除标签一。
        replaced = self.put_tags(self.owner, self.personal, item_id, version_id, add=[t2["id"]], remove=[t1["id"]])
        self.assertEqual(replaced.status, 200, replaced.body)
        self.assertEqual([tag["id"] for tag in replaced.data["tags"]], [t2["id"]])
        self.assertEqual(replaced.data["addedTagIds"], [t2["id"]])
        self.assertEqual(replaced.data["removedTagIds"], [t1["id"]])

        # 模拟其他操作在弹窗打开后新增标签：增量移除不会覆盖未提交的新标签。
        self.app.execute("INSERT INTO kb_version_tag(version_id, tag_id) VALUES (%s, %s)", (version_id, t1["id"]))
        concurrent = self.put_tags(self.owner, self.personal, item_id, version_id)
        self.assertEqual(concurrent.status, 200, concurrent.body)
        self.assertEqual({tag["id"] for tag in concurrent.data["tags"]}, {t1["id"], t2["id"]})

        # 移除全部标签不删除标签库。
        cleared = self.put_tags(
            self.owner, self.personal, item_id, version_id, remove=[t1["id"], t2["id"]],
        )
        self.assertEqual(cleared.status, 200, cleared.body)
        self.assertEqual(cleared.data["tags"], [])
        self.assertEqual({tag["name"] for tag in self.library(self.personal)["tags"]}, {"标签一", "标签二"})
        self.assertFalse(self.owner.get(f"/api/v1/items/{item_id}").data["tags"])
        self.assertEqual(self.owner.get(f"/api/v1/items/{item_id}").data["revision"], initial_revision)

        overlap = self.put_tags(self.owner, self.personal, item_id, version_id, add=[t1["id"]], remove=[t1["id"]])
        self.assertEqual(overlap.status, 400, overlap.body)
        duplicate_body = self.put_tags(self.owner, self.personal, item_id, version_id, add=[t1["id"], t1["id"]])
        self.assertEqual(duplicate_body.status, 400, duplicate_body.body)
        self.assertEqual(self.app.query(
            "SELECT count(*) FROM kb_version WHERE item_id=%s", (item_id,),
        )[0][0], 1)

    def test_tag_filters_any_all_cross_folder_pagination_and_cursor(self):
        t1 = self.create_tag(self.personal, "共同标签")
        t2 = self.create_tag(self.personal, "第二标签")
        f1 = self.create_folder(self.personal, "文件夹一")
        f2 = self.create_folder(self.personal, "文件夹二")
        f3 = self.create_folder(self.personal, "子目录", f2)
        a = self.upload(self.owner, self.personal, "A资料.txt", parent_id=f1)
        b = self.upload(self.owner, self.personal, "B资料.txt")
        c = self.upload(self.owner, self.personal, "C资料.txt", parent_id=f3)
        d = self.upload(self.owner, self.personal, "D资料.txt")
        for doc in (a, c):
            self.assertEqual(self.put_tags(self.owner, self.personal, doc["itemId"], doc["versionId"], add=[t1["id"]]).status, 200)
        for doc in (b, c):
            self.assertEqual(self.put_tags(self.owner, self.personal, doc["itemId"], doc["versionId"], add=[t2["id"]]).status, 200)

        only_t1 = self.list_items(self.personal, tag_ids=[t1["id"]])
        self.assertEqual({item["id"] for item in only_t1["items"]}, {a["itemId"], c["itemId"]})
        by_id = {item["id"]: item for item in only_t1["items"]}
        self.assertEqual(by_id[a["itemId"]]["folderPath"], ["文件夹一"])
        self.assertEqual(by_id[c["itemId"]]["folderPath"], ["文件夹二", "子目录"])
        self.assertTrue(all(item["kind"] != "FOLDER" for item in only_t1["items"]))

        only_t2 = self.list_items(self.personal, tag_ids=[t2["id"]])
        self.assertEqual({item["id"] for item in only_t2["items"]}, {b["itemId"], c["itemId"]})
        any_both = self.list_items(self.personal, tag_ids=[t1["id"], t2["id"]], match="ANY")
        self.assertEqual({item["id"] for item in any_both["items"]}, {a["itemId"], b["itemId"], c["itemId"]})
        all_both = self.list_items(self.personal, tag_ids=[t1["id"], t2["id"]], match="ALL")
        self.assertEqual({item["id"] for item in all_both["items"]}, {c["itemId"]})
        self.assertEqual(self.list_items(self.personal, tag_ids=[t1["id"], t2["id"]], match="ALL", kinds=["FOLDER"])["items"], [])

        # 增加资料以验证分页在筛选之后进行，且游标绑定标签筛选条件。
        more = [self.upload(self.owner, self.personal, f"分页{index}.txt") for index in range(3)]
        for doc in more:
            self.assertEqual(self.put_tags(self.owner, self.personal, doc["itemId"], doc["versionId"], add=[t1["id"]]).status, 200)
        query = {"tag_ids": [t1["id"]], "limit": 2}
        seen = []
        cursor = None
        pages = 0
        while True:
            page = self.list_items(self.personal, cursor=cursor, **query)
            seen.extend(item["id"] for item in page["items"])
            pages += 1
            cursor = page["nextCursor"]
            if not cursor:
                break
        self.assertEqual(len(seen), 5)
        self.assertEqual(len(set(seen)), 5)
        self.assertEqual(set(seen), {a["itemId"], c["itemId"], *(doc["itemId"] for doc in more)})
        self.assertEqual(pages, 3)

        first_page = self.list_items(self.personal, tag_ids=[t1["id"]], limit=2)
        self.assertIsNotNone(first_page["nextCursor"])
        wrong_filter = self.owner.get(
            f"/api/v1/spaces/{self.personal}/items?{urlencode([('tagIds', t2['id']), ('cursor', first_page['nextCursor'])])}",
        )
        self.assertEqual(wrong_filter.status, 400, wrong_filter.body)
        empty_cursor = self.owner.get(
            f"/api/v1/spaces/{self.personal}/items?{urlencode([('tagIds', str(uuid4())), ('cursor', first_page['nextCursor'])])}",
        )
        self.assertEqual(empty_cursor.status, 400, empty_cursor.body)
        tampered = first_page["nextCursor"][:-1] + ("0" if first_page["nextCursor"][-1] != "0" else "1")
        bad_cursor = self.owner.get(
            f"/api/v1/spaces/{self.personal}/items?{urlencode([('tagIds', t1['id']), ('cursor', tampered)])}",
        )
        self.assertEqual(bad_cursor.status, 400, bad_cursor.body)
        normal_page = self.owner.get(f"/api/v1/spaces/{self.personal}/items?limit=1")
        normal_cursor = normal_page.data["nextCursor"]
        if normal_cursor:
            cross_cursor = self.owner.get(
                f"/api/v1/spaces/{self.personal}/items?{urlencode([('tagIds', t1['id']), ('cursor', normal_cursor)])}",
            )
            self.assertEqual(cross_cursor.status, 400, cross_cursor.body)
        self.assertNotIn(d["itemId"], seen)

    def test_search_combined_with_tag_filter(self):
        t1 = self.create_tag(self.personal, "搜索标签一")
        t2 = self.create_tag(self.personal, "搜索标签二")
        a = self.upload(self.owner, self.personal, "巡游方案甲")
        b = self.upload(self.owner, self.personal, "巡游方案乙")
        c = self.upload(self.owner, self.personal, "巡游方案丙")
        d = self.upload(self.owner, self.personal, "其他方案丁")
        for doc in (a, c, d):
            self.assertEqual(self.put_tags(self.owner, self.personal, doc["itemId"], doc["versionId"], add=[t1["id"]]).status, 200)
        for doc in (b, c):
            self.assertEqual(self.put_tags(self.owner, self.personal, doc["itemId"], doc["versionId"], add=[t2["id"]]).status, 200)
        for doc, title in ((a, "巡游方案甲"), (b, "巡游方案乙"), (c, "巡游方案丙"), (d, "其他方案丁")):
            self.set_title_terms(doc["versionId"], title)

        def search(**extra):
            body = {"q": "巡游", "spaceIds": [self.personal], "limit": 20, **extra}
            response = self.owner.post("/api/v1/search", body)
            self.assertEqual(response.status, 200, response.body)
            return response

        one = search(tagIds=[t1["id"]])
        self.assertEqual({item["itemId"] for item in one.data["items"]}, {a["itemId"], c["itemId"]})
        any_both = search(tagIds=[t1["id"], t2["id"]], tagMatch="ANY")
        self.assertEqual({item["itemId"] for item in any_both.data["items"]}, {a["itemId"], b["itemId"], c["itemId"]})
        all_both = search(tagIds=[t1["id"], t2["id"]], tagMatch="ALL")
        self.assertEqual({item["itemId"] for item in all_both.data["items"]}, {c["itemId"]})
        unknown = search(tagIds=[str(uuid4())])
        self.assertEqual(unknown.data["items"], [])
        invalid = self.owner.post("/api/v1/search", {
            "q": "巡游", "spaceIds": [self.personal], "tagIds": [t1["id"]], "tagMatch": "BAD",
        })
        self.assertEqual(invalid.status, 400, invalid.body)

        first = search(tagIds=[t1["id"]], limit=1)
        self.assertIsNotNone(first.data["nextCursor"])
        second = search(tagIds=[t1["id"]], limit=1, cursor=first.data["nextCursor"])
        self.assertEqual(second.status, 200, second.body)
        self.assertEqual(len(second.data["items"]), 1)
        self.assertNotEqual(first.data["items"][0]["itemId"], second.data["items"][0]["itemId"])
        wrong_cursor = self.owner.post("/api/v1/search", {
            "q": "巡游", "spaceIds": [self.personal], "tagIds": [t2["id"]], "cursor": first.data["nextCursor"],
        })
        self.assertEqual(wrong_cursor.status, 400, wrong_cursor.body)

    def test_default_version_history_isolation_and_version_conflict(self):
        t1 = self.create_tag(self.personal, "版本标签一")
        t2 = self.create_tag(self.personal, "版本标签二")
        v1 = self.upload(self.owner, self.personal, "版本文档.txt", "第一版")
        item_id = v1["itemId"]
        self.assertEqual(self.put_tags(self.owner, self.personal, item_id, v1["versionId"], add=[t1["id"]]).status, 200)
        v2 = self.upload(self.owner, self.personal, "版本文档.txt", "第二版", target=v1)
        self.assertEqual(v2["itemId"], item_id)
        self.assertNotEqual(v2["versionId"], v1["versionId"])
        detail = self.owner.get(f"/api/v1/items/{item_id}").data
        self.assertEqual(detail["defaultVersionId"], v2["versionId"])
        self.assertEqual(detail["tags"], [])
        self.assertEqual(self.tags_by_name(self.personal)["版本标签一"]["itemCount"], 0)
        self.assertEqual(self.list_items(self.personal, tag_ids=[t1["id"]])["items"], [])

        added = self.put_tags(self.owner, self.personal, item_id, v2["versionId"], add=[t1["id"]])
        self.assertEqual(added.status, 200, added.body)
        self.assertEqual(self.tags_by_name(self.personal)["版本标签一"]["itemCount"], 1)
        filtered = self.list_items(self.personal, tag_ids=[t1["id"]])["items"]
        self.assertEqual([item["id"] for item in filtered], [item_id])
        self.assertEqual([tag["id"] for tag in filtered[0]["tags"]], [t1["id"]])

        old_tags = self.owner.get(
            f"/api/v1/spaces/{self.personal}/items/{item_id}/versions/{v1['versionId']}/tags",
        )
        self.assertEqual(old_tags.status, 200, old_tags.body)
        self.assertFalse(old_tags.data["isDefault"])
        self.assertEqual([tag["id"] for tag in old_tags.data["tags"]], [t1["id"]])

        # 历史版本标签不会影响默认版本展示和筛选。
        historical = self.put_tags(self.owner, self.personal, item_id, v1["versionId"], add=[t2["id"]])
        self.assertEqual(historical.status, 200, historical.body)
        self.assertFalse(historical.data["isDefault"])
        self.assertEqual(self.list_items(self.personal, tag_ids=[t2["id"]])["items"], [])
        current = self.owner.get(f"/api/v1/items/{item_id}").data
        self.assertEqual([tag["id"] for tag in current["tags"]], [t1["id"]])

        stale = self.put_tags(
            self.owner, self.personal, item_id, v1["versionId"], add=[t2["id"]], expected_default=v1["versionId"],
        )
        self.assertEqual(stale.status, 409, stale.body)
        self.assertEqual(stale.error["code"], "VERSION_CONFLICT")
        exact = self.put_tags(
            self.owner, self.personal, item_id, v1["versionId"], remove=[t2["id"]], expected_default=v2["versionId"],
        )
        self.assertEqual(exact.status, 200, exact.body)
        self.assertEqual(self.app.query(
            "SELECT count(*) FROM kb_version WHERE item_id=%s", (item_id,),
        )[0][0], 2)
        self.assertEqual(self.app.query(
            "SELECT count(*) FROM kb_version_tag WHERE version_id=%s", (v2["versionId"],),
        )[0][0], 1)

        other = self.upload(self.owner, self.personal, "另一份.txt")
        mismatch = self.put_tags(self.owner, self.personal, other["itemId"], v1["versionId"], add=[t2["id"]])
        self.assertEqual(mismatch.status, 404, mismatch.body)

    def test_permissions_space_isolation_and_deleted_or_disabled_tags(self):
        t1 = self.create_tag(self.personal, "隔离标签")
        doc = self.upload(self.owner, self.personal, "隔离资料.txt")
        self.assertEqual(self.put_tags(self.owner, self.personal, doc["itemId"], doc["versionId"], add=[t1["id"]]).status, 200)

        other, _ = self.app.create_user(self.admin, "tag_other", "其他员工", modules=self.all_modules)
        other_personal = other.post("/api/v1/me/personal-space").data["id"]
        other_tag = self.create_tag(other_personal, "其他空间标签", client=other)
        other_doc = self.upload(other, other_personal, "其他资料.txt")

        self.assertEqual(other.get(f"/api/v1/spaces/{self.personal}/tags").status, 404)
        self.assertEqual(self.owner.get(f"/api/v1/spaces/{other_personal}/tags").status, 404)
        cross_add = self.put_tags(self.owner, self.personal, doc["itemId"], doc["versionId"], add=[other_tag["id"]])
        self.assertEqual(cross_add.status, 404, cross_add.body)
        self.assertEqual(self.app.query(
            "SELECT count(*) FROM kb_version_tag WHERE tag_id=%s", (other_tag["id"],),
        )[0][0], 0)
        foreign_edit = self.put_tags(other, self.personal, doc["itemId"], doc["versionId"], add=[t1["id"]])
        self.assertEqual(foreign_edit.status, 404, foreign_edit.body)
        foreign_read = other.get(
            f"/api/v1/spaces/{self.personal}/items/{doc['itemId']}/versions/{doc['versionId']}/tags",
        )
        self.assertEqual(foreign_read.status, 404, foreign_read.body)
        foreign_batch = other.post(f"/api/v1/spaces/{other_personal}/version-tags/batch", {
            "items": [{"itemId": doc["itemId"], "versionId": doc["versionId"]}],
        })
        self.assertEqual(foreign_batch.status, 404, foreign_batch.body)
        self.assertEqual(other.get(
            f"/api/v1/spaces/{other_personal}/items/{other_doc['itemId']}/versions/{other_doc['versionId']}/tags",
        ).status, 200)

        # 共享空间只读员工可读标签但不可编辑。
        viewer, viewer_me = self.app.create_user(
            self.admin, "tag_viewer", "只读员工", modules=["browse", "search", "preview", "download"],
            roles={self.park: "VIEWER"},
        )
        park_doc = self.upload(self.admin, self.park, "共享资料.txt")
        park_tag = self.create_tag(self.park, "共享标签", client=self.admin)
        self.assertEqual(self.put_tags(
            self.admin, self.park, park_doc["itemId"], park_doc["versionId"], add=[park_tag["id"]],
        ).status, 200)
        viewer_read = viewer.get(
            f"/api/v1/spaces/{self.park}/items/{park_doc['itemId']}/versions/{park_doc['versionId']}/tags",
        )
        self.assertEqual(viewer_read.status, 200, viewer_read.body)
        self.assertFalse(viewer_read.data["canEdit"])
        viewer_edit = self.put_tags(
            viewer, self.park, park_doc["itemId"], park_doc["versionId"], add=[park_tag["id"]],
        )
        self.assertEqual(viewer_edit.status, 403, viewer_edit.body)
        self.assertEqual(self.tags_by_name(self.park, viewer)["共享标签"]["itemCount"], 1)
        self.assertEqual(self.list_items(self.park, viewer, tag_ids=[park_tag["id"]])["items"][0]["id"], park_doc["itemId"])

        # 无权访问的资料不计入标签数量也不出现在筛选结果。
        secret_doc = self.upload(self.admin, self.group, "受控资料.txt")
        group_tag = self.create_tag(self.group, "受控标签", client=self.admin)
        published = self.admin.idempotent(
            "PUT", f"/api/v1/items/{secret_doc['itemId']}/policy",
            {
                "mode": "PUBLISHED", "authorizationRef": "pub-proof", "agentAllowed": False,
                "grants": [
                    {"subjectType": "USER", "subjectId": self.app.admin_user_id, "action": action,
                     "versionId": secret_doc["versionId"]}
                    for action in ("VIEW", "PREVIEW")
                ],
            },
            revision=self.admin.get(f"/api/v1/items/{secret_doc['itemId']}").data["revision"],
            key=str(uuid4()),
        )
        self.assertEqual(published.status, 200, published.body)
        self.app.execute(
            "INSERT INTO kb_version_tag(version_id, tag_id) VALUES (%s, %s)",
            (secret_doc["versionId"], group_tag["id"]),
        )
        outsider, _ = self.app.create_user(
            self.admin, "tag_outsider", "空间外员工", modules=["browse", "search"],
            roles={self.group: "VIEWER"},
        )
        self.assertEqual(self.tags_by_name(self.group, self.admin)["受控标签"]["itemCount"], 1)
        self.assertEqual(self.list_items(self.group, self.admin, tag_ids=[group_tag["id"]])["items"][0]["id"], secret_doc["itemId"])
        self.assertEqual(self.tags_by_name(self.group, outsider)["受控标签"]["itemCount"], 0)
        self.assertEqual(self.list_items(self.group, outsider, tag_ids=[group_tag["id"]])["items"], [])
        # 没有 browse 模块的只读员工无法读取单版本标签。
        no_browse, _ = self.app.create_user(
            self.admin, "tag_no_browse", "无浏览员工", modules=["search"], roles={self.park: "VIEWER"},
        )
        denied = no_browse.get(
            f"/api/v1/spaces/{self.park}/items/{park_doc['itemId']}/versions/{park_doc['versionId']}/tags",
        )
        self.assertEqual(denied.status, 403, denied.body)

        # 停用、删除和恢复流程。
        disabled = self.edit_tag(self.personal, t1, active=False)
        self.assertFalse(disabled["active"])
        disabled_add_doc = self.upload(self.owner, self.personal, "待添加.txt")
        disabled_add = self.put_tags(
            self.owner, self.personal, disabled_add_doc["itemId"], disabled_add_doc["versionId"], add=[t1["id"]],
        )
        self.assertEqual(disabled_add.status, 409, disabled_add.body)
        removed_disabled = self.put_tags(
            self.owner, self.personal, doc["itemId"], doc["versionId"], remove=[t1["id"]],
        )
        self.assertEqual(removed_disabled.status, 200, removed_disabled.body)
        self.assertEqual(removed_disabled.data["tags"], [])
        self.edit_tag(self.personal, t1, active=True)
        reenabled_add = self.put_tags(
            self.owner, self.personal, doc["itemId"], doc["versionId"], add=[t1["id"]],
        )
        self.assertEqual(reenabled_add.status, 200, reenabled_add.body)
        self.assertEqual([tag["id"] for tag in reenabled_add.data["tags"]], [t1["id"]])

        deleted = self.owner.delete(f"/api/v1/spaces/{self.personal}/tags/{t1['id']}")
        self.assertEqual(deleted.status, 200, deleted.body)
        self.assertGreaterEqual(deleted.data["versionsDetached"], 1)
        self.assertNotIn("隔离标签", self.tags_by_name(self.personal))
        self.assertEqual(self.owner.get(f"/api/v1/items/{doc['itemId']}").data["tags"], [])
        self.assertEqual(self.list_items(self.personal, tag_ids=[t1["id"]])["items"], [])
        deleted_add = self.put_tags(
            self.owner, self.personal, doc["itemId"], doc["versionId"], add=[t1["id"]],
        )
        self.assertEqual(deleted_add.status, 404, deleted_add.body)
        deleted_remove = self.put_tags(
            self.owner, self.personal, doc["itemId"], doc["versionId"], remove=[t1["id"]],
        )
        self.assertEqual(deleted_remove.status, 200, deleted_remove.body)

        # 回收站资料不展示也不计数，恢复后重新出现。
        self.assertEqual(self.put_tags(self.owner, self.personal, doc["itemId"], doc["versionId"], add=[other_tag["id"]]).status, 404)
        tag_for_trash = self.create_tag(self.personal, "回收站标签")
        self.assertEqual(self.put_tags(
            self.owner, self.personal, doc["itemId"], doc["versionId"], add=[tag_for_trash["id"]],
        ).status, 200)
        revision = self.owner.get(f"/api/v1/items/{doc['itemId']}").data["revision"]
        trashed = self.owner.idempotent(
            "POST", f"/api/v1/items/{doc['itemId']}/trash", {"reason": "标签测试"}, revision=revision, key=str(uuid4()),
        )
        self.assertEqual(trashed.status, 200, trashed.body)
        self.assertEqual(self.tags_by_name(self.personal)["回收站标签"]["itemCount"], 0)
        self.assertEqual(self.list_items(self.personal, tag_ids=[tag_for_trash["id"]])["items"], [])
        restored = self.owner.idempotent(
            "POST", f"/api/v1/items/{doc['itemId']}/restore", {"reason": "标签测试"},
            revision=trashed.data["revision"], key=str(uuid4()),
        )
        self.assertEqual(restored.status, 200, restored.body)
        self.assertEqual(restored.data["state"], "ACTIVE")
        self.assertEqual(self.tags_by_name(self.personal)["回收站标签"]["itemCount"], 1)
        self.assertEqual(
            self.list_items(self.personal, tag_ids=[tag_for_trash["id"]])["items"][0]["id"], doc["itemId"],
        )

    def test_auto_tagging_updates_item_tags_counts_and_coexists_with_manual(self):
        auto_tag = self.create_tag(self.personal, "自动标签")
        manual_tag = self.create_tag(self.personal, "手动标签")
        auto_doc = self.upload(
            self.owner, self.personal, "自动打标.txt", "关键词：自动标签\n正文内容",
            auto_tag=True,
        )
        self.assertIn("自动标签", auto_doc["classification"]["tags"])
        listed = {item["id"]: item for item in self.list_items(self.personal)["items"]}
        self.assertEqual([tag["id"] for tag in listed[auto_doc["itemId"]]["tags"]], [auto_tag["id"]])
        self.assertEqual(self.tags_by_name(self.personal)["自动标签"]["itemCount"], 1)

        manual = self.put_tags(
            self.owner, self.personal, auto_doc["itemId"], auto_doc["versionId"], add=[manual_tag["id"]],
        )
        self.assertEqual(manual.status, 200, manual.body)
        self.assertEqual({tag["id"] for tag in manual.data["tags"]}, {auto_tag["id"], manual_tag["id"]})
        self.assertEqual(self.tags_by_name(self.personal)["自动标签"]["itemCount"], 1)
        self.assertEqual(self.tags_by_name(self.personal)["手动标签"]["itemCount"], 1)

        removed = self.put_tags(
            self.owner, self.personal, auto_doc["itemId"], auto_doc["versionId"], remove=[auto_tag["id"]],
        )
        self.assertEqual(removed.status, 200, removed.body)
        self.assertEqual([tag["id"] for tag in removed.data["tags"]], [manual_tag["id"]])
        self.assertEqual(self.tags_by_name(self.personal)["自动标签"]["itemCount"], 0)
        self.assertIn("自动标签", self.tags_by_name(self.personal))

        # 自动打标签建议被接受后，新标签与版本关联、资料标签和数量同步更新。
        suggested = self.upload(
            self.owner, self.personal, "建议打标.txt", "关键词：建议新标签\n正文内容", auto_tag=True,
        )
        suggestion = suggested["classification"]["suggestions"][0]
        accepted = self.owner.post(
            f"/api/v1/uploads/{suggested['uploadId']}/suggestions/{suggestion['id']}", {"accept": True},
        )
        self.assertEqual(accepted.status, 200, accepted.body)
        self.assertEqual(accepted.data["tags"], ["建议新标签"])
        new_tag = self.tags_by_name(self.personal)["建议新标签"]
        self.assertEqual(new_tag["itemCount"], 1)
        listed = {item["id"]: item for item in self.list_items(self.personal)["items"]}
        self.assertEqual([tag["id"] for tag in listed[suggested["itemId"]]["tags"]], [new_tag["id"]])


if __name__ == "__main__":
    unittest.main()
