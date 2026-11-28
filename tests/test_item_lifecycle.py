from unittest import TestCase
from unittest.mock import patch
from uuid import UUID, uuid4

from app.item_lifecycle import PURGE_ITEM
from app.purge_worker import DELETE_BLOB, delete_private_blob, purge_item
from app.web_auth import SESSION_COOKIE
from app.worker import OutboxWorker
from test_item_access import ItemAccessFixture
from test_uploads import MemoryStore


class ItemLifecycleTests(ItemAccessFixture, TestCase):
    def setUp(self):
        self.blobs = []
        with patch("app.item_lifecycle.retention_days", return_value=30):
            super().setUp()
        self.actor = self.login_as("manager")

    def clean_database(self):
        super().clean_database()
        self.db.execute("DELETE FROM public.kb_blob WHERE id=ANY(%s::uuid[])", (self.blobs,))

    def change(self, item, verb, revision, *, key=None):
        status, _, body = self.request("POST", f"/api/v1/items/{item}/{verb}", cookies={SESSION_COOKIE: self.actor[0]},
                                       csrf=self.actor[1], headers={"Idempotency-Key": key or uuid4().hex,
                                                                  "If-Match": f'"{revision}"'}, payload={"reason": "fixture"})
        return status, body

    def detail(self, item):
        return self.request("GET", f"/api/v1/items/{item}", cookies={SESSION_COOKIE: self.actor[0]})

    def test_trash_and_restore_recheck_status_and_revision(self):
        item = self.new_item()
        self.version(item)
        key = uuid4().hex
        status, body = self.change(item, "trash", 0, key=key)
        self.assertEqual((status, body["data"]["state"], body["data"]["revision"]), (200, "TRASHED", 1))
        self.assertEqual(self.detail(item)[0], 404)
        self.assertEqual(self.change(item, "trash", 0, key=key), (status, body))
        self.assertEqual(self.change(item, "restore", 0)[1]["error"]["code"], "REVISION_CONFLICT")
        event = self.db.execute("SELECT state,next_run_at FROM public.outbox_event WHERE dedupe_key=%s", (f"purge:{item}:1",)).fetchone()
        self.assertEqual(event[0], "QUEUED")
        self.assertEqual(event[1].isoformat(), body["data"]["retainUntil"])
        status, body = self.change(item, "restore", 1)
        self.assertEqual((status, body["data"]["state"], body["data"]["revision"]), (200, "ACTIVE", 2))
        self.assertEqual(self.detail(item)[0], 200)

    def test_protected_item_restore_remains_pending_and_metadata_is_filtered(self):
        item = self.new_item(mode="PUBLISHED")
        self.version(item)
        path = f"/api/v1/admin/spaces/{self.spaces['A']}/items?itemId={item}"
        status, _, body = self.request("GET", path, cookies={SESSION_COOKIE: self.actor[0]})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["items"][0]["id"], str(item))
        self.assertNotIn("title", body["data"]["items"][0])
        self.assertEqual(self.change(item, "trash", 0)[0], 200)
        self.assertEqual(self.change(item, "restore", 1)[1]["data"]["state"], "PENDING")

    def test_nonempty_folder_rejects_trashing(self):
        folder = self.new_item(kind="FOLDER")
        self.new_item(parent=folder)
        status, body = self.change(folder, "trash", 0)
        self.assertEqual((status, body["error"]["code"]), (409, "FOLDER_NOT_EMPTY"))

    def test_cross_space_publication_pins_source_version_and_revokes_with_it(self):
        self.db.execute("INSERT INTO public.kb_space_role (space_id,user_id,role) VALUES (%s,%s,'SPACE_ADMIN')",
                        (self.spaces["GROUP"], self.users["manager"]))
        item = self.new_item()
        original = self.version(item)
        token, csrf = self.actor
        route = f"/api/v1/items/{item}/publications"
        payload = {"versionId": str(original), "targetSpaceId": str(self.spaces["GROUP"]), "authorizationRef": "approval-fixture",
                   "grants": [{"subjectType": "USER", "subjectId": str(self.users["other"]), "action": "VIEW"}]}
        def publish(key):
            status, _, body = self.request("POST", route, cookies={SESSION_COOKIE: token}, csrf=csrf,
                                           headers={"Idempotency-Key": key}, payload=payload)
            return status, body
        status, body = publish("publish-fixture")
        self.assertEqual(status, 201, body)
        copy, version = body["data"]["itemId"], body["data"]["versionId"]
        self.items.append(UUID(copy))
        self.assertEqual(publish("publish-fixture"), (status, body))
        self.assertEqual(publish("another-key")[0], 409)
        self.assertEqual(self.db.execute("SELECT derived_from_version_id FROM public.kb_version WHERE id=%s", (version,)).fetchone()[0], original)
        other = self.login_as("other")
        self.assertEqual(self.request("GET", f"/api/v1/items/{copy}", cookies={SESSION_COOKIE: other[0]})[0], 200)
        self.assertEqual(self.change(item, "trash", 0)[0], 200)
        self.assertEqual(self.request("GET", f"/api/v1/items/{copy}", cookies={SESSION_COOKIE: other[0]})[0], 404)
        history = f"/api/v1/admin/spaces/{self.spaces['GROUP']}/audit?action=ITEM_PUBLICATION"
        status, _, audit = self.request("GET", history, cookies={SESSION_COOKIE: token})
        self.assertEqual(status, 200, audit)
        self.assertEqual(audit["data"]["items"][0]["resourceId"], copy)
        self.assertNotIn("authorizationRef", str(audit))

    def test_purge_respects_shared_objects_and_holds_and_deletes_unshared_file(self):
        storage = MemoryStore()
        items = [self.new_item() for _ in range(3)]
        versions = [self.version(item) for item in items]
        keys = ["final/fixture/shared", "final/fixture/only"]
        for key in keys:
            blob, = self.db.execute(
                "INSERT INTO public.kb_blob (bucket,object_key,sha256,size_bytes,content_type) VALUES (%s,%s,%s,1,'text/plain') RETURNING id",
                (storage.bucket, key, "a" * 64),
            ).fetchone()
            self.blobs.append(blob)
            storage.objects[key] = b"a"
        for version, blob in zip(versions, (self.blobs[0], self.blobs[0], self.blobs[1]), strict=True):
            self.db.execute("UPDATE public.kb_version SET blob_id=%s WHERE id=%s", (blob, version))
        self.db.execute("UPDATE public.kb_item SET retention_hold=true WHERE id=%s", (items[1],))
        for item in items:
            self.assertEqual(self.change(item, "trash", 0)[0], 200)
        self.db.execute("UPDATE public.kb_item SET retain_until=clock_timestamp()-interval '1 minute' WHERE id=ANY(%s)", (items,))
        self.db.execute("UPDATE public.outbox_event SET next_run_at=clock_timestamp() WHERE event_type=%s AND aggregate_id=ANY(%s)",
                        (PURGE_ITEM, items))
        worker = OutboxWorker(self.db, {PURGE_ITEM: purge_item, DELETE_BLOB: lambda conn, task: delete_private_blob(conn, task, storage)})
        for _ in range(4):
            self.assertTrue(worker.run_once())
        states = dict(self.db.execute("SELECT id,state FROM public.kb_item WHERE id=ANY(%s)", (items,)).fetchall())
        self.assertEqual([states[item] for item in items], ["PURGED", "TRASHED", "PURGED"])
        self.assertEqual(set(storage.objects), {keys[0]})

    def test_manual_draft_release_limits_the_new_version_to_its_approved_audience(self):
        item = self.new_item(mode="PUBLISHED")
        prior = self.version(item)
        draft = self.version(item, 2, released=False)
        blob, = self.db.execute("""INSERT INTO public.kb_blob (bucket,object_key,sha256,size_bytes,content_type)
                                    VALUES ('fixture',%s,%s,1,'text/plain') RETURNING id""", (f"final/{uuid4()}", "b" * 64)).fetchone()
        self.blobs.append(blob)
        self.db.execute("UPDATE public.kb_version SET blob_id=%s WHERE id=%s", (blob, draft))
        self.grant(item, "VIEW", user="manager")
        self.grant(item, "PREVIEW", user="manager")
        self.grant(item, "VIEW", user="reader")
        self.db.execute("INSERT INTO public.kb_space_role (space_id,user_id,role) VALUES (%s,%s,'VIEWER')",
                        (self.spaces["A"], self.users["other"]))
        token, csrf = self.actor
        status, _, body = self.request("POST", f"/api/v1/items/{item}/versions/{draft}/release",
                                       cookies={SESSION_COOKIE: token}, csrf=csrf,
                                       headers={"Idempotency-Key": "fixture-release", "If-Match": '"0"'},
                                       payload={"authorizationRef": "fixture", "grants": [{"subjectType": "USER",
                                           "subjectId": str(self.users["other"]), "action": "VIEW"}]})
        self.assertEqual(status, 200, body)
        for user, expected in (("reader", prior), ("other", draft)):
            actor = self.login_as(user)
            status, _, detail = self.request("GET", f"/api/v1/items/{item}", cookies={SESSION_COOKIE: actor[0]})
            self.assertEqual(status, 200, detail)
            self.assertEqual(detail["data"]["defaultVersionId"], str(expected))
