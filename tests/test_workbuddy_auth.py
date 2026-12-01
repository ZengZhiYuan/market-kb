import base64
import hashlib
import json
import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.client import HTTPConnection
from http.cookies import SimpleCookie
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

from app.org_directory import Department, Role, RoleAssignment
from app.org_sync import synchronize
from app.search_terms import terms
from app.web_auth import SESSION_COOKIE, STATE_COOKIE, digest_token
from app.workbuddy_auth import FLOW_COOKIE, RESOURCE_METADATA, SCOPE, WorkBuddyConfig
from test_item_access import ItemAccessFixture
from test_uploads import MemoryStore


class WorkBuddyAuthTests(ItemAccessFixture, unittest.TestCase):
    def setUp(self):
        self.connector = WorkBuddyConfig(f"wb-fixture-{uuid4().hex}", "local-fixture-client-secret-only",
                                         "https://workbuddy.fixture.invalid/callback?installation=test", "https://kb.fixture.invalid")
        self.verifier = "V" * 64
        self.challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=").decode()
        self.storage = MemoryStore()
        self.blobs = []
        with (
            patch("app.main.WorkBuddyConfig.from_env", return_value=self.connector),
            patch("app.main.OSSStorage.from_env", return_value=self.storage),
        ):
            super().setUp()

    def clean_database(self):
        self.db.execute("DELETE FROM public.auth_session WHERE client_id=%s", (self.connector.client_id,))
        self.db.execute("DELETE FROM public.auth_request WHERE client_id=%s", (self.connector.client_id,))
        super().clean_database()
        self.db.execute("DELETE FROM public.kb_blob WHERE id=ANY(%s::uuid[])", (self.blobs,))

    def http(self, method, path, *, cookies=None, fields=None, authorization=None, payload=None, headers=None):
        headers = dict(headers or {})
        if cookies:
            headers["Cookie"] = "; ".join(f"{key}={value}" for key, value in cookies.items())
        if fields is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if authorization is not None:
            headers["Authorization"] = authorization
        connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            body = urlencode(fields) if fields is not None else json.dumps(payload) if payload is not None else None
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            content = response.read().decode("utf-8")
            if response.headers.get("Content-Type", "").startswith("application/json"):
                content = json.loads(content)
            return response.status, response.headers, content
        finally:
            connection.close()

    def authorize(self, **overrides):
        parameters = {"client_id": self.connector.client_id, "redirect_uri": self.connector.redirect_uri,
                      "response_type": "code", "state": "workbuddy-state-fixture", "scope": SCOPE,
                      "resource": self.connector.audience, "code_challenge": self.challenge, "code_challenge_method": "S256"}
        return self.http("GET", "/oauth/authorize?" + urlencode({**parameters, **overrides}))

    @staticmethod
    def cookie(headers, name):
        return SimpleCookie(headers["Set-Cookie"])[name].value

    def code_for(self, employee, *, web_logged_in=True, session_token=None):
        browser = {SESSION_COOKIE: session_token or self.login_as(employee)[0]} if web_logged_in else {}
        status, headers, _ = self.authorize()
        self.assertEqual(status, 303)
        resume_location = headers["Location"]
        browser[FLOW_COOKIE] = self.cookie(headers, FLOW_COOKIE)
        self.assertEqual(self.http("GET", resume_location)[0], 400)
        if not web_logged_in:
            status, ding_headers, _ = self.http("GET", resume_location, cookies=browser)
            self.assertEqual(status, 302)
            self.provider.user_id = employee
            state = parse_qs(urlsplit(ding_headers["Location"]).query)["state"][0]
            status, login_headers, _ = self.callback(state, self.cookie(ding_headers, STATE_COOKIE))
            self.assertEqual((status, login_headers["Location"]), (303, resume_location))
            browser[SESSION_COOKIE] = self.cookie(login_headers, SESSION_COOKIE)
        status, _, consent = self.http("GET", resume_location, cookies=browser)
        self.assertEqual(status, 200)
        self.assertIn("确认授权", consent)
        resume = parse_qs(urlsplit(resume_location).query)["resume"][0]
        self.assertEqual(self.http("POST", "/oauth/continue", cookies=browser, fields={"resume": resume, "csrf": "wrong"})[0], 403)
        csrf = re.search(r'name="csrf" value="([^"]+)"', consent)[1]
        values = {"resume": resume, "csrf": csrf}
        status, headers, _ = self.http("POST", "/oauth/continue", cookies=browser, fields=values)
        self.assertEqual(status, 303)
        target = urlsplit(headers["Location"])
        self.assertEqual(target.netloc, "workbuddy.fixture.invalid")
        self.assertEqual(target.path, "/callback")
        parameters = parse_qs(target.query)
        self.assertEqual(parameters["iss"], [self.connector.issuer])
        self.assertEqual(parameters["installation"], ["test"])
        self.assertEqual(parameters["state"], ["workbuddy-state-fixture"])
        self.assertEqual(self.http("POST", "/oauth/continue", cookies=browser, fields=values)[0], 400)
        return parameters["code"][0]

    def exchange(self, code, **overrides):
        fields = {"grant_type": "authorization_code", "code": code, "code_verifier": self.verifier,
                  "redirect_uri": self.connector.redirect_uri, "client_id": self.connector.client_id,
                  "client_secret": self.connector.client_secret}
        return self.http("POST", "/oauth/token", fields={**fields, **overrides})

    def claims(self, token):
        return self.http("GET", "/oauth/userinfo", authorization=f"Bearer {token}")

    def basic(self):
        encoded = base64.b64encode(f"{self.connector.client_id}:{self.connector.client_secret}".encode()).decode()
        return f"Basic {encoded}"

    def test_dingtalk_consent_two_employees_and_client_binding(self):
        reader_code = self.code_for("reader", web_logged_in=False)
        manager_code = self.code_for("manager")
        self.assertEqual(self.exchange(reader_code, code_verifier="A" * 64)[2]["error"], "invalid_grant")
        self.assertEqual(self.exchange(reader_code, client_secret="wrong")[2]["error"], "invalid_client")
        self.assertEqual(self.exchange(reader_code, resource=self.connector.issuer + "/other")[2]["error"], "invalid_target")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.exchange, (reader_code, reader_code)))
        self.assertEqual(sorted(status for status, _, _ in results), [200, 400])
        reader = next(body for status, _, body in results if status == 200)
        manager = self.exchange(manager_code)[2]
        self.assertEqual(self.claims(reader["access_token"])[2], {"sub": str(self.users["reader"]), "name": "Park Reader"})
        self.assertEqual(self.claims(manager["access_token"])[2]["sub"], str(self.users["manager"]))
        row = self.db.execute("SELECT credential_digest,refresh_digest,audience,scopes FROM public.auth_session WHERE user_id=%s AND client_kind='MCP'",
                              (self.users["reader"],)).fetchone()
        self.assertEqual(row, (digest_token(reader["access_token"]), digest_token(reader["refresh_token"]), self.connector.audience, [SCOPE]))

    def test_refresh_rotates_and_revocation_keeps_other_employee_active(self):
        reader = self.exchange(self.code_for("reader"))[2]
        manager = self.exchange(self.code_for("manager"))[2]
        refresh = {"grant_type": "refresh_token", "refresh_token": reader["refresh_token"]}
        status, _, replacement = self.http("POST", "/oauth/token", authorization=self.basic(), fields=refresh)
        self.assertEqual(status, 200, replacement)
        self.assertEqual(self.claims(reader["access_token"])[0], 401)
        self.assertEqual(self.http("POST", "/oauth/token", authorization=self.basic(), fields=refresh)[0], 400)
        self.assertEqual(self.claims(replacement["access_token"])[0], 200)
        for _ in range(2):
            self.assertEqual(self.http("POST", "/oauth/revoke", authorization=self.basic(), fields={"token": replacement["refresh_token"]})[0], 200)
        self.assertEqual(self.claims(replacement["access_token"])[0], 401)
        self.assertEqual(self.claims(manager["access_token"])[0], 200)
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.audit_event WHERE actor_user_id=%s AND action='MCP_TOKEN_REVOKED'",
                                         (self.users["reader"],)).fetchone()[0], 1)

    def test_scope_audience_expiry_and_current_employee_are_rechecked(self):
        token = self.exchange(self.code_for("reader"))[2]["access_token"]
        credential = digest_token(token)
        query = "UPDATE public.auth_session SET {} WHERE credential_digest=%s"
        cases = (("audience='https://kb.fixture.invalid/other'", 401), ("audience='https://kb.fixture.invalid/mcp', scopes='{}'", 403),
                 ("scopes=ARRAY['knowledge.read'], created_at=clock_timestamp()-interval '2 hours', expires_at=clock_timestamp()-interval '1 hour'", 401),
                 ("expires_at=clock_timestamp()+interval '1 hour'", 200))
        for update, expected in cases:
            self.db.execute(query.format(update), (credential,))
            self.assertEqual(self.claims(token)[0], expected)
        self.db.execute("UPDATE public.org_sync_state SET last_success_at=clock_timestamp()-interval '1 hour' WHERE corp_id=%s", (self.corp_id,))
        self.assertEqual(self.claims(token)[0], 503)
        self.db.execute("UPDATE public.org_user SET status='DISABLED' WHERE id=%s", (self.users["reader"],))
        self.assertEqual(self.claims(token)[0], 401)

    def test_invalid_callback_no_redirect_and_error_trace_omits_credentials(self):
        for invalid in ({"redirect_uri": "https://foreign.invalid/callback"}, {"scope": "admin"}, {"code_challenge_method": "plain"}):
            status, headers, _ = self.authorize(**invalid)
            self.assertEqual(status, 400)
            self.assertNotIn("Location", headers)
        token = "R" * 43
        with self.assertLogs("app.workbuddy_auth", level="WARNING") as audit:
            status, headers, body = self.claims(token)
        self.assertEqual(status, 401)
        self.assertEqual(body["traceId"], headers["X-Trace-Id"])
        self.assertIn("resource_metadata", headers["WWW-Authenticate"])
        self.assertIn(body["traceId"], audit.output[0])
        self.assertNotIn(token, audit.output[0])
        self.assertNotIn(self.connector.client_secret, audit.output[0])

    def test_oauth_metadata_is_bound_to_configured_resource(self):
        status, _, meta = self.http("GET", "/.well-known/oauth-protected-resource/mcp")
        self.assertEqual((status, meta["resource"]), (200, self.connector.audience))
        status, _, meta = self.http("GET", "/.well-known/oauth-authorization-server")
        self.assertEqual((status, meta["code_challenge_methods_supported"]), (200, ["S256"]))

    def mcp(self, access, method, params=None, *, message_id=1, headers=None):
        message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if message_id is not None:
            message["id"] = message_id
        return self.http("POST", "/mcp", payload=message, authorization=f"Bearer {access}" if access else None,
                         headers={"Accept": "application/json, text/event-stream", **(headers or {})})

    def test_mcp_transport_and_tool_discovery(self):
        status, headers, _ = self.mcp(None, "initialize", {"protocolVersion": "2025-11-25"})
        self.assertEqual(status, 401)
        self.assertIn(self.connector.issuer + RESOURCE_METADATA, headers["WWW-Authenticate"])
        token = self.exchange(self.code_for("reader"))[2]["access_token"]
        status, _, body = self.mcp(token, "initialize", {"protocolVersion": "2025-11-25"})
        self.assertEqual((status, body["result"]["protocolVersion"]), (200, "2025-11-25"))
        self.assertEqual(self.mcp(token, "notifications/initialized", message_id=None)[0], 202)
        tools = self.mcp(token, "tools/list")[2]["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools}, {
            "list_knowledge_spaces", "search_knowledge", "get_knowledge_excerpt", "open_knowledge_page",
        })
        self.assertEqual(self.mcp(token, "tools/list", headers={"Origin": "https://unregistered.invalid"})[0], 403)
        self.assertEqual(self.mcp(token, "tools/list", headers={"MCP-Protocol-Version": "1900-01-01"})[0], 400)
        self.assertEqual(self.http("GET", "/mcp", authorization=f"Bearer {token}")[0], 405)

    def text_for_mcp(self, space, body, start, *, kind="MEETING_TRANSCRIPT", derived_from=None, **policy):
        item = self.new_item(space=space, kind=kind, agent=True, **policy)
        version = self.version(item, derived_from=derived_from)
        self.db.execute("UPDATE public.kb_item SET title=%s WHERE id=%s", ("夜场设备交接", item))
        self.db.execute("UPDATE public.kb_version SET search_title_terms=to_tsvector('simple',%s) WHERE id=%s",
                        (" ".join(terms("夜场设备交接")), version))
        self.db.execute("""INSERT INTO public.kb_search_chunk (version_id,ordinal,text,terms,start_ms,end_ms)
                           VALUES (%s,0,%s,to_tsvector('simple',%s),%s,%s)""", (version, body, " ".join(terms(body)), start, start + 2000))
        self.addCleanup(self.db.execute, "DELETE FROM public.kb_search_chunk WHERE version_id=%s", (version,))
        return item, version

    def tool(self, access, name, arguments):
        status, _, body = self.mcp(access, "tools/call", {"name": name, "arguments": arguments})
        self.assertEqual(status, 200, body)
        return body["result"]

    def web_and_agent(self, employee):
        token, _ = self.login_as(employee)
        status, _, grant = self.exchange(self.code_for(employee, session_token=token))
        self.assertEqual(status, 200, grant)
        return {SESSION_COOKIE: token}, grant["access_token"]

    def attach_original(self, content, *versions):
        key = f"final/uploads/{uuid4()}"
        digest = hashlib.sha256(content).hexdigest()
        blob, = self.db.execute(
            "INSERT INTO public.kb_blob (bucket,object_key,sha256,size_bytes,content_type) VALUES (%s,%s,%s,%s,'text/plain') RETURNING id",
            (self.storage.bucket, key, digest, len(content)),
        ).fetchone()
        self.blobs.append(blob)
        self.storage.objects[key] = content
        self.db.execute("UPDATE public.kb_version SET blob_id=%s WHERE id=ANY(%s)", (blob, list(versions)))
        return key, digest

    def check_search(self, web, mcp, *expected):
        query = "夜场设备"
        status, _, found = self.request("POST", "/api/v1/search", cookies=web, payload={"q": query})
        self.assertEqual(status, 200, found)
        web_hits = found["data"]["items"]
        agent_hits = self.tool(mcp, "search_knowledge", {"query": query})["structuredContent"]["items"]
        for hits in (web_hits, agent_hits):
            self.assertCountEqual([hit["itemId"] for hit in hits], [str(value) for value in expected])
        return {hit["itemId"]: hit["citation"]["url"] for hit in agent_hits}

    def remember_file(self, web, item, version, digest):
        path = f"/api/v1/items/{item}/versions/{version}"
        status, headers, body = self.http("GET", path + "/download", cookies=web, headers={"Range": "bytes=0-3"})
        self.assertEqual(status, 206, body)
        self.assertEqual(headers["ETag"], f'"{digest}"')
        return path, {"Range": "bytes=4-", "If-Range": headers["ETag"]}

    def check_remembered_file(self, web, mcp, item, version, remembered, status, content=None):
        path, headers = remembered
        with patch.object(self.storage, "open", wraps=self.storage.open) as reads:
            code, actual, result = self.http("GET", path + "/download", cookies=web, headers=headers)
            self.assertEqual(code, status, result)
            if status == 206:
                self.assertEqual(result, content[4:].decode())
            else:
                self.assertEqual(result["error"]["code"], "SESSION_EXPIRED" if status == 401 else "RESOURCE_NOT_FOUND")
                self.assertTrue(result["traceId"])
                self.assertNotIn("ETag", actual)
                self.assertNotIn("Content-Range", actual)
                reads.assert_not_called()
        web_status = 200 if status == 206 else status
        for url in (path, path + "/excerpts/0"):
            self.assertEqual(self.request("GET", url, cookies=web)[0], web_status)

        args = {"item_id": str(item), "version_id": str(version)}
        for name, arguments in (("open_knowledge_page", {**args, "action": "download"}), ("get_knowledge_excerpt", args)):
            if status == 401:
                code, _, payload = self.mcp(mcp, "tools/call", {"name": name, "arguments": arguments})
                self.assertEqual((code, payload["error"]), (401, "invalid_token"))
                self.assertTrue(payload["traceId"])
            else:
                payload = self.tool(mcp, name, arguments)
                self.assertEqual(payload["isError"], status != 206)
                data = payload["structuredContent"]
                self.assertTrue(data["traceId"])
                if status == 404:
                    self.assertEqual(data["code"], "RESOURCE_NOT_FOUND")
                elif name == "open_knowledge_page":
                    self.assertIn(f"versionId={version}", data["path"])
                else:
                    self.assertEqual(data["versionId"], str(version))

    def test_mcp_two_employee_visibility_citations_and_revocation(self):
        item_a, version_a = self.text_for_mcp("A", "夜场设备 A 景区内部记录", 12000)
        item_b, version_b = self.text_for_mcp("B", "夜场设备 B 景区内部记录", 21000)
        manager = self.exchange(self.code_for("manager"))[2]["access_token"]
        other = self.exchange(self.code_for("other"))[2]["access_token"]
        for token, item, version, time in ((manager, item_a, version_a, 12000), (other, item_b, version_b, 21000)):
            hits = self.tool(token, "search_knowledge", {"query": "夜场设备"})["structuredContent"]["items"]
            self.assertEqual([hit["itemId"] for hit in hits], [str(item)])
            self.assertIn(f"versionId={version}", hits[0]["citation"]["url"])
            self.assertEqual(hits[0]["citation"]["startMs"], time)
            excerpt = self.tool(token, "get_knowledge_excerpt", {"item_id": str(item), "locator": {"start_ms": time}})
            self.assertEqual(excerpt["structuredContent"]["startMs"], time)
        foreign = self.tool(manager, "get_knowledge_excerpt", {"item_id": str(item_b), "version_id": str(version_b)})
        self.assertTrue(foreign["isError"])
        self.assertNotIn("B 景区内部记录", str(foreign))
        self.assertTrue(self.tool(other, "open_knowledge_page", {"space_id": str(self.spaces["B"]), "action": "manage"})["isError"])
        allowed = self.tool(manager, "open_knowledge_page", {"space_id": str(self.spaces["A"]), "action": "manage"})
        self.assertIn("action=manage", allowed["structuredContent"]["url"])
        self.db.execute("UPDATE public.kb_item SET agent_allowed=false WHERE id=%s", (item_a,))
        self.assertEqual(self.tool(manager, "search_knowledge", {"query": "夜场设备"})["structuredContent"]["items"], [])
        self.assertTrue(self.tool(manager, "get_knowledge_excerpt", {"item_id": str(item_a), "version_id": str(version_a)})["isError"])
        self.assertEqual(self.http("POST", "/oauth/revoke", authorization=self.basic(), fields={"token": other})[0], 200)
        self.assertEqual(self.mcp(other, "tools/list")[0], 401)

    def test_source_revocations_invalidate_cached_web_ranges_and_agent_citations(self):
        connection, scope, source = self.source()
        self.addCleanup(self.db.execute, "DELETE FROM public.outbox_event WHERE aggregate_id=%s", (scope,))
        admin = self.login_as(self.employee_id)
        identities = f"/api/v1/admin/sources/{connection}/user-links"
        code, _, verified = self.write(admin, identities, {
            "externalUserKey": "fixture-external", "userId": str(self.users["reader"]),
            "state": "VERIFIED", "verificationRef": "fixture-proof",
        })
        self.assertEqual(code, 200, verified)
        item, version = self.text_for_mcp("A", "夜场设备 A 景区受限正文", 1000, kind="DOCUMENT", mode="SOURCE", source=source)
        group, publication = self.text_for_mcp("GROUP", "夜场设备 已发布的集团正文", 1000,
                                               kind="DOCUMENT", mode="PUBLISHED", derived_from=version)
        other_item, _ = self.text_for_mcp("B", "夜场设备 B 景区独立正文", 1000)
        for action in ("VIEW", "PREVIEW", "DOWNLOAD", "AGENT_READ"):
            self.grant(item, action, link=verified["data"]["id"], version=version)
            for employee in ("reader", "other"):
                self.grant(group, action, user=employee, version=publication)

        content = b"fixture original file bytes"
        key, digest = self.attach_original(content, version, publication)
        reader_web, reader_mcp = self.web_and_agent("reader")
        other_web, other_mcp = self.web_and_agent("other")
        original = f"/api/v1/items/{item}/versions/{version}"
        shared = f"/api/v1/items/{group}/versions/{publication}"

        cached = self.check_search(reader_web, reader_mcp, item, group)
        self.check_search(other_web, other_mcp, group, other_item)
        self.assertEqual(self.request("GET", original, cookies=other_web)[0], 404)
        paths = ((original, item, version), (shared, group, publication))
        preview_assets = {}
        for path, item_id, version_id in paths:
            self.assertIn(f"/kb/items/{item_id}?versionId={version_id}", cached[str(item_id)])
            status, headers, part = self.http("GET", path + "/download", cookies=reader_web, headers={"Range": "bytes=0-3"})
            self.assertEqual((status, headers["ETag"], part), (206, f'"{digest}"', content[:4].decode()))
            status, _, preview = self.request("GET", path + "/preview", cookies=reader_web)
            self.assertEqual(status, 200, preview)
            preview_assets[version_id] = preview["data"]["path"]
            self.assertEqual(self.http("GET", preview_assets[version_id], cookies=reader_web)[2], content.decode())
            self.assertEqual(self.request("GET", path + "/excerpts/0", cookies=reader_web)[0], 200)
            self.assertFalse(self.tool(reader_mcp, "get_knowledge_excerpt", {
                "item_id": str(item_id), "version_id": str(version_id), "locator": {"ordinal": 0},
            })["isError"])

        def check_old_paths(web, mcp, targets):
            with patch.object(self.storage, "open", wraps=self.storage.open) as opened:
                for path, item_id, version_id in targets:
                    for url in (path, path + "/preview", path + "/excerpts/0", preview_assets[version_id]):
                        status, _, body = self.request("GET", url, cookies=web)
                        self.assertEqual((status, body["error"]["code"]), (404, "RESOURCE_NOT_FOUND"))
                        self.assertTrue(body["traceId"])
                    status, headers, body = self.http("GET", path + "/download", cookies=web, headers={
                        "Range": "bytes=4-", "If-Range": f'"{digest}"',
                    })
                    self.assertEqual((status, body["error"]["code"]), (404, "RESOURCE_NOT_FOUND"))
                    self.assertNotIn("Content-Range", headers)
                    self.assertNotIn("ETag", headers)
                    self.assertTrue(body["traceId"])
                    for tool in ("get_knowledge_excerpt", "open_knowledge_page"):
                        result = self.tool(mcp, tool, {"item_id": str(item_id), "version_id": str(version_id)})
                        self.assertTrue(result["isError"])
                        self.assertEqual(result["structuredContent"]["code"], "RESOURCE_NOT_FOUND")
                        self.assertTrue(result["structuredContent"]["traceId"])
                opened.assert_not_called()

        status, _, personal = self.write(admin, identities, {"externalUserKey": "fixture-external", "state": "REVOKED"})
        self.assertEqual((status, personal["data"]["state"]), (200, "REVOKED"))
        check_old_paths(reader_web, reader_mcp, paths)
        self.check_search(reader_web, reader_mcp)
        self.check_search(other_web, other_mcp, group, other_item)
        status, _, remaining = self.http("GET", shared + "/download", cookies=other_web, headers={
            "Range": "bytes=4-", "If-Range": f'"{digest}"',
        })
        self.assertEqual((status, remaining), (206, content[4:].decode()))

        status, _, revoked = self.write(admin, f"/api/v1/admin/scopes/{scope}", {
            "state": "REVOKED", "authorizationRef": "fixture-scope-revocation", "aclMaxAgeSeconds": 300,
        })
        self.assertEqual((status, revoked["data"]["state"]), (200, "REVOKED"))
        check_old_paths(other_web, other_mcp, ((shared, group, publication),))
        self.check_search(other_web, other_mcp, other_item)
        self.assertEqual(self.storage.objects[key], content)
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM public.kb_search_chunk WHERE version_id=ANY(%s)", ([version, publication],),
        ).fetchone(), (2,))
        for change, event_type in ((personal, "SOURCE_USER_LINK_CHANGED"), (revoked, "SOURCE_SCOPE_CHANGED")):
            self.assertEqual(self.db.execute(
                "SELECT result FROM public.audit_event WHERE trace_id=%s", (change["traceId"],),
            ).fetchone(), ("SUCCESS",))
            self.assertEqual(self.db.execute(
                "SELECT event_type,state FROM public.outbox_event WHERE trace_id=%s", (change["traceId"],),
            ).fetchall(), [(event_type, "QUEUED")])

    def test_transfer_and_departure_recheck_existing_web_and_agent_sessions(self):
        initial = replace(
            self.directory_snapshot,
            departments=(*self.directory_snapshot.departments, Department("21", "Park B", "1")),
            roles=(*self.directory_snapshot.roles, Role("82", "Park B role")),
        )
        synchronize(self.database_url, self.corp_id, lambda: initial)
        unit_b, = self.db.execute(
            "SELECT id FROM public.org_unit WHERE corp_id=%s AND ding_unit_id='21'", (self.corp_id,),
        ).fetchone()
        self.db.execute("INSERT INTO public.kb_space_role (space_id,unit_id,role) VALUES (%s,%s,'VIEWER')",
                        (self.spaces["B"], unit_b))
        item_a, version_a = self.text_for_mcp("A", "夜场设备 A 班次", 1000, kind="DOCUMENT")
        item_b, version_b = self.text_for_mcp("B", "夜场设备 B 班次", 1000, kind="DOCUMENT")
        group, _ = self.text_for_mcp("GROUP", "夜场设备 集团班次", 1000, kind="DOCUMENT")
        content_a, content_b = b"original file for park A", b"original file for park B"
        _, digest_a = self.attach_original(content_a, version_a)
        _, digest_b = self.attach_original(content_b, version_b)
        web, mcp = self.web_and_agent("reader")
        other_web, other_mcp = self.web_and_agent("other")
        cached = self.check_search(web, mcp, item_a, group)
        self.assertIn(f"versionId={version_a}", cached[str(item_a)])
        old_a = self.remember_file(web, item_a, version_a, digest_a)
        self.check_remembered_file(web, mcp, item_a, version_a, old_a, 206, content_a)
        old_b = self.remember_file(other_web, item_b, version_b, digest_b)
        self.check_remembered_file(web, mcp, item_b, version_b, old_b, 404)

        moved = replace(initial, employees=tuple(
            replace(employee, department_ids=("21",), roles=(RoleAssignment("82", ("21",)),))
            if employee.id == "reader" else employee for employee in initial.employees
        ))
        transfer = synchronize(self.database_url, self.corp_id, lambda: moved)
        self.assertEqual((transfer.mode, transfer.changes["sessionsRevoked"]), ("INCREMENTAL", 0))
        status, _, session = self.request("GET", "/api/v1/session", cookies=web)
        self.assertEqual(status, 200, session)
        self.assertEqual(session["data"]["userId"], str(self.users["reader"]))
        self.assertEqual(session["data"]["departmentIds"], ["21"])
        self.assertEqual(session["data"]["roleAssignments"], [{"roleId": "82", "managementDepartmentIds": ["21"]}])
        status, _, profile = self.request("GET", "/api/v1/me", cookies=web)
        self.assertEqual(status, 200, profile)
        self.assertCountEqual([space["id"] for space in profile["data"]["spaces"]],
                              [str(self.spaces["B"]), str(self.spaces["GROUP"])])
        self.check_remembered_file(web, mcp, item_a, version_a, old_a, 404)
        self.check_remembered_file(web, mcp, item_b, version_b, old_b, 206, content_b)
        cached = self.check_search(web, mcp, item_b, group)
        self.assertIn(f"versionId={version_b}", cached[str(item_b)])

        departed = replace(moved, employees=tuple(employee for employee in moved.employees if employee.id != "reader"))
        departure = synchronize(self.database_url, self.corp_id, lambda: departed)
        self.assertEqual(departure.changes["sessionsRevoked"], 2)
        status, _, session = self.request("GET", "/api/v1/session", cookies=web)
        self.assertEqual((status, session["error"]["code"]), (401, "SESSION_EXPIRED"))
        self.assertTrue(session["traceId"])
        self.check_remembered_file(web, mcp, item_b, version_b, old_b, 401)
        self.check_remembered_file(other_web, other_mcp, item_b, version_b, old_b, 206, content_b)
        self.check_search(other_web, other_mcp, item_b, group)
        for change in (transfer, departure):
            trace, = self.db.execute(
                """SELECT trace_id FROM public.audit_event WHERE action='ORG_SYNC' AND result='SUCCESS'
                   AND details->>'corpId'=%s AND details->>'revision'=%s""", (self.corp_id, str(change.revision)),
            ).fetchone()
            self.assertTrue(trace)

    def test_trash_and_restore_recheck_cached_ranges_and_citations_with_existing_sessions(self):
        original, original_version = self.text_for_mcp("A", "夜场设备 景区原件", 1000, kind="DOCUMENT")
        protected, protected_version = self.text_for_mcp("A", "夜场设备 授权资料", 1000, kind="DOCUMENT", mode="PUBLISHED")
        for action in ("VIEW", "PREVIEW", "DOWNLOAD", "AGENT_READ"):
            self.grant(protected, action, user="reader", version=protected_version)
        content = b"original lifecycle fixture"
        key, digest = self.attach_original(content, original_version, protected_version)
        web, mcp = self.web_and_agent("reader")
        other_web, other_mcp = self.web_and_agent("other")
        administrator, csrf = self.login_as("manager")
        cached = self.check_search(web, mcp, original, protected)
        self.assertIn(f"versionId={original_version}", cached[str(original)])
        self.assertIn(f"versionId={protected_version}", cached[str(protected)])
        old_original = self.remember_file(web, original, original_version, digest)
        old_protected = self.remember_file(web, protected, protected_version, digest)

        def change(item, verb, revision, expected_state, action):
            status, _, result = self.request(
                "POST", f"/api/v1/items/{item}/{verb}", cookies={SESSION_COOKIE: administrator}, csrf=csrf,
                headers={"If-Match": f'"{revision}"', "Idempotency-Key": uuid4().hex}, payload={"reason": "local fixture"},
            )
            self.assertEqual(status, 200, result)
            self.assertEqual((result["data"]["state"], result["data"]["revision"]), (expected_state, revision + 1))
            self.assertEqual(self.db.execute(
                "SELECT action,result,resource_id FROM public.audit_event WHERE trace_id=%s", (result["traceId"],),
            ).fetchone(), (action, "SUCCESS", item))

        for item, version, old in ((original, original_version, old_original), (protected, protected_version, old_protected)):
            self.check_remembered_file(web, mcp, item, version, old, 206, content)
            change(item, "trash", 0, "TRASHED", "ITEM_TRASH")
            self.check_remembered_file(web, mcp, item, version, old, 404)
        self.assertEqual(self.request("GET", "/api/v1/session", cookies=web)[0], 200)
        self.check_search(web, mcp)

        change(original, "restore", 1, "ACTIVE", "ITEM_RESTORE")
        change(protected, "restore", 1, "PENDING", "ITEM_RESTORE")
        self.check_remembered_file(web, mcp, original, original_version, old_original, 206, content)
        self.check_remembered_file(web, mcp, protected, protected_version, old_protected, 404)
        self.check_remembered_file(other_web, other_mcp, original, original_version, old_original, 404)
        self.check_search(web, mcp, original)
        self.assertEqual(self.storage.objects[key], content)
