import hashlib
import json
import os
import unittest
from collections import Counter, defaultdict
from datetime import timedelta
from http.client import HTTPConnection
from unittest.mock import patch
from uuid import UUID, uuid4

from psycopg.rows import dict_row

from app.ingest import ARCHIVE, DISCOVER, discover_page
from app.ingest_archive import archive_item
from app.outbox import PermanentTaskError
from app.source_scopes import load_scope
from app.web_auth import SESSION_COOKIE
from app.worker import OutboxWorker
from six_source_fixture import (
    ATTACHMENTS, CHAT, DING_CHAT, DING_DOC, DING_TASK, END, FE_DOC, FE_FOLDER, MEETINGS, MESSAGE_IDS,
    MESSAGE_TEXT, MINUTE, OBSERVED, RECORDINGS, SEGMENTS, START, SUMMARY, WE_CHAT, WE_DOC, WE_FOLDER, WECOM_CREDENTIAL, SixSources,
)
from test_ingest import IngestFixture


SCOPES = (
    ("DINGTALK", "CONVERSATION", DING_CHAT, 2),
    ("DINGTALK", "DOCUMENT_FOLDER", "ding-folder", 2),
    ("WECOM", "CONVERSATION", WE_CHAT, 3),
    ("WECOM", "DOCUMENT_FOLDER", WE_FOLDER, 1),
    ("FEISHU", "CONVERSATION", CHAT, 3),
    ("FEISHU", "DOCUMENT_FOLDER", FE_FOLDER, 1),
    ("DINGTALK_MEETING", "MINUTES", DING_TASK, 3),
    ("TENCENT_MEETING", "MEETING", "meeting-a", 3),
    ("FEISHU_MEETING", "MINUTES", MINUTE, 3),
)
DOC_IDS = {"DINGTALK": DING_DOC, "WECOM": WE_DOC, "FEISHU": FE_DOC}
ATTACHMENT_PARENTS = {"DINGTALK": MESSAGE_IDS["DINGTALK"], "WECOM": "we-msg-file", "FEISHU": "om_archive_file"}


class SixSourceArchiveFixture:
    def drain_archive(self, worker):
        for _ in range(100):
            if not worker.run_once():
                break
        else:
            self.fail("Archive fixture exceeded the expected outbox workload")

    def archived_rows(self, runs):
        with self.db.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(
                """SELECT c.provider, a.id AS archive_id, a.artifact_kind AS kind, a.discovered_key, a.source_revision_key AS revision,
                          a.acquisition_mode, a.source_locator, o.external_key, o.source_url, v.source_revision_key AS version_revision,
                          i.id AS item_id,v.id AS version_id,v.version_no,v.body_text,b.bucket,b.object_key,b.sha256,b.size_bytes,b.content_type,
                          m.external_meeting_key,parent.external_key AS parent_message
                   FROM public.ingest_item a JOIN public.source_object o ON o.id=a.source_object_id
                   JOIN public.source_connection c ON c.id=o.connection_id JOIN public.kb_item i ON i.id=a.item_id
                   JOIN public.kb_version v ON v.id=a.version_id LEFT JOIN public.kb_blob b ON b.id=v.blob_id
                   LEFT JOIN public.kb_meeting m ON m.id=i.meeting_id
                   LEFT JOIN public.source_object parent ON parent.id=i.message_source_object_id
                   WHERE a.run_id=ANY(%s::uuid[]) AND a.state='STORED'""", (list(runs),),
            ).fetchall()

    def reconcile(self, rows, sources):
        self.assertEqual(Counter(row["provider"] for row in rows), {p: 4 for p in DOC_IDS} | {p: 3 for p in MEETINGS})
        self.assertEqual(len({row["item_id"] for row in rows}), 20)
        self.assertEqual(len({row["version_id"] for row in rows}), 21)
        self.assertEqual(len(self.storage.objects), 10)
        for row in rows:
            provider, kind = row["provider"], row["kind"]
            with self.subTest(provider=provider, kind=kind, version=row["version_no"]):
                self.assertEqual(row["discovered_key"], row["external_key"])
                self.assertEqual(row["revision"], row["version_revision"])
                self.assertFalse(row["revision"].startswith("pending:"))
                self.assertEqual(row["acquisition_mode"], "API")
                self.assertIsNone(row["source_url"])
                trace, = self.db.execute(
                    """SELECT trace_id FROM public.audit_event WHERE action='INGEST_ARCHIVE'
                       AND result='STORED' AND resource_id=%s AND version_id=%s""", (row["archive_id"], row["version_id"]),
                ).fetchone()
                self.assertTrue(trace)
                locator = str(row["source_locator"])
                for secret in ("short-lived-fixture", "short-lived-cookie", "archive-download.fixture.test"):
                    self.assertNotIn(secret, locator)
                if kind.startswith("MEETING_"):
                    self.assertEqual(row["external_meeting_key"], MEETINGS[provider])
                if kind == "CHAT_MESSAGE":
                    if row["external_key"] == MESSAGE_IDS[provider]:
                        self.assertEqual(row["body_text"], MESSAGE_TEXT[provider])
                    else:
                        self.assertEqual(row["external_key"], ATTACHMENT_PARENTS[provider])
                        self.assertTrue(row["body_text"])
                if kind == "MEETING_MINUTES":
                    self.assertEqual(row["body_text"], SUMMARY[provider])
                if kind == "MEETING_TRANSCRIPT":
                    self.assertEqual(self.db.execute(
                        "SELECT start_ms,end_ms,body_text FROM public.kb_transcript_segment WHERE version_id=%s", (row["version_id"],),
                    ).fetchall(), [SEGMENTS[provider]])
                files = {
                    "CHAT_ATTACHMENT": lambda: ATTACHMENTS[provider],
                    "DOCUMENT": lambda: sources.documents[provider][row["version_no"] - 1],
                    "MEETING_RECORDING": lambda: RECORDINGS[provider],
                }
                if kind in files:
                    expected = files[kind]()
                    calculated = hashlib.sha256(expected).hexdigest()
                    self.assertEqual((row["bucket"], row["size_bytes"], row["sha256"]), (self.storage.bucket, len(expected), calculated))
                    self.assertEqual(self.storage.objects[row["object_key"]], expected)
                    self.assertTrue(row["object_key"].startswith("final/ingest/"))
                    if kind == "CHAT_ATTACHMENT":
                        self.assertEqual(row["parent_message"], ATTACHMENT_PARENTS[provider])
                    if kind == "DOCUMENT":
                        self.assertEqual(row["external_key"], DOC_IDS[provider])
                        if provider == "DINGTALK":
                            self.assertEqual(row["revision"], str(row["version_no"]))
                    if kind == "MEETING_RECORDING":
                        self.assertEqual(row["revision"], calculated)
                else:
                    self.assertIsNone(row["object_key"])

    def release(self, rows):
        versions = defaultdict(list)
        for row in rows:
            grants = [{"externalUserKey": "archive-reader", "actions": ["VIEW", "DOWNLOAD", "PREVIEW"]}]
            if row["kind"] == "MEETING_MINUTES":
                grants.append({"externalUserKey": "summary-viewer", "actions": ["VIEW", "PREVIEW"]})
            versions[row["item_id"]].append({"versionId": str(row["version_id"]), "grants": grants})
        checked, = self.db.execute("SELECT clock_timestamp()").fetchone()
        for item, rules in versions.items():
            revision, = self.db.execute("SELECT revision FROM public.kb_item WHERE id=%s", (item,)).fetchone()
            snapshot = {"authorizationRef": "fixture-source-approval", "checkedAt": checked.isoformat(),
                        "validUntil": (checked + timedelta(seconds=180)).isoformat(), "versions": rules}
            self.write_archive_acl(item, revision, snapshot)

    def expire_source_access(self, sources, adapters, scopes):
        sources.expired = True
        for provider in ("WECOM", "TENCENT_MEETING", "FEISHU_MEETING"):
            with self.assertRaisesRegex(PermanentTaskError, f"{provider}_MEDIA_HTTP_403"):
                with sources.media(provider).download(sources.link(provider)):
                    self.fail("Expired source link was accepted")
        for provider in ("DINGTALK", "FEISHU", "DINGTALK_MEETING"):
            identifier = next(key for key, values in scopes.items() if values[0] == provider)
            scope = load_scope(self.db, UUID(identifier), uuid4().hex)
            with self.assertRaisesRegex(PermanentTaskError, "FIXTURE_SOURCE_ACCESS_EXPIRED"):
                adapters[provider].discover(scope, START, END, None)

    def raw_archive_file(self, path, cookie):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request("GET", path, headers={"Cookie": f"{SESSION_COOKIE}={cookie}"})
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def check_download(self, row, headers, raw):
        self.assertEqual(int(headers["Content-Length"]), len(raw))
        if row["object_key"]:
            self.assertEqual((len(raw), hashlib.sha256(raw).hexdigest()), (row["size_bytes"], row["sha256"]))
            self.assertEqual(headers["ETag"], f'"{row["sha256"]}"')
            self.assertEqual(headers.get_content_type(), row["content_type"])
        elif row["kind"] == "MEETING_TRANSCRIPT":
            expected = SEGMENTS[row["provider"]]
            self.assertEqual(json.loads(raw), [dict(zip(("startMs", "endMs", "text"), expected, strict=True))])
        else:
            self.assertEqual(raw.decode(), row["body_text"])


class SixSourceArchiveTests(SixSourceArchiveFixture, IngestFixture, unittest.TestCase):
    def make_scopes(self):
        scopes = {}
        actors = {}
        for provider, kind, external, count in SCOPES:
            if provider not in actors:
                config = {"providerTenantKey": "corp-a", "credentialRef": "env:KB_SIX_SOURCE_WECOM_FIXTURE"} if provider == "WECOM" else {}
                connection = self.connection(self.system, provider, **config)
                actors[provider] = connection
                readers = {"archive-reader": "reader"}
                if provider in MEETINGS:
                    readers["summary-viewer"] = "manager"
                for source_user, employee in readers.items():
                    status, _, result = self.mutate("PUT", f"/api/v1/admin/sources/{connection}/user-links", {
                        "externalUserKey": source_user, "userId": str(self.users[employee]), "state": "VERIFIED",
                        "verificationRef": "fixture-source-reader-proof",
                    }, self.system)
                    self.assertEqual(status, 200, result)
            spec = self.scope_spec(kind=kind, ids=[external])
            if kind == "MINUTES":
                spec["selector"]["meetingLinks"] = {external: {
                    "meetingId": MEETINGS[provider], "startedAt": OBSERVED.isoformat(),
                }}
            status, _, result = self.mutate("POST", f"/api/v1/admin/sources/{actors[provider]}/scopes", spec, self.system)
            self.assertEqual(status, 201, result)
            scopes[result["data"]["id"]] = (provider, external, count)
        return scopes

    def run_scopes(self, scopes, worker):
        runs = {}
        for scope, expected in scopes.items():
            status, _, result = self.mutate("POST", f"/api/v1/admin/scopes/{scope}/runs", {
                "kind": "BACKFILL", "from": START.isoformat(), "to": END.isoformat(),
            }, self.system)
            self.assertEqual(status, 202, result)
            runs[result["data"]["runId"]] = expected
        self.drain_archive(worker)
        for run, (provider, selector, count) in runs.items():
            status, _, result = self.request("GET", f"/api/v1/admin/runs/{run}", cookies={SESSION_COOKIE: self.system[0]})
            self.assertEqual(status, 200, result)
            data = result["data"]
            self.assertEqual((data["state"], data["counts"]), ("COMPLETED", {"STORED": count}), (provider, selector, data))
        return self.archived_rows(runs)

    def write_archive_acl(self, item, revision, snapshot):
        status, _, result = self.request("PUT", f"/api/v1/items/{item}/source-acl",
                                         cookies={SESSION_COOKIE: self.manager[0]}, csrf=self.manager[1],
                                         headers={"If-Match": str(revision), "Idempotency-Key": f"archive-{item}"},
                                         payload=snapshot)
        self.assertEqual(status, 200, result)

    def file_response(self, path, actor):
        return self.raw_archive_file(path, actor[0])

    def check_archived_access(self, rows):
        reader = self.login_as("reader")
        other = self.login_as("other")
        previewed = set()
        for row in rows:
            path = f'/api/v1/items/{row["item_id"]}/versions/{row["version_id"]}'
            with self.subTest(provider=row["provider"], kind=row["kind"], version=row["version_no"]):
                response, headers, raw = self.file_response(path + "/download", reader)
                self.assertEqual(response, 200)
                self.check_download(row, headers, raw)
                for denied in (self.manager, other):
                    status, denied_headers, _ = self.file_response(path + "/download", denied)
                    expected = 403 if denied == self.manager and row["kind"] == "MEETING_MINUTES" else 404
                    self.assertEqual(status, expected)
                    self.assertNotIn("ETag", denied_headers)
                if row["kind"] in {"CHAT_ATTACHMENT", "MEETING_MINUTES"}:
                    status, _, preview = self.request("GET", path + "/preview", cookies={SESSION_COOKIE: reader[0]})
                    self.assertEqual((status, preview["data"]["state"]), (200, "READY"))
                    asset = preview["data"]["path"]
                    status, _, served = self.file_response(asset, reader)
                    self.assertEqual((status, served), (200, raw))
                    self.assertEqual(self.file_response(asset, other)[0], 404)
                    manager_status, _, manager_body = self.file_response(asset, self.manager)
                    if row["kind"] == "MEETING_MINUTES":
                        self.assertEqual((manager_status, manager_body), (200, raw))
                    else:
                        self.assertEqual(manager_status, 404)
                    previewed.add(row["provider"])
        self.assertEqual(previewed, set(DOC_IDS) | set(MEETINGS))
        latest, = [row for row in rows if row["external_key"] == DING_DOC and row["revision"] == "2"]
        status, _, result = self.request("GET", f'/api/v1/items/{latest["item_id"]}', cookies={SESSION_COOKIE: reader[0]})
        self.assertEqual(status, 200, result)
        self.assertEqual(result["data"]["defaultVersionId"], str(latest["version_id"]))

    def test_archival_reconciles_all_six_sources_and_survives_expired_source_links(self):
        sources = SixSources()
        self.enterContext(patch.dict(os.environ, {"KB_SIX_SOURCE_WECOM_FIXTURE": WECOM_CREDENTIAL}))
        adapters = sources.adapters()
        scopes = self.make_scopes()
        worker = OutboxWorker(self.db, {
            DISCOVER: lambda connection, task: discover_page(connection, task, adapters),
            ARCHIVE: lambda connection, task: archive_item(connection, task, adapters, self.storage),
        })
        rows = self.run_scopes(scopes, worker)
        self.reconcile(rows, sources)
        replay = self.run_scopes(scopes, worker)
        self.assertCountEqual([row["version_id"] for row in replay], [row["version_id"] for row in rows])
        self.assertEqual(len(self.storage.objects), 10)
        self.release(rows)

        self.expire_source_access(sources, adapters, scopes)
        last_origin_call = sources.calls
        self.check_archived_access(rows)
        self.assertEqual(sources.calls, last_origin_call)
