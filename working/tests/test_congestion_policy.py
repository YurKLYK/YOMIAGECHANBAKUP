import copy
import hashlib
import hmac
import json
import secrets
import time

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from api_server import congestion
from api_server.app import create_app
from api_server.config import Settings
from api_server.store import Store


def test_default_is_off_without_untested_limits(tmp_path):
    state = congestion.read(Store(tmp_path / "api.db"))
    assert state["revision"] == 0
    assert state["policy"]["mode"] == "OFF"
    assert all(value is None for value in state["policy"]["global"].values())


def test_revisioned_update_writes_audit_and_rejects_stale_screen(tmp_path):
    store = Store(tmp_path / "api.db")
    policy = congestion.read(store)["policy"]
    policy["busy_seconds"] = 90
    saved = congestion.update(store, policy, expected_revision=0, actor_id="123")
    assert saved["revision"] == 1
    assert congestion.read(store) == saved
    with pytest.raises(ValueError, match="別の管理者"):
        congestion.update(store, policy, expected_revision=0, actor_id="456")
    with store.connect() as db:
        row = db.execute("SELECT revision,actor_id,old_json,new_json FROM congestion_audit").fetchone()
        assert row["revision"] == 1 and row["actor_id"] == "123"
        assert '"busy_seconds": 60' in row["old_json"]
        assert '"busy_seconds": 90' in row["new_json"]
        assert db.execute("SELECT count(*) FROM congestion_audit").fetchone()[0] == 1


def test_active_requires_measured_thresholds_and_emergency_stop_excludes_active():
    policy = copy.deepcopy(congestion.DEFAULT_POLICY)
    policy["mode"] = "ACTIVE"
    with pytest.raises(ValueError, match="接続閾値"):
        congestion.validate_policy(policy)
    policy["global"] = dict(zip(congestion.THRESHOLDS, (35, 40, 45, 50, 55)))
    congestion.validate_policy(policy)
    policy["emergency_stop"] = True
    with pytest.raises(ValueError, match="緊急停止"):
        congestion.validate_policy(policy)


def test_invalid_settings_do_not_replace_persisted_policy(tmp_path):
    store = Store(tmp_path / "api.db")
    policy = congestion.read(store)["policy"]
    invalid = copy.deepcopy(policy)
    invalid["global"] = dict(zip(congestion.THRESHOLDS, (40, 35, 45, 50, 55)))
    with pytest.raises(ValueError, match="解除≤混雑"):
        congestion.update(store, invalid, expected_revision=0, actor_id="123")
    assert congestion.read(store)["revision"] == 0
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM congestion_audit").fetchone()[0] == 0


def test_corrupt_policy_is_reported_not_silently_reset(tmp_path):
    store = Store(tmp_path / "api.db")
    with store.connect(write=True) as db:
        db.execute("INSERT INTO congestion_policy VALUES (1,1,'{}',0,'123')")
    with pytest.raises(ValueError, match="項目"):
        congestion.read(store)


def test_signed_api_rejects_non_admin_and_unimplemented_modes(tmp_path):
    settings = Settings(
        db_path=tmp_path / "api.db", dashboard_origin="http://site.test",
        dashboard_url="http://site.test/dashboard/", api_origin="http://api.test",
        discord_client_id="123", discord_client_secret="test",
        session_key=Fernet.generate_key().decode(), bot_secret="bot-secret-" * 4,
        cookie_secure=False, admin_user_id="123",
    )
    client = TestClient(create_app(settings))
    path = "/v1/bot/congestion-policy"

    def signed(method, body=b""):
        timestamp, nonce = str(int(time.time())), secrets.token_hex(16)
        canonical = "\n".join((method, path, timestamp, nonce, hashlib.sha256(body).hexdigest()))
        return {
            "X-Yomiage-Timestamp": timestamp, "X-Yomiage-Nonce": nonce,
            "X-Yomiage-Signature": hmac.new(settings.bot_secret.encode(), canonical.encode(), hashlib.sha256).hexdigest(),
            "Content-Type": "application/json",
        }

    assert client.get(path).status_code == 401
    state = client.get(path, headers=signed("GET")).json()
    assert state["revision"] == 0 and state["policy"]["mode"] == "OFF"

    def post(value):
        body = json.dumps(value).encode()
        return client.post(path, content=body, headers=signed("POST", body))

    data = {"actor_id": "999", "policy": state["policy"], "expected_revision": 0}
    assert post(data).status_code == 403
    data["actor_id"] = "123"
    active = copy.deepcopy(state["policy"])
    active["mode"] = "ACTIVE"
    active["global"] = dict(zip(congestion.THRESHOLDS, (35, 40, 45, 50, 55)))
    data["policy"] = active
    assert post(data).status_code == 422
    data["confirm_active"] = True
    assert post(data).status_code == 422
    data["policy"] = state["policy"]
    assert post(data).status_code == 200
    assert post(data).status_code == 409


def test_waiting_api_stays_inactive_until_active_mode_is_available(tmp_path):
    settings = Settings(
        db_path=tmp_path / "api.db", dashboard_origin="http://site.test",
        dashboard_url="http://site.test/dashboard/", api_origin="http://api.test",
        discord_client_id="123", discord_client_secret="test",
        session_key=Fernet.generate_key().decode(), bot_secret="bot-secret-" * 4,
        cookie_secure=False, admin_user_id="123",
    )
    client = TestClient(create_app(settings))
    path = "/v1/bot/congestion-waiters/enqueue"
    body = json.dumps({"guild_id": "1", "channel_id": "2", "user_id": "3",
                       "machine_id": "one", "plan": "free"}).encode()
    timestamp, nonce = str(int(time.time())), secrets.token_hex(16)
    canonical = "\n".join(("POST", path, timestamp, nonce, hashlib.sha256(body).hexdigest()))
    headers = {
        "X-Yomiage-Timestamp": timestamp, "X-Yomiage-Nonce": nonce,
        "X-Yomiage-Signature": hmac.new(settings.bot_secret.encode(), canonical.encode(), hashlib.sha256).hexdigest(),
        "Content-Type": "application/json",
    }
    assert client.post(path, content=body).status_code == 401
    assert client.post(path, content=body, headers=headers).status_code == 409
    with Store(settings.db_path).connect() as db:
        assert db.execute("SELECT COUNT(*) FROM congestion_waiters").fetchone()[0] == 0
