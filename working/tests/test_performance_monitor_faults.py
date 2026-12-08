import asyncio
import unittest
from types import SimpleNamespace

from src.performance_monitor import PerformanceMonitor


class PerformanceMonitorFaultTest(unittest.IsolatedAsyncioTestCase):
    def test_sample_includes_supervised_task_health_counts(self):
        monitor = PerformanceMonitor(machine_id="test")
        reporter = SimpleNamespace(supervisor_states={
            "presence": {"status": "HEALTHY", "restarts": 1},
            "radio": {"status": "DEGRADED", "restarts": 2},
            "api": {"status": "UNAVAILABLE", "restarts": 4},
        })
        client = SimpleNamespace(guilds=[], voice_clients=[], latency=0.01,
                                 yomiage_anomaly_reporter=reporter)
        service = SimpleNamespace(pending_counts={}, workers={})
        sample = monitor.sample(client, service, None, set(), set())
        self.assertEqual(sample["bot"]["task_degraded"], 1)
        self.assertEqual(sample["bot"]["task_unavailable"], 1)
        self.assertEqual(sample["bot"]["task_restarts"], 7)

    async def test_sample_failure_is_visible_and_next_sample_runs(self):
        monitor = PerformanceMonitor(machine_id="test")
        monitor.interval = 0
        calls = 0

        def sample():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("synthetic sample failure")
            self.assertFalse(monitor.latest["available"])
            raise asyncio.CancelledError()

        monitor.sample = sample
        with self.assertLogs("src.performance_monitor", level="ERROR") as records:
            with self.assertRaises(asyncio.CancelledError):
                await monitor.run()
        self.assertEqual(calls, 2)
        self.assertIn("synthetic sample failure", "\n".join(records.output))
