import argparse
import logging
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, RootModel, ValidationError

from app.database import connect_database
from app.audit import append_audit
from app.config import require_database_url
from app.ingest import IncrementalCheckpointPaused, RunRequest, begin_run, lock_scope_for_run
from app.migrate import load_migrations, verify_schema
from app.web_auth import AuthError


LOGGER = logging.getLogger(__name__)


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope_id: UUID
    first_from: AwareDatetime
    window_seconds: int = Field(default=3600, strict=True, ge=60, le=86400)
    delay_seconds: int = Field(default=60, strict=True, ge=0, le=3600)


class ScheduleManifest(RootModel[list[Schedule]]):
    root: list[Schedule] = Field(min_length=1, max_length=500)


class ScheduleError(RuntimeError):
    pass


def cursor_time(cursor):
    try:
        if not isinstance(cursor, dict) or cursor.get("complete") is not True:
            raise ValueError("Incomplete cursor")
        clock = datetime.fromisoformat(cursor.get("through"))
        if clock.utcoffset() is None:
            raise ValueError("Timezone required")
        return clock
    except (TypeError, ValueError):
        raise ScheduleError("INGEST_SCHEDULE_CURSOR_UNVERIFIED") from None


def enqueue_scheduled(connection, settings: Schedule, trace: str) -> tuple[str, UUID | None]:
    with connection.transaction():
        scope = lock_scope_for_run(connection, settings.scope_id, trace)
        cursor, now = connection.execute("SELECT cursor,clock_timestamp() FROM source_scope WHERE id=%s", (scope.id,)).fetchone()
        if settings.first_from < scope.starts_at or (scope.ends_at is not None and settings.first_from > scope.ends_at):
            raise ScheduleError("INGEST_SCHEDULE_START_OUTSIDE_APPROVAL")
        start = max(settings.first_from, cursor_time(cursor)) if cursor is not None else settings.first_from
        until = now - timedelta(seconds=settings.delay_seconds)
        if scope.ends_at is not None:
            until = min(until, scope.ends_at)
        if start >= until:
            return "CURRENT", None
        end = min(until, start + timedelta(seconds=settings.window_seconds))
        request = RunRequest(kind="INCREMENTAL", **{"from": start, "to": end})
        try:
            identity = begin_run(connection, scope, request, None, trace, allow_checkpoint_replay=False)
        except IncrementalCheckpointPaused as paused:
            return "CHECKPOINT_FAILED", paused.run_id
        except AuthError as error:
            if error.reason == "INGEST_SCOPE_ALREADY_RUNNING":
                return "RUNNING", None
            raise
        append_audit(connection, actor_kind="SYSTEM", space_id=scope.space_id, resource_id=identity,
                     action="INGEST_SCHEDULE_ENQUEUE", result="SUCCESS", trace_id=trace,
                     details={"scopeId": str(scope.id), "windowFrom": start.isoformat(), "windowTo": end.isoformat()})
        return "QUEUED", identity


def load_manifest(path: Path) -> list[Schedule]:
    try:
        with path.open("rb") as stream:
            raw = stream.read(262145)
        if len(raw) > 262144:
            raise ScheduleError("INGEST_SCHEDULE_MANIFEST_TOO_LARGE")
        settings = ScheduleManifest.model_validate_json(raw).root
    except (OSError, ValidationError):
        raise ScheduleError("INGEST_SCHEDULE_MANIFEST_INVALID") from None
    if len({entry.scope_id for entry in settings}) != len(settings):
        raise ScheduleError("INGEST_SCHEDULE_DUPLICATE_SCOPE")
    return settings


def enqueue_manifest(connection, settings: list[Schedule], *, monitor: bool = False) -> int:
    errors = 0
    for entry in settings:
        trace = uuid4().hex
        try:
            state, run = enqueue_scheduled(connection, entry, trace)
        except (ScheduleError, AuthError, psycopg.Error) as error:
            code = error.reason if isinstance(error, AuthError) else str(error) if isinstance(error, ScheduleError) else error.sqlstate
            if monitor and code == "SOURCE_SCOPE_AUTHORIZATION_INACTIVE":
                LOGGER.info("ingest_schedule_inactive scope_id=%s trace_id=%s code=%s", entry.scope_id, trace, code)
            else:
                LOGGER.error("ingest_schedule_failed scope_id=%s trace_id=%s code=%s", entry.scope_id, trace, code)
                errors += 1
        else:
            LOGGER.info("ingest_schedule state=%s scope_id=%s run_id=%s trace_id=%s", state, entry.scope_id, run, trace)
    return errors


def main():
    parser = argparse.ArgumentParser(description="Enqueue incremental runs for an explicit pilot scope manifest.")
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        manifest = load_manifest(args.manifest)
    except ScheduleError as error:
        LOGGER.error("ingest_schedule_manifest_failed code=%s", error)
        raise SystemExit(1) from None
    with connect_database(require_database_url(), autocommit=True, connect_timeout=5) as connection:
        verify_schema(connection, load_migrations())
        errors = enqueue_manifest(connection, manifest)
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
