import hashlib
import json
import os
from collections import Counter
from unittest.mock import patch
from uuid import UUID, uuid4

from app.file_gateway import PREVIEW_CONVERT
from app.ingest import ARCHIVE, DISCOVER, RunRequest, begin_run, discover_page, lock_scope_for_run
from app.ingest_archive import archive_item
from app.preview_worker import produce_preview
from app.source_scopes import ConnectionCreate, ScopeCreate, create_connection, create_scope
from app.worker import OutboxWorker
from six_source_fixture import DING_DOC, END, MEETINGS, OBSERVED, RECORDINGS, START, WECOM_CREDENTIAL, SixSources
from test_local_policy_writes import LocalPolicyFixture
from test_six_source_archive import SCOPES, SixSourceArchiveFixture


class LocalSixSourceArchiveTests(SixSourceArchiveFixture, LocalPolicyFixture):
    def bind_reader(self, connection, provider, tenant, external, account):
        status, _, result = self.write("PUT", f"/api/v1/admin/sources/{connection}/user-links", {
            "provider": provider, "providerTenantKey": tenant, "externalUserKey": external, "userId": account["userId"],
            "state": "VERIFIED", "verificationRef": "approved fixture mapping",
        })
        self.assertEqual(status, 200, result)

    def prepare_sources(self, reader, summary):
        scopes, connections = {}, {}
        # Fixture setup starts at the same service functions used by source configuration and run admission.
        for provider, kind, external, count in SCOPES:
            if provider not in connections:
                tenant = "corp-a" if provider == "WECOM" else f"local-{provider.lower()}"
                credential = "env:KB_SIX_SOURCE_WECOM_FIXTURE" if provider == "WECOM" else "env:KB_FIXTURE_SOURCE"
                spec = ConnectionCreate.model_validate({"provider": provider, "providerTenantKey": tenant, "credentialRef": credential})
                with self.db.transaction():
                    connection, _, _ = create_connection(self.db, None, spec, uuid4().hex)
                identity = UUID(connection["id"])
                connections[provider] = identity
                self.bind_reader(identity, provider, tenant, "archive-reader", reader)
                if provider in MEETINGS:
                    self.bind_reader(identity, provider, tenant, "summary-viewer", summary)
            selector = {"kind": kind, "ids": [external]}
            if kind == "MINUTES":
                selector["meetingLinks"] = {external: {"meetingId": MEETINGS[provider], "startedAt": OBSERVED.isoformat()}}
            spec = ScopeCreate.model_validate({"spaceId": self.spaces["A"], "selector": selector,
                                               "historicalWindow": {"from": START, "to": END},
                                               "authorizationRef": "approved fixture scope", "aclMaxAgeSeconds": 300})
            with self.db.transaction():
                scope, _, _ = create_scope(self.db, connections[provider], spec, uuid4().hex)
            scopes[scope["id"]] = (provider, external, count)
        return scopes

    def run_scopes(self, scopes, worker):
        runs = {}
        actor = UUID(self.initial_admin["userId"])
        spec = RunRequest.model_validate({"kind": "BACKFILL", "from": START, "to": END})
        for scope_id, expected in scopes.items():
            trace = uuid4().hex
            with self.db.transaction():
                scope = lock_scope_for_run(self.db, UUID(scope_id), trace)
                runs[begin_run(self.db, scope, spec, actor, trace)] = expected
        self.drain_archive(worker)
        for run, (provider, selector, count) in runs.items():
            actual = self.db.execute(
                """SELECT r.state,r.requested_by,r.error_code,count(a.id),count(a.id) FILTER(WHERE a.state='STORED')
                   FROM public.ingest_run r LEFT JOIN public.ingest_item a ON a.run_id=r.id
                   WHERE r.id=%s GROUP BY r.id""", (run,),
            ).fetchone()
            self.assertEqual(actual, ("COMPLETED", actor, None, count, count), (provider, selector, actual))
        return self.archived_rows(runs)

    def write_archive_acl(self, item, revision, snapshot):
        status, _, result = self.put(self.manager, f"/api/v1/items/{item}/source-acl", snapshot, revision)
        self.assertEqual(status, 200, result)
        audit = self.db.execute(
            "SELECT actor_user_id,result FROM public.audit_event WHERE action='SOURCE_ACL_SET' AND resource_id=%s AND trace_id=%s",
            (item, result["traceId"]),
        ).fetchone()
        self.assertEqual(audit, (self.manager_id, "SUCCESS"))

    def assert_archive_denied(self, path, cookie, status):
        actual, headers, raw = self.raw_archive_file(path, cookie)
        self.assertEqual(actual, status)
        result = json.loads(raw)
        code = "RESOURCE_NOT_FOUND" if status == 404 else "ACTION_FORBIDDEN"
        self.assertEqual((result["error"]["code"], result["traceId"]), (code, headers["X-Trace-Id"]))
        self.assertRegex(result["traceId"], r"^[a-f0-9]{32}$")
        for key in ("ETag", "Content-Disposition", "Content-Range"):
            self.assertNotIn(key, headers)

    def check_local_access(self, rows, reader, summary, outsiders, sources):
        converted_sources = {
            sources.documents["FEISHU"][0]: ("application/pdf", b"%PDF-1.7\nfixture-local-docx-preview"),
            RECORDINGS["TENCENT_MEETING"]: ("video/mp4", RECORDINGS["TENCENT_MEETING"] + b"-local-playback"),
            RECORDINGS["FEISHU_MEETING"]: ("video/mp4", RECORDINGS["FEISHU_MEETING"] + b"-local-playback"),
        }
        converted = []

        def converter(source, output, _, mime):
            data = source.read_bytes()
            output_mime, output_data = converted_sources[data]
            self.assertEqual(mime, output_mime)
            output.write_bytes(output_data)
            converted.append(data)

        worker = OutboxWorker(self.db, {PREVIEW_CONVERT: lambda connection, task: produce_preview(
            connection, task, self.storage, converter,
        )})
        evidence, served = {}, Counter()
        for row in rows:
            provider, kind = row["provider"], row["kind"]
            path = f'/api/v1/items/{row["item_id"]}/versions/{row["version_id"]}'
            with self.subTest(provider=provider, kind=kind, version=row["version_no"]):
                status, headers, raw = self.raw_archive_file(path + "/download", reader)
                self.assertEqual(status, 200)
                self.check_download(row, headers, raw)
                download_trace = headers["X-Trace-Id"]
                self.assertRegex(download_trace, r"^[a-f0-9]{32}$")

                status, _, preview = self.request("GET", path + "/preview", cookie=reader)
                entry = converted_sources.get(raw)
                if entry is None:
                    self.assertEqual((status, preview["data"]["state"]), (200, "READY"))
                else:
                    self.assertEqual((status, preview["data"]["state"]), (202, "PENDING"))
                    self.assertTrue(worker.run_once())
                    status, _, preview = self.request("GET", path + "/preview", cookie=reader)
                    self.assertEqual((status, preview["data"]["state"]), (200, "READY"))
                asset = preview["data"]["path"]
                self.assertTrue(asset.startswith(path + "/preview-assets/"))
                status, headers, inline = self.raw_archive_file(asset, reader)
                self.assertEqual((status, inline), (200, entry[1] if entry else raw))
                self.assertRegex(headers["X-Trace-Id"], r"^[a-f0-9]{32}$")
                self.assertTrue(headers["Content-Disposition"].startswith("inline;"))
                if entry:
                    self.assertEqual(headers["Content-Type"], entry[0])
                    self.assertEqual(headers["ETag"], f'"{hashlib.sha256(inline).hexdigest()}"')

                with patch.object(self.storage, "open", wraps=self.storage.open) as opened:
                    for outsider in outsiders:
                        for route in (path + "/download", path + "/preview", asset):
                            self.assert_archive_denied(route, outsider, 404)
                    self.assert_archive_denied(path + "/download", summary, 403 if kind == "MEETING_MINUTES" else 404)
                    if kind != "MEETING_MINUTES":
                        self.assert_archive_denied(asset, summary, 404)
                    opened.assert_not_called()
                if kind == "MEETING_MINUTES":
                    status, _, content = self.raw_archive_file(asset, summary)
                    self.assertEqual((status, content), (200, raw))
                served[provider] += 1
                if kind == "MEETING_RECORDING" or provider == "WECOM" and kind == "DOCUMENT":
                    evidence[provider] = {"download": download_trace, "preview": headers["X-Trace-Id"]}
        self.assertEqual(served, {"DINGTALK": 4, "WECOM": 4, "FEISHU": 4, **dict.fromkeys(MEETINGS, 3)})
        self.assertCountEqual(converted, list(converted_sources))
        self.assertFalse(worker.run_once())
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.kb_preview WHERE state='READY'").fetchone(), (3,))
        return evidence

    def test_six_sources_reconcile_after_expiry_using_self_managed_accounts(self):
        manager, self.manager = self.actor("archive-admin", "A", "SPACE_ADMIN")
        self.manager_id = UUID(manager["userId"])
        reader, reader_cookie = self.actor("archive-reader", "A", "VIEWER")
        summary, summary_cookie = self.actor("summary-viewer", "A", "VIEWER")
        _, unbound = self.actor("same-park-no-source", "A", "VIEWER")
        _, other_park = self.actor("other-park", "B", "VIEWER")
        self.assertEqual(self.visible(reader_cookie), {"A": "VIEWER"})
        self.assertEqual(self.visible(other_park), {"B": "VIEWER"})
        self.assertEqual(self.visible(self.admin), {})
        sources = SixSources()
        self.enterContext(patch.dict(os.environ, {"KB_SIX_SOURCE_WECOM_FIXTURE": WECOM_CREDENTIAL}))
        scopes = self.prepare_sources(reader, summary)
        adapters = sources.adapters()
        worker = OutboxWorker(self.db, {
            DISCOVER: lambda connection, task: discover_page(connection, task, adapters),
            ARCHIVE: lambda connection, task: archive_item(connection, task, adapters, self.storage),
        })
        rows = self.run_scopes(scopes, worker)
        self.reconcile(rows, sources)
        original_objects = dict(self.storage.objects)
        for row in rows:
            self.assert_archive_denied(f'/api/v1/items/{row["item_id"]}/versions/{row["version_id"]}/download', reader_cookie, 404)
        replay = self.run_scopes(scopes, worker)
        version_state = ("external_key", "revision", "version_id", "version_no", "object_key", "sha256")
        self.assertCountEqual([tuple(row[key] for key in version_state) for row in replay],
                              [tuple(row[key] for key in version_state) for row in rows])
        self.assertEqual(self.storage.objects, original_objects)
        self.assertEqual(self.db.execute("SELECT count(*) FROM public.kb_version").fetchone(), (21,))
        self.release(rows)

        self.expire_source_access(sources, adapters, scopes)
        last_call = sources.calls
        evidence = self.check_local_access(rows, reader_cookie, summary_cookie, (unbound, other_park, self.admin), sources)
        self.assertEqual(sources.calls, last_call)
        self.assertEqual({key: value for key, value in self.storage.objects.items() if key.startswith("final/ingest/")}, original_objects)
        latest, = [row for row in rows if row["external_key"] == DING_DOC and row["revision"] == "2"]
        status, _, api = self.request("GET", f'/api/v1/items/{latest["item_id"]}', cookie=reader_cookie)
        self.assertEqual(status, 200, api)
        self.assertEqual(api["data"]["defaultVersionId"], str(latest["version_id"]))
        print("KB-13-T02 local gateway trace IDs " + json.dumps(evidence, sort_keys=True))
