import argparse
import logging
import time
import traceback
from collections.abc import Callable, Mapping
from importlib import import_module
from inspect import iscoroutine, iscoroutinefunction
from pathlib import Path

import psycopg

from app.database import connect_database
from app.config import require_database_url
from app.migrate import load_migrations, verify_schema
from app.outbox import LeaseLost, OutboxTask, RetryableTaskError, TaskError, audit_task, claim_next, finish_task

LOGGER = logging.getLogger("app.worker")
type TaskHandler = Callable[[psycopg.Connection, OutboxTask], None]


class OutboxWorker:
    def __init__(
        self,
        connection: psycopg.Connection,
        handlers: Mapping[str, TaskHandler],
        *,
        lease_seconds: int = 60,
        max_attempts: int = 5,
        retry_delay_seconds: int = 5,
    ) -> None:
        if not handlers:
            raise ValueError("At least one outbox handler is required")
        if any(not callable(handler) or iscoroutinefunction(handler) for handler in handlers.values()):
            raise ValueError("Outbox handlers must be synchronous callables")
        if min(lease_seconds, max_attempts, retry_delay_seconds) < 1:
            raise ValueError("Lease, attempt limit and retry delay must be positive")
        self.connection = connection
        self.handlers = dict(handlers)
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        self.retry_delay_seconds = retry_delay_seconds

    def run_once(self) -> bool:
        task = claim_next(
            self.connection,
            tuple(self.handlers),
            lease_seconds=self.lease_seconds,
            max_attempts=self.max_attempts,
        )
        if task is None:
            return False
        if task.state == "FAILED":
            LOGGER.error(
                "outbox_exhausted event_id=%s trace_id=%s attempt=%d lease_revision=%d code=%s",
                task.id, task.trace_id, task.attempt_count, task.lease_revision, task.error_code,
            )
            return True

        LOGGER.info(
            "outbox_claimed event_id=%s trace_id=%s type=%r attempt=%d lease_revision=%d",
            task.id, task.trace_id, task.event_type, task.attempt_count, task.lease_revision,
        )
        try:
            with self.connection.transaction():
                result = self.handlers[task.event_type](self.connection, task)
                if result is not None:
                    if iscoroutine(result):
                        result.close()
                    raise TypeError("An outbox handler must finish synchronously and return None")
                finish_task(self.connection, task)
        except LeaseLost:
            self.record_lease_loss(task)
        except TaskError as error:
            self.record_failure(task, error.code, retryable=isinstance(error, RetryableTaskError))
        except psycopg.Error as error:
            LOGGER.error(
                "outbox_database_error event_id=%s trace_id=%s lease_revision=%d error_type=%s sqlstate=%s",
                task.id, task.trace_id, task.lease_revision, type(error).__name__, error.sqlstate,
            )
            raise
        except Exception as error:
            frame = traceback.extract_tb(error.__traceback__)[-1]
            self.record_failure(
                task,
                "HANDLER_ERROR",
                error_location=f"{type(error).__name__}@{Path(frame.filename).name}:{frame.lineno}",
            )
        else:
            LOGGER.info(
                "outbox_completed event_id=%s trace_id=%s attempt=%d lease_revision=%d",
                task.id, task.trace_id, task.attempt_count, task.lease_revision,
            )
        return True

    def record_failure(
        self,
        task: OutboxTask,
        code: str,
        *,
        retryable: bool = False,
        error_location: str | None = None,
    ) -> None:
        delay = self.retry_delay_seconds if retryable and task.attempt_count < self.max_attempts else None
        try:
            with self.connection.transaction():
                finish_task(self.connection, task, error_code=code, retry_after_seconds=delay)
        except LeaseLost:
            self.record_lease_loss(task, attempt_error_code=code, error_location=error_location)
            return
        LOGGER.log(
            logging.WARNING if delay is not None else logging.ERROR,
            "outbox_result event_id=%s trace_id=%s attempt=%d lease_revision=%d state=%s "
            "code=%s retry_after_seconds=%s error_location=%s",
            task.id, task.trace_id, task.attempt_count, task.lease_revision,
            "QUEUED" if delay is not None else "FAILED", code, delay, error_location,
        )

    def record_lease_loss(
        self,
        task: OutboxTask,
        *,
        attempt_error_code: str | None = None,
        error_location: str | None = None,
    ) -> None:
        with self.connection.transaction():
            audit_task(
                self.connection,
                task,
                action="OUTBOX_LEASE_LOST",
                result="REJECTED",
                reason_code="LEASE_LOST",
                attempt_error_code=attempt_error_code,
            )
        LOGGER.warning(
            "outbox_lease_lost event_id=%s trace_id=%s attempt=%d lease_revision=%d "
            "attempt_error_code=%s error_location=%s",
            task.id, task.trace_id, task.attempt_count, task.lease_revision, attempt_error_code, error_location,
        )


def load_handlers(specifications: list[str]) -> dict[str, TaskHandler]:
    handlers = {}
    for specification in specifications:
        event_type, equals, path = specification.partition("=")
        module, colon, name = path.partition(":")
        if not all((event_type, equals, module, colon, name)):
            raise ValueError("Use --handler EVENT_TYPE=module:function")
        if event_type in handlers:
            raise ValueError(f"Duplicate outbox handler for {event_type!r}")
        # 已安装的员工归档服务可能仍使用旧工作台文档中的启动命令。
        if event_type == "DWS_EMPLOYEE_ARCHIVE" and path == "app.dws_employee_archive:handle_selection":
            module = "app.dingtalk.employee.archive"
        handler = getattr(import_module(module), name)
        if not callable(handler):
            raise ValueError(f"Outbox handler for {event_type!r} must be callable")
        handlers[event_type] = handler
    return handlers


def main() -> None:
    parser = argparse.ArgumentParser(description="Consume PostgreSQL outbox events.")
    parser.add_argument("--handler", action="append", required=True, metavar="EVENT_TYPE=module:function")
    parser.add_argument("--lease-seconds", type=int, default=60)
    parser.add_argument("--max-attempts", type=int, default=5)
    parser.add_argument("--retry-delay-seconds", type=int, default=5)
    parser.add_argument("--poll-seconds", type=int, default=1)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.poll_seconds < 1:
        parser.error("--poll-seconds must be positive")
    try:
        handlers = load_handlers(args.handler)
    except (ValueError, ImportError, AttributeError) as error:
        parser.error(str(error))

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if "DWS_EMPLOYEE_ARCHIVE" in handlers:
        from app.dingtalk.employee.preflight import startup_check
        startup_check(LOGGER)
    try:
        with connect_database(require_database_url(), autocommit=True, connect_timeout=5) as connection:
            verify_schema(connection, load_migrations())
            worker = OutboxWorker(
                connection,
                handlers,
                lease_seconds=args.lease_seconds,
                max_attempts=args.max_attempts,
                retry_delay_seconds=args.retry_delay_seconds,
            )
            LOGGER.info("outbox_worker_started event_types=%r", tuple(handlers))
            if args.once:
                worker.run_once()
                return
            while True:
                if not worker.run_once():
                    time.sleep(args.poll_seconds)
    except KeyboardInterrupt:
        LOGGER.info("outbox_worker_stopped")
    except psycopg.Error as error:
        LOGGER.error("outbox_worker_database_error error_type=%s sqlstate=%s", type(error).__name__, error.sqlstate)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
