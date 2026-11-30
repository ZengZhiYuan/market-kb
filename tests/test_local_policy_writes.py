from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import UUID, uuid4

from app.web_auth import csrf_token, digest_token
from test_local_file_access import LocalFileAccessFixture


class LocalPolicyFixture(LocalFileAccessFixture):
    def actor(self, login, space, role):
        employee, cookie = self.employee(login)
        status, _, result = self.replace(employee, {space: role})
        self.assertEqual(status, 200, result)
        return result["data"], cookie

    def put(self, cookie, path, body, revision=0, *, key=None, headers=None):
        values = {"If-Match": str(revision), "Idempotency-Key": key or uuid4().hex, "X-CSRF-Token": csrf_token(cookie)}
        return self.request("PUT", path, cookie=cookie, body=body, headers={**values, **(headers or {})})

    def publication(self, subject, *assignments):
        grants = [{"subjectType": "USER", "subjectId": subject["userId"], "action": action, "versionId": str(version)}
                  for version, actions in assignments for action in actions]
        return {"mode": "PUBLISHED", "authorizationRef": "approved-publication", "agentAllowed": False, "grants": grants}

    def source_versions(self, item, versions):
        connection, scope = self.source(item)
        self.db.execute(
            "UPDATE public.kb_item SET state='PENDING',current_version_id=NULL,policy_checked_at=NULL,policy_valid_until=NULL WHERE id=%s",
            (item,),
        )
        self.db.execute("UPDATE public.kb_version SET released_at=NULL WHERE item_id=%s", (item,))
        run, = self.db.execute(
            "INSERT INTO public.ingest_run(scope_id,kind,state,trace_id) VALUES (%s,'INCREMENTAL','COMPLETED','fixture') RETURNING id",
            (scope,),
        ).fetchone()
        for version in versions:
            self.db.execute(
                """INSERT INTO public.ingest_item(run_id,source_object_id,discovered_key,artifact_kind,acquisition_mode,state,item_id,version_id)
                   SELECT %s,source_object_id,%s,'DOCUMENT','API','STORED',id,%s FROM public.kb_item WHERE id=%s""",
                (run, str(version), version, item),
            )
        return connection, scope

    def snapshot_request(self, *assignments, checked=None):
        if checked is None:
            checked, = self.db.execute("SELECT clock_timestamp()").fetchone()
        return {"authorizationRef": "checked-source-evidence", "checkedAt": checked.isoformat(),
                "validUntil": (checked + timedelta(minutes=10)).isoformat(),
                "versions": [{"versionId": str(version), "grants": [{"externalUserKey": "employee", "actions": actions}]}
                             for version, actions in assignments]}

    def assert_audit(self, item, action, trace, manager):
        actor, audit_space = self.db.execute(
            "SELECT actor_user_id,space_id FROM public.audit_event WHERE action=%s AND resource_id=%s AND trace_id=%s",
            (action, item, trace),
        ).fetchone()
        self.assertEqual((actor, str(audit_space)), (UUID(manager["userId"]), self.spaces["A"]))
        self.assertEqual(self.db.execute(
            "SELECT aggregate_id FROM public.outbox_event WHERE event_type='ITEM_POLICY_CHANGED' AND trace_id=%s",
            (trace,),
        ).fetchall(), [(item,)])

    def assert_failed_write(self, response, logs, reason, key, action):
        self.assertEqual(response[0], 503, response[2])
        trace = response[2]["traceId"]
        self.assertTrue(any(trace in row and reason in row and "sqlstate=23514" in row for row in logs.output))
        for table in ("audit_event", "outbox_event"):
            self.assertEqual(self.db.execute(f"SELECT count(*) FROM public.{table} WHERE trace_id=%s", (trace,)).fetchone(), (0,))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM public.api_idempotency WHERE operation=%s AND request_key=%s", (action, digest_token(key)),
        ).fetchone(), (0,))


class LocalPolicyWriteTests(LocalPolicyFixture):
    def test_publication_permissions_and_withdrawal_without_content_access(self):
        manager, manager_cookie = self.actor("park-manager", "A", "SPACE_ADMIN")
        reader, reader_cookie = self.actor("local-reader", "A", "VIEWER")
        _, editor = self.actor("park-editor", "A", "EDITOR")
        _, neighbor = self.actor("neighbor-manager", "B", "SPACE_ADMIN")
        inactive = self.write("POST", "/api/v1/admin/users", {"loginName": "awaiting", "displayName": "Awaiting"})[2]["data"]
        item, old, old_path, content = self.file("A", "景区政策", "版本一授权")
        _, new, new_path, _ = self.file("A", "景区政策", "未授权正文", item=item, number=2)
        route = f"/api/v1/items/{item}/policy"
        body = self.publication(reader, (old, ("VIEW", "DOWNLOAD", "PREVIEW")), (new, ("VIEW",)))

        for cookie, denied in ((reader_cookie, 403), (editor, 403), (neighbor, 404), (self.admin, 404)):
            self.assertEqual(self.put(cookie, route, body)[0], denied)
        self.assertEqual(self.put(manager_cookie, route, body, headers={"X-CSRF-Token": ""})[0], 403)
        self.assertEqual(self.put(manager_cookie, route, body, headers={"Origin": "https://other.invalid"})[0], 403)
        legacy_subject = {**body, "grants": [{**body["grants"][0], "subjectType": "DEPARTMENT"}]}
        self.assertEqual(self.put(manager_cookie, route, legacy_subject)[0], 400)
        self.assertEqual(self.put(manager_cookie, route, self.publication(inactive, (old, ("VIEW",))))[0], 400)

        key = uuid4().hex
        status, _, first = self.put(manager_cookie, route, body, key=key)
        self.assertEqual(status, 200, first)
        self.assertEqual(self.put(manager_cookie, route, body, key=key)[2], first)
        self.assertEqual(self.put(manager_cookie, route, body)[0], 409)
        self.assert_audit(item, "ITEM_POLICY_SET", first["traceId"], manager)
        self.assert_denied(manager_cookie, old_path + "/download", 404)
        self.assert_denied(reader_cookie, new_path + "/download", 403)
        self.assert_denied(reader_cookie, new_path + "/excerpts/0", 403)
        self.assertEqual(self.search(reader_cookie, "未授权正文")["items"], [])
        asset = self.ready(reader_cookie, old_path)
        ranges = {"Range": "bytes=0-3"}
        self.assertEqual(self.request("GET", old_path + "/download", cookie=reader_cookie, headers=ranges)[::2], (206, content[:4]))
        widen = self.publication(reader, (new, ("VIEW", "DOWNLOAD")))
        self.assertEqual(self.put(manager_cookie, route, widen, revision=1)[0], 403)

        narrow = self.publication(reader, (old, ("VIEW", "PREVIEW")), (new, ("VIEW",)))
        status, _, reduced = self.put(manager_cookie, route, narrow, revision=1)
        self.assertEqual(status, 200, reduced)
        self.assert_denied(reader_cookie, old_path + "/download", 403, headers=ranges)
        self.assertEqual(self.request("GET", asset, cookie=reader_cookie, headers=ranges)[0], 206)
        self.assertEqual(self.put(manager_cookie, route, self.publication(reader), revision=2)[0], 200)
        self.assert_denied(reader_cookie, asset, 404, headers=ranges)
        self.assert_denied(reader_cookie, old_path + "/download", 404, headers=ranges)
        self.assertEqual(self.search(reader_cookie, "景区政策")["items"], [])

    def test_source_acl_writes_restrict_to_verified_tenant_and_archived_versions(self):
        manager, manager_cookie = self.actor("source-manager", "A", "SPACE_ADMIN")
        reader, reader_cookie = self.actor("source-reader", "A", "VIEWER")
        _, neighbor = self.actor("neighbor-manager", "B", "SPACE_ADMIN")
        item, old, old_path, old_bytes = self.file("A", "来源档案", "来源一")
        _, new, new_path, _ = self.file("A", "来源档案", "来源二", item=item, number=2)
        _, outside, _, _ = self.file("A", "其他档案", "其他内容")
        source, scope = self.source_versions(item, [old, new])
        other_source, _ = self.source(self.file("A", "其他租户", "独立内容")[0])
        self.bind(other_source, reader)
        route = f"/api/v1/items/{item}/source-acl"
        body = self.snapshot_request((old, ["VIEW", "PREVIEW", "DOWNLOAD"]), (new, ["VIEW"]))
        self.assertEqual(self.put(manager_cookie, route, body)[0], 422)
        self.bind(source, reader)
        self.assertEqual(self.put(manager_cookie, route, body)[0], 409)
        self.assertEqual(self.put(manager_cookie, route, self.snapshot_request((outside, ["VIEW"])))[0], 422)
        self.db.execute("UPDATE public.source_scope SET state='PAUSED' WHERE id=%s", (scope,))
        body = self.snapshot_request((old, ["VIEW", "PREVIEW", "DOWNLOAD"]), (new, ["VIEW"]))
        self.assertEqual(self.put(manager_cookie, route, body)[0], 422)
        self.db.execute("UPDATE public.source_scope SET state='ACTIVE' WHERE id=%s", (scope,))
        for cookie, expected in ((reader_cookie, 404), (neighbor, 404), (self.admin, 404)):
            self.assertEqual(self.put(cookie, route, body)[0], expected)
        self.assertEqual(self.put(manager_cookie, route, body, headers={"X-CSRF-Token": ""})[0], 403)
        self.assertEqual(self.put(manager_cookie, route, body, headers={"Origin": "https://other.invalid"})[0], 403)

        key = uuid4().hex
        status, _, first = self.put(manager_cookie, route, body, key=key)
        self.assertEqual(status, 200, first)
        self.assertEqual(first["data"]["versionId"], str(new))
        self.assertEqual(self.put(manager_cookie, route, body, key=key)[2], first)
        self.assert_audit(item, "SOURCE_ACL_SET", first["traceId"], manager)
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM public.outbox_event WHERE event_type='ITEM_VERSION_RELEASED' AND trace_id=%s", (first["traceId"],),
        ).fetchone(), (2,))
        self.assert_denied(manager_cookie, old_path + "/download", 404)
        self.assert_denied(reader_cookie, new_path + "/download", 403)
        self.assert_denied(reader_cookie, new_path + "/preview", 403)
        asset = self.ready(reader_cookie, old_path)
        ranges = {"Range": "bytes=0-3"}
        self.assertEqual(self.request("GET", asset, cookie=reader_cookie, headers=ranges)[::2], (206, old_bytes[:4]))

        status, _, removed = self.put(manager_cookie, route, self.snapshot_request(), revision=1)
        self.assertEqual(status, 200, removed)
        self.assertEqual((removed["data"]["state"], removed["data"]["versionId"]), ("PENDING", None))
        self.assert_audit(item, "SOURCE_ACL_SET", removed["traceId"], manager)
        self.assert_denied(reader_cookie, old_path + "/download", 404, headers=ranges)
        self.assert_denied(reader_cookie, asset, 404, headers=ranges)
        self.assertEqual(self.search(reader_cookie, "来源档案")["items"], [])

    def test_policy_outbox_failure_rolls_back_grants_audit_and_replay_slot(self):
        manager, manager_cookie = self.actor("policy-manager", "A", "SPACE_ADMIN")
        reader, reader_cookie = self.actor("policy-reader", "A", "VIEWER")
        item, version, path, content = self.file("A", "回滚资料", "原有下载内容")
        route = f"/api/v1/items/{item}/policy"
        status, _, first = self.put(manager_cookie, route, self.publication(reader, (version, ("VIEW", "DOWNLOAD"))))
        self.assertEqual(status, 200, first)
        self.assert_audit(item, "ITEM_POLICY_SET", first["traceId"], manager)
        self.db.execute(
            "ALTER TABLE public.outbox_event ADD CONSTRAINT fixture_no_policy_event CHECK(event_type <> 'ITEM_POLICY_CHANGED') NOT VALID",
        )
        key = uuid4().hex
        withdrawal = self.publication(reader)
        with self.assertLogs("app.web_auth", level="ERROR") as logs:
            failed = self.put(manager_cookie, route, withdrawal, revision=1, key=key)
        self.assert_failed_write(failed, logs, "ITEM_POLICY_DATABASE_ERROR", key, "ITEM_POLICY_SET")
        self.assertEqual(self.db.execute("SELECT revision FROM public.kb_item WHERE id=%s", (item,)).fetchone(), (1,))
        self.assertEqual(self.request("GET", path + "/download", cookie=reader_cookie)[::2], (200, content))
        self.db.execute("ALTER TABLE public.outbox_event DROP CONSTRAINT fixture_no_policy_event")
        status, _, retried = self.put(manager_cookie, route, withdrawal, revision=1, key=key)
        self.assertEqual((status, retried["data"]["revision"]), (200, 2))
        self.assert_audit(item, "ITEM_POLICY_SET", retried["traceId"], manager)
        self.assert_denied(reader_cookie, path + "/download", 404)

    def test_source_audit_failure_rolls_back_version_release_and_preserves_previous_acl(self):
        manager, manager_cookie = self.actor("audit-manager", "A", "SPACE_ADMIN")
        reader, reader_cookie = self.actor("audit-reader", "A", "VIEWER")
        item, old, old_path, old_bytes = self.file("A", "来源回滚", "原始下载")
        _, new, new_path, _ = self.file("A", "来源回滚", "新版本", item=item, number=2)
        source, _ = self.source_versions(item, [old, new])
        self.bind(source, reader)
        route = f"/api/v1/items/{item}/source-acl"
        status, _, first = self.put(manager_cookie, route, self.snapshot_request((old, ["VIEW", "DOWNLOAD"])))
        self.assertEqual(status, 200, first)
        self.assert_audit(item, "SOURCE_ACL_SET", first["traceId"], manager)

        self.db.execute("ALTER TABLE public.audit_event ADD CONSTRAINT fixture_no_source_audit CHECK(action <> 'SOURCE_ACL_SET') NOT VALID")
        replacement = self.snapshot_request((new, ["VIEW", "DOWNLOAD"]))
        key = uuid4().hex
        with self.assertLogs("app.web_auth", level="ERROR") as logs:
            failed = self.put(manager_cookie, route, replacement, revision=1, key=key)
        self.assert_failed_write(failed, logs, "SOURCE_ACL_DATABASE_ERROR", key, "SOURCE_ACL_SET")
        self.assertEqual(self.db.execute("SELECT revision,current_version_id FROM public.kb_item WHERE id=%s", (item,)).fetchone(), (1, old))
        self.assertEqual(self.db.execute("SELECT released_at FROM public.kb_version WHERE id=%s", (new,)).fetchone(), (None,))
        self.assertEqual(self.request("GET", old_path + "/download", cookie=reader_cookie)[::2], (200, old_bytes))
        self.assert_denied(reader_cookie, new_path + "/download", 404)

        self.db.execute("ALTER TABLE public.audit_event DROP CONSTRAINT fixture_no_source_audit")
        status, _, retried = self.put(manager_cookie, route, replacement, revision=1, key=key)
        self.assertEqual((status, retried["data"]["versionId"]), (200, str(new)))
        self.assert_audit(item, "SOURCE_ACL_SET", retried["traceId"], manager)
        self.assert_denied(reader_cookie, old_path + "/download", 404, headers={"Range": "bytes=0-3"})
        self.assertEqual(self.request("GET", new_path + "/download", cookie=reader_cookie)[0], 200)

    def test_concurrent_source_updates_share_revision_and_replay_rechecks_current_role(self):
        manager, cookie = self.actor("concurrent-manager", "A", "SPACE_ADMIN")
        reader, _ = self.actor("concurrent-reader", "A", "VIEWER")
        item, version, _, _ = self.file("A", "权限并发", "夹具正文")
        source, _ = self.source_versions(item, [version])
        self.bind(source, reader)
        route = f"/api/v1/items/{item}/source-acl"
        body = self.snapshot_request((version, ["VIEW", "DOWNLOAD"]))
        keys = [uuid4().hex, uuid4().hex]
        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(lambda key: self.put(cookie, route, body, key=key), keys))
        self.assertCountEqual([status for status, _, _ in outcomes], [200, 409])
        replay_key = next(key for key, response in zip(keys, outcomes) if response[0] == 200)
        self.assertEqual(self.replace(manager, {"A": "VIEWER"})[0], 200)
        self.assertEqual(self.put(cookie, route, body, key=replay_key)[0], 404)
