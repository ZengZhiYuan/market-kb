import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from app.dingtalk.employee import device
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available


PROMPT = ("授权码: SAMPLE-CODE\n授权码将在 900 秒后过期。\n"
          "https://login.dingtalk.com/example?user_code=SAMPLE-CODE\n")


@contextmanager
def fake_cli(stderr, stdout=b"", rc=1):
    process = MagicMock()
    process.__enter__.return_value = process
    process.stderr = io.BytesIO(stderr.encode())
    process.wait.return_value = rc

    def start(*args, **kwargs):
        kwargs["stdout"].write(stdout)
        return process

    cli = SimpleNamespace(**vars(subprocess))
    cli.Popen = start
    with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, DWS_EXECUTABLE=sys.executable,
            DWS_EMPLOYEE_STATE_DIR=root), patch.object(device, "subprocess", cli):
        yield process


class DeviceDiagnosticTests(unittest.TestCase):
    def failure(self, stderr, stdout=b""):
        with fake_cli(stderr, stdout), self.assertRaises(device.DeviceLoginError) as error:
            device.login_device(uuid4(), Mock(), Mock())
        return error.exception

    def test_explicit_errors_are_distinct_and_do_not_echo_cli_text(self):
        cases = [
            ("设备授权码已过期", "DEVICE_CODE_EXPIRED"),
            ("用户拒绝了授权请求", "DEVICE_CONSENT_DENIED"),
            ("换取 token 失败", "DEVICE_EXCHANGE_FAILED"),
            ("⚠️ 无法检查 CLI 数据访问权限状态", "DEVICE_PERMISSION_CHECK_FAILED"),
            ("该组织尚未开启CLI数据访问权限", "DEVICE_PERMISSION_DENIED"),
            ("您暂无 CLI 数据访问权限", "DEVICE_PERMISSION_DENIED"),
            ("当前组织已开启渠道管控", "DEVICE_CHANNEL_DENIED"),
            ("本次请求未通过企业安全认证", "DEVICE_ENTERPRISE_DENIED"),
            ("保存 token 失败", "DEVICE_PERSIST_FAILED"),
            ("本地登录态无法安全更新", "DEVICE_PERSIST_FAILED"),
        ]
        for message, reason in cases:
            with self.subTest(reason=reason):
                failure = self.failure(PROMPT + message + " private-value")
                self.assertEqual(str(failure), reason)
                self.assertNotIn("private-value", repr(vars(failure)))

    def test_last_step_is_not_proof_of_enterprise_denial(self):
        problem = self.failure(PROMPT + "使用授权码换取 Access Token...\n检查组织 CLI 授权状态...\nunknown")
        self.assertEqual(str(problem), "DEVICE_LOGIN_FAILED")
        self.assertEqual(problem.stage, "permission")
        self.assertEqual(problem.exit_code, 1)

    def test_structured_error_and_untrusted_output(self):
        problem = self.failure(PROMPT, b'{"error":{"message":"invalid_grant: fake-secret"}}')
        self.assertEqual(str(problem), "DEVICE_EXCHANGE_FAILED")
        for body in (b'{"access_token":"invalid_grant"}', b'invalid_grant', b'{', b'[]', b'"' + b'x'*70000):
            self.assertEqual(str(self.failure(PROMPT, body)), "DEVICE_LOGIN_FAILED")

    def test_network_failure_keeps_stage_and_transient_retry_is_not_final(self):
        step = PROMPT + "授权成功!\n使用授权码换取 Access Token...\n"
        failure = self.failure(step + "dial tcp: lookup example.invalid: no such host")
        self.assertEqual((str(failure), failure.stage), ("DEVICE_NETWORK_FAILED", "exchange"))
        failure = self.failure(PROMPT + "网络错误，继续重试...\n授权成功!\n检查组织 CLI 授权状态...\n")
        self.assertEqual((str(failure), failure.stage), ("DEVICE_LOGIN_FAILED", "permission"))

    def test_login_wait_timeout_has_no_raw_command(self):
        with fake_cli(PROMPT) as process, self.assertRaises(device.DeviceLoginError) as failure:
            process.wait.side_effect = subprocess.TimeoutExpired("secret-command", 30)
            device.login_device(uuid4(), Mock(), Mock())
        self.assertEqual((str(failure.exception), failure.exception.stage), ("DEVICE_LOGIN_TIMEOUT", "wait"))

    def test_retry_resets_previous_error_and_status_timeout_is_distinct(self):
        failure = self.failure(PROMPT + "换取 token 失败\n" + PROMPT + "未知错误")
        self.assertEqual(str(failure), "DEVICE_LOGIN_FAILED")
        self.assertEqual(failure.stage, "wait")
        receipt = b'{"success":true,"corp_id":"test","user_id":"employee"}'
        with fake_cli(PROMPT, receipt, 0), patch.object(device.subprocess, "run",
                side_effect=subprocess.TimeoutExpired("private", 30)), self.assertRaises(device.DeviceLoginError) as exc:
            device.login_device(uuid4(), Mock(), Mock())
        self.assertEqual(str(exc.exception), "DEVICE_VERIFY_TIMEOUT")

    def test_success_still_requires_profile_verification(self):
        receipt = b'{"success":true,"corp_id":"test","user_id":"employee"}'
        result = Mock(returncode=0, stdout=b'{"authenticated":true,"corp_id":"test","user_id":"employee"}')
        with fake_cli(PROMPT, receipt, 0), patch.object(device.subprocess, "run", return_value=result):
            self.assertEqual(device.login_device(uuid4(), Mock(), Mock()), "test:employee")
        result.stdout = b'{"authenticated":true,"corp_id":"other","user_id":"employee"}'
        with fake_cli(PROMPT, receipt, 0), patch.object(device.subprocess, "run", return_value=result), \
                self.assertRaisesRegex(device.DeviceLoginError, "DEVICE_STORAGE_UNVERIFIED"):
            device.login_device(uuid4(), Mock(), Mock())


@unittest.skipUnless(database_available(), SKIP_REASON)
class DiagnosticApiTests(unittest.TestCase):
    def test_failure_trace_survives_refresh_and_is_private(self):
        url = "/api/v1/dws/me/authorization"
        with patch("app.dingtalk.employee.auth.startup_check", return_value=None), KbTestApp() as app:
            admin = app.admin_client()
            user, me = app.create_user(admin, "probe", "测试账号")
            for _ in range(2):
                stderr = PROMPT + "检查组织 CLI 授权状态...\n您暂无 CLI 数据访问权限 private-value"
                with self.assertLogs("uvicorn.error", "WARNING") as logs, fake_cli(stderr, b'{"token":"secret-token"}'):
                    started = user.post(url, {"consentVersion": "1"})
                    self.assertEqual(started.status, 202)
                    self.assertNotIn("failureTraceId", started.data)
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        if user.get(url).data.get("message"):
                            break
                        time.sleep(.05)
                refreshed = user.get(url)
                self.assertEqual(refreshed.data.get("failureTraceId"), started.trace_id)
                self.assertNotEqual(refreshed.trace_id, started.trace_id)
                self.assertIn("企业管理员", refreshed.data["message"])
                self.assertNotIn("userCode", refreshed.data)
                self.assertNotIn("verificationUrl", refreshed.data)
                self.assertNotIn("failureTraceId", admin.get(url).data)
                self.assertNotIn(started.trace_id, str(admin.get("/api/v1/dws/admin/employees").data))
                row, = app.query("SELECT reason_code,details FROM audit_event WHERE trace_id=%s AND result='FAILED'",
                                 (started.trace_id,))
                self.assertEqual(row[0], "DEVICE_PERMISSION_DENIED")
                self.assertEqual((row[1]["stage"], row[1]["exitCode"]), ("permission", 1))
                self.assertIn(started.trace_id, str(logs.output))
                self.assertNotIn(me["userId"], str(logs.output))
                for private in ("SAMPLE-CODE", "login.dingtalk.com", "private-value", "secret-token"):
                    self.assertNotIn(private, json.dumps([logs.output, row, refreshed.body]))
