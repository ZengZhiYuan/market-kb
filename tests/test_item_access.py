import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import patch
from uuid import uuid4

import psycopg

from app.item_access import ItemAccess
from app.org_directory import Department, DirectorySnapshot, Employee, Role, RoleAssignment
from app.org_sync import synchronize
from app.outbox import enqueue
from app.web_auth import SESSION_COOKIE, AuthError
from test_web_auth import WebAuthFixture


class ItemAccessFixture(WebAuthFixture):
    def setUp(self) -> None:
        self.items = []
        self.spaces = {}
        self.connections = []
        super().setUp()
        self.directory_snapshot = DirectorySnapshot(
            self.corp_id,
            (Department("1", "Group", None), Department("11", "Park A", "1"), Department("12", "Team", "11")),
            (Role("81", "Park role"),),
            (
                Employee(self.employee_id, "System Admin", True, ("1",)),
                Employee("manager", "Park Manager", True, ("11",)),
                Employee("reader", "Park Reader", True, ("12",), (RoleAssignment("81", ("11",)),)),
                Employee("other", "Other Park", True, ("1",)),
            ),
        )
        synchronize(self.database_url, self.corp_id, lambda: self.directory_snapshot)
        self.users = dict(self.db.execute(
            "SELECT ding_user_id, id FROM public.org_user WHERE corp_id = %s", (self.corp_id,),
        ).fetchall())
        self.units = dict(self.db.execute(
            "SELECT ding_unit_id, id FROM public.org_unit WHERE corp_id = %s", (self.corp_id,),
        ).fetchall())
        for label, kind in (("A", "PARK"), ("B", "PARK"), ("GROUP", "GROUP")):
            self.spaces[label] = self.db.execute(
                "INSERT INTO public.kb_space (code, name, kind) VALUES (%s, %s, %s) RETURNING id",
                (f"item-{self.corp_id}-{label}", label, kind),
            ).fetchone()[0]
        for space, employee, role in (("A", "manager", "SPACE_ADMIN"), ("B", "other", "VIEWER"),
                                      ("GROUP", "reader", "VIEWER"), ("GROUP", "other", "VIEWER")):
            self.db.execute(
                "INSERT INTO public.kb_space_role (space_id, user_id, role) VALUES (%s, %s, %s)",
                (self.spaces[space], self.users[employee], role),
            )
        self.db.execute(
            "INSERT INTO public.kb_space_role (space_id, unit_id, include_descendants, role) VALUES (%s, %s, true, 'VIEWER')",
            (self.spaces["A"], self.units["11"]),
        )
        self.db.execute("INSERT INTO public.kb_system_admin (user_id) VALUES (%s)", (self.user_pk,))

    def clean_database(self) -> None:
        with self.db.transaction():
            links = self.db.execute(
                "SELECT id FROM public.source_user_link WHERE connection_id = ANY(%s::uuid[])", (self.connections,),
            ).fetchall()
            self.db.execute("DELETE FROM public.outbox_event WHERE aggregate_id = ANY(%s::uuid[])",
                            (self.items + [link for (link,) in links],))
            self.db.execute("DELETE FROM public.kb_item_grant WHERE item_id = ANY(%s::uuid[])", (self.items,))
            self.db.execute(
                "DELETE FROM public.kb_transcript_segment WHERE version_id IN (SELECT id FROM public.kb_version WHERE item_id=ANY(%s::uuid[]))",
                (self.items,),
            )
            self.db.execute(
                "UPDATE public.kb_item SET state = 'PENDING', current_version_id = NULL WHERE id = ANY(%s::uuid[])",
                (self.items,),
            )
            self.db.execute("DELETE FROM public.kb_version WHERE item_id = ANY(%s::uuid[])", (self.items,))
            self.db.execute("DELETE FROM public.kb_item WHERE id = ANY(%s::uuid[])", (self.items,))
            self.db.execute(
                """DELETE FROM public.kb_message WHERE source_object_id IN (
                       SELECT id FROM public.source_object WHERE connection_id = ANY(%s::uuid[]))""",
                (self.connections,),
            )
            self.db.execute("DELETE FROM public.kb_conversation WHERE connection_id = ANY(%s::uuid[])", (self.connections,))
            self.db.execute("DELETE FROM public.kb_meeting WHERE connection_id = ANY(%s::uuid[])", (self.connections,))
            self.db.execute("DELETE FROM public.source_object WHERE connection_id = ANY(%s::uuid[])", (self.connections,))
            self.db.execute("DELETE FROM public.source_scope WHERE connection_id = ANY(%s::uuid[])", (self.connections,))
            self.db.execute("DELETE FROM public.source_user_link WHERE connection_id = ANY(%s::uuid[])", (self.connections,))
            self.db.execute("DELETE FROM public.source_connection WHERE id = ANY(%s::uuid[])", (self.connections,))
            ids = list(self.spaces.values())
            self.db.execute("DELETE FROM public.audit_event WHERE space_id = ANY(%s::uuid[])", (ids,))
            self.db.execute("DELETE FROM public.kb_space_role WHERE space_id = ANY(%s::uuid[])", (ids,))
            self.db.execute("DELETE FROM public.kb_space WHERE id = ANY(%s::uuid[])", (ids,))
            for table in ("api_idempotency", "kb_system_admin"):
                self.db.execute(
                    f"DELETE FROM public.{table} WHERE user_id IN (SELECT id FROM public.org_user WHERE corp_id = %s)",
                    (self.corp_id,),
                )
        super().clean_database()

    def login_as(self, employee):
        self.provider.user_id = employee
        token = self.sign_in()
        return token, self.session(token)[2]["data"]["csrfToken"]

    def write(self, actor, path, body, *, key=None, revision=None):
        token, csrf = actor
        headers = {"Idempotency-Key": key or uuid4().hex}
        if revision is not None:
            headers["If-Match"] = f'"{revision}"'
        return self.request("PUT", path, cookies={SESSION_COOKIE: token}, csrf=csrf, headers=headers, payload=body)

    def new_item(self, *, space="A", kind="DOCUMENT", mode="INHERIT", parent=None, source=None, agent=False):
        item = self.db.execute(
            """
            INSERT INTO public.kb_item (space_id, parent_id, kind, title, name_key, access_mode,
                                        source_object_id, agent_allowed, policy_evidence_ref,
                                        policy_checked_at, policy_valid_until)
            VALUES (%s, %s, %s, 'fixture private title', %s, %s, %s, %s, 'fixture-evidence',
                    clock_timestamp() - interval '1 minute', clock_timestamp() + interval '30 minutes') RETURNING id
            """,
            (self.spaces[space], parent, kind, uuid4().hex, mode, source, agent),
        ).fetchone()[0]
        self.items.append(item)
        if kind == "FOLDER":
            self.db.execute("UPDATE public.kb_item SET state = 'ACTIVE' WHERE id = %s", (item,))
        return item

    def version(self, item, number=1, *, released=True, derived_from=None):
        version = self.db.execute(
            """
            INSERT INTO public.kb_version (item_id, version_no, body_text, released_at, derived_from_version_id)
            VALUES (%s, %s, 'fixture private body', CASE WHEN %s THEN clock_timestamp() END, %s) RETURNING id
            """,
            (item, number, released, derived_from),
        ).fetchone()[0]
        if released:
            self.db.execute("UPDATE public.kb_item SET state = 'ACTIVE', current_version_id = %s WHERE id = %s", (version, item))
        return version

    def grant(self, item, action, *, user=None, unit=None, link=None, version=None, descendants=False):
        self.db.execute(
            """
            INSERT INTO public.kb_item_grant
                (item_id, action, user_id, unit_id, source_user_link_id, version_id, include_descendants)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (item, action, self.users[user] if user else None, unit, link, version, descendants),
        )

    def source(self):
        connection = self.db.execute(
            """INSERT INTO public.source_connection (provider, provider_tenant_key, credential_ref)
               VALUES ('WECOM', %s, 'fixture-key-ref') RETURNING id""",
            (uuid4().hex,),
        ).fetchone()[0]
        self.connections.append(connection)
        scope = self.db.execute(
            """INSERT INTO public.source_scope (connection_id, space_id, selector, history_from,
                                                authorization_ref, acl_max_age_seconds)
               VALUES (%s, %s, '{}'::jsonb, clock_timestamp(), 'fixture-scope-ref', 300) RETURNING id""",
            (connection, self.spaces["A"]),
        ).fetchone()[0]
        source = self.db.execute(
            """INSERT INTO public.source_object (connection_id, scope_id, kind, external_key, source_url)
               VALUES (%s, %s, 'DOCUMENT', %s, 'https://fixture.invalid/private-link') RETURNING id""",
            (connection, scope, uuid4().hex),
        ).fetchone()[0]
        return connection, scope, source

    def pending_link(self, connection):
        return self.db.execute(
            """INSERT INTO public.source_user_link (connection_id, external_user_key)
               VALUES (%s, 'fixture-external') RETURNING id""",
            (connection,),
        ).fetchone()[0]

    @contextmanager
    def access(self, employee):
        with psycopg.connect(self.database_url) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield ItemAccess(connection, self.corp_id, self.users[employee], uuid4().hex)

    def denied(self, status, callback, *args):
        with self.assertRaises(AuthError) as raised:
            callback(*args)
        self.assertEqual(raised.exception.status, status)
        return raised.exception.reason


class ItemAccessIntegrationTests(ItemAccessFixture, unittest.TestCase):
    def test_policy_put_checks_revision_commits_acl_and_audit_once(self) -> None:
        item = self.new_item()
        version = self.version(item)
        credentials = self.login_as("manager")
        path = f"/api/v1/items/{item}/policy"
        payload = {"mode": "PUBLISHED", "authorizationRef": "fixture-approval", "agentAllowed": False, "grants": [
            {"subjectType": "USER", "subjectId": str(self.users["reader"]), "action": "VIEW", "versionId": str(version)},
        ]}
        key = uuid4().hex
        status, _, first = self.write(credentials, path, payload, key=key, revision=0)
        self.assertEqual(status, 200, first)
        self.assertEqual(first["data"], {"itemId": str(item), "revision": 1})
        self.assertEqual(self.write(credentials, path, payload, key=key, revision=0)[2], first)
        self.assertEqual(self.write(credentials, path, payload, revision=0)[0], 409)
        self.assertEqual(self.write(credentials, path, {**payload, "grants": []}, key=key, revision=0)[0], 409)
        self.assertEqual(self.db.execute(
            "SELECT trace_id FROM public.audit_event WHERE resource_id = %s AND action = 'ITEM_POLICY_SET'", (item,),
        ).fetchall(), [(first["traceId"],)])
        self.assertEqual(self.db.execute(
            "SELECT event_type FROM public.outbox_event WHERE aggregate_id = %s", (item,),
        ).fetchall(), [("ITEM_POLICY_CHANGED",)])
        with self.access("reader") as access:
            self.assertEqual(access.read(item).version_id, version)
            self.denied(403, access.read, item, "PREVIEW")

    def test_concurrent_policy_writes_cannot_both_consume_the_same_revision(self) -> None:
        item = self.new_item()
        self.version(item)
        credentials = self.login_as("manager")
        path = f"/api/v1/items/{item}/policy"
        payload = {"mode": "PUBLISHED", "authorizationRef": "fixture-approval", "agentAllowed": False, "grants": []}
        with ThreadPoolExecutor(max_workers=2) as workers:
            pending = [workers.submit(self.write, credentials, path, payload, revision=0) for _ in range(2)]
            results = [future.result(timeout=6) for future in pending]
        self.assertEqual(sorted(status for status, _, _ in results), [200, 409])
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM public.audit_event WHERE resource_id = %s AND action = 'ITEM_POLICY_SET'", (item,),
        ).fetchone()[0], 1)

    def test_independent_actions_and_restricted_ancestor_apply_to_attachments(self) -> None:
        parent = self.new_item(kind="FOLDER", mode="PUBLISHED", agent=True)
        item = self.new_item(kind="CHAT_ATTACHMENT", parent=parent, agent=True)
        version = self.version(item)
        self.grant(parent, "VIEW", unit=self.units["11"], descendants=True)
        self.grant(parent, "DOWNLOAD", unit=self.units["81"])
        with self.access("reader") as access:
            self.assertEqual(access.read(item).version_id, version)
            self.assertEqual(access.read(item, "DOWNLOAD", version).version_id, version)
            self.denied(403, access.read, item, "PREVIEW", version)
            self.denied(403, access.read, item, "AGENT_READ", version)
        self.grant(parent, "PREVIEW", user="reader")
        self.grant(parent, "AGENT_READ", user="reader")
        with self.access("reader") as access:
            self.assertEqual(access.read(item, "AGENT_READ", version).version_id, version)
        self.db.execute("UPDATE public.kb_item SET agent_allowed = false WHERE id = %s", (item,))
        with self.access("reader") as access:
            self.denied(403, access.read, item, "AGENT_READ", version)
            self.assertEqual(access.read(item, "PREVIEW", version).version_id, version)
        self.db.execute("UPDATE public.kb_item SET state = 'TRASHED' WHERE id = %s", (parent,))
        with self.access("reader") as access:
            self.denied(404, access.read, item)

    def test_defaults_choose_only_authorized_released_versions(self) -> None:
        item = self.new_item(mode="PUBLISHED")
        v1 = self.version(item)
        v2 = self.version(item, 2)
        draft = self.version(item, 3, released=False)
        other_item = self.new_item()
        foreign_version = self.version(other_item)
        for version in (v1, draft):
            self.grant(item, "VIEW", user="reader", version=version)
            self.grant(item, "PREVIEW", user="reader", version=version)
        with self.access("reader") as access:
            self.assertEqual(access.visible_versions(item), (v1,))
            self.assertEqual(access.read(item).version_id, v1)
            for version in v2, draft, foreign_version:
                self.denied(404, access.read, item, "VIEW", version)
        with self.access("other") as access:
            self.denied(404, access.read, item)

    def test_source_identity_and_scope_revocation_reach_the_original_and_publication(self) -> None:
        connection, scope, source = self.source()
        link = self.pending_link(connection)
        item = self.new_item(mode="SOURCE", source=source)
        original = self.version(item)
        for action in ("VIEW", "PREVIEW"):
            self.grant(item, action, link=link)
        published = self.new_item(space="GROUP", mode="PUBLISHED")
        released = self.version(published, derived_from=original)
        for user in ("reader", "other"):
            self.grant(published, "VIEW", user=user)
        path = f"/api/v1/admin/sources/{connection}/user-links"
        verify = {"externalUserKey": "fixture-external", "userId": str(self.users["reader"]),
                  "state": "VERIFIED", "verificationRef": "fixture-controller-proof"}
        with self.access("reader") as access:
            self.denied(404, access.read, item)
        self.assertEqual(self.write(self.login_as("manager"), path, verify)[0], 403)
        system = self.login_as(self.employee_id)
        status, _, result = self.write(system, path, verify)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["data"], {"id": str(link), "state": "VERIFIED", "userId": str(self.users["reader"])})
        with self.access("reader") as access:
            self.assertEqual(access.read(item, "PREVIEW").version_id, original)
            self.assertEqual(access.read(published).version_id, released)
        status, _, revoked = self.write(system, path, {"externalUserKey": "fixture-external", "state": "REVOKED"})
        self.assertEqual(status, 200, revoked)
        with self.access("reader") as access:
            self.denied(404, access.read, item)
            self.denied(404, access.read, published)
        with self.access("other") as access:
            self.assertEqual(access.read(published).version_id, released)
        self.db.execute("UPDATE public.source_scope SET state = 'REVOKED' WHERE id = %s", (scope,))
        with self.access("other") as access:
            self.denied(404, access.read, published)
        self.assertEqual(self.db.execute(
            "SELECT event_type FROM public.outbox_event WHERE aggregate_id = %s AND trace_id = %s",
            (link, revoked["traceId"]),
        ).fetchone()[0], "SOURCE_USER_LINK_CHANGED")

    def test_source_grant_connection_and_snapshot_expiry_are_checked(self) -> None:
        connection, scope, source = self.source()
        wrong_connection, _, _ = self.source()
        system = self.login_as(self.employee_id)
        link = self.pending_link(wrong_connection)
        request = {"externalUserKey": "fixture-external", "state": "VERIFIED", "verificationRef": "fixture-proof",
                   "userId": str(self.users["reader"])}
        self.assertEqual(self.write(system, f"/api/v1/admin/sources/{wrong_connection}/user-links", request)[0], 200)
        item = self.new_item(mode="SOURCE", source=source)
        self.version(item)
        self.grant(item, "VIEW", link=link)
        with self.access("reader") as access:
            self.denied(404, access.read, item)
        link = self.pending_link(connection)
        self.assertEqual(self.write(system, f"/api/v1/admin/sources/{connection}/user-links", request)[0], 200)
        self.grant(item, "VIEW", link=link)
        self.db.execute("UPDATE public.source_scope SET acl_max_age_seconds = 30 WHERE id = %s", (scope,))
        with self.access("reader") as access:
            self.assertEqual(self.denied(503, access.read, item), "SOURCE_ACL_STALE")
        self.db.execute(
            "UPDATE public.source_scope SET acl_max_age_seconds = 300, authorization_expires_at = clock_timestamp() "
            "WHERE id = %s", (scope,),
        )
        with self.access("reader") as access:
            self.assertEqual(self.denied(503, access.read, item), "SOURCE_SCOPE_AUTHORIZATION_EXPIRED")

    def test_chat_recall_hides_the_linked_attachment_and_a_published_copy(self) -> None:
        connection, scope, attachment_source = self.source()
        message_source = self.db.execute(
            """INSERT INTO public.source_object (connection_id, scope_id, kind, external_key)
               VALUES (%s, %s, 'CHAT_MESSAGE', %s) RETURNING id""", (connection, scope, uuid4().hex),
        ).fetchone()[0]
        conversation = self.db.execute(
            """INSERT INTO public.kb_conversation (connection_id, external_conversation_id, kind)
               VALUES (%s, %s, 'GROUP') RETURNING id""", (connection, uuid4().hex),
        ).fetchone()[0]
        self.db.execute(
            """INSERT INTO public.kb_message (source_object_id, conversation_id, external_message_id,
                                              sender_external_key, sent_at)
               VALUES (%s, %s, %s, 'fixture-sender', clock_timestamp())""",
            (message_source, conversation, uuid4().hex),
        )
        attachment = self.new_item(kind="CHAT_ATTACHMENT", mode="SOURCE", source=attachment_source)
        self.db.execute("UPDATE public.kb_item SET message_source_object_id = %s WHERE id = %s", (message_source, attachment))
        original = self.version(attachment)
        copied = self.new_item(space="GROUP", kind="CHAT_ATTACHMENT", mode="PUBLISHED")
        published = self.version(copied, derived_from=original)
        self.grant(copied, "VIEW", user="other")
        link = self.pending_link(connection)
        self.grant(attachment, "VIEW", link=link)
        self.assertEqual(self.write(self.login_as(self.employee_id), f"/api/v1/admin/sources/{connection}/user-links", {
            "state": "VERIFIED", "externalUserKey": "fixture-external", "userId": str(self.users["reader"]),
            "verificationRef": "fixture-proof",
        })[0], 200)
        with self.access("reader") as access:
            self.assertEqual(access.read(attachment).version_id, original)
        with self.access("other") as access:
            self.assertEqual(access.read(copied).version_id, published)

        self.db.execute("UPDATE public.source_object SET source_state = 'RECALLED' WHERE id = %s", (message_source,))
        with self.access("reader") as access:
            self.denied(404, access.read, attachment)
        with self.access("other") as access:
            self.denied(404, access.read, copied)

    def test_source_identity_reverification_does_not_transfer_old_acl_grants(self) -> None:
        connection, _, source = self.source()
        link = self.pending_link(connection)
        item = self.new_item(mode="SOURCE", source=source)
        version = self.version(item)
        self.grant(item, "VIEW", link=link)
        system = self.login_as(self.employee_id)
        path = f"/api/v1/admin/sources/{connection}/user-links"
        verify = {"state": "VERIFIED", "externalUserKey": "fixture-external", "verificationRef": "fixture-proof"}
        self.assertEqual(self.write(system, path, {**verify, "userId": str(self.users["reader"])})[0], 200)
        changed = {**verify, "userId": str(self.users["manager"])}
        self.assertEqual(self.write(system, path, changed)[0], 409)
        self.assertEqual(self.write(system, path, {"state": "REVOKED", "externalUserKey": "fixture-external"})[0], 200)
        self.assertEqual(self.write(system, path, changed)[0], 200)
        with self.access("manager") as access:
            self.denied(404, access.read, item)
        self.grant(item, "VIEW", link=link)
        with self.access("manager") as access:
            self.assertEqual(access.read(item).version_id, version)

    def test_policy_outbox_failure_rolls_back_the_acl_revision_and_replay_slot(self) -> None:
        item = self.new_item()
        self.version(item)
        credentials = self.login_as("manager")
        path = f"/api/v1/items/{item}/policy"
        payload = {"mode": "PUBLISHED", "authorizationRef": "fixture-approval", "agentAllowed": False, "grants": []}
        key = uuid4().hex

        def invalid_outbox(connection, **fields):
            return enqueue(connection, **{**fields, "event_type": ""})

        with patch("app.policy_routes.enqueue", side_effect=invalid_outbox), self.assertLogs(
            "app.web_auth", level="ERROR",
        ) as logs:
            status, _, failure = self.write(credentials, path, payload, key=key, revision=0)
        self.assertEqual(status, 503, failure)
        self.assertIn(failure["traceId"], logs.output[0])
        self.assertIn("ITEM_POLICY_DATABASE_ERROR", logs.output[0])
        self.assertIn("sqlstate=23514", logs.output[0])
        self.assertEqual(self.db.execute(
            "SELECT access_mode, revision FROM public.kb_item WHERE id = %s", (item,),
        ).fetchone(), ("INHERIT", 0))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM public.audit_event WHERE resource_id = %s", (item,),
        ).fetchone()[0], 0)
        self.assertEqual(self.write(credentials, path, payload, key=key, revision=0)[0], 200)

    def test_policy_write_cannot_replace_source_acl_or_grant_an_unreleased_version(self) -> None:
        _, _, source = self.source()
        raw = self.new_item(mode="SOURCE", source=source)
        self.version(raw)
        item = self.new_item()
        self.version(item)
        draft = self.version(item, 2, released=False)
        manager = self.login_as("manager")
        response = self.write(manager, f"/api/v1/items/{raw}/policy", {
            "mode": "INHERIT", "agentAllowed": False, "grants": [],
        }, revision=0)
        self.assertEqual((response[0], response[2]["error"]["code"]), (422, "SOURCE_AUTHORIZATION_REQUIRED"))
        self.assertEqual(self.write(manager, f"/api/v1/items/{item}/policy", {
            "mode": "PUBLISHED", "authorizationRef": "fixture-proof", "agentAllowed": False, "grants": [
                {"subjectType": "USER", "subjectId": str(self.users["reader"]), "action": "VIEW", "versionId": str(draft)},
            ],
        }, revision=0)[0], 400)

    def test_manual_writes_require_a_space_role_and_a_writable_path(self) -> None:
        folder = self.new_item(kind="FOLDER")
        item = self.new_item(parent=folder)
        version = self.version(item)
        self.db.execute("UPDATE public.kb_item SET allow_manual_write = true WHERE id = %s", (item,))
        with self.access("manager") as access:
            self.denied(403, access.require_manual_write, item)
        self.db.execute("UPDATE public.kb_item SET allow_manual_write = true WHERE id = %s", (folder,))
        with self.access("manager") as access:
            self.assertEqual(access.require_manual_write(item).version_id, version)
        with self.access("reader") as access:
            self.denied(403, access.require_manual_write, item)

    def test_management_projection_hides_title_body_source_and_grants(self) -> None:
        item = self.new_item(mode="PUBLISHED")
        self.version(item)
        self.grant(item, "VIEW", user="reader")
        with self.access("manager") as access:
            self.denied(404, access.read, item)
            metadata = access.management_metadata(item)
            self.assertEqual(set(metadata), {"id", "spaceId", "kind", "state", "revision", "createdAt", "updatedAt"})
            self.assertEqual(metadata["id"], str(item))
        with self.access(self.employee_id) as access:
            self.denied(404, access.management_metadata, item)
        payload = {"mode": "INHERIT", "agentAllowed": False, "grants": []}
        path = f"/api/v1/items/{item}/policy"
        self.assertEqual(self.write(self.login_as("reader"), path, payload, revision=0)[0], 403)
        self.assertEqual(self.write(self.login_as(self.employee_id), path, payload, revision=0)[0], 404)
        with self.assertLogs("app.web_auth", level="WARNING") as logs:
            status, _, denial = self.write(self.login_as("manager"), path, payload, revision=0)
        self.assertEqual(status, 403, denial)
        self.assertTrue(any(denial["traceId"] in log and "ITEM_POLICY_CONTENT_AUTHORIZATION_REQUIRED" in log
                            for log in logs.output))
