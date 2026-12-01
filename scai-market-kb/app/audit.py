from uuid import UUID

from psycopg import Connection
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb


def require_transaction(connection: Connection, operation: str) -> None:
    if connection.info.transaction_status != TransactionStatus.INTRANS:
        raise RuntimeError(f"{operation} requires an open transaction")


def append_audit(
    connection: Connection,
    *,
    actor_kind: str,
    action: str,
    result: str,
    trace_id: str,
    actor_user_id: UUID | None = None,
    space_id: UUID | None = None,
    resource_id: UUID | None = None,
    version_id: UUID | None = None,
    reason_code: str | None = None,
    details: dict[str, object] | None = None,
) -> None:
    """Write audit metadata in the caller's transaction."""
    require_transaction(connection, "append_audit")
    connection.execute(
        """
        INSERT INTO public.audit_event
            (actor_kind, actor_user_id, space_id, resource_id, version_id, action,
             result, reason_code, trace_id, details)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            actor_kind, actor_user_id, space_id, resource_id, version_id, action,
            result, reason_code, trace_id, Jsonb(details) if details is not None else None,
        ),
    )
