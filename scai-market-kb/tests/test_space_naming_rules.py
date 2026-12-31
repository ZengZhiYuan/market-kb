"""无数据库的命名模板回归用例（TemplateTests）。"""

import asyncio
import hashlib
import json
import os
import unittest
from datetime import datetime, timezone
from unittest import mock
from uuid import UUID, uuid4

import app.naming_extraction as naming_extraction
from app.naming_rules import (
    active_rule, normalize_field_rules, render_name, render_stem, rule_data, source_from_description,
    template_fields, template_parts, validate_values,
)
from app.upload_classification import classify
from app.upload_worker import verify_upload
from app.web_auth import AuthError
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available

TRACE = "0123456789abcdef0123456789abcdef"
SPACE = UUID("00000000-0000-4000-8000-000000000001")


class TemplateTests(unittest.TestCase):
    def assertInvalid(self, reason, function, *args, **kwargs):
        with self.assertRaises(AuthError) as captured:
            function(*args, **kwargs)
        self.assertEqual(captured.exception.status, 400)
        self.assertEqual(captured.exception.reason, reason)
        return captured.exception

    def test_template_parts_and_fields(self):
        parts = template_parts("{原名}_{日期}-{活动}", TRACE)
        self.assertEqual(template_fields(parts), ["原名", "日期", "活动"])
        self.assertEqual(template_fields(template_parts("{活动}-{活动}", TRACE)), ["活动"])
        # 服务端语法中双花括号为字面量，不构成字段。
        self.assertEqual(template_fields(template_parts("{{活动}}-{日期}", TRACE)), ["日期"])
        self.assertEqual(template_parts("{活动}", TRACE), [("", "活动", "", None)])

    def test_template_rejects_invalid_patterns(self):
        self.assertInvalid("NAMING_PATTERN_INVALID", template_parts, "", TRACE)
        self.assertInvalid("NAMING_PATTERN_INVALID", template_parts, "x" * 161, TRACE)
        self.assertInvalid("NAMING_PATTERN_INVALID", template_parts, "{活动}/{日期}", TRACE)
        self.assertInvalid("NAMING_PATTERN_INVALID", template_parts, "活动:日期", TRACE)
        self.assertInvalid("NAMING_PATTERN_INVALID", template_parts, "{活动", TRACE)
        self.assertInvalid("NAMING_FIELD_INVALID", template_parts, "{活动!r}", TRACE)
        self.assertInvalid("NAMING_FIELD_INVALID", template_parts, "{ 活动 }", TRACE)
        self.assertInvalid("NAMING_FIELD_INVALID", template_parts, "{a.b}", TRACE)
        self.assertInvalid("NAMING_FIELD_INVALID", template_parts, "{" + "字" * 49 + "}", TRACE)

    def test_normalize_field_rules_defaults_and_explicit_config(self):
        rules = normalize_field_rules(["原名", "活动", "地点"], {}, TRACE)
        self.assertEqual(rules["原名"]["mode"], "system")
        self.assertEqual(rules["活动"], {"mode": "manual", "description": "", "required": True})
        rules = normalize_field_rules(["日期", "活动"], {
            "日期": {"mode": "system", "systemSource": "上传人", "description": "上传人"},
            "活动": {"mode": "agent", "description": "从正文提取活动名称", "required": False},
        }, TRACE)
        self.assertEqual(rules["日期"]["systemSource"], "上传人")
        self.assertEqual(rules["活动"]["mode"], "agent")
        self.assertFalse(rules["活动"]["required"])

    def test_normalize_field_rules_rejects_invalid_config(self):
        self.assertInvalid("NAMING_FIELD_UNKNOWN", normalize_field_rules, ["活动"], {"地点": {"mode": "manual"}}, TRACE)
        self.assertInvalid(
            "NAMING_FIELD_RULE_INVALID", normalize_field_rules, ["活动"],
            {"活动": {"mode": "unknown"}}, TRACE,
        )
        self.assertInvalid(
            "NAMING_FIELD_MODE_INVALID", normalize_field_rules, ["活动"],
            {"活动": {"mode": "system"}}, TRACE,
        )
        self.assertInvalid(
            "NAMING_FIELD_MODE_INVALID", normalize_field_rules, ["活动"],
            {"活动": {"mode": "manual", "systemSource": "日期"}}, TRACE,
        )
        self.assertInvalid(
            "NAMING_DESCRIPTION_REQUIRED", normalize_field_rules, ["活动"],
            {"活动": {"mode": "agent", "description": "   "}}, TRACE,
        )
        self.assertInvalid(
            "NAMING_DESCRIPTION_INVALID", normalize_field_rules, ["活动"],
            {"活动": {"mode": "manual", "description": "含\x00控制字符"}}, TRACE,
        )

    def test_validate_values(self):
        validate_values({"活动": "春日巡游", "地点": "宋城景区"}, {"活动", "地点"}, TRACE)
        self.assertInvalid("NAMING_FIELD_UNKNOWN", validate_values, {"未知": "x"}, {"活动"}, TRACE)
        self.assertInvalid("NAMING_VALUE_INVALID", validate_values, {"活动": ""}, {"活动"}, TRACE)
        self.assertInvalid("NAMING_VALUE_INVALID", validate_values, {"活动": "   "}, {"活动"}, TRACE)
        self.assertInvalid("NAMING_VALUE_INVALID", validate_values, {"活动": "a" * 256}, {"活动"}, TRACE)
        self.assertInvalid("NAMING_VALUE_INVALID", validate_values, {"活动": "a/b"}, {"活动"}, TRACE)
        self.assertInvalid("NAMING_VALUE_INVALID", validate_values, {"活动": "换\n行"}, {"活动"}, TRACE)

    def test_render_stem_removes_unmatched_brackets_and_separators(self):
        parts = template_parts("({活动})-{日期}", TRACE)
        self.assertEqual(render_stem(parts, {"日期": "2026-12-16"}), "2026-12-16")
        self.assertEqual(render_stem(parts, {"活动": "巡游", "日期": "2026-12-16"}), "(巡游)-2026-12-16")
        parts = template_parts("{日期}-{活动}", TRACE)
        self.assertEqual(render_stem(parts, {"日期": "2026-12-16"}), "2026-12-16")
        parts = template_parts("{活动}-{日期}", TRACE)
        self.assertEqual(render_stem(parts, {"日期": "2026-12-16"}), "2026-12-16")

    def test_render_name_builds_title_and_preserves_suffix(self):
        now = datetime(2026, 12, 15, 17, 30, tzinfo=timezone.utc)  # 东八区 2026-12-16
        title = render_name(
            "{日期}-{活动}", {"活动": "默认活动"}, {}, file_name="春季方案.docx", space_name="景区 P",
            employee="张三", now=now, trace=TRACE,
        )
        self.assertEqual(title, "2026-12-16-默认活动.docx")
        title = render_name(
            "{上传人}_{原名}_{日期}", {}, {}, file_name="春季方案 v2.docx", space_name="景区 P",
            employee="张三", now=now, trace=TRACE,
        )
        self.assertEqual(title, "张三_春季方案 v2_2026-12-16.docx")
        title = render_name(
            "{日期}", {}, {}, file_name="原始.DOCX", space_name="景区 P", employee="张三", now=now, trace=TRACE,
            field_rules={"日期": {"mode": "system", "systemSource": "空间", "description": ""}},
        )
        self.assertEqual(title, "景区 P.DOCX")

    def test_render_name_validation_errors(self):
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        kwargs = dict(file_name="方案.docx", space_name="景区 P", employee="张三", now=now, trace=TRACE)
        self.assertInvalid("NAMING_FIELD_REQUIRED", render_name, "{日期}-{活动}", {}, {}, **kwargs)
        self.assertInvalid("NAMING_FIELD_UNKNOWN", render_name, "{日期}", {"未知": "值"}, {}, **kwargs)
        self.assertInvalid("NAMING_PATTERN_INVALID", render_name, "", {}, {}, **kwargs)
        self.assertInvalid("UPLOAD_FILENAME_INVALID", render_name, "{日期}", {}, {}, **{**kwargs, "file_name": "a/b.docx"})

    def test_rule_data_hides_system_fields_from_inputs(self):
        data = rule_data(
            SPACE, "{日期}-{活动}", {"活动": "默认"}, 3, TRACE,
            {"活动": {"mode": "manual", "description": "", "required": True}},
        )
        self.assertEqual(data["spaceId"], str(SPACE))
        self.assertEqual(data["fields"], ["活动"])
        self.assertEqual(data["fieldRules"]["日期"]["mode"], "system")
        self.assertEqual(data["revision"], 3)
        self.assertInvalid("NAMING_FIELD_UNKNOWN", rule_data, SPACE, "{日期}-{活动}", {"日期": "2026-01-01"}, 1, TRACE, {})

    def test_active_rule_merges_library_and_overrides(self):
        settings = {
            "spaceId": str(SPACE),
            "pattern": "{活动}-{日期}",
            "revision": 5,
            "fieldLibrary": {
                "活动": {"mode": "manual", "description": "", "required": True, "defaultValue": "默认"},
                "日期": {"mode": "system", "description": "", "required": True, "defaultValue": None},
                "未使用": {"mode": "manual", "description": "", "required": True, "defaultValue": "x"},
            },
        }
        rule = active_rule(settings, "{活动}-{日期}", TRACE)
        self.assertEqual(rule["pattern"], "{活动}-{日期}")
        self.assertEqual(rule["defaults"], {"活动": "默认"})
        self.assertEqual(rule["fields"], ["活动"])
        self.assertNotIn("未使用", rule["fieldRules"])
        override = active_rule(settings, "{活动}-{地点}", TRACE, {"地点": "杭州"},
                               {"地点": {"mode": "manual", "description": "", "required": True}})
        self.assertEqual(override["defaults"], {"地点": "杭州"})
        self.assertEqual(override["fields"], ["活动", "地点"])

    def test_source_from_description(self):
        prior = {"mode": "system", "systemSource": "日期", "description": "使用上传日期，格式为年-月-日。"}
        self.assertEqual(source_from_description("使用上传日期，格式为年-月-日。", prior, "日期", TRACE), "日期")
        self.assertEqual(source_from_description("使用上传人的姓名", {}, None, TRACE), "上传人")
        self.assertEqual(source_from_description("使用原文件名", {}, "日期", TRACE), "原名")
        self.assertInvalid("NAMING_SYSTEM_DESCRIPTION_UNCLEAR", source_from_description, "随意的描述", {}, None, TRACE)
        self.assertInvalid("NAMING_SYSTEM_DESCRIPTION_UNCLEAR", source_from_description, "使用上传日期和上传人", {}, None, TRACE)


class _FakeHeaders:
    def __init__(self, values):
        self.values = {key.lower(): list(value) if isinstance(value, list) else [value] for key, value in values.items()}

    def getlist(self, name):
        return self.values.get(name.lower(), [])

    def get(self, name, default=None):
        values = self.getlist(name)
        return values[0] if values else default

    def __contains__(self, name):
        return bool(self.getlist(name))


class _FakeRequest:
    def __init__(self, headers, chunks):
        self.headers = _FakeHeaders(headers)
        self.chunks = chunks

    async def stream(self):
        for chunk in self.chunks:
            yield chunk


class ExtractionBoundaryTests(unittest.TestCase):
    def assertFailure(self, status, code, function, *args):
        with self.assertRaises(AuthError) as captured:
            function(*args)
        self.assertEqual(captured.exception.status, status)
        self.assertEqual(captured.exception.code, code)
        return captured.exception

    def test_file_and_metadata_size_boundaries(self):
        self.assertEqual(naming_extraction.MAX_FILE_BYTES, 16 * 1024 * 1024)
        self.assertEqual(naming_extraction.MAX_METADATA_BYTES, 512 * 1024)
        self.assertEqual(naming_extraction.MAX_CONTENT_CHARS, 120_000)
        self.assertEqual(naming_extraction.MAX_RESPONSE_BYTES, 128 * 1024)
        metadata = json.dumps({"fileName": "sample.txt"}).encode("utf-8")
        body = metadata + b"hello"
        headers = {
            "Content-Type": "application/octet-stream",
            "X-Naming-Metadata-Length": str(len(metadata)),
            "Content-Length": str(len(body)),
        }
        parsed, data = asyncio.run(naming_extraction.read_file_request(
            _FakeRequest(headers, [body]), TRACE,
        ))
        self.assertEqual(parsed.fileName, "sample.txt")
        self.assertEqual(bytes(data), b"hello")

        too_large_metadata = {**headers, "X-Naming-Metadata-Length": str(512 * 1024 + 1)}
        self.assertFailure(400, "INVALID_ARGUMENT", lambda: asyncio.run(
            naming_extraction.read_file_request(_FakeRequest(too_large_metadata, [body]), TRACE),
        ))
        too_large_file = {
            **headers, "Content-Length": str(len(metadata) + 16 * 1024 * 1024 + 1),
        }
        self.assertFailure(413, "NAMING_EXTRACTION_FILE_TOO_LARGE", lambda: asyncio.run(
            naming_extraction.read_file_request(_FakeRequest(too_large_file, [body]), TRACE),
        ))
        streamed = {
            "Content-Type": "application/octet-stream",
            "X-Naming-Metadata-Length": str(len(metadata)),
        }
        limit = len(metadata) + 16 * 1024 * 1024
        first_chunk = metadata + b"a" * 16 * 1024 * 1024
        self.assertEqual(len(first_chunk), limit)
        self.assertFailure(413, "NAMING_EXTRACTION_FILE_TOO_LARGE", lambda: asyncio.run(
            naming_extraction.read_file_request(_FakeRequest(streamed, [first_chunk, b"x"]), TRACE),
        ))
        wrong_type = {**headers, "Content-Type": "text/plain"}
        self.assertFailure(415, "NAMING_EXTRACTION_CONTENT_TYPE", lambda: asyncio.run(
            naming_extraction.read_file_request(_FakeRequest(wrong_type, [body]), TRACE),
        ))
        bad_length = {**headers, "X-Naming-Metadata-Length": "abc"}
        self.assertFailure(400, "INVALID_ARGUMENT", lambda: asyncio.run(
            naming_extraction.read_file_request(_FakeRequest(bad_length, [body]), TRACE),
        ))
        incomplete = {**headers, "X-Naming-Metadata-Length": str(len(body))}
        self.assertFailure(400, "INVALID_ARGUMENT", lambda: asyncio.run(
            naming_extraction.read_file_request(_FakeRequest(incomplete, [body]), TRACE),
        ))

    def test_document_text_character_limit(self):
        text = "a" * 120_000
        self.assertEqual(len(naming_extraction.document_text("a.txt", text.encode(), TRACE)), 120_000)
        error = self.assertFailure(
            413, "NAMING_EXTRACTION_TEXT_TOO_LONG", naming_extraction.document_text,
            "a.txt", ("a" * 120_001).encode(), TRACE,
        )
        self.assertEqual(error.status, 413)
        self.assertFailure(
            400, "INVALID_ARGUMENT", naming_extraction.document_text, "a.txt", b"has\x00nul", TRACE,
        )

    def test_agent_response_boundary_and_configuration(self):
        fields = {"活动": {"description": "提取活动名称", "required": True}}
        base = json.dumps({"values": {"活动": "巡游"}}, ensure_ascii=False).encode("utf-8")

        class Response:
            def __init__(self, body):
                self.body = body
                self.status = 200

            def read(self, amount):
                return self.body[:amount]

        class Connection:
            body = b""

            def __init__(self, *args, **kwargs):
                pass

            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                return Response(self.body)

            def close(self):
                pass

        previous = os.environ.get("KB_NAMING_AGENT_URL")
        os.environ["KB_NAMING_AGENT_URL"] = "https://agent.example/extract"
        try:
            with mock.patch.object(naming_extraction.http.client, "HTTPSConnection", Connection):
                Connection.body = b" " * (128 * 1024 - len(base)) + base
                result = naming_extraction.request_agent("正文", fields, TRACE)
                self.assertEqual(result, {"values": {"活动": "巡游"}, "missing": []})
                Connection.body = b" " * (128 * 1024) + base
                self.assertFailure(
                    502, "NAMING_AGENT_RESPONSE_TOO_LARGE", naming_extraction.request_agent,
                    "正文", fields, TRACE,
                )
                Connection.body = '{"values": {"未知字段": "x"}}'.encode("utf-8")
                self.assertFailure(
                    502, "NAMING_AGENT_RESPONSE_INVALID", naming_extraction.request_agent,
                    "正文", fields, TRACE,
                )
            os.environ.pop("KB_NAMING_AGENT_URL", None)
            self.assertFailure(
                503, "NAMING_AGENT_NOT_CONFIGURED", naming_extraction.request_agent,
                "正文", fields, TRACE,
            )
        finally:
            if previous is None:
                os.environ.pop("KB_NAMING_AGENT_URL", None)
            else:
                os.environ["KB_NAMING_AGENT_URL"] = previous


@unittest.skipUnless(database_available(), SKIP_REASON)
class TagSuggestionTests(unittest.TestCase):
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
        self.handlers = {
            "UPLOAD_VERIFY": lambda connection, task: verify_upload(connection, task, self.app.storage),
            "CLASSIFY_UPLOAD": lambda connection, task: classify(connection, task, self.app.storage),
        }

    def upload_with_suggestions(self, client, name, content: str):
        data = content.encode("utf-8")
        body = {
            "spaceId": self.park, "parentId": None, "fileName": name, "contentType": "text/plain",
            "sizeBytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        }
        initiated = client.idempotent("POST", "/api/v1/uploads", body, key=str(uuid4()))
        self.assertEqual(initiated.status, 201, initiated.body)
        upload_id = initiated.data["uploadId"]
        self.app.storage.write_staging(f"staging/uploads/{upload_id}", data)
        completed = client.idempotent(
            "POST", f"/api/v1/uploads/{upload_id}/complete", {"parts": []}, key=str(uuid4()),
        )
        self.assertEqual(completed.status, 202, completed.body)
        self.app.run_worker(self.handlers, max_steps=50)
        status = client.get(f"/api/v1/uploads/{upload_id}")
        self.assertEqual(status.data["state"], "COMPLETED", status.body)
        return upload_id, status.data

    def test_uploader_accepts_and_rejects_and_non_uploader_cannot_decide(self):
        uploader, _ = self.app.create_user(
            self.admin, "tag_uploader", "标签上传人",
            modules=["browse", "preview", "download", "upload", "create_tag"],
            roles={self.park: "SPACE_ADMIN"},
        )
        upload_id, data = self.upload_with_suggestions(uploader, "tag.txt", "关键词：巡游、春日\n正文内容")
        suggestions = {entry["name"]: entry["id"] for entry in data["classification"]["suggestions"]}
        self.assertEqual(set(suggestions), {"巡游", "春日"})
        accepted = uploader.post(
            f"/api/v1/uploads/{upload_id}/suggestions/{suggestions['巡游']}", {"accept": True},
        )
        self.assertEqual(accepted.status, 200, accepted.body)
        self.assertEqual(accepted.data["tags"], ["巡游"])
        rejected = uploader.post(
            f"/api/v1/uploads/{upload_id}/suggestions/{suggestions['春日']}", {"accept": False},
        )
        self.assertEqual(rejected.status, 200, rejected.body)
        self.assertEqual(rejected.data["tags"], ["巡游"])
        decisions = dict(self.app.query(
            """SELECT name, decision FROM kb_tag_suggestion WHERE version_id=%s""", (data["versionId"],),
        ))
        self.assertEqual(decisions, {"巡游": True, "春日": False})
        tags = [row[0] for row in self.app.query(
            "SELECT name FROM kb_tag WHERE space_id=%s ORDER BY name_key", (self.park,),
        )]
        self.assertEqual(tags, ["巡游"])

        # 非上传人即使有空间管理权与 create_tag 也不能代为确认。
        other, _ = self.app.create_user(
            self.admin, "tag_other", "代操作员工",
            modules=["browse", "preview", "download", "upload", "create_tag"],
            roles={self.park: "SPACE_ADMIN"},
        )
        upload2, data2 = self.upload_with_suggestions(uploader, "tag2.txt", "关键词：独占标签\n正文内容")
        suggestion2 = data2["classification"]["suggestions"][0]["id"]
        denied = other.post(
            f"/api/v1/uploads/{upload2}/suggestions/{suggestion2}", {"accept": True},
        )
        self.assertEqual(denied.status, 404, denied.body)
        self.assertEqual(denied.error["code"], "RESOURCE_NOT_FOUND")
        decision2 = self.app.query(
            "SELECT decision FROM kb_tag_suggestion WHERE id=%s", (suggestion2,),
        )[0][0]
        self.assertIsNone(decision2)
        # 上传人本人可以确认。
        allowed = uploader.post(
            f"/api/v1/uploads/{upload2}/suggestions/{suggestion2}", {"accept": True},
        )
        self.assertEqual(allowed.status, 200, allowed.body)

    def test_accept_requires_create_tag_permission_and_delete_keeps_other_space_tags(self):
        uploader, _ = self.app.create_user(
            self.admin, "tag_without_permission", "无建标签权限",
            modules=["browse", "preview", "download", "upload"],
            roles={self.park: "SPACE_ADMIN"},
        )
        upload_id, data = self.upload_with_suggestions(uploader, "tag3.txt", "关键词：权限标签\n正文内容")
        suggestion = data["classification"]["suggestions"][0]
        self.assertEqual(suggestion["name"], "权限标签")
        forbidden = uploader.post(
            f"/api/v1/uploads/{upload_id}/suggestions/{suggestion['id']}", {"accept": True},
        )
        self.assertEqual(forbidden.status, 403, forbidden.body)
        self.assertEqual(forbidden.error["code"], "MODULE_FORBIDDEN")
        self.assertIn("暂无此权限", forbidden.error["message"])
        decision = self.app.query(
            "SELECT decision FROM kb_tag_suggestion WHERE id=%s", (suggestion["id"],),
        )[0][0]
        self.assertIsNone(decision)
        # 拒绝不要求新增标签权限。
        rejected = uploader.post(
            f"/api/v1/uploads/{upload_id}/suggestions/{suggestion['id']}", {"accept": False},
        )
        self.assertEqual(rejected.status, 200, rejected.body)

        # 删除本空间同名标签不影响其他空间标签。
        manager, _ = self.app.create_user(
            self.admin, "tag_manager", "标签管理员",
            modules=["browse", "preview", "download", "upload", "create_tag"],
            roles={self.park: "SPACE_ADMIN"},
        )
        upload2, data2 = self.upload_with_suggestions(manager, "tag4.txt", "关键词：同名标签\n正文内容")
        suggestion2 = data2["classification"]["suggestions"][0]["id"]
        accepted = manager.post(
            f"/api/v1/uploads/{upload2}/suggestions/{suggestion2}", {"accept": True},
        )
        self.assertEqual(accepted.status, 200, accepted.body)
        park_tag, = self.app.query(
            "SELECT id FROM kb_tag WHERE space_id=%s AND name_key='同名标签'", (self.park,),
        )[0]
        group_tag, = self.app.query(
            """INSERT INTO kb_tag (space_id,name,name_key) VALUES (%s,'同名标签','同名标签')
               ON CONFLICT (space_id,name_key) DO UPDATE SET name=EXCLUDED.name RETURNING id""",
            (self.group,),
        )[0]
        removed = manager.delete(f"/api/v1/spaces/{self.park}/tags/{park_tag}")
        self.assertEqual(removed.status, 200, removed.body)
        self.assertGreaterEqual(removed.data["versionsDetached"], 1)
        self.assertEqual(self.app.query(
            "SELECT count(*) FROM kb_tag WHERE id=%s", (park_tag,),
        )[0][0], 0)
        remaining = self.app.query("SELECT id, space_id FROM kb_tag WHERE id=%s", (group_tag,))[0]
        self.assertEqual(str(remaining[1]), self.group)
        self.assertEqual(self.app.query(
            "SELECT count(*) FROM kb_version_tag WHERE tag_id=%s", (park_tag,),
        )[0][0], 0)


if __name__ == "__main__":
    unittest.main()
