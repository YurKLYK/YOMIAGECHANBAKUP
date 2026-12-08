from concurrent.futures import ThreadPoolExecutor

import pytest

from api_server import congestion
from api_server.store import Store


def test_waiter_order_duplicate_and_cancel(tmp_path):
    store = Store(tmp_path / "api.db")
    free = congestion.enqueue(store, guild_id="1", channel_id="11", user_id="111",
                              machine_id="one", plan="free", now=100)
    assert congestion.enqueue(store, guild_id="1", channel_id="11", user_id="111",
                              machine_id="one", plan="free", now=101)["request_id"] == free["request_id"]
    with pytest.raises(ValueError, match="別の待機要求"):
        congestion.enqueue(store, guild_id="1", channel_id="12", user_id="112",
                           machine_id="one", plan="free", now=101)
    rich = congestion.enqueue(store, guild_id="2", channel_id="22", user_id="222",
                              machine_id="one", plan="rich", now=102)
    assert congestion.claim_next(store, machine_id="one", now=103)["request_id"] == rich["request_id"]
    assert congestion.cancel_waiter(store, rich["request_id"], reason="VC退出", now=104)
    assert congestion.claim_next(store, machine_id="one", now=105)["request_id"] == free["request_id"]


def test_admin_waiter_cancel_is_audited(tmp_path):
    store = Store(tmp_path / "api.db")
    item = congestion.enqueue(store, guild_id="1", channel_id="11", user_id="111",
                              machine_id="one", plan="free", now=100)
    assert congestion.list_waiters(store)[0]["request_id"] == item["request_id"]
    assert congestion.cancel_waiter(store, item["request_id"], reason="管理者が解除",
                                    actor_id="123", now=101)
    with store.connect() as db:
        row = db.execute("SELECT request_id,actor_id,action FROM congestion_waiter_admin_audit").fetchone()
        assert tuple(row) == (item["request_id"], "123", "cancel")


def test_waiter_position_reflects_plan_priority_and_cancellation(tmp_path):
    store = Store(tmp_path / "api.db")
    first = congestion.enqueue(store, guild_id="1", channel_id="11", user_id="111",
                               machine_id="one", plan="free", now=100)
    second = congestion.enqueue(store, guild_id="2", channel_id="22", user_id="222",
                                machine_id="one", plan="premium", now=101)
    assert congestion.waiter_status(store, first["request_id"], guild_id="1")["position"] == 2
    assert congestion.waiter_status(store, second["request_id"], guild_id="2")["position"] == 1
    assert congestion.waiter_status(store, first["request_id"], guild_id="9") is None
    assert congestion.active_waiter_counts(store, machine_id="one") == {
        "total": 2, "by_plan": {"free": 1, "premium": 1},
    }
    assert congestion.cancel_waiter(store, second["request_id"], reason="利用者が取り消し", now=102)
    assert congestion.waiter_status(store, first["request_id"], guild_id="1")["position"] == 1


def test_disabling_management_cancels_waiters_in_same_transaction(tmp_path):
    store = Store(tmp_path / "api.db")
    request = congestion.enqueue(store, guild_id="1", channel_id="11", user_id="111",
                                 machine_id="one", plan="free", now=100)
    policy = congestion.read(store)["policy"]
    congestion.update(store, policy, expected_revision=0, actor_id="123")
    assert congestion.waiter_status(store, request["request_id"], guild_id="1")["status"] == "cancelled"


def test_plan_change_reorders_waiters_without_losing_arrival_time(tmp_path):
    store = Store(tmp_path / "api.db")
    first = congestion.enqueue(store, guild_id="1", channel_id="11", user_id="111",
                               machine_id="one", plan="free", now=100)
    congestion.enqueue(store, guild_id="2", channel_id="22", user_id="222",
                       machine_id="one", plan="light", now=101)
    updated = congestion.refresh_waiter_plan(store, first["request_id"], guild_id="1", plan="premium")
    assert updated["priority"] == 2 and updated["created_at"] == 100
    assert congestion.waiter_status(store, first["request_id"], guild_id="1")["position"] == 1


def test_claim_is_single_owner_across_store_connections(tmp_path):
    path = tmp_path / "api.db"
    stores = [Store(path), Store(path)]
    congestion.enqueue(stores[0], guild_id="1", channel_id="11", user_id="111",
                       machine_id="one", plan="free", now=100)
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda store: congestion.claim_next(store, machine_id="one", now=101), stores))
    assert sum(claim is not None for claim in claims) == 1
    claimed = next(claim for claim in claims if claim)
    assert not congestion.finish_claim(stores[0], claimed["request_id"], machine_id="one",
                                       lease_until=claimed["lease_until"] + 1, success=True, now=102)
    assert congestion.finish_claim(stores[0], claimed["request_id"], machine_id="one",
                                   lease_until=claimed["lease_until"], success=True, now=102)


def test_expiry_reclaim_and_bounded_attempts(tmp_path):
    store = Store(tmp_path / "api.db")
    first = congestion.enqueue(store, guild_id="1", channel_id="11", user_id="111",
                               machine_id="one", plan="free", now=100)
    claim = congestion.claim_next(store, machine_id="one", now=101, lease_seconds=2)
    assert congestion.claim_next(store, machine_id="one", now=102) is None
    for now in (103, 104):
        claim = congestion.claim_next(store, machine_id="one", now=now, lease_seconds=1)
        assert claim["request_id"] == first["request_id"]
    assert congestion.claim_next(store, machine_id="one", now=105) is None
    with store.connect() as db:
        row = db.execute("SELECT status,attempts FROM congestion_waiters WHERE request_id=?", (first["request_id"],)).fetchone()
        assert tuple(row) == ("failed", 3)
    congestion.enqueue(store, guild_id="2", channel_id="22", user_id="222",
                       machine_id="one", plan="free", now=200, ttl_seconds=60)
    assert congestion.claim_next(store, machine_id="one", now=260) is None


def test_slot_reservation_is_atomic_and_token_owned(tmp_path):
    path = tmp_path / "api.db"
    stores = [Store(path), Store(path)]
    policy = congestion.read(stores[0])["policy"]
    policy["global"] = dict(zip(
        ("clear_connections", "busy_connections", "queue_connections",
         "operational_limit", "safety_limit"), (1, 1, 1, 1, 2),
    ))
    policy["mode"] = "ACTIVE"
    congestion.update(stores[0], policy, expected_revision=0, actor_id="123")
    requests = [dict(guild_id=str(i), channel_id=str(i + 10), machine_id="one", now=100)
                for i in (1, 2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda pair: congestion.reserve_slot(pair[0], **pair[1]),
                                zip(stores, requests)))
    assert sum(result["admitted"] for result in results) == 1
    winner = results[0] if results[0]["admitted"] else results[1]
    guild = "1" if results[0]["admitted"] else "2"
    assert not congestion.renew_slot(stores[0], guild_id=guild, token="stale", connected=True, now=101)
    assert congestion.renew_slot(stores[0], guild_id=guild, token=winner["token"], connected=True, now=101)
    assert not congestion.release_slot(stores[0], guild_id=guild, token="stale")
    assert congestion.release_slot(stores[0], guild_id=guild, token=winner["token"])
    assert congestion.reserve_slot(stores[0], **requests[0])["admitted"]


def test_active_queue_cannot_be_skipped_by_new_request(tmp_path):
    store = Store(tmp_path / "api.db")
    policy = congestion.read(store)["policy"]
    policy["global"] = dict(zip(
        ("clear_connections", "busy_connections", "queue_connections",
         "operational_limit", "safety_limit"), (1, 1, 1, 2, 3),
    ))
    policy["mode"] = "ACTIVE"
    policy["queue_enabled"] = True
    congestion.update(store, policy, expected_revision=0, actor_id="123")
    first = congestion.enqueue(store, guild_id="1", channel_id="11", user_id="111",
                               machine_id="one", plan="free", now=100)
    second = congestion.enqueue(store, guild_id="2", channel_id="22", user_id="222",
                                machine_id="one", plan="premium", now=101)
    assert congestion.reserve_slot(store, guild_id="3", channel_id="33", machine_id="one",
                                   now=102)["reason"] == "queue_ahead"
    assert congestion.reserve_slot(store, guild_id="1", channel_id="11", machine_id="one",
                                   request_id=first["request_id"], user_id="111", plan="free",
                                   now=102)["reason"] == "queue_ahead"
    result = congestion.reserve_slot(store, guild_id="2", channel_id="22", machine_id="one",
                                     request_id=second["request_id"], user_id="222", plan="premium",
                                     now=102)
    assert result["admitted"]
    assert congestion.waiter_status(store, second["request_id"], guild_id="2")["status"] == "claimed"


def test_instance_sync_reconciles_real_connections_and_rejects_stale_peer(tmp_path):
    store = Store(tmp_path / "api.db")
    policy = congestion.read(store)["policy"]
    policy["global"] = dict(zip(
        ("clear_connections", "busy_connections", "queue_connections",
         "operational_limit", "safety_limit"), (1, 1, 1, 2, 3),
    ))
    policy["instances"] = {"one": policy["global"], "two": policy["global"]}
    policy["mode"] = "ACTIVE"
    congestion.update(store, policy, expected_revision=0, actor_id="123")
    first = congestion.sync_instance(
        store, machine_id="one", connections=[{"guild_id": "1", "channel_id": "11"}], now=100,
    )
    assert first["tokens"]["1"]
    assert congestion.reserve_slot(store, guild_id="2", channel_id="22", machine_id="one",
                                   now=101)["reason"] == "instance_unavailable"
    congestion.sync_instance(store, machine_id="two", connections=[], now=102)
    assert congestion.reserve_slot(store, guild_id="2", channel_id="22", machine_id="one",
                                   now=103)["admitted"]
    assert congestion.reserve_slot(store, guild_id="3", channel_id="33", machine_id="two",
                                   now=104)["reason"] == "operational_limit"
    again = congestion.sync_instance(store, machine_id="one", connections=[], now=105)
    assert again["tokens"] == {}
    assert congestion.reserve_slot(store, guild_id="3", channel_id="33", machine_id="two",
                                   now=106)["admitted"]
    assert congestion.reserve_slot(store, guild_id="4", channel_id="44", machine_id="two",
                                   now=140)["reason"] == "instance_unavailable"


def test_dry_run_records_virtual_decision_without_reserving_or_waiting(tmp_path):
    store = Store(tmp_path / "api.db")
    policy = congestion.read(store)["policy"]
    policy["mode"] = "DRY_RUN"
    policy["global"] = dict(zip(
        ("clear_connections", "busy_connections", "queue_connections",
         "operational_limit", "safety_limit"), (1, 1, 1, 2, 3),
    ))
    congestion.update(store, policy, expected_revision=0, actor_id="123")
    congestion.sync_instance(store, machine_id="one", connections=[
        {"guild_id": "1", "channel_id": "11"},
    ], now=100)
    result = congestion.simulate_request(store, machine_id="one", guild_id="2",
                                         user_id="222", plan="premium", now=101)
    assert result["virtual"] and result["would_wait"]
    assert result["reason"] == "queue_threshold_reached"
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM congestion_slots").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM congestion_waiters").fetchone()[0] == 0


def test_connected_plan_change_is_reconciled_without_resetting_session_start(tmp_path):
    store = Store(tmp_path / "api.db")
    policy = congestion.read(store)["policy"]
    policy["global"] = dict(zip(
        ("clear_connections", "busy_connections", "queue_connections",
         "operational_limit", "safety_limit"), (1, 1, 1, 2, 3),
    ))
    policy["mode"] = "ACTIVE"
    congestion.update(store, policy, expected_revision=0, actor_id="123")
    congestion.sync_instance(store, machine_id="one", connections=[], now=100)
    slot = congestion.reserve_slot(store, guild_id="1", channel_id="11", machine_id="one",
                                   user_id="111", plan="free", now=101)
    assert congestion.renew_slot(store, guild_id="1", token=slot["token"], connected=True, now=102)
    response = congestion.sync_instance(store, machine_id="one", connections=[
        {"guild_id": "1", "channel_id": "11", "user_id": "111", "plan": "premium"},
    ], now=120)
    assert response["sessions"]["1"]["plan"] == "premium"
    assert response["sessions"]["1"]["connected_at"] == 102


def test_rotation_requires_congestion_waiter_and_all_prior_notices(tmp_path):
    store = Store(tmp_path / "api.db")
    policy = congestion.read(store)["policy"]
    policy["global"] = dict(zip(
        ("clear_connections", "busy_connections", "queue_connections",
         "operational_limit", "safety_limit"), (1, 1, 1, 2, 3),
    ))
    policy["mode"] = "ACTIVE"
    policy["queue_enabled"] = True
    policy["time_limits_enabled"] = True
    policy["plans"]["free"]["session_minutes"] = 1
    congestion.update(store, policy, expected_revision=0, actor_id="123")
    congestion.sync_instance(store, machine_id="one", connections=[], state="CONGESTED", now=100)
    slot = congestion.reserve_slot(store, guild_id="1", channel_id="11", machine_id="one",
                                   user_id="111", plan="free", now=101)
    assert congestion.renew_slot(store, guild_id="1", token=slot["token"], connected=True, now=102)
    assert congestion.rotation_actions(store, machine_id="one", now=103) == []
    congestion.enqueue(store, guild_id="2", channel_id="22", user_id="222",
                       machine_id="one", plan="free", now=103)
    congestion.sync_instance(store, machine_id="one", connections=[
        {"guild_id": "1", "channel_id": "11"}], state="CONGESTED", now=104)
    action = congestion.rotation_actions(store, machine_id="one", now=105)[0]
    assert action["action"] == "notify" and action["minutes"] == 10
    congestion.record_rotation_notice(store, token=slot["token"], minutes=10, delivered=False, now=105)
    assert congestion.rotation_actions(store, machine_id="one", now=106) == []
    assert not congestion.authorize_rotation_cut(store, token=slot["token"], machine_id="one", now=106)
    congestion.record_rotation_notice(store, token=slot["token"], minutes=10, delivered=True, now=105)
    congestion.sync_instance(store, machine_id="one", connections=[
        {"guild_id": "1", "channel_id": "11"}], state="CONGESTED", now=406)
    action = congestion.rotation_actions(store, machine_id="one", now=406)[0]
    assert action["minutes"] == 5
    congestion.record_rotation_notice(store, token=slot["token"], minutes=5, delivered=True, now=406)
    congestion.sync_instance(store, machine_id="one", connections=[
        {"guild_id": "1", "channel_id": "11"}], state="CONGESTED", now=647)
    action = congestion.rotation_actions(store, machine_id="one", now=647)[0]
    assert action["minutes"] == 1
    congestion.record_rotation_notice(store, token=slot["token"], minutes=1, delivered=True, now=647)
    congestion.sync_instance(store, machine_id="one", connections=[
        {"guild_id": "1", "channel_id": "11"}], state="CONGESTED", now=708)
    assert congestion.rotation_actions(store, machine_id="one", now=708)[0]["action"] == "disconnect"
    assert congestion.authorize_rotation_cut(store, token=slot["token"], machine_id="one", now=708)
    assert congestion.rotation_actions(store, machine_id="one", now=709) == []
    congestion.sync_instance(store, machine_id="one", connections=[
        {"guild_id": "1", "channel_id": "11"}], state="NORMAL", now=710)
    assert congestion.rotation_actions(store, machine_id="one", now=710)[0]["action"] == "cancel"
    assert congestion.rotation_actions(store, machine_id="one", now=710) == []
    assert not congestion.authorize_rotation_cut(store, token=slot["token"], machine_id="one", now=711)
