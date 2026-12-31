from tempfile import TemporaryFile
from datetime import timedelta
from unicodedata import normalize

from psycopg import Connection

from app.audit import append_audit
from app.authorized_imports import reconstructed_export
from app.ingest import advance_run_if_done, run_record
from app.ingest_archive import CaptureItem, StagedBlob, store_version, validate_entry
from app.item_access import ItemAccess
from app.object_storage import configured_storage, ObjectStore, StorageError, matches_upload_staging_key, object_key
from app.outbox import OutboxTask, PermanentTaskError, RetryableTaskError, enqueue
from app.source_scopes import load_scope
from app.upload_validation import INDEXABLE_BLOBS, MAX_INDEX_BYTES, InvalidUpload, validate_bytes
from app.upload_cleanup import CLEANUP_UPLOAD, GRACE_MINUTES
from app.uploads import ImportTarget, Upload, authorize_target, load_upload, lock_destination
from app.web_auth import AuthError


def record_failure(connection: Connection, upload: Upload, task: OutboxTask, code: str) -> None:
    row = connection.execute(
        "UPDATE upload_session SET state = 'FAILED',error_code = %s WHERE id = %s AND state = 'VERIFYING' RETURNING id",
        (code, upload.id),
    ).fetchone()
    if row is not None:
        if upload.import_id is not None:
            connection.execute("UPDATE ingest_item SET phase='UPLOAD_VERIFY',error_code=%s,updated_at=clock_timestamp() WHERE id=%s AND state='PENDING'",
                               (code, upload.import_id))
        append_audit(connection, actor_kind="SYSTEM", actor_user_id=upload.user_id, space_id=upload.space_id,
                     resource_id=upload.id, action="UPLOAD_VERIFY", result="FAILED", trace_id=task.trace_id,
                     reason_code=code)


def verify_upload(connection: Connection, task: OutboxTask, store: ObjectStore) -> None:
    corp = task.payload["corpId"]
    upload = load_upload(connection, task.aggregate_id, task.trace_id, local_identity=corp is None)
    if upload.state != "VERIFYING":
        if upload.state in {"FAILED", "COMPLETED"}:
            return
        raise RuntimeError("Upload verification requires VERIFYING state")
    if upload.bucket != store.bucket or upload.parts is None:
        record_failure(connection, upload, task, "UPLOAD_STORAGE_OR_MANIFEST_INVALID")
        return
    if not matches_upload_staging_key(upload.key, upload.id):
        record_failure(connection, upload, task, "UPLOAD_OSS_KEY_MISMATCH")
        return

    if corp is not None and connection.execute("SELECT to_regclass('kb_user') IS NOT NULL").fetchone()[0]:
        record_failure(connection, upload, task, "UPLOAD_LEGACY_IDENTITY_REVOKED")
        return
    shared_blob = None
    try:
        imported = authorize_target(ItemAccess(connection, corp, upload.user_id, task.trace_id), upload)
        if imported is not None and imported.locator is not None and imported.kind.startswith("MEETING_"):
            scope = load_scope(connection, imported.scope_id, task.trace_id)
            reconstructed_export(imported.locator, scope, task.trace_id)
        final_key = object_key(
            f"final/uploads/{upload.id}/{upload.sha256}" if imported is None or imported.locator is None else
            f"final/ingest/{imported.connection_id}/{imported.source_id}/{upload.sha256}"
        )
        if upload.multipart_id:
            try:
                store.complete_multipart(upload.key, upload.multipart_id, upload.parts)
            except StorageError as error:
                # Completion can succeed remotely before the local worker loses its lease.
                if error.code != "OSS_MULTIPART_NOT_FOUND":
                    raise
        with TemporaryFile() as verified:
            with store.open(store.bucket, upload.key) as chunks:
                validate_bytes(chunks, verified, upload.size, upload.sha256, upload.content_type)
            if imported is None and corp is None:
                connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (store.bucket + upload.sha256,))
                shared_blob = connection.execute(
                    """SELECT b.id,b.object_key FROM kb_blob b WHERE b.bucket=%s AND b.sha256=%s AND b.size_bytes=%s
                       AND EXISTS (SELECT FROM kb_version v WHERE v.blob_id=b.id)
                       ORDER BY b.id LIMIT 1""", (store.bucket, upload.sha256, upload.size),
                ).fetchone()
            if shared_blob:
                final_key = shared_blob[1]
            else:
                store.put(final_key, verified, upload.content_type, upload.size)
        # Check the final bytes as well before linking a version to the object.
        with store.open(store.bucket, final_key) as final, TemporaryFile() as checked:
            validate_bytes(final, checked, upload.size, upload.sha256, upload.content_type)
    except InvalidUpload as error:
        record_failure(connection, upload, task, error.code)
        return
    except StorageError as error:
        if shared_blob and error.code == "OSS_OBJECT_NOT_FOUND":
            raise RetryableTaskError("UPLOAD_SHARED_OBJECT_NOT_FOUND") from error
        if error.retryable:
            raise RetryableTaskError(error.code) from None
        record_failure(connection, upload, task, error.code)
        return
    except AuthError as error:
        record_failure(connection, upload, task, error.code if error.status == 409 else error.reason)
        return

    actor_table = "kb_user" if corp is None else "org_user"
    connection.execute(f"SELECT id FROM {actor_table} WHERE id = %s FOR SHARE", (upload.user_id,)).fetchone()
    if imported is not None:
        connection.execute("SELECT id FROM source_connection WHERE id=%s FOR SHARE", (imported.connection_id,)).fetchone()
        connection.execute("SELECT id FROM source_scope WHERE id=%s FOR SHARE", (imported.scope_id,)).fetchone()
    lock_destination(connection, upload)
    upload = load_upload(connection, upload.id, task.trace_id, local_identity=corp is None, lock=True)
    if upload.state != "VERIFYING":
        return
    try:
        access = ItemAccess(connection, corp, upload.user_id, task.trace_id)
        imported = authorize_target(access, upload, lock_import=True)
    except AuthError as error:
        record_failure(connection, upload, task, error.code if error.status == 409 else error.reason)
        return

    if imported is not None and imported.locator is not None:
        finish_export_upload(connection, task, upload, imported, final_key, store, local_identity=corp is None)
        return

    if shared_blob:
        # Purge can remove the last reference while bytes are being verified.
        # Lock only after rechecking the destination, in the same order as purge.
        blob = shared_blob[0]
        if not connection.execute("SELECT id FROM kb_blob WHERE id=%s FOR KEY SHARE", (blob,)).fetchone():
            raise RetryableTaskError("UPLOAD_SHARED_OBJECT_CHANGED")
    else:
        blob, = connection.execute(
            "INSERT INTO kb_blob (bucket,object_key,sha256,size_bytes,content_type) VALUES (%s,%s,%s,%s,%s) RETURNING id",
            (store.bucket, final_key, upload.sha256, upload.size, upload.content_type),
        ).fetchone()
    item = upload.target_id
    if item is None:
        (item,) = connection.execute(
            """
            INSERT INTO kb_item (space_id,parent_id,kind,title,name_key,created_by,source_object_id,access_mode,allow_manual_write)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
            """,
            (upload.space_id, upload.parent_id, imported.kind if imported else "DOCUMENT", upload.title,
             normalize("NFC", upload.title.casefold()), upload.user_id, imported.source_id if imported else None,
             "SOURCE" if imported else "INHERIT", imported is None),
        ).fetchone()
    publish = imported is None and (upload.target_id is None or access.item(item).mode == "INHERIT")
    (version,) = connection.execute(
        """
        INSERT INTO kb_version (item_id,version_no,blob_id,created_by,source_revision_key,released_at)
        SELECT %s,COALESCE(max(version_no),0)+1,%s,%s,%s,CASE WHEN %s THEN clock_timestamp() END
        FROM kb_version WHERE item_id = %s RETURNING id
        """,
        (item, blob, upload.user_id, imported.revision if imported else None, publish, item),
    ).fetchone()
    if corp is None:
        connection.execute("""UPDATE kb_version SET upload_content_type=%s,original_file_name=u.original_file_name
                              FROM upload_session u WHERE kb_version.id=%s AND u.id=%s""",
                           (upload.content_type, version, upload.id))
    if corp is None and imported is None:
        requested, supplied = connection.execute("SELECT auto_tag,agent_tags IS NOT NULL FROM upload_session WHERE id=%s",
                                                 (upload.id,)).fetchone()
        if requested and (supplied or (upload.content_type in INDEXABLE_BLOBS and upload.size <= MAX_INDEX_BYTES)):
            enqueue(connection, event_type="CLASSIFY_UPLOAD", aggregate_id=upload.id, dedupe_key=f"classify:{version}",
                    payload={"versionId": str(version)}, trace_id=task.trace_id)
    if upload.declared_source_platform is not None:
        connection.execute("UPDATE kb_version SET declared_source_platform=%s WHERE id=%s",
                           (upload.declared_source_platform, version))
    (revision,) = connection.execute(
        """
        UPDATE kb_item SET current_version_id = CASE WHEN %s THEN %s ELSE current_version_id END,
            state = CASE WHEN %s THEN 'ACTIVE' ELSE state END, revision = revision + 1, updated_at = clock_timestamp()
        WHERE id = %s RETURNING revision
        """, (publish, version, publish, item),
    ).fetchone()
    connection.execute(
        "UPDATE upload_session SET state = 'COMPLETED',result_version_id = %s,error_code = NULL WHERE id = %s",
        (version, upload.id),
    )
    if imported:
        connection.execute(
            """
            UPDATE ingest_item SET state = 'STORED',item_id = %s,version_id = %s,error_code = NULL,updated_at = clock_timestamp()
            WHERE id = %s
            """, (item, version, upload.import_id),
        )
        advance_run_if_done(connection, imported.run_id)
    if corp is None and imported is None:
        enqueue(connection, event_type=CLEANUP_UPLOAD, aggregate_id=upload.id, dedupe_key=f"upload-cleanup:{upload.id}",
                payload={}, trace_id=task.trace_id, available_at=upload.expires + timedelta(minutes=GRACE_MINUTES))
    payload = {"itemId": str(item), "versionId": str(version), "revision": revision, "released": publish}
    enqueue(connection, event_type="ITEM_VERSION_STORED", aggregate_id=item, dedupe_key=f"version:{version}",
            payload=payload, trace_id=task.trace_id)
    append_audit(connection, actor_kind="SYSTEM", actor_user_id=upload.user_id, space_id=upload.space_id,
                 resource_id=upload.id, version_id=version, action="UPLOAD_VERIFY", result="SUCCESS", trace_id=task.trace_id,
                 details={**payload, "declaredSourcePlatform": upload.declared_source_platform}
                 if upload.declared_source_platform else payload)


def finish_export_upload(connection: Connection, task: OutboxTask, upload: Upload, imported: ImportTarget,
                         final_key: str, store: ObjectStore, *, local_identity: bool) -> None:
    run = run_record(connection, imported.run_id)
    try:
        scope = load_scope(connection, imported.scope_id, task.trace_id)
        entry = reconstructed_export(imported.locator, scope, task.trace_id)
        capture = CaptureItem(upload.import_id, imported.source_id, imported.key, imported.revision, imported.kind,
                              imported.locator, imported.state)
        validate_entry(entry, scope, capture, run)
        blob = StagedBlob(store.bucket, final_key, upload.sha256, upload.size, upload.content_type)
        with connection.transaction():
            item, version = store_version(connection, scope, capture, entry, blob, task.trace_id)
    except AuthError as error:
        record_failure(connection, upload, task, error.reason)
        return
    except PermanentTaskError as error:
        record_failure(connection, upload, task, error.code)
        return
    connection.execute("UPDATE upload_session SET state='COMPLETED',result_version_id=%s,error_code=NULL WHERE id=%s",
                       (version, upload.id))
    if local_identity:
        connection.execute("""UPDATE kb_version SET original_file_name=u.original_file_name FROM upload_session u
                              WHERE kb_version.id=%s AND u.id=%s AND kb_version.original_file_name IS NULL""",
                           (version, upload.id))
    connection.execute("""UPDATE ingest_item SET state='STORED',item_id=%s,version_id=%s,error_code=NULL,phase='UPLOAD_VERIFY',
                          updated_at=clock_timestamp() WHERE id=%s""", (item, version, upload.import_id))
    advance_run_if_done(connection, imported.run_id)
    append_audit(connection, actor_kind="SYSTEM", actor_user_id=upload.user_id, space_id=upload.space_id,
                 resource_id=upload.id, version_id=version, action="UPLOAD_VERIFY", result="SUCCESS", trace_id=task.trace_id,
                 details={"itemId": str(item), "versionId": str(version), "importItemId": str(upload.import_id), "released": False})


def handle_upload(connection: Connection, task: OutboxTask) -> None:
    store = configured_storage()
    if store is None:
        raise RetryableTaskError("UPLOAD_OSS_NOT_CONFIGURED")
    verify_upload(connection, task, store)
