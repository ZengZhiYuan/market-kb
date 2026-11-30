import hashlib
import json
import os
from dataclasses import dataclass
from unittest import skipUnless
from unittest.mock import patch
from uuid import UUID, uuid4

from app.search_index import INDEX_CONTENT, index_content, index_title
from app.worker import OutboxWorker
from test_local_auth import USERS
from test_local_workbuddy_actions import LocalWorkBuddyActionsFixture


QUERY = "班次回归"
ACTIONS = ("VIEW", "PREVIEW", "DOWNLOAD", "AGENT_READ")


@dataclass(frozen=True)
class Document:
    item: UUID
    version: UUID
    path: str
    content: bytes

    def tool_target(self):
        return {"item_id": str(self.item), "version_id": str(self.version)}


@dataclass(frozen=True)
class AccessSession:
    web: str
    access: str
    refresh: str


@dataclass(frozen=True)
class Reference:
    citation: str
    preview: str
    etag: str


class LocalRolloutPermissionTests(LocalWorkBuddyActionsFixture):
    def actor_session(self, cookie):
        grant = self.authorize_actor(cookie)
        return AccessSession(cookie, grant["access_token"], grant["refresh_token"])

    def access_spaces(self, actor, **expected):
        self.assertEqual(self.visible(actor.web), expected)

    def document_in(self, space, label):
        return Document(*self.agent_file(space, f"{QUERY} {label}", f"{QUERY} {label}正文"))

    def source_identity(self, source, employee, external, state="VERIFIED"):
        tenant, = self.db.execute("SELECT provider_tenant_key FROM public.source_connection WHERE id=%s", (source,)).fetchone()
        body = {"provider": "FEISHU", "providerTenantKey": tenant, "externalUserKey": external,
                "userId": employee["userId"], "state": state}
        if state == "VERIFIED":
            body["verificationRef"] = "KB-13-T01 identity fixture"
        result = self.write("PUT", f"/api/v1/admin/sources/{source}/user-links", body)
        self.assertEqual(result[0], 200, result[2])
        self.assertEqual(result[2]["data"]["state"], state)
        return result[2]["traceId"]

    def publish_for_group(self, operator, source, readers):
        status, _, result = self.change(operator, f"/api/v1/items/{source.item}/publications", {
            "versionId": str(source.version), "targetSpaceId": self.spaces["GROUP"], "authorizationRef": "Approved fixture",
            "grants": [{"subjectType": "USER", "subjectId": user["userId"], "action": action}
                       for user in readers for action in ACTIONS],
        })
        self.assertEqual(status, 201, result)
        item, version = (UUID(result["data"][key]) for key in ("itemId", "versionId"))
        worker = OutboxWorker(self.db, {
            "ITEM_VERSION_STORED": index_title,
            INDEX_CONTENT: lambda connection, task: index_content(connection, task, self.storage),
        })
        self.assertTrue(worker.run_once())
        self.assertTrue(worker.run_once())
        self.assertFalse(worker.run_once())
        self.assertEqual(self.db.execute("""
            SELECT p.derived_from_version_id,s.blob_id=p.blob_id FROM public.kb_version p
            JOIN public.kb_version s ON p.derived_from_version_id=s.id WHERE p.id=%s
            """, (version,)).fetchone(), (source.version, True))
        return Document(item, version, f"/api/v1/items/{item}/versions/{version}", source.content)

    def search_hits(self, session, *documents):
        expected = {(str(doc.item), str(doc.version)) for doc in documents}
        results = (self.search(session.web, QUERY), self.tool(session.access, "search_knowledge", query=QUERY))
        for result in results:
            self.assertEqual({(hit["itemId"], hit["versionId"]) for hit in result["items"]}, expected)

    def remember(self, session, doc):
        status, headers, data = self.request("GET", doc.path + "/download", cookie=session.web,
                                             headers={"Range": "bytes=0-5"})
        self.assertEqual((status, data), (206, doc.content[:6]))
        self.assertEqual(headers["ETag"], f'"{hashlib.sha256(doc.content).hexdigest()}"')
        citation = self.tool(session.access, "get_knowledge_excerpt", **doc.tool_target())["url"]
        self.assertIn(f"versionId={doc.version}", citation)
        return Reference(citation, self.ready(session.web, doc.path), headers["ETag"])

    def check_reference(self, session, doc, reference, expected):
        headers = {"Range": "bytes=6-", "If-Range": reference.etag}
        with patch.object(self.storage, "open", wraps=self.storage.open) as read:
            trace = self.check_file_response(session, doc, reference, headers, expected)
            if expected == 206:
                self.assertEqual(read.call_count, 2)
            else:
                read.assert_not_called()
        for path in (doc.path, doc.path + "/excerpts/0", doc.path + "/preview"):
            self.assertEqual(self.request("GET", path, cookie=session.web)[0], 200 if expected == 206 else expected)
        for tool, kwargs in (("get_knowledge_excerpt", {}), ("open_knowledge_page", {"action": "download"})):
            args = {**doc.tool_target(), **kwargs}
            if expected == 401:
                status, auth_headers, payload = self.mcp(session.access, tool, **args)
                self.assertEqual((status, payload["error"]), (401, "invalid_token"))
                self.assertEqual(auth_headers["X-Trace-Id"], payload["traceId"])
            else:
                result = self.tool(session.access, tool, denied="RESOURCE_NOT_FOUND" if expected == 404 else None, **args)
                if expected == 206:
                    self.assertIn(f"versionId={doc.version}", result["url"])
        return trace

    def check_file_response(self, session, doc, reference, headers, expected):
        for path in (reference.preview, doc.path + "/download"):
            status, response_headers, data = self.request("GET", path, cookie=session.web, headers=headers)
            self.assertEqual(status, expected)
            trace = response_headers["X-Trace-Id"]
            self.assertRegex(trace, r"^[a-f0-9]{32}$")
            if expected == 206:
                self.assertEqual(data, doc.content[6:])
                self.assertEqual(response_headers["Content-Range"], f"bytes 6-{len(doc.content) - 1}/{len(doc.content)}")
                self.assertEqual(response_headers["ETag"], reference.etag)
            else:
                code = "SESSION_EXPIRED" if expected == 401 else "RESOURCE_NOT_FOUND"
                self.assertEqual((data["error"]["code"], data["traceId"]), (code, trace))
                for key in ("ETag", "Content-Range", "Content-Disposition"):
                    self.assertIsNone(response_headers.get(key))
        return trace

    def lifecycle(self, operator, document, operation, revision, expected):
        status, _, result = self.change(operator, f"/api/v1/items/{document.item}/{operation}",
                                        {"reason": "KB-13-T01 lifecycle fixture"}, revision=revision)
        self.assertEqual(status, 200, result)
        self.assertEqual((result["data"]["state"], result["data"]["revision"]), (expected, revision + 1))
        trace = result["traceId"]
        self.assertEqual(self.db.execute(
            "SELECT action,result,resource_id FROM public.audit_event WHERE trace_id=%s", (trace,),
        ).fetchone(), (f"ITEM_{operation.upper()}", "SUCCESS", document.item))
        return trace

    @skipUnless(os.environ.get("KB_BROWSER_BINARY"), "set KB_BROWSER_BINARY for Chromium rollout acceptance")
    def test_dual_park_and_group_live_permission_changes(self):
        moving, moving_cookie = self.role("rollout-moving", {"A": "EDITOR", "GROUP": "VIEWER"})
        neighbor, neighbor_cookie = self.role("rollout-park-b", {"B": "VIEWER", "GROUP": "VIEWER"})
        shared, shared_cookie = self.role("rollout-group-only", {"GROUP": "VIEWER"})
        control, operator = self.role("rollout-space-admin", {"A": "SPACE_ADMIN", "GROUP": "SPACE_ADMIN"})
        staff, park_b, group = map(self.actor_session, (moving_cookie, neighbor_cookie, shared_cookie))
        self.access_spaces(staff, A="EDITOR", GROUP="VIEWER")
        self.access_spaces(park_b, B="VIEWER", GROUP="VIEWER")
        self.access_spaces(group, GROUP="VIEWER")

        ordinary = self.document_in("A", "A 普通资料")
        protected = self.document_in("A", "A 受保护资料")
        b_doc = self.document_in("B", "B 独立资料")
        g_doc = self.document_in("GROUP", "集团独立资料")
        origin = self.document_in("A", "A 来源资料")
        source, _ = self.source_versions(origin.item, [origin.version])
        self.source_identity(source, moving, "employee")
        self.source_identity(source, control, "publisher")
        acl = self.snapshot_request((origin.version, list(ACTIONS)))
        acl["versions"][0]["grants"].append({"externalUserKey": "publisher", "actions": list(ACTIONS)})
        acl_path = f"/api/v1/items/{origin.item}/source-acl"
        self.assertEqual(self.put(operator, acl_path, {**acl, "agentAllowed": True})[0], 200)
        publication = self.publish_for_group(operator, origin, (moving, neighbor, shared))
        policy = self.publication(moving, (protected.version, ACTIONS))
        self.assertEqual(self.put(operator, f"/api/v1/items/{protected.item}/policy", {**policy, "agentAllowed": True})[0], 200)

        self.search_hits(staff, ordinary, protected, origin, g_doc, publication)
        self.search_hits(park_b, b_doc, g_doc, publication)
        self.search_hits(group, g_doc, publication)
        ordinary_ref = self.remember(staff, ordinary)
        protected_ref = self.remember(staff, protected)
        origin_ref = self.remember(staff, origin)
        publication_ref = self.remember(staff, publication)
        b_ref = self.remember(park_b, b_doc)
        independent_ref = self.remember(group, g_doc)
        self.check_reference(group, origin, origin_ref, 404)
        self.check_reference(group, b_doc, b_ref, 404)
        self.check_reference(staff, b_doc, b_ref, 404)

        traces = {"source_unbind": self.source_identity(source, moving, "employee", "REVOKED")}
        traces["unbound_original_range"] = self.check_reference(staff, origin, origin_ref, 404)
        traces["unbound_publication_range"] = self.check_reference(staff, publication, publication_ref, 404)
        self.check_reference(park_b, publication, publication_ref, 206)
        self.check_reference(group, publication, publication_ref, 206)
        self.search_hits(staff, ordinary, protected, g_doc)
        result = self.put(operator, acl_path, self.snapshot_request(), revision=1)
        self.assertEqual(result[0], 200, result[2])
        self.assertEqual(result[2]["data"]["state"], "PENDING")
        traces["source_acl_revocation"] = result[2]["traceId"]
        traces["group_publication_range"] = self.check_reference(group, publication, publication_ref, 404)
        self.check_reference(park_b, publication, publication_ref, 404)
        self.search_hits(park_b, b_doc, g_doc)
        self.search_hits(group, g_doc)

        traces["trash_original"] = self.lifecycle(operator, ordinary, "trash", 0, "TRASHED")
        traces["trash_protected"] = self.lifecycle(operator, protected, "trash", 1, "TRASHED")
        traces["trashed_range"] = self.check_reference(staff, ordinary, ordinary_ref, 404)
        self.check_reference(staff, protected, protected_ref, 404)
        self.search_hits(staff, g_doc)
        traces["restore_original"] = self.lifecycle(operator, ordinary, "restore", 1, "ACTIVE")
        traces["restore_protected"] = self.lifecycle(operator, protected, "restore", 2, "PENDING")
        self.check_reference(staff, ordinary, ordinary_ref, 206)
        self.check_reference(park_b, ordinary, ordinary_ref, 404)
        traces["protected_pending_range"] = self.check_reference(staff, protected, protected_ref, 404)
        self.search_hits(staff, ordinary, g_doc)

        status, _, moved = self.replace(moving, {"B": "VIEWER", "GROUP": "VIEWER"}, reason="Transfer A to B")
        self.assertEqual(status, 200, moved)
        traces["transfer"] = moved["traceId"]
        self.access_spaces(staff, B="VIEWER", GROUP="VIEWER")
        self.assertEqual(self.claims(staff.access)[2]["sub"], moving["userId"])
        status, _, session = self.request("GET", "/api/v1/session", cookie=staff.web)
        self.assertEqual((status, session["data"]["userId"]), (200, moving["userId"]))
        self.assert_denied(staff.web, f"/api/v1/spaces/{self.spaces['A']}/items", 404)
        traces["old_park_range"] = self.check_reference(staff, ordinary, ordinary_ref, 404)
        self.check_reference(staff, b_doc, b_ref, 206)
        self.check_reference(staff, g_doc, independent_ref, 206)
        self.search_hits(staff, b_doc, g_doc)
        self.run_browser({"rolloutCitations": [
            {"cookie": staff.web, "url": ordinary_ref.citation, "state": "denied"},
            {"cookie": staff.web, "url": b_ref.citation, "state": "allowed", "text": b_doc.content.decode()},
        ]})

        endpoint = f"{USERS}/{moving['userId']}"
        status, _, stopped = self.write("PATCH", endpoint, {"status": "DISABLED", "reason": "KB-13-T01 offboarding"},
                                        revision=moved["data"]["revision"], key=uuid4().hex)
        self.assertEqual(status, 200, stopped)
        traces["disable"] = stopped["traceId"]
        self.assert_denied(staff.web, "/api/v1/session", 401)
        traces["disabled_range"] = self.check_reference(staff, b_doc, b_ref, 401)
        self.check_reference(staff, g_doc, independent_ref, 401)
        status, headers, result = self.credentials("token", grant_type="refresh_token", refresh_token=staff.refresh)
        self.assertEqual((status, result["error"]), (400, "invalid_grant"))
        traces["disabled_refresh"] = headers["X-Trace-Id"]
        self.check_reference(park_b, b_doc, b_ref, 206)
        self.check_reference(group, g_doc, independent_ref, 206)
        self.search_hits(park_b, b_doc, g_doc)
        self.search_hits(group, g_doc)

        self.run_browser({"rolloutCitations": [
            {"cookie": staff.web, "url": b_ref.citation, "state": "login"},
            {"cookie": park_b.web, "url": b_ref.citation, "state": "allowed", "text": b_doc.content.decode()},
            {"cookie": group.web, "url": publication_ref.citation, "state": "denied"},
            {"cookie": group.web, "url": independent_ref.citation, "state": "allowed", "text": g_doc.content.decode()},
        ]})

        events = {traces["source_unbind"]: "SOURCE_USER_LINK_SET", traces["source_acl_revocation"]: "SOURCE_ACL_SET",
                  traces["transfer"]: "SPACE_ROLES_REPLACE", traces["disable"]: "ACCOUNT_UPDATED"}
        self.assertEqual(dict(self.db.execute(
            "SELECT trace_id,action FROM public.audit_event WHERE trace_id=ANY(%s) AND result='SUCCESS'", (list(events),),
        ).fetchall()), events)
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM public.kb_search_chunk WHERE version_id=ANY(%s)",
            ([origin.version, publication.version, protected.version],),
        ).fetchone(), (3,))
        print("KB-13-T01 trace IDs " + json.dumps(traces, sort_keys=True))
