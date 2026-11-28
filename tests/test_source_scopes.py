import unittest
from datetime import datetime, timezone
from uuid import UUID, uuid4

from app.source_scopes import load_scope
from app.web_auth import SESSION_COOKIE, AuthError
from test_item_access import ItemAccessFixture


class SourceFixture(ItemAccessFixture):
    def clean_database(self):
        self.db.execute("DELETE FROM public.outbox_event WHERE aggregate_id=ANY(%s::uuid[]) OR aggregate_id IN (SELECT id FROM public.source_scope WHERE connection_id=ANY(%s::uuid[]))",
                        (self.connections, self.connections))
        super().clean_database()

    def mutate(self, method, path, payload, employee, *, key=None, csrf=True):
        return self.request(method, path, payload=payload, cookies={SESSION_COOKIE: employee[0]}, csrf=employee[1] if csrf else None,
                            headers={"Idempotency-Key": key or uuid4().hex})

    def connection(self, admin, provider="DINGTALK", **changes):
        spec = {"provider": provider, "providerTenantKey": f"tenant-{uuid4().hex}", "credentialRef": "env:FIXTURE_DINGTALK"}
        status, _, response = self.mutate("POST", "/api/v1/admin/sources", {**spec, **changes}, admin)
        self.assertEqual(status, 201, response)
        result = UUID(response["data"]["id"])
        self.connections.append(result)
        return result

    def scope_spec(self, *, space="A", kind="CONVERSATION", ids=None):
        return {"spaceId": str(self.spaces[space]), "selector": {"kind": kind, "ids": ids or [f"scope-{uuid4().hex}"]},
                "historicalWindow": {"from": "2026-01-01T00:00:00Z", "to": "2026-11-30T00:00:00Z"},
                "authorizationRef": "fixture-evidence-2026", "aclMaxAgeSeconds": 300}


class SourceScopeTests(SourceFixture, unittest.TestCase):
    def test_system_admin_configures_sources_without_gaining_read_access(self):
        admin = self.login_as(self.employee_id)
        manager = self.login_as("manager")
        member = self.login_as("reader")
        source = self.connection(admin)
        endpoint = f"/api/v1/admin/sources/{source}/scopes"
        one, two = self.scope_spec(), self.scope_spec(space="B")
        key = uuid4().hex
        status, _, saved = self.mutate("POST", endpoint, one, admin, key=key)
        self.assertEqual(status, 201, saved)
        self.assertEqual(self.mutate("POST", endpoint, one, admin, key=key)[2], saved)
        self.assertEqual(self.mutate("POST", endpoint, two, admin)[0], 201)
        self.assertEqual(self.mutate("POST", endpoint, self.scope_spec(), manager)[0], 403)
        self.assertEqual(self.mutate("POST", endpoint, self.scope_spec(), admin, csrf=False)[0], 403)

        path = "/api/v1/admin/sources"
        payload = self.request("GET", path, cookies={SESSION_COOKIE: manager[0]})[2]
        connection = next(row for row in payload["data"]["items"] if row["id"] == str(source))
        self.assertNotIn("credentialRef", connection)
        self.assertNotIn("providerTenantKey", connection)
        self.assertEqual([s["spaceId"] for s in connection["scopes"]], [str(self.spaces["A"])])
        self.assertNotIn("selector", connection["scopes"][0])
        self.assertNotIn("authorizationRef", connection["scopes"][0])
        self.assertEqual(self.request("GET", path, cookies={SESSION_COOKIE: member[0]})[0], 403)
        self.assertEqual(self.request("GET", "/api/v1/spaces", cookies={SESSION_COOKIE: admin[0]})[2]["data"]["items"], [])

    def test_selector_rejects_invalid_time_wildcard_and_overlap(self):
        admin = self.login_as(self.employee_id)
        connection = self.connection(admin, "TENCENT_MEETING")
        path = f"/api/v1/admin/sources/{connection}/scopes"
        for spec in (self.scope_spec(), self.scope_spec(kind="MEETING", ids=["*"]),
                     {**self.scope_spec(kind="MEETING"), "historicalWindow": {"from": "2026-02-01T00:00:00Z", "to": "2026-01-01T00:00:00Z"}}):
            self.assertEqual(self.mutate("POST", path, spec, admin)[0], 400)
        spec = self.scope_spec(kind="MEETING", ids=["fixture-allowed-meeting"])
        status, _, body = self.mutate("POST", path, spec, admin)
        self.assertEqual(status, 201, body)
        self.assertEqual(self.mutate("POST", path, {**spec, "spaceId": str(self.spaces["B"])}, admin)[0], 409)
        scope = load_scope(self.db, UUID(body["data"]["id"]), uuid4().hex)
        cutoff = datetime(2026, 12, 1, tzinfo=timezone.utc)
        within = datetime(2026, 5, 1, tzinfo=timezone.utc)
        self.assertTrue(scope.allows("fixture-allowed-meeting", "MEETING_MINUTES", within))
        self.assertFalse(scope.allows("fixture-allowed-meeting", "MEETING_MINUTES", cutoff))
        self.assertFalse(scope.allows("other-meeting", "MEETING_MINUTES", within))

    def test_scope_revocation_withdraws_live_reads_and_blocks_collection(self):
        admin = self.login_as(self.employee_id)
        manager = self.login_as("manager")
        source = self.connection(admin)
        identity = UUID(self.mutate("POST", f"/api/v1/admin/sources/{source}/scopes", self.scope_spec(), admin)[2]["data"]["id"])
        object_id, = self.db.execute(
            """INSERT INTO public.source_object (connection_id,scope_id,kind,external_key)
               VALUES (%s,%s,'CHAT_MESSAGE',%s) RETURNING id""", (source, identity, uuid4().hex),
        ).fetchone()
        link, = self.db.execute("""INSERT INTO public.source_user_link (connection_id,external_user_key,user_id,state,verification_ref,verified_at)
                                   VALUES (%s,'fixture-actor',%s,'VERIFIED','proof',clock_timestamp()) RETURNING id""",
                                (source, self.users["manager"])).fetchone()
        item = self.new_item(mode="SOURCE", kind="CHAT_MESSAGE", source=object_id)
        self.grant(item, "VIEW", link=link)
        self.version(item)
        path = f"/api/v1/items/{item}"
        self.assertEqual(self.request("GET", path, cookies={SESSION_COOKIE: manager[0]})[0], 200)
        state = {"state": "REVOKED", "authorizationRef": "fixture-revocation-2026", "aclMaxAgeSeconds": 300}
        status, _, data = self.mutate("PUT", f"/api/v1/admin/scopes/{identity}", state, admin)
        self.assertEqual(status, 200, data)
        self.assertEqual(self.request("GET", path, cookies={SESSION_COOKIE: manager[0]})[0], 404)
        self.assertEqual(self.mutate("PUT", f"/api/v1/admin/scopes/{identity}", {**state, "state": "ACTIVE"}, admin)[0], 409)
        with self.assertRaises(AuthError) as blocked:
            load_scope(self.db, identity, uuid4().hex)
        self.assertEqual(blocked.exception.code, "SOURCE_AUTHORIZATION_REQUIRED")
        details, = self.db.execute("SELECT details FROM public.audit_event WHERE trace_id=%s", (data["traceId"],)).fetchone()
        self.assertEqual(details["previous"]["state"], "ACTIVE")
        self.assertEqual(details["response"]["state"], "REVOKED")

    def test_minutes_scope_persists_approved_meeting_mapping_and_rejects_conflicting_assignment(self):
        admin = self.login_as(self.employee_id)
        connection = self.connection(admin, "FEISHU_MEETING")
        path = f"/api/v1/admin/sources/{connection}/scopes"
        spec = self.scope_spec(kind="MINUTES", ids=["minutes-a"])
        linked = {"meetingId": "video-meeting-a", "startedAt": "2026-06-15T02:00:00Z"}
        spec["selector"]["meetingLinks"] = {"minutes-a": linked}
        status, _, body = self.mutate("POST", path, spec, admin)
        self.assertEqual(status, 201, body)
        scope = load_scope(self.db, UUID(body["data"]["id"]), uuid4().hex)
        self.assertEqual(scope.selector.meeting_links["minutes-a"].meeting_id, "video-meeting-a")
        other = self.scope_spec(space="B", kind="MINUTES", ids=["minutes-b"])
        other["selector"]["meetingLinks"] = {"minutes-b": linked}
        self.assertEqual(self.mutate("POST", path, other, admin)[0], 409)
        other["selector"]["meetingLinks"] = {"minutes-b": {**linked, "startedAt": "2027-06-15T02:00:00Z"}}
        self.assertEqual(self.mutate("POST", path, other, admin)[0], 400)
