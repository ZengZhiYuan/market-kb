"""对话内资料管理试点：独立授权、可信确认、目标修订、撤权、并发一次性执行回归。"""

import hashlib
import json
import os
import secrets
import threading
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import UUID, uuid4

from app.mcp_api import TOOLS
from app.workbuddy_auth import (
    ALL_GRANT, MANAGE_GRANT, MANAGE_PILOT_ENV, MANAGE_SCOPE, SCOPE, UPLOAD_GRANT, UPLOAD_SCOPE,
    OAuthFailure, WorkBuddyConfig, consent_page, normalized_scope, validate_authorization,
)
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available


@contextmanager
def manage_env(enabled: bool):
    saved = os.environ.get(MANAGE_PILOT_ENV)
    try:
        if enabled:
            os.environ[MANAGE_PILOT_ENV] = "true"
        else:
            os.environ.pop(MANAGE_PILOT_ENV, None)
        yield
    finally:
        if saved is None:
            os.environ.pop(MANAGE_PILOT_ENV, None)
        else:
            os.environ[MANAGE_PILOT_ENV] = saved


def pkce_challenge(verifier: str) -> str:
    import base64
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class ActionScopeStaticTests(unittest.TestCase):
    def test_manage_scope_requires_pilot_and_consent_copy(self):
        config = WorkBuddyConfig(
            client_id="wb-manage", client_secret="s" * 24,
            redirect_uri="https://client.example/callback", issuer="https://kb.test",
        )
        with manage_env(False):
            with self.assertRaises(OAuthFailure) as caught:
                normalized_scope("knowledge.read knowledge.manage", "trace")
            self.assertEqual(caught.exception.reason, "WORKBUDDY_SCOPE_INVALID")
            self.assertEqual(normalized_scope("knowledge.read knowledge.upload", "trace"), UPLOAD_GRANT)
            verifier = "a" * 64
            values = {
                "client_id": "wb-manage", "redirect_uri": "https://client.example/callback",
                "response_type": "code", "scope": MANAGE_GRANT, "resource": config.audience,
                "state": "state-1", "code_challenge": pkce_challenge(verifier),
                "code_challenge_method": "S256",
            }
            with self.assertRaises(OAuthFailure) as caught:
                validate_authorization(values, config, "trace")
            self.assertEqual(caught.exception.reason, "WORKBUDDY_SCOPE_INVALID")
        with manage_env(True):
            self.assertEqual(normalized_scope("knowledge.read knowledge.manage", "trace"), MANAGE_GRANT)
            self.assertEqual(
                normalized_scope("knowledge.manage knowledge.upload knowledge.read", "trace"), ALL_GRANT,
            )
            self.assertEqual(normalized_scope("knowledge.read knowledge.upload", "trace"), UPLOAD_GRANT)
            for invalid in ("knowledge.manage", "knowledge.upload knowledge.manage", "knowledge.read knowledge.manage extra"):
                with self.assertRaises(OAuthFailure):
                    normalized_scope(invalid, "trace")
            verifier = "a" * 64
            values = {
                "client_id": "wb-manage", "redirect_uri": "https://client.example/callback",
                "response_type": "code", "scope": ALL_GRANT, "resource": config.audience,
                "state": "state-1", "code_challenge": pkce_challenge(verifier),
                "code_challenge_method": "S256",
            }
            self.assertEqual(validate_authorization(values, config, "trace")[1], "state-1")
            manage_page = consent_page("resume", "csrf", "测试员工", config, ALL_GRANT)
            self.assertIn("独立确认页面", manage_page.body.decode("utf-8"))
            self.assertIn("上传文件", manage_page.body.decode("utf-8"))
            read_page = consent_page("resume", "csrf", "测试员工", config, SCOPE)
            self.assertNotIn("独立确认页面", read_page.body.decode("utf-8"))
            self.assertNotIn("上传文件", read_page.body.decode("utf-8"))


@unittest.skipUnless(database_available(), SKIP_REASON)
class AgentActionsTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(os.environ, {MANAGE_PILOT_ENV: "true"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = WorkBuddyConfig(
            client_id="wb-manage", client_secret="s" * 24,
            redirect_uri="https://client.example/callback", issuer="https://kb.test",
        )
        self.app = KbTestApp(workbuddy=self.config)
        self.app.start()
        self.addCleanup(self.app.stop)
        self.admin = self.app.admin_client()
        self.park = self.app.space_id("park-p")
        self.group = self.app.space_id("group-g")
        modules = ["browse", "search", "preview", "workbuddy", "upload", "create_folder", "rename", "move"]
        self.employee, me = self.app.create_user(
            self.admin, "action_employee", "动作员工", modules=modules,
            roles={self.park: "SPACE_ADMIN", self.group: "SPACE_ADMIN"},
        )
        self.user_id = me["userId"]
        self.other, other_me = self.app.create_user(
            self.admin, "action_other", "另一员工", modules=modules, roles={self.park: "SPACE_ADMIN"},
        )
        self.other_id = other_me["userId"]
        self.modules = modules
        self.read_token = self.issue_token(self.user_id, [SCOPE])
        self.upload_token = self.issue_token(self.user_id, [SCOPE, UPLOAD_SCOPE])
        self.manage_token = self.issue_token(self.user_id, [SCOPE, MANAGE_SCOPE])
        self.all_token = self.issue_token(self.user_id, [SCOPE, UPLOAD_SCOPE, MANAGE_SCOPE])
        self.client = self.app.client()

    def issue_token(self, user_id, scopes, *, client_id=None):
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        self.app.execute(
            """INSERT INTO auth_session (user_id,client_id,client_kind,identity_source,credential_digest,
                   scopes,audience,expires_at)
               VALUES (%s,%s,'MCP','LOCAL',%s,%s,%s,clock_timestamp()+interval '1 hour')""",
            (user_id, client_id or self.config.client_id, digest, list(scopes), self.config.audience),
        )
        return token

    def rpc(self, token, method, params=None, *, message_id=1, client=None):
        message = {"jsonrpc": "2.0", "method": method, "params": params if params is not None else {}}
        if message_id is not None:
            message["id"] = message_id
        return (client or self.app.client()).request(
            "POST", "/mcp", message, headers={"Authorization": f"Bearer {token}"}, send_origin=False,
        )

    def call(self, token, name, arguments, *, client=None):
        return self.rpc(token, "tools/call", {"name": name, "arguments": arguments}, client=client)

    def ok_payload(self, response):
        self.assertEqual(response.status, 200, response.body)
        result = response.body["result"]
        self.assertFalse(result["isError"], result)
        payload = result["structuredContent"]
        self.assertEqual(json.loads(result["content"][0]["text"]), payload)
        return payload

    def error_payload(self, response):
        self.assertEqual(response.status, 200, response.body)
        result = response.body["result"]
        self.assertTrue(result["isError"], result)
        payload = result["structuredContent"]
        self.assertEqual(json.loads(result["content"][0]["text"]), payload)
        return payload

    def prepare(self, arguments, token=None):
        return self.ok_payload(self.call(token or self.manage_token, "prepare_knowledge_action", arguments))

    def execute_result(self, approval_id, key, token=None):
        return self.call(token or self.manage_token, "execute_knowledge_action", {
            "approval_id": approval_id, "request_key": key,
        })

    def confirm_web(self, approval_id, client=None):
        return (client or self.employee).post(f"/api/v1/agent-actions/{approval_id}/confirm")

    def cancel_web(self, approval_id, client=None):
        return (client or self.employee).post(f"/api/v1/agent-actions/{approval_id}/cancel")

    def seed_folder(self, title="目录", *, parent_id=None, space_id=None, revision=1, allow_manual_write=True):
        identity = str(uuid4())
        space = space_id or self.park
        self.app.execute(
            """INSERT INTO kb_item (id,space_id,parent_id,kind,title,name_key,state,access_mode,
                   agent_allowed,allow_manual_write,revision,created_by)
               VALUES (%s,%s,%s,'FOLDER',%s,%s,'ACTIVE','INHERIT',true,%s,%s,%s)""",
            (identity, space, parent_id, title, title.casefold(), allow_manual_write, revision, self.user_id),
        )
        return identity

    def seed_document(self, title="文档.txt", *, parent_id=None, space_id=None, revision=1):
        item_id, version_id = str(uuid4()), str(uuid4())
        space = space_id or self.park
        self.app.execute(
            """INSERT INTO kb_item (id,space_id,parent_id,kind,title,name_key,state,access_mode,
                   agent_allowed,allow_manual_write,revision,created_by)
               VALUES (%s,%s,%s,'DOCUMENT',%s,%s,'PENDING','INHERIT',true,true,%s,%s)""",
            (item_id, space, parent_id, title, title.casefold(), revision, self.user_id),
        )
        self.app.execute(
            """INSERT INTO kb_version (id,item_id,version_no,body_text,released_at,content_at)
               VALUES (%s,%s,1,'文档正文',clock_timestamp(),clock_timestamp())""",
            (version_id, item_id),
        )
        self.app.execute(
            "UPDATE kb_item SET state='ACTIVE',current_version_id=%s WHERE id=%s", (version_id, item_id),
        )
        return item_id, version_id

    def item_row(self, item_id):
        return self.app.query(
            """SELECT parent_id::text,title,revision,state,current_version_id::text FROM kb_item WHERE id=%s""", (item_id,),
        )[0]

    def approval_row(self, approval_id):
        return self.app.query(
            """SELECT confirmed_at,cancelled_at,consumed_at,consumed_key,result,digest
               FROM agent_action_approval WHERE id=%s""", (approval_id,),
        )[0]

    def test_scope_separation_discovery_closed_pilot_and_permission_parity(self):
        read_names = {entry["name"] for entry in self.rpc(self.read_token, "tools/list").body["result"]["tools"]}
        self.assertEqual(read_names, set(TOOLS))
        upload_names = {entry["name"] for entry in self.rpc(self.upload_token, "tools/list").body["result"]["tools"]}
        self.assertEqual(len(upload_names), 11)
        self.assertNotIn("prepare_knowledge_action", upload_names)
        self.assertNotIn("execute_knowledge_action", upload_names)
        manage_names = {entry["name"] for entry in self.rpc(self.manage_token, "tools/list").body["result"]["tools"]}
        self.assertEqual(manage_names, set(TOOLS) | {"prepare_knowledge_action", "execute_knowledge_action"})
        all_names = {entry["name"] for entry in self.rpc(self.all_token, "tools/list").body["result"]["tools"]}
        self.assertEqual(len(all_names), 4 + 7 + 2)

        for token in (self.read_token, self.upload_token):
            denied = self.call(token, "prepare_knowledge_action", {
                "action": "create_folder", "space_id": self.park, "title": "无权限",
            })
            self.assertEqual(denied.status, 403, denied.body)
            self.assertEqual(denied.body["error"], "insufficient_scope")
            denied_execute = self.call(token, "execute_knowledge_action", {
                "approval_id": str(uuid4()), "request_key": "key-denied",
            })
            self.assertEqual(denied_execute.status, 403, denied_execute.body)
            self.assertEqual(denied_execute.body["error"], "insufficient_scope")

        metadata = self.app.client().get("/.well-known/oauth-authorization-server")
        self.assertEqual(metadata.status, 200, metadata.body)
        self.assertIn(MANAGE_SCOPE, metadata.body["scopes_supported"])
        protected = self.app.client().get("/.well-known/oauth-protected-resource/mcp")
        self.assertIn(MANAGE_SCOPE, protected.body["scopes_supported"])

        # 关闭试点：新工具不可见也不可调用，网页原目录操作照常工作。
        with patch.dict(os.environ, {MANAGE_PILOT_ENV: ""}):
            hidden = {entry["name"] for entry in self.rpc(self.all_token, "tools/list").body["result"]["tools"]}
            self.assertNotIn("prepare_knowledge_action", hidden)
            self.assertNotIn("execute_knowledge_action", hidden)
            unavailable = self.call(self.manage_token, "prepare_knowledge_action", {
                "action": "create_folder", "space_id": self.park, "title": "关闭试点",
            })
            self.assertEqual(unavailable.status, 200, unavailable.body)
            self.assertEqual(unavailable.body["error"]["code"], -32602)
            self.assertEqual(unavailable.body["error"]["message"], "Unknown tool")
            web_created = self.employee.idempotent(
                "POST", f"/api/v1/spaces/{self.park}/folders", {"title": "网页仍可用", "parentId": None},
                key=str(uuid4()),
            )
            self.assertEqual(web_created.status, 201, web_created.body)
            closed_metadata = self.app.client().get("/.well-known/oauth-authorization-server")
            self.assertNotIn(MANAGE_SCOPE, closed_metadata.body["scopes_supported"])

        # 撤模块后，网页创建目录与工具准备得到一致的业务权限结论。
        self.app.set_modules(self.admin, self.user_id, [m for m in self.modules if m != "create_folder"])
        web_denied = self.employee.idempotent(
            "POST", f"/api/v1/spaces/{self.park}/folders", {"title": "无模块目录", "parentId": None},
            key=str(uuid4()),
        )
        self.assertEqual(web_denied.status, 403, web_denied.body)
        self.assertEqual(web_denied.error["code"], "MODULE_FORBIDDEN")
        tool_denied = self.error_payload(self.call(self.manage_token, "prepare_knowledge_action", {
            "action": "create_folder", "space_id": self.park, "title": "无模块目录",
        }))
        self.assertEqual(tool_denied["code"], "MODULE_FORBIDDEN")
        self.app.set_modules(self.admin, self.user_id, self.modules)

    def test_create_folder_confirm_execute_replay_expiry_cancel_and_tamper(self):
        prepared = self.prepare({
            "action": "create_folder", "space_id": self.park, "parent_id": None, "title": "  新建目录 甲  ",
        })
        approval_id = prepared["approvalId"]
        self.assertEqual(prepared["status"], "PENDING_CONFIRMATION")
        self.assertEqual(prepared["params"]["title"], "新建目录 甲")
        self.assertEqual(prepared["params"]["parentRevision"], 0)
        self.assertEqual(prepared["params"]["parentId"], None)
        self.assertEqual(prepared["targetRevision"], 0)
        self.assertEqual(prepared["confirmationPath"], f"/kb/actions/{approval_id}")
        self.assertEqual(len(prepared["digest"]), 64)
        self.assertEqual(
            self.app.query("SELECT count(*) FROM kb_item WHERE kind='FOLDER' AND title=%s", ("新建目录 甲",))[0][0], 0,
        )
        unconfirmed = self.error_payload(self.execute_result(approval_id, "key-before-confirm"))
        self.assertEqual(unconfirmed["code"], "ITEM_STATE_CONFLICT")
        self.assertIn("尚未", unconfirmed["message"])
        self.assertEqual(self.approval_row(approval_id)[2], None)

        viewed = self.employee.get(f"/api/v1/agent-actions/{approval_id}")
        self.assertEqual(viewed.status, 200, viewed.body)
        self.assertEqual(viewed.data["status"], "PENDING_CONFIRMATION")
        self.assertEqual(self.other.get(f"/api/v1/agent-actions/{approval_id}").status, 403)
        self.assertEqual(self.confirm_web(approval_id, self.other).status, 403)
        self.assertEqual(self.cancel_web(approval_id, self.other).status, 403)

        confirmed = self.confirm_web(approval_id)
        self.assertEqual(confirmed.status, 200, confirmed.body)
        self.assertEqual(confirmed.data["status"], "CONFIRMED")
        self.assertIsNotNone(confirmed.data["confirmedAt"])
        confirmed_again = self.confirm_web(approval_id)
        self.assertEqual(confirmed_again.status, 200)
        self.assertEqual(confirmed_again.data["confirmedAt"], confirmed.data["confirmedAt"])
        confirm_audits = self.app.query(
            """SELECT count(*) FROM audit_event WHERE action='AGENT_ACTION_CONFIRM' AND resource_id=%s""",
            (approval_id,),
        )[0][0]
        self.assertEqual(confirm_audits, 1)

        key = "create-folder-key-1"
        executed = self.ok_payload(self.execute_result(approval_id, key))
        self.assertEqual(executed["status"], "EXECUTED")
        self.assertEqual(executed["action"], "create_folder")
        self.assertEqual(executed["result"]["title"], "新建目录 甲")
        created_item = executed["result"]["itemId"]
        row = self.app.query(
            "SELECT title,kind,state,space_id::text,created_by::text FROM kb_item WHERE id=%s", (created_item,),
        )[0]
        self.assertEqual(row, ("新建目录 甲", "FOLDER", "ACTIVE", self.park, self.user_id))
        approval_after = self.approval_row(approval_id)
        self.assertIsNotNone(approval_after[2])
        self.assertEqual(approval_after[3], key)
        replay = self.ok_payload(self.execute_result(approval_id, key))
        self.assertEqual(replay, executed)
        self.assertEqual(
            self.app.query("SELECT count(*) FROM kb_item WHERE kind='FOLDER' AND title=%s", ("新建目录 甲",))[0][0], 1,
        )
        execute_audits = lambda: self.app.query(
            """SELECT count(*) FROM audit_event WHERE action='AGENT_ACTION_EXECUTE' AND resource_id=%s""",
            (approval_id,),
        )[0][0]
        self.assertEqual(execute_audits(), 1)
        different_key = self.error_payload(self.execute_result(approval_id, "another-key"))
        self.assertEqual(different_key["code"], "ITEM_STATE_CONFLICT")
        self.assertIn("请求键", different_key["message"])
        self.assertEqual(execute_audits(), 1)

        # 已成功后超时重放同键仍返回原结果，不重复写入。
        self.app.execute(
            "UPDATE agent_action_approval SET expires_at=clock_timestamp()-interval '1 minute' WHERE id=%s",
            (approval_id,),
        )
        replay_after_expiry = self.ok_payload(self.execute_result(approval_id, key))
        self.assertEqual(replay_after_expiry, executed)
        self.assertEqual(execute_audits(), 1)

        # 取消后不能执行。
        cancelled_prepare = self.prepare({
            "action": "create_folder", "space_id": self.park, "title": "将取消目录",
        })
        self.assertEqual(self.confirm_web(cancelled_prepare["approvalId"]).status, 200)
        cancelled = self.cancel_web(cancelled_prepare["approvalId"])
        self.assertEqual(cancelled.status, 200, cancelled.body)
        self.assertEqual(cancelled.data["status"], "CANCELLED")
        cancel_error = self.error_payload(self.execute_result(cancelled_prepare["approvalId"], "key-cancelled"))
        self.assertEqual(cancel_error["code"], "ITEM_STATE_CONFLICT")
        self.assertIn("取消", cancel_error["message"])
        self.assertEqual(
            self.app.query("SELECT count(*) FROM kb_item WHERE title=%s", ("将取消目录",))[0][0], 0,
        )

        # 确认后过期不能执行；未确认过期不能确认。
        expired_prepare = self.prepare({
            "action": "create_folder", "space_id": self.park, "title": "将过期目录",
        })
        self.assertEqual(self.confirm_web(expired_prepare["approvalId"]).status, 200)
        self.app.execute(
            "UPDATE agent_action_approval SET expires_at=clock_timestamp()-interval '1 minute' WHERE id=%s",
            (expired_prepare["approvalId"],),
        )
        expired_error = self.error_payload(self.execute_result(expired_prepare["approvalId"], "key-expired"))
        self.assertEqual(expired_error["code"], "ITEM_STATE_CONFLICT")
        self.assertIn("过期", expired_error["message"])
        unconfirmed_expired = self.prepare({
            "action": "create_folder", "space_id": self.park, "title": "未确认过期目录",
        })
        self.app.execute(
            "UPDATE agent_action_approval SET expires_at=clock_timestamp()-interval '1 minute' WHERE id=%s",
            (unconfirmed_expired["approvalId"],),
        )
        expired_confirm = self.confirm_web(unconfirmed_expired["approvalId"])
        self.assertEqual(expired_confirm.status, 409)
        self.assertEqual(expired_confirm.error["code"], "ITEM_STATE_CONFLICT")

        # 确认后篡改参数，摘要校验失败。
        tampered_prepare = self.prepare({
            "action": "create_folder", "space_id": self.park, "title": "篡改前目录",
        })
        self.assertEqual(self.confirm_web(tampered_prepare["approvalId"]).status, 200)
        self.app.execute(
            """UPDATE agent_action_approval
               SET params=jsonb_set(params,'{title}','"篡改后目录"') WHERE id=%s""",
            (tampered_prepare["approvalId"],),
        )
        tampered_error = self.error_payload(self.execute_result(tampered_prepare["approvalId"], "key-tampered"))
        self.assertEqual(tampered_error["code"], "ITEM_STATE_CONFLICT")
        self.assertIn("校验失败", tampered_error["message"])
        self.assertEqual(
            self.app.query("SELECT count(*) FROM kb_item WHERE title IN (%s,%s)",
                           ("篡改前目录", "篡改后目录"))[0][0], 0,
        )

        # 更换客户端后终止执行。
        client_prepare = self.prepare({
            "action": "create_folder", "space_id": self.park, "title": "换客户端目录",
        })
        self.assertEqual(self.confirm_web(client_prepare["approvalId"]).status, 200)
        self.app.execute(
            "UPDATE agent_action_approval SET client_id='other-client' WHERE id=%s",
            (client_prepare["approvalId"],),
        )
        client_error = self.error_payload(self.execute_result(client_prepare["approvalId"], "key-client"))
        self.assertEqual(client_error["code"], "ACTION_FORBIDDEN")
        self.assertIn("客户端", client_error["message"])

    def test_rename_move_target_changes_revocation_and_concurrency(self):
        root_a = self.seed_folder("甲目录")
        root_b = self.seed_folder("乙目录")
        document_id, document_version = self.seed_document("原文档.txt", parent_id=root_a)
        nested = self.seed_folder("子目录", parent_id=root_a)
        nested_doc_id, _ = self.seed_document("子目录文档.txt", parent_id=nested)

        # 确认后目标被改名，修订号变化导致旧批准失败。
        old_plan = self.prepare({"action": "rename", "item_id": document_id, "title": "新文档.txt"})
        self.assertEqual(old_plan["params"]["originalTitle"], "原文档.txt")
        self.assertEqual(old_plan["params"]["versionId"], document_version)
        self.assertEqual(old_plan["targetRevision"], 1)
        self.assertEqual(self.confirm_web(old_plan["approvalId"]).status, 200)
        web_rename = self.employee.idempotent(
            "PATCH", f"/api/v1/items/{document_id}", {"title": "别处文档.txt"}, key=str(uuid4()), revision=1,
        )
        self.assertEqual(web_rename.status, 200, web_rename.body)
        stale = self.error_payload(self.execute_result(old_plan["approvalId"], "key-old-rename"))
        self.assertEqual(stale["code"], "ITEM_STATE_CONFLICT")
        self.assertIn("目标已变化", stale["message"])
        self.assertEqual(self.item_row(document_id)[1], "别处文档.txt")
        self.assertIsNone(self.approval_row(old_plan["approvalId"])[2])

        rename_plan = self.prepare({"action": "rename", "item_id": document_id, "title": "正式名称.txt"})
        self.assertEqual(rename_plan["targetRevision"], 2)
        self.assertEqual(self.confirm_web(rename_plan["approvalId"]).status, 200)
        renamed = self.ok_payload(self.execute_result(rename_plan["approvalId"], "rename-key-1"))
        self.assertEqual(renamed["result"]["title"], "正式名称.txt")
        self.assertTrue(renamed["result"]["renamed"])
        self.assertEqual(self.item_row(document_id)[1], "正式名称.txt")
        self.assertEqual(self.item_row(document_id)[4], document_version)
        self.assertEqual(
            self.ok_payload(self.execute_result(rename_plan["approvalId"], "rename-key-1")), renamed,
        )

        # 审批期间撤销动作模块：网页与工具均拒绝，已确认批准也不能执行。
        folder_plan = self.prepare({"action": "create_folder", "space_id": self.park, "title": "撤权目录"})
        self.assertEqual(self.confirm_web(folder_plan["approvalId"]).status, 200)
        without_create = [m for m in self.modules if m != "create_folder"]
        self.app.set_modules(self.admin, self.user_id, without_create)
        web_denied = self.employee.idempotent(
            "POST", f"/api/v1/spaces/{self.park}/folders", {"title": "网页撤权目录"}, key=str(uuid4()),
        )
        self.assertEqual(web_denied.status, 403)
        self.assertEqual(web_denied.error["code"], "MODULE_FORBIDDEN")
        revoked_error = self.error_payload(self.execute_result(folder_plan["approvalId"], "revoked-key"))
        self.assertEqual(revoked_error["code"], "MODULE_FORBIDDEN")
        self.assertEqual(
            self.app.query("SELECT count(*) FROM kb_item WHERE title=%s", ("撤权目录",))[0][0], 0,
        )
        self.app.set_modules(self.admin, self.user_id, self.modules)

        # 目标目录修订变化使移动批准失效。
        move_plan = self.prepare({"action": "move", "item_id": nested, "target_parent_id": root_b})
        self.assertEqual(move_plan["params"]["sourceParentId"], root_a)
        self.assertEqual(move_plan["params"]["targetParentId"], root_b)
        self.assertEqual(move_plan["params"]["descendantCount"], 1)
        self.assertEqual(move_plan["params"]["sourceParentRevision"], 1)
        self.assertEqual(move_plan["params"]["targetParentRevision"], 1)
        self.assertEqual(self.confirm_web(move_plan["approvalId"]).status, 200)
        self.app.execute(
            "UPDATE kb_item SET revision=revision+1 WHERE id=%s", (root_b,),
        )
        stale_move = self.error_payload(self.execute_result(move_plan["approvalId"], "move-stale-key"))
        self.assertEqual(stale_move["code"], "ITEM_STATE_CONFLICT")
        self.assertIn("目标已变化", stale_move["message"])
        self.assertEqual(self.item_row(nested)[0], root_a)

        fresh_move = self.prepare({"action": "move", "item_id": nested, "target_parent_id": root_b})
        self.assertEqual(self.confirm_web(fresh_move["approvalId"]).status, 200)
        moved = self.ok_payload(self.execute_result(fresh_move["approvalId"], "move-key-1"))
        self.assertEqual(moved["result"]["targetParentId"], root_b)
        self.assertEqual(moved["result"]["sourceParentId"], root_a)
        self.assertTrue(moved["result"]["moved"])
        self.assertEqual(self.item_row(nested)[0], root_b)
        self.assertEqual(self.item_row(nested_doc_id)[0], nested)
        self.assertEqual(
            self.ok_payload(self.execute_result(fresh_move["approvalId"], "move-key-1")), moved,
        )

        # 确认后新增后代改变影响范围，批准失效。
        impact_plan = self.prepare({"action": "move", "item_id": root_a, "target_parent_id": root_b})
        expected_descendants = impact_plan["params"]["descendantCount"]
        self.assertEqual(self.confirm_web(impact_plan["approvalId"]).status, 200)
        self.seed_folder("新增子目录", parent_id=root_a)
        impact_error = self.error_payload(self.execute_result(impact_plan["approvalId"], "impact-key"))
        self.assertEqual(impact_error["code"], "ITEM_STATE_CONFLICT")
        self.assertIn("目标已变化", impact_error["message"])
        self.assertEqual(self.item_row(root_a)[0], None)
        self.assertGreaterEqual(expected_descendants, 1)

        # 跨空间移动在准备阶段即拒绝。
        group_folder = self.seed_folder("集团目录", space_id=self.group)
        cross_space = self.error_payload(self.call(self.manage_token, "prepare_knowledge_action", {
            "action": "move", "item_id": document_id, "target_parent_id": group_folder,
        }))
        self.assertEqual(cross_space["code"], "RESOURCE_NOT_FOUND")

        # 并发不同请求键只能成功一次。
        concurrent_plan = self.prepare({
            "action": "create_folder", "space_id": self.park, "title": "并发目录",
        })
        self.assertEqual(self.confirm_web(concurrent_plan["approvalId"]).status, 200)
        barrier = threading.Barrier(2)
        outcomes = [None, None]

        def call_execute(index, key):
            barrier.wait()
            try:
                outcomes[index] = self.execute_result(concurrent_plan["approvalId"], key)
            except BaseException as error:  # pragma: no cover - reported by assertion
                outcomes[index] = error

        threads = [
            threading.Thread(target=call_execute, args=(0, "concurrent-key-a")),
            threading.Thread(target=call_execute, args=(1, "concurrent-key-b")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        for outcome in outcomes:
            self.assertNotIsInstance(outcome, BaseException, outcome)
            self.assertEqual(outcome.status, 200, outcome.body)
        successes = [outcome for outcome in outcomes if not outcome.body["result"]["isError"]]
        failures = [outcome for outcome in outcomes if outcome.body["result"]["isError"]]
        self.assertEqual(len(successes), 1, [outcome.body for outcome in outcomes])
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0].body["result"]["structuredContent"]["code"], "ITEM_STATE_CONFLICT")
        self.assertEqual(
            self.app.query("SELECT count(*) FROM kb_item WHERE title=%s", ("并发目录",))[0][0], 1,
        )
        self.assertEqual(
            self.app.query(
                """SELECT count(*) FROM audit_event WHERE action='AGENT_ACTION_EXECUTE' AND resource_id=%s""",
                (concurrent_plan["approvalId"],),
            )[0][0], 1,
        )

        # 并发相同请求键都取得同一结果，只写入一次。
        same_plan = self.prepare({
            "action": "create_folder", "space_id": self.park, "title": "同键并发目录",
        })
        self.assertEqual(self.confirm_web(same_plan["approvalId"]).status, 200)
        barrier = threading.Barrier(2)
        outcomes = [None, None]

        def call_same(index):
            barrier.wait()
            try:
                outcomes[index] = self.execute_result(same_plan["approvalId"], "same-concurrent-key")
            except BaseException as error:  # pragma: no cover - reported by assertion
                outcomes[index] = error

        threads = [threading.Thread(target=call_same, args=(index,)) for index in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        payloads = []
        for outcome in outcomes:
            self.assertNotIsInstance(outcome, BaseException, outcome)
            payloads.append(self.ok_payload(outcome))
        self.assertEqual(payloads[0], payloads[1])
        self.assertEqual(
            self.app.query("SELECT count(*) FROM kb_item WHERE title=%s", ("同键并发目录",))[0][0], 1,
        )
        self.assertEqual(
            self.app.query(
                """SELECT count(*) FROM audit_event WHERE action='AGENT_ACTION_EXECUTE' AND resource_id=%s""",
                (same_plan["approvalId"],),
            )[0][0], 1,
        )


if __name__ == "__main__":
    unittest.main()
