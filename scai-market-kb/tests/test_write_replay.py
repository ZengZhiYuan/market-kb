"""02 网页写入请求键重放集成用例。"""

import unittest
from uuid import uuid4

from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available


@unittest.skipUnless(database_available(), SKIP_REASON)
class WriteReplayTests(unittest.TestCase):
    def setUp(self):
        self.app = KbTestApp()
        self.app.start()
        self.addCleanup(self.app.stop)
        self.admin = self.app.admin_client()
        self.park = self.app.space_id("park-p")
        self.app.set_space_roles(self.admin, self.app.admin_user_id, {self.park: "SPACE_ADMIN"})
        self.folders = f"/api/v1/spaces/{self.park}/folders"

    def test_create_folder_replay_returns_same_result(self):
        key = str(uuid4())
        body = {"parentId": None, "title": "演出资料"}
        first = self.admin.idempotent("POST", self.folders, body, key=key)
        self.assertEqual(first.status, 201, first.body)
        second = self.admin.idempotent("POST", self.folders, body, key=key)
        self.assertEqual(second.status, 201, second.body)
        self.assertEqual(second.data["id"], first.data["id"])
        self.assertEqual(second.body["traceId"], first.body["traceId"])
        count = self.app.query(
            "SELECT count(*) FROM audit_event WHERE action='FOLDER_CREATE' AND result='SUCCESS' AND resource_id=%s",
            (first.data["id"],),
        )[0][0]
        self.assertEqual(count, 1)
        total = self.app.query(
            "SELECT count(*) FROM kb_item WHERE space_id=%s AND kind='FOLDER' AND state='ACTIVE'",
            (self.park,),
        )[0][0]
        self.assertEqual(total, 1)

    def test_same_key_with_changed_content_conflicts(self):
        key = str(uuid4())
        first = self.admin.idempotent("POST", self.folders, {"parentId": None, "title": "甲目录"}, key=key)
        self.assertEqual(first.status, 201, first.body)
        changed = self.admin.idempotent("POST", self.folders, {"parentId": None, "title": "乙目录"}, key=key)
        self.assertEqual(changed.status, 409)
        self.assertEqual(changed.error["code"], "IDEMPOTENCY_CONFLICT")
        names = [row[0] for row in self.app.query(
            "SELECT title FROM kb_item WHERE space_id=%s AND kind='FOLDER' AND state='ACTIVE'", (self.park,),
        )]
        self.assertEqual(names, ["甲目录"])

    def test_old_revision_cannot_overwrite_new_data(self):
        created = self.admin.idempotent("POST", self.folders, {"parentId": None, "title": "原名称"})
        self.assertEqual(created.status, 201, created.body)
        folder_id = created.data["id"]
        revision = created.data["revision"]
        rename_body = {"title": "新名称"}
        renamed = self.admin.idempotent(
            "PATCH", f"/api/v1/items/{folder_id}", rename_body, revision=revision, key=str(uuid4()),
        )
        self.assertEqual(renamed.status, 200, renamed.body)
        self.assertEqual(renamed.data["revision"], revision + 1)
        stale = self.admin.idempotent(
            "PATCH", f"/api/v1/items/{folder_id}", {"title": "覆盖名称"}, revision=revision, key=str(uuid4()),
        )
        self.assertEqual(stale.status, 409)
        self.assertEqual(stale.error["code"], "REVISION_CONFLICT")
        title, = self.app.query("SELECT title FROM kb_item WHERE id=%s", (folder_id,))[0]
        self.assertEqual(title, "新名称")

    def test_item_patch_replay_is_single_update(self):
        created = self.admin.idempotent("POST", self.folders, {"parentId": None, "title": "旧名"})
        folder_id = created.data["id"]
        key = str(uuid4())
        body = {"title": "固定名"}
        first = self.admin.idempotent("PATCH", f"/api/v1/items/{folder_id}", body,
                                      revision=created.data["revision"], key=key)
        self.assertEqual(first.status, 200, first.body)
        replay = self.admin.idempotent("PATCH", f"/api/v1/items/{folder_id}", body,
                                       revision=created.data["revision"], key=key)
        self.assertEqual(replay.status, 200, replay.body)
        self.assertEqual(replay.data["revision"], first.data["revision"])
        self.assertEqual(replay.body["traceId"], first.body["traceId"])
        count = self.app.query(
            "SELECT count(*) FROM audit_event WHERE action='ITEM_METADATA_UPDATE' AND result='SUCCESS' AND resource_id=%s",
            (folder_id,),
        )[0][0]
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
