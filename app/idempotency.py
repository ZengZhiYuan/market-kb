from uuid import UUID

from fastapi import Request
from psycopg import Connection

from app.web_auth import AuthError, digest_token

RequestSlot = tuple[UUID, str, str]


def request_key_digest(request: Request) -> str | None:
    keys = request.headers.getlist("Idempotency-Key")
    if len(keys) != 1 or not 1 <= len(keys[0]) <= 128 or any(not 33 <= ord(char) <= 126 for char in keys[0]):
        return None
    return digest_token(keys[0])


def reserve_request(
    connection: Connection, slot: RequestSlot, request_digest: str, trace_id: str, reason_prefix: str,
    *, status_code: int = 200,
) -> str | None:
    claimed = connection.execute(
        """
        INSERT INTO public.api_idempotency (user_id, operation, request_key, request_digest, expires_at)
        VALUES (%s, %s, %s, %s, clock_timestamp() + interval '24 hours')
        ON CONFLICT (user_id, operation, request_key) DO UPDATE SET request_digest = EXCLUDED.request_digest,
            result_ref = NULL, status_code = NULL, expires_at = clock_timestamp() + interval '24 hours'
        WHERE api_idempotency.expires_at <= clock_timestamp()
        RETURNING request_key
        """,
        (*slot, request_digest),
    ).fetchone()
    if claimed is not None:
        return None

    previous_digest, result_ref, status = connection.execute(
        """
        SELECT request_digest, result_ref, status_code FROM public.api_idempotency
        WHERE user_id = %s AND operation = %s AND request_key = %s
        """,
        slot,
    ).fetchone()
    if previous_digest != request_digest:
        raise AuthError(409, "IDEMPOTENCY_CONFLICT", f"{reason_prefix}_IDEMPOTENCY_CONFLICT", trace_id)
    if result_ref is None or status != status_code:
        raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", f"{reason_prefix}_IDEMPOTENCY_INVALID", trace_id)
    return result_ref


def complete_request(connection: Connection, slot: RequestSlot, trace_id: str, *, status_code: int = 200) -> None:
    connection.execute(
        """
        UPDATE public.api_idempotency SET result_ref = %s, status_code = %s
        WHERE user_id = %s AND operation = %s AND request_key = %s
        """,
        (trace_id, status_code, *slot),
    )
