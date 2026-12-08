import copy
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from api_server import congestion, performance
from api_server.store import Store
from src.congestion_monitor import CongestionAdmission, CongestionObserver
from src.congestion_policy import DEFAULT_POLICY, THRESHOLDS


def policy():
    value = copy.deepcopy(DEFAULT_POLICY)
    value["mode"] = "MONITOR"
    value["global"] = dict(zip(THRESHOLDS, (35, 40, 45, 50, 55)))
    return value


def sample(count, now, glitches=0):
    return {
        "available": True, "collected_at": now,
        "bot": {"voice_connections": count},
        "events": {"audio_glitches": {"count": glitches}},
    }


def test_missing_policy_and_stale_sample_are_degraded():
    observer = CongestionObserver("one")
    assert observer.evaluate(sample(10, 100), now=100)["state"] == "DEGRADED"
    observer.update_policy({"revision": 1, "policy": policy()})
    result = observer.evaluate(sample(10, 100), now=200)
    assert result["state"] == "DEGRADED"
    assert result["reason"] == "performance_unavailable"
    assert result["enforcing"] is False


def test_dwell_hysteresis_cooldown_and_glitch_delta():
    observer = CongestionObserver("one")
    observer.update_policy({"revision": 1, "policy": policy()})
    assert observer.evaluate(sample(20, 100, 2), now=100)["state"] == "NORMAL"
    assert observer.evaluate(sample(43, 110, 3), now=110)["state"] == "NORMAL"
    assert observer.evaluate(sample(43, 169, 3), now=169)["state"] == "NORMAL"
    result = observer.evaluate(sample(43, 230, 3), now=230)
    assert result["state"] == "BUSY"
    assert result["new_audio_glitches"] == 0
    # Between clear and busy thresholds, stay BUSY.
    assert observer.evaluate(sample(38, 180), now=180)["state"] == "BUSY"
    # Briefly clearing is not enough to oscillate.
    assert observer.evaluate(sample(20, 300), now=300)["state"] == "BUSY"
    assert observer.evaluate(sample(20, 420), now=420)["state"] == "NORMAL"


def test_instance_override_and_critical_state():
    observer = CongestionObserver("two")
    value = policy()
    value["instances"]["two"] = dict(zip(THRESHOLDS, (10, 15, 20, 25, 30)))
    observer.update_policy({"revision": 2, "policy": value})
    result = observer.evaluate(sample(30, 100), now=100)
    assert result["state"] == "CRITICAL"
    assert result["reason"] == "safety_limit_reached"
    assert result["mode"] == "MONITOR"
    assert result["enforcing"] is False


def test_off_mode_never_claims_normal_or_enforcing():
    observer = CongestionObserver("one")
    value = policy()
    value["mode"] = "OFF"
    observer.update_policy({"revision": 1, "policy": value})
    result = observer.evaluate(sample(40, 100), now=100)
    assert result["state"] == "UNKNOWN"
    assert result["enforcing"] is False


def test_monitor_state_reaches_weekly_performance_rollup(tmp_path):
    observer = CongestionObserver("one")
    observer.update_policy({"revision": 1, "policy": policy()})
    now = int(time.time())
    status = observer.evaluate(sample(55, now), now=now)
    store = Store(tmp_path / "api.db")
    payload = {
        "machine_id": "one", "available": True, "collected_at": now,
        "bot": {"voice_connections": 55}, "congestion": status,
    }
    with store.connect(write=True) as db:
        performance.ingest(db, payload, now)
        congestion.record_observation(db, "one", status, now + 1)
        changed = {**status, "state": "BUSY", "reason": "busy_threshold_reached"}
        congestion.record_observation(db, "one", changed, now + 2)
    report = performance.weekly(store, now, machine="one")
    assert report["summary"]["congestion.state_critical"]["sum"] == 1
    assert report["summary"]["congestion.mode_monitor"]["sum"] == 1
    assert "congestion.mode_active" in report["summary"]
    history = congestion.recent_history(store, "one")
    assert [entry["state"] for entry in history] == ["BUSY", "CRITICAL"]
    assert history[0]["reason"] == "busy_threshold_reached"


def test_waiting_request_can_claim_and_finish_without_discord_connection():
    async def scenario():
        observer = CongestionObserver("one")
        manager = CongestionAdmission(observer, base_url="http://127.0.0.1:8767", secret="x" * 32)
        manager.plan_access = SimpleNamespace(plan_for=lambda _user_id: "premium")
        calls = []

        async def post(path, payload):
            calls.append((path, payload))
            if path.endswith("/enqueue"):
                return {"request_id": "req-1"}
            if path.endswith("/status"):
                return {"status": "pending", "position": 1}
            if path.endswith("/reserve"):
                return {"admitted": True, "token": "slot-1", "expires_at": 1000}
            if path.endswith("/renew"):
                return {"renewed": True}
            if path.endswith("/finish"):
                return {"finished": True}
            return {"released": True}

        manager._post = post
        requester = SimpleNamespace(id=20, send=AsyncMock())
        channel = SimpleNamespace(id=30, guild=SimpleNamespace(id=40, name="テスト"))
        lease = await manager._wait_for_slot(channel, requester, lambda: True)
        assert "2号機" in requester.send.await_args.args[0]
        assert requester.send.await_args.kwargs["view"] is not None
        assert calls[0][1]["plan"] == "premium"
        assert calls[-1][1]["request_id"] == "req-1"
        await lease.commit()
        assert manager.leases[40] is lease
        await lease.release()
        assert 40 not in manager.leases

    asyncio.run(scenario())
