"""Observe congestion without changing Discord voice connections."""

from __future__ import annotations

import asyncio
import logging
import time

import aiohttp

from src.congestion_policy import THRESHOLDS, validate_policy
from src.control_api_sync import ControlAPIClient


logger = logging.getLogger(__name__)


class CongestionObserver:
    def __init__(self, machine_id: str):
        self.machine_id = machine_id
        self.policy = None
        self.revision = None
        self.state = "DEGRADED"
        self.reason = "policy_unavailable"
        self.candidate = None
        self.candidate_since = None
        self.changed_at = None
        self.last_glitch_count = None
        self.snapshot = {"mode": "UNKNOWN", "state": self.state, "reason": self.reason}

    def update_policy(self, payload):
        if not isinstance(payload, dict) or type(payload.get("revision")) is not int:
            raise ValueError("Invalid congestion policy revision")
        policy = validate_policy(payload.get("policy"))
        self.policy = policy
        self.revision = payload["revision"]

    def evaluate(self, sample, *, now=None):
        now = time.time() if now is None else now
        policy = self.policy
        mode = policy["mode"] if policy is not None else "UNKNOWN"
        measured_at = sample.get("collected_at") if isinstance(sample, dict) else None
        bot = sample.get("bot") if isinstance(sample, dict) else None
        count = bot.get("voice_connections") if isinstance(bot, dict) else None
        if policy is None:
            target, reason = "DEGRADED", "policy_unavailable"
        elif mode == "OFF":
            target, reason = "UNKNOWN", "mode_off"
        elif (not isinstance(sample, dict) or not sample.get("available")
              or not isinstance(measured_at, (int, float)) or now - measured_at > 30
              or measured_at > now + 5 or type(count) is not int or count < 0):
            target, reason = "DEGRADED", "performance_unavailable"
        else:
            thresholds = policy["instances"].get(self.machine_id) or policy["global"]
            if any(thresholds[key] is None for key in THRESHOLDS):
                target, reason = "DEGRADED", "thresholds_unconfigured"
            elif count >= thresholds["safety_limit"]:
                target, reason = "CRITICAL", "safety_limit_reached"
            elif count >= thresholds["queue_connections"]:
                target, reason = "CONGESTED", "queue_threshold_reached"
            elif count >= thresholds["busy_connections"]:
                target, reason = "BUSY", "busy_threshold_reached"
            elif count <= thresholds["clear_connections"]:
                target, reason = "NORMAL", "below_clear_threshold"
            else:
                target, reason = self.state, "hysteresis_band"

        # Missing monitoring data must become visible immediately. Count-based
        # changes use dwell time and cooldown to avoid flapping.
        immediate = target in {"DEGRADED", "UNKNOWN", "CRITICAL"}
        if target == self.state:
            self.candidate = self.candidate_since = None
            self.reason = reason
        elif immediate or self.state in {"DEGRADED", "UNKNOWN"} and target == "NORMAL":
            self._change(target, reason, now)
        else:
            if self.candidate != target:
                self.candidate, self.candidate_since = target, now
            dwell = policy["clear_seconds"] if target == "NORMAL" else policy["busy_seconds"]
            cooled = self.changed_at is None or now - self.changed_at >= policy["cooldown_seconds"]
            if now - self.candidate_since >= dwell and cooled:
                self._change(target, reason, now)

        events = sample.get("events") if isinstance(sample, dict) else None
        glitches = events.get("audio_glitches") if isinstance(events, dict) else None
        glitch_count = glitches.get("count") if isinstance(glitches, dict) else None
        new_glitches = None
        if type(glitch_count) is int and glitch_count >= 0:
            if self.last_glitch_count is not None and glitch_count >= self.last_glitch_count:
                new_glitches = glitch_count - self.last_glitch_count
            self.last_glitch_count = glitch_count
        self.snapshot = {
            "mode": mode, "state": self.state, "reason": self.reason,
            "revision": self.revision, "voice_connections": count,
            "new_audio_glitches": new_glitches, "changed_at": self.changed_at,
            "observed_at": int(now), "enforcing": False,
            "queue_enabled": bool(policy and policy["queue_enabled"]),
        }
        for state_name in ("NORMAL", "BUSY", "CONGESTED", "CRITICAL", "DEGRADED", "UNKNOWN"):
            self.snapshot["state_" + state_name.lower()] = int(self.state == state_name)
        for mode_name in ("OFF", "MONITOR", "DRY_RUN", "ACTIVE"):
            self.snapshot["mode_" + mode_name.lower()] = int(mode == mode_name)
        return self.snapshot

    def _change(self, target, reason, now):
        logger.info("congestion state: machine=%s %s->%s reason=%s", self.machine_id, self.state, target, reason)
        self.state, self.reason, self.changed_at = target, reason, int(now)
        self.candidate = self.candidate_since = None


async def run_observer(observer, perf_monitor, *, base_url, secret, interval=10):
    """Read a signed policy periodically; monitoring failures never block audio."""
    async with aiohttp.ClientSession() as session:
        api = ControlAPIClient(base_url, secret, session)
        next_policy_at = 0.0
        consecutive_failures = 0
        while True:
            now = time.time()
            if now >= next_policy_at:
                try:
                    observer.update_policy(await api.get("/v1/bot/congestion-policy"))
                    if consecutive_failures:
                        logger.info("Congestion policy refresh recovered after %s failures", consecutive_failures)
                    consecutive_failures = 0
                except asyncio.CancelledError:
                    raise
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                    observer.policy = None
                    consecutive_failures += 1
                    if consecutive_failures == 1 or consecutive_failures % 10 == 0:
                        logger.exception("Congestion policy refresh failed: consecutive=%s", consecutive_failures)
                next_policy_at = now + 30
            perf_monitor.congestion_snapshot = observer.evaluate(perf_monitor.latest, now=now)
            await asyncio.sleep(interval)
