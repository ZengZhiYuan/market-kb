import os
import re

import psycopg
from psycopg.conninfo import conninfo_to_dict


SCHEMA_NAME = re.compile(r"[a-z][a-z0-9_-]{0,62}")


def validate_schema(value: str) -> str:
    if not SCHEMA_NAME.fullmatch(value) or value.startswith("pg_") or value == "information_schema":
        raise ValueError("Invalid PostgreSQL schema name")
    return value


def database_schema() -> str:
    return validate_schema(os.environ.get("KB_DATABASE_SCHEMA", "public"))


def connect_database(database_url: str, *, options: str | None = None, **kwargs) -> psycopg.Connection:
    schema = database_schema()
    if options is None:
        options = conninfo_to_dict(database_url).get("options", os.environ.get("PGOPTIONS", ""))
    # PostgreSQL resolves built-ins implicitly in pg_catalog first. Explicitly
    # place pg_temp last and keep unrelated business schemas out of the path.
    search_path = f'-csearch_path="{schema}",pg_temp'
    return psycopg.connect(database_url, options=f"{options} {search_path}".lstrip(), **kwargs)
