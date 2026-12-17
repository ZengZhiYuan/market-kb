import argparse
import logging

from psycopg import Connection

from app.database import connect_database
from app.audit import append_audit
from app.config import require_database_url
from app.migrate import load_migrations, verify_schema
from app.object_storage import configured_storage, ObjectStore, StorageError, matches_upload_staging_key
from app.outbox import OutboxTask, PermanentTaskError, RetryableTaskError, enqueue


CLEANUP_UPLOAD = "UPLOAD_STAGING_CLEANUP"
GRACE_MINUTES = 10
LOGGER = logging.getLogger(__name__)
VERIFICATION_FAILED = """EXISTS (SELECT FROM outbox_event v
                           WHERE v.dedupe_key='upload:'||s.id::text AND v.event_type='UPLOAD_VERIFY' AND v.state='FAILED')"""


def enqueue_expired_uploads(connection: Connection, *, limit: int = 100) -> int:
    if not 1 <= limit <= 1000:
        raise ValueError("Upload cleanup batch size must be from 1 to 1000")
    with connection.transaction():
        rows = connection.execute(
            f"""SELECT id,state,trace_id FROM upload_session s
               WHERE (s.state IN ('CREATED','COMPLETED','FAILED','EXPIRED') OR (s.state='VERIFYING' AND {VERIFICATION_FAILED}))
                 AND s.expires_at<=clock_timestamp()-make_interval(mins => %s)
                 AND NOT EXISTS (SELECT FROM outbox_event e WHERE e.dedupe_key='upload-cleanup:'||s.id::text)
               ORDER BY s.expires_at,s.id LIMIT %s FOR NO KEY UPDATE OF s SKIP LOCKED""", (GRACE_MINUTES, limit),
        ).fetchall()
        for identity, state, trace in rows:
            if state == "CREATED":
                connection.execute("UPDATE upload_session SET state='EXPIRED',error_code='UPLOAD_EXPIRED' WHERE id=%s", (identity,))
            enqueue(connection, event_type=CLEANUP_UPLOAD, aggregate_id=identity, dedupe_key=f"upload-cleanup:{identity}",
                    payload={}, trace_id=trace)
    return len(rows)


def raise_storage_error(error: StorageError) -> None:
    if error.retryable:
        raise RetryableTaskError(error.code) from None
    raise PermanentTaskError(error.code) from None


def clean_staging(connection: Connection, task: OutboxTask, store: ObjectStore) -> None:
    row = connection.execute(
        f"""SELECT staging_bucket,staging_key,multipart_id,
                  CASE WHEN s.state='VERIFYING' AND {VERIFICATION_FAILED} THEN 'FAILED' ELSE s.state END,space_id,
                  expires_at<=clock_timestamp()-make_interval(mins => %s)
           FROM upload_session s WHERE id=%s FOR NO KEY UPDATE""", (GRACE_MINUTES, task.aggregate_id),
    ).fetchone()
    if row is None:
        raise PermanentTaskError("UPLOAD_CLEANUP_SESSION_NOT_FOUND")
    bucket, key, multipart, state, space, eligible = row
    if state not in {"COMPLETED", "FAILED", "EXPIRED"} or not eligible:
        raise PermanentTaskError("UPLOAD_CLEANUP_SESSION_NOT_ELIGIBLE")
    if not matches_upload_staging_key(key, task.aggregate_id):
        raise PermanentTaskError("UPLOAD_CLEANUP_KEY_MISMATCH")
    if bucket != store.bucket:
        raise PermanentTaskError("UPLOAD_CLEANUP_BUCKET_MISMATCH")
    if connection.execute("SELECT 1 FROM kb_blob WHERE (bucket,object_key)=(%s,%s)", (bucket, key)).fetchone():
        raise PermanentTaskError("UPLOAD_CLEANUP_OBJECT_REFERENCED")
    if multipart:
        try:
            store.abort_multipart(bucket, key, multipart)
        except StorageError as error:
            if error.code != "OSS_MULTIPART_NOT_FOUND":
                raise_storage_error(error)
    try:
        store.delete(bucket, key)
    except StorageError as error:
        if error.code != "OSS_OBJECT_NOT_FOUND":
            raise_storage_error(error)
    append_audit(connection, actor_kind="SYSTEM", space_id=space, resource_id=task.aggregate_id,
                 action=CLEANUP_UPLOAD, result="SUCCESS", trace_id=task.trace_id,
                 details={"multipart": bool(multipart), "uploadState": state})


def handle_cleanup(connection: Connection, task: OutboxTask) -> None:
    store = configured_storage()
    if store is None:
        raise RetryableTaskError("UPLOAD_CLEANUP_OSS_NOT_CONFIGURED")
    clean_staging(connection, task, store)


def main() -> None:
    parser = argparse.ArgumentParser(description="Enqueue cleanup for expired upload staging objects.")
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    if not 1 <= args.limit <= 1000:
        parser.error("--limit must be from 1 to 1000")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    with connect_database(require_database_url(), autocommit=True, connect_timeout=5) as connection:
        verify_schema(connection, load_migrations())
        count = enqueue_expired_uploads(connection, limit=args.limit)
    LOGGER.info("upload_cleanup_enqueued count=%d", count)


if __name__ == "__main__":
    main()
