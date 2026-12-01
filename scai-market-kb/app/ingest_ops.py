import argparse
import logging
from uuid import UUID

import psycopg
from psycopg import Connection
from pydantic import Field, model_validator

from app.config import require_database_url
from app.ingest import ARCHIVE, Run, reconcile_scope, scope_is_current
from app.outbox import enqueue
from app.source_contract import CaptureScope
from app.source_scopes import ConfigModel
from app.web_auth import AuthError


LOGGER = logging.getLogger(__name__)


class RetryRequest(ConfigModel):
    ids: list[UUID] = Field(alias="itemIds", min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_items(self):
        if len(set(self.ids)) != len(self.ids):
            raise ValueError("Retry IDs must be distinct")
        return self


def retry_artifacts(connection: Connection, run: Run, scope: CaptureScope, spec: RetryRequest, trace: str) -> dict:
    if not scope_is_current(scope, run):
        raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "INGEST_SCOPE_CHANGED", trace)
    reconcile_scope(connection, scope.id)
    if run.kind == "IMPORT" or run.discovery_finished_at is None:
        raise AuthError(409, "ITEM_STATE_CONFLICT", "INGEST_RUN_RETRY_UNAVAILABLE", trace)
    if connection.execute(
        "SELECT 1 FROM public.ingest_run WHERE scope_id=%s AND id<>%s AND state IN ('QUEUED','RUNNING') LIMIT 1", (scope.id, run.id),
    ).fetchone():
        raise AuthError(409, "ITEM_STATE_CONFLICT", "INGEST_SCOPE_ALREADY_RUNNING", trace)
    rows = connection.execute(
        """SELECT a.id FROM public.ingest_item a JOIN public.source_object o ON a.source_object_id=o.id
           WHERE a.run_id=%s AND a.id=ANY(%s::uuid[]) AND a.acquisition_mode='API' AND o.source_state='ACTIVE'
             AND a.state IN ('FAILED','WAITING_SOURCE','NOT_GENERATED','BLOCKED') FOR NO KEY UPDATE OF a""",
        (run.id, spec.ids),
    ).fetchall()
    if len(rows) != len(spec.ids):
        raise AuthError(409, "ITEM_STATE_CONFLICT", "INGEST_ARTIFACT_RETRY_UNAVAILABLE", trace)
    connection.execute("UPDATE public.ingest_run SET state='RUNNING',finished_at=NULL,error_code=NULL WHERE id=%s", (run.id,))
    connection.execute("""UPDATE public.ingest_item SET state='PENDING',phase='RETRY',error_code=NULL,updated_at=clock_timestamp(),
                          next_retry_at=clock_timestamp() WHERE id=ANY(%s::uuid[])""", (spec.ids,))
    for identity in spec.ids:
        enqueue(connection, event_type=ARCHIVE, aggregate_id=identity, dedupe_key=f"ingest-retry:{identity}:{trace}", trace_id=trace,
                payload={"runId": str(run.id), "previousTraceId": run.trace})
    return {"runId": str(run.id), "state": "RUNNING", "queued": len(rows)}


def reconcile_active_runs(connection: Connection, scope_ids: list[UUID] | None = None) -> int:
    scopes = [scope for (scope,) in connection.execute(
        """SELECT DISTINCT scope_id FROM public.ingest_run WHERE state IN ('RUNNING','QUEUED')
           AND (%s::uuid[] IS NULL OR scope_id=ANY(%s::uuid[])) ORDER BY scope_id""", (scope_ids, scope_ids),
    ).fetchall()]
    updated = 0
    for scope in scopes:
        with connection.transaction():
            locked = connection.execute("SELECT id FROM public.source_scope WHERE id=%s FOR NO KEY UPDATE SKIP LOCKED", (scope,)).fetchone()
            if locked is not None:
                updated += reconcile_scope(connection, scope)
    return updated


def reconcile_pending(connection: Connection) -> tuple[int, int]:
    updated = reconcile_active_runs(connection)
    alerts = connection.execute(
        """SELECT r.id,r.trace_id,r.error_code,coalesce(a.error_code,'INGEST_ARTIFACTS_NEED_ATTENTION'),count(a.id)
           FROM public.ingest_run r LEFT JOIN public.ingest_item a ON a.run_id=r.id AND a.state<>'STORED'
           WHERE r.state IN ('FAILED','NEEDS_ATTENTION') GROUP BY r.id,r.trace_id,r.error_code,a.error_code ORDER BY r.id LIMIT 100""",
    ).fetchall()
    for identity, trace, run_code, item_code, count in alerts:
        LOGGER.warning("ingest_attention run_id=%s trace_id=%s code=%s affected_items=%d", identity, trace, run_code or item_code, count)
    return updated, len(alerts)


def main() -> None:
    parser = argparse.ArgumentParser(description="Reconcile ingestion state against terminal outbox events and emit alerts.")
    parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    with psycopg.connect(require_database_url(), autocommit=True, connect_timeout=5) as connection:
        updated, alerts = reconcile_pending(connection)
    LOGGER.info("ingest_reconciled reconciled_records=%d alert_groups=%d", updated, alerts)


if __name__ == "__main__":
    main()
