import argparse
import hashlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb

from app.audit import append_audit
from app.config import ORG_SNAPSHOT_MAX_SECONDS, require_database_url
from app.dingtalk import DingTalkClient, DingTalkConfig, DingTalkProviderError
from app.migrate import load_migrations, verify_schema
from app.org_directory import DirectorySnapshot, DingTalkDirectory, ROOT_DEPARTMENT_ID

LOGGER = logging.getLogger("app.org_sync")
INCREMENTAL_INTERVAL_SECONDS = 5 * 60


class OrgSyncError(RuntimeError):
    def __init__(self, code: str, step: str, upstream_code: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.step = step
        self.upstream_code = upstream_code


@dataclass(frozen=True)
class SyncResult:
    mode: str
    revision: int
    changes: dict[str, int]


def validate_snapshot(snapshot: DirectorySnapshot, corp_id: str) -> DirectorySnapshot:
    if snapshot.corp_id != corp_id:
        raise OrgSyncError("ORG_CORP_MISMATCH", "validate")
    departments = {department.id: department for department in snapshot.departments}
    roles = {role.id: role for role in snapshot.roles}
    employees = {employee.id: employee for employee in snapshot.employees}
    if (
        len(departments) != len(snapshot.departments)
        or len(roles) != len(snapshot.roles)
        or len(employees) != len(snapshot.employees)
        or {department.id for department in departments.values() if department.parent_id is None}
        != {ROOT_DEPARTMENT_ID}
    ):
        raise OrgSyncError("ORG_INVALID_DIRECTORY", "validate")

    dependencies = {}
    for department in departments.values():
        if department.parent_id is not None and department.parent_id not in departments:
            raise OrgSyncError("ORG_UNKNOWN_PARENT", "validate")
        dependencies[department.id] = () if department.parent_id is None else (department.parent_id,)
    try:
        ordered_department_ids = tuple(TopologicalSorter(dependencies).static_order())
    except CycleError:
        raise OrgSyncError("ORG_DEPARTMENT_CYCLE", "validate") from None

    normalized_employees = []
    for employee in employees.values():
        if not employee.department_ids or not set(employee.department_ids) <= departments.keys():
            raise OrgSyncError("ORG_EMPLOYEE_DEPARTMENT_MISMATCH", "validate")
        if len({role.role_id for role in employee.roles}) != len(employee.roles):
            raise OrgSyncError("ORG_DUPLICATE_ROLE_ASSIGNMENT", "validate")
        normalized_roles = []
        for role in employee.roles:
            if role.role_id not in roles or not set(role.department_ids) <= departments.keys():
                raise OrgSyncError("ORG_EMPLOYEE_ROLE_MISMATCH", "validate")
            normalized_roles.append(replace(role, department_ids=tuple(sorted(set(role.department_ids)))))
        normalized_employees.append(replace(
            employee,
            department_ids=tuple(sorted(set(employee.department_ids))),
            roles=tuple(sorted(normalized_roles, key=lambda role: role.role_id)),
        ))
    return DirectorySnapshot(
        corp_id,
        tuple(departments[key] for key in ordered_department_ids),
        tuple(roles[key] for key in sorted(roles)),
        tuple(sorted(normalized_employees, key=lambda employee: employee.id)),
    )


def snapshot_digest(snapshot: DirectorySnapshot) -> str:
    canonical = replace(snapshot, departments=tuple(sorted(snapshot.departments, key=lambda department: department.id)))
    payload = json.dumps(asdict(canonical), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def reconcile_units(connection, snapshot: DirectorySnapshot) -> tuple[dict[tuple[str, str], UUID], int]:
    rows = connection.execute(
        "SELECT kind, ding_unit_id, id, name, parent_id, active FROM public.org_unit WHERE corp_id = %s",
        (snapshot.corp_id,),
    )
    existing = {(kind, key): (uid, name, parent_id, active) for kind, key, uid, name, parent_id, active in rows}
    unit_ids = {}
    updates = []
    source_units = [
        ("DEPARTMENT", department.id, department.name, department.parent_id) for department in snapshot.departments
    ]
    source_units.extend(("ROLE", role.id, role.name, None) for role in snapshot.roles)
    for kind, key, name, parent in source_units:
        lookup = (kind, key)
        previous = existing.get(lookup)
        unit_id = previous[0] if previous is not None else uuid4()
        parent_id = unit_ids[("DEPARTMENT", parent)] if parent is not None else None
        unit_ids[lookup] = unit_id
        if previous != (unit_id, name, parent_id, True):
            updates.append((unit_id, snapshot.corp_id, kind, key, parent_id, name))

    inactive = [record[0] for key, record in existing.items() if key not in unit_ids and record[3]]
    with connection.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO public.org_unit (id, corp_id, kind, ding_unit_id, parent_id, name)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (corp_id, kind, ding_unit_id)
            DO UPDATE SET name = EXCLUDED.name, parent_id = EXCLUDED.parent_id, active = true,
                          updated_at = clock_timestamp()
            """,
            updates,
        )
    connection.execute(
        "UPDATE public.org_unit SET active = false, updated_at = clock_timestamp() WHERE id = ANY(%s::uuid[])",
        (inactive,),
    )
    return unit_ids, len(updates) + len(inactive)


def reconcile_employees(connection, snapshot: DirectorySnapshot) -> tuple[dict[str, UUID], int, int]:
    rows = connection.execute(
        "SELECT ding_user_id, id, display_name, status FROM public.org_user WHERE corp_id = %s", (snapshot.corp_id,)
    )
    existing = {key: (uid, name, status) for key, uid, name, status in rows}
    user_ids = {}
    inactive = {record[0] for record in existing.values() if record[2] == "DISABLED"}
    updates = []
    for employee in snapshot.employees:
        previous = existing.get(employee.id)
        user_id = previous[0] if previous is not None else uuid4()
        user_ids[employee.id] = user_id
        status = "ACTIVE" if employee.active else "DISABLED"
        if previous != (user_id, employee.name, status):
            updates.append((user_id, snapshot.corp_id, employee.id, employee.name, status))
        if employee.active:
            inactive.discard(user_id)
        else:
            inactive.add(user_id)

    absent = [record[0] for key, record in existing.items() if key not in user_ids and record[2] == "ACTIVE"]
    with connection.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO public.org_user (id, corp_id, ding_user_id, display_name, status)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (corp_id, ding_user_id)
            DO UPDATE SET display_name = EXCLUDED.display_name, status = EXCLUDED.status,
                          updated_at = clock_timestamp()
            """,
            updates,
        )
    connection.execute(
        "UPDATE public.org_user SET status = 'DISABLED', updated_at = clock_timestamp() WHERE id = ANY(%s::uuid[])",
        (absent,),
    )
    revoked = connection.execute(
        """
        UPDATE public.auth_session SET revoked_at = clock_timestamp()
        WHERE user_id = ANY(%s::uuid[]) AND revoked_at IS NULL
        """,
        (list(inactive.union(absent)),),
    ).rowcount
    return user_ids, len(updates) + len(absent), revoked


def reconcile_memberships(connection, snapshot: DirectorySnapshot, units, employees) -> tuple[int, int]:
    desired = {}
    for employee in snapshot.employees:
        if not employee.active:
            continue
        user_id = employees[employee.id]
        for department_id in employee.department_ids:
            desired[(units[("DEPARTMENT", department_id)], user_id)] = ()
        for role in employee.roles:
            desired[(units[("ROLE", role.role_id)], user_id)] = role.department_ids

    rows = connection.execute(
        "SELECT unit_id, user_id, role_scope_department_ids FROM public.org_membership WHERE corp_id = %s",
        (snapshot.corp_id,),
    )
    current = {(unit_id, user_id): tuple(scope) for unit_id, user_id, scope in rows}
    removed = current.keys() - desired.keys()
    upserts = [
        (snapshot.corp_id, unit_id, user_id, list(scope))
        for (unit_id, user_id), scope in desired.items()
        if current.get((unit_id, user_id)) != scope
    ]
    with connection.cursor() as cursor:
        cursor.executemany(
            "DELETE FROM public.org_membership WHERE corp_id = %s AND unit_id = %s AND user_id = %s",
            [(snapshot.corp_id, *key) for key in removed],
        )
        cursor.executemany(
            """
            INSERT INTO public.org_membership (corp_id, unit_id, user_id, role_scope_department_ids)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (unit_id, user_id)
            DO UPDATE SET role_scope_department_ids = EXCLUDED.role_scope_department_ids,
                          updated_at = clock_timestamp()
            """,
            upserts,
        )
    return len(upserts), len(removed)


def publish_snapshot(connection, snapshot, fingerprint, previous, mode, observed_at, trace_id) -> SyncResult:
    changes = {"units": 0, "employees": 0, "membershipsUpserted": 0, "membershipsRemoved": 0, "sessionsRevoked": 0}
    with connection.transaction():
        if mode == "FULL" or previous != {"fingerprint": fingerprint}:
            units, changes["units"] = reconcile_units(connection, snapshot)
            employees, changes["employees"], changes["sessionsRevoked"] = reconcile_employees(connection, snapshot)
            changes["membershipsUpserted"], changes["membershipsRemoved"] = reconcile_memberships(
                connection, snapshot, units, employees
            )

        published = connection.execute(
            """
            UPDATE public.org_sync_state
            SET revision = revision + 1, status = 'READY', error_code = NULL, cursor = %s,
                last_success_at = %s, last_full_at = CASE WHEN %s THEN %s ELSE last_full_at END
            WHERE corp_id = %s AND %s > clock_timestamp() - make_interval(secs => %s)
            RETURNING revision
            """,
            (
                Jsonb({"fingerprint": fingerprint}), observed_at, mode == "FULL", observed_at,
                snapshot.corp_id, observed_at, ORG_SNAPSHOT_MAX_SECONDS,
            ),
        ).fetchone()
        if published is None:
            raise OrgSyncError("ORG_OBSERVATION_STALE", "publish")
        revision = published[0]
        append_audit(
            connection, actor_kind="SYSTEM", action="ORG_SYNC", result="SUCCESS", trace_id=trace_id,
            details={"corpId": snapshot.corp_id, "mode": mode, "revision": revision, **changes},
        )
    return SyncResult(mode, revision, changes)


def record_sync_failure(connection, corp_id: str, mode: str, trace_id: str, error: OrgSyncError) -> None:
    with connection.transaction():
        stale, last_success = connection.execute(
            """
            UPDATE public.org_sync_state SET status = 'ERROR', error_code = %s WHERE corp_id = %s
            RETURNING last_success_at IS NULL
                OR last_success_at <= clock_timestamp() - make_interval(secs => %s), last_success_at
            """,
            (error.code, corp_id, ORG_SNAPSHOT_MAX_SECONDS),
        ).fetchone()
        append_audit(
            connection, actor_kind="SYSTEM", action="ORG_SYNC", result="FAILED", trace_id=trace_id,
            reason_code=error.code, details={
                "corpId": corp_id, "mode": mode, "step": error.step, "upstreamCode": error.upstream_code,
            },
        )
    if stale:
        LOGGER.error("org_snapshot_stale trace_id=%s corp_id=%r last_success_at=%s", trace_id, corp_id, last_success)


def synchronize(
    database_url: str,
    corp_id: str,
    read_snapshot: Callable[[], DirectorySnapshot],
    *,
    force_full: bool = False,
) -> SyncResult | None:
    trace_id = uuid4().hex
    started = time.monotonic()
    try:
        with psycopg.connect(database_url, autocommit=True, connect_timeout=5) as connection:
            locked = connection.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (f"scai-market-kb:org-sync:{corp_id}",)
            ).fetchone()[0]
            if not locked:
                LOGGER.info("org_sync_busy trace_id=%s corp_id=%r", trace_id, corp_id)
                return None
            connection.execute(
                "INSERT INTO public.org_sync_state (corp_id) VALUES (%s) ON CONFLICT (corp_id) DO NOTHING",
                (corp_id,),
            )
            checkpoint, full_due, observed_at = connection.execute(
                """
                SELECT cursor, last_full_at IS NULL OR last_full_at <= clock_timestamp() - interval '24 hours',
                       clock_timestamp()
                FROM public.org_sync_state WHERE corp_id = %s
                """,
                (corp_id,),
            ).fetchone()
            mode = "FULL" if force_full or full_due else "INCREMENTAL"
            LOGGER.info("org_sync_started trace_id=%s corp_id=%r mode=%s", trace_id, corp_id, mode)
            try:
                snapshot = validate_snapshot(read_snapshot(), corp_id)
                result = publish_snapshot(
                    connection, snapshot, snapshot_digest(snapshot), checkpoint, mode, observed_at, trace_id
                )
            except DingTalkProviderError as source_error:
                error = OrgSyncError(f"DINGTALK_{source_error.reason}", source_error.step, source_error.status)
            except OrgSyncError as validation_error:
                error = validation_error
            except psycopg.Error as database_error:
                error = OrgSyncError("ORG_DATABASE_ERROR", "publish")
                LOGGER.error("org_sync_sql_error trace_id=%s sqlstate=%s", trace_id, database_error.sqlstate)
            else:
                LOGGER.info(
                    "org_sync_completed trace_id=%s corp_id=%r mode=%s revision=%d elapsed_ms=%d changes=%s",
                    trace_id, corp_id, mode, result.revision, int((time.monotonic() - started) * 1000), result.changes,
                )
                return result

            LOGGER.error(
                "org_sync_failed trace_id=%s corp_id=%r mode=%s code=%s step=%s upstream_code=%s elapsed_ms=%d",
                trace_id, corp_id, mode, error.code, error.step, error.upstream_code,
                int((time.monotonic() - started) * 1000),
            )
            record_sync_failure(connection, corp_id, mode, trace_id, error)
            raise error from None
    except psycopg.Error as error:
        LOGGER.error(
            "org_sync_database_unavailable trace_id=%s corp_id=%r error_type=%s sqlstate=%s",
            trace_id, corp_id, type(error).__name__, error.sqlstate,
        )
        raise OrgSyncError("ORG_DATABASE_UNAVAILABLE", "database") from None


def main() -> None:
    parser = argparse.ArgumentParser(description="Synchronize the authorized DingTalk organization directory.")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--full", action="store_true", help="Reconcile the directory once.")
    parser.add_argument("--interval-seconds", type=int, default=INCREMENTAL_INTERVAL_SECONDS)
    args = parser.parse_args()
    if args.interval_seconds < 1:
        parser.error("--interval-seconds must be positive")
    config = DingTalkConfig.from_env()
    if config is None:
        parser.error("An authorized DingTalk internal application is required")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    database_url = require_database_url()
    with psycopg.connect(database_url, connect_timeout=5) as connection:
        verify_schema(connection, load_migrations())
    directory = DingTalkDirectory(DingTalkClient(config))
    try:
        while True:
            next_poll = time.monotonic() + args.interval_seconds
            try:
                result = synchronize(database_url, config.corp_id, directory.read_snapshot, force_full=args.full)
            except OrgSyncError:
                if args.once or args.full:
                    raise SystemExit(1) from None
            else:
                if args.once or args.full:
                    raise SystemExit(0 if result is not None else 1)
            time.sleep(max(0, next_poll - time.monotonic()))
    except KeyboardInterrupt:
        LOGGER.info("org_sync_stopped")


if __name__ == "__main__":
    main()
