import json
import logging
import socket
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.client import HTTPConnection
from http.cookies import SimpleCookie
from threading import Event, Thread
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import psycopg
import uvicorn

from app.config import require_database_url
from app.dingtalk import DingTalkClient, DingTalkConfig, DingTalkProviderError
from app.main import create_app
from app.org_directory import Department, DirectorySnapshot, Employee, Role, RoleAssignment
from app.org_sync import OrgSyncError, reconcile_memberships, synchronize
from app.web_auth import SESSION_COOKIE, STATE_COOKIE


class DingTalkFixture:
    def __init__(self, config: DingTalkConfig, user_id: str) -> None:
        self.config = config
        self.selected_corp = config.corp_id
        self.user_id = user_id
        self.fail_token_exchange = False
        self.calls = []

    def send(self, step, request):
        self.calls.append(step)
        url = urlsplit(request.full_url)
        headers = {key.lower(): value for key, value in request.header_items()}
        body = json.loads(request.data) if request.data is not None else None
        if step == "user_token":
            assert url.path == "/v1.0/oauth2/userAccessToken"
            assert body["clientId"] == self.config.client_id
            assert body["clientSecret"] == self.config.client_secret
            assert body["grantType"] == "authorization_code"
            assert request.get_method() == "POST"
            if self.fail_token_exchange:
                raise DingTalkProviderError(step, "HTTP_ERROR", 429)
            return {"accessToken": "fixture-user-access-token", "corpId": self.selected_corp}
        if step == "profile":
            assert url.path == "/v1.0/contact/users/me"
            assert headers["x-acs-dingtalk-access-token"] == "fixture-user-access-token"
            assert request.get_method() == "GET"
            return {"unionId": "fixture-union-id", "nick": "Untrusted provider display name"}
        if step == "app_token":
            assert url.path == "/v1.0/oauth2/accessToken"
            assert body == {"appKey": self.config.client_id, "appSecret": self.config.client_secret}
            return {"accessToken": "fixture-app-access-token"}
        assert step == "employee"
        assert url.path == "/topapi/user/getbyunionid"
        assert parse_qs(url.query)["access_token"] == ["fixture-app-access-token"]
        assert body == {"unionid": "fixture-union-id"}
        return {"errcode": 0, "result": {"userid": self.user_id}}


class WebAuthFixture:
    @classmethod
    def setUpClass(cls) -> None:
        cls.database_url = require_database_url("TEST_DATABASE_URL")

    def setUp(self) -> None:
        self.db = self.enterContext(psycopg.connect(self.database_url, autocommit=True, connect_timeout=5))
        self.corp_id = f"fixture-corp-{uuid4().hex}"
        self.client_id = f"fixture-app-{uuid4().hex}"
        self.employee_id = "fixture-employee"
        self.db.execute(
            "INSERT INTO public.org_sync_state (corp_id, status, last_success_at) VALUES (%s, 'READY', CURRENT_TIMESTAMP)",
            (self.corp_id,),
        )
        self.addCleanup(self.clean_database)
        self.user_pk = self.db.execute(
            """
            INSERT INTO public.org_user (corp_id, ding_user_id, display_name, status)
            VALUES (%s, %s, 'Fixture Employee', 'ACTIVE') RETURNING id
            """,
            (self.corp_id, self.employee_id),
        ).fetchone()[0]

        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        self.port = listener.getsockname()[1]
        self.config = DingTalkConfig(
            corp_id=self.corp_id,
            client_id=self.client_id,
            client_secret="fixture-secret-never-logged",
            redirect_uri=f"http://127.0.0.1:{self.port}/auth/dingtalk/callback",
        )
        self.provider = DingTalkFixture(self.config, self.employee_id)
        oauth = DingTalkClient(self.config, send=self.provider.send)
        self.app = create_app(database_url=self.database_url, dingtalk=oauth)
        self.start_app(self.app, listener)

    def start_app(self, app, listener):
        access_logger = logging.getLogger("uvicorn.access")
        handler = logging.NullHandler()
        access_logger.addHandler(handler)
        self.addCleanup(access_logger.removeHandler, handler)
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, lifespan="off", ws="none", access_log=True))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        self.addCleanup(self.stop_server, server, thread)
        deadline = time.monotonic() + 5
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(server.started)

    def stop_server(self, server, thread) -> None:
        server.should_exit = True
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())

    def clean_database(self) -> None:
        with self.db.transaction():
            self.db.execute(
                """
                DELETE FROM public.audit_event
                WHERE actor_user_id IN (SELECT id FROM public.org_user WHERE corp_id = %s)
                   OR (action = 'ORG_SYNC' AND details ->> 'corpId' = %s)
                """,
                (self.corp_id, self.corp_id),
            )
            self.db.execute("DELETE FROM public.auth_session WHERE client_id = %s", (self.client_id,))
            self.db.execute("DELETE FROM public.auth_request WHERE client_id = %s", (self.client_id,))
            self.db.execute("DELETE FROM public.org_membership WHERE corp_id = %s", (self.corp_id,))
            self.db.execute("DELETE FROM public.org_user WHERE corp_id = %s", (self.corp_id,))
            self.db.execute("DELETE FROM public.org_unit WHERE corp_id = %s", (self.corp_id,))
            self.db.execute("DELETE FROM public.org_sync_state WHERE corp_id = %s", (self.corp_id,))

    def request(self, method, path, *, cookies=None, csrf=None, headers=None, payload=None):
        headers = dict(headers or {})
        if cookies:
            headers["Cookie"] = "; ".join(f"{key}={value}" for key, value in cookies.items())
        if csrf is not None:
            headers["X-CSRF-Token"] = csrf
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload)
        connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, response.headers, json.loads(raw) if raw else None
        finally:
            connection.close()

    def begin_login(self, *, cookies=None):
        status, headers, _ = self.request("GET", "/auth/dingtalk/login", cookies=cookies)
        self.assertEqual(status, 302)
        authorization_url = urlsplit(headers["Location"])
        self.assertEqual(authorization_url.hostname, "login.dingtalk.com")
        parameters = parse_qs(authorization_url.query)
        self.assertEqual(parameters["scope"], ["openid corpid"])
        self.assertEqual(parameters["redirect_uri"], [self.config.redirect_uri])
        jar = SimpleCookie(headers["Set-Cookie"])
        self.assertTrue(jar[STATE_COOKIE]["httponly"])
        self.assertEqual(jar[STATE_COOKIE]["samesite"].lower(), "lax")
        return parameters["state"][0], jar[STATE_COOKIE].value

    def callback(self, state, browser_token, *, code=None, session_token=None):
        parameters = {"state": state, "authCode": code or f"fixture-auth-code-{uuid4().hex}"}
        cookies = {STATE_COOKIE: browser_token}
        if session_token is not None:
            cookies[SESSION_COOKIE] = session_token
        path = "/auth/dingtalk/callback?" + urlencode(parameters)
        return self.request("GET", path, cookies=cookies)

    def sign_in(self):
        state, browser = self.begin_login()
        status, headers, _ = self.callback(state, browser)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/api/v1/session")
        session_cookie = SimpleCookie(headers["Set-Cookie"])[SESSION_COOKIE]
        self.assertTrue(session_cookie["httponly"])
        self.assertEqual(session_cookie["samesite"].lower(), "lax")
        self.assertEqual(session_cookie["path"], "/")
        self.assertEqual(headers["Cache-Control"], "no-store")
        return session_cookie.value

    def session(self, token):
        return self.request("GET", "/api/v1/session", cookies={SESSION_COOKIE: token})

    def sync_employee(self, department_ids=(), roles=(), *, employed=True):
        employee = Employee(self.employee_id, "Fixture Employee", True, department_ids, roles)
        snapshot = DirectorySnapshot(
            self.corp_id,
            (Department("1", "Group", None), Department("11", "Park A", "1"), Department("21", "Park B", "1")),
            (Role("81", "Editor"), Role("82", "Viewer")),
            (employee,) if employed else (),
        )
        return synchronize(self.database_url, self.corp_id, lambda: snapshot)


class WebAuthIntegrationTests(WebAuthFixture, unittest.TestCase):
    def test_web_login_and_logout_are_audited_and_logout_revokes_the_cookie(self) -> None:
        token = self.sign_in()
        self.assertEqual(self.provider.calls, ["user_token", "profile", "app_token", "employee"])
        status, headers, body = self.session(token)
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["userId"], str(self.user_pk))
        self.assertEqual(body["data"]["displayName"], "Fixture Employee")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotEqual(token, self.db.execute(
            "SELECT credential_digest FROM public.auth_session WHERE client_id = %s", (self.client_id,)
        ).fetchone()[0])

        csrf = body["data"]["csrfToken"]
        rejected, _, rejection = self.request(
            "POST", "/api/v1/session/logout", cookies={SESSION_COOKIE: token}
        )
        self.assertEqual((rejected, rejection["error"]["code"]), (403, "ACTION_FORBIDDEN"))
        self.assertEqual(self.session(token)[0], 200)
        logged_out, headers, _ = self.request(
            "POST", "/api/v1/session/logout", cookies={SESSION_COOKIE: token}, csrf=csrf
        )
        self.assertEqual(logged_out, 204)
        self.assertEqual(SimpleCookie(headers["Set-Cookie"])[SESSION_COOKIE]["max-age"], "0")
        status, _, expired = self.session(token)
        self.assertEqual((status, expired["error"]["code"]), (401, "SESSION_EXPIRED"))
        self.assertEqual(self.db.execute(
            "SELECT action FROM public.audit_event WHERE actor_user_id = %s ORDER BY created_at",
            (self.user_pk,),
        ).fetchall(), [("WEB_LOGIN",), ("WEB_LOGOUT",)])

    def test_concurrent_callback_replay_calls_provider_and_creates_session_once(self) -> None:
        state, browser = self.begin_login()
        code = f"fixture-replay-{uuid4().hex}"
        with self.assertLogs("app.web_auth", level="WARNING") as failure_logs:
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(lambda _: self.callback(state, browser, code=code), range(2)))
        self.assertEqual(sorted(response[0] for response in results), [303, 400])
        rejected = next(response[2] for response in results if response[0] == 400)
        self.assertIn("OAUTH_STATE_REPLAY", failure_logs.output[0])
        self.assertIn(rejected["traceId"], failure_logs.output[0])
        self.assertEqual(self.provider.calls.count("user_token"), 1)
        sessions = self.db.execute(
            "SELECT count(*) FROM public.auth_session WHERE client_id = %s", (self.client_id,)
        ).fetchone()[0]
        self.assertEqual(sessions, 1)

    def test_authorization_code_cannot_be_reused_with_new_valid_state(self) -> None:
        code = f"fixture-code-{uuid4().hex}"
        first, browser = self.begin_login()
        self.assertEqual(self.callback(first, browser, code=code)[0], 303)
        second, current_browser = self.begin_login(cookies={STATE_COOKIE: browser})
        with self.assertLogs("app.web_auth", level="WARNING") as logs:
            self.assertEqual(self.callback(second, current_browser, code=code)[0], 400)
        self.assertIn("OAUTH_CODE_REPLAY", logs.output[0])
        self.assertEqual(self.provider.calls.count("user_token"), 1)

    def test_state_is_browser_bound_and_expires_without_contacting_provider(self) -> None:
        state, browser = self.begin_login()
        with self.assertLogs("app.web_auth", level="WARNING") as logs:
            self.assertEqual(self.callback(state, browser + "invalid")[0], 400)
        self.assertIn("OAUTH_BROWSER_MISMATCH", logs.output[0])
        self.db.execute(
            "UPDATE public.auth_request SET expires_at = clock_timestamp() - interval '1 second' WHERE client_id = %s",
            (self.client_id,),
        )
        with self.assertLogs("app.web_auth", level="WARNING") as logs:
            self.assertEqual(self.callback(state, browser)[0], 400)
        self.assertIn("OAUTH_STATE_EXPIRED", logs.output[0])
        self.assertEqual(self.provider.calls, [])

    def test_expired_session_is_rejected_and_reason_has_response_trace(self) -> None:
        token = self.sign_in()
        self.db.execute(
            """
            UPDATE public.auth_session
            SET created_at = clock_timestamp() - interval '2 hours',
                expires_at = clock_timestamp() - interval '1 second'
            WHERE client_id = %s
            """,
            (self.client_id,),
        )
        with self.assertLogs("app.web_auth", level="WARNING") as logs:
            status, _, body = self.session(token)
        self.assertEqual((status, body["error"]["code"]), (401, "SESSION_EXPIRED"))
        self.assertIn("WEB_SESSION_EXPIRED", logs.output[0])
        self.assertIn(body["traceId"], logs.output[0])

    def test_offboarded_employee_login_and_existing_session_are_rejected(self) -> None:
        token = self.sign_in()
        self.db.execute("UPDATE public.org_user SET status = 'DISABLED' WHERE id = %s", (self.user_pk,))
        self.assertEqual(self.session(token)[0], 401)
        state, browser = self.begin_login()
        with self.assertLogs("app.web_auth", level="WARNING") as logs:
            self.assertEqual(self.callback(state, browser)[0], 403)
        self.assertIn("EMPLOYEE_DISABLED", logs.output[0])

    def test_org_mismatch_is_rejected_before_profile_and_app_credentials_are_used(self) -> None:
        self.provider.selected_corp = "different-dingtalk-corp"
        state, browser = self.begin_login()
        with self.assertLogs("app.web_auth", level="WARNING") as logs:
            self.assertEqual(self.callback(state, browser)[0], 403)
        self.assertIn("DINGTALK_CORP_MISMATCH", logs.output[0])
        self.assertEqual(self.provider.calls, ["user_token"])

    def test_callback_logs_failure_without_raw_code_state_tokens_or_secret(self) -> None:
        self.provider.fail_token_exchange = True
        state, browser = self.begin_login()
        code = f"fixture-sensitive-code-{uuid4().hex}"
        with (
            self.assertLogs("app.web_auth", level="ERROR") as auth_logs,
            self.assertLogs("uvicorn.access", level="INFO") as access_logs,
        ):
            status, headers, body = self.callback(state, browser, code=code)
        self.assertEqual((status, body["error"]["code"]), (502, "DINGTALK_UPSTREAM_ERROR"))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn(body["traceId"], auth_logs.output[0])
        self.assertIn("user_token", auth_logs.output[0])
        self.assertIn("429", auth_logs.output[0])
        all_logs = " ".join(auth_logs.output + access_logs.output)
        for sensitive in (state, browser, code, self.config.client_secret):
            self.assertNotIn(sensitive, all_logs)
        self.assertIn("/auth/dingtalk/callback", " ".join(access_logs.output))
        self.assertEqual(self.callback(state, browser, code=code)[0], 400)
        self.assertEqual(self.provider.calls, ["user_token"])

    def test_callback_trailing_slash_also_redacts_credentials_from_access_log(self) -> None:
        state, browser = self.begin_login()
        code = f"fixture-sensitive-code-{uuid4().hex}"
        with self.assertLogs("uvicorn.access", level="INFO") as logs:
            self.request(
                "GET",
                "/auth/dingtalk/callback/?" + urlencode({"state": state, "authCode": code}),
                cookies={STATE_COOKIE: browser},
            )
        self.assertNotIn(code, " ".join(logs.output))
        self.assertNotIn(state, " ".join(logs.output))

    def test_stale_organization_snapshot_rejects_session_and_login(self) -> None:
        token = self.sign_in()
        self.db.execute(
            """
            UPDATE public.org_sync_state
            SET last_success_at = clock_timestamp() - interval '16 minutes'
            WHERE corp_id = %s
            """,
            (self.corp_id,),
        )
        state, browser = self.begin_login()
        with self.assertLogs("app.web_auth", level="ERROR") as logs:
            existing, _, first_error = self.session(token)
            new_login, _, second_error = self.callback(state, browser)
        self.assertEqual((existing, new_login), (503, 503))
        self.assertEqual(first_error["error"]["code"], "AUTHORIZATION_UNAVAILABLE")
        self.assertEqual(second_error["error"]["code"], "AUTHORIZATION_UNAVAILABLE")
        self.assertTrue(all("ORG_SNAPSHOT_STALE" in message for message in logs.output))

    def test_relogin_rotates_and_revokes_previous_browser_session(self) -> None:
        previous = self.sign_in()
        state, browser = self.begin_login()
        status, headers, _ = self.callback(state, browser, session_token=previous)
        self.assertEqual(status, 303)
        current = SimpleCookie(headers["Set-Cookie"])[SESSION_COOKIE].value
        self.assertNotEqual(current, previous)
        self.assertEqual(self.session(current)[0], 200)
        self.assertEqual(self.session(previous)[0], 401)

    def test_missing_employee_does_not_create_local_account_or_session(self) -> None:
        self.provider.user_id = "unregistered-employee"
        state, browser = self.begin_login()
        with self.assertLogs("app.web_auth", level="WARNING") as logs:
            self.assertEqual(self.callback(state, browser)[0], 403)
        self.assertIn("EMPLOYEE_NOT_FOUND", logs.output[0])
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM public.auth_session WHERE client_id = %s", (self.client_id,)
        ).fetchone()[0], 0)
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM public.org_user WHERE corp_id = %s", (self.corp_id,)
        ).fetchone()[0], 1)

    def test_sync_updates_current_session_memberships_and_revokes_sessions_on_departure(self) -> None:
        self.assertEqual(self.sync_employee(("11", "21"), (RoleAssignment("81", ("11",)),)).mode, "FULL")
        token = self.sign_in()
        session = self.session(token)[2]["data"]
        self.assertEqual(session["departmentIds"], ["11", "21"])
        self.assertEqual(session["roleAssignments"], [{"roleId": "81", "managementDepartmentIds": ["11"]}])

        result = self.sync_employee(("21",), (RoleAssignment("82", ("21",)),))
        self.assertEqual(result.mode, "INCREMENTAL")
        self.assertEqual(result.changes["membershipsRemoved"], 2)
        status, _, session = self.session(token)
        self.assertEqual(status, 200)
        self.assertEqual(session["data"]["departmentIds"], ["21"])
        self.assertEqual(session["data"]["roleAssignments"], [{"roleId": "82", "managementDepartmentIds": ["21"]}])

        result = self.sync_employee(employed=False)
        self.assertEqual(result.changes["sessionsRevoked"], 1)
        self.assertEqual(self.session(token)[0], 401)
        self.assertEqual(self.db.execute(
            "SELECT status FROM public.org_user WHERE id = %s", (self.user_pk,)
        ).fetchone()[0], "DISABLED")

        self.sync_employee(("21",), ())
        self.assertEqual(self.session(token)[0], 401)
        self.assertEqual(self.session(self.sign_in())[2]["data"]["userId"], str(self.user_pk))

    def test_failed_sync_does_not_refresh_expired_snapshot_and_traces_access_failure(self) -> None:
        self.sync_employee(("11",), ())
        token = self.sign_in()

        def unavailable():
            raise DingTalkProviderError("directory_employee", "HTTP_ERROR", 429)

        with self.assertLogs("app.org_sync", level="ERROR"), self.assertRaises(OrgSyncError):
            synchronize(self.database_url, self.corp_id, unavailable)
        self.assertEqual(self.session(token)[0], 200)
        self.db.execute(
            """
            UPDATE public.org_sync_state
            SET last_success_at = clock_timestamp() - interval '16 minutes'
            WHERE corp_id = %s
            """,
            (self.corp_id,),
        )
        with self.assertLogs("app.org_sync", level="ERROR") as sync_logs, self.assertRaises(OrgSyncError):
            synchronize(self.database_url, self.corp_id, unavailable)
        sync_trace, details = self.db.execute(
            """
            SELECT trace_id, details FROM public.audit_event
            WHERE details ->> 'corpId' = %s AND result = 'FAILED' ORDER BY created_at DESC LIMIT 1
            """,
            (self.corp_id,),
        ).fetchone()
        self.assertEqual((details["step"], details["upstreamCode"]), ("directory_employee", 429))
        self.assertTrue(any(
            "org_snapshot_stale" in message and sync_trace in message for message in sync_logs.output
        ))
        with self.assertLogs("app.web_auth", level="ERROR") as auth_logs:
            status, _, body = self.session(token)
        self.assertEqual((status, body["error"]["code"]), (503, "AUTHORIZATION_UNAVAILABLE"))
        self.assertIn(body["traceId"], auth_logs.output[0])
        self.assertIn("ORG_SNAPSHOT_STALE", auth_logs.output[0])

        self.sync_employee(("21",), ())
        status, _, restored = self.session(token)
        self.assertEqual(status, 200)
        self.assertEqual(restored["data"]["departmentIds"], ["21"])

    def test_departure_sync_and_switching_browser_account_commit_without_deadlock(self) -> None:
        first = Employee(self.employee_id, "Fixture Employee", True, ("11",))
        second = Employee("fixture-other-employee", "Other Employee", True, ("21",))
        before = DirectorySnapshot(
            self.corp_id,
            (Department("1", "Group", None), Department("11", "Park A", "1"), Department("21", "Park B", "1")),
            (),
            (first, second),
        )
        synchronize(self.database_url, self.corp_id, lambda: before)
        old_token = self.sign_in()
        state, browser = self.begin_login()
        self.provider.user_id = second.id
        after = replace(before, employees=(second,))
        old_session_locked, publish = Event(), Event()
        sync_backend = []

        def wait_to_publish(connection, snapshot, units, employees):
            sync_backend.append(connection.info.backend_pid)
            old_session_locked.set()
            self.assertTrue(publish.wait(timeout=5))
            return reconcile_memberships(connection, snapshot, units, employees)

        with (
            patch("app.org_sync.reconcile_memberships", side_effect=wait_to_publish),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            retiring = executor.submit(synchronize, self.database_url, self.corp_id, lambda: after)
            try:
                self.assertTrue(old_session_locked.wait(timeout=5))
                signing_in = executor.submit(self.callback, state, browser, session_token=old_token)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    if self.db.execute(
                        """
                        SELECT EXISTS (
                            SELECT FROM pg_stat_activity
                            WHERE datname = current_database() AND %s = ANY(pg_blocking_pids(pid))
                              AND position('UPDATE public.auth_session' in query) > 0
                        )
                        """,
                        (sync_backend[0],),
                    ).fetchone()[0]:
                        break
                    time.sleep(0.02)
                else:
                    self.fail("The new login did not wait for the old session revocation")
            finally:
                publish.set()
            self.assertEqual(retiring.result(timeout=5).changes["sessionsRevoked"], 1)
            status, headers, _ = signing_in.result(timeout=5)
        self.assertEqual(status, 303)
        self.assertEqual(self.session(old_token)[0], 401)
        token = SimpleCookie(headers["Set-Cookie"])[SESSION_COOKIE].value
        self.assertEqual(self.session(token)[2]["data"]["departmentIds"], ["21"])

    def test_redirect_target_is_allowlisted(self) -> None:
        for target in ("https://outside.invalid", "//outside.invalid", "/not-registered"):
            with self.subTest(target=target):
                status, headers, body = self.request(
                    "GET", "/auth/dingtalk/login?" + urlencode({"returnTo": target})
                )
                self.assertEqual((status, body["error"]["code"]), (400, "INVALID_ARGUMENT"))
                self.assertIsNone(headers.get("Location"))
