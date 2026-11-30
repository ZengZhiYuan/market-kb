import hashlib
import json
import os
import unittest
from uuid import UUID

from app.web_auth import csrf_token
from test_local_auth import USERS
from test_local_workbuddy_actions import LocalWorkBuddyActionsFixture


class WorkBuddyDualParkAcceptance(LocalWorkBuddyActionsFixture):
    def park_actor(self, code, role):
        login = f"e2e-park-{code.lower()}"
        employee, _ = self.role(login, {code: role, "GROUP": "VIEWER"})
        title = f"夜场联验 {code} 景区"
        body = f"夜场联验 {code} 景区资料正文"
        item, version, base, _ = self.agent_file(code, title, body)
        return employee, {
            "login": login, "user": employee["userId"], "space": self.spaces[code],
            "item": str(item), "version": str(version), "title": title, "text": body,
            "download": base + "/download", "audit": f"/api/v1/admin/spaces/{self.spaces[code]}/audit",
        }

    @unittest.skipUnless(os.environ.get("KB_BROWSER_BINARY"), "set KB_BROWSER_BINARY for dual-park Chromium acceptance")
    def test_oauth_search_citations_upload_management_and_revocation(self):
        first, a = self.park_actor("A", "EDITOR")
        second, b = self.park_actor("B", "SPACE_ADMIN")
        group, _, _, _ = self.agent_file("GROUP", "夜场联验 集团", "夜场联验 集团共享资料")
        _, source_admin = self.actor("e2e-source-approver", "A", "SPACE_ADMIN")
        source, _ = self.source_versions(UUID(a["item"]), [UUID(a["version"])])
        self.bind(source, first)
        source_route = f"/api/v1/items/{a['item']}/source-acl"
        acl = self.snapshot_request((a["version"], ["VIEW", "PREVIEW", "DOWNLOAD", "AGENT_READ"]))
        authorized = self.put(source_admin, source_route, {**acl, "agentAllowed": True})
        self.assertEqual(authorized[0], 200, authorized[2])

        upload_name, upload_text = "kb-05-t02-a.txt", "WorkBuddy dual-park A upload fixture"
        fixture = {
            "a": a, "b": b, "group": str(group), "authorize": self.authorize_path(),
            "client": {"id": self.connector.client_id, "secret": self.connector.client_secret,
                       "redirect": self.connector.redirect_uri, "verifier": self.verifier},
            "upload": {"name": upload_name, "text": upload_text},
            "changes": {
                "source": {"path": source_route, "method": "PUT", "revision": 1, "cookie": source_admin,
                           "csrf": csrf_token(source_admin), "body": self.snapshot_request()},
                "aRole": {"path": f"{USERS}/{a['user']}/space-roles", "method": "PUT", "revision": first["revision"],
                          "cookie": self.admin, "csrf": self.admin_csrf,
                          "body": {"roles": [{"spaceId": a["space"], "role": "VIEWER"},
                                             {"spaceId": self.spaces["GROUP"], "role": "VIEWER"}],
                                   "reason": "Dual-park fixture role revocation"}},
                "bDisable": {"path": f"{USERS}/{b['user']}", "method": "PATCH", "revision": second["revision"],
                             "cookie": self.admin, "csrf": self.admin_csrf,
                             "body": {"status": "DISABLED", "reason": "Dual-park fixture offboarding"}},
            },
        }
        with self.signed_upload_worker(expected_uploads=1):
            traces = json.loads(self.run_browser({"dualPark": fixture}))

        event_traces = {traces["aclRevoke"]: "SOURCE_ACL_SET", traces["roleRevoke"]: "SPACE_ROLES_REPLACE",
                        traces["disabled"]: "ACCOUNT_UPDATED"}
        self.assertEqual(dict(self.db.execute(
            "SELECT trace_id,action FROM public.audit_event WHERE trace_id=ANY(%s)", (list(event_traces),),
        ).fetchall()), event_traces)
        self.assertCountEqual(self.db.execute(
            """SELECT a.action,a.actor_user_id FROM public.audit_event a
               WHERE a.actor_user_id IN (%s,%s) AND a.action IN ('MCP_OAUTH_CONSENT','MCP_TOKEN_ISSUED','ITEM_TRASH','ITEM_RESTORE')""",
            (a["user"], b["user"]),
        ).fetchall(), [
            ("MCP_OAUTH_CONSENT", UUID(a["user"])), ("MCP_TOKEN_ISSUED", UUID(a["user"])),
            ("MCP_OAUTH_CONSENT", UUID(b["user"])), ("MCP_TOKEN_ISSUED", UUID(b["user"])),
            ("ITEM_TRASH", UUID(b["user"])), ("ITEM_RESTORE", UUID(b["user"])),
        ])
        self.assertEqual(self.db.execute(
            """SELECT i.space_id,i.created_by,v.version_no,b.sha256 FROM public.kb_item i
               JOIN public.kb_version v ON v.id=i.current_version_id JOIN public.kb_blob b ON b.id=v.blob_id WHERE i.title=%s""",
            (upload_name,),
        ).fetchall(), [(UUID(a["space"]), UUID(a["user"]), 1, hashlib.sha256(upload_text.encode()).hexdigest())])
        self.assertEqual(self.db.execute("SELECT state FROM public.kb_item WHERE id=%s", (a["item"],)).fetchone(), ("PENDING",))
        self.assertEqual(self.db.execute("SELECT state FROM public.kb_item WHERE id=%s", (b["item"],)).fetchone(), ("ACTIVE",))
        print("KB-05-T02 trace IDs " + json.dumps(traces, sort_keys=True))
