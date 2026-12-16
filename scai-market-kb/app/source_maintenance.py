import argparse
import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from time import sleep
from uuid import UUID, uuid4

from psycopg import Connection

from app.database import connect_database
from app.audit import append_audit
from app.config import require_database_url
from app.ingest import FAILED_INCREMENTAL_CHECKPOINTS
from app.ingest_ops import reconcile_active_runs
from app.migrate import load_migrations, verify_schema
from app.source_schedule import Schedule, ScheduleError, enqueue_manifest, load_manifest


LOGGER = logging.getLogger(__name__)
ALERTS_QUERY = f"""
    WITH monitored AS (
        SELECT s.id, s.authorization_expires_at
        FROM source_scope s JOIN source_connection c ON c.id=s.connection_id
        JOIN kb_space p ON p.id=s.space_id
        WHERE s.id=ANY(%s::uuid[]) AND s.state='ACTIVE' AND c.state='ACTIVE' AND p.active
    ), active AS (
        SELECT id FROM monitored WHERE authorization_expires_at IS NULL OR authorization_expires_at>statement_timestamp()
    ), failed_incremental AS (
        {FAILED_INCREMENTAL_CHECKPOINTS}
    ), tracked AS (
        SELECT r.* FROM ingest_run r JOIN monitored s ON r.scope_id=s.id
        WHERE r.state IN ('QUEUED','RUNNING','FAILED','NEEDS_ATTENTION')
    )
    SELECT id,id,'SOURCE_AUTHORIZATION_EXPIRED',NULL::text FROM monitored
    WHERE authorization_expires_at<=statement_timestamp()
    UNION ALL
    SELECT r.scope_id,r.id,'INGEST_RUN_BACKLOG',r.trace_id FROM tracked r JOIN active s ON s.id=r.scope_id
    LEFT JOIN LATERAL (
        SELECT min(due) AS oldest_due FROM (
            SELECT greatest(e.created_at,e.next_run_at) AS due FROM outbox_event e
            WHERE e.event_type='INGEST_DISCOVER' AND e.aggregate_id=r.id AND e.state IN ('QUEUED','RUNNING')
            UNION ALL
            SELECT greatest(e.created_at,e.next_run_at) FROM ingest_item a JOIN outbox_event e ON e.aggregate_id=a.id
            WHERE a.run_id=r.id AND e.event_type='INGEST_ARCHIVE' AND e.state IN ('QUEUED','RUNNING')
        ) work
    ) q ON true
    WHERE r.state IN ('QUEUED','RUNNING')
      AND coalesce(q.oldest_due,r.started_at)<=statement_timestamp()-make_interval(secs=>%s)
    UNION ALL
    SELECT f.scope_id,f.id,f.error_code,f.trace_id FROM failed_incremental f JOIN monitored s ON s.id=f.scope_id
    UNION ALL
    SELECT scope_id,id,error_code,trace_id FROM tracked WHERE kind<>'INCREMENTAL' AND state='FAILED' AND error_code IS NOT NULL
    UNION ALL
    SELECT r.scope_id,a.id,coalesce(a.error_code,'INGEST_ARTIFACT_FAILED'),coalesce(u.trace_id,e.trace_id,r.trace_id)
    FROM tracked r JOIN ingest_item a ON a.run_id=r.id
    LEFT JOIN LATERAL (
        SELECT trace_id FROM outbox_event WHERE event_type='INGEST_ARCHIVE' AND aggregate_id=a.id
        ORDER BY created_at DESC,id DESC LIMIT 1
    ) e ON a.acquisition_mode='API'
    LEFT JOIN LATERAL (
        SELECT v.trace_id FROM upload_session x JOIN audit_event v ON v.resource_id=x.id
        WHERE x.import_item_id=a.id AND v.action='UPLOAD_VERIFY' AND v.result='FAILED' AND v.reason_code=a.error_code
        ORDER BY v.created_at DESC,v.id DESC LIMIT 1
    ) u ON a.acquisition_mode='AUTHORIZED_EXPORT' AND a.phase='UPLOAD_VERIFY'
    WHERE a.state IN ('FAILED','BLOCKED')
       OR (r.kind='IMPORT' AND a.phase='UPLOAD_VERIFY' AND a.state='PENDING' AND a.error_code IS NOT NULL)
"""


@dataclass(frozen=True)
class Alert:
    id: UUID
    scope_id: UUID
    subject_id: UUID
    code: str
    trace_id: str


def update_alerts(connection: Connection, scopes: list[UUID], backlog_seconds: int) -> list[Alert]:
    with connection.transaction():
        # Serialize ledger snapshots across maintenance replicas, including condition recovery.
        connection.execute("SELECT pg_advisory_xact_lock(7011,19)")
        observed = connection.execute(ALERTS_QUERY, (scopes, scopes, backlog_seconds)).fetchall()
        seen = []
        pending = []
        for scope, subject, code, trace in observed:
            row = connection.execute(
                """INSERT INTO ingest_alert(scope_id,subject_id,code,trace_id)
                   VALUES (%s,%s,%s,coalesce(%s,replace(gen_random_uuid()::text,'-','')))
                   ON CONFLICT (scope_id,subject_id,code) WHERE resolved_at IS NULL DO UPDATE
                   SET last_seen_at=clock_timestamp(),trace_id=coalesce(%s,ingest_alert.trace_id)
                   RETURNING id,scope_id,subject_id,code,trace_id,acknowledged_at""",
                (scope, subject, code, trace, trace),
            ).fetchone()
            seen.append(row[0])
            if row[-1] is None:
                pending.append(Alert(*row[:-1]))
        connection.execute(
            """UPDATE ingest_alert SET resolved_at=clock_timestamp()
               WHERE resolved_at IS NULL AND scope_id=ANY(%s::uuid[]) AND NOT (id=ANY(%s::uuid[]))""",
            (scopes, seen),
        )
        connection.execute(
            """INSERT INTO ingest_scope_check (scope_id, checked_at)
               SELECT scope_id, clock_timestamp() FROM unnest(%s::uuid[]) AS scope_id
               ON CONFLICT (scope_id) DO UPDATE SET checked_at = EXCLUDED.checked_at""",
            (scopes,),
        )
    return pending


def validate_ack_reference(reference: str) -> None:
    if (not isinstance(reference, str) or not reference or reference != reference.strip()
            or len(reference) > 160 or not reference.isprintable()):
        raise ValueError("INGEST_ALERT_ACK_REFERENCE_INVALID")


def acknowledge_locked(
    connection: Connection, alert_id: UUID, reference: str, trace: str, *,
    actor_kind: str = "SYSTEM", actor_user_id: UUID | None = None,
) -> tuple[bool, dict]:
    """在调用方事务内确认告警；已确认时返回 changed=False 且不新增成功审计。"""
    validate_ack_reference(reference)
    row = connection.execute(
        """SELECT a.resolved_at,a.acknowledged_at,a.trace_id,s.space_id
           FROM ingest_alert a JOIN source_scope s ON s.id=a.scope_id
           WHERE a.id=%s FOR UPDATE OF a""", (alert_id,),
    ).fetchone()
    if row is None:
        raise ValueError("INGEST_ALERT_NOT_FOUND")
    resolved, acknowledged, source_trace, space = row
    if acknowledged is not None:
        return False, {"alertId": str(alert_id), "changed": False,
                       "acknowledgedAt": acknowledged.isoformat()}
    if resolved is not None:
        raise ValueError("INGEST_ALERT_ALREADY_RESOLVED")
    acknowledged_at, = connection.execute(
        "UPDATE ingest_alert SET acknowledged_at=clock_timestamp() WHERE id=%s RETURNING acknowledged_at",
        (alert_id,),
    ).fetchone()
    response = {"alertId": str(alert_id), "changed": True, "acknowledgedAt": acknowledged_at.isoformat()}
    append_audit(connection, actor_kind=actor_kind, actor_user_id=actor_user_id, space_id=space,
                 resource_id=alert_id, action="INGEST_ALERT_ACKNOWLEDGE", result="SUCCESS",
                 trace_id=trace, details={"reference": reference, "sourceTraceId": source_trace, "response": response})
    return True, response


def acknowledge(
    connection: Connection, alert_id: UUID, reference: str, trace: str, *,
    actor_kind: str = "SYSTEM", actor_user_id: UUID | None = None,
) -> bool:
    validate_ack_reference(reference)
    with connection.transaction():
        changed, _ = acknowledge_locked(
            connection, alert_id, reference, trace, actor_kind=actor_kind, actor_user_id=actor_user_id,
        )
    return changed


def sweep(connection: Connection, settings: list[Schedule], *, backlog_seconds: int) -> list[Alert]:
    scopes = [entry.scope_id for entry in settings]
    updated = reconcile_active_runs(connection, scopes)
    errors = enqueue_manifest(connection, settings, monitor=True)
    pending = update_alerts(connection, scopes, backlog_seconds)
    for alert in pending:
        LOGGER.warning(json.dumps({"event": "ingest_alert", **asdict(alert)}, default=str, separators=(",", ":")))
    LOGGER.info("ingest_maintenance_cycle reconciled=%d pending_ack=%d schedule_errors=%d", updated, len(pending), errors)
    if errors:
        raise ScheduleError("INGEST_MAINTENANCE_SCHEDULE_FAILED")
    return pending


def main() -> None:
    parser = argparse.ArgumentParser(description="Run scheduled source ingestion and record operational alerts.")
    actions = parser.add_subparsers(dest="action", required=True)
    watch = actions.add_parser("watch")
    watch.add_argument("manifest", type=Path)
    watch.add_argument("--interval-seconds", type=int, default=60)
    watch.add_argument("--backlog-seconds", type=int, default=1800)
    watch.add_argument("--once", action="store_true")
    ack = actions.add_parser("ack")
    ack.add_argument("alert", type=UUID)
    ack.add_argument("--reference", required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        if args.action == "watch":
            if not 10 <= args.interval_seconds <= 3600 or not args.interval_seconds <= args.backlog_seconds <= 604800:
                raise ValueError("INGEST_MAINTENANCE_INTERVAL_INVALID")
            settings = load_manifest(args.manifest)
        with connect_database(require_database_url(), autocommit=True, connect_timeout=5) as connection:
            verify_schema(connection, load_migrations())
            if args.action == "ack":
                trace = uuid4().hex
                changed = acknowledge(connection, args.alert, args.reference, trace)
                LOGGER.info("ingest_alert_ack alert_id=%s changed=%s trace_id=%s", args.alert, changed, trace)
                return
            while True:
                sweep(connection, settings, backlog_seconds=args.backlog_seconds)
                if args.once:
                    return
                sleep(args.interval_seconds)
    except (ScheduleError, ValueError) as error:
        LOGGER.error("ingest_maintenance_failed action=%s code=%s", args.action, error)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
