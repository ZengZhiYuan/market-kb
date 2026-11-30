from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import UUID, uuid4

from app.item_access import ItemAccess
from app.migrate import migrate, verify_schema
from app.source_acl import SourceACL, apply_snapshot
from app.source_scopes import load_scope
from app.web_auth import AuthError
from test_local_auth import LocalAuthFixture, USERS
from test_local_identity_migration import IdentityMigrationFixture


SOURCES = "/api/v1/admin/sources"


class SourceRevocationMigrationTests(IdentityMigrationFixture):
    def test_upgrade_keeps_existing_revocations_scoped_to_their_connection(self) -> None:
        for version in range(14, 18):
            self.add_migration(version)
        self.assertEqual(len(migrate(self.dsn, self.files)), 17)
        user, = self.db.execute("INSERT INTO public.kb_user (display_name,status) VALUES ('Historical','DISABLED') RETURNING id").fetchone()
        source, = self.db.execute(
            "INSERT INTO public.source_connection (provider,provider_tenant_key,credential_ref) VALUES ('DINGTALK','tenant','fixture') RETURNING id"
        ).fetchone()
        self.db.execute(
            """
            INSERT INTO public.source_user_link(connection_id,external_user_key,user_id,state,revoked_at)
            VALUES (%s,'external',%s,'REVOKED',now()-interval '1 hour'),(%s,'other',%s,'PENDING',NULL)
            """, (source, user, source, user),
        )
        before = self.snapshot("source_user_link")
        migration = self.add_migration(18)
        self.assertEqual(migrate(self.dsn, self.files), [migration])
        verify_schema(self.db, self.migrations[:18])
        self.assertEqual(self.snapshot("source_user_link"), before)
        self.assertEqual(self.db.execute(
            """
            SELECT r.connection_id,r.user_id,r.revoked_at=l.revoked_at FROM public.source_user_revocation r
            JOIN public.source_user_link l ON l.connection_id=r.connection_id AND l.external_user_key='external'
            """
        ).fetchall(), [(source, user, True)])
        self.assertEqual(migrate(self.dsn, self.files), [])


class LocalSourceLinkTests(LocalAuthFixture):
    def source(self, provider, tenant, state="ACTIVE"):
        identity, = self.db.execute(
            """
            INSERT INTO public.source_connection (provider,provider_tenant_key,state,credential_ref)
            VALUES (%s,%s,%s,'fixture:private-credential') RETURNING id
            """, (provider, tenant, state),
        ).fetchone()
        return {"id": str(identity), "provider": provider, "providerTenantKey": tenant}

    def employee(self, name, *, active=True):
        initial = self.write("POST", USERS, {"loginName": name, "displayName": name})[2]["data"]
        if active:
            issued = self.issue(initial)[2]["data"]
            self.assertEqual(self.activate(issued["token"])[0], 204)
        return UUID(initial["userId"])

    def link(self, source, user, external="same-key", *, state="VERIFIED", key=None, expected=None, proof="fixture-evidence"):
        context = source if expected is None else expected
        body = {"provider": context["provider"], "providerTenantKey": context["providerTenantKey"],
                "externalUserKey": external, "state": state, "userId": str(user)}
        if state == "VERIFIED" and proof is not None:
            body["verificationRef"] = proof
        return self.write("PUT", f"{SOURCES}/{source['id']}/user-links", body, key=key)

    def test_four_platforms_six_connections_share_a_local_actor(self) -> None:
        providers = ("DINGTALK", "DINGTALK_MEETING", "FEISHU", "FEISHU_MEETING", "WECOM", "TENCENT_MEETING")
        sources = [self.source(provider, f"tenant-{i}") for i, provider in enumerate(providers)]
        user = self.employee("employee")
        for source in sources:
            self.assertEqual(self.link(source, user)[0], 200)
        detail = self.request("GET", f"{USERS}/{user}", cookie=self.admin)[2]["data"]
        self.assertCountEqual([link["provider"] for link in detail["sourceLinks"]], providers)
        self.assertEqual({link["state"] for link in detail["sourceLinks"]}, {"VERIFIED"})
        admin_id = UUID(self.initial_admin["userId"])
        self.assertEqual(self.db.execute("SELECT DISTINCT user_id,verified_by FROM public.source_user_link").fetchall(), [(user, admin_id)])
        status, _, response = self.request("GET", f"{SOURCES}?limit=2", cookie=self.admin)
        self.assertEqual(status, 200)
        self.assertEqual(len(response["data"]["items"]), 2)
        self.assertTrue(response["data"]["nextCursor"])
        self.assertNotIn("private-credential", str(response))
        self.assertNotIn("fixture-evidence", str(self.snapshot("audit_event")))
        for audit, publication in self.db.execute(
            """
            SELECT a.trace_id,e.trace_id FROM public.audit_event a JOIN public.outbox_event e ON e.trace_id=a.trace_id
            WHERE a.action='SOURCE_USER_LINK_SET' AND e.event_type='SOURCE_USER_LINK_CHANGED'
            """,
        ).fetchall():
            self.assertEqual(audit, publication)
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.outbox_event WHERE event_type='SOURCE_USER_LINK_CHANGED'").fetchone(), (6,))

    def test_duplicate_bind_and_wrong_tenant_are_rejected(self) -> None:
        a = self.source("DINGTALK", "tenant-a")
        b = self.source("DINGTALK", "tenant-b")
        first, second, pending = self.employee("first"), self.employee("second"), self.employee("awaiting", active=False)
        key = uuid4().hex
        code, _, created = self.link(a, first, key=key)
        self.assertEqual(code, 200)
        self.assertEqual(self.link(a, first, key=key)[2], created)
        self.assertEqual(self.link(a, second, key=key)[2]["error"]["code"], "IDEMPOTENCY_CONFLICT")
        status, _, error = self.link(a, second)
        self.assertEqual((status, error["error"]["code"]), (409, "SOURCE_LINK_CONFLICT"))
        self.assertTrue(error["traceId"])
        self.assertEqual(self.link(a, second, expected=b)[2]["error"]["code"], "SOURCE_CONNECTION_MISMATCH")
        self.assertEqual(self.link(b, second)[0], 200)
        self.assertEqual(self.link(b, pending, "pending-id")[0], 422)
        self.assertEqual(self.link(b, first, "no-evidence", proof=None)[0], 422)
        self.assertEqual(self.link(self.source("FEISHU", "paused", "PAUSED"), first)[0], 422)
        cookie, csrf = self.sign_in("second")
        path = f"{SOURCES}/{a['id']}/user-links"
        payload = {"provider": a["provider"], "providerTenantKey": a["providerTenantKey"], "externalUserKey": "same-key",
                   "state": "VERIFIED", "userId": str(second), "verificationRef": "fixture"}
        self.assertEqual(self.request("GET", SOURCES, cookie=cookie)[0], 403)
        self.assertEqual(self.request("PUT", path, body=payload, cookie=cookie,
                                      headers={"X-CSRF-Token": csrf, "Idempotency-Key": uuid4().hex})[0], 403)
        self.assertEqual(self.request("PUT", path, body=payload, cookie=self.admin,
                                      headers={"Idempotency-Key": uuid4().hex})[0], 403)
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.source_user_link").fetchone(), (2,))

    def test_concurrent_first_bind_has_one_owner(self) -> None:
        source = self.source("WECOM", "tenant-a")
        users = [self.employee("first"), self.employee("second")]
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda user: self.link(source, user), users))
        self.assertCountEqual([status for status, _, _ in results], [200, 409])
        winning = next(body for status, _, body in results if status == 200)
        self.assertEqual(self.db.execute("SELECT id,user_id FROM public.source_user_link").fetchall(),
                         [(UUID(winning["data"]["id"]), UUID(winning["data"]["userId"]))])

    def grant_fixture(self, source, users, link):
        space, = self.db.execute("INSERT INTO public.kb_space (code,name,kind) VALUES ('test','Park','PARK') RETURNING id").fetchone()
        group, = self.db.execute("INSERT INTO public.kb_space (code,name,kind) VALUES ('shared','Group','GROUP') RETURNING id").fetchone()
        for user in users:
            self.db.execute("INSERT INTO public.kb_space_role (space_id,user_id,role) VALUES (%s,%s,'SPACE_ADMIN'),(%s,%s,'VIEWER')",
                            (space, user, group, user))
        scope, = self.db.execute(
            """
            INSERT INTO public.source_scope(connection_id,space_id,selector,history_from,authorization_ref)
            VALUES (%s,%s,'{"kind":"DOCUMENT_FOLDER","ids":["folder"]}',now()-interval '1 day','fixture') RETURNING id
            """, (source["id"], space),
        ).fetchone()
        external, = self.db.execute(
            "INSERT INTO public.source_object(connection_id,scope_id,kind,external_key) VALUES (%s,%s,'DOCUMENT','fixture-doc') RETURNING id",
            (source["id"], scope),
        ).fetchone()
        item, = self.db.execute(
            """
            INSERT INTO public.kb_item (space_id,kind,title,name_key,access_mode,source_object_id,policy_checked_at,policy_valid_until)
            VALUES (%s,'DOCUMENT','Original','original','SOURCE',%s,now(),now()+interval '1 hour') RETURNING id
            """, (space, external),
        ).fetchone()
        published, = self.db.execute(
            """
            INSERT INTO public.kb_item (space_id,kind,title,name_key,access_mode,policy_evidence_ref)
            VALUES (%s,'DOCUMENT','Publication','publication','PUBLISHED','fixture') RETURNING id
            """, (group,),
        ).fetchone()
        versions = dict(self.db.execute(
            """
            WITH origin AS (
                INSERT INTO public.kb_version (item_id,version_no,released_at) VALUES (%s,1,now()) RETURNING id,item_id
            ), publication AS (
                INSERT INTO public.kb_version (item_id,version_no,released_at,derived_from_version_id)
                SELECT %s,1,now(),id FROM origin RETURNING id,item_id
            )
            SELECT item_id,id FROM origin UNION ALL SELECT item_id,id FROM publication
            """, (item, published),
        ).fetchall())
        for identity, version in versions.items():
            self.db.execute("UPDATE public.kb_item SET state='ACTIVE',current_version_id=%s WHERE id=%s", (version, identity))
        self.grant_download(item, versions[item], link)
        for user in users:
            self.db.execute(
                """
                INSERT INTO public.kb_item_grant (item_id,version_id,user_id,action)
                SELECT %s,%s,%s,action FROM unnest(ARRAY['VIEW','DOWNLOAD']) AS action
                """, (published, versions[published], user),
            )
        run, = self.db.execute(
            "INSERT INTO public.ingest_run (scope_id,kind,state,trace_id) VALUES (%s,'INCREMENTAL','COMPLETED','fixture-run') RETURNING id",
            (scope,),
        ).fetchone()
        self.db.execute(
            """
            INSERT INTO public.ingest_item (run_id,source_object_id,discovered_key,artifact_kind,acquisition_mode,state,item_id,version_id)
            VALUES (%s,%s,'fixture-doc','DOCUMENT','API','STORED',%s,%s)
            """, (run, external, item, versions[item]),
        )
        return item, published, versions, load_scope(self.db, scope, "scope-fixture")

    def grant_download(self, item, version, link):
        self.db.execute(
            """
            INSERT INTO public.kb_item_grant(item_id,version_id,source_user_link_id,action)
            SELECT %s,%s,%s,action FROM unnest(ARRAY['VIEW','DOWNLOAD']) AS action
            """, (item, version, link),
        )

    def read(self, user, item, version):
        with self.db.transaction():
            access = ItemAccess(self.db, None, user, "read-fixture")
            return access.read(item, "DOWNLOAD", version)

    def test_revocation_and_rebind_do_not_revive_old_grants(self) -> None:
        source = self.source("FEISHU", "tenant-a")
        independent = self.source("FEISHU", "tenant-b")
        first, second = self.employee("first"), self.employee("second")
        link = self.link(source, first)[2]["data"]["id"]
        neighbor = self.link(independent, first)[2]["data"]["id"]
        item, publication, versions, scope = self.grant_fixture(source, (first, second), link)
        checked_before, = self.db.execute("SELECT policy_checked_at FROM public.kb_item WHERE id=%s", (item,)).fetchone()
        self.assertEqual(self.read(first, item, versions[item]).version_id, versions[item])
        self.assertEqual(self.read(first, publication, versions[publication]).version_id, versions[publication])

        # If writing the revocation event fails, the binding and grants must roll back together.
        self.db.execute("ALTER TABLE public.outbox_event ADD CONSTRAINT reject_fixture_events CHECK (event_type <> 'SOURCE_USER_LINK_CHANGED') NOT VALID")
        failed = self.link(source, first, state="REVOKED")
        self.assertEqual(failed[0], 503)
        self.assertIsNone(self.db.execute("SELECT id FROM public.audit_event WHERE trace_id=%s", (failed[2]["traceId"],)).fetchone())
        self.assertEqual(self.read(first, item, versions[item]).version_id, versions[item])
        self.db.execute("ALTER TABLE public.outbox_event DROP CONSTRAINT reject_fixture_events")

        revoked = self.link(source, first, state="REVOKED")
        self.assertEqual(revoked[0], 200)
        self.assertEqual(self.db.execute("SELECT state,revoked_at IS NOT NULL FROM public.source_user_link WHERE id=%s", (link,)).fetchone(),
                         ("REVOKED", True))
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.kb_item_grant WHERE source_user_link_id=%s", (link,)).fetchone(), (0,))
        with self.assertRaisesRegex(AuthError, "ITEM_VIEW_FORBIDDEN"):
            self.read(first, item, versions[item])
        with self.assertRaisesRegex(AuthError, "ITEM_SOURCE_IDENTITY_REVOKED"):
            self.read(first, publication, versions[publication])

        rebound = self.link(source, second)
        self.assertEqual((rebound[0], rebound[2]["data"]["id"]), (200, link))
        self.assertEqual(self.link(source, first, state="REVOKED")[2]["error"]["code"], "SOURCE_LINK_CONFLICT")
        for user in (first, second):
            with self.assertRaisesRegex(AuthError, "ITEM_VIEW_FORBIDDEN"):
                self.read(user, item, versions[item])
        with self.assertRaisesRegex(AuthError, "ITEM_SOURCE_IDENTITY_REVOKED"):
            self.read(first, publication, versions[publication])
        self.assertEqual(self.read(second, publication, versions[publication]).version_id, versions[publication])
        self.assertEqual(self.db.execute("SELECT state,user_id FROM public.source_user_link WHERE id=%s", (neighbor,)).fetchone(),
                         ("VERIFIED", first))
        def apply(checked_at):
            spec = SourceACL.model_validate({
                "authorizationRef": "approved-snapshot", "checkedAt": checked_at, "validUntil": checked_at + timedelta(minutes=10),
                "versions": [{"versionId": versions[item], "grants": [{"externalUserKey": "same-key", "actions": ["VIEW", "DOWNLOAD"]}]}],
            })
            with self.db.transaction():
                return apply_snapshot(ItemAccess(self.db, None, second, "acl-fixture"),
                                      item, 0, scope, spec, "acl-fixture")

        with self.assertRaisesRegex(AuthError, "SOURCE_ACL_BINDING_CHANGED"):
            apply(checked_before)
        checked_after, = self.db.execute("SELECT clock_timestamp()").fetchone()
        self.assertEqual(apply(checked_after)["revision"], 1)
        self.assertEqual(self.read(second, item, versions[item]).version_id, versions[item])
        with self.assertRaisesRegex(AuthError, "ITEM_VIEW_FORBIDDEN"):
            self.read(first, item, versions[item])
