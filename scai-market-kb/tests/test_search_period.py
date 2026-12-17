"""08 按时间范围检索、引用定位与权限回归集成用例。"""

import hashlib
import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.search_terms import terms
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available

SHANGHAI = timezone(timedelta(hours=8))


def shanghai(year, month, day, hour=0, minute=0, second=0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=SHANGHAI)


@unittest.skipUnless(database_available(), SKIP_REASON)
class SearchPeriodTests(unittest.TestCase):
    def setUp(self):
        self.app = KbTestApp()
        self.app.start()
        self.addCleanup(self.app.stop)
        self.admin = self.app.admin_client()
        self.park = self.app.space_id("park-p")
        self.app.set_space_roles(self.admin, self.app.admin_user_id, {self.park: "SPACE_ADMIN"})
        self.day = shanghai(2026, 12, 16)
        self.next_day = shanghai(2026, 12, 17)

    def seed_item(self, title, *, content_at=None, created_at=None, chunks=None, tag=None,
                  body_text="", version_no=1) -> dict:
        item_id = uuid4()
        version_id = uuid4()
        self.app.execute(
            """INSERT INTO kb_item (id,space_id,parent_id,kind,title,name_key,state,access_mode,
                   allow_manual_write,revision,current_version_id)
               VALUES (%s,%s,NULL,'DOCUMENT',%s,%s,'PENDING','INHERIT',true,1,%s)""",
            (str(item_id), self.park, title, f"{title.casefold()}-{item_id.hex}",
             None),
        )
        # 先以 PENDING 插入版本，再补 current_version_id 以满足 ACTIVE 约束。
        self.app.execute(
            """INSERT INTO kb_version (id,item_id,version_no,body_text,content_at,released_at,created_at)
               VALUES (%s,%s,%s,%s,%s,clock_timestamp(),COALESCE(%s,clock_timestamp()))""",
            (str(version_id), str(item_id), version_no, body_text, content_at, created_at),
        )
        self.app.execute(
            "UPDATE kb_item SET state='ACTIVE',current_version_id=%s WHERE id=%s",
            (str(version_id), str(item_id)),
        )
        self.app.execute(
            "UPDATE kb_version SET search_title_terms=to_tsvector('simple',%s) WHERE id=%s",
            (" ".join(terms(title)), str(version_id)),
        )
        for ordinal, (text, page_no, start_ms, end_ms) in enumerate(chunks or []):
            self.app.execute(
                """INSERT INTO kb_search_chunk (version_id,ordinal,text,terms,page_no,start_ms,end_ms)
                   VALUES (%s,%s,%s,to_tsvector('simple',%s),%s,%s,%s)""",
                (str(version_id), ordinal, text, " ".join(terms(text)), page_no, start_ms, end_ms),
            )
        if tag is not None:
            tag_id, = self.app.query(
                """INSERT INTO kb_tag (space_id,name,name_key) VALUES (%s,%s,%s)
                   ON CONFLICT (space_id,name_key) DO UPDATE SET name=EXCLUDED.name RETURNING id""",
                (self.park, tag, tag.casefold()),
            )[0]
            self.app.execute(
                "INSERT INTO kb_version_tag (version_id,tag_id) VALUES (%s,%s)", (str(version_id), str(tag_id)),
            )
        return {"itemId": str(item_id), "versionId": str(version_id)}

    def search(self, client, query="巡游", **extra):
        body = {"q": query, "limit": 100, **extra}
        return client.post("/api/v1/search", body)

    def test_day_boundaries_chinese_title_tag_body_and_fallback_time(self):
        prev_item = self.seed_item("巡游方案 前一日", content_at=shanghai(2026, 12, 15, 23, 59, 59))
        midnight_item = self.seed_item("巡游方案 零点", content_at=self.day)
        last_second_item = self.seed_item("巡游方案 最后一秒", content_at=shanghai(2026, 12, 16, 23, 59, 59))
        next_item = self.seed_item("巡游方案 次日零点", content_at=self.next_day)
        fallback_item = self.seed_item(
            "巡游方案 内容时间缺失", content_at=None, created_at=shanghai(2026, 12, 16, 15, 0, 0),
        )
        tag_item = self.seed_item("普通资料标签命中", content_at=shanghai(2026, 12, 16, 10, 0, 0), tag="巡游专题")
        body_item = self.seed_item(
            "正文命中资料", content_at=shanghai(2026, 12, 16, 12, 0, 0),
            chunks=[("巡游 正文片段", 1, None, None)],
        )
        meeting_item = self.seed_item(
            "会议记录 跨日", content_at=shanghai(2026, 12, 16, 23, 50, 0),
            chunks=[("巡游 会议逐字稿", None, 60000, 65000)],
        )
        same_a = self.seed_item("巡游同名资料", content_at=shanghai(2026, 12, 16, 8, 0, 0))
        same_b = self.seed_item("巡游同名资料", content_at=shanghai(2026, 12, 17, 8, 0, 0))

        response = self.search(self.admin, **{
            "from": shanghai(2026, 12, 16).isoformat(),
            "to": shanghai(2026, 12, 17).isoformat(),
        })
        self.assertEqual(response.status, 200, response.body)
        items = {entry["itemId"]: entry for entry in response.data["items"]}
        expected = {
            midnight_item["itemId"], last_second_item["itemId"], fallback_item["itemId"], tag_item["itemId"],
            body_item["itemId"], meeting_item["itemId"], same_a["itemId"],
        }
        self.assertEqual(set(items), expected)
        self.assertNotIn(prev_item["itemId"], items)
        self.assertNotIn(next_item["itemId"], items)
        self.assertNotIn(same_b["itemId"], items)
        # 同名资料引用分别指向各自版本。
        self.assertEqual(items[same_a["itemId"]]["versionId"], same_a["versionId"])
        self.assertIn(f"versionId={same_a['versionId']}", items[same_a["itemId"]]["citation"]["path"])
        # 正文命中的引用位置：段号、页码、版本。
        body_hit = items[body_item["itemId"]]
        self.assertIn("巡游 正文片段", body_hit["snippet"])
        self.assertEqual(body_hit["versionId"], body_item["versionId"])
        self.assertEqual(body_hit["citation"]["ordinal"], 0)
        self.assertEqual(body_hit["citation"]["page"], 1)
        self.assertIn(f"versionId={body_item['versionId']}", body_hit["citation"]["path"])
        self.assertIn("ordinal=0", body_hit["citation"]["path"])
        self.assertIn("page=1", body_hit["citation"]["path"])
        # 跨日会议的会议时间定位。
        meeting_hit = items[meeting_item["itemId"]]
        self.assertEqual(meeting_hit["citation"]["startMs"], 60000)
        self.assertEqual(meeting_hit["citation"]["endMs"], 65000)
        self.assertIn("startMs=60000", meeting_hit["citation"]["path"])
        # 只有结束日期时，前一天也在范围内，次日零点不含。
        to_only = self.search(self.admin, to=shanghai(2026, 12, 17).isoformat())
        self.assertEqual(to_only.status, 200, to_only.body)
        to_ids = {entry["itemId"] for entry in to_only.data["items"]}
        self.assertEqual(to_ids, expected | {prev_item["itemId"]})
        # 仅开始日期从次日零点起：包含次日零点，不含前一天。
        from_only = self.search(self.admin, **{"from": self.next_day.isoformat()})
        self.assertEqual(from_only.status, 200, from_only.body)
        from_ids = {entry["itemId"] for entry in from_only.data["items"]}
        self.assertIn(next_item["itemId"], from_ids)
        self.assertIn(same_b["itemId"], from_ids)
        self.assertNotIn(midnight_item["itemId"], from_ids)
        self.assertNotIn(prev_item["itemId"], from_ids)
        # 清空日期条件后恢复全部范围。
        cleared = self.search(self.admin)
        cleared_ids = {entry["itemId"] for entry in cleared.data["items"]}
        self.assertIn(prev_item["itemId"], cleared_ids)
        self.assertIn(next_item["itemId"], cleared_ids)
        self.assertIn(same_b["itemId"], cleared_ids)
        # 次日筛选只出现次日内容及对应同名版本。
        next_day = self.search(self.admin, **{
            "from": self.next_day.isoformat(), "to": shanghai(2026, 12, 18).isoformat(),
        })
        next_ids = {entry["itemId"] for entry in next_day.data["items"]}
        self.assertEqual(next_ids, {next_item["itemId"], same_b["itemId"]})
        same_b_hit = next((entry for entry in next_day.data["items"] if entry["itemId"] == same_b["itemId"]), None)
        self.assertEqual(same_b_hit["versionId"], same_b["versionId"])

    def test_cursor_bound_to_applied_period_and_no_duplicates_without_preview(self):
        items = [
            self.seed_item(f"巡游资料 {index}", content_at=shanghai(2026, 12, 16, 1, index, 0))
            for index in range(5)
        ]
        body_item = self.seed_item(
            "正文命中独有", content_at=shanghai(2026, 12, 16, 6, 0, 0),
            chunks=[("巡游 正文片段", 1, None, None)],
        )
        period = {
            "from": shanghai(2026, 12, 16).isoformat(), "to": shanghai(2026, 12, 17).isoformat(),
        }
        first = self.search(self.admin, limit=1, **period)
        self.assertEqual(first.status, 200, first.body)
        self.assertEqual(len(first.data["items"]), 1)
        cursor = first.data["nextCursor"]
        self.assertIsNotNone(cursor)
        # 旧游标配新时间必须拒绝。
        changed = self.search(self.admin, limit=1, cursor=cursor, **{
            "from": shanghai(2026, 12, 17).isoformat(), "to": shanghai(2026, 12, 18).isoformat(),
        })
        self.assertEqual(changed.status, 400)
        self.assertEqual(changed.error["code"], "INVALID_ARGUMENT")
        # 同范围翻页不混入上次结果。
        collected = []
        next_cursor = None
        while True:
            page = self.search(self.admin, limit=2, cursor=next_cursor, **period)
            self.assertEqual(page.status, 200, page.body)
            collected.extend(entry["itemId"] for entry in page.data["items"])
            next_cursor = page.data["nextCursor"]
            if not next_cursor:
                break
        self.assertEqual(len(collected), len(set(collected)))
        self.assertEqual(set(collected), {entry["itemId"] for entry in items} | {body_item["itemId"]})

        # 没有预览模块的账号不返回正文命中，也不展示正文摘录。
        viewer, _ = self.app.create_user(
            self.admin, "no_preview_viewer", "无预览查看者", modules=["browse", "search"],
            roles={self.park: "VIEWER"},
        )
        restricted = self.search(viewer, **period)
        self.assertEqual(restricted.status, 200, restricted.body)
        restricted_ids = {entry["itemId"] for entry in restricted.data["items"]}
        self.assertIn(items[0]["itemId"], restricted_ids)
        self.assertNotIn(body_item["itemId"], restricted_ids)
        for entry in restricted.data["items"]:
            self.assertIsNone(entry["snippet"])

    def test_invalid_range_and_timezone_required(self):
        bad_range = self.search(self.admin, **{
            "from": shanghai(2026, 12, 17).isoformat(), "to": shanghai(2026, 12, 16).isoformat(),
        })
        self.assertEqual(bad_range.status, 400)
        self.assertEqual(bad_range.error["code"], "INVALID_ARGUMENT")
        naive = self.search(self.admin, **{
            "from": "2026-12-16T00:00:00", "to": "2026-12-17T00:00:00",
        })
        self.assertEqual(naive.status, 400)


if __name__ == "__main__":
    unittest.main()
