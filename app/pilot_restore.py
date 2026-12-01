import argparse
import hashlib
import logging
from uuid import uuid4


from app.database import connect_database
from app.config import require_database_url
from app.migrate import load_migrations, verify_schema
from app.object_storage import OSSStorage, StorageError


LOGGER = logging.getLogger(__name__)


def verify_objects(connection, storage, trace: str, *, limit: int | None = None) -> tuple[int, int, int]:
    verified, failed = 0, 0
    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        verify_schema(connection, load_migrations())
        total, = connection.execute("SELECT count(*) FROM kb_blob").fetchone()
        with connection.cursor(name="pilot_restore_objects") as refs:
            refs.execute("SELECT id,bucket,object_key,size_bytes,sha256 FROM kb_blob ORDER BY id LIMIT %s", (limit,))
            for identity, bucket, key, expected_size, expected_digest in refs:
                try:
                    if storage is None:
                        raise StorageError("PILOT_RESTORE_OSS_NOT_CONFIGURED")
                    size, digest = 0, hashlib.sha256()
                    with storage.open(bucket, key) as stream:
                        for chunk in stream:
                            size += len(chunk)
                            if size > expected_size:
                                raise StorageError("PILOT_RESTORE_SIZE_MISMATCH")
                            digest.update(chunk)
                    if size != expected_size or digest.hexdigest() != expected_digest:
                        raise StorageError("PILOT_RESTORE_FINGERPRINT_MISMATCH")
                except StorageError as error:
                    failed += 1
                    LOGGER.error("pilot_restore_object_failed trace_id=%s blob_id=%s code=%s", trace, identity, error.code)
                else:
                    verified += 1
    return total, verified, failed


def main():
    parser = argparse.ArgumentParser(description="Check every object referenced by the restored database against private storage.")
    parser.add_argument("--limit", type=int, help="Check a limited sample from the restored object catalog.")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    trace = uuid4().hex
    with connect_database(require_database_url(), autocommit=True, connect_timeout=5) as connection:
        total, verified, failed = verify_objects(connection, OSSStorage.from_env(), trace, limit=args.limit)
    LOGGER.info("pilot_restore trace_id=%s total_objects=%d verified=%d failed=%d unchecked=%d",
                trace, total, verified, failed, total - verified - failed)
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
