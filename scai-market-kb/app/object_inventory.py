import argparse
import logging
from datetime import datetime, timedelta
from uuid import uuid4

import psycopg
from psycopg import Connection

from app.database import connect_database
from app.config import require_database_url
from app.migrate import load_migrations, verify_schema
from app.object_storage import OSSStorage, StorageError, object_key


LOGGER = logging.getLogger(__name__)


def scan_final_objects(connection: Connection, storage: OSSStorage, trace: str, cutoff: datetime) -> tuple[int, int, int, int]:
    if cutoff.utcoffset() is None:
        raise ValueError("Final object cutoff must include a timezone")
    scanned, registered, unregistered, recent = 0, 0, 0, 0
    cursor, cursors = None, set()
    while True:
        objects, after = storage.list_final_objects(cursor)
        if after is not None and after in cursors:
            raise StorageError("OSS_LIST_CURSOR_REPEATED")
        old = [key for key, modified in objects if modified <= cutoff]
        with connection.transaction():
            connection.execute("SET TRANSACTION READ ONLY")
            in_catalog = {key for (key,) in connection.execute(
                "SELECT object_key FROM kb_blob WHERE bucket=%s AND object_key=ANY(%s)", (storage.bucket, old),
            )} if old else set()
        scanned += len(objects)
        registered += len(in_catalog)
        recent += len(objects) - len(old)
        candidates = [key for key in old if key not in in_catalog]
        unregistered += len(candidates)
        for key in candidates:
            LOGGER.warning("final_object_unregistered trace_id=%s object_key=%r", trace, key)
        if after is None:
            return scanned, registered, unregistered, recent
        cursors.add(after)
        cursor = after


def main() -> None:
    parser = argparse.ArgumentParser(description="Report old objects under final/ that have no database catalog entry.")
    parser.add_argument("--older-than-hours", type=int, default=24)
    args = parser.parse_args()
    if args.older_than_hours < 1 or args.older_than_hours > 8760:
        parser.error("--older-than-hours must be from 1 to 8760")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    trace = uuid4().hex
    try:
        storage = OSSStorage.from_env()
        if storage is None:
            raise StorageError("OBJECT_INVENTORY_OSS_NOT_CONFIGURED")
        with connect_database(require_database_url(), autocommit=True, connect_timeout=5) as connection:
            verify_schema(connection, load_migrations())
            now, = connection.execute("SELECT clock_timestamp()").fetchone()
            scanned, registered, missing, recent = scan_final_objects(
                connection, storage, trace, now - timedelta(hours=args.older_than_hours),
            )
    except StorageError as error:
        LOGGER.error("final_object_inventory_failed trace_id=%s code=%s", trace, error.code)
        raise SystemExit(1) from None
    except psycopg.Error as error:
        LOGGER.error("final_object_inventory_database_failed trace_id=%s sqlstate=%s error_type=%s", trace, error.sqlstate, type(error).__name__)
        raise SystemExit(1) from None
    LOGGER.info("final_object_inventory trace_id=%s prefix=%r scanned=%d registered=%d unregistered=%d recent=%d",
                trace, object_key("final/"), scanned, registered, missing, recent)
    if missing:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
