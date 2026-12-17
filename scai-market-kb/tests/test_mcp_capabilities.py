"""MCP 初始化、工具发现、授权范围和撤权回归，以及 WorkBuddy/Codex 配置核对。"""

import base64
import hashlib
import json
import os
import secrets
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.agent_upload_tools import OPERATIONS
from app.mcp_api import TOOLS, VERSIONS
from app.workbuddy_auth import (
    SCOPE, UPLOAD_GRANT, UPLOAD_SCOPE, CodexConfig, OAuthFailure, WorkBuddyConfig, normalized_scope,
    validate_authorization, verify_pkce,
)
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available

ENV_KEYS = (
    "KB_PUBLIC_ORIGIN", "KB_DINGTALK_CONFIG_FILE",
    "WORKBUDDY_CLIENT_ID", "WORKBUDDY_CLIENT_SECRET", "WORKBUDDY_REDIRECT_URI", "WORKBUDDY_REQUIRE_PKCE",
    "CODEX_MCP_CLIENT_ID", "CODEX_MCP_CURSOR_SECRET", "CODEX_MCP_REDIRECT_URI",
    "KB_WORKBUDDY_LOCAL_CLIENT_ID", "KB_WORKBUDDY_LOCAL_CLIENT_SECRET", "KB_WORKBUDDY_LOCAL_KEY",
)


@contextmanager
def env_only(values):
    saved = {key: os.environ.get(key) for key in ENV_KEYS}
    try:
        for key in ENV_KEYS:
            value = values.get(key)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def issue_mcp_token(app: KbTestApp, config, user_id: str, scopes, *, audience=None, client_id=None,
                    expires_at=None, revoked_at=None):
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    # 过期会话也必须先创建再过期。
    expires_at = expires_at or (datetime.now(timezone.utc) + timedelta(hours=1))
    app.execute(
        """INSERT INTO auth_session (user_id,client_id,client_kind,identity_source,credential_digest,
               scopes,audience,created_at,expires_at,revoked_at)
           VALUES (%s,%s,'MCP','LOCAL',%s,%s,%s,%s,%s,%s)""",
        (user_id, client_id or config.client_id, digest, list(scopes), audience or config.audience,
         expires_at - timedelta(hours=1), expires_at, revoked_at),
    )
    return token


class ConfigStaticTests(unittest.TestCase):
    def test_workbuddy_env_reads_only_its_own_variables(self):
        with env_only({
            "KB_PUBLIC_ORIGIN": "https://kb.example",
            "WORKBUDDY_CLIENT_ID": "wb-client",
            "WORKBUDDY_CLIENT_SECRET": "s" * 24,
            "WORKBUDDY_REDIRECT_URI": "https://client.example/callback",
        }):
            config = WorkBuddyConfig.from_env()
            self.assertIsNotNone(config)
            self.assertEqual(config.client_id, "wb-client")
            self.assertEqual(config.redirect_uri, "https://client.example/callback")
            self.assertEqual(config.issuer, "https://kb.example")
            self.assertTrue(config.require_pkce)
            self.assertEqual(config.mcp_path, "/mcp")
            self.assertEqual(config.audience, "https://kb.example/mcp")
            self.assertEqual(config.resource_metadata, "/.well-known/oauth-protected-resource/mcp")
            self.assertEqual(config.authorization_issuer, "https://kb.example")
            self.assertEqual(config.client_auth_methods, ("client_secret_basic", "client_secret_post"))
        with env_only({
            "KB_PUBLIC_ORIGIN": "https://kb.example",
            "WORKBUDDY_CLIENT_ID": "wb-client",
            "WORKBUDDY_CLIENT_SECRET": "s" * 24,
            "WORKBUDDY_REDIRECT_URI": "https://client.example/callback",
            "WORKBUDDY_REQUIRE_PKCE": "false",
        }):
            self.assertFalse(WorkBuddyConfig.from_env().require_pkce)
        with env_only({
            "KB_PUBLIC_ORIGIN": "https://kb.example",
            "WORKBUDDY_CLIENT_ID": "wb-client",
            "WORKBUDDY_CLIENT_SECRET": "s" * 24,
            "WORKBUDDY_REDIRECT_URI": "https://client.example/callback",
            "WORKBUDDY_REQUIRE_PKCE": "sometimes",
        }):
            with self.assertRaises(RuntimeError):
                WorkBuddyConfig.from_env()
        with env_only({
            "KB_PUBLIC_ORIGIN": "https://kb.example",
            "WORKBUDDY_CLIENT_ID": "wb-client",
            "WORKBUDDY_CLIENT_SECRET": "too-short",
            "WORKBUDDY_REDIRECT_URI": "https://client.example/callback",
        }):
            with self.assertRaises(ValueError):
                WorkBuddyConfig.from_env()
        with env_only({
            "WORKBUDDY_CLIENT_ID": "wb-client",
            "WORKBUDDY_CLIENT_SECRET": "s" * 24,
            "WORKBUDDY_REDIRECT_URI": "https://client.example/callback",
        }):
            with self.assertRaises(RuntimeError):
                WorkBuddyConfig.from_env()
        # 网页本地助理配置与外部客户端连接器分开，不能互相回落。
        with env_only({
            "KB_PUBLIC_ORIGIN": "https://kb.example",
            "KB_WORKBUDDY_LOCAL_CLIENT_ID": "local-client",
            "KB_WORKBUDDY_LOCAL_CLIENT_SECRET": "l" * 24,
            "KB_WORKBUDDY_LOCAL_KEY": "k" * 24,
        }):
            self.assertIsNone(WorkBuddyConfig.from_env())
            self.assertIsNone(CodexConfig.from_env())

    def test_configuration_validation_and_codex_callback(self):
        with env_only({
            "KB_PUBLIC_ORIGIN": "https://kb.example",
            "CODEX_MCP_CLIENT_ID": "codex-client",
            "CODEX_MCP_CURSOR_SECRET": "c" * 24,
            "CODEX_MCP_REDIRECT_URI": "http://127.0.0.1:14567/callback",
        }):
            codex = CodexConfig.from_env()
            self.assertEqual(codex.client_id, "codex-client")
            self.assertEqual(codex.path_prefix, "/codex")
            self.assertEqual(codex.mcp_path, "/codex/mcp")
            self.assertEqual(codex.audience, "https://kb.example/codex/mcp")
            self.assertEqual(codex.resource_metadata, "/.well-known/oauth-protected-resource/codex/mcp")
            self.assertEqual(codex.authorization_issuer, "https://kb.example/codex")
            self.assertEqual(codex.client_auth_methods, ("none",))
            self.assertTrue(codex.require_pkce)
        for secret in ("", "short", "x" * 23):
            with self.assertRaises(ValueError):
                WorkBuddyConfig(
                    client_id="wb", client_secret=secret,
                    redirect_uri="https://client.example/callback", issuer="https://kb.test",
                )
        for redirect in (
            "http://client.example/callback", "https://client.example/callback#fragment",
            "https://client.example/callback?code=abc", "https://user:pass@client.example/callback",
            "https://client.example/callback with space", "https://client.example/callback?iss=x",
        ):
            with self.assertRaises(ValueError):
                WorkBuddyConfig(
                    client_id="wb", client_secret="s" * 24, redirect_uri=redirect, issuer="https://kb.test",
                )
        for issuer in ("https://kb.test/path", "https://kb.test?x=1", "http://kb.test"):
            with self.assertRaises(ValueError):
                WorkBuddyConfig(
                    client_id="wb", client_secret="s" * 24,
                    redirect_uri="https://client.example/callback", issuer=issuer,
                )
        for callback in (
            "http://127.0.0.1/callback", "http://localhost:14567/callback",
            "https://127.0.0.1:14567/callback", "http://127.0.0.1:14567/other",
            "http://127.0.0.1:14567/callback?x=1",
        ):
            with self.assertRaises(ValueError):
                CodexConfig(
                    client_id="codex", client_secret="c" * 24, redirect_uri=callback, issuer="https://kb.test",
                )
        codex = CodexConfig(
            client_id="codex", client_secret="c" * 24,
            redirect_uri="http://127.0.0.1:14567/callback", issuer="https://kb.test",
        )
        with self.assertRaises(ValueError):
            CodexConfig(
                client_id="codex", client_secret="c" * 24,
                redirect_uri="http://127.0.0.1:14567/callback", issuer="https://kb.test", require_pkce=False,
            )
        self.assertEqual(codex.mcp_path, "/codex/mcp")

    def test_authorization_code_binding_scope_and_pkce(self):
        config = WorkBuddyConfig(
            client_id="wb-client", client_secret="s" * 24,
            redirect_uri="https://client.example/callback", issuer="https://kb.test",
        )
        verifier = "a" * 64
        challenge = pkce_challenge(verifier)
        values = {
            "client_id": "wb-client", "redirect_uri": "https://client.example/callback",
            "response_type": "code", "scope": SCOPE, "resource": config.audience,
            "state": "state-123", "code_challenge": challenge, "code_challenge_method": "S256",
        }
        self.assertEqual(validate_authorization(values, config, "trace"), (challenge, "state-123"))

        cases = [
            ({"client_id": "other"}, "WORKBUDDY_CLIENT_REDIRECT_INVALID", "invalid_request"),
            ({"redirect_uri": "https://evil.example/callback"}, "WORKBUDDY_CLIENT_REDIRECT_INVALID", "invalid_request"),
            ({"response_type": "token"}, "WORKBUDDY_GRANT_TYPE_INVALID", "unsupported_response_type"),
            ({"scope": "knowledge.read knowledge.manage"}, "WORKBUDDY_SCOPE_INVALID", "invalid_scope"),
            ({"resource": "https://kb.test/other"}, "WORKBUDDY_AUDIENCE_INVALID", "invalid_target"),
            ({"state": ""}, "WORKBUDDY_STATE_INVALID", "invalid_request"),
            ({"state": "bad state"}, "WORKBUDDY_STATE_INVALID", "invalid_request"),
            ({"state": "x" * 1025}, "WORKBUDDY_STATE_INVALID", "invalid_request"),
            ({"code_challenge_method": "plain"}, "WORKBUDDY_PKCE_REQUIRED", "invalid_request"),
            ({"code_challenge": "short"}, "WORKBUDDY_PKCE_REQUIRED", "invalid_request"),
        ]
        for changes, reason, error in cases:
            mutated = {**values, **changes}
            with self.assertRaises(OAuthFailure) as caught:
                validate_authorization(mutated, config, "trace")
            self.assertEqual(caught.exception.reason, reason, changes)
            self.assertEqual(caught.exception.error, error, changes)
        missing_challenge = {key: value for key, value in values.items()
                             if key not in {"code_challenge", "code_challenge_method"}}
        with self.assertRaises(OAuthFailure) as caught:
            validate_authorization(missing_challenge, config, "trace")
        self.assertEqual(caught.exception.reason, "WORKBUDDY_PKCE_REQUIRED")

        self.assertTrue(verify_pkce(challenge, verifier, config))
        self.assertFalse(verify_pkce(challenge, "b" * 64, config))
        self.assertFalse(verify_pkce(challenge, "", config))
        optional = WorkBuddyConfig(
            client_id="wb-client", client_secret="s" * 24,
            redirect_uri="https://client.example/callback", issuer="https://kb.test", require_pkce=False,
        )
        self.assertTrue(verify_pkce(None, "", optional))
        self.assertFalse(verify_pkce(None, verifier, optional))
        self.assertFalse(verify_pkce(challenge, "", optional))

        self.assertEqual(normalized_scope("knowledge.read", "trace"), SCOPE)
        self.assertEqual(normalized_scope("knowledge.read knowledge.upload", "trace"), UPLOAD_GRANT)
        self.assertEqual(normalized_scope("knowledge.upload knowledge.read", "trace"), UPLOAD_GRANT)
        for invalid in ("knowledge.upload", "knowledge.read knowledge.upload extra", ""):
            with self.assertRaises(OAuthFailure) as caught:
                normalized_scope(invalid, "trace")
            self.assertEqual(caught.exception.reason, "WORKBUDDY_SCOPE_INVALID")


class McpTestHelpers:
    def rpc(self, client, token, method, params=None, *, message_id=1, path="/mcp", headers=None):
        message = {"jsonrpc": "2.0", "method": method, "params": params if params is not None else {}}
        if message_id is not None:
            message["id"] = message_id
        request_headers = {}
        if token is not None:
            request_headers["Authorization"] = f"Bearer {token}"
        if headers:
            request_headers.update(headers)
        return client.request("POST", path, message, headers=request_headers, send_origin=False)

    def assert_tool_ok(self, response):
        self.assertEqual(response.status, 200, response.body)
        result = response.body["result"]
        self.assertFalse(result["isError"], result)
        payload = result["structuredContent"]
        self.assertEqual(json.loads(result["content"][0]["text"]), payload)
        return result, payload

    def assert_tool_error(self, response, code):
        self.assertEqual(response.status, 200, response.body)
        result = response.body["result"]
        self.assertTrue(result["isError"], result)
        payload = result["structuredContent"]
        self.assertEqual(payload["code"], code)
        self.assertEqual(json.loads(result["content"][0]["text"]), payload)
        return payload


@unittest.skipUnless(database_available(), SKIP_REASON)
class WorkBuddyCapabilityTests(McpTestHelpers, unittest.TestCase):
    def setUp(self):
        self.config = WorkBuddyConfig(
            client_id="wb-client", client_secret="s" * 24,
            redirect_uri="https://client.example/callback", issuer="https://kb.test",
        )
        self.app = KbTestApp(workbuddy=self.config)
        self.app.start()
        self.addCleanup(self.app.stop)
        self.admin = self.app.admin_client()
        self.park = self.app.space_id("park-p")
        self.employee, me = self.app.create_user(
            self.admin, "mcp_employee", "MCP 员工",
            modules=["browse", "search", "preview", "workbuddy", "upload", "personal"],
            roles={self.park: "SPACE_ADMIN"},
        )
        self.user_id = me["userId"]
        self.read_token = issue_mcp_token(self.app, self.config, self.user_id, [SCOPE])
        self.upload_token = issue_mcp_token(
            self.app, self.config, self.user_id, [SCOPE, UPLOAD_SCOPE],
        )
        self.client = self.app.client()

    def test_initialize_notification_tool_lists_and_calls(self):
        init = self.rpc(self.client, self.read_token, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "acceptance-client", "version": "1.0"},
        })
        self.assertEqual(init.status, 200, init.body)
        result = init.body["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["serverInfo"]["name"], "songcheng-knowledge-base")
        self.assertFalse(result["capabilities"]["tools"]["listChanged"])
        fallback = self.rpc(self.client, self.read_token, "initialize", {"protocolVersion": "1999-01-01"})
        self.assertEqual(fallback.body["result"]["protocolVersion"], VERSIONS[0])

        notification = self.rpc(self.client, self.read_token, "notifications/initialized", {}, message_id=None)
        self.assertEqual(notification.status, 202, notification.body)
        self.assertEqual(notification.raw, b"")

        listed = self.rpc(self.client, self.read_token, "tools/list", {})
        self.assertEqual(listed.status, 200, listed.body)
        read_tools = listed.body["result"]["tools"]
        self.assertEqual({tool["name"] for tool in read_tools}, set(TOOLS))
        self.assertEqual(len(read_tools), 4)
        for tool in read_tools:
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertFalse(tool["annotations"]["openWorldHint"])
            self.assertEqual(tool["inputSchema"]["type"], "object")

        upload_list = self.rpc(self.client, self.upload_token, "tools/list", {})
        self.assertEqual(upload_list.status, 200, upload_list.body)
        upload_tools = {tool["name"]: tool for tool in upload_list.body["result"]["tools"]}
        self.assertEqual(set(upload_tools), set(TOOLS) | set(OPERATIONS))
        self.assertEqual(len(upload_tools), 11)
        for name, (operation, _, _) in OPERATIONS.items():
            self.assertEqual(upload_tools[name]["annotations"]["readOnlyHint"], operation in {"tags", "status"})

        spaces = self.rpc(self.client, self.read_token, "tools/call", {
            "name": "list_knowledge_spaces", "arguments": {},
        })
        result, payload = self.assert_tool_ok(spaces)
        self.assertIn("park-p", {item["code"] for item in payload["items"]})
        self.assertEqual(payload["traceId"], spaces.headers["x-trace-id"])
        search = self.rpc(self.client, self.read_token, "tools/call", {
            "name": "search_knowledge", "arguments": {"query": "no-such-term-abc"},
        })
        _, search_payload = self.assert_tool_ok(search)
        self.assertEqual(search_payload["items"], [])

        read_only_upload = self.rpc(self.client, self.read_token, "tools/call", {
            "name": "list_upload_tags", "arguments": {"spaceId": self.park},
        })
        self.assertEqual(read_only_upload.status, 200, read_only_upload.body)
        self.assertEqual(read_only_upload.body["error"]["code"], -32602)
        self.assertEqual(read_only_upload.body["error"]["message"], "Unknown tool")

        upload_call = self.rpc(self.client, self.upload_token, "tools/call", {
            "name": "list_upload_tags", "arguments": {"spaceId": self.park},
        })
        _, upload_payload = self.assert_tool_ok(upload_call)
        self.assertEqual(upload_payload["data"]["tags"], [])

    def test_revoking_modules_after_listing_still_blocks_calls(self):
        listed = self.rpc(self.client, self.upload_token, "tools/list", {})
        self.assertIn("list_upload_tags", {tool["name"] for tool in listed.body["result"]["tools"]})
        self.app.set_modules(
            self.admin, self.user_id, ["browse", "search", "preview", "workbuddy", "personal"],
        )
        listed_again = self.rpc(self.client, self.upload_token, "tools/list", {})
        self.assertEqual(listed_again.status, 200, listed_again.body)
        self.assertIn("list_upload_tags", {tool["name"] for tool in listed_again.body["result"]["tools"]})
        denied = self.rpc(self.client, self.upload_token, "tools/call", {
            "name": "list_upload_tags", "arguments": {"spaceId": self.park},
        })
        payload = self.assert_tool_error(denied, "MODULE_FORBIDDEN")
        self.assertTrue(payload["message"])

        self.app.set_modules(
            self.admin, self.user_id, ["browse", "search", "preview", "upload", "personal"],
        )
        blocked_list = self.rpc(self.client, self.read_token, "tools/list", {})
        self.assertEqual(blocked_list.status, 403, blocked_list.body)
        self.assertEqual(blocked_list.body["error"], "insufficient_scope")
        self.assertIn("error=\"insufficient_scope\"", blocked_list.headers.get("www-authenticate", ""))
        blocked_call = self.rpc(self.client, self.upload_token, "tools/call", {
            "name": "list_upload_tags", "arguments": {"spaceId": self.park},
        })
        self.assertEqual(blocked_call.status, 403, blocked_call.body)
        self.assertEqual(blocked_call.body["error"], "insufficient_scope")

    def test_personal_space_wrong_audience_expired_and_revoked(self):
        personal = self.employee.post("/api/v1/me/personal-space")
        self.assertEqual(personal.status, 200, personal.body)
        personal_id = personal.data["id"]
        personal_call = self.rpc(self.client, self.read_token, "tools/call", {
            "name": "open_knowledge_page",
            "arguments": {"space_id": personal_id, "action": "view"},
        })
        self.assert_tool_error(personal_call, "RESOURCE_NOT_FOUND")
        personal_upload = self.rpc(self.client, self.upload_token, "tools/call", {
            "name": "list_upload_tags", "arguments": {"spaceId": personal_id},
        })
        self.assert_tool_error(personal_upload, "RESOURCE_NOT_FOUND")

        wrong_audience = issue_mcp_token(
            self.app, self.config, self.user_id, [SCOPE], audience="https://kb.test/other",
        )
        for response in (
            self.rpc(self.client, wrong_audience, "tools/list", {}),
            self.rpc(self.client, issue_mcp_token(
                self.app, self.config, self.user_id, [SCOPE],
                expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
            ), "tools/list", {}),
            self.rpc(self.client, issue_mcp_token(
                self.app, self.config, self.user_id, [SCOPE], revoked_at=datetime.now(timezone.utc),
            ), "tools/list", {}),
            self.rpc(self.client, issue_mcp_token(
                self.app, self.config, self.user_id, [SCOPE], client_id="other-client",
            ), "tools/list", {}),
        ):
            self.assertEqual(response.status, 401, response.body)
            self.assertEqual(response.body["error"], "invalid_token")
            self.assertIn('error="invalid_token"', response.headers.get("www-authenticate", ""))
        missing_scope = issue_mcp_token(self.app, self.config, self.user_id, [])
        no_scope = self.rpc(self.client, missing_scope, "tools/list", {})
        self.assertEqual(no_scope.status, 403, no_scope.body)
        self.assertEqual(no_scope.body["error"], "insufficient_scope")

        no_auth = self.client.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
        }, send_origin=False)
        self.assertEqual(no_auth.status, 401, no_auth.body)
        challenge = no_auth.headers.get("www-authenticate", "")
        self.assertIn('resource_metadata="https://kb.test/.well-known/oauth-protected-resource/mcp"', challenge)
        self.assertIn('scope="knowledge.read"', challenge)

        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        untrusted = self.client.request("POST", "/mcp", body, headers={
            "Authorization": f"Bearer {self.read_token}", "Origin": "https://evil.example",
        }, send_origin=False)
        self.assertEqual(untrusted.status, 403, untrusted.body)
        self.assertEqual(untrusted.body["error"], "access_denied")
        for origin in ("https://kb.test", "https://client.example"):
            allowed = self.client.request("POST", "/mcp", body, headers={
                "Authorization": f"Bearer {self.read_token}", "Origin": origin,
            }, send_origin=False)
            self.assertEqual(allowed.status, 200, allowed.body)

    def test_oauth_metadata_and_protected_resource(self):
        metadata = self.client.get("/.well-known/oauth-authorization-server")
        self.assertEqual(metadata.status, 200, metadata.body)
        self.assertEqual(metadata.body["issuer"], "https://kb.test")
        self.assertEqual(metadata.body["authorization_endpoint"], "https://kb.test/oauth/authorize")
        self.assertEqual(metadata.body["token_endpoint"], "https://kb.test/oauth/token")
        self.assertEqual(metadata.body["revocation_endpoint"], "https://kb.test/oauth/revoke")
        self.assertEqual(metadata.body["userinfo_endpoint"], "https://kb.test/oauth/userinfo")
        self.assertEqual(metadata.body["scopes_supported"], [SCOPE, UPLOAD_SCOPE])
        self.assertEqual(metadata.body["token_endpoint_auth_methods_supported"],
                         ["client_secret_basic", "client_secret_post"])
        self.assertEqual(metadata.body["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(metadata.body["response_types_supported"], ["code"])
        self.assertEqual(metadata.body["grant_types_supported"], ["authorization_code", "refresh_token"])
        self.assertTrue(metadata.body["authorization_response_iss_parameter_supported"])
        protected = self.client.get("/.well-known/oauth-protected-resource/mcp")
        self.assertEqual(protected.status, 200, protected.body)
        self.assertEqual(protected.body["resource"], "https://kb.test/mcp")
        self.assertEqual(protected.body["authorization_servers"], ["https://kb.test"])
        self.assertEqual(protected.body["scopes_supported"], [SCOPE, UPLOAD_SCOPE])


@unittest.skipUnless(database_available(), SKIP_REASON)
class CodexCapabilityTests(McpTestHelpers, unittest.TestCase):
    def setUp(self):
        self.config = CodexConfig(
            client_id="codex-client", client_secret="c" * 24,
            redirect_uri="http://127.0.0.1:53682/callback", issuer="https://kb.test",
        )
        self.app = KbTestApp(codex=self.config)
        self.app.start()
        self.addCleanup(self.app.stop)
        self.admin = self.app.admin_client()
        self.park = self.app.space_id("park-p")
        _, me = self.app.create_user(
            self.admin, "codex_employee", "Codex 员工",
            modules=["browse", "search", "preview", "codex", "upload"],
            roles={self.park: "SPACE_ADMIN"},
        )
        self.read_token = issue_mcp_token(self.app, self.config, me["userId"], [SCOPE])
        self.upload_token = issue_mcp_token(self.app, self.config, me["userId"], [SCOPE, UPLOAD_SCOPE])
        self.client = self.app.client()

    def test_codex_root_discovery_and_prefixed_mcp_entry(self):
        metadata = self.client.get("/.well-known/oauth-authorization-server/codex")
        self.assertEqual(metadata.status, 200, metadata.body)
        self.assertEqual(metadata.body["issuer"], "https://kb.test/codex")
        self.assertEqual(metadata.body["authorization_endpoint"], "https://kb.test/codex/oauth/authorize")
        self.assertEqual(metadata.body["token_endpoint"], "https://kb.test/codex/oauth/token")
        self.assertEqual(metadata.body["revocation_endpoint"], "https://kb.test/codex/oauth/revoke")
        self.assertEqual(metadata.body["userinfo_endpoint"], "https://kb.test/codex/oauth/userinfo")
        self.assertEqual(metadata.body["token_endpoint_auth_methods_supported"], ["none"])
        self.assertEqual(metadata.body["revocation_endpoint_auth_methods_supported"], ["none"])
        self.assertEqual(metadata.body["code_challenge_methods_supported"], ["S256"])
        protected = self.client.get("/.well-known/oauth-protected-resource/codex/mcp")
        self.assertEqual(protected.status, 200, protected.body)
        self.assertEqual(protected.body["resource"], "https://kb.test/codex/mcp")
        self.assertEqual(protected.body["authorization_servers"], ["https://kb.test/codex"])
        self.assertEqual(protected.body["scopes_supported"], [SCOPE, UPLOAD_SCOPE])
        # 未启用 WorkBuddy 时根 /mcp 不会借用 Codex 配置。
        workbuddy_root = self.rpc(self.client, self.read_token, "tools/list", {}, path="/mcp")
        self.assertEqual(workbuddy_root.status, 503, workbuddy_root.body)
        self.assertEqual(workbuddy_root.body["error"], "temporarily_unavailable")

        no_auth = self.client.request("POST", "/codex/mcp", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
        }, send_origin=False)
        self.assertEqual(no_auth.status, 401, no_auth.body)
        challenge = no_auth.headers.get("www-authenticate", "")
        self.assertIn(
            'resource_metadata="https://kb.test/.well-known/oauth-protected-resource/codex/mcp"', challenge,
        )
        init = self.rpc(self.client, self.read_token, "initialize", {
            "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "codex", "version": "1"},
        }, path="/codex/mcp")
        self.assertEqual(init.status, 200, init.body)
        self.assertEqual(init.body["result"]["protocolVersion"], "2025-11-25")
        notification = self.rpc(
            self.client, self.read_token, "notifications/initialized", {}, message_id=None, path="/codex/mcp",
        )
        self.assertEqual(notification.status, 202)
        read_list = self.rpc(self.client, self.read_token, "tools/list", {}, path="/codex/mcp")
        self.assertEqual({tool["name"] for tool in read_list.body["result"]["tools"]}, set(TOOLS))
        upload_list = self.rpc(self.client, self.upload_token, "tools/list", {}, path="/codex/mcp")
        self.assertEqual(
            {tool["name"] for tool in upload_list.body["result"]["tools"]}, set(TOOLS) | set(OPERATIONS),
        )
        call = self.rpc(self.client, self.read_token, "tools/call", {
            "name": "list_knowledge_spaces", "arguments": {},
        }, path="/codex/mcp")
        _, payload = self.assert_tool_ok(call)
        self.assertIn(self.park, {item["id"] for item in payload["items"]})


if __name__ == "__main__":
    unittest.main()
