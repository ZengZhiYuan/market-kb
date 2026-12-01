import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from psycopg import Connection
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from app.audit import append_audit, require_transaction

ERROR_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")


class OutboxConflict(RuntimeError):
    """A key was already used for a different event."""


class LeaseLost(RuntimeError):
    """A worker no longer owns the current unexpired lease."""


class TaskError(RuntimeError):
    def __init__(self, code: str) -> None:
        if ERROR_CODE.fullmatch(code) is None:
            raise ValueError("A task error requires a stable upper-case code")
        super().__init__(code)
        self.code = code


class RetryableTaskError(TaskError):
    pass


class PermanentTaskError(TaskError):
    pass


@dataclass(frozen=True)
class OutboxTask:
    id: UUID
    event_type: str
    aggregate_id: UUID
    dedupe_key: str
    payload: Any
    trace_id: str
    state: str
    attempt_count: int
    lease_revision: int
    lease_until: datetime | None
    error_code: str | None


def enqueue(
    connection: Connection,
    *,
    event_type: str,
    aggregate_id: UUID,
    dedupe_key: str,
    payload: object,
    trace_id: str,
    available_at: datetime | None = None,
) -> UUID:
    require_transaction(connection, "enqueue")
    if not trace_id.strip():
        raise ValueError("trace_id is required")
    if available_at is not None and available_at.utcoffset() is None:
        raise ValueError("available_at must include a timezone")

    row = connection.execute(
        """
        INSERT INTO public.outbox_event
            (event_type, aggregate_id, dedupe_key, payload, trace_id, next_run_at)
        VALUES (%s, %s, %s, %s, %s, COALESCE(%s::timestamptz, clock_timestamp()))
        ON CONFLICT (dedupe_key) DO NOTHING
        RETURNING id
        """,
        (event_type, aggregate_id, dedupe_key, Jsonb(payload), trace_id, available_at),
    ).fetchone()
    if row is None:
        row = connection.execute(
            """
            SELECT id FROM public.outbox_event
            WHERE dedupe_key = %s AND event_type = %s AND aggregate_id = %s AND payload = %s
            """,
            (dedupe_key, event_type, aggregate_id, Jsonb(payload)),
        ).fetchone()
        if row is None:
            raise OutboxConflict("Outbox dedupe key already belongs to a different event")
    return row[0]


def audit_task(
    connection: Connection,
    task: OutboxTask,
    *,
    action: str,
    result: str,
    reason_code: str | None = None,
    next_run_at: datetime | None = None,
    attempt_error_code: str | None = None,
) -> None:
    details: dict[str, str | int] = {
        "outboxEventId": str(task.id),
        "eventType": task.event_type,
        "attemptCount": task.attempt_count,
        "leaseRevision": task.lease_revision,
    }
    if next_run_at is not None:
        details["nextRunAt"] = next_run_at.isoformat()
    if attempt_error_code is not None:
        details["attemptErrorCode"] = attempt_error_code
    append_audit(
        connection,
        actor_kind="SYSTEM",
        resource_id=task.aggregate_id,
        action=action,
        result=result,
        reason_code=reason_code,
        trace_id=task.trace_id,
        details=details,
    )


def claim_next(
    connection: Connection,
    event_types: Sequence[str],
    *,
    lease_seconds: int,
    max_attempts: int,
) -> OutboxTask | None:
    if not connection.autocommit or connection.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("claim_next requires an idle autocommit connection")
    if not event_types or min(lease_seconds, max_attempts) < 1:
        raise ValueError("Event types, a positive lease and a positive attempt limit are required")

    with connection.transaction():
        candidate = connection.execute(
            """
            SELECT id, state, attempt_count, lease_until
            FROM public.outbox_event
            WHERE event_type = ANY(%s::text[])
              AND (
                  (state = 'QUEUED' AND next_run_at <= statement_timestamp()) OR
                  (state = 'RUNNING' AND (lease_until IS NULL OR lease_until <= statement_timestamp()))
              )
            ORDER BY CASE WHEN state = 'RUNNING' THEN lease_until ELSE next_run_at END NULLS FIRST,
                     created_at, id
            LIMIT 1
            FOR UPDATE SKIP LOCKED
            """,
            (list(event_types),),
        ).fetchone()
        if candidate is None:
            return None

        task_id, previous_state, previous_attempts, previous_lease = candidate
        reason_code = None
        action = "OUTBOX_CLAIM"
        if previous_state == "RUNNING":
            reason_code = "LEASE_MISSING" if previous_lease is None else "LEASE_EXPIRED"
            action = "OUTBOX_TAKEOVER"

        remaining_attempt = previous_attempts < max_attempts
        state = "RUNNING" if remaining_attempt else "FAILED"
        error_code = None if remaining_attempt else (reason_code or "ATTEMPTS_EXHAUSTED")
        if not remaining_attempt:
            action = "OUTBOX_FAIL"
            reason_code = error_code

        row = connection.execute(
            """
            UPDATE public.outbox_event
            SET state = %s,
                attempt_count = attempt_count + %s,
                lease_revision = lease_revision + 1,
                lease_until = clock_timestamp() + make_interval(secs => %s),
                trace_id = COALESCE(trace_id, id::text),
                error_code = CASE WHEN %s = 'FAILED' THEN %s ELSE error_code END
            WHERE id = %s
            RETURNING id, event_type, aggregate_id, dedupe_key, payload, trace_id,
                      state, attempt_count, lease_revision, lease_until, error_code
            """,
            (state, int(remaining_attempt), lease_seconds if remaining_attempt else None, state, error_code, task_id),
        ).fetchone()
        task = OutboxTask(*row)
        audit_task(connection, task, action=action, result=state, reason_code=reason_code)
        return task


def finish_task(
    connection: Connection,
    task: OutboxTask,
    *,
    error_code: str | None = None,
    retry_after_seconds: int | None = None,
) -> None:
    require_transaction(connection, "finish_task")
    if error_code is not None and ERROR_CODE.fullmatch(error_code) is None:
        raise ValueError("error_code must be a stable upper-case code")
    if retry_after_seconds is not None and (error_code is None or retry_after_seconds < 1):
        raise ValueError("A retry requires a failure code and a positive delay")

    if retry_after_seconds is not None:
        state, action = "QUEUED", "OUTBOX_RETRY"
    elif error_code is not None:
        state, action = "FAILED", "OUTBOX_FAIL"
    else:
        state, action = "COMPLETED", "OUTBOX_COMPLETE"

    # An UPDATE's predicate can be evaluated before it waits for a row lock.
    # Check the deadline in a separate statement while holding that lock.
    connection.execute(
        "SELECT id FROM public.outbox_event WHERE id = %s AND lease_revision = %s FOR UPDATE",
        (task.id, task.lease_revision),
    )
    row = connection.execute(
        """
        UPDATE public.outbox_event
        SET state = %s,
            error_code = %s,
            lease_until = NULL,
            next_run_at = CASE WHEN %s = 'QUEUED'
                THEN clock_timestamp() + make_interval(secs => %s)
                ELSE next_run_at END
        WHERE id = %s AND state = 'RUNNING'
          AND lease_revision = %s AND lease_until > clock_timestamp()
        RETURNING next_run_at
        """,
        (state, error_code, state, retry_after_seconds, task.id, task.lease_revision),
    ).fetchone()
    if row is None:
        raise LeaseLost(f"Outbox event {task.id} lease revision {task.lease_revision} is no longer valid")
    audit_task(
        connection,
        task,
        action=action,
        result=state,
        reason_code=error_code,
        next_run_at=row[0] if retry_after_seconds is not None else None,
    )
