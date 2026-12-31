from psycopg import Connection

from app.audit import append_audit
from app.object_storage import configured_storage, ObjectStore, StorageError, object_key
from app.outbox import OutboxTask, PermanentTaskError, RetryableTaskError, enqueue

DELETE_BLOB = "DELETE_PRIVATE_BLOB"


def purge_item(connection: Connection, task: OutboxTask) -> None:
    item = task.aggregate_id
    target = connection.execute("SELECT space_id FROM kb_item WHERE id=%s", (item,)).fetchone()
    if target is None:
        return
    space, = target
    connection.execute("SELECT id FROM kb_space WHERE id=%s FOR NO KEY UPDATE", (space,)).fetchone()
    row = connection.execute(
        """SELECT state,revision,retention_hold,retain_until <= clock_timestamp() FROM kb_item
           WHERE id=%s FOR NO KEY UPDATE""", (item,),
    ).fetchone()
    if row is None or row[0] != "TRASHED" or row[1] != task.payload["revision"] or not row[3]:
        return
    if row[2]:
        append_audit(connection, actor_kind="SYSTEM", space_id=space, resource_id=item, action="ITEM_PURGE",
                     result="REJECTED", reason_code="RETENTION_HOLD", trace_id=task.trace_id)
        return
    candidates = [r[0] for r in connection.execute(
        """
        SELECT blob_id FROM kb_version WHERE item_id=%s AND blob_id IS NOT NULL
        UNION SELECT p.blob_id FROM kb_preview p JOIN kb_version v ON v.id=p.version_id
        WHERE v.item_id=%s AND p.blob_id IS NOT NULL
        """, (item, item),
    ).fetchall()]
    if candidates:
        # Prevent new foreign-key references while deciding which objects are unshared.
        connection.execute("SELECT id FROM kb_blob WHERE id=ANY(%s::uuid[]) ORDER BY id FOR UPDATE", (candidates,)).fetchall()
    for table in ("kb_preview", "kb_transcript_segment", "kb_search_chunk"):
        connection.execute(f"DELETE FROM {table} WHERE version_id IN (SELECT id FROM kb_version WHERE item_id=%s)", (item,))
    if connection.execute("SELECT to_regclass('kb_tag_suggestion') IS NOT NULL").fetchone()[0]:
        for table in ("kb_tag_suggestion", "kb_version_tag"):
            connection.execute(f"DELETE FROM {table} WHERE version_id IN (SELECT id FROM kb_version WHERE item_id=%s)", (item,))
        connection.execute("""UPDATE upload_session SET agent_tags=NULL WHERE agent_tags IS NOT NULL
                              AND result_version_id IN (SELECT id FROM kb_version WHERE item_id=%s)""", (item,))
    connection.execute("DELETE FROM kb_item_grant WHERE item_id=%s", (item,))
    connection.execute("""UPDATE kb_version SET blob_id=NULL,body_text=NULL,source_payload=NULL,released_at=NULL,
                          search_title_terms=''::tsvector
                          WHERE item_id=%s""", (item,))
    orphans = connection.execute(
        """
        DELETE FROM kb_blob b WHERE b.id=ANY(%s::uuid[])
          AND NOT EXISTS (SELECT FROM kb_version WHERE blob_id=b.id)
          AND NOT EXISTS (SELECT FROM kb_preview WHERE blob_id=b.id)
        RETURNING id,bucket,object_key
        """, (candidates,),
    ).fetchall()
    state = "PURGING" if orphans else "PURGED"
    connection.execute("""UPDATE kb_item SET state=%s,title='已清理',name_key=id::text,policy_evidence_ref=NULL,
                       current_version_id=NULL,agent_allowed=false,revision=revision+1,updated_at=clock_timestamp()
                       WHERE id=%s""", (state, item))
    for blob_id, bucket, key in orphans:
        enqueue(connection, event_type=DELETE_BLOB, aggregate_id=item, dedupe_key=f"delete-blob:{blob_id}",
                payload={"bucket": bucket, "objectKey": key, "spaceId": str(space)}, trace_id=task.trace_id)
    append_audit(connection, actor_kind="SYSTEM", space_id=space, resource_id=item, action="ITEM_PURGE", result=state,
                 trace_id=task.trace_id, details={"queuedObjectCount": len(orphans)})


def delete_private_blob(connection: Connection, task: OutboxTask, storage: ObjectStore) -> None:
    bucket, key = task.payload["bucket"], task.payload["objectKey"]
    if not key.startswith((object_key("final/"), "final/")):
        raise PermanentTaskError("PURGE_OSS_KEY_MISMATCH")
    if connection.execute("SELECT 1 FROM kb_blob WHERE (bucket,object_key)=(%s,%s)", (bucket, key)).fetchone() is not None:
        raise RetryableTaskError("OBJECT_REFERENCE_REAPPEARED")
    try:
        storage.delete(bucket, key)
    except StorageError as error:
        if error.code != "OSS_OBJECT_NOT_FOUND":
            raise RetryableTaskError(error.code) from None
    item = task.aggregate_id
    connection.execute("SELECT id FROM kb_item WHERE id=%s FOR NO KEY UPDATE", (item,)).fetchone()
    pending, = connection.execute(
        """SELECT EXISTS (SELECT FROM outbox_event WHERE aggregate_id=%s AND event_type=%s
                          AND id<>%s AND state<>'COMPLETED')""", (item, DELETE_BLOB, task.id),
    ).fetchone()
    if not pending:
        connection.execute("UPDATE kb_item SET state='PURGED',updated_at=clock_timestamp() WHERE id=%s AND state='PURGING'", (item,))
    append_audit(connection, actor_kind="SYSTEM", resource_id=item, action="PRIVATE_OBJECT_DELETE", result="SUCCESS",
                 trace_id=task.trace_id)


def handle_delete_blob(connection: Connection, task: OutboxTask) -> None:
    storage = configured_storage()
    if storage is None:
        raise RetryableTaskError("PURGE_OSS_NOT_CONFIGURED")
    delete_private_blob(connection, task, storage)
