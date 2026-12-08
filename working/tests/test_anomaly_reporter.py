import asyncio
import unittest
from unittest.mock import patch

from src.anomaly_reporter import AdminAnomalyReporter, _safe_text


class FakeAdmin:
    def __init__(self):
        self.embeds = []
        self.files = []

    async def send(self, *, embed, file=None):
        self.embeds.append(embed)
        self.files.append(file.fp.read().decode("utf-8") if file else None)


class FakeClient:
    def __init__(self):
        self.admin = FakeAdmin()
        self.closed = False

    def get_user(self, user_id):
        return self.admin if user_id == 123 else None

    async def fetch_user(self, _user_id):
        return self.admin

    def is_closed(self):
        return self.closed


class AnomalyReporterTest(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_anomalies_are_rate_limited(self):
        client = FakeClient()
        reporter = AdminAnomalyReporter(client, 123, cooldown_seconds=60)

        with self.assertLogs("src.anomaly_reporter", level="WARNING") as records:
            self.assertTrue(await reporter.report("voice", "接続が不安定"))
            self.assertFalse(await reporter.report("voice", "接続が不安定"))
        self.assertEqual(len(client.admin.embeds), 1)
        self.assertEqual(sum("anomaly kind=voice" in line for line in records.output), 2)

    async def test_many_identical_errors_do_not_flood_admin_dm(self):
        client = FakeClient()
        reporter = AdminAnomalyReporter(client, 123, cooldown_seconds=60)
        with self.assertLogs("src.anomaly_reporter", level="WARNING"):
            for _ in range(100):
                await reporter.report("voice", "same fault")
        self.assertEqual(len(client.admin.embeds), 1)
        self.assertEqual(reporter._suppressed[next(iter(reporter._suppressed))], 99)

    async def test_admin_dm_failure_is_logged_without_recursive_report(self):
        client = FakeClient()
        reporter = AdminAnomalyReporter(client, 123)

        async def unavailable(**_kwargs):
            raise AttributeError("synthetic send failure")

        client.admin.send = unavailable
        with self.assertLogs("src.anomaly_reporter", level="ERROR") as records:
            self.assertFalse(await reporter.report("voice", "fault"))
        self.assertEqual(sum("admin anomaly DM failed" in row for row in records.output), 1)

    def test_sensitive_values_are_redacted(self):
        safe = _safe_text(
            "token=abc123 password:xyz https://example.test/path?secret=raw",
            500,
        )
        self.assertNotIn("abc123", safe)
        self.assertNotIn("xyz", safe)
        self.assertNotIn("secret=raw", safe)
        self.assertEqual(safe.count("[REDACTED]"), 3)

    def test_authorization_header_redacts_the_entire_bearer_value(self):
        marker = "SYNTHETIC_TEST_TOKEN_DO_NOT_USE"
        for line in (
            f"Authorization: Bearer {marker}",
            f'{{"Authorization": "Bearer {marker}"}}',
            f"X-Worker-Token: {marker}",
        ):
            with self.subTest(line=line.split(":", 1)[0]):
                safe = _safe_text(line, 500)
                self.assertNotIn(marker, safe)
                self.assertIn("[REDACTED]", safe)

    def test_different_error_locations_do_not_share_a_cooldown(self):
        reporter = AdminAnomalyReporter(FakeClient(), 123)

        def first():
            raise ValueError("same message")

        def second():
            raise ValueError("same message")

        errors = []
        for function in (first, second):
            try:
                function()
            except ValueError as error:
                errors.append(error)
        self.assertNotEqual(
            reporter._fingerprint("startup", "same summary", errors[0]),
            reporter._fingerprint("startup", "same summary", errors[1]),
        )

    async def test_crashed_background_task_is_reported(self):
        client = FakeClient()
        reporter = AdminAnomalyReporter(client, 123, cooldown_seconds=60)

        async def crash():
            raise RuntimeError("boom")

        task = reporter.watch_task(asyncio.create_task(crash()), "test_loop")
        with self.assertRaisesRegex(RuntimeError, "boom"):
            await task
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        self.assertEqual(len(client.admin.embeds), 1)
        self.assertIn("test_loop", client.admin.embeds[0].description)

    async def test_long_traceback_is_attached_in_full(self):
        client = FakeClient()
        reporter = AdminAnomalyReporter(client, 123)
        marker = "TRACEBACK_END_MARKER"
        try:
            raise RuntimeError("x" * 1400 + marker)
        except RuntimeError as error:
            await reporter.report("test", "long traceback", error=error)

        self.assertEqual(len(client.admin.files), 1)
        self.assertIn(marker, client.admin.files[0])
        self.assertIn(marker, client.admin.embeds[0].fields[2].value)

    async def test_supervisor_restarts_crashed_coroutine(self):
        client = FakeClient()
        reporter = AdminAnomalyReporter(client, 123, cooldown_seconds=60)
        attempts = 0

        async def worker():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("temporary failure")
            client.closed = True

        task = reporter.supervise(worker, "recoverable")
        await asyncio.wait_for(task, timeout=6)

        self.assertEqual(attempts, 2)
        self.assertEqual(len(client.admin.embeds), 1)

    async def test_supervisor_stops_after_bounded_retries(self):
        client = FakeClient()
        reporter = AdminAnomalyReporter(client, 123)
        attempts = 0

        async def broken():
            nonlocal attempts
            attempts += 1
            raise RuntimeError("persistent fault")

        await reporter.supervise(broken, "broken", retry_delays=(0, 0))
        self.assertEqual(attempts, 3)
        self.assertEqual(reporter.supervisor_states["broken"]["status"], "UNAVAILABLE")
        self.assertEqual(reporter.supervisor_states["broken"]["stop_reason"], "retry_limit")
        await reporter.supervise(broken, "broken", retry_delays=(0, 0))
        self.assertEqual(attempts, 3)

    async def test_supervisor_cancellation_does_not_restart(self):
        client = FakeClient()
        reporter = AdminAnomalyReporter(client, 123)
        started = asyncio.Event()
        attempts = 0

        async def waiting():
            nonlocal attempts
            attempts += 1
            started.set()
            await asyncio.Future()

        task = reporter.supervise(waiting, "waiting", retry_delays=(0,))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(attempts, 1)
        self.assertEqual(reporter.supervisor_states["waiting"]["stop_reason"], "cancelled")

    async def test_supervisor_cancellation_during_backoff_is_recorded(self):
        client = FakeClient()
        reporter = AdminAnomalyReporter(client, 123)
        sleeping = asyncio.Event()

        async def broken():
            raise RuntimeError("temporary fault")

        async def blocked_sleep(_delay):
            sleeping.set()
            await asyncio.Future()

        with patch("src.anomaly_reporter.asyncio.sleep", side_effect=blocked_sleep):
            task = reporter.supervise(broken, "backoff", retry_delays=(5,))
            await sleeping.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(reporter.supervisor_states["backoff"]["stop_reason"], "cancelled")
