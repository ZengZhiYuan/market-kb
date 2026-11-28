import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import psycopg

from app.config import require_database_url

LOGGER = logging.getLogger(__name__)
MIGRATIONS_DIRECTORY = Path(__file__).resolve().parents[1] / "db" / "migrations"
MIGRATION_FILENAME = re.compile(r"(\d{4})_[a-z0-9_]+\.sql")
MIGRATION_LOCK = int.from_bytes(
    hashlib.sha256(b"scai-market-kb:db-migrations").digest()[:8],
    byteorder="big",
    signed=True,
)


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


def _read_history(
    connection: psycopg.Connection, migrations: list[Migration]
) -> list[tuple[int, str, str]]:
    if connection.info.server_version < 160000:
        raise MigrationError("PostgreSQL 16 or later is required")

    try:
        applied = connection.execute(
            "SELECT version, filename, checksum FROM public.schema_migrations ORDER BY version"
        ).fetchall()
    except psycopg.errors.UndefinedTable as error:
        raise MigrationError("Database migration ledger is missing. Run python -m app.migrate.") from error

    for index, entry in enumerate(applied):
        if index >= len(migrations) or entry != migrations[index].ledger_entry:
            raise MigrationError(f"Migration history differs at version {entry[0]:04d} ({entry[1]})")
    return applied


def verify_schema(connection: psycopg.Connection, migrations: list[Migration]) -> None:
    applied = _read_history(connection, migrations)
    if len(applied) < len(migrations):
        next_migration = migrations[len(applied)].filename
        raise MigrationError(f"Database migration pending: {next_migration}")


def migrate(database_url: str, directory: Path = MIGRATIONS_DIRECTORY) -> list[str]:
    migrations = load_migrations(directory)
    LOGGER.info("migration_start expected=%d", len(migrations))

    with psycopg.connect(database_url, autocommit=True, connect_timeout=5) as connection:
        if connection.info.server_version < 160000:
            raise MigrationError("PostgreSQL 16 or later is required")
        connection.execute("SET lock_timeout = '10s'")
        connection.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK,))
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS public.schema_migrations (
                version integer PRIMARY KEY CHECK (version > 0),
                filename text NOT NULL UNIQUE,
                checksum text NOT NULL CHECK (checksum ~ '^[0-9a-f]{64}$'),
                applied_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        history = _read_history(connection, migrations)
        applied = []
        for migration in migrations[len(history) :]:
            LOGGER.info("migration_apply version=%04d file=%s", migration.version, migration.filename)
            try:
                with connection.transaction():
                    connection.execute(migration.sql, prepare=False)
                    connection.execute(
                        "INSERT INTO public.schema_migrations (version, filename, checksum) VALUES (%s, %s, %s)",
                        migration.ledger_entry,
                    )
            except psycopg.Error as error:
                sqlstate = error.sqlstate or "unknown"
                raise MigrationError(f"Migration {migration.filename} failed (SQLSTATE {sqlstate})") from error
            applied.append(migration.filename)
            LOGGER.info("migration_applied version=%04d file=%s", migration.version, migration.filename)

    LOGGER.info("migration_complete applied=%d total=%d", len(applied), len(migrations))
    return applied


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    migrate(require_database_url())


if __name__ == "__main__":
    main()
