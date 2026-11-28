import os

ORG_SNAPSHOT_MAX_SECONDS = 15 * 60


def require_database_url(variable: str = "DATABASE_URL") -> str:
    value = os.environ.get(variable, "").strip()
    if not value:
        raise RuntimeError(f"{variable} is required. Load the local .env file before running this command.")
    return value
