import base64
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
from http.cookies import SimpleCookie
from queue import Empty, Queue
from threading import Event, Thread
from time import monotonic
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi.responses import HTMLResponse

from app.main import create_app
from app.web_auth import SESSION_COOKIE
from app.workbuddy_auth import FLOW_COOKIE, SCOPE, CodexConfig, OAuthFailure, WorkBuddyConfig, exchange_code
from test_local_workbuddy import LocalWorkBuddyFixture


class CodexMcpTests(LocalWorkBuddyFixture):
    def build_app(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.callback_port = listener.getsockname()[1]
        self.connector = WorkBuddyConfig("fixture-workbuddy", "workbuddy-fixture-confidential-secret",
                                         self.origin + "/fixture/callback", self.origin)
        self.codex = CodexConfig("fixture-codex", "codex-fixture-cursor-signing-secret",
                                 f"http://127.0.0.1:{self.callback_port}/callback", self.origin)
        app = create_app(database_url=self.dsn, storage=self.storage, workbuddy=self.connector, codex=self.codex)
        app.add_api_route("/fixture/callback", lambda: HTMLResponse("<title>Test callback</title>"), methods=["GET"])
        return app

    def codex_authorize(self, **overrides):
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=").decode()
        values = {"client_id": self.codex.client_id, "redirect_uri": self.codex.redirect_uri,
                  "response_type": "code", "state": "codex-fixture-state", "scope": SCOPE, "resource": self.codex.audience,
                  "code_challenge": challenge, "code_challenge_method": "S256"}
        return "/codex/oauth/authorize?" + urlencode({**values, **overrides})

    def authorize_browser(self, cookie, start):
        status, headers, _ = self.request("GET", start)
        self.assertEqual(status, 303)
        flow = SimpleCookie(headers["Set-Cookie"])[FLOW_COOKIE]
        self.assertEqual(flow["path"], "/codex/oauth")
        continuation = headers["Location"]
        resume = parse_qs(urlsplit(continuation).query)["resume"][0]
        status, login, _ = self.request("GET", continuation, headers={"Cookie": f"{FLOW_COOKIE}={flow.value}"})
        self.assertEqual((status, login["Location"]), (303, f"/kb/login?codexResume={resume}"))
        browser = {"Cookie": f"{FLOW_COOKIE}={flow.value}; {SESSION_COOKIE}={cookie}"}
        self.assertEqual(self.request("GET", f"/oauth/continue?resume={resume}", headers=browser)[0], 400)
        status, _, html = self.request("GET", continuation, headers=browser)
        self.assertEqual(status, 200)
        self.assertIn("授权 Codex", html.decode())
        self.assertIn('action="/codex/oauth/continue"', html.decode())
        csrf = re.search(r'name="csrf" value="([^"]+)"', html.decode())[1]
        status, headers, _ = self.request("POST", "/codex/oauth/continue", headers=browser, fields={"resume": resume, "csrf": csrf})
        self.assertEqual(status, 303)
        return headers["Location"]

    def codex_rpc(self, token, method, **params):
        headers = {"Authorization": f"Bearer {token}"} if token else None
        return self.request("POST", "/codex/mcp", headers=headers,
                            body={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

    def codex_token(self, **fields):
        return self.request("POST", "/codex/oauth/token", fields={"client_id": self.codex.client_id, **fields})

    def test_public_pkce_metadata_and_host_isolation(self):
        status, headers, _ = self.codex_rpc(None, "initialize", protocolVersion="2025-11-25")
        self.assertEqual(status, 401)
        self.assertIn(f'{self.origin}/.well-known/oauth-protected-resource/codex/mcp', headers["WWW-Authenticate"])
        resource = self.request("GET", self.codex.resource_metadata)[2]
        self.assertEqual((resource["resource"], resource["authorization_servers"]), (self.codex.audience, [self.origin + "/codex"]))
        metadata = self.request("GET", "/.well-known/oauth-authorization-server/codex")[2]
        self.assertEqual(metadata["issuer"], self.origin + "/codex")
        self.assertEqual(metadata["token_endpoint_auth_methods_supported"], ["none"])
        self.assertEqual(metadata["authorization_endpoint"], self.origin + "/codex/oauth/authorize")
        self.assertEqual(metadata["token_endpoint"], self.origin + "/codex/oauth/token")
        self.assertTrue(metadata["authorization_response_iss_parameter_supported"])
        self.assertEqual(metadata["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(self.request("GET", self.codex_authorize(code_challenge=""))[0], 400)
        self.assertEqual(self.request("GET", self.codex_authorize(redirect_uri=self.codex.redirect_uri + "?other=1"))[0], 400)
        self.assertEqual(self.request("GET", self.codex_authorize(resource=self.connector.audience))[0], 400)

        employee, web = self.role("codex-user", {"A": "VIEWER", "GROUP": "VIEWER"})
        _, neighbor = self.role("workbuddy-user", {"B": "VIEWER"})
        workbuddy = self.authorize_actor(neighbor)
        callback = urlsplit(self.authorize_browser(web, self.codex_authorize()))
        query = parse_qs(callback.query)
        self.assertEqual(callback._replace(query="").geturl(), self.codex.redirect_uri)
        self.assertEqual((query["state"], query["iss"]), (["codex-fixture-state"], [self.origin + "/codex"]))
        fields = {"grant_type": "authorization_code", "code": query["code"][0], "code_verifier": self.verifier,
                  "redirect_uri": self.codex.redirect_uri, "resource": self.codex.audience}
        self.assertEqual(self.codex_token(**{**fields, "code_verifier": "A" * 64})[2]["error"], "invalid_grant")
        self.assertEqual(self.codex_token(**fields, client_secret=self.codex.client_secret)[0], 401)
        self.assertEqual(self.exchange(query["code"][0], code_verifier=self.verifier)[2]["error"], "invalid_grant")
        status, _, grant = self.codex_token(**fields)
        self.assertEqual(status, 200, grant.get("error"))
        self.assertEqual(self.codex_token(**fields)[2]["error"], "invalid_grant")
        token = grant["access_token"]
        self.assertEqual(self.claims(token)[0], 401)
        self.assertEqual(self.codex_rpc(workbuddy["access_token"], "tools/list")[0], 401)
        self.assertEqual(self.request("GET", "/codex/oauth/userinfo", headers={"Authorization": f"Bearer {token}"})[2]["sub"],
                         employee["userId"])
        self.assertEqual(self.codex_rpc(token, "initialize", protocolVersion="2025-11-25")[0], 200)
        tool_list = self.codex_rpc(token, "tools/list")[2]["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tool_list}, set((
            "list_knowledge_spaces", "search_knowledge", "get_knowledge_excerpt", "open_knowledge_page",
        )))

        def spaces(current):
            response = self.codex_rpc(current, "tools/call", name="list_knowledge_spaces")[2]
            return [row["code"] for row in response["result"]["structuredContent"]["items"]]

        self.assertEqual(spaces(token), ["A", "GROUP"])
        item, version, version_path, _ = self.agent_file("A", "Codex 夜场验收", "夜场资料")
        response = self.codex_rpc(token, "tools/call", name="open_knowledge_page",
                                  arguments={"item_id": str(item), "version_id": str(version)})[2]
        link = response["result"]["structuredContent"]["url"]
        self.assertTrue(link.startswith(self.origin + "/kb/items/"), link)
        self.assertEqual(self.replace(employee, {"B": "VIEWER"})[0], 200)
        self.assertEqual(spaces(token), ["B"])
        self.assertEqual(self.request("GET", version_path + "/download", cookie=web, headers={"Range": "bytes=0-1"})[0], 404)
        denial = self.codex_rpc(token, "tools/call", name="get_knowledge_excerpt",
                                arguments={"item_id": str(item), "version_id": str(version)})[2]["result"]
        self.assertTrue(denial["isError"])
        self.assertEqual(denial["structuredContent"]["code"], "RESOURCE_NOT_FOUND")
        self.assertEqual(self.rotate(grant)[2]["error"], "invalid_grant")
        status, _, renewed = self.codex_token(grant_type="refresh_token", refresh_token=grant["refresh_token"])
        self.assertEqual(status, 200, renewed.get("error"))
        self.assertEqual(self.codex_rpc(token, "tools/list")[0], 401)
        self.assertEqual(spaces(renewed["access_token"]), ["B"])
        self.change_status(employee, "DISABLED")
        self.assertEqual(self.codex_rpc(renewed["access_token"], "tools/list")[0], 401)
        self.assertEqual(self.codex_token(grant_type="refresh_token", refresh_token=renewed["refresh_token"])[2]["error"], "invalid_grant")
        self.assertEqual(self.claims(workbuddy["access_token"])[0], 200)

    def test_native_codex_starts_the_registered_authorization_flow(self):
        executable = os.environ.get("KB_CODEX_BINARY")
        if not executable:
            self.skipTest("set KB_CODEX_BINARY for the native Codex OAuth check")
        name = "songcheng_kb_fixture_" + secrets.token_hex(6)
        namespace = f"mcp_servers.{name}"
        options = {
            "url": self.codex.audience,
            "oauth.client_id": self.codex.client_id,
            "oauth.callback_url": self.codex.redirect_uri,
            "oauth.callback_port": self.callback_port,
            "scopes": [SCOPE],
        }
        args = [executable, "mcp", "login", name, "--no-browser"]
        for key, value in options.items():
            args.extend(("-c", f"{namespace}.{key}={json.dumps(value)}"))
        lines = Queue()
        exchanged = Event()

        def verify_without_persisting(connection, form, config, corp, access, refresh):
            exchange_code(connection, form, config, corp, access, refresh)
            exchanged.set()
            # The real exchange validator ran. Roll back and keep disposable credentials out of the Codex profile.
            raise OAuthFailure(form.trace, "invalid_grant", "CODEX_FIXTURE_EXCHANGE_CONFIRMED")

        with (patch("app.workbuddy_auth.exchange_code", side_effect=verify_without_persisting),
              subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding="utf-8", errors="replace") as client):
            def read_lines():
                for line in client.stdout:
                    lines.put(line)

            output = Thread(target=read_lines, daemon=True)
            output.start()
            try:
                deadline = monotonic() + 15
                found = None
                stopped = []
                while found is None and monotonic() < deadline:
                    try:
                        line = lines.get(timeout=1).strip()
                    except Empty:
                        if client.poll() is not None:
                            break
                        continue
                    if line.startswith(self.origin + "/codex/oauth/authorize?"):
                        found = line
                    else:
                        stopped.append(line)
                self.assertIsNotNone(found, "\n".join(stopped))
                url = urlsplit(found)
                query = parse_qs(url.query)
                expected = {"client_id": [self.codex.client_id], "redirect_uri": [self.codex.redirect_uri],
                            "code_challenge_method": ["S256"], "resource": [self.codex.audience], "scope": [SCOPE]}
                self.assertEqual({name: query.get(name) for name in expected}, expected)
                self.assertTrue(query.get("state"))
                self.assertTrue(query.get("code_challenge"))
                _, web = self.role("native-codex", {"A": "VIEWER"})
                callback = self.authorize_browser(web, url.path + "?" + url.query)
                self.assertEqual(parse_qs(urlsplit(callback).query)["state"], query["state"])
                client.stdin.write(callback + "\n")
                client.stdin.flush()
                self.assertTrue(exchanged.wait(10), "Codex did not post a valid authorization-code exchange")
                self.assertNotEqual(client.wait(timeout=5), 0)
            finally:
                if client.poll() is None:
                    client.terminate()
                client.wait(timeout=5)
                output.join(timeout=5)
