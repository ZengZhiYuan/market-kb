import json
import os
import subprocess
import unittest
from http.client import HTTPConnection
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from app.search_terms import terms
from app.web_auth import SESSION_COOKIE, STATE_COOKIE
from test_item_access import ItemAccessFixture


class WebPagesTests(ItemAccessFixture, unittest.TestCase):
    def clean_database(self):
        self.items = [item for (item,) in self.db.execute(
            "SELECT id FROM public.kb_item WHERE space_id=ANY(%s::uuid[])", (list(self.spaces.values()),),
        ).fetchall()]
        self.db.execute("DELETE FROM public.kb_search_chunk WHERE version_id IN (SELECT id FROM public.kb_version WHERE item_id=ANY(%s::uuid[]))",
                        (self.items,))
        super().clean_database()

    def test_shell_has_no_private_content_and_oauth_returns_to_web(self):
        with self.subTest(path="/kb"):
            connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                connection.request("GET", f"/kb/items/{uuid4()}")
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
                page = response.read().decode()
                self.assertIn('/kb/assets/kb.js', page)
                self.assertNotIn('fixture private', page)
            finally:
                connection.close()

        status, headers, _ = self.request("GET", "/auth/dingtalk/login?returnTo=%2Fkb")
        self.assertEqual(status, 302)
        state = parse_qs(urlsplit(headers["Location"]).query)["state"][0]
        cookie = SimpleCookie(headers["Set-Cookie"])[STATE_COOKIE].value
        status, headers, _ = self.callback(state, cookie)
        self.assertEqual((status, headers["Location"]), (303, "/kb"))
        self.assertEqual(self.callback(state, cookie)[0], 400)
        self.assertEqual(self.request("GET", "/auth/dingtalk/login?returnTo=%2Fkb&returnTo=%2Fkb")[0], 400)

    def test_append_action_checks_current_editability_at_catalog_and_upload(self):
        item = self.new_item(mode="PUBLISHED")
        base = self.version(item)
        self.db.execute("UPDATE public.kb_item SET allow_manual_write=true WHERE id=%s", (item,))
        for user in ("reader", "manager"):
            self.grant(item, "VIEW", user=user, version=base)
        path = f"/api/v1/items/{item}"
        reader, _ = self.login_as("reader")
        manager, _ = self.login_as("manager")
        self.assertNotIn("APPEND_VERSION", self.request("GET", path, cookies={SESSION_COOKIE: reader})[2]["data"]["actions"])
        self.assertIn("APPEND_VERSION", self.request("GET", path, cookies={SESSION_COOKIE: manager})[2]["data"]["actions"])
        self.version(item, 2, released=False)
        self.assertNotIn("APPEND_VERSION", self.request("GET", path, cookies={SESSION_COOKIE: manager})[2]["data"]["actions"])

    @unittest.skipUnless(os.environ.get("KB_BROWSER_BINARY"), "set KB_BROWSER_BINARY for the Chromium fixture")
    def test_browser_directory_preview_admin_and_session(self):
        title = "浏览器夹具 <资料>"
        meeting_title = "会议筛选夹具"
        item = self.new_item()
        previous = self.version(item)
        version = self.version(item, 2)
        self.db.execute("UPDATE public.kb_version SET body_text='fixture previous version' WHERE id=%s", (previous,))
        self.db.execute("UPDATE public.kb_item SET title=%s, name_key='0-browser-item', allow_manual_write=true WHERE id=%s",
                        (title, item))
        self.db.execute("UPDATE public.kb_version SET search_title_terms=to_tsvector('simple',%s) WHERE id=%s",
                        (" ".join(terms(title)), version))
        self.db.execute("INSERT INTO public.kb_search_chunk (version_id,ordinal,text,terms) VALUES (%s,0,%s,to_tsvector('simple',%s))",
                        (version, "fixture private body", " ".join(terms("fixture private body"))))
        self.db.execute(
            """
            INSERT INTO public.kb_item (space_id, kind, title, name_key, state)
            SELECT %s, 'FOLDER', '分页夹具 ' || number, 'a-page-fixture-' || number, 'ACTIVE'
            FROM generate_series(1, 50) AS series(number)
            """,
            (self.spaces["A"],),
        )
        meeting = self.new_item(kind="MEETING_MINUTES")
        meeting_version = self.version(meeting)
        self.db.execute("UPDATE public.kb_item SET title=%s, name_key='z-browser-meeting' WHERE id=%s", (meeting_title, meeting))
        self.db.execute("UPDATE public.kb_version SET search_title_terms=to_tsvector('simple',%s) WHERE id=%s",
                        (" ".join(terms("private")), meeting_version))
        move_target = self.new_item(kind="FOLDER")
        move_folder = self.new_item(kind="FOLDER")
        for folder, label in ((move_target, "1 归档目的地"), (move_folder, "2 目录整理夹具")):
            self.db.execute("UPDATE public.kb_item SET title=%s,name_key=%s,allow_manual_write=true WHERE id=%s",
                            (label, label, folder))
        batch_file = self.new_item()
        batch_folder = self.new_item(kind="FOLDER")
        batch_conflict = self.new_item(parent=move_target)
        for entry, label in ((batch_file, "0a 批量资料"), (batch_folder, "0b 批量文件夹"), (batch_conflict, "0a 批量资料")):
            self.db.execute("UPDATE public.kb_item SET title=%s,name_key=%s,allow_manual_write=true WHERE id=%s",
                            (label, label, entry))
        self.version(batch_file)
        self.version(batch_conflict)
        park_folder = self.new_item(space="B", kind="FOLDER")
        self.db.execute("UPDATE public.kb_item SET title='B 景区浏览器目录' WHERE id=%s", (park_folder,))
        self.db.execute("INSERT INTO public.kb_space_role (space_id,user_id,role) VALUES (%s,%s,'VIEWER')",
                        (self.spaces["B"], self.users["manager"]))
        reader, _ = self.login_as("reader")
        manager, _ = self.login_as("manager")
        command = subprocess.run(
            ["node", str(Path(__file__).with_name("web_pages_browser.mjs"))],
            input=json.dumps({"origin": f"http://127.0.0.1:{self.port}", "title": title, "meetingTitle": meeting_title,
                              "item": str(item), "version": str(version), "otherSpace": str(self.spaces["B"]),
                              "moveTarget": str(move_target), "moveFolder": str(move_folder),
                              "batchFile": str(batch_file), "batchFolder": str(batch_folder),
                              "reader": reader, "manager": manager}),
            text=True, encoding="utf-8", capture_output=True, timeout=55, check=False,
        )
        self.assertEqual(command.returncode, 0, command.stderr)
