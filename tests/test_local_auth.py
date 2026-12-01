import json
import os
import secrets
import socket
import subprocess
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.cookies import SimpleCookie
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

import uvicorn

from app.local_accounts import UserCreate, bootstrap_admin
from app.local_auth import LOGIN_ACCOUNT_LIMIT, check_password
from app.main import create_app
from app.migrate import migrate
from app.web_auth import SESSION_COOKIE, digest_token
from test_local_identity_migration import IdentityMigrationFixture


PASSWORD = "employee-fixture-initial-password"
NEW_PASSWORD = "employee-fixture-reset-password"
SESSION = "/api/v1/session"
USERS = "/api/v1/admin/users"


class LocalAuthFixture(IdentityMigrationFixture):
    def setUp(self) -> None:
        super().setUp()
        migrate(self.dsn)
        self.initial_admin = bootstrap_admin(self.db, UserCreate.model_validate({
            "loginName": "operator", "displayName": "Fixture administrator",
        }), "bootstrap-trace")
        listener = self.enterContext(socket.socket())
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        self.port = listener.getsockname()[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        with patch.dict(os.environ, {"KB_PUBLIC_ORIGIN": ""}):
            self.app = self.build_app()
        self.start_local_server(self.app, listener)
        self.assertEqual(self.activate(self.initial_admin["token"])[0], 204)
        self.admin, self.admin_csrf = self.sign_in("operator")

    def start_local_server(self, app, listener):
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, lifespan="off", ws="none", access_log=False))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        self.addCleanup(self.stop_server, server, thread)
        deadline = time.monotonic() + 5
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(server.started)

    def build_app(self):
        return create_app(database_url=self.dsn)

    def stop_server(self, server, thread) -> None:
        server.should_exit = True
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())

    def request(self, method, path, *, body=None, cookie=None, headers=None, fields=None):
        values = {"Origin": self.origin} if method != "GET" else {}
        if cookie is not None:
            values["Cookie"] = f"{SESSION_COOKIE}={cookie}"
        if body is not None:
            values["Content-Type"] = "application/json"
            body = json.dumps(body)
        if fields is not None:
            values["Content-Type"] = "application/x-www-form-urlencoded"
            body = urlencode(fields)
        values.update(headers or {})
        connection = HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request(method, path, body=body, headers=values)
            response = connection.getresponse()
            raw = response.read()
            if raw and response.headers.get("Content-Type", "").startswith("application/json"):
                raw = json.loads(raw)
            return response.status, response.headers, raw
        finally:
            connection.close()

    def sign_in(self, login, password=PASSWORD, *, cookie=None):
        status, headers, body = self.request("POST", f"{SESSION}/login", cookie=cookie,
                                             body={"loginName": login, "password": password})
        self.assertEqual(status, 200, body)
        token = SimpleCookie(headers["Set-Cookie"])[SESSION_COOKIE].value
        return token, body["data"]["csrfToken"]

    def activate(self, token, password=PASSWORD):
        return self.request("POST", f"{SESSION}/enrollment/complete", body={"token": token, "newPassword": password})

    def write(self, method, path, body, *, revision=None, key=None):
        headers = {"X-CSRF-Token": self.admin_csrf, "Idempotency-Key": key or uuid4().hex}
        if revision is not None:
            headers["If-Match"] = str(revision)
        return self.request(method, path, body=body, cookie=self.admin, headers=headers)

    def new_user(self, *, historic=None):
        body = {"loginName": "Employee", "displayName": "Fixture employee"}
        if historic:
            body["existingUserId"] = str(historic)
        status, _, payload = self.write("POST", USERS, body)
        self.assertEqual(status, 201, payload)
        return payload["data"]

    def issue(self, user, kind="ACTIVATE", *, key=None):
        return self.write("POST", f"{USERS}/{user['userId']}/enrollment", {"kind": kind, "reason": "Approved fixture"},
                          revision=user["revision"], key=key)

    def enrolled_user(self):
        initial = self.new_user()
        credential = self.issue(initial)[2]["data"]
        self.assertEqual(self.activate(credential["token"])[0], 204)
        return self.request("GET", f"{USERS}/{initial['userId']}", cookie=self.admin)[2]["data"]

    def stored_agent_credentials(self, user):
        bearer, refresh, code = (secrets.token_urlsafe(32) for _ in range(3))
        self.db.execute(
            """
            INSERT INTO public.auth_session (user_id,client_id,client_kind,identity_source,credential_digest,expires_at,
                                             refresh_digest,refresh_expires_at,audience)
            VALUES (%s,'mcp-fixture','MCP','LOCAL',%s,now()+interval '10 minutes',%s,now()+interval '1 hour','https://kb.test/mcp')
            """, (user, digest_token(bearer), digest_token(refresh)),
        )
        self.db.execute(
            """
            INSERT INTO public.auth_request (kind,digest,client_id,redirect_uri,user_id,expires_at,identity_source)
            VALUES ('OAUTH_CODE',%s,'mcp-fixture','https://app.test/callback',%s,now()+interval '10 minutes','LOCAL')
            """, (digest_token(code), user),
        )
        return bearer, refresh, code

    def assert_agent_revoked(self, credentials):
        bearer, refresh, code = credentials
        self.assertEqual(self.db.execute(
            "SELECT revoked_at IS NOT NULL FROM public.auth_session WHERE credential_digest=%s OR refresh_digest=%s",
            (digest_token(bearer), digest_token(refresh)),
        ).fetchall(), [(True,)])
        self.assertEqual(self.db.execute("SELECT consumed_at IS NOT NULL FROM public.auth_request WHERE digest=%s",
                                         (digest_token(code),)).fetchone(), (True,))


class LocalAuthIntegrationTests(LocalAuthFixture):
    def test_enrollment_and_reset_accept_eight_characters(self) -> None:
        page = self.request("GET", "/kb/login")[2]
        self.assertIn(b'name="newPassword" autocomplete="new-password" minlength="8"', page)
        user = self.new_user()
        activation = self.issue(user)[2]["data"]["token"]
        self.assertEqual(self.activate(activation, "Seven7!")[0], 400)
        self.assertEqual(self.activate(activation, "Eight8!A")[0], 204)
        cookie, _ = self.sign_in("employee", "Eight8!A")

        status, _, current = self.request("GET", f"{USERS}/{user['userId']}", cookie=self.admin)
        self.assertEqual(status, 200, current)
        reset = self.issue(current["data"], kind="RESET")[2]["data"]["token"]
        self.assertEqual(self.activate(reset, "Seven7!")[0], 400)
        self.assertEqual(self.activate(reset, "Eight8!B")[0], 204)
        self.assertEqual(self.request("GET", SESSION, cookie=cookie)[0], 401)
        self.sign_in("employee", "Eight8!B")

    def test_bootstrap_account_management_and_activation_replay(self) -> None:
        self.assertEqual(self.request("GET", "/healthz")[2]["schemaVersion"], len(self.migrations))
        login_page = self.request("GET", "/kb/login")
        self.assertEqual((login_page[0], login_page[1]["Cache-Control"]), (200, "no-store"))
        self.assertIn(b"/kb/assets/identity.js", login_page[2])
        self.assertEqual(self.request("GET", "/auth/dingtalk/login")[0], 404)
        historic, = self.db.execute("INSERT INTO public.kb_user (display_name,status) VALUES ('Historic','DISABLED') RETURNING id").fetchone()
        user = self.new_user(historic=historic)
        self.assertEqual((user["userId"], user["status"]), (str(historic), "PENDING"))
        self.assertEqual(self.write("POST", USERS, {"loginName": "ＥＭＰＬＯＹＥＥ", "displayName": "Duplicate"})[2]["error"]["code"],
                         "LOGIN_NAME_CONFLICT")
        self.assertEqual(self.request("POST", f"{SESSION}/login", body={"loginName": "employee", "password": PASSWORD})[0], 401)
        key = uuid4().hex
        status, headers, issued = self.issue(user, key=key)
        self.assertEqual((status, headers["Cache-Control"]), (201, "no-store"))
        token = issued["data"]["token"]
        replay = self.issue(user, key=key)[2]
        self.assertEqual(replay["traceId"], issued["traceId"])
        self.assertNotIn("token", replay["data"])
        self.assertEqual(self.db.execute("SELECT token_digest FROM public.auth_enrollment WHERE user_id=%s", (historic,)).fetchone(),
                         (digest_token(token),))
        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(self.activate, [token, token]))
        self.assertCountEqual([status for status, _, _ in outcomes], [204, 400])
        self.assertEqual(self.activate(token)[2]["error"]["code"], "ENROLLMENT_INVALID")
        password_hash, = self.db.execute("SELECT password_hash FROM public.kb_user WHERE id=%s", (historic,)).fetchone()
        self.assertTrue(password_hash.startswith("$argon2id$"))
        session, _ = self.sign_in("ｅｍｐｌｏｙｅｅ")
        self.assertEqual(self.request("GET", USERS, cookie=session)[0], 403)
        self.assertEqual(self.request("GET", f"{USERS}?limit=1", cookie=self.admin)[0], 200)

    def test_cookie_rotation_logout_and_session_expiration(self) -> None:
        self.enrolled_user()
        original, _ = self.sign_in("employee")
        current, csrf = self.sign_in("employee", cookie=original)
        self.assertNotEqual(current, original)
        self.assertEqual(self.request("GET", SESSION, cookie=original)[0], 401)
        self.assertEqual(self.request("GET", SESSION, cookie=current)[0], 200)
        self.assertEqual(self.request("POST", f"{SESSION}/logout", cookie=current)[0], 403)
        status, headers, _ = self.request("POST", f"{SESSION}/logout", cookie=current, headers={"X-CSRF-Token": csrf})
        self.assertEqual(status, 204)
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.assertEqual(self.request("GET", SESSION, cookie=current)[0], 401)
        expired, _ = self.sign_in("employee")
        self.db.execute("UPDATE public.auth_session SET created_at=now()-interval '10 hours',expires_at=now()-interval '1 hour' WHERE credential_digest=%s",
                        (digest_token(expired),))
        self.assertEqual(self.request("GET", SESSION, cookie=expired)[2]["error"]["code"], "SESSION_EXPIRED")
        status, headers, _ = self.request("POST", f"{SESSION}/login", body={"loginName": "employee", "password": PASSWORD})
        self.assertEqual(status, 200)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=lax", headers["Set-Cookie"])

    def test_reset_and_disable_revoke_web_tokens_and_pending_credentials(self) -> None:
        user = self.enrolled_user()
        path = f"{USERS}/{user['userId']}"
        old, _ = self.sign_in("employee")
        other, _ = self.sign_in("employee")
        old_agent = self.stored_agent_credentials(user["userId"])
        reset = self.issue(user, "RESET")[2]["data"]
        for cookie in (old, other):
            self.assertEqual(self.request("GET", SESSION, cookie=cookie)[0], 401)
        self.assert_agent_revoked(old_agent)
        self.assertEqual(self.request("POST", f"{SESSION}/login", body={"loginName": "employee", "password": PASSWORD})[0], 401)
        self.assertEqual(self.activate(reset["token"], NEW_PASSWORD)[0], 204)
        self.assertEqual(self.activate(reset["token"], NEW_PASSWORD)[0], 400)
        new, _ = self.sign_in("employee", NEW_PASSWORD)
        self.assertEqual(self.request("GET", SESSION, cookie=old)[0], 401)
        latest = self.request("GET", path, cookie=self.admin)[2]["data"]
        agent = self.stored_agent_credentials(user["userId"])
        disabled = self.write("PATCH", path, {"status": "DISABLED", "reason": "Offboarding"}, revision=latest["revision"])[2]["data"]
        self.assertEqual(disabled["status"], "DISABLED")
        self.assertEqual(self.request("GET", SESSION, cookie=new)[0], 401)
        self.assert_agent_revoked(agent)
        enabled = self.write("PATCH", path, {"status": "ACTIVE", "reason": "Reapproved"}, revision=disabled["revision"])[2]["data"]
        self.assertEqual(enabled["status"], "PENDING")
        self.assertEqual(self.request("POST", f"{SESSION}/login", body={"loginName": "employee", "password": NEW_PASSWORD})[0], 401)
        enrollment = self.issue(enabled)[2]["data"]
        final = self.write("PATCH", path, {"status": "DISABLED", "reason": "Approval withdrawn"}, revision=enrollment["revision"])[2]["data"]
        self.assertEqual(final["status"], "DISABLED")
        self.assertEqual(self.activate(enrollment["token"])[0], 400)

    def test_resend_expiration_rate_limit_origin_and_failure_logs(self) -> None:
        user = self.new_user()
        first = self.issue(user)[2]["data"]
        second = self.issue(first)[2]["data"]
        self.assertEqual(self.activate(first["token"])[0], 400)
        self.db.execute("UPDATE public.auth_enrollment SET created_at=now()-interval '2 hours',expires_at=now()-interval '1 hour' WHERE id=%s",
                        (second["credentialId"],))
        self.assertEqual(self.activate(second["token"])[0], 400)
        body = {"loginName": "employee", "password": "wrong-secret-from-test"}
        status, _, error = self.request("POST", f"{SESSION}/login", body=body, headers={"Origin": "https://other.test"})
        self.assertEqual(status, 403)
        self.assertTrue(error["traceId"])
        with self.assertLogs("app.web_auth", level="WARNING") as lines:
            for _ in range(LOGIN_ACCOUNT_LIMIT):
                status, _, invalid = self.request("POST", f"{SESSION}/login", body=body)
                self.assertEqual((status, invalid["error"]["code"]), (401, "INVALID_CREDENTIALS"))
            status, headers, limited = self.request("POST", f"{SESSION}/login", body=body)
            self.assertEqual((status, limited["error"]["code"]), (429, "RATE_LIMITED"))
            self.assertGreater(int(headers["Retry-After"]), 0)
            unknown = self.request("POST", f"{SESSION}/login", body={**body, "loginName": "unknown"})[2]
            self.assertEqual(unknown["error"], invalid["error"])
        self.assertNotIn(body["password"], "\n".join(lines.output))
        self.assertIn(limited["traceId"], "\n".join(lines.output))
        audit = self.snapshot("audit_event")
        self.assertFalse(any(secret in str(audit) for secret in (first["token"], second["token"], PASSWORD)))

    def test_in_flight_login_cannot_finish_after_account_disable(self) -> None:
        user = self.enrolled_user()
        hash_checked, resume = Event(), Event()

        def pause_after_check(*args):
            result = check_password(*args)
            hash_checked.set()
            if not resume.wait(timeout=5):
                raise RuntimeError("Fixture did not release password verification")
            return result

        with patch("app.local_auth.check_password", side_effect=pause_after_check), ThreadPoolExecutor(max_workers=1) as executor:
            login = executor.submit(self.request, "POST", f"{SESSION}/login", body={"loginName": "employee", "password": PASSWORD})
            try:
                self.assertTrue(hash_checked.wait(timeout=5))
                status, _, _ = self.write("PATCH", f"{USERS}/{user['userId']}", {"status": "DISABLED", "reason": "Concurrent stop"},
                                          revision=user["revision"])
                self.assertEqual(status, 200)
            finally:
                resume.set()
            status, headers, response = login.result(timeout=5)
        self.assertEqual((status, response["error"]["code"]), (401, "INVALID_CREDENTIALS"))
        self.assertIsNone(headers["Set-Cookie"])

    def test_https_origin_requires_origin_match_and_sets_secure_cookie(self) -> None:
        self.app.state.local_public_origin = "https://kb.fixture.test"
        body = {"loginName": "operator", "password": PASSWORD}
        self.assertEqual(self.request("POST", f"{SESSION}/login", body=body, headers={"Origin": self.origin})[0], 403)
        status, headers, _ = self.request("POST", f"{SESSION}/login", body=body,
                                          headers={"Origin": "https://kb.fixture.test"})
        self.assertEqual(status, 200)
        self.assertTrue(SimpleCookie(headers["Set-Cookie"])[SESSION_COOKIE]["secure"])

    @unittest.skipUnless(os.environ.get("KB_BROWSER_BINARY"), "set KB_BROWSER_BINARY for the Chromium fixture")
    def test_browser_opens_activates_and_signs_in_employee(self) -> None:
        source, = self.db.execute(
            """
            INSERT INTO public.source_connection (provider,provider_tenant_key,credential_ref)
            VALUES ('FEISHU','browser-tenant','fixture:private') RETURNING id
            """,
        ).fetchone()
        rooms = {code: str(space) for code, space in self.db.execute(
            """
            INSERT INTO public.kb_space (code,name,kind) VALUES
                ('A','景区 A','PARK'),('B','景区 B','PARK'),('GROUP','集团共享','GROUP') RETURNING code,id
            """,
        )}
        self.db.execute(
            """
            INSERT INTO public.kb_item (space_id,kind,title,name_key,state)
            VALUES (%s,'FOLDER','A 景区活动资料','park-a-fixture','ACTIVE')
            """, (rooms["A"],),
        )
        item, = self.db.execute(
            """
            INSERT INTO public.kb_item (space_id,kind,title,name_key)
            VALUES (%s,'DOCUMENT','夜场运营手册','park-a-guide') RETURNING id
            """, (rooms["A"],),
        ).fetchone()
        version, = self.db.execute(
            """
            INSERT INTO public.kb_version (item_id,version_no,body_text,released_at)
            VALUES (%s,1,'浏览器夹具资料',now()) RETURNING id
            """, (item,),
        ).fetchone()
        self.db.execute("UPDATE public.kb_item SET current_version_id=%s,state='ACTIVE' WHERE id=%s", (version, item))
        result = subprocess.run(["node", str(Path(__file__).with_name("local_auth_browser.mjs"))], text=True, encoding="utf-8",
                                input=json.dumps({"origin": self.origin, "password": PASSWORD, "source": str(source), "spaces": rooms}),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
