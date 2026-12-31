"""Agent 固定版本连续阅读：检索分块对照、解析完整性、位置、游标绑定与撤权用例。"""

import hashlib
import io
import json
import os
import secrets
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import UUID, uuid4

from app.document_read import (
    COMPLETE, DOCUMENT_READ_TOOL, NO_TEXT, PARTIAL, UNKNOWN, assemble_blocks, build_locator,
    decode_read_cursor, encode_read_cursor, prepare_body_text, prepare_file_sections, prepare_transcript,
    read_cursor_context,
)
from app.mcp_api import TOOLS
from app.outbox import RetryableTaskError
from app.search_index import CHUNK_LENGTH, CHUNK_STEP, Section, chunks
from app.web_auth import AuthError
from app.workbuddy_auth import SCOPE, WorkBuddyConfig
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available


class SearchChunkComparisonTests(unittest.TestCase):
    def test_search_chunks_overlap_and_merge_whitespace(self):
        original = "开头  保留双空格\n\n" + ("alpha  beta\n\n gamma delta " * 80) + "\n结尾  "
        entries = list(chunks(iter([Section(original)])))
        self.assertGreater(len(entries), 3)
        parts = [entry[0] for entry in entries]
        self.assertEqual(CHUNK_LENGTH, 300)
        self.assertEqual(CHUNK_STEP, 240)
        self.assertEqual(CHUNK_LENGTH - CHUNK_STEP, 60)
        full = [part for part in parts if len(part) == CHUNK_LENGTH]
        self.assertGreaterEqual(len(full), 2)
        for left, right in zip(full, full[1:]):
            self.assertEqual(left[-60:], right[:60])
        # 搜索块已经归并空白且相互重叠，直接拼接会重复并改变原文。
        joined = "".join(parts)
        self.assertNotEqual(joined, original)
        self.assertIn("  ", original)
        self.assertNotIn("  ", joined)
        self.assertNotEqual(joined, " ".join(original.split()))


class DocumentPureTests(unittest.TestCase):
    def test_cursor_is_bound_to_employee_client_item_version_and_rule(self):
        base = dict(
            corp_id=None, user_id=UUID("00000000-0000-0000-0000-000000000001"),
            client_id="wb-client", client_module="workbuddy", client_path="https://kb.test/mcp",
            item_id=UUID("00000000-0000-0000-0000-000000000002"),
            version_id=UUID("00000000-0000-0000-0000-000000000003"), parse_rule="body-text-v1",
        )
        context = read_cursor_context(**base)
        secret = "s" * 24
        token = encode_read_cursor(120, context, secret)
        self.assertEqual(decode_read_cursor(token, context, secret, "trace"), 120)
        variants = [
            {"user_id": UUID("00000000-0000-0000-0000-000000000009")},
            {"client_id": "wb-other"},
            {"client_module": "codex"},
            {"client_path": "https://kb.test/codex/mcp"},
            {"item_id": UUID("00000000-0000-0000-0000-000000000008")},
            {"version_id": UUID("00000000-0000-0000-0000-000000000007")},
            {"parse_rule": "pdf-text-v1"},
        ]
        for change in variants:
            other = read_cursor_context(**{**base, **change})
            with self.assertRaises(AuthError) as caught:
                decode_read_cursor(token, other, secret, "trace")
            self.assertEqual(caught.exception.reason, "DOCUMENT_READ_CURSOR_INVALID")
        with self.assertRaises(AuthError) as caught:
            decode_read_cursor(token, context, "x" * 24, "trace")
        self.assertEqual(caught.exception.reason, "DOCUMENT_READ_CURSOR_INVALID")
        for tampered in (token[:-1] + ("0" if token[-1] != "0" else "1"), token + "x", "", "abc", "a.b"):
            with self.assertRaises(AuthError):
                decode_read_cursor(tampered, context, secret, "trace")

    def test_blocks_preserve_text_and_locate_pages_and_time(self):
        body = "第一段  保留空白\n\n第二段\n"
        blocks, completeness = prepare_body_text(body)
        self.assertEqual(completeness, COMPLETE)
        text, spans = assemble_blocks(blocks)
        self.assertEqual(text, body)
        locator = build_locator(0, len(text), spans, item_id=uuid4(), version_id=uuid4())
        self.assertEqual(locator["offset"], 0)
        self.assertEqual(locator["length"], len(text))
        self.assertIsNone(locator["page"])
        self.assertIsNone(locator["startMs"])
        self.assertEqual(prepare_body_text("  \n\t"), ([], NO_TEXT))

        transcript = [("会议第一段", 0, 1000), ("  \n", 1000, 1500), ("会议第二段", 2000, 3500)]
        blocks, completeness = prepare_transcript(transcript)
        self.assertEqual(completeness, COMPLETE)
        text, spans = assemble_blocks(blocks)
        self.assertEqual(text, "会议第一段\n会议第二段")
        first = build_locator(0, 5, spans, item_id=uuid4(), version_id=uuid4())
        self.assertEqual((first["startMs"], first["endMs"]), (0, 1000))
        self.assertIsNone(first["page"])
        second = build_locator(6, 11, spans, item_id=uuid4(), version_id=uuid4())
        self.assertEqual((second["startMs"], second["endMs"]), (2000, 3500))
        self.assertIn("startMs=2000", second["path"])
        self.assertEqual(prepare_transcript([(" ", 0, 1)]), ([], NO_TEXT))

        pdf_sections = [
            Section("第一页中文\n", page=1), Section("  \n", page=2), Section("第二页中文", page=3),
        ]
        blocks, completeness = prepare_file_sections("application/pdf", pdf_sections)
        self.assertEqual(completeness, PARTIAL)
        self.assertEqual([block.page for block in blocks], [1, 3])
        text, spans = assemble_blocks(blocks)
        self.assertEqual(text, "第一页中文\n第二页中文")
        first_page = build_locator(0, 5, spans, item_id=uuid4(), version_id=uuid4())
        second_page = build_locator(6, 11, spans, item_id=uuid4(), version_id=uuid4())
        cross_page = build_locator(0, 11, spans, item_id=uuid4(), version_id=uuid4())
        self.assertEqual((first_page["page"], first_page["endPage"]), (1, 1))
        self.assertEqual((second_page["page"], second_page["endPage"]), (3, 3))
        self.assertEqual((cross_page["page"], cross_page["endPage"]), (1, 3))
        self.assertIn("page=1", first_page["path"])
        self.assertEqual(prepare_file_sections("application/pdf", [Section(" \n\f", page=1)]), ([], NO_TEXT))

        text_blocks, completeness = prepare_file_sections("text/markdown", [Section("  保留原文\n\n")])
        self.assertEqual(completeness, COMPLETE)
        self.assertEqual(assemble_blocks(text_blocks)[0], "  保留原文\n\n")
        self.assertEqual(prepare_file_sections("text/plain", [Section("")]), ([], NO_TEXT))
        office_blocks, completeness = prepare_file_sections("application/vnd.openxmlformats-officedocument.wordprocessingml.document", [
            Section("Word 第一页", page=1), Section("Word 第二页", page=2),
        ])
        self.assertEqual(completeness, PARTIAL)
        self.assertEqual([block.page for block in office_blocks], [1, 2])


@unittest.skipUnless(database_available(), SKIP_REASON)
class AgentDocumentReadTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(os.environ, {"KB_AGENT_DOCUMENT_READ_PILOT": "true"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = WorkBuddyConfig(
            client_id="wb-document", client_secret="s" * 24,
            redirect_uri="https://client.example/callback", issuer="https://kb.test",
        )
        self.app = KbTestApp(workbuddy=self.config)
        self.app.start()
        self.addCleanup(self.app.stop)
        self.admin = self.app.admin_client()
        self.park = self.app.space_id("park-p")
        self.employee, me = self.app.create_user(
            self.admin, "doc_reader", "文档阅读员工",
            modules=["browse", "search", "preview", "workbuddy", "upload"],
            roles={self.park: "VIEWER"},
        )
        self.user_id = me["userId"]
        self.other, other_me = self.app.create_user(
            self.admin, "doc_reader_other", "另一阅读员工",
            modules=["browse", "search", "preview", "workbuddy", "upload"],
            roles={self.park: "VIEWER"},
        )
        self.other_id = other_me["userId"]
        self.token = self.issue_token(self.user_id)
        self.other_token = self.issue_token(self.other_id)
        self.upload_token = self.issue_token(self.user_id, [SCOPE, "knowledge.upload"])
        self.client = self.app.client()

    def issue_token(self, user_id, scopes=(SCOPE,)):
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        self.app.execute(
            """INSERT INTO auth_session (user_id,client_id,client_kind,identity_source,credential_digest,
                   scopes,audience,expires_at)
               VALUES (%s,%s,'MCP','LOCAL',%s,%s,%s,clock_timestamp()+interval '1 hour')""",
            (user_id, self.config.client_id, digest, list(scopes), self.config.audience),
        )
        return token

    def seed_item(self, *, body_text=None, transcript=None, blob=None, title="阅读测试文档"):
        item_id, version_id = uuid4(), uuid4()
        self.app.execute(
            """INSERT INTO kb_item (id,space_id,parent_id,kind,title,name_key,state,access_mode,
                   agent_allowed,allow_manual_write,revision)
               VALUES (%s,%s,NULL,'DOCUMENT',%s,%s,'PENDING','INHERIT',true,true,1)""",
            (str(item_id), self.park, title, f"{title}-{item_id.hex}"),
        )
        blob_id = None
        if blob is not None:
            data, mime = blob
            blob_id = str(uuid4())
            object_key = f"final/test/{blob_id}"
            sha256 = hashlib.sha256(data).hexdigest()
            self.app.storage.write_object(object_key, data)
            self.app.execute(
                """INSERT INTO kb_blob (id,bucket,object_key,sha256,size_bytes,content_type)
                   VALUES (%s,%s,%s,%s,%s,%s)""",
                (blob_id, self.app.storage.bucket, object_key, sha256, len(data), mime),
            )
        self.app.execute(
            """INSERT INTO kb_version (id,item_id,version_no,blob_id,body_text,released_at,content_at)
               VALUES (%s,%s,1,%s,%s,clock_timestamp(),clock_timestamp())""",
            (str(version_id), str(item_id), blob_id, body_text),
        )
        if transcript:
            for index, (start_ms, end_ms, text) in enumerate(transcript):
                self.app.execute(
                    """INSERT INTO kb_transcript_segment (version_id,segment_no,start_ms,end_ms,body_text)
                       VALUES (%s,%s,%s,%s,%s)""",
                    (str(version_id), index, start_ms, end_ms, text),
                )
        self.app.execute(
            "UPDATE kb_item SET state='ACTIVE',current_version_id=%s WHERE id=%s",
            (str(version_id), str(item_id)),
        )
        return str(item_id), str(version_id)

    def add_body_version(self, item_id, body_text, version_no=2):
        version_id = uuid4()
        self.app.execute(
            """INSERT INTO kb_version (id,item_id,version_no,body_text,released_at,content_at)
               VALUES (%s,%s,%s,%s,clock_timestamp(),clock_timestamp())""",
            (str(version_id), item_id, version_no, body_text),
        )
        self.app.execute(
            "UPDATE kb_item SET current_version_id=%s WHERE id=%s", (str(version_id), item_id),
        )
        return str(version_id)

    def rpc(self, token, method, params=None, *, message_id=1):
        message = {"jsonrpc": "2.0", "method": method, "params": params if params is not None else {}}
        if message_id is not None:
            message["id"] = message_id
        return self.client.request(
            "POST", "/mcp", message, headers={"Authorization": f"Bearer {token}"}, send_origin=False,
        )

    def tool_call(self, token, arguments):
        return self.rpc(token, "tools/call", {"name": DOCUMENT_READ_TOOL, "arguments": arguments})

    def payload(self, response):
        self.assertEqual(response.status, 200, response.body)
        result = response.body["result"]
        self.assertFalse(result["isError"], result)
        payload = result["structuredContent"]
        self.assertEqual(json.loads(result["content"][0]["text"]), payload)
        return payload

    def error_payload(self, response):
        self.assertEqual(response.status, 200, response.body)
        result = response["result"] if isinstance(response, dict) else response.body["result"]
        self.assertTrue(result["isError"], result)
        return result["structuredContent"]

    def read_all(self, token, item_id, version_id, *, limit=None, max_pages=50):
        cursor = None
        pages = []
        for _ in range(max_pages):
            arguments = {"item_id": item_id, "version_id": version_id}
            if limit is not None:
                arguments["limit"] = limit
            if cursor is not None:
                arguments["cursor"] = cursor
            page = self.payload(self.tool_call(token, arguments))
            pages.append(page)
            if page["nextCursor"] is None:
                self.assertTrue(page["endOfReadableText"])
                break
            self.assertFalse(page["endOfReadableText"])
            cursor = page["nextCursor"]
        else:
            self.fail("分页超过预期次数")
        return pages, "".join(page["text"] for page in pages)

    def test_pilot_tool_is_hidden_until_enabled(self):
        with patch.dict(os.environ, {"KB_AGENT_DOCUMENT_READ_PILOT": ""}):
            listed = self.rpc(self.token, "tools/list", {})
            self.assertEqual(listed.status, 200, listed.body)
            self.assertEqual({tool["name"] for tool in listed.body["result"]["tools"]}, set(TOOLS))
            unavailable = self.tool_call(self.token, {"item_id": str(uuid4()), "version_id": str(uuid4())})
            self.assertEqual(unavailable.status, 200, unavailable.body)
            self.assertEqual(unavailable.body["error"]["code"], -32602)
            self.assertEqual(unavailable.body["error"]["message"], "Unknown tool")

        listed = self.rpc(self.token, "tools/list", {})
        names = {tool["name"] for tool in listed.body["result"]["tools"]}
        self.assertEqual(names, set(TOOLS) | {DOCUMENT_READ_TOOL})
        tool = next(entry for entry in listed.body["result"]["tools"] if entry["name"] == DOCUMENT_READ_TOOL)
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertFalse(tool["annotations"]["openWorldHint"])
        properties = tool["inputSchema"]["properties"]
        self.assertEqual(set(properties), {"item_id", "version_id", "cursor", "limit"})
        self.assertEqual(properties["limit"]["maximum"], 8000)
        self.assertEqual(properties["limit"]["default"], 4000)
        upload_list = self.rpc(self.upload_token, "tools/list", {})
        self.assertEqual(len(upload_list.body["result"]["tools"]), 12)

    def test_body_text_paging_exact_sample_and_cursor_rejection(self):
        sample = "开头  保留两个空格\n\n" + ("知识库长文本ABC " * 450) + "\n结尾保留  空格\n"
        self.assertGreater(len(sample), 4000)
        item_id, version_id = self.seed_item(body_text=sample, title="长文本")

        first = self.payload(self.tool_call(self.token, {"item_id": item_id, "version_id": version_id}))
        self.assertEqual(len(first["text"]), 4000)
        self.assertEqual(first["completeness"], COMPLETE)
        self.assertFalse(first["endOfReadableText"])
        self.assertEqual(first["locator"]["offset"], 0)
        self.assertEqual(first["locator"]["length"], 4000)
        self.assertEqual(first["locator"]["page"], None)
        self.assertIn(f"/kb/items/{item_id}?versionId={version_id}", first["locator"]["path"])
        self.assertIsInstance(first["nextCursor"], str)
        second = self.payload(self.tool_call(self.token, {
            "item_id": item_id, "version_id": version_id, "cursor": first["nextCursor"],
        }))
        self.assertEqual(second["locator"]["offset"], 4000)
        self.assertEqual(first["text"] + second["text"], sample)
        self.assertTrue(second["endOfReadableText"])
        self.assertIsNone(second["nextCursor"])
        self.assertEqual(second["completeness"], COMPLETE)

        page_count = (len(sample) + 6) // 7
        pages, merged = self.read_all(self.token, item_id, version_id, limit=7, max_pages=page_count)
        self.assertEqual(merged, sample)
        self.assertEqual(len(pages), page_count)
        position = 0
        for page in pages:
            self.assertEqual(page["completeness"], COMPLETE)
            self.assertEqual(page["locator"]["offset"], position)
            self.assertEqual(page["locator"]["endOffset"], position + len(page["text"]))
            position += len(page["text"])
        whole = self.payload(self.tool_call(self.token, {
            "item_id": item_id, "version_id": version_id, "limit": 8000,
        }))
        self.assertEqual(whole["text"], sample)
        self.assertTrue(whole["endOfReadableText"])
        self.assertIsNone(whole["nextCursor"])

        for invalid_limit in (0, 8001, -1):
            invalid = self.tool_call(self.token, {
                "item_id": item_id, "version_id": version_id, "limit": invalid_limit,
            })
            self.assertEqual(invalid.status, 200, invalid.body)
            self.assertEqual(invalid.body["error"]["code"], -32602)

        cursor = first["nextCursor"]
        tampered = cursor[:-1] + ("0" if cursor[-1] != "0" else "1")
        tampered_error = self.error_payload(self.tool_call(self.token, {
            "item_id": item_id, "version_id": version_id, "cursor": tampered,
        }))
        self.assertEqual(tampered_error["code"], "INVALID_ARGUMENT")
        cross_account = self.error_payload(self.tool_call(self.other_token, {
            "item_id": item_id, "version_id": version_id, "cursor": cursor,
        }))
        self.assertEqual(cross_account["code"], "INVALID_ARGUMENT")

        second_version = self.add_body_version(item_id, "第二个版本正文", version_no=2)
        cross_version = self.error_payload(self.tool_call(self.token, {
            "item_id": item_id, "version_id": second_version, "cursor": cursor,
        }))
        self.assertEqual(cross_version["code"], "INVALID_ARGUMENT")

        preview_page = self.payload(self.tool_call(self.token, {
            "item_id": item_id, "version_id": version_id, "limit": 20, "cursor": cursor,
        }))
        self.assertEqual(len(preview_page["text"]), 20)
        # 下一页前撤掉预览模块：旧游标立即被拒绝。
        self.app.set_modules(
            self.admin, self.user_id, ["browse", "search", "workbuddy", "upload"],
        )
        denied = self.error_payload(self.tool_call(self.token, {
            "item_id": item_id, "version_id": version_id, "cursor": cursor,
        }))
        self.assertEqual(denied["code"], "MODULE_FORBIDDEN")
        # 撤掉客户端模块后请求在入口即被拒绝。
        self.app.set_modules(
            self.admin, self.user_id, ["browse", "search", "preview", "upload"],
        )
        blocked = self.rpc(self.token, "tools/list", {})
        self.assertEqual(blocked.status, 403, blocked.body)
        self.assertEqual(blocked.body["error"], "insufficient_scope")

    def test_plain_text_pdf_office_scanned_and_unavailable_sources(self):
        text_content = "文本文件内容  \n\n第二段保留  空格\n"
        text_item, text_version = self.seed_item(
            blob=(text_content.encode("utf-8"), "text/plain"), title="纯文本",
        )
        pages, merged = self.read_all(self.token, text_item, text_version, limit=5)
        self.assertEqual(merged, text_content)
        self.assertEqual(pages[0]["completeness"], COMPLETE)
        self.assertEqual(pages[0]["locator"]["page"], None)
        self.assertNotIn("final/test", json.dumps(pages, ensure_ascii=False))
        self.assertNotIn(self.app.storage.bucket, json.dumps(pages, ensure_ascii=False))

        pdf_item, pdf_version = self.seed_item(
            blob=(b"%PDF-1.4\nfake-pdf-body", "application/pdf"), title="跨页 PDF",
        )
        pdf_sections = [Section("跨页中文", page=1), Section(" \n", page=2), Section("第二页续写", page=3)]
        with patch("app.document_read.extract_file_sections", return_value=pdf_sections) as extractor:
            pdf_pages, pdf_merged = self.read_all(self.token, pdf_item, pdf_version, limit=4)
            self.assertGreaterEqual(extractor.call_count, 2)
        self.assertEqual(pdf_merged, "跨页中文\n第二页续写")
        self.assertTrue(all(page["completeness"] == PARTIAL for page in pdf_pages))
        self.assertEqual({page["locator"]["page"] for page in pdf_pages}, {1, 3})
        self.assertIn("page=1", pdf_pages[0]["locator"]["path"])
        self.assertEqual(pdf_pages[-1]["completeness"], PARTIAL)
        self.assertTrue(pdf_pages[-1]["endOfReadableText"])

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("[Content_Types].xml", "<Types/>")
            archive.writestr("word/document.xml", "<w:document/>")
        office_item, office_version = self.seed_item(
            blob=(buffer.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
            title="Office 文档",
        )
        with patch("app.document_read.extract_file_sections", return_value=[
            Section("Word 第一页", page=1), Section("Word 第二页", page=2),
        ]):
            office_pages, office_merged = self.read_all(self.token, office_item, office_version)
        self.assertEqual(office_merged, "Word 第一页\nWord 第二页")
        self.assertEqual(office_pages[0]["completeness"], PARTIAL)
        self.assertEqual((office_pages[0]["locator"]["page"], office_pages[0]["locator"]["endPage"]), (1, 2))

        scan_item, scan_version = self.seed_item(
            blob=(b"%PDF-1.4\nscan-only", "application/pdf"), title="扫描件",
        )
        with patch("app.document_read.extract_file_sections", return_value=[
            Section("   \n", page=1), Section("", page=2),
        ]):
            scan = self.payload(self.tool_call(self.token, {"item_id": scan_item, "version_id": scan_version}))
        self.assertEqual(scan["text"], "")
        self.assertEqual(scan["completeness"], NO_TEXT)
        self.assertTrue(scan["endOfReadableText"])
        self.assertIsNone(scan["nextCursor"])

        unavailable_item, unavailable_version = self.seed_item(
            blob=(b"%PDF-1.4\nno-extractor", "application/pdf"), title="不可用解析器",
        )
        with patch("app.document_read.extract_file_sections",
                   side_effect=RetryableTaskError("SEARCH_PDFTEXT_NOT_CONFIGURED")):
            unavailable = self.payload(self.tool_call(self.token, {
                "item_id": unavailable_item, "version_id": unavailable_version,
            }))
        self.assertEqual(unavailable["text"], "")
        self.assertEqual(unavailable["completeness"], UNKNOWN)
        self.assertTrue(unavailable["endOfReadableText"])
        self.assertIsNone(unavailable["nextCursor"])

    def test_transcript_time_locators_and_empty_text(self):
        item_id, version_id = self.seed_item(
            transcript=[(0, 1000, "会议第一段"), (1000, 1500, "  \n"), (2000, 3500, "会议第二段")],
            title="会议逐字稿",
        )
        pages, merged = self.read_all(self.token, item_id, version_id, limit=5)
        self.assertEqual(merged, "会议第一段\n会议第二段")
        self.assertTrue(all(page["completeness"] == COMPLETE for page in pages))
        self.assertEqual((pages[0]["locator"]["page"], pages[0]["locator"]["startMs"], pages[0]["locator"]["endMs"]),
                         (None, 0, 1000))
        self.assertEqual((pages[1]["locator"]["startMs"], pages[1]["locator"]["endMs"]), (2000, 3500))
        self.assertIn("startMs=2000", pages[1]["locator"]["path"])

        blank_item, blank_version = self.seed_item(transcript=[(0, 500, "   ")], title="空白逐字稿")
        blank = self.payload(self.tool_call(self.token, {"item_id": blank_item, "version_id": blank_version}))
        self.assertEqual(blank["text"], "")
        self.assertEqual(blank["completeness"], NO_TEXT)
        self.assertTrue(blank["endOfReadableText"])
        self.assertIsNone(blank["nextCursor"])


if __name__ == "__main__":
    unittest.main()
