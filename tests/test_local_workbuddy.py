import base64
import hashlib
import json
import os
import re
import subprocess
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID

from fastapi.responses import HTMLResponse

from app.main import create_app
from app.web_auth import SESSION_COOKIE, digest_token
from app.workbuddy_auth import FLOW_COOKIE, SCOPE, WorkBuddyConfig
from test_local_auth import NEW_PASSWORD, PASSWORD, USERS
from test_local_policy_writes import LocalPolicyFixture


class LocalWorkBuddyFixture(LocalPolicyFixture):
    verifier = "V" * 64

    def build_app(self):
        self.connector = WorkBuddyConfig("fixture-workbuddy", "local-fixture-client-secret-only",
                                         self.origin + "/fixture/callback?integration=fixture", self.origin)
        app = create_app(database_url=self.dsn, storage=self.storage, workbuddy=self.connector)
        app.add_api_route("/fixture/callback", lambda: HTMLResponse("<title>Test callback</title>"), methods=["GET"])
        return app

    def authorize_path(self, **overrides):
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=").decode()
        values = {"client_id": self.connector.client_id, "redirect_uri": self.connector.redirect_uri,
                  "response_type": "code", "state": "fixture-state", "scope": SCOPE, "resource": self.connector.audience,
                  "code_challenge": challenge, "code_challenge_method": "S256"}
        return "/oauth/authorize?" + urlencode({**values, **overrides})

    def code(self, cookie, *, check_login=False):
        status, headers, _ = self.request("GET", self.authorize_path())
        self.assertEqual(status, 303)
        flow = SimpleCookie(headers["Set-Cookie"])[FLOW_COOKIE]
        continuation = headers["Location"]
        self.assertEqual(flow["path"], "/oauth")
        self.assertTrue(flow["httponly"])
        resume = parse_qs(urlsplit(continuation).query)["resume"][0]
        cookies = {FLOW_COOKIE: flow.value}
        browser = "; ".join(f"{name}={value}" for name, value in {**cookies, SESSION_COOKIE: cookie}.items())
        if check_login:
            self.assertEqual(self.request("GET", continuation)[0], 400)
            status, login, _ = self.request("GET", continuation, headers={"Cookie": f"{FLOW_COOKIE}={flow.value}"})
            self.assertEqual((status, login["Location"]), (303, f"/kb/login?workbuddyResume={resume}"))
        status, headers, html = self.request("GET", continuation, headers={"Cookie": browser})
        self.assertEqual(status, 200)
        self.assertIn("确认授权", html.decode())
        fields = {"resume": resume, "csrf": re.search(r'name="csrf" value="([^"]+)"', html.decode())[1]}
        if check_login:
            self.assertEqual(self.request("POST", "/oauth/continue", fields={**fields, "csrf": "invalid"},
                                          headers={"Cookie": browser})[0], 403)
            self.assertEqual(self.request("POST", "/oauth/continue", fields=fields,
                                          headers={"Cookie": browser, "Origin": "https://untrusted.invalid"})[0], 403)
        status, headers, _ = self.request("POST", "/oauth/continue", fields=fields, headers={"Cookie": browser})
        self.assertEqual(status, 303)
        target = urlsplit(headers["Location"])
        params = parse_qs(target.query)
        self.assertEqual(target.path, "/fixture/callback")
        self.assertEqual(params["state"], ["fixture-state"])
        self.assertEqual(params["iss"], [self.origin])
        if check_login:
            self.assertEqual(self.request("POST", "/oauth/continue", fields=fields, headers={"Cookie": browser})[0], 400)
        return params["code"][0]

    def credentials(self, endpoint, **fields):
        return self.request("POST", f"/oauth/{endpoint}", fields={
            "client_id": self.connector.client_id, "client_secret": self.connector.client_secret, **fields,
        })

    def exchange(self, code, **overrides):
        fields = {"grant_type": "authorization_code", "code": code, "code_verifier": self.verifier,
                  "redirect_uri": self.connector.redirect_uri, **overrides}
        return self.credentials("token", **fields)

    def rotate(self, grant):
        return self.credentials("token", grant_type="refresh_token", refresh_token=grant["refresh_token"])

    def authorize_actor(self, cookie):
        status, _, grant = self.exchange(self.code(cookie))
        self.assertEqual(status, 200, grant)
        return grant

    def claims(self, token):
        return self.request("GET", "/oauth/userinfo", headers={"Authorization": f"Bearer {token}"})

    def mcp(self, token, name, **arguments):
        return self.request("POST", "/mcp", headers={"Authorization": f"Bearer {token}"},
                            body={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})

    def tool(self, token, name, *, denied=None, **arguments):
        status, _, response = self.mcp(token, name, **arguments)
        self.assertEqual(status, 200, response)
        body = response["result"]
        self.assertEqual(body["isError"], denied is not None, body)
        data = body["structuredContent"]
        if denied:
            self.assertEqual(data["code"], denied)
            self.assertNotIn("url", data)
            self.assertNotIn("text", data)
        return data

    def role(self, login, roles):
        employee, cookie = self.employee(login)
        status, _, result = self.replace(employee, roles)
        self.assertEqual(status, 200, result)
        return result["data"], cookie

    def agent_file(self, space, title, body):
        document = self.file(space, title, body)
        self.db.execute("UPDATE public.kb_item SET agent_allowed=true WHERE id=%s", (document[0],))
        return document

    def change_status(self, employee, status):
        path = f"{USERS}/{employee['userId']}"
        detail = self.request("GET", path, cookie=self.admin)[2]["data"]
        result = self.write("PATCH", path, {"status": status, "reason": "Fixture status change"}, revision=detail["revision"])
        self.assertEqual(result[0], 200, result[2])


class LocalWorkBuddyTests(LocalWorkBuddyFixture):
    def test_local_consent_pkce_rotation_and_revoke_isolate_employees(self):
        first, web = self.employee("first")
        second, other_web = self.employee("second")
        code = self.code(web, check_login=True)
        self.assertEqual(self.exchange(code, code_verifier="A" * 64)[2]["error"], "invalid_grant")
        self.assertEqual(self.exchange(code, redirect_uri=self.origin + "/wrong")[2]["error"], "invalid_grant")
        self.assertEqual(self.exchange(code, resource=self.origin + "/wrong")[2]["error"], "invalid_target")
        self.assertEqual(self.exchange(code, scope="write")[2]["error"], "invalid_scope")
        self.assertEqual(self.exchange(code, client_secret="wrong")[2]["error"], "invalid_client")
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(self.exchange, [code, code]))
        self.assertCountEqual([response[0] for response in outcomes], [200, 400])
        grant = next(response[2] for response in outcomes if response[0] == 200)
        other = self.authorize_actor(other_web)
        self.assertEqual(self.claims(grant["access_token"])[2]["sub"], first["userId"])
        self.assertEqual(self.claims(other["access_token"])[2]["sub"], second["userId"])
        stored = self.db.execute(
            "SELECT identity_source,credential_digest,refresh_digest,audience,scopes FROM public.auth_session WHERE user_id=%s AND client_kind='MCP'",
            (first["userId"],),
        ).fetchone()
        self.assertEqual(stored, ("LOCAL", digest_token(grant["access_token"]), digest_token(grant["refresh_token"]), self.connector.audience, [SCOPE]))
        self.assertEqual(self.db.execute(
            "SELECT identity_source,digest FROM public.auth_request WHERE kind='OAUTH_CODE' AND user_id=%s", (first["userId"],),
        ).fetchone(), ("LOCAL", digest_token(code)))
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(self.rotate, [grant, grant]))
        self.assertCountEqual([response[0] for response in outcomes], [200, 400])
        renewed = next(response[2] for response in outcomes if response[0] == 200)
        self.assertEqual(self.claims(grant["access_token"])[0], 401)
        self.assertEqual(self.claims(renewed["access_token"])[2]["sub"], first["userId"])

        token = renewed["refresh_token"]
        self.assertEqual(self.credentials("revoke", token=token)[0], 200)
        self.assertEqual(self.credentials("revoke", token=token)[0], 200)
        self.assertEqual(self.claims(renewed["access_token"])[0], 401)
        self.assertEqual(self.rotate(renewed)[2]["error"], "invalid_grant")
        self.assertEqual(self.claims(other["access_token"])[0], 200)
        self.assertEqual(self.request("GET", "/api/v1/me", cookie=web)[0], 200)
        self.assertCountEqual([row[0] for row in self.db.execute(
            "SELECT action FROM public.audit_event WHERE actor_user_id=%s AND action LIKE 'MCP_%%'", (first["userId"],),
        )], ["MCP_OAUTH_CONSENT", "MCP_TOKEN_ISSUED", "MCP_TOKEN_REFRESH", "MCP_TOKEN_REVOKED"])

    def test_transfer_and_disable_recheck_existing_tokens_and_web_citations(self):
        employee, web = self.role("transfer", {"A": "VIEWER", "GROUP": "VIEWER"})
        _, other_web = self.role("neighbor", {"B": "VIEWER"})
        item_a, version_a, path_a, _ = self.agent_file("A", "夜场甲", "甲景区夜场内部")
        item_b, _, _, _ = self.agent_file("B", "夜场乙", "乙景区内部")
        group, _, _, _ = self.agent_file("GROUP", "夜场集团", "共享安排")
        grant = self.authorize_actor(web)
        other = self.authorize_actor(other_web)["access_token"]
        token = grant["access_token"]
        self.assertEqual(self.tool(token, "list_knowledge_spaces")["items"], [
            {"id": self.spaces["A"], "code": "A", "name": "景区 A", "kind": "PARK", "role": "VIEWER"},
            {"id": self.spaces["GROUP"], "code": "GROUP", "name": "集团共享", "kind": "GROUP", "role": "VIEWER"},
        ])
        self.assertEqual([space["id"] for space in self.tool(other, "list_knowledge_spaces")["items"]],
                         [self.spaces["B"]])
        administrator = self.authorize_actor(self.admin)["access_token"]
        self.assertEqual(self.tool(administrator, "list_knowledge_spaces")["items"], [])
        self.assertEqual(self.mcp(token, "list_knowledge_spaces", user_id=employee["userId"])[2]["error"]["code"], -32602)
        hits = self.tool(token, "search_knowledge", query="夜场")["items"]
        self.assertCountEqual([hit["itemId"] for hit in hits], [str(item_a), str(group)])
        self.assertEqual([hit["itemId"] for hit in self.tool(other, "search_knowledge", query="夜场")["items"]], [str(item_b)])
        citation = next(hit["citation"] for hit in hits if hit["itemId"] == str(item_a))
        target = {"item_id": str(item_a), "version_id": str(version_a)}
        self.assertEqual(self.tool(token, "get_knowledge_excerpt", **target)["url"], citation["url"])
        self.assertEqual(self.request("GET", path_a + "/excerpts/0", cookie=web)[0], 200)
        self.assertEqual(self.replace(employee, {"B": "VIEWER", "GROUP": "VIEWER"})[0], 200)
        self.assertEqual([space["id"] for space in self.tool(token, "list_knowledge_spaces")["items"]],
                         [self.spaces["B"], self.spaces["GROUP"]])
        self.assertEqual([hit["itemId"] for hit in self.tool(token, "search_knowledge", query="夜场",
                                                            space_ids=[self.spaces["B"]])["items"]], [str(item_b)])
        self.assertCountEqual([hit["itemId"] for hit in self.tool(token, "search_knowledge", query="夜场")["items"]],
                              [str(item_b), str(group)])
        self.tool(token, "open_knowledge_page", denied="RESOURCE_NOT_FOUND", **target)
        self.tool(token, "get_knowledge_excerpt", denied="RESOURCE_NOT_FOUND", **target)
        self.assert_denied(web, path_a + "/excerpts/0", 404)
        self.assert_denied(web, path_a + "/download", 404, headers={"Range": "bytes=0-1"})

        pending_code = self.code(web)
        self.change_status(employee, "DISABLED")
        with self.assertLogs("app.workbuddy_auth", level="WARNING") as logs:
            unavailable = self.mcp(token, "search_knowledge", query="夜场")
        self.assertEqual((unavailable[0], unavailable[2]["error"]), (401, "invalid_token"))
        self.assertEqual(self.mcp(token, "list_knowledge_spaces")[0], 401)
        self.assertIn(unavailable[2]["traceId"], logs.output[0])
        self.assertNotIn(token, logs.output[0])
        self.assertEqual(self.rotate(grant)[2]["error"], "invalid_grant")
        self.assertEqual(self.exchange(pending_code)[2]["error"], "invalid_grant")
        self.assert_denied(web, path_a + "/excerpts/0", 401)
        self.change_status(employee, "ACTIVE")
        self.assertEqual(self.claims(token)[0], 401)
        self.assertEqual(self.claims(other)[0], 200)
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM public.auth_session WHERE user_id=%s AND revoked_at IS NULL", (UUID(employee["userId"]),),
        ).fetchone(), (0,))

    def test_password_reset_revokes_unexchanged_codes_and_existing_agent_session(self):
        employee, cookie = self.employee("reset-agent")
        grant = self.authorize_actor(cookie)
        pending = self.code(cookie)
        status, _, reset = self.issue(employee, "RESET")
        self.assertEqual(status, 201, reset)
        self.assertEqual(self.claims(grant["access_token"])[0], 401)
        self.assertEqual(self.rotate(grant)[2]["error"], "invalid_grant")
        self.assertEqual(self.exchange(pending)[2]["error"], "invalid_grant")
        self.assertEqual(self.activate(reset["data"]["token"], NEW_PASSWORD)[0], 204)
        new_cookie, _ = self.sign_in("reset-agent", NEW_PASSWORD)
        new_grant = self.authorize_actor(new_cookie)
        self.assertEqual(self.claims(new_grant["access_token"])[2]["sub"], employee["userId"])
        self.assertEqual(self.claims(grant["access_token"])[0], 401)

    def test_source_and_agent_scope_revocation_are_enforced_per_request(self):
        _, manager = self.role("source-manager", {"A": "SPACE_ADMIN"})
        employee, cookie = self.role("source-reader", {"A": "VIEWER"})
        source_item, source_version, source_path, data = self.agent_file("A", "源资料", "已授权来源正文")
        manual, manual_version, manual_path, _ = self.agent_file("A", "手工资料", "独立正文")
        source, _ = self.source_versions(source_item, [source_version])
        self.bind(source, employee)
        route = f"/api/v1/items/{source_item}/source-acl"
        actions = (source_version, ["VIEW", "PREVIEW", "DOWNLOAD", "AGENT_READ"])
        self.assertEqual(self.put(manager, route, {**self.snapshot_request(actions), "agentAllowed": True})[0], 200)
        token = self.authorize_actor(cookie)["access_token"]
        target = {"item_id": str(source_item), "version_id": str(source_version)}
        origin = self.tool(token, "get_knowledge_excerpt", **target)
        asset = self.ready(cookie, source_path)
        status, headers, bytes_read = self.request("GET", source_path + "/download", cookie=cookie, headers={"Range": "bytes=0-3"})
        self.assertEqual((status, bytes_read), (206, data[:4]))
        self.assertIn(f"versionId={source_version}", origin["url"])
        self.assertEqual(self.put(manager, route, self.snapshot_request(), revision=1)[0], 200)
        self.assertEqual(self.claims(token)[0], 200)
        self.assertEqual(self.tool(token, "search_knowledge", query="源资料")["items"], [])
        self.tool(token, "open_knowledge_page", denied="RESOURCE_NOT_FOUND", **target)
        self.tool(token, "get_knowledge_excerpt", denied="RESOURCE_NOT_FOUND", **target)
        self.assert_denied(cookie, source_path + "/excerpts/0", 404)
        ranges = {"Range": "bytes=4-", "If-Range": headers["ETag"]}
        self.assert_denied(cookie, source_path + "/download", 404, headers=ranges)
        self.assert_denied(cookie, asset, 404, headers=ranges)
        self.assertEqual(self.put(manager, route, {**self.snapshot_request(actions), "agentAllowed": True}, revision=2)[0], 200)
        self.assertEqual(self.tool(token, "get_knowledge_excerpt", **target)["url"], origin["url"])
        self.bind(source, employee, "REVOKED")
        self.tool(token, "get_knowledge_excerpt", denied="RESOURCE_NOT_FOUND", **target)

        self.assertEqual(self.tool(token, "get_knowledge_excerpt", item_id=str(manual))["text"], "独立正文")
        self.db.execute("UPDATE public.kb_item SET agent_allowed=false WHERE id=%s", (manual,))
        self.tool(token, "get_knowledge_excerpt", denied="ACTION_FORBIDDEN", item_id=str(manual), version_id=str(manual_version))
        self.assertEqual(self.request("GET", manual_path + "/excerpts/0", cookie=cookie)[0], 200)

    @unittest.skipUnless(os.environ.get("KB_BROWSER_BINARY"), "set KB_BROWSER_BINARY for the Chromium fixture")
    def test_browser_login_resumes_consent_and_old_reference_is_hidden_after_revoke(self):
        employee, cookie = self.role("browser-reader", {"A": "VIEWER"})
        item, version, _, _ = self.agent_file("A", "浏览器引用", "引用固定版本")
        revoke = {"method": "PUT", "path": f"{USERS}/{employee['userId']}/space-roles",
                  "revision": employee["revision"], "body": {"roles": [], "reason": "Fixture revocation"}}
        token = self.authorize_actor(cookie)["access_token"]
        citation = self.tool(token, "get_knowledge_excerpt", item_id=str(item), version_id=str(version))["url"]
        result = subprocess.run(
            ["node", str(Path(__file__).with_name("local_auth_browser.mjs"))], text=True, encoding="utf-8",
            input=json.dumps({"origin": self.origin, "password": PASSWORD, "workbuddy": {
                "authorize": self.authorize_path(), "citation": citation, "revoke": revoke,
                "adminCookie": self.admin, "adminCsrf": self.admin_csrf,
            }}), capture_output=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
