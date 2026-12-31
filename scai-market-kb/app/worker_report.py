"""只读的后台任务归属与积压汇总。

面向获准运维，不开放网页查询；输出不包含 outbox payload。
"""

from __future__ import annotations

import argparse
import json
import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from uuid import uuid4

from psycopg import Connection
from psycopg.pq import TransactionStatus

from app.config import require_database_url
from app.database import connect_database
from app.migrate import load_migrations, verify_schema

LOGGER = logging.getLogger(__name__)
REGISTRY_PATH = Path(__file__).resolve().parents[1] / "deploy" / "worker-events.json"
MAX_FAILURE_ITEMS = 100


def load_registry(path: Path | None = None) -> dict[str, dict]:
    target = path or REGISTRY_PATH
    data = json.loads(target.read_text(encoding="utf-8"))
    events = data.get("events") if isinstance(data, dict) else data
    if not isinstance(events, list):
        raise ValueError("worker registry must contain an events list")
    registry = {}
    for entry in events:
        if not isinstance(entry, dict) or not isinstance(entry.get("eventType"), str) or not entry["eventType"].strip():
            raise ValueError("worker registry entry requires eventType")
        event_type = entry["eventType"].strip()
        if event_type in registry:
            raise ValueError(f"Duplicate worker registry eventType {event_type!r}")
        handler = entry.get("handler")
        if handler is not None and (not isinstance(handler, str) or ":" not in handler):
            raise ValueError(f"Invalid handler for {event_type!r}")
        owner = entry.get("owner") or "UNASSIGNED"
        registry[event_type] = {
            **entry, "eventType": event_type, "owner": owner, "handler": handler,
            "assigned": bool(handler) and owner != "UNASSIGNED",
        }
    return registry


def normalize_registry(registry: Mapping[str, dict] | dict | list) -> dict[str, dict]:
    if isinstance(registry, Mapping) and "events" in registry and isinstance(registry["events"], list):
        registry = registry["events"]
    if isinstance(registry, list):
        entries = {}
        for entry in registry:
            event_type = entry.get("eventType")
            if isinstance(event_type, str) and event_type.strip():
                entries[event_type.strip()] = entry
    elif isinstance(registry, Mapping):
        entries = {str(key): (value if isinstance(value, dict) else {}) for key, value in registry.items()}
    else:
        raise ValueError("registry must be a mapping or list")
    normalized = {}
    for event_type, entry in entries.items():
        handler = entry.get("handler")
        owner = entry.get("owner") or "UNASSIGNED"
        normalized[event_type] = {
            **entry, "eventType": event_type, "owner": owner, "handler": handler,
            "assigned": bool(handler) and owner != "UNASSIGNED",
        }
    return normalized


def _read_only(connection: Connection, query: Callable[[], object]):
    if connection.info.transaction_status == TransactionStatus.IDLE:
        with connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            return query()
    return query()


def collect_worker_report(connection: Connection, registry: Mapping[str, dict] | dict | list) -> list[dict]:
    entries = normalize_registry(registry)

    def query() -> list[dict]:
        now, = connection.execute("SELECT clock_timestamp()").fetchone()
        rows = connection.execute(
            """
            SELECT event_type,
                   count(*) FILTER (WHERE state = 'QUEUED' AND next_run_at <= clock_timestamp()) AS due,
                   count(*) FILTER (WHERE state = 'QUEUED' AND next_run_at > clock_timestamp()) AS scheduled,
                   count(*) FILTER (WHERE state = 'RUNNING'
                                         AND (lease_until IS NULL OR lease_until <= clock_timestamp())) AS expired_lease,
                   count(*) FILTER (WHERE state = 'FAILED') AS failed,
                   min(next_run_at) FILTER (WHERE state = 'QUEUED' AND next_run_at <= clock_timestamp()) AS oldest_due
            FROM outbox_event
            GROUP BY event_type
            ORDER BY event_type
            """,
        ).fetchall()
        stats = {row[0]: row[1:] for row in rows}
        report = []
        for event_type in sorted(set(entries) | set(stats)):
            due, scheduled, expired_lease, failed, oldest_due = stats.get(event_type, (0, 0, 0, 0, None))
            entry = entries.get(event_type)
            oldest_delay = None
            if oldest_due is not None:
                oldest_delay = max(0, int((now - oldest_due).total_seconds()))
            owner = entry["owner"] if entry else "UNREGISTERED"
            handler = entry["handler"] if entry else None
            report.append({
                "eventType": event_type,
                "registered": entry is not None,
                "assigned": bool(entry and entry["assigned"]),
                "owner": owner,
                "handler": handler,
                "purpose": entry.get("purpose") if entry else None,
                "failureDisposition": entry.get("failureDisposition") if entry else None,
                "due": int(due),
                "scheduled": int(scheduled),
                "expiredLease": int(expired_lease),
                "failed": int(failed),
                "oldestDue": oldest_due.isoformat() if oldest_due is not None else None,
                "oldestDelaySeconds": oldest_delay,
                "hasPending": bool(due or scheduled or expired_lease or failed),
            })
        return report

    return _read_only(connection, query)


def collect_upload_failures(connection: Connection) -> dict:
    def query() -> dict:
        executed = connection.execute(
            """
            SELECT e.id, e.trace_id, e.state, e.error_code, u.id, u.state, u.error_code
            FROM outbox_event e JOIN upload_session u ON u.id = e.aggregate_id
            WHERE e.event_type = 'UPLOAD_VERIFY' AND e.state = 'COMPLETED' AND u.state = 'FAILED'
            ORDER BY e.created_at DESC, e.id DESC LIMIT %s
            """, (MAX_FAILURE_ITEMS + 1,),
        ).fetchall()
        event_failed = connection.execute(
            """
            SELECT e.id, e.trace_id, e.state, e.error_code, u.id, u.state, u.error_code
            FROM outbox_event e JOIN upload_session u ON u.id = e.aggregate_id
            WHERE e.event_type = 'UPLOAD_VERIFY' AND e.state = 'FAILED' AND u.state = 'VERIFYING'
            ORDER BY e.created_at DESC, e.id DESC LIMIT %s
            """, (MAX_FAILURE_ITEMS + 1,),
        ).fetchall()

        def item(row, effective_state: str, effective_error: str | None) -> dict:
            event_id, trace_id, event_state, event_error, upload_id, upload_state, upload_error = row
            return {
                "eventId": str(event_id), "traceId": trace_id, "uploadId": str(upload_id),
                "eventState": event_state, "uploadState": upload_state,
                "status": effective_state, "errorCode": effective_error,
            }

        executed_items = [
            item(row, "FAILED", row[6] or "UPLOAD_FAILED")
            for row in executed[:MAX_FAILURE_ITEMS]
        ]
        failed_items = [
            item(row, "FAILED", row[3])
            for row in event_failed[:MAX_FAILURE_ITEMS]
        ]
        return {
            "executedButUploadFailed": {"count": len(executed), "items": executed_items},
            "eventFailedUploadVerifying": {"count": len(event_failed), "items": failed_items},
        }

    return _read_only(connection, query)


def build_report(connection: Connection, registry: Mapping[str, dict] | dict | list) -> dict:
    events = collect_worker_report(connection, registry)
    failures = collect_upload_failures(connection)
    return {
        "events": events,
        "unassignedEvents": [row["eventType"] for row in events if not row["assigned"]],
        "businessFailures": {"uploadVerification": failures},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only summary of outbox backlog by event type.")
    parser.add_argument("--registry", type=Path, default=REGISTRY_PATH)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    trace = uuid4().hex
    try:
        registry = load_registry(args.registry)
        with connect_database(require_database_url(), autocommit=True, connect_timeout=5) as connection:
            verify_schema(connection, load_migrations())
            now, = connection.execute("SELECT clock_timestamp()").fetchone()
            payload = {
                "generatedAt": now.isoformat(),
                "traceId": trace,
                **build_report(connection, registry),
            }
    except Exception as error:  # noqa: BLE001 - CLI reports a stable error summary without credentials.
        LOGGER.error("worker_report_failed trace_id=%s error_type=%s", trace, type(error).__name__)
        raise SystemExit(1) from None
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
