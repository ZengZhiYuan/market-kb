"""Consolidate byte-verified historical uploads without merging items or versions."""

import hashlib

from app.audit import append_audit
from app.object_storage import configured_storage, StorageError, object_key
from app.outbox import PermanentTaskError, RetryableTaskError, enqueue
from app.purge_worker import DELETE_BLOB


def verify_object(store, bucket, key, size, digest):
    checksum = hashlib.sha256()
    count = 0
    with store.open(bucket, key) as chunks:
        for chunk in chunks:
            count += len(chunk)
            checksum.update(chunk)
    if count != size or checksum.hexdigest() != digest:
        raise PermanentTaskError("CONSOLIDATE_UPLOAD_HASH_MISMATCH")


def consolidate(connection, task, store):
    blob = task.aggregate_id
    row = connection.execute("SELECT bucket,sha256,size_bytes FROM kb_blob WHERE id=%s", (blob,)).fetchone()
    if row is None:
        return
    bucket, digest, size = row
    if store is None or bucket != store.bucket:
        raise RetryableTaskError("CONSOLIDATE_UPLOAD_STORAGE_UNAVAILABLE")
    connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (bucket + digest,))
    originals = connection.execute(
        """
        SELECT id,object_key FROM kb_blob b WHERE bucket=%s AND sha256=%s AND size_bytes=%s
        AND object_key ~ '(^|/)final/uploads/[0-9a-f-]+/[0-9a-f]{64}$'
        AND (id=%s OR id=(SELECT min_key.id FROM kb_blob min_key
            WHERE min_key.bucket=b.bucket AND min_key.sha256=b.sha256 AND min_key.size_bytes=b.size_bytes
            AND min_key.object_key ~ '(^|/)final/uploads/[0-9a-f-]+/[0-9a-f]{64}$'
            AND EXISTS(SELECT FROM kb_version WHERE blob_id=min_key.id) ORDER BY id LIMIT 1))
        ORDER BY id FOR UPDATE
    """,
        (bucket, digest, size, blob),
    ).fetchall()
    if len(originals) != 2 or originals[1][0] != blob:
        return
    (canonical, keep), (_, duplicate) = originals
    if not all(key.startswith((object_key("final/uploads/"), "final/uploads/")) for key in (keep, duplicate)):
        raise PermanentTaskError("CONSOLIDATE_UPLOAD_PREFIX_MISMATCH")
    if connection.execute(
        """SELECT 1 FROM kb_version v JOIN kb_item i ON i.id=v.item_id
                             WHERE v.blob_id=%s AND i.retention_hold LIMIT 1""",
        (blob,),
    ).fetchone():
        append_audit(
            connection,
            actor_kind="SYSTEM",
            resource_id=blob,
            action="UPLOAD_CONSOLIDATE",
            result="REJECTED",
            reason_code="RETENTION_HOLD",
            trace_id=task.trace_id,
        )
        return
    try:
        for key in (keep, duplicate):
            verify_object(store, bucket, key, size, digest)
    except StorageError as exc:
        raise (RetryableTaskError if exc.retryable else PermanentTaskError)(exc.code) from exc
    items = connection.execute(
        """UPDATE kb_version v SET blob_id=%s,
        upload_content_type=COALESCE(v.upload_content_type,b.content_type)
        FROM kb_blob b WHERE b.id=%s AND v.blob_id=b.id RETURNING v.item_id""",
        (canonical, blob),
    ).fetchall()
    if (
        items
        and connection.execute(
            """DELETE FROM kb_blob WHERE id=%s
            AND NOT EXISTS(SELECT FROM kb_preview WHERE blob_id=%s) RETURNING id""",
            (blob, blob),
        ).fetchone()
    ):
        item = items[0][0]
        (space,) = connection.execute("SELECT space_id FROM kb_item WHERE id=%s", (item,)).fetchone()
        enqueue(
            connection,
            event_type=DELETE_BLOB,
            aggregate_id=item,
            dedupe_key=f"delete-blob:{blob}",
            payload={"bucket": bucket, "objectKey": duplicate, "spaceId": str(space)},
            trace_id=task.trace_id,
        )
    append_audit(
        connection,
        actor_kind="SYSTEM",
        resource_id=blob,
        action="UPLOAD_CONSOLIDATE",
        result="SUCCESS",
        trace_id=task.trace_id,
        details={"canonicalBlob": str(canonical), "versions": len(items)},
    )


def handle_consolidation(connection, task):
    consolidate(connection, task, configured_storage())
