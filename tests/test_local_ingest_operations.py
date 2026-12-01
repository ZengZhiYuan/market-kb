import hashlib
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import UUID, uuid4

import psycopg

from app.ingest import ARCHIVE, DISCOVER, discover_page
from app.ingest_archive import archive_item
from app.outbox import PermanentTaskError
from app.upload_worker import verify_upload
from app.uploads import UPLOAD_VERIFY
from app.web_auth import csrf_token
from app.worker import OutboxWorker
from six_source_fixture import DING_CHAT, END, OBSERVED, START, SixSources
from test_local_policy_writes import LocalPolicyFixture
from test_local_workbuddy_actions import LocalWorkBuddyActionsFixture


class LocalIngestOperationsTests(LocalPolicyFixture):
    @staticmethod
    def approved(scope, connection):
        return {"If-Match": str(scope["revision"]), "X-Source-Connection-Revision": str(connection["revision"])}

    def mutate(self, method, path, body, *, cookie=None, key=None, revision=None, headers=None):
        cookie = cookie or self.admin
        values = {"X-CSRF-Token": csrf_token(cookie), "Idempotency-Key": key or uuid4().hex}
        if revision is not None:
            values["If-Match"] = str(revision)
        return self.request(method, path, cookie=cookie, body=body, headers={**values, **(headers or {})})

    def source_scope(self, *, kind="CONVERSATION", selector=DING_CHAT, provider="DINGTALK"):
        spec = {"provider": provider, "providerTenantKey": "fixture-ding", "credentialRef": "env:KB_DWS_FIXTURE"}
        status, _, source = self.mutate("POST", "/api/v1/admin/sources", spec)
        self.assertEqual(status, 201, source)
        connection = source["data"]
        body = {"spaceId": self.spaces["A"], "selector": {"kind": kind, "ids": [selector]},
                "historicalWindow": {"from": START.isoformat(), "to": END.isoformat()},
                "authorizationRef": "approved scope", "aclMaxAgeSeconds": 3600}
        status, _, scope = self.mutate("POST", f"/api/v1/admin/sources/{connection['id']}/scopes", body)
        self.assertEqual(status, 201, scope)
        return connection, scope["data"]

    def test_local_operator_configures_collects_and_retries_with_role_boundaries(self):
        _, a_manager = self.actor("a-manager", "A", "SPACE_ADMIN")
        _, b_manager = self.actor("b-manager", "B", "SPACE_ADMIN")
        _, viewer = self.actor("a-viewer", "A", "VIEWER")
        connection, scope = self.source_scope()
        source_path = f"/api/v1/admin/sources/{connection['id']}"
        scope_path = f"/api/v1/admin/scopes/{scope['id']}"
        change = {"credentialRef": "env:KB_DWS_NEW_FIXTURE", "state": "ACTIVE"}
        self.assertEqual(self.mutate("PUT", source_path, change, revision=connection["revision"], cookie=a_manager)[0], 403)
        self.assertEqual(self.mutate("PUT", source_path, change, revision=connection["revision"], headers={"Origin": "https://other.invalid"})[0], 403)
        updated = self.mutate("PUT", source_path, change, revision=connection["revision"])
        self.assertEqual(updated[0], 200, updated[2])
        stale = self.mutate("PUT", source_path, change, revision=connection["revision"])
        self.assertEqual(stale[0], 409, stale[2])

        listing = self.request("GET", "/api/v1/admin/sources?limit=1&includeConfiguration=true", cookie=a_manager)
        self.assertEqual(listing[0], 200, listing[2])
        shown, = listing[2]["data"]["items"]
        self.assertNotIn("credentialRef", shown)
        self.assertNotIn("selector", shown["scopes"][0])
        settings = self.request("GET", "/api/v1/admin/sources?includeConfiguration=true", cookie=self.admin)[2]["data"]["items"][0]
        self.assertEqual(settings["credentialRef"], change["credentialRef"])
        self.assertEqual(self.request("GET", "/api/v1/admin/sources", cookie=viewer)[0], 403)

        run_spec = {"kind": "BACKFILL", "from": START.isoformat(), "to": END.isoformat()}
        approved = self.approved(scope, updated[2]["data"])
        self.assertEqual(self.mutate("POST", scope_path + "/runs", run_spec, cookie=viewer, headers=approved)[0], 403)
        stale_run = self.mutate("POST", scope_path + "/runs", run_spec, headers=self.approved(scope, connection))
        self.assertEqual(stale_run[0], 409, stale_run[2])
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.ingest_run").fetchone(), (0,))
        key = uuid4().hex
        accepted = self.mutate("POST", scope_path + "/runs", run_spec, key=key, headers=approved)
        self.assertEqual(accepted[0], 202, accepted[2])
        self.assertEqual(self.mutate("POST", scope_path + "/runs", run_spec, key=key, headers=approved)[2], accepted[2])
        run = accepted[2]["data"]["runId"]
        trace = accepted[2]["traceId"]
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.ingest_run WHERE trace_id=%s", (trace,)).fetchone(), (1,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.audit_event WHERE trace_id=%s AND action='INGEST_RUN_REQUEST'", (trace,)).fetchone(), (1,))

        fixture = SixSources()
        adapters = fixture.adapters()
        worker = OutboxWorker(self.db, {
            DISCOVER: lambda db, task: discover_page(db, task, adapters),
            ARCHIVE: lambda db, task: archive_item(db, task, adapters, self.storage),
        })
        for _ in range(5):
            if not worker.run_once():
                break
        path = f"/api/v1/admin/runs/{run}"
        details = self.request("GET", path, cookie=a_manager)
        self.assertEqual(details[0], 200, details[2])
        self.assertEqual(details[2]["data"]["archived"], 2)
        self.assertNotIn("cursorAfter", details[2]["data"])
        self.assertEqual(self.request("GET", path, cookie=b_manager)[0], 404)
        self.assertEqual(self.request("GET", path, cookie=viewer)[0], 403)
        first = self.request("GET", path + "/items?limit=1", cookie=a_manager)[2]["data"]
        cursor = urlencode({"cursor": first["nextCursor"]})
        second = self.request("GET", path + "/items?" + cursor, cookie=a_manager)[2]["data"]
        self.assertEqual(len(second["items"]), 1)
        entry = first["items"][0]
        pure_admin = self.request("GET", path + "/items", cookie=self.admin)[2]["data"]
        self.assertTrue(all("itemId" not in item for item in pure_admin["items"]))
        self.assertEqual(self.request("GET", f"/api/v1/items/{entry['itemId']}", cookie=self.admin)[0], 404)

        self.db.execute("UPDATE public.ingest_item SET state='FAILED',phase='VERIFY',error_code='FIXTURE_FAILURE' WHERE id=%s", (entry["id"],))
        failure = self.request("GET", path + "/items", cookie=self.admin)[2]["data"]["items"][0]
        self.assertEqual((failure["phase"], failure["errorCode"], failure["canRetry"]), ("VERIFY", "FIXTURE_FAILURE", True))
        self.assertTrue(failure["traceId"])
        retry_spec = {"itemIds": [entry["id"]]}
        self.assertEqual(self.mutate("POST", path + "/retry", retry_spec, cookie=a_manager)[0], 403)
        retry_key = uuid4().hex
        retry = self.mutate("POST", path + "/retry", retry_spec, key=retry_key)
        self.assertEqual(retry[0], 202, retry[2])
        self.assertEqual(self.mutate("POST", path + "/retry", retry_spec, key=retry_key)[2], retry[2])
        revoke = {"authorizationRef": "approved scope", "aclMaxAgeSeconds": 3600, "state": "REVOKED"}
        self.assertEqual(self.mutate("PUT", scope_path, revoke, revision=scope["revision"])[0], 200)
        self.assertEqual(self.mutate("POST", scope_path + "/runs", run_spec, key=key, headers=approved)[0], 422)
        self.assertEqual(self.mutate("POST", path + "/retry", retry_spec, key=retry_key)[0], 422)
        calls = fixture.calls
        self.assertTrue(worker.run_once())
        self.assertEqual(fixture.calls, calls)
        self.assertEqual(self.db.execute("SELECT state,error_code FROM public.ingest_item WHERE id=%s", (entry["id"],)).fetchone(),
                         ("BLOCKED", "SOURCE_SCOPE_AUTHORIZATION_INACTIVE"))

    def test_local_space_admin_imports_and_releases_approved_version(self):
        _, manager = self.actor("document-manager", "A", "SPACE_ADMIN")
        reader, viewer = self.actor("allowed-viewer", "A", "VIEWER")
        _, other = self.actor("other-viewer", "A", "VIEWER")
        connection, scope = self.source_scope(kind="DOCUMENT_FOLDER", selector="folder-fixture")
        status, _, binding = self.write("PUT", f"/api/v1/admin/sources/{connection['id']}/user-links", {
            "provider": "DINGTALK", "providerTenantKey": "fixture-ding", "externalUserKey": "employee",
            "userId": reader["userId"], "state": "VERIFIED", "verificationRef": "approved fixture identity",
        })
        self.assertEqual(status, 200, binding)
        body = {"items": [{"sourceId": "export-fixture", "sourceRevision": "1", "selectorId": "folder-fixture",
                           "kind": "DOCUMENT", "sourceTime": OBSERVED.isoformat(), "authorizationRef": "approved export",
                           "title": "获准文档", "bodyText": "获准导入的正文"}]}
        path = f"/api/v1/admin/scopes/{scope['id']}/imports"
        scope_path = f"/api/v1/admin/scopes/{scope['id']}"
        edit = self.mutate("PUT", scope_path, {"authorizationRef": "reapproved scope", "aclMaxAgeSeconds": 3600},
                           revision=scope["revision"])
        self.assertEqual(edit[0], 200, edit[2])
        stale_import = self.mutate("POST", path, body, cookie=manager, headers=self.approved(scope, connection))
        self.assertEqual(stale_import[0], 409, stale_import[2])
        approved = self.approved(edit[2]["data"], connection)
        for cookie, denied in ((self.admin, 404), (viewer, 403)):
            self.assertEqual(self.mutate("POST", path, body, cookie=cookie, headers=approved)[0], denied)
        accepted = self.mutate("POST", path, body, cookie=manager, headers=approved)
        self.assertEqual(accepted[0], 202, accepted[2])
        run = accepted[2]["data"]["runId"]
        entry, = self.request("GET", f"/api/v1/admin/runs/{run}/items", cookie=manager)[2]["data"]["items"]
        item, version = entry["itemId"], entry["versionId"]
        self.assertEqual(self.db.execute("SELECT state FROM public.kb_item WHERE id=%s", (item,)).fetchone(), ("PENDING",))
        download = f"/api/v1/items/{item}/versions/{version}/download"
        self.assertEqual(self.request("GET", download, cookie=viewer)[0], 404)
        snapshot = self.snapshot_request((UUID(version), ("VIEW", "PREVIEW", "DOWNLOAD")))
        granted = self.put(manager, f"/api/v1/items/{item}/source-acl", snapshot, entry["itemRevision"])
        self.assertEqual(granted[0], 200, granted[2])
        self.assertEqual(self.request("GET", download, cookie=viewer)[2], "获准导入的正文".encode())
        self.assertEqual(self.request("GET", download, cookie=other)[0], 404)
        directory = f"/api/v1/spaces/{self.spaces['A']}/items"
        visible, = self.request("GET", directory, cookie=viewer)[2]["data"]["items"]
        self.assertEqual((visible["id"], visible["sourcePlatform"]), (item, "DINGTALK"))
        self.assertNotIn("credentialRef", visible)
        self.assertEqual(self.request("GET", directory, cookie=other)[2]["data"]["items"], [])

    def test_file_verification_failure_reports_the_upload_trace(self):
        _, manager = self.actor("file-manager", "A", "SPACE_ADMIN")
        connection, scope = self.source_scope(kind="DOCUMENT_FOLDER", selector="folder-fixture")
        declared = {"contentType": "text/plain", "sizeBytes": 8, "sha256": hashlib.sha256(b"expected").hexdigest()}
        body = {"items": [{"sourceId": "corrupted-fixture", "sourceRevision": "1", "selectorId": "folder-fixture",
                           "kind": "DOCUMENT", "sourceTime": OBSERVED.isoformat(), "authorizationRef": "approved export",
                           "title": "获准原件", "file": declared}]}
        accepted = self.mutate("POST", f"/api/v1/admin/scopes/{scope['id']}/imports", body, cookie=manager,
                               headers=self.approved(scope, connection))
        self.assertEqual(accepted[0], 202, accepted[2])
        run = accepted[2]["data"]["runId"]
        target = {"spaceId": self.spaces["A"], "importItemId": accepted[2]["data"]["items"][0]["importItemId"]}
        signed = self.mutate("POST", "/api/v1/uploads", {**target, **declared, "fileName": "expected.txt"}, cookie=manager)
        self.assertEqual(signed[0], 201, signed[2])
        upload = signed[2]["data"]["uploadId"]
        self.storage.objects[f"staging/uploads/{upload}"] = b"tampered"
        queued = self.mutate("POST", f"/api/v1/uploads/{upload}/complete", {}, cookie=manager)
        self.assertEqual(queued[0], 202, queued[2])
        worker = OutboxWorker(self.db, {UPLOAD_VERIFY: lambda db, task: verify_upload(db, task, self.storage)})
        self.assertTrue(worker.run_once())
        verified = self.db.execute("SELECT trace_id,reason_code FROM public.audit_event WHERE resource_id=%s AND action='UPLOAD_VERIFY'", (upload,)).fetchone()
        self.assertIsNotNone(verified)
        entry, = self.request("GET", f"/api/v1/admin/runs/{run}/items", cookie=manager)[2]["data"]["items"]
        self.assertEqual((entry["traceId"], entry["errorCode"], entry["phase"]), (*verified, "UPLOAD_VERIFY"))

    def test_authorized_meeting_attachment_does_not_enable_unverified_host_discovery(self):
        _, manager = self.actor("meeting-manager", "A", "SPACE_ADMIN")
        reader, viewer = self.actor("meeting-reader", "A", "VIEWER")
        connection, scope = self.source_scope(provider="DINGTALK_MEETING", kind="MEETING_HOST", selector="approved-host")
        prefix = f"/api/v1/admin/scopes/{scope['id']}"
        approved = self.approved(scope, connection)
        submitted = self.mutate("POST", prefix + "/runs", {"kind": "BACKFILL", "from": START.isoformat(), "to": END.isoformat()}, headers=approved)
        self.assertEqual(submitted[0], 422, submitted[2])
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.ingest_run").fetchone(), (0,))
        bound = self.write("PUT", f"/api/v1/admin/sources/{connection['id']}/user-links", {
            "provider": "DINGTALK_MEETING", "providerTenantKey": "fixture-ding", "externalUserKey": "employee",
            "userId": reader["userId"], "state": "VERIFIED", "verificationRef": "approved reader",
        })
        self.assertEqual(bound[0], 200, bound[2])
        content = b"fixture meeting attachment"
        file = {"contentType": "text/plain", "sizeBytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        detail = {"key": "meeting-a", "subject": "Meeting example", "started_at": OBSERVED.isoformat(), "organizer_key": "other-host"}
        entry = {"sourceId": "meeting-a-file", "sourceRevision": "1", "selectorId": "approved-host", "kind": "MEETING_ATTACHMENT",
                 "sourceTime": OBSERVED.isoformat(), "authorizationRef": "approved attachment", "title": "会议附件", "file": file, "meeting": detail}
        outside = self.mutate("POST", prefix + "/imports", {"items": [entry]}, cookie=manager, headers=approved)
        self.assertEqual(outside[0], 422, outside[2])
        detail["organizer_key"] = "approved-host"
        response = self.mutate("POST", prefix + "/imports", {"items": [entry]}, cookie=manager, headers=approved)
        self.assertEqual(response[0], 202, response[2])
        imported = response[2]["data"]
        signed = self.mutate("POST", "/api/v1/uploads", {**file, "spaceId": self.spaces["A"],
                            "importItemId": imported["items"][0]["importItemId"], "fileName": "meeting-attachment.txt"}, cookie=manager)
        self.assertEqual(signed[0], 201, signed[2])
        upload = signed[2]["data"]["uploadId"]
        self.storage.objects[f"staging/uploads/{upload}"] = content
        self.assertEqual(self.mutate("POST", f"/api/v1/uploads/{upload}/complete", {}, cookie=manager)[0], 202)
        self.assertTrue(OutboxWorker(self.db, {UPLOAD_VERIFY: lambda db, task: verify_upload(db, task, self.storage)}).run_once())
        item, = self.request("GET", f"/api/v1/admin/runs/{imported['runId']}/items", cookie=manager)[2]["data"]["items"]
        self.assertEqual((item["state"], item["kind"]), ("STORED", "MEETING_ATTACHMENT"))
        path = f"/api/v1/items/{item['itemId']}/versions/{item['versionId']}/download"
        self.assertEqual(self.request("GET", path, cookie=viewer)[0], 404)
        snapshot = self.snapshot_request((UUID(item["versionId"]), ("VIEW", "DOWNLOAD")))
        self.assertEqual(self.put(manager, f"/api/v1/items/{item['itemId']}/source-acl", snapshot, item["itemRevision"])[0], 200)
        self.assertEqual(self.request("GET", path, cookie=viewer)[2], content)

    def test_preexisting_meeting_upload_rechecks_authorized_host_before_archiving(self):
        _, manager = self.actor("prior-meeting-manager", "A", "SPACE_ADMIN")
        connection, scope = self.source_scope(provider="DINGTALK_MEETING", kind="MEETING_HOST", selector="approved-host")
        content = b"unapproved fixture attachment"
        file = {"contentType": "text/plain", "sizeBytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        entry = {"sourceId": "prior-meeting-file", "sourceRevision": "1", "selectorId": "approved-host", "kind": "MEETING_ATTACHMENT",
                 "sourceTime": OBSERVED.isoformat(), "authorizationRef": "approved attachment", "title": "会议附件", "file": file,
                 "meeting": {"key": "prior-meeting", "subject": "Meeting example", "started_at": OBSERVED.isoformat(), "organizer_key": "approved-host"}}
        response = self.mutate("POST", f"/api/v1/admin/scopes/{scope['id']}/imports", {"items": [entry, {**entry, "sourceId": "missing-locator"}]}, cookie=manager,
                               headers=self.approved(scope, connection))
        self.assertEqual(response[0], 202, response[2])
        worker = OutboxWorker(self.db, {UPLOAD_VERIFY: lambda db, task: verify_upload(db, task, self.storage)})
        cases = (("jsonb_set(source_locator,'{export,meeting,organizer_key}','\"other-host\"'::jsonb)", "INGEST_EXPORT_MEETING_SCOPE_MISMATCH"),
                 ("NULL", "INGEST_EXPORT_MEETING_METADATA_INVALID"))
        for record, (legacy_locator, reason) in zip(response[2]["data"]["items"], cases, strict=True):
            capture = record["importItemId"]
            with self.subTest(reason=reason):
                signed = self.mutate("POST", "/api/v1/uploads", {**file, "spaceId": self.spaces["A"], "importItemId": capture,
                                    "fileName": "prior-meeting-attachment.txt"}, cookie=manager)
                self.assertEqual(signed[0], 201, signed[2])
                upload = signed[2]["data"]["uploadId"]
                self.storage.objects[f"staging/uploads/{upload}"] = content
                self.assertEqual(self.mutate("POST", f"/api/v1/uploads/{upload}/complete", {}, cookie=manager)[0], 202)
                # Simulate a legacy pending upload which was admitted before the metadata check.
                self.db.execute(f"UPDATE public.ingest_item SET source_locator={legacy_locator} WHERE id=%s", (capture,))
                self.assertTrue(worker.run_once())
                self.assertEqual(self.db.execute("SELECT state,error_code,result_version_id FROM public.upload_session WHERE id=%s", (upload,)).fetchone(),
                                 ("FAILED", reason, None))
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.kb_version").fetchone(), (0,))
        self.assertFalse(any(key.startswith("final/ingest/") for key in self.storage.objects))


class LocalIngestBrowserTests(LocalWorkBuddyActionsFixture):
    @unittest.skipUnless(os.environ.get("KB_BROWSER_BINARY"), "set KB_BROWSER_BINARY for the Chromium fixture")
    def test_browser_configures_collects_imports_and_reviews(self):
        manager, _ = self.actor("ingest-manager", "A", "SPACE_ADMIN")
        reader, _ = self.actor("ingest-reader", "A", "VIEWER")
        self.actor("ingest-outsider", "A", "VIEWER")
        stop = Event()
        adapters = SixSources().adapters()
        retry_from = OBSERVED + timedelta(microseconds=123456)
        retry_to = retry_from + timedelta(minutes=5)
        discover = adapters["DINGTALK"].discover
        fail_first = True

        def fixture_discovery(scope, start, end, checkpoint):
            nonlocal fail_first
            if fail_first and start == retry_from:
                fail_first = False
                raise PermanentTaskError("INGEST_FIXTURE_DISCOVERY_FAILURE")
            return discover(scope, start, end, checkpoint)

        def drain_source():
            with psycopg.connect(self.dsn, autocommit=True) as connection:
                worker = OutboxWorker(connection, {
                    DISCOVER: lambda db, task: discover_page(db, task, adapters),
                    ARCHIVE: lambda db, task: archive_item(db, task, adapters, self.storage),
                })
                while not stop.is_set():
                    if not worker.run_once():
                        stop.wait(0.05)

        with patch.object(adapters["DINGTALK"], "discover", side_effect=fixture_discovery), self.signed_upload_worker(1), ThreadPoolExecutor(max_workers=1) as executor:
            source_worker = executor.submit(drain_source)
            try:
                self.run_browser({"ingest": {"space": self.spaces["A"], "readerId": reader["userId"],
                                            "managerId": manager["userId"], "selector": DING_CHAT,
                                            "from": (START + timedelta(milliseconds=500)).isoformat(), "to": END.isoformat(),
                                            "replayFrom": retry_from.isoformat(), "replayTo": retry_to.isoformat(),
                                            "observed": OBSERVED.isoformat()}})
            finally:
                stop.set()
                source_worker.result(timeout=5)
