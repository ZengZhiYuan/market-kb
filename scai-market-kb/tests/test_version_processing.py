"""10 版本处理状态（上传/发布/正文检索/标签）与批量查询回归。"""

import hashlib
import unittest
from uuid import UUID, uuid4

from app.database import connect_database
from app.uploads import upload_release_state
from app.version_processing import content_states
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available


@unittest.skipUnless(database_available(), SKIP_REASON)
class VersionProcessingTests(unittest.TestCase):
    def setUp(self):
        self.app = KbTestApp()
        self.app.start()
        self.addCleanup(self.app.stop)
        self.admin = self.app.admin_client()
        self.park = self.app.space_id("park-p")
        self.app.set_space_roles(self.admin, self.app.admin_user_id, {self.park: "SPACE_ADMIN"})

    def make_version(self, *, title="处理状态资料", body_text="正文内容", blob_mime=None, blob_size=10,
                     upload_content_type=None, chunks=0, released=True, item_id=None,
                     version_no=1) -> dict:
        item_id = item_id or uuid4()
        version_id = uuid4()
        blob_id = None
        if blob_mime is not None:
            blob_id = uuid4()
            self.app.query(
                """INSERT INTO kb_blob (id,bucket,object_key,sha256,size_bytes,content_type)
                   VALUES (%s,'kb-test-bucket',%s,%s,%s,%s) RETURNING id""",
                (str(blob_id), f"final/test/{blob_id}", hashlib.sha256(blob_id.bytes).hexdigest(),
                 blob_size, blob_mime),
            )
        if item_id and self.app.query("SELECT 1 FROM kb_item WHERE id=%s", (str(item_id),)):
            pass
        else:
            self.app.execute(
                """INSERT INTO kb_item (id,space_id,parent_id,kind,title,name_key,state,access_mode,
                       allow_manual_write,revision,current_version_id)
                   VALUES (%s,%s,NULL,'DOCUMENT',%s,%s,'PENDING','INHERIT',true,1,NULL)""",
                (str(item_id), self.park, title, f"{title}-{item_id.hex}"),
            )
        self.app.execute(
            """INSERT INTO kb_version (id,item_id,version_no,body_text,blob_id,upload_content_type,
                   released_at,content_at)
               VALUES (%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN clock_timestamp() END,clock_timestamp())""",
            (str(version_id), str(item_id), version_no, body_text, str(blob_id) if blob_id else None,
             upload_content_type, released),
        )
        self.app.execute(
            """UPDATE kb_item SET state='ACTIVE',current_version_id=%s,revision=revision+1 WHERE id=%s""",
            (str(version_id), str(item_id)),
        )
        for ordinal in range(chunks):
            self.app.execute(
                """INSERT INTO kb_search_chunk (version_id,ordinal,text,terms)
                   VALUES (%s,%s,%s,to_tsvector('simple','chunk'))""",
                (str(version_id), ordinal, f"chunk {ordinal}"),
            )
        return {"itemId": str(item_id), "versionId": str(version_id)}

    def add_event(self, event_type, version_id=None, *, dedupe, state="QUEUED", error_code=None,
                  trace_id=None, aggregate_id=None):
        return self.app.query(
            """INSERT INTO outbox_event (event_type,aggregate_id,dedupe_key,payload,state,error_code,trace_id)
               VALUES (%s,%s,%s,'{}'::jsonb,%s,%s,%s) RETURNING id""",
            (event_type, aggregate_id or version_id, dedupe, state, error_code, trace_id or uuid4().hex),
        )[0][0]

    def content_event(self, version_id, state, *, error_code=None, trace_id=None):
        return self.add_event(
            "INDEX_DOCUMENT_CONTENT", version_id, dedupe=f"search-content:{version_id}",
            state=state, error_code=error_code, trace_id=trace_id,
        )

    def title_event(self, version_id, state, *, error_code=None, trace_id=None, released=False):
        event_type = "ITEM_VERSION_RELEASED" if released else "ITEM_VERSION_STORED"
        dedupe = f"release-version:{version_id}" if released else f"version:{version_id}"
        return self.add_event(event_type, version_id, dedupe=dedupe, state=state, error_code=error_code,
                              trace_id=trace_id)

    def test_content_states_cover_all_status_combinations(self):
        cases = {}
        pending = self.make_version(body_text="pending body")
        self.content_event(pending["versionId"], "QUEUED", trace_id="trace-content-pending")
        cases["pending_content"] = (pending["versionId"], "PENDING", "trace-content-pending")

        pending_title = self.make_version(body_text="title pending")
        self.title_event(pending_title["versionId"], "RUNNING", trace_id="trace-title-pending")
        cases["pending_title"] = (pending_title["versionId"], "PENDING", "trace-title-pending")

        ready = self.make_version(chunks=2)
        self.content_event(ready["versionId"], "COMPLETED", trace_id="trace-ready")
        cases["ready"] = (ready["versionId"], "READY", None)

        history = self.make_version(chunks=1)
        cases["historical_ready"] = (history["versionId"], "READY", None)

        no_text = self.make_version(body_text="");
        self.content_event(no_text["versionId"], "COMPLETED", trace_id="trace-no-text")
        cases["no_text"] = (no_text["versionId"], "NO_TEXT", "trace-no-text")

        unsupported_format = self.make_version(blob_mime="image/png", body_text=None)
        cases["unsupported_format"] = (unsupported_format["versionId"], "UNSUPPORTED", None)

        oversized = self.make_version(blob_mime="application/pdf", body_text=None, blob_size=64 * 1024 * 1024 + 1)
        self.content_event(oversized["versionId"], "FAILED", error_code="SEARCH_FILE_TOO_LARGE", trace_id="trace-size")
        cases["oversized"] = (oversized["versionId"], "UNSUPPORTED", "trace-size")

        too_long = self.make_version(blob_mime="application/pdf", body_text=None, blob_size=100)
        self.content_event(
            too_long["versionId"], "FAILED", error_code="SEARCH_TEXT_TOO_LARGE", trace_id="trace-text-size",
        )
        cases["too_long"] = (too_long["versionId"], "UNSUPPORTED", "trace-text-size")

        failed = self.make_version(body_text="pdf body")
        self.content_event(failed["versionId"], "FAILED", error_code="SEARCH_PDFTEXT_FAILED", trace_id="trace-fail")
        cases["failed"] = (failed["versionId"], "FAILED", "trace-fail")

        unknown_code = self.make_version(body_text="internal failure")
        self.content_event(
            unknown_code["versionId"], "FAILED", error_code="INTERNAL_SECRET_CODE", trace_id="trace-internal",
        )
        cases["unknown_code"] = (unknown_code["versionId"], "FAILED", "trace-internal")

        title_failed = self.make_version(body_text="title fail")
        self.title_event(title_failed["versionId"], "FAILED", error_code="SEARCH_PDFTEXT_FAILED", trace_id="trace-title-fail")
        cases["title_failed"] = (title_failed["versionId"], "FAILED", "trace-title-fail")

        unknown = self.make_version(body_text="no events")
        cases["unknown"] = (unknown["versionId"], "UNKNOWN", None)

        title_done = self.make_version(body_text="title only")
        self.title_event(title_done["versionId"], "COMPLETED")
        cases["title_done_no_content"] = (title_done["versionId"], "UNKNOWN", None)

        pdf_no_text = self.make_version(blob_mime="application/pdf", body_text=None, blob_size=100)
        self.content_event(pdf_no_text["versionId"], "COMPLETED", trace_id="trace-pdf")
        cases["pdf_no_text"] = (pdf_no_text["versionId"], "NO_TEXT", "trace-pdf")

        class CountingConnection:
            def __init__(self, inner):
                self.inner = inner
                self.calls = 0

            def execute(self, *args, **kwargs):
                self.calls += 1
                return self.inner.execute(*args, **kwargs)

        with connect_database(self.app.database_url, autocommit=True) as connection:
            wrapper = CountingConnection(connection)
            states = content_states(wrapper, [cases[key][0] for key in cases])
            many_queries = wrapper.calls
            self.assertLessEqual(many_queries, 3)
            wrapper.calls = 0
            single = content_states(wrapper, [cases["ready"][0]])
            self.assertEqual(wrapper.calls, many_queries)
            self.assertEqual(wrapper.calls, 3)
            self.assertEqual(content_states(wrapper, []), {})
            self.assertEqual(wrapper.calls, 3)

        for name, (version_id, expected_state, trace) in cases.items():
            state = states[UUID(version_id)]
            self.assertEqual(state["state"], expected_state, name)
            if trace is not None:
                self.assertEqual(state["traceId"], trace, name)
            if expected_state == "FAILED" and name == "unknown_code":
                self.assertEqual(state["reason"], "正文处理失败")
                self.assertNotIn("INTERNAL_SECRET_CODE", state["reason"])
            if expected_state == "READY":
                self.assertIsNone(state["reason"])
        self.assertEqual(states[UUID(cases["unknown_code"][0])]["reason"], "正文处理失败")
        self.assertEqual(states[UUID(cases["ready"][0])]["chunkCount"], 2)
        self.assertEqual(single[UUID(cases["ready"][0])]["state"], "READY")

    def test_catalog_attaches_content_index_only_for_preview_permission(self):
        item = self.make_version(chunks=1)
        item_id, version_id = item["itemId"], item["versionId"]
        self.content_event(version_id, "COMPLETED", trace_id="trace-meta")
        tag_failed_version = self.make_version(
            item_id=item_id, version_no=2, blob_mime="application/pdf", body_text=None, blob_size=100,
        )
        self.content_event(tag_failed_version["versionId"], "COMPLETED", trace_id="trace-pdf-no-text")
        self.add_event(
            "CLASSIFY_UPLOAD", aggregate_id=uuid4(), dedupe=f"classify:{tag_failed_version['versionId']}",
            state="FAILED", error_code="TAG_AGENT_UNAVAILABLE", trace_id="trace-tag",
        )
        # 该资料默认版本指向新版本；先恢复为两个已发布版本，默认版为较新的 V2。
        detail = self.admin.get(f"/api/v1/items/{item_id}/versions/{version_id}")
        self.assertEqual(detail.status, 200, detail.body)
        self.assertEqual(detail.data["contentIndex"]["state"], "READY")
        detail2 = self.admin.get(f"/api/v1/items/{item_id}/versions/{tag_failed_version['versionId']}")
        self.assertEqual(detail2.status, 200, detail2.body)
        self.assertEqual(detail2.data["contentIndex"]["state"], "NO_TEXT")
        self.assertEqual(detail2.data["classification"]["state"], "FAILED")

        no_preview, _ = self.app.create_user(
            self.admin, "meta_no_preview", "无预览员工", modules=["browse"], roles={self.park: "VIEWER"},
        )
        hidden = no_preview.get(f"/api/v1/items/{item_id}/versions/{version_id}")
        self.assertEqual(hidden.status, 200, hidden.body)
        self.assertNotIn("contentIndex", hidden.data)
        listed = no_preview.get(f"/api/v1/items/{item_id}/versions")
        self.assertEqual(listed.status, 200, listed.body)
        self.assertTrue(all("contentIndex" not in entry for entry in listed.data["items"]))

        with_preview, _ = self.app.create_user(
            self.admin, "meta_preview", "有预览员工", modules=["browse", "preview"],
            roles={self.park: "VIEWER"},
        )
        visible = with_preview.get(f"/api/v1/items/{item_id}/versions/{version_id}")
        self.assertEqual(visible.status, 200, visible.body)
        self.assertEqual(visible.data["contentIndex"]["state"], "READY")

        # 仅获查看权（无 PREVIEW 动作）的版本即使账号有 preview 模块也不附正文状态。
        scoped = uuid4()
        scoped_version = uuid4()
        self.app.execute(
            """INSERT INTO kb_item (id,space_id,parent_id,kind,title,name_key,state,access_mode,
                   policy_evidence_ref,allow_manual_write,revision)
               VALUES (%s,%s,NULL,'DOCUMENT','受控资料','受控资料','PENDING','PUBLISHED','proof',false,1)""",
            (str(scoped), self.park),
        )
        self.app.execute(
            """INSERT INTO kb_version (id,item_id,version_no,body_text,released_at,content_at)
               VALUES (%s,%s,1,'scoped body',clock_timestamp(),clock_timestamp())""",
            (str(scoped_version), str(scoped)),
        )
        self.app.execute(
            "UPDATE kb_item SET state='ACTIVE',current_version_id=%s WHERE id=%s",
            (str(scoped_version), str(scoped)),
        )
        viewer2, viewer2_me = self.app.create_user(
            self.admin, "meta_scoped_viewer", "查看者", modules=["browse", "preview"],
            roles={self.park: "VIEWER"},
        )
        self.app.execute(
            """INSERT INTO kb_item_grant (item_id,user_id,action) VALUES (%s,%s,'VIEW')""",
            (str(scoped), viewer2_me["userId"]),
        )
        scoped_list = viewer2.get(f"/api/v1/items/{scoped}/versions")
        self.assertEqual(scoped_list.status, 200, scoped_list.body)
        self.assertEqual(len(scoped_list.data["items"]), 1)
        self.assertNotIn("contentIndex", scoped_list.data["items"][0])

        outsider, _ = self.app.create_user(
            self.admin, "meta_outsider", "无权员工", modules=["browse", "preview"],
            roles={self.app.space_id("group-g"): "VIEWER"},
        )
        denied = outsider.get(f"/api/v1/items/{item_id}/versions/{version_id}")
        self.assertEqual(denied.status, 404)
        self.assertIsNone(denied.data)

    def test_upload_status_release_state_for_released_and_pending_draft(self):
        admin_id = self.app.admin_user_id

        def upload(data: bytes, name: str, **extra):
            body = {
                "spaceId": self.park, "parentId": None, "fileName": name, "contentType": "text/plain",
                "sizeBytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), **extra,
            }
            initiated = self.admin.idempotent("POST", "/api/v1/uploads", body, key=str(uuid4()))
            self.assertEqual(initiated.status, 201, initiated.body)
            upload_id = initiated.data["uploadId"]
            return upload_id

        # 未完成会话没有 releaseState。
        created_id = upload(b"created only", "created.txt")
        created_status = self.admin.get(f"/api/v1/uploads/{created_id}")
        self.assertEqual(created_status.data["state"], "CREATED")
        self.assertNotIn("releaseState", created_status.data)

        from app.upload_worker import verify_upload

        data = b"released manual document"
        upload_id = upload(data, "manual.txt")
        self.app.storage.write_staging(f"staging/uploads/{upload_id}", data)
        self.admin.idempotent(
            "POST", f"/api/v1/uploads/{upload_id}/complete", {"parts": []}, key=str(uuid4()),
        )
        self.app.run_worker({"UPLOAD_VERIFY": lambda c, t: verify_upload(c, t, self.app.storage)})
        released = self.admin.get(f"/api/v1/uploads/{upload_id}")
        self.assertEqual(released.data["state"], "COMPLETED", released.body)
        self.assertEqual(released.data["releaseState"], "RELEASED")
        item_id, first_version = released.data["itemId"], released.data["versionId"]

        policy = self.admin.idempotent(
            "PUT", f"/api/v1/items/{item_id}/policy",
            {"mode": "PUBLISHED", "authorizationRef": "pub-proof", "agentAllowed": False,
             "grants": [
                 {"subjectType": "USER", "subjectId": admin_id, "action": "VIEW"},
                 {"subjectType": "USER", "subjectId": admin_id, "action": "PREVIEW"},
             ]},
            revision=released.data["revision"], key=str(uuid4()),
        )
        self.assertEqual(policy.status, 200, policy.body)
        draft_data = b"pending release draft"
        draft_upload = upload(
            draft_data, "draft.txt", targetItemId=item_id, expectedVersionId=first_version,
        )
        self.app.storage.write_staging(f"staging/uploads/{draft_upload}", draft_data)
        self.admin.idempotent(
            "POST", f"/api/v1/uploads/{draft_upload}/complete", {"parts": []}, key=str(uuid4()),
        )
        self.app.run_worker({"UPLOAD_VERIFY": lambda c, t: verify_upload(c, t, self.app.storage)})
        pending = self.admin.get(f"/api/v1/uploads/{draft_upload}")
        self.assertEqual(pending.data["state"], "COMPLETED", pending.body)
        self.assertEqual(pending.data["releaseState"], "PENDING_RELEASE")
        self.assertEqual(pending.data["itemId"], item_id)
        self.assertNotIn("classification", pending.data)

        # 状态助手对无法确认的记录返回 UNKNOWN。
        unknown_upload = type("UploadStub", (), {"version_id": uuid4()})()
        with connect_database(self.app.database_url, autocommit=True) as connection:
            self.assertEqual(upload_release_state(connection, unknown_upload), "UNKNOWN")


if __name__ == "__main__":
    unittest.main()
