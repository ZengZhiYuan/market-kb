import argparse
import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql

from app.config import require_database_url
from app.database import connect_database, database_schema, validate_schema

LOGGER = logging.getLogger(__name__)
MIGRATIONS_DIRECTORY = Path(__file__).resolve().parents[1] / "db" / "migrations"
MIGRATION_FILENAME = re.compile(r"(\d{4})_[a-z0-9_]+\.sql")
CREATED_TABLE = re.compile(r"^CREATE TABLE public\.([a-z_][a-z0-9_]*)\s*\(", re.MULTILINE)
MIGRATION_LOCK = int.from_bytes(
    hashlib.sha256(b"scai-market-kb:db-migrations").digest()[:8],
    byteorder="big",
    signed=True,
)

# 这两份旧脚本比现行版本多建了 DWS 触发器；历史库触发器已手工清理，
# 这里只兼容下面两对已核对的文件内容，保留原库台账，也继续拒绝其他内容变更。
DWS_TRIGGER_MIGRATION_CHECKSUMS = {
    (24, "0024_employee_dws_auth.sql", "7c69f60177bba896aa4fe7448817a6715311a237cc4bbbb72f366078e0e00142"):
        "5684f906611cf29310876067d06209fcfd80d421a16954f87b6746edc1d3e68d",
    (26, "0026_dws_self_binding.sql", "2ebfbdf3fcda2c597939bca961bdad25a58d838ce8fe500b8cc19b6d1ba2cf42"):
        "a8fbf65817a5e34d5640558394ba66e243f54fe944d2845fdd34203764b40567",
}


class MigrationError(RuntimeError):
    """A migration cannot be applied or the database schema is not ready."""


@dataclass(frozen=True)
class Migration:
    version: int
    filename: str
    checksum: str
    sql: str

    @property
    def ledger_entry(self) -> tuple[int, str, str]:
        return self.version, self.filename, self.checksum


def load_migrations(directory: Path = MIGRATIONS_DIRECTORY) -> list[Migration]:
    paths = sorted(directory.glob("*.sql"))
    if not paths:
        raise MigrationError(f"No SQL migrations found in {directory}")

    migrations = []
    for version, path in enumerate(paths, start=1):
        match = MIGRATION_FILENAME.fullmatch(path.name)
        if match is None or int(match.group(1)) != version:
            raise MigrationError(f"Invalid migration sequence. Expected version {version:04d}, found {path.name}")
        contents = path.read_text(encoding="utf-8")
        if not contents.strip():
            raise MigrationError(f"Empty migration: {path.name}")
        checksum = hashlib.sha256(contents.encode("utf-8")).hexdigest()
        migrations.append(Migration(version, path.name, checksum, contents))
    return migrations


def migration_tables(migrations: list[Migration]) -> set[str]:
    return {"schema_migrations"} | {name for migration in migrations for name in CREATED_TABLE.findall(migration.sql)}


def require_migration_target(connection: psycopg.Connection, schema: str, expected_database: str | None = None) -> str:
    if connection.info.server_version < 160000:
        raise MigrationError("PostgreSQL 16 or later is required")
    database, current = connection.execute("SELECT current_database(), current_schema()").fetchone()
    if expected_database is not None and database != expected_database:
        raise MigrationError(f"Expected database {expected_database!r}, connected to {database!r}")
    if current != schema:
        raise MigrationError(f"Configured schema {schema!r} is missing or inaccessible in {database!r}")
    return database


def schema_objects(connection: psycopg.Connection, schema: str) -> set[tuple[str, str]]:
    return set(connection.execute(
        """SELECT c.relname,c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
           WHERE n.nspname=%s AND c.relkind NOT IN ('i','I')""", (schema,),
    ).fetchall())


def read_history(
    connection: psycopg.Connection, migrations: list[Migration], schema: str,
) -> list[tuple[int, str, str]]:
    try:
        applied = connection.execute(
            sql.SQL("SELECT version, filename, checksum FROM {}.schema_migrations ORDER BY version").format(sql.Identifier(schema)),
        ).fetchall()
    except psycopg.errors.UndefinedTable as error:
        raise MigrationError("Database migration ledger is missing. Run python -m app.migrate.") from error

    for index, entry in enumerate(applied):
        if index < len(migrations):
            expected = migrations[index].ledger_entry
            if entry == expected or (*entry[:2], DWS_TRIGGER_MIGRATION_CHECKSUMS.get(entry)) == expected:
                continue
        raise MigrationError(f"Migration history differs at version {entry[0]:04d} ({entry[1]})")
    return applied


def configured_history(connection: psycopg.Connection, migrations: list[Migration], schema: str) -> list[tuple[int, str, str]]:
    objects = schema_objects(connection, schema)
    if not objects:
        return []
    if ("schema_migrations", "r") not in objects:
        raise MigrationError(f"Schema {schema!r} is not empty and has no knowledge-base ledger")
    history = read_history(connection, migrations, schema)
    expected = {(name, "r") for name in migration_tables(migrations[:len(history)])}
    if objects != expected:
        raise MigrationError(f"Schema {schema!r} differs from its migration history: "
                             f"missing={sorted(expected - objects)} unexpected={sorted(objects - expected)}")
    return history


def require_create_privilege(connection: psycopg.Connection, schema: str) -> None:
    allowed, = connection.execute("SELECT has_schema_privilege(current_user, %s, 'CREATE')", (schema,)).fetchone()
    if not allowed:
        raise MigrationError(f"Current role cannot create tables in schema {schema!r}")


def verify_schema(connection: psycopg.Connection, migrations: list[Migration]) -> None:
    schema = database_schema()
    require_migration_target(connection, schema)
    applied = read_history(connection, migrations, schema) if schema == "public" else configured_history(connection, migrations, schema)
    if len(applied) < len(migrations):
        next_migration = migrations[len(applied)].filename
        raise MigrationError(f"Database migration pending: {next_migration}")


def migrate(database_url: str, directory: Path = MIGRATIONS_DIRECTORY, *, expected_database: str | None = None) -> list[str]:
    migrations = load_migrations(directory)
    schema = database_schema()
    identifier = sql.Identifier(schema)

    with connect_database(database_url, autocommit=True, connect_timeout=5) as connection:
        database = require_migration_target(connection, schema, expected_database)
        LOGGER.info("migration_start database=%s schema=%s expected=%d", database, schema, len(migrations))
        connection.execute("SET lock_timeout = '10s'")
        connection.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK,))
        if schema != "public":
            configured_history(connection, migrations, schema)
            require_create_privilege(connection, schema)
        connection.execute(
            sql.SQL("""
            CREATE TABLE IF NOT EXISTS {}.schema_migrations (
                version integer PRIMARY KEY CHECK (version > 0),
                filename text NOT NULL UNIQUE,
                checksum text NOT NULL CHECK (checksum ~ '^[0-9a-f]{{64}}$'),
                applied_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """).format(identifier)
        )
        history = read_history(connection, migrations, schema)
        schema_prefix = identifier.as_string(connection) + "."
        recorded = sql.SQL("INSERT INTO {}.schema_migrations (version, filename, checksum) VALUES (%s, %s, %s)").format(identifier)
        applied = []
        for migration in migrations[len(history) :]:
            LOGGER.info("migration_apply version=%04d file=%s", migration.version, migration.filename)
            try:
                with connection.transaction():
                    # Keep released SQL and its checksum stable. Qualify its
                    # table references at execution time from trusted files.
                    statement = migration.sql if schema == "public" else migration.sql.replace("public.", schema_prefix)
                    connection.execute(statement, prepare=False)
                    connection.execute(recorded, migration.ledger_entry)
            except psycopg.Error as error:
                sqlstate = error.sqlstate or "unknown"
                raise MigrationError(f"Migration {migration.filename} failed (SQLSTATE {sqlstate})") from error
            applied.append(migration.filename)
            LOGGER.info("migration_applied version=%04d file=%s", migration.version, migration.filename)
        if schema != "public":
            verify_schema(connection, migrations)

    LOGGER.info("migration_complete applied=%d total=%d", len(applied), len(migrations))
    return applied


def check_target(database_url: str, expected_database: str | None) -> None:
    schema = database_schema()
    migrations = load_migrations()
    with connect_database(database_url, connect_timeout=5) as connection:
        connection.execute("SET TRANSACTION READ ONLY")
        database = require_migration_target(connection, schema, expected_database)
        require_create_privilege(connection, schema)
        history = configured_history(connection, migrations, schema)
    LOGGER.info("migration_checked database=%s schema=%s applied=%d total=%d", database, schema, len(history), len(migrations))


def main() -> None:
    parser = argparse.ArgumentParser(description="Check or apply knowledge-base PostgreSQL migrations.")
    parser.add_argument("--expected-database")
    parser.add_argument("--expected-schema")
    parser.add_argument("--check", action="store_true", help="Validate the target and privileges without creating any objects")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    trace = uuid4().hex
    try:
        schema = database_schema()
        if args.expected_schema is not None and schema != validate_schema(args.expected_schema):
            raise MigrationError(f"Expected schema {args.expected_schema!r}, KB_DATABASE_SCHEMA selects {schema!r}")
        if args.check:
            check_target(require_database_url(), args.expected_database)
        else:
            migrate(require_database_url(), expected_database=args.expected_database)
    except psycopg.Error as error:
        LOGGER.error("migration_failed trace_id=%s error=%s sqlstate=%s", trace, type(error).__name__, error.sqlstate)
        raise SystemExit(1) from None
    except (RuntimeError, ValueError) as error:
        LOGGER.error("migration_failed trace_id=%s reason=%s", trace, error)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
