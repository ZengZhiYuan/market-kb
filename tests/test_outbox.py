import os
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg

from app.audit import append_audit
from app.config import require_database_url
from app.outbox import LeaseLost, OutboxConflict, claim_next, enqueue, finish_task
from app.worker import OutboxWorker, RetryableTaskError


class OutboxPostgreSQLTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.database_url = require_database_url("TEST_DATABASE_URL")

    def setUp(self) -> None:
        self.db = self.enterContext(psycopg.connect(self.database_url, autocommit=True, connect_timeout=5))
        self.event_type = f"test_{uuid4().hex}"
        self.aggregate_id = uuid4()
        self.trace_id = uuid4().hex
        self.dedupe_key = f"{self.event_type}_job"
        self.addCleanup(self.clean_fixture)

    def clean_fixture(self) -> None:
        with self.db.transaction():
            self.db.execute("DELETE FROM public.audit_event WHERE trace_id = %s", (self.trace_id,))
            self.db.execute("DELETE FROM public.outbox_event WHERE event_type = %s", (self.event_type,))
            self.db.execute("DELETE FROM public.kb_space WHERE id = %s", (self.aggregate_id,))

    def enqueue_task(self, payload=None):
        return enqueue(
            self.db,
            event_type=self.event_type,
            aggregate_id=self.aggregate_id,
            dedupe_key=self.dedupe_key,
            payload={"title": "test payload"} if payload is None else payload,
            trace_id=self.trace_id,
        )

    def insert_space(self, connection) -> None:
        connection.execute(
            """
            INSERT INTO public.kb_space (id, code, name, kind)
            VALUES (%s, %s, 'Test outbox space', 'PARK')
            """,
            (self.aggregate_id, self.event_type),
        )

    def audit_log(self):
        return self.db.execute(
            """
            SELECT action, result, reason_code, details
            FROM public.audit_event
            WHERE trace_id = %s ORDER BY created_at, id
            """,
            (self.trace_id,),
        ).fetchall()

    def task_state(self, task_id):
        return self.db.execute(
            """
            SELECT state, attempt_count, lease_revision, error_code, trace_id
            FROM public.outbox_event WHERE id = %s
            """,
            (task_id,),
        ).fetchone()

    def enqueue_committed(self):
        with self.db.transaction():
            return self.enqueue_task()

    def expire(self, task_id) -> None:
        self.db.execute(
            "UPDATE public.outbox_event SET lease_until = clock_timestamp() - interval '1 second' WHERE id = %s",
            (task_id,),
        )

    def make_due(self, task_id) -> None:
        self.db.execute(
            "UPDATE public.outbox_event SET next_run_at = clock_timestamp() - interval '1 second' WHERE id = %s",
            (task_id,),
        )

    def claim(self, connection, max_attempts=3):
        return claim_next(connection, (self.event_type,), lease_seconds=30, max_attempts=max_attempts)

    def test_business_write_outbox_and_audit_commit_or_roll_back_together(self) -> None:
        def write() -> None:
            self.insert_space(self.db)
            self.enqueue_task()
            append_audit(
                self.db,
                actor_kind="SYSTEM",
                space_id=self.aggregate_id,
                action="TEST_SPACE_CREATED",
                result="SUCCESS",
                trace_id=self.trace_id,
            )

        with self.assertRaisesRegex(RuntimeError, "transaction interrupted"), self.db.transaction():
            write()
            raise RuntimeError("transaction interrupted")
        self.assertIsNone(self.db.execute(
            "SELECT id FROM public.kb_space WHERE id = %s", (self.aggregate_id,)
        ).fetchone())
        self.assertIsNone(self.db.execute(
            "SELECT id FROM public.outbox_event WHERE event_type = %s", (self.event_type,)
        ).fetchone())
        self.assertEqual(self.audit_log(), [])

        with self.db.transaction():
            write()
        self.assertIsNotNone(self.db.execute(
            "SELECT id FROM public.outbox_event WHERE event_type = %s AND trace_id = %s",
            (self.event_type, self.trace_id),
        ).fetchone())
        self.assertEqual([entry[0] for entry in self.audit_log()], ["TEST_SPACE_CREATED"])

    def test_writes_require_an_open_transaction_and_dedupe_preserves_first_event(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "open transaction"):
            self.enqueue_task()
        task_id = self.enqueue_committed()
        self.assertEqual(self.enqueue_committed(), task_id)
        with self.assertRaises(OutboxConflict), self.db.transaction():
            self.enqueue_task({"title": "changed"})
        self.assertEqual(self.task_state(task_id), ("QUEUED", 0, 0, None, self.trace_id))

    def test_concurrent_workers_cannot_claim_one_task_twice(self) -> None:
        task_id = self.enqueue_committed()
        barrier = Barrier(2, timeout=5)

        def get_task():
            with psycopg.connect(self.database_url, autocommit=True, connect_timeout=5) as worker_db:
                barrier.wait()
                return self.claim(worker_db)

        with ThreadPoolExecutor(max_workers=2) as workers:
            claims = [workers.submit(get_task) for _ in range(2)]
            tasks = [claim.result(timeout=6) for claim in claims]
        self.assertEqual([task.id for task in tasks if task is not None], [task_id])
        self.assertEqual(self.task_state(task_id), ("RUNNING", 1, 1, None, self.trace_id))
        self.assertEqual([entry[0] for entry in self.audit_log()], ["OUTBOX_CLAIM"])

    def test_lease_takeover_rolls_back_old_handler_writes_and_rejects_old_retry(self) -> None:
        task_id = self.enqueue_committed()
        takeover = {}

        def delayed_handler(connection, task) -> None:
            self.insert_space(connection)
            self.expire(task.id)
            with psycopg.connect(self.database_url, autocommit=True, connect_timeout=5) as replacement:
                newer = self.claim(replacement)
                takeover["lease"] = newer
                with replacement.transaction():
                    finish_task(replacement, newer)
            takeover["old"] = task

        with psycopg.connect(self.database_url, autocommit=True, connect_timeout=5) as old:
            worker = OutboxWorker(old, {self.event_type: delayed_handler})
            self.assertTrue(worker.run_once())
            with self.assertRaises(LeaseLost), old.transaction():
                finish_task(old, takeover["old"], error_code="TEST_TIMEOUT", retry_after_seconds=1)
        self.assertIsNone(self.db.execute(
            "SELECT id FROM public.kb_space WHERE id = %s", (self.aggregate_id,)
        ).fetchone())
        self.assertEqual(takeover["lease"].lease_revision, takeover["old"].lease_revision + 1)
        self.assertEqual(self.task_state(task_id), ("COMPLETED", 2, 2, None, self.trace_id))
        actions = [entry[0] for entry in self.audit_log()]
        self.assertEqual(actions, ["OUTBOX_CLAIM", "OUTBOX_TAKEOVER", "OUTBOX_COMPLETE", "OUTBOX_LEASE_LOST"])

    def test_expired_final_lease_cannot_commit_and_is_marked_failed(self) -> None:
        task_id = self.enqueue_committed()
        task = self.claim(self.db, max_attempts=1)
        self.expire(task_id)
        with self.assertRaises(LeaseLost), self.db.transaction():
            finish_task(self.db, task)
        worker = OutboxWorker(self.db, {self.event_type: lambda *_: self.fail("Expired task reran")}, max_attempts=1)
        with self.assertLogs("app.worker", level="ERROR") as log:
            self.assertTrue(worker.run_once())
        self.assertIn("code=LEASE_EXPIRED", log.output[0])
        self.assertEqual(self.task_state(task_id), ("FAILED", 1, 2, "LEASE_EXPIRED", self.trace_id))
        self.assertFalse(worker.run_once())

    def test_finish_waiting_on_a_row_lock_rechecks_expiry_after_getting_the_lock(self) -> None:
        task_id = self.enqueue_committed()
        task = self.claim(self.db)
        with (
            psycopg.connect(self.database_url, autocommit=True, connect_timeout=5) as finisher,
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            finisher.execute("SET lock_timeout = '5s'")
            finisher_pid = finisher.info.backend_pid
            self.db.execute(
                "UPDATE public.outbox_event SET lease_until = clock_timestamp() + interval '1 second' WHERE id = %s",
                (task_id,),
            )

            def finish() -> None:
                with finisher.transaction():
                    finish_task(finisher, task)

            with self.db.transaction():
                self.db.execute("SELECT id FROM public.outbox_event WHERE id = %s FOR UPDATE", (task_id,))
                submitted = executor.submit(finish)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    blockers, expired = self.db.execute(
                        """
                        SELECT pg_blocking_pids(%s), lease_until <= clock_timestamp()
                        FROM public.outbox_event WHERE id = %s
                        """,
                        (finisher_pid, task_id),
                    ).fetchone()
                    if self.db.info.backend_pid in blockers and expired:
                        break
                    time.sleep(0.02)
                else:
                    self.fail("The completion did not wait across lease expiry")
            with self.assertRaises(LeaseLost):
                submitted.result(timeout=5)
        self.assertEqual(self.task_state(task_id), ("RUNNING", 1, 1, None, self.trace_id))

    def test_legacy_task_keeps_original_payload_and_gains_a_stable_trace(self) -> None:
        legacy_id = uuid4()
        previous_trace = self.trace_id
        self.trace_id = str(legacy_id)
        self.db.execute(
            """
            INSERT INTO public.outbox_event (id, event_type, aggregate_id, dedupe_key, payload)
            VALUES (%s, %s, %s, %s, '{"legacy":true}'::jsonb)
            """,
            (legacy_id, self.event_type, self.aggregate_id, self.dedupe_key),
        )
        original = self.claim(self.db)
        self.assertEqual(original.payload, {"legacy": True})
        self.assertEqual(original.trace_id, self.trace_id)
        self.assertNotEqual(original.trace_id, previous_trace)
        self.expire(legacy_id)
        reassigned = self.claim(self.db)
        self.assertEqual(reassigned.trace_id, original.trace_id)
        self.assertEqual([entry[0] for entry in self.audit_log()], ["OUTBOX_CLAIM", "OUTBOX_TAKEOVER"])

    def test_retryable_failure_rolls_back_handler_then_completes_with_original_trace(self) -> None:
        task_id = self.enqueue_committed()

        def handler(connection, task) -> None:
            self.insert_space(connection)
            if task.attempt_count == 1:
                raise RetryableTaskError("TEST_TIMEOUT")

        worker = OutboxWorker(self.db, {self.event_type: handler}, retry_delay_seconds=30)
        with self.assertLogs("app.worker", level="INFO") as log:
            self.assertTrue(worker.run_once())
            self.assertEqual(self.task_state(task_id), ("QUEUED", 1, 1, "TEST_TIMEOUT", self.trace_id))
            self.assertIsNone(self.db.execute(
                "SELECT id FROM public.kb_space WHERE id = %s", (self.aggregate_id,)
            ).fetchone())
            self.assertFalse(worker.run_once())
            self.make_due(task_id)
            self.assertTrue(worker.run_once())

        self.assertEqual(self.task_state(task_id), ("COMPLETED", 2, 2, None, self.trace_id))
        self.assertIsNotNone(self.db.execute(
            "SELECT id FROM public.kb_space WHERE id = %s", (self.aggregate_id,)
        ).fetchone())
        self.assertTrue(all(self.trace_id in record for record in log.output))
        self.assertEqual(
            [(action, reason) for action, _, reason, _ in self.audit_log()],
            [("OUTBOX_CLAIM", None), ("OUTBOX_RETRY", "TEST_TIMEOUT"),
             ("OUTBOX_CLAIM", None), ("OUTBOX_COMPLETE", None)],
        )

    def test_retry_limit_preserves_last_failure_and_stops_claiming(self) -> None:
        task_id = self.enqueue_committed()

        def handler(connection, task) -> None:
            raise RetryableTaskError("TEST_TIMEOUT")

        worker = OutboxWorker(self.db, {self.event_type: handler}, max_attempts=2)
        self.assertTrue(worker.run_once())
        self.make_due(task_id)
        self.assertTrue(worker.run_once())
        self.assertFalse(worker.run_once())
        self.assertEqual(self.task_state(task_id), ("FAILED", 2, 2, "TEST_TIMEOUT", self.trace_id))
        self.assertEqual(self.audit_log()[-1][:3], ("OUTBOX_FAIL", "FAILED", "TEST_TIMEOUT"))

    def test_retry_after_lease_expiry_leaves_the_task_for_takeover(self) -> None:
        task_id = self.enqueue_committed()

        def handler(connection, task) -> None:
            self.expire(task.id)
            raise RetryableTaskError("TEST_TIMEOUT")

        with psycopg.connect(self.database_url, autocommit=True, connect_timeout=5) as worker_db:
            worker = OutboxWorker(worker_db, {self.event_type: handler})
            with self.assertLogs("app.worker", level="WARNING") as log:
                self.assertTrue(worker.run_once())
        self.assertIn("outbox_lease_lost", log.output[0])
        self.assertIn("attempt_error_code=TEST_TIMEOUT", log.output[0])
        self.assertEqual(self.task_state(task_id), ("RUNNING", 1, 1, None, self.trace_id))
        self.assertEqual(self.audit_log()[-1][:3], ("OUTBOX_LEASE_LOST", "REJECTED", "LEASE_LOST"))
        self.assertEqual(self.audit_log()[-1][3]["attemptErrorCode"], "TEST_TIMEOUT")
        self.assertEqual(self.claim(self.db).lease_revision, 2)

    def test_unexpected_failure_is_visible_without_recording_payload_or_raw_exception(self) -> None:
        marker = "sensitive-test-value"
        with self.db.transaction():
            task_id = self.enqueue_task({"body": marker})

        def handler(connection, task) -> None:
            raise RuntimeError(task.payload["body"])

        worker = OutboxWorker(self.db, {self.event_type: handler})
        with self.assertLogs("app.worker", level="ERROR") as log:
            self.assertTrue(worker.run_once())
        self.assertEqual(self.task_state(task_id), ("FAILED", 1, 1, "HANDLER_ERROR", self.trace_id))
        self.assertIn(self.trace_id, log.output[0])
        self.assertIn("RuntimeError", log.output[0])
        self.assertNotIn(marker, str(log.output))
        self.assertNotIn(marker, str(self.audit_log()))

    def test_incomplete_handler_does_not_commit_database_writes(self) -> None:
        task_id = self.enqueue_committed()

        async def async_handler(connection, task) -> None:
            self.insert_space(connection)

        with self.assertRaisesRegex(ValueError, "synchronous"):
            OutboxWorker(self.db, {self.event_type: async_handler})

        def incomplete_handler(connection, task):
            self.insert_space(connection)
            return async_handler(connection, task)

        with self.assertLogs("app.worker", level="ERROR") as log:
            self.assertTrue(OutboxWorker(self.db, {self.event_type: incomplete_handler}).run_once())
        self.assertIn("TypeError", log.output[0])
        self.assertEqual(self.task_state(task_id), ("FAILED", 1, 1, "HANDLER_ERROR", self.trace_id))
        self.assertIsNone(self.db.execute(
            "SELECT id FROM public.kb_space WHERE id = %s", (self.aggregate_id,)
        ).fetchone())

    def test_database_error_escapes_worker_and_leaves_lease_for_takeover(self) -> None:
        task_id = self.enqueue_committed()

        def handler(connection, task) -> None:
            self.insert_space(connection)
            connection.execute("SELECT 1 / 0")

        worker = OutboxWorker(self.db, {self.event_type: handler})
        with self.assertLogs("app.worker", level="ERROR") as log, self.assertRaises(psycopg.errors.DivisionByZero):
            worker.run_once()
        self.assertIn("sqlstate=22012", log.output[0])
        self.assertIn(self.trace_id, log.output[0])
        self.assertEqual(self.task_state(task_id), ("RUNNING", 1, 1, None, self.trace_id))
        self.assertIsNone(self.db.execute(
            "SELECT id FROM public.kb_space WHERE id = %s", (self.aggregate_id,)
        ).fetchone())
        self.expire(task_id)
        self.assertEqual(self.claim(self.db).lease_revision, 2)

    def test_worker_entrypoint_retries_across_processes(self) -> None:
        task_id = self.enqueue_committed()
        with tempfile.TemporaryDirectory() as directory:
            module_file = Path(directory) / "kb_worker_test_handler.py"
            module_file.write_text(
                "from app.worker import RetryableTaskError\n\n"
                "def handle(connection, task):\n"
                "    if task.attempt_count == 1:\n"
                "        raise RetryableTaskError('TEST_TIMEOUT')\n",
                encoding="utf-8",
            )
            env = {**os.environ, "DATABASE_URL": self.database_url}
            inherited_path = env.get("PYTHONPATH")
            env["PYTHONPATH"] = os.pathsep.join((directory, inherited_path)) if inherited_path else directory
            command = [
                sys.executable, "-m", "app.worker",
                "--handler", f"{self.event_type}=kb_worker_test_handler:handle",
                "--once", "--retry-delay-seconds", "1",
            ]
            previous = subprocess.run(command, env=env, capture_output=True, text=True, check=True, timeout=10)
            self.assertIn(self.trace_id, previous.stderr)
            self.assertIn("code=TEST_TIMEOUT", previous.stderr)
            self.assertEqual(self.task_state(task_id), ("QUEUED", 1, 1, "TEST_TIMEOUT", self.trace_id))

            seconds = self.db.execute(
                """
                SELECT greatest(extract(epoch FROM next_run_at - clock_timestamp()), 0)
                FROM public.outbox_event WHERE id = %s
                """,
                (task_id,),
            ).fetchone()[0]
            time.sleep(float(seconds) + 0.05)
            restarted = subprocess.run(command, env=env, capture_output=True, text=True, check=True, timeout=10)
            self.assertIn(self.trace_id, restarted.stderr)
            self.assertIn("outbox_completed", restarted.stderr)
        self.assertEqual(self.task_state(task_id), ("COMPLETED", 2, 2, None, self.trace_id))
