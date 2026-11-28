import unittest
from uuid import uuid4

from app.item_access import ItemAccess
from app.outbox import enqueue
from app.search import SearchRequest, excerpt, search
from app.search_index import INDEX_CONTENT, index_content, index_title
from app.web_auth import SESSION_COOKIE, AuthError
from app.worker import OutboxWorker
from test_item_access import ItemAccessFixture


class SearchTests(ItemAccessFixture, unittest.TestCase):
    def clean_database(self):
        self.db.execute("DELETE FROM public.kb_search_chunk WHERE version_id IN (SELECT id FROM public.kb_version WHERE item_id=ANY(%s::uuid[]))",
                        (self.items,))
        self.db.execute("DELETE FROM public.kb_transcript_segment WHERE version_id IN (SELECT id FROM public.kb_version WHERE item_id=ANY(%s::uuid[]))",
                        (self.items,))
        super().clean_database()

    def item_with_title(self, title, **options):
        item = self.new_item(**options)
        self.db.execute("UPDATE public.kb_item SET title=%s WHERE id=%s", (title, item))
        return item

    def index_version(self, item, version):
        with self.db.transaction():
            enqueue(self.db, event_type="ITEM_VERSION_STORED", aggregate_id=item, dedupe_key=f"version:{version}",
                    payload={"versionId": str(version)}, trace_id=uuid4().hex)
        worker = OutboxWorker(self.db, {"ITEM_VERSION_STORED": index_title,
                                        INDEX_CONTENT: lambda connection, task: index_content(connection, task, None)})
        while worker.run_once():
            pass
        states = self.db.execute(
            "SELECT state,error_code FROM public.outbox_event WHERE aggregate_id=%s AND payload->>'versionId'=%s ORDER BY event_type",
            (item, str(version)),
        ).fetchall()
        self.assertEqual(states, [("COMPLETED", None), ("COMPLETED", None)])

    def text_version(self, item, body, number=1, *, released=True):
        version = self.version(item, number, released=released)
        self.db.execute("UPDATE public.kb_version SET body_text=%s WHERE id=%s", (body, version))
        self.index_version(item, version)
        return version

    def query(self, actor, q, **filters):
        status, _, result = self.request("POST", "/api/v1/search", cookies={SESSION_COOKIE: actor[0]}, payload={"q": q, **filters})
        self.assertEqual(status, 200, result)
        return result["data"]

    def test_restricted_text_never_matches_or_contributes_to_title_ranking(self):
        older = self.item_with_title("演出调整", mode="PUBLISHED")
        newer = self.item_with_title("演出调整", mode="PUBLISHED")
        private = self.text_version(older, "演出调整 " * 30 + "仅内测运营暗号")
        public = self.text_version(newer, "当天时间")
        self.db.execute("UPDATE public.kb_version SET content_at='2026-01-02T00:00:00Z' WHERE id=%s", (public,))
        self.db.execute("UPDATE public.kb_version SET content_at='2026-01-01T00:00:00Z' WHERE id=%s", (private,))
        for item in (older, newer):
            self.grant(item, "VIEW", user="reader")
            for action in ("VIEW", "PREVIEW"):
                self.grant(item, action, user="manager")
        reader, manager = self.login_as("reader"), self.login_as("manager")
        self.assertEqual(self.query(reader, "内测运营暗号")["items"], [])
        hits = self.query(reader, "演出调整")["items"]
        self.assertEqual([h["itemId"] for h in hits], [str(newer), str(older)])
        self.assertTrue(all(h["snippet"] is None for h in hits))
        self.assertEqual(self.query(manager, "演出调整")["items"][0]["itemId"], str(older))
        self.assertIn("内测运营暗号", self.query(manager, "内测运营暗号")["items"][0]["snippet"])

    def test_permission_filtered_default_version_and_unpublished_chunks(self):
        item = self.item_with_title("票务手册", mode="PUBLISHED")
        old = self.text_version(item, "票务早班")
        new = self.text_version(item, "票务晚班", 2)
        self.text_version(item, "票务特别场", 3, released=False)
        for action in ("VIEW", "PREVIEW"):
            self.grant(item, action, user="reader", version=old)
            self.grant(item, action, user="manager", version=old)
            self.grant(item, action, user="manager", version=new)
        reader, manager = self.login_as("reader"), self.login_as("manager")
        self.assertEqual(self.query(reader, "票务")["items"][0]["versionId"], str(old))
        self.assertEqual(self.query(reader, "晚班")["items"], [])
        self.assertEqual(self.query(manager, "票务")["items"][0]["versionId"], str(new))
        self.assertEqual(self.query(manager, "早班")["items"], [])
        self.assertEqual(self.query(manager, "特别场")["items"], [])

    def test_cursor_reauthorizes_and_excerpts_recheck_active_grants(self):
        first = self.item_with_title("景区动线修订", mode="PUBLISHED")
        last = self.item_with_title("景区动线修订", mode="PUBLISHED")
        versions = [self.text_version(item, "动线修订") for item in (first, last)]
        for item in (first, last):
            for action in ("VIEW", "PREVIEW"):
                self.grant(item, action, user="reader")
        reader, manager = self.login_as("reader"), self.login_as("manager")
        response = self.query(reader, "景区动线", limit=1)
        self.assertTrue(response["nextCursor"])
        tail = next(item for item in (first, last) if str(item) != response["items"][0]["itemId"])
        version = versions[0] if tail == first else versions[1]
        with self.db.transaction():
            access = ItemAccess(self.db, self.corp_id, self.users["reader"], uuid4().hex)
            self.assertEqual(excerpt(access, tail, version, 0)["text"], "动线修订")
        path = f"/api/v1/items/{tail}/versions/{version}/excerpts/0"
        cookies = {SESSION_COOKIE: reader[0]}
        self.assertEqual(self.request("GET", path, cookies=cookies)[0], 200)
        self.db.execute("DELETE FROM public.kb_item_grant WHERE item_id=%s", (tail,))
        self.assertEqual(self.query(reader, "景区动线", limit=1, cursor=response["nextCursor"])["items"], [])
        other = self.request("POST", "/api/v1/search", cookies={SESSION_COOKIE: manager[0]},
                             payload={"q": "景区动线", "cursor": response["nextCursor"]})
        self.assertEqual(other[0], 400)
        with self.db.transaction(), self.assertRaises(AuthError) as denial:
            excerpt(ItemAccess(self.db, self.corp_id, self.users["reader"], uuid4().hex), tail, version, 0)
        self.assertEqual(denial.exception.status, 404)
        self.assertEqual(self.request("GET", path, cookies=cookies)[0], 404)
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.kb_search_chunk WHERE version_id=%s", (version,)).fetchone()[0], 1)

    def test_agent_requires_agent_read_and_locates_meeting_segments(self):
        item = self.item_with_title("运营纪要", kind="MEETING_TRANSCRIPT", mode="PUBLISHED", agent=True)
        version = self.version(item)
        self.db.execute("""INSERT INTO public.kb_transcript_segment (version_id,segment_no,start_ms,end_ms,body_text)
                           VALUES (%s,0,12000,18000,'华东交通对接')""", (version,))
        self.index_version(item, version)
        for user in ("reader", "manager"):
            for action in ("VIEW", "PREVIEW"):
                self.grant(item, action, user=user)
        self.grant(item, "AGENT_READ", user="manager")
        for user, count in (("reader", 0), ("manager", 1)):
            with self.db.transaction():
                access = ItemAccess(self.db, self.corp_id, self.users[user], uuid4().hex)
                result = search(access, SearchRequest(q="交通"), self.config.client_secret, agent=True)["items"]
                self.assertEqual(len(result), count)
                if result:
                    self.assertEqual(result[0]["citation"]["startMs"], 12000)
                    self.assertIn("startMs=12000", result[0]["citation"]["path"])

    def test_filters_are_scoped_to_visible_space_and_content_time(self):
        item = self.item_with_title("ＡＢＣ通知")
        version = self.text_version(item, "跨日期夹具")
        foreign = self.item_with_title("跨日期夹具", space="B")
        self.text_version(foreign, "ＡＢＣ通知")
        self.db.execute("UPDATE public.kb_version SET content_at='2026-02-02T00:00:00Z' WHERE id=%s", (version,))
        reader = self.login_as("reader")
        self.assertEqual(self.query(reader, "abc", spaceIds=[str(self.spaces["B"])])["items"], [])
        self.assertEqual(self.query(reader, "跨日期", to="2026-02-02T00:00:00Z")["items"], [])
        selected = self.query(reader, "abc", **{"from": "2026-02-02T00:00:00Z", "kinds": ["DOCUMENT"]})["items"]
        self.assertEqual([hit["itemId"] for hit in selected], [str(item)])
