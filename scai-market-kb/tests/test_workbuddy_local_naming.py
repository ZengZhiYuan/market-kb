"""09 员工本地助理命名试用：发送次数、重放、离线、无效返回、过期、规则变化。"""

import hashlib
import unittest
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from app.naming_extraction import failure
from app.upload_worker import verify_upload
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available


class FakeAssistant:
    """记录实际发送次数的本地助理替身。"""

    def __init__(self):
        self.online = True
        self.sends = 0
        self.messages = []
        self.last_prompt = None
        self.reply_value = None
        self.send_error = None
        self.exchanges = 0
        self.polls = 0

    def authorize(self, state):
        return f"https://assistant.test/authorize?state={state}"

    def exchange(self, code, trace):
        self.exchanges += 1
        return "assistant-token-" + code, 3600

    def seal(self, token, session):
        return f"{session}|{token}".encode("utf-8")

    def unseal(self, value, session, trace):
        raw = bytes(value).decode("utf-8")
        owner, _, token = raw.partition("|")
        if owner != str(session):
            raise failure(409, "WORKBUDDY_GRANT_INVALID", trace, "授权凭据校验失败")
        return token

    def require_online(self, token, trace):
        if not self.online:
            raise failure(409, "WORKBUDDY_OFFLINE", trace, "请在电脑上登录 WorkBuddy，并确认本地助理在线。")

    def send(self, token, prompt, trace):
        self.sends += 1
        self.messages.append(prompt)
        self.last_prompt = prompt
        if self.send_error is not None:
            raise self.send_error(trace)
        return f"msg-{self.sends}"

    def reply(self, token, message, reply_key, trace):
        self.polls += 1
        value = self.reply_value
        return value(trace) if callable(value) else value


@unittest.skipUnless(database_available(), SKIP_REASON)
class WorkBuddyLocalNamingTests(unittest.TestCase):
    def setUp(self):
        self.assistant = FakeAssistant()
        self.app = KbTestApp(local_assistant=self.assistant)
        self.app.start()
        self.addCleanup(self.app.stop)
        self.admin = self.app.admin_client()
        self.park = self.app.space_id("park-p")
        self.app.set_space_roles(self.admin, self.app.admin_user_id, {self.park: "SPACE_ADMIN"})
        self.base = f"/api/v1/spaces/{self.park}/naming-rule/workbuddy"
        self.connect()

    def connect(self):
        response = self.admin.post(self.base + "/connect")
        self.assertEqual(response.status, 200, response.body)
        state = parse_qs(urlsplit(response.data["url"]).query)["state"][0]
        callback = self.admin.get(f"/oauth/workbuddy-local/callback?state={state}&code=code-{uuid4().hex}")
        self.assertEqual(callback.status, 200, callback.body)
        status = self.admin.post(self.base + "/status")
        self.assertEqual(status.status, 200, status.body)
        self.assertTrue(status.data["configured"])
        self.assertTrue(status.data["connected"])

    def submit(self, request_id, sample=None):
        return self.admin.post(self.base + "/jobs", {
            "requestId": str(request_id), "confirmed": True, "sample": sample,
        })

    def poll(self, job_id):
        return self.admin.post(self.base + "/jobs/" + str(job_id))

    def test_connection_job_replay_does_not_resend_and_rejects_invalid_reply(self):
        job_id = uuid4()
        self.assistant.reply_value = {"values": {"连接测试": "已连接"}}
        first = self.submit(job_id)
        self.assertEqual(first.status, 202, first.body)
        self.assertEqual(first.data["jobId"], str(job_id))
        self.assertEqual(self.assistant.sends, 1)
        self.assertIn("连接测试", self.assistant.last_prompt)
        result = self.poll(job_id)
        self.assertEqual(result.status, 200, result.body)
        self.assertFalse(result.data["pending"])
        self.assertEqual(result.data["values"], {"连接测试": "已连接"})
        # 模拟首次响应丢失后的同编号重试：只返回原任务，不再次发送。
        replay = self.submit(job_id)
        self.assertEqual(replay.status, 202, replay.body)
        self.assertEqual(replay.data["jobId"], str(job_id))
        self.assertEqual(self.assistant.sends, 1)
        again = self.poll(job_id)
        self.assertFalse(again.data["pending"])
        self.assertEqual(self.assistant.sends, 1)

        # 无效返回：连接测试返回非“已连接”值被拒绝。
        job_invalid = uuid4()
        self.assistant.reply_value = {"values": {"连接测试": "错误值"}}
        submitted = self.submit(job_invalid)
        self.assertEqual(submitted.status, 202, submitted.body)
        self.assertEqual(self.assistant.sends, 2)
        invalid = self.poll(job_invalid)
        self.assertEqual(invalid.status, 502, invalid.body)
        self.assertEqual(invalid.error["code"], "WORKBUDDY_FIELDS_INVALID")

    def test_message_id_missing_duplicate_offline_and_disconnect_reconnect(self):
        # 首次发送已到达助理但响应丢失、消息编号未落库。
        job_missing = uuid4()
        self.assistant.send_error = lambda trace: failure(
            502, "WORKBUDDY_CONNECTION_FAILED", trace, "连接 WorkBuddy 失败",
        )
        failed = self.submit(job_missing)
        self.assertEqual(failed.status, 502, failed.body)
        self.assertEqual(self.assistant.sends, 1)
        self.assistant.send_error = None
        duplicate = self.submit(job_missing)
        self.assertEqual(duplicate.status, 409, duplicate.body)
        self.assertEqual(duplicate.error["code"], "WORKBUDDY_DUPLICATE_JOB")
        self.assertEqual(self.assistant.sends, 1)
        pending = self.poll(job_missing)
        self.assertEqual(pending.status, 200, pending.body)
        self.assertTrue(pending.data["pending"])

        # 离线：不发送消息。
        self.assistant.online = False
        offline = self.submit(uuid4())
        self.assertEqual(offline.status, 409, offline.body)
        self.assertEqual(offline.error["code"], "WORKBUDDY_OFFLINE")
        self.assertEqual(self.assistant.sends, 1)
        self.assistant.online = True

        # 断开重连后，旧连接代次的任务不能继续查询，也不能取回结果。
        self.assistant.reply_value = None
        job_old = uuid4()
        self.assertEqual(self.submit(job_old).status, 202)
        self.assertEqual(self.poll(job_old).data["pending"], True)
        disconnect = self.admin.post(self.base + "/disconnect")
        self.assertEqual(disconnect.status, 200, disconnect.body)
        status = self.admin.post(self.base + "/status")
        self.assertFalse(status.data["connected"])
        self.connect()
        self.assistant.reply_value = {"values": {"连接测试": "已连接"}}
        old_poll = self.poll(job_old)
        self.assertEqual(old_poll.status, 404, old_poll.body)
        self.assertEqual(old_poll.error["code"], "WORKBUDDY_JOB_EXPIRED")

        # 超过五分钟的任务过期。
        job_expired = uuid4()
        self.assistant.reply_value = None
        self.assertEqual(self.submit(job_expired).status, 202)
        self.app.execute(
            "UPDATE wb_naming_job SET expires_at=clock_timestamp()-interval '1 minute' WHERE id=%s",
            (str(job_expired),),
        )
        expired_poll = self.poll(job_expired)
        self.assertEqual(expired_poll.status, 404, expired_poll.body)
        self.assertEqual(expired_poll.error["code"], "WORKBUDDY_JOB_EXPIRED")

    def upload_sample(self, data: bytes, name: str):
        body = {
            "spaceId": self.park, "parentId": None, "fileName": name, "contentType": "text/plain",
            "sizeBytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        }
        initiated = self.admin.idempotent("POST", "/api/v1/uploads", body, key=str(uuid4()))
        self.assertEqual(initiated.status, 201, initiated.body)
        upload_id = initiated.data["uploadId"]
        self.app.storage.write_staging(f"staging/uploads/{upload_id}", data)
        self.assertEqual(self.admin.idempotent(
            "POST", f"/api/v1/uploads/{upload_id}/complete", {"parts": []}, key=str(uuid4()),
        ).status, 202)
        self.app.run_worker({
            "UPLOAD_VERIFY": lambda connection, task: verify_upload(connection, task, self.app.storage),
        })
        status = self.admin.get(f"/api/v1/uploads/{upload_id}")
        self.assertEqual(status.data["state"], "COMPLETED", status.body)
        return status.data

    def test_sample_job_fields_and_rule_revision_change(self):
        uploaded = self.upload_sample("春季活动方案正文 巡游".encode("utf-8"), "sample.txt")
        item_id, version_id = uploaded["itemId"], uploaded["versionId"]
        policy = self.admin.idempotent(
            "PUT", f"/api/v1/items/{item_id}/policy",
            {"mode": "INHERIT", "authorizationRef": "agent-proof", "agentAllowed": True, "grants": []},
            revision=uploaded["revision"], key=str(uuid4()),
        )
        self.assertEqual(policy.status, 200, policy.body)
        current = self.admin.get(f"/api/v1/spaces/{self.park}/naming-rule")
        self.assertEqual(current.status, 200, current.body)
        revision = current.data["revision"]
        rule = self.admin.put(f"/api/v1/spaces/{self.park}/naming-rule", {
            "revision": revision, "pattern": "{活动}",
            "fieldRules": {"活动": {"mode": "agent", "description": "提取活动名称", "required": True}},
        })
        self.assertEqual(rule.status, 200, rule.body)
        rule_revision = rule.data["revision"]
        self.assertGreater(rule_revision, revision)

        job_id = uuid4()
        sample = {
            "itemId": item_id, "versionId": version_id, "pattern": "{活动}", "revision": rule_revision,
        }
        self.assistant.reply_value = {"values": {"活动": "春日巡游"}}
        submitted = self.submit(job_id, sample)
        self.assertEqual(submitted.status, 202, submitted.body)
        self.assertEqual(self.assistant.sends, 1)
        self.assertIn("春季活动方案正文", self.assistant.last_prompt)
        self.assertIn("提取活动名称", self.assistant.last_prompt)
        polled = self.poll(job_id)
        self.assertEqual(polled.status, 200, polled.body)
        self.assertFalse(polled.data["pending"])
        self.assertEqual(polled.data["values"], {"活动": "春日巡游"})
        self.assertEqual(polled.data["missing"], [])

        # 规则修订变化后，旧任务不能继续读取结果，需要重新核对模板。
        current2 = self.admin.get(f"/api/v1/spaces/{self.park}/naming-rule")
        updated = self.admin.put(f"/api/v1/spaces/{self.park}/naming-rule", {
            "revision": current2.data["revision"], "pattern": "{活动}-{地点}",
            "fieldRules": {
                "活动": {"mode": "agent", "description": "提取活动名称", "required": True},
                "地点": {"mode": "manual", "description": "", "required": False},
            },
        })
        self.assertEqual(updated.status, 200, updated.body)
        stale = self.poll(job_id)
        self.assertEqual(stale.status, 409, stale.body)
        self.assertEqual(stale.error["code"], "REVISION_CONFLICT")
        self.assertEqual(self.assistant.sends, 1)


if __name__ == "__main__":
    unittest.main()
