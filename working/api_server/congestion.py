"""Persist revisioned congestion policy in the control API database."""

from __future__ import annotations

import json
import time
from uuid import uuid4

from src.congestion_policy import DEFAULT_POLICY, THRESHOLDS, validate_policy
from src.plan_access import PLAN_LEVELS


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS congestion_policy (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            revision INTEGER NOT NULL,
            policy_json TEXT NOT NULL,
            updated_at INTEGER NOT NULL,
            updated_by TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS congestion_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            revision INTEGER NOT NULL,
            old_json TEXT NOT NULL,
            new_json TEXT NOT NULL,
            changed_at INTEGER NOT NULL,
            actor_id TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS congestion_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            machine_id TEXT NOT NULL,
            observed_at INTEGER NOT NULL,
            mode TEXT NOT NULL,
            state TEXT NOT NULL,
            reason TEXT NOT NULL,
            policy_revision INTEGER
        );
        CREATE INDEX IF NOT EXISTS congestion_history_machine_time
            ON congestion_history(machine_id, observed_at);
        CREATE TABLE IF NOT EXISTS congestion_waiters (
            request_id TEXT PRIMARY KEY,
            guild_id TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            machine_id TEXT NOT NULL,
            plan TEXT NOT NULL,
            priority INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','claimed','completed','cancelled','expired','failed')),
            attempts INTEGER NOT NULL DEFAULT 0,
            lease_until INTEGER,
            expires_at INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            cancel_reason TEXT NOT NULL DEFAULT ''
        );
        CREATE UNIQUE INDEX IF NOT EXISTS congestion_waiters_active_guild
            ON congestion_waiters(guild_id) WHERE status IN ('pending','claimed');
        CREATE INDEX IF NOT EXISTS congestion_waiters_claim
            ON congestion_waiters(machine_id,status,priority,created_at);
        CREATE TABLE IF NOT EXISTS congestion_waiter_admin_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            changed_at INTEGER NOT NULL,
            action TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS congestion_slots (
            guild_id TEXT NOT NULL,
            machine_id TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            token TEXT NOT NULL UNIQUE,
            request_id TEXT,
            user_id TEXT,
            plan TEXT,
            connected_at INTEGER,
            status TEXT NOT NULL CHECK(status IN ('reserved','connected')),
            expires_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY(machine_id,guild_id)
        );
        CREATE INDEX IF NOT EXISTS congestion_slots_machine
            ON congestion_slots(machine_id,status,expires_at);
        CREATE TABLE IF NOT EXISTS congestion_instance_heartbeats (
            machine_id TEXT PRIMARY KEY,
            observed_at INTEGER NOT NULL,
            state TEXT NOT NULL,
            state_since INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS congestion_rotation_sessions (
            token TEXT PRIMARY KEY,
            machine_id TEXT NOT NULL,
            guild_id TEXT NOT NULL,
            plan TEXT NOT NULL,
            deadline_at INTEGER NOT NULL,
            state_since INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS congestion_rotation_notices (
            token TEXT NOT NULL,
            minutes INTEGER NOT NULL,
            attempted_at INTEGER NOT NULL,
            delivered_at INTEGER,
            PRIMARY KEY(token,minutes)
        );
        CREATE TABLE IF NOT EXISTS congestion_rotation_cuts (
            token TEXT PRIMARY KEY,
            attempts INTEGER NOT NULL,
            last_attempt_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS congestion_dry_run_requests (
            request_id TEXT PRIMARY KEY,
            machine_id TEXT NOT NULL,
            guild_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            plan TEXT NOT NULL,
            priority INTEGER NOT NULL,
            would_wait INTEGER NOT NULL,
            reason TEXT NOT NULL,
            observed_connections INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS congestion_dry_run_time
            ON congestion_dry_run_requests(created_at);
    """)


def read(store):
    with store.connect() as db:
        row = db.execute("SELECT revision,policy_json FROM congestion_policy WHERE singleton=1").fetchone()
    if row is None:
        return {"revision": 0, "policy": json.loads(json.dumps(DEFAULT_POLICY))}
    return {"revision": row["revision"], "policy": validate_policy(json.loads(row["policy_json"]))}


def update(store, policy, *, expected_revision: int, actor_id: str):
    validated = validate_policy(policy)
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError("設定リビジョンが不正です。")
    if not str(actor_id).isdigit():
        raise ValueError("変更者IDが不正です。")
    with store.connect(write=True) as db:
        row = db.execute("SELECT revision,policy_json FROM congestion_policy WHERE singleton=1").fetchone()
        revision = row["revision"] if row else 0
        if revision != expected_revision:
            raise ValueError("設定が別の管理者に更新されました。画面を更新してください。")
        old_json = row["policy_json"] if row else json.dumps(DEFAULT_POLICY, sort_keys=True)
        new_json = json.dumps(validated, sort_keys=True, ensure_ascii=False)
        changed_at = int(time.time())
        db.execute("""INSERT INTO congestion_policy VALUES (1,?,?,?,?)
            ON CONFLICT(singleton) DO UPDATE SET revision=excluded.revision,
            policy_json=excluded.policy_json,updated_at=excluded.updated_at,
            updated_by=excluded.updated_by""",
            (revision + 1, new_json, changed_at, str(actor_id)))
        db.execute("INSERT INTO congestion_audit(revision,old_json,new_json,changed_at,actor_id) VALUES(?,?,?,?,?)",
                   (revision + 1, old_json, new_json, changed_at, str(actor_id)))
        if validated["mode"] != "ACTIVE" or validated["emergency_stop"] or not validated["queue_enabled"]:
            db.execute(
                "UPDATE congestion_waiters SET status='cancelled',lease_until=NULL,"
                "updated_at=?,cancel_reason='混雑管理停止' "
                "WHERE status IN ('pending','claimed')",
                (changed_at,),
            )
    return {"revision": revision + 1, "policy": validated}


def record_observation(db, machine_id, snapshot, observed_at):
    """Save state transitions only, never a per-frame or per-sample log."""
    if not isinstance(snapshot, dict):
        return
    mode, state, reason = (snapshot.get(key) for key in ("mode", "state", "reason"))
    if mode not in {"OFF", "MONITOR", "DRY_RUN", "ACTIVE", "UNKNOWN"}:
        return
    if state not in {"NORMAL", "BUSY", "CONGESTED", "CRITICAL", "DEGRADED", "UNKNOWN"}:
        return
    if not isinstance(reason, str) or not reason or len(reason) > 100:
        return
    revision = snapshot.get("revision")
    if revision is not None and (type(revision) is not int or revision < 0):
        return
    previous = db.execute(
        "SELECT mode,state,reason,policy_revision FROM congestion_history "
        "WHERE machine_id=? ORDER BY id DESC LIMIT 1", (machine_id,),
    ).fetchone()
    current = (mode, state, reason, revision)
    if previous is not None and tuple(previous) == current:
        return
    db.execute(
        "INSERT INTO congestion_history(machine_id,observed_at,mode,state,reason,policy_revision) "
        "VALUES(?,?,?,?,?,?)", (machine_id, int(observed_at), *current),
    )


def recent_history(store, machine_id=None, *, limit=30):
    if machine_id is not None and (not isinstance(machine_id, str) or not machine_id or len(machine_id) > 100):
        raise ValueError("号機IDが不正です。")
    limit = max(1, min(100, int(limit)))
    with store.connect() as db:
        rows = db.execute(
            "SELECT machine_id,observed_at,mode,state,reason,policy_revision FROM congestion_history "
            + ("WHERE machine_id=? " if machine_id is not None else "")
            + "ORDER BY id DESC LIMIT ?",
            (machine_id, limit) if machine_id is not None else (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def enqueue(store, *, guild_id: str, channel_id: str, user_id: str,
            machine_id: str, plan: str, now: int | None = None,
            ttl_seconds: int = 900) -> dict:
    """Register one active request per guild; return the existing request on retry."""
    for label, value in (("guild_id", guild_id), ("channel_id", channel_id),
                         ("user_id", user_id)):
        if not isinstance(value, str) or not value.isdigit():
            raise ValueError(f"{label} が不正です。")
    if not isinstance(machine_id, str) or not machine_id or len(machine_id) > 100:
        raise ValueError("号機IDが不正です。")
    if plan not in PLAN_LEVELS:
        raise ValueError("プランが不正です。")
    if type(ttl_seconds) is not int or not 60 <= ttl_seconds <= 86400:
        raise ValueError("待機期限が不正です。")
    now = int(time.time()) if now is None else now
    with store.connect(write=True) as db:
        _expire_waiters(db, now)
        existing = db.execute(
            "SELECT * FROM congestion_waiters WHERE guild_id=? AND status IN ('pending','claimed')",
            (guild_id,),
        ).fetchone()
        if existing:
            if (existing["channel_id"], existing["user_id"], existing["machine_id"]) != (channel_id, user_id, machine_id):
                raise ValueError("このサーバーには別の待機要求があります。先に取り消してください。")
            return dict(existing)
        policy_row = db.execute("SELECT policy_json FROM congestion_policy WHERE singleton=1").fetchone()
        policy = validate_policy(json.loads(policy_row[0])) if policy_row else validate_policy(DEFAULT_POLICY)
        priority = policy["plans"][plan]["priority"]
        request_id = uuid4().hex
        db.execute(
            "INSERT INTO congestion_waiters(request_id,guild_id,channel_id,user_id,machine_id,plan,priority,status,expires_at,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,'pending',?,?,?)",
            (request_id, guild_id, channel_id, user_id, machine_id, plan,
             priority, now + ttl_seconds, now, now),
        )
        return dict(db.execute("SELECT * FROM congestion_waiters WHERE request_id=?", (request_id,)).fetchone())


def _expire_waiters(db, now: int) -> None:
    db.execute("UPDATE congestion_waiters SET status='expired',lease_until=NULL,updated_at=?,cancel_reason='期限切れ' "
               "WHERE status IN ('pending','claimed') AND expires_at<=?", (now, now))
    db.execute("UPDATE congestion_waiters SET status='failed',lease_until=NULL,updated_at=?,cancel_reason='再試行上限' "
               "WHERE (status='pending' OR (status='claimed' AND lease_until<=?)) AND attempts>=3", (now, now))


def claim_next(store, *, machine_id: str, now: int | None = None,
               lease_seconds: int = 60) -> dict | None:
    """Atomically lease the highest-priority request for one instance."""
    if not isinstance(machine_id, str) or not machine_id or len(machine_id) > 100:
        raise ValueError("号機IDが不正です。")
    if type(lease_seconds) is not int or not 1 <= lease_seconds <= 300:
        raise ValueError("リース時間が不正です。")
    now = int(time.time()) if now is None else now
    with store.connect(write=True) as db:
        _expire_waiters(db, now)
        row = db.execute(
            "SELECT request_id FROM congestion_waiters WHERE machine_id=? AND "
            "(status='pending' OR (status='claimed' AND lease_until<=?)) "
            "ORDER BY priority DESC,created_at, rowid LIMIT 1", (machine_id, now),
        ).fetchone()
        if row is None:
            return None
        db.execute("UPDATE congestion_waiters SET status='claimed',attempts=attempts+1,"
                   "lease_until=?,updated_at=? WHERE request_id=?",
                   (now + lease_seconds, now, row[0]))
        return dict(db.execute("SELECT * FROM congestion_waiters WHERE request_id=?", (row[0],)).fetchone())


def finish_claim(store, request_id: str, *, machine_id: str, lease_until: int,
                 success: bool, now: int | None = None) -> bool:
    """A stale worker cannot finalize a newer worker's lease."""
    now = int(time.time()) if now is None else now
    with store.connect(write=True) as db:
        result = db.execute(
            "UPDATE congestion_waiters SET status=?,lease_until=NULL,updated_at=?,cancel_reason=? "
            "WHERE request_id=? AND machine_id=? AND status='claimed' AND lease_until=? AND lease_until>?",
            ("completed" if success else "pending", now, "" if success else "接続失敗",
             request_id, machine_id, lease_until, now),
        )
        if result.rowcount and not success:
            _expire_waiters(db, now)
        return result.rowcount == 1


def cancel_waiter(store, request_id: str, *, reason: str, now: int | None = None,
                  actor_id: str | None = None) -> bool:
    if not reason or len(reason) > 100:
        raise ValueError("取り消し理由が不正です。")
    if actor_id is not None and not actor_id.isdigit():
        raise ValueError("管理者IDが不正です。")
    now = int(time.time()) if now is None else now
    with store.connect(write=True) as db:
        result = db.execute(
            "UPDATE congestion_waiters SET status='cancelled',lease_until=NULL,updated_at=?,cancel_reason=? "
            "WHERE request_id=? AND status IN ('pending','claimed')",
            (now, reason, request_id),
        )
        if result.rowcount and actor_id is not None:
            db.execute(
                "INSERT INTO congestion_waiter_admin_audit(request_id,actor_id,changed_at,action) "
                "VALUES(?,?,?,'cancel')", (request_id, actor_id, now),
            )
        return result.rowcount == 1


def list_waiters(store, *, limit: int = 25) -> list[dict]:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("表示件数が不正です。")
    with store.connect() as db:
        rows = db.execute(
            "SELECT request_id,guild_id,channel_id,user_id,machine_id,plan,priority,"
            "status,created_at FROM congestion_waiters WHERE status IN ('pending','claimed') "
            "ORDER BY machine_id,priority DESC,created_at LIMIT ?", (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def waiter_status(store, request_id: str, *, guild_id: str) -> dict | None:
    """Return a request's current state and its changeable, plan-aware rank."""
    if not request_id or not guild_id.isdigit():
        raise ValueError("待機要求の指定が不正です。")
    with store.connect() as db:
        row = db.execute(
            "SELECT * FROM congestion_waiters WHERE request_id=? AND guild_id=?",
            (request_id, guild_id),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        if result["status"] not in {"pending", "claimed"}:
            result["position"] = None
            return result
        ahead = db.execute(
            "SELECT COUNT(*) FROM congestion_waiters WHERE machine_id=? "
            "AND status IN ('pending','claimed') AND (priority>? OR "
            "(priority=? AND (created_at<? OR (created_at=? AND rowid<"
            "(SELECT rowid FROM congestion_waiters WHERE request_id=?)))))",
            (result["machine_id"], result["priority"], result["priority"],
             result["created_at"], result["created_at"], request_id),
        ).fetchone()[0]
        result["position"] = ahead + 1
        return result


def waiter_for_user(store, *, machine_id: str, guild_id: str, user_id: str) -> dict | None:
    if not machine_id or not guild_id.isdigit() or not user_id.isdigit():
        raise ValueError("待機要求の指定が不正です。")
    with store.connect() as db:
        row = db.execute(
            "SELECT request_id FROM congestion_waiters WHERE machine_id=? AND guild_id=? "
            "AND user_id=? AND status IN ('pending','claimed')",
            (machine_id, guild_id, user_id),
        ).fetchone()
    return waiter_status(store, row["request_id"], guild_id=guild_id) if row else None


def active_waiter_counts(store, *, machine_id: str) -> dict:
    if not machine_id or len(machine_id) > 100:
        raise ValueError("号機IDが不正です。")
    with store.connect() as db:
        rows = db.execute(
            "SELECT plan,COUNT(*) AS count FROM congestion_waiters "
            "WHERE machine_id=? AND status IN ('pending','claimed') GROUP BY plan",
            (machine_id,),
        ).fetchall()
    by_plan = {row["plan"]: row["count"] for row in rows}
    return {"total": sum(by_plan.values()), "by_plan": by_plan}


def refresh_waiter_plan(store, request_id: str, *, guild_id: str, plan: str) -> dict | None:
    """Update priority without resetting the original first-come timestamp."""
    if not request_id or not guild_id.isdigit() or plan not in PLAN_LEVELS:
        raise ValueError("待機要求またはプランが不正です。")
    with store.connect(write=True) as db:
        policy_row = db.execute("SELECT policy_json FROM congestion_policy WHERE singleton=1").fetchone()
        policy = validate_policy(json.loads(policy_row[0])) if policy_row else validate_policy(DEFAULT_POLICY)
        priority = policy["plans"][plan]["priority"]
        db.execute(
            "UPDATE congestion_waiters SET plan=?,priority=?,updated_at=? "
            "WHERE request_id=? AND guild_id=? AND status IN ('pending','claimed')",
            (plan, priority, int(time.time()), request_id, guild_id),
        )
        row = db.execute(
            "SELECT * FROM congestion_waiters WHERE request_id=? AND guild_id=?",
            (request_id, guild_id),
        ).fetchone()
        return dict(row) if row else None


def reserve_slot(store, *, guild_id: str, channel_id: str, machine_id: str,
                 request_id: str | None = None, now: int | None = None,
                 lease_seconds: int = 45, user_id: str | None = None,
                 plan: str | None = None) -> dict:
    """Reserve a slot atomically across bot instances before opening a VC connection.

    Connected rows require a short renewable lease. A caller must renew them while
    connected; an unknown/stale row is never silently treated as a free slot.
    """
    if not guild_id.isdigit() or not channel_id.isdigit() or not machine_id or len(machine_id) > 100:
        raise ValueError("接続枠の指定が不正です。")
    if type(lease_seconds) is not int or not 5 <= lease_seconds <= 300:
        raise ValueError("接続枠のリース時間が不正です。")
    if user_id is not None and (not user_id.isdigit() or plan not in PLAN_LEVELS):
        raise ValueError("接続者のプランが不正です。")
    if user_id is None and plan is not None:
        raise ValueError("接続者の指定が不正です。")
    now = int(time.time()) if now is None else now
    with store.connect(write=True) as db:
        _expire_waiters(db, now)
        row = db.execute("SELECT * FROM congestion_slots WHERE machine_id=? AND guild_id=?",
                         (machine_id, guild_id)).fetchone()
        if row and row["expires_at"] > now:
            if row["channel_id"] == channel_id and row["request_id"] == request_id:
                return {"admitted": True, "token": row["token"],
                        "expires_at": row["expires_at"], "reused": True}
            raise ValueError("このサーバーの接続枠は既に確保されています。")
        db.execute("DELETE FROM congestion_slots WHERE expires_at<=?", (now,))
        policy_row = db.execute("SELECT policy_json FROM congestion_policy WHERE singleton=1").fetchone()
        policy = validate_policy(json.loads(policy_row[0])) if policy_row else validate_policy(DEFAULT_POLICY)
        if policy["mode"] != "ACTIVE" or policy["emergency_stop"]:
            raise ValueError("接続枠の制御は有効ではありません。")
        expected_instances = tuple(policy["instances"])
        if expected_instances:
            for instance in expected_instances:
                heartbeat = db.execute(
                    "SELECT observed_at FROM congestion_instance_heartbeats WHERE machine_id=?",
                    (instance,),
                ).fetchone()
                if heartbeat is None or now - heartbeat["observed_at"] > 30:
                    return {"admitted": False, "reason": "instance_unavailable"}
        if request_id is not None:
            own = db.execute(
                "SELECT 1 FROM congestion_waiters WHERE request_id=? AND guild_id=? "
                "AND channel_id=? AND machine_id=? AND user_id=? AND status='pending'",
                (request_id, guild_id, channel_id, machine_id, user_id),
            ).fetchone()
            if own is None:
                return {"admitted": False, "reason": "invalid_waiter"}
        if policy["queue_enabled"]:
            next_waiter = db.execute(
                "SELECT request_id FROM congestion_waiters WHERE machine_id=? AND "
                "(status='pending' OR (status='claimed' AND lease_until<=?)) "
                "ORDER BY priority DESC,created_at,rowid LIMIT 1", (machine_id, now),
            ).fetchone()
            if next_waiter is not None:
                if request_id != next_waiter["request_id"]:
                    return {"admitted": False, "reason": "queue_ahead"}
        global_limits = policy["global"]
        local_limits = policy["instances"].get(machine_id) or global_limits
        if local_limits["safety_limit"] is None:
            raise ValueError("この号機の安全上限が未設定です。")
        global_count = db.execute("SELECT COUNT(*) FROM congestion_slots").fetchone()[0]
        local_count = db.execute("SELECT COUNT(*) FROM congestion_slots WHERE machine_id=?", (machine_id,)).fetchone()[0]
        if global_count >= global_limits["safety_limit"] or local_count >= local_limits["safety_limit"]:
            return {"admitted": False, "reason": "safety_limit"}
        if global_count >= global_limits["operational_limit"] or local_count >= local_limits["operational_limit"]:
            return {"admitted": False, "reason": "operational_limit"}
        token = uuid4().hex
        db.execute("INSERT INTO congestion_slots VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   (guild_id, machine_id, channel_id, token, request_id,
                    user_id, plan, None, "reserved", now + lease_seconds, now))
        if request_id is not None:
            db.execute(
                "UPDATE congestion_waiters SET status='claimed',attempts=attempts+1,"
                "lease_until=?,updated_at=? WHERE request_id=? AND status='pending'",
                (now + lease_seconds, now, request_id),
            )
        return {"admitted": True, "token": token, "expires_at": now + lease_seconds}


def renew_slot(store, *, guild_id: str, token: str, connected: bool,
               now: int | None = None, lease_seconds: int = 45) -> bool:
    if not guild_id.isdigit() or not token or type(connected) is not bool:
        raise ValueError("接続枠の更新が不正です。")
    if type(lease_seconds) is not int or not 5 <= lease_seconds <= 300:
        raise ValueError("接続枠のリース時間が不正です。")
    now = int(time.time()) if now is None else now
    with store.connect(write=True) as db:
        result = db.execute(
            "UPDATE congestion_slots SET status=?,connected_at=CASE WHEN ? THEN "
            "COALESCE(connected_at,?) ELSE connected_at END,expires_at=?,updated_at=? "
            "WHERE guild_id=? AND token=? AND expires_at>?",
            ("connected" if connected else "reserved", int(connected), now,
             now + lease_seconds, now,
             guild_id, token, now),
        )
        return result.rowcount == 1


def release_slot(store, *, guild_id: str, token: str) -> bool:
    if not guild_id.isdigit() or not token:
        raise ValueError("接続枠の解放が不正です。")
    with store.connect(write=True) as db:
        return db.execute("DELETE FROM congestion_slots WHERE guild_id=? AND token=?",
                          (guild_id, token)).rowcount == 1


def sync_instance(store, *, machine_id: str, connections: list[dict],
                  now: int | None = None, lease_seconds: int = 45,
                  state: str = "UNKNOWN") -> dict:
    """Reconcile the bot's actual Discord voice clients with the slot ledger."""
    if not isinstance(machine_id, str) or not machine_id or len(machine_id) > 100:
        raise ValueError("号機IDが不正です。")
    if not isinstance(connections, list) or len(connections) > 10000:
        raise ValueError("接続一覧が不正です。")
    if state not in {"NORMAL", "BUSY", "CONGESTED", "CRITICAL", "DEGRADED", "UNKNOWN"}:
        raise ValueError("混雑状態が不正です。")
    normalized = {}
    for entry in connections:
        if not isinstance(entry, dict):
            raise ValueError("接続一覧が不正です。")
        guild_id, channel_id = str(entry.get("guild_id", "")), str(entry.get("channel_id", ""))
        if not guild_id.isdigit() or not channel_id.isdigit() or guild_id in normalized:
            raise ValueError("接続一覧に不正または重複した項目があります。")
        plan = entry.get("plan")
        user_id = entry.get("user_id")
        if plan is not None and plan not in PLAN_LEVELS:
            raise ValueError("接続一覧のプランが不正です。")
        if user_id is not None and not str(user_id).isdigit():
            raise ValueError("接続一覧のユーザーIDが不正です。")
        normalized[guild_id] = (channel_id, str(user_id) if user_id is not None else None, plan)
    now = int(time.time()) if now is None else now
    with store.connect(write=True) as db:
        previous = db.execute(
            "SELECT state,state_since FROM congestion_instance_heartbeats WHERE machine_id=?",
            (machine_id,),
        ).fetchone()
        state_since = previous["state_since"] if previous and previous["state"] == state else now
        db.execute(
            "INSERT INTO congestion_instance_heartbeats VALUES(?,?,?,?) ON CONFLICT(machine_id) "
            "DO UPDATE SET observed_at=excluded.observed_at,state=excluded.state,"
            "state_since=excluded.state_since", (machine_id, now, state, state_since),
        )
        active = {}
        sessions = {}
        for guild_id, (channel_id, user_id, plan) in normalized.items():
            row = db.execute(
                "SELECT token,user_id,plan FROM congestion_slots WHERE machine_id=? AND guild_id=?",
                (machine_id, guild_id),
            ).fetchone()
            token = row["token"] if row else uuid4().hex
            db.execute(
                "INSERT INTO congestion_slots(guild_id,machine_id,channel_id,token,request_id,user_id,plan,connected_at,status,expires_at,updated_at) "
                "VALUES(?,?,?,?,NULL,?,?,?,'connected',?,?) ON CONFLICT(machine_id,guild_id) "
                "DO UPDATE SET channel_id=excluded.channel_id,status='connected',"
                "connected_at=COALESCE(congestion_slots.connected_at,excluded.connected_at),"
                "plan=CASE WHEN congestion_slots.user_id=excluded.user_id AND excluded.plan IS NOT NULL "
                "THEN excluded.plan ELSE congestion_slots.plan END,"
                "expires_at=excluded.expires_at,updated_at=excluded.updated_at",
                (guild_id, machine_id, channel_id, token, user_id, plan, now,
                 now + lease_seconds, now),
            )
            active[guild_id] = token
            current = db.execute(
                "SELECT user_id,plan,connected_at FROM congestion_slots WHERE machine_id=? AND guild_id=?",
                (machine_id, guild_id),
            ).fetchone()
            sessions[guild_id] = dict(current)
        if normalized:
            placeholders = ",".join("?" for _ in normalized)
            db.execute(
                f"DELETE FROM congestion_slots WHERE machine_id=? AND status='connected' "
                f"AND guild_id NOT IN ({placeholders})",
                (machine_id, *normalized),
            )
        else:
            db.execute("DELETE FROM congestion_slots WHERE machine_id=? AND status='connected'",
                       (machine_id,))
        return {"tokens": active, "sessions": sessions, "observed_at": now}


def simulate_request(store, *, machine_id: str, guild_id: str, user_id: str,
                     plan: str, now: int | None = None) -> dict:
    """Record a hypothetical admission decision without reserving or delaying VC."""
    if (not machine_id or len(machine_id) > 100 or not guild_id.isdigit()
            or not user_id.isdigit() or plan not in PLAN_LEVELS):
        raise ValueError("模擬接続要求が不正です。")
    now = int(time.time()) if now is None else now
    with store.connect(write=True) as db:
        policy_row = db.execute("SELECT policy_json FROM congestion_policy WHERE singleton=1").fetchone()
        policy = validate_policy(json.loads(policy_row[0])) if policy_row else validate_policy(DEFAULT_POLICY)
        if policy["mode"] != "DRY_RUN" or policy["emergency_stop"]:
            raise ValueError("DRY_RUNは無効です。")
        db.execute("DELETE FROM congestion_dry_run_requests WHERE created_at<?", (now - 30 * 86400,))
        local_count = db.execute(
            "SELECT COUNT(*) FROM congestion_slots WHERE machine_id=? AND status='connected' AND expires_at>?",
            (machine_id, now),
        ).fetchone()[0]
        global_count = db.execute(
            "SELECT COUNT(*) FROM congestion_slots WHERE status='connected' AND expires_at>?",
            (now,),
        ).fetchone()[0]
        local = policy["instances"].get(machine_id) or policy["global"]
        global_limit = policy["global"]["queue_connections"]
        local_limit = local["queue_connections"]
        if global_limit is None or local_limit is None:
            would_wait, reason = False, "thresholds_unconfigured"
        elif global_count >= global_limit or local_count >= local_limit:
            would_wait, reason = True, "queue_threshold_reached"
        else:
            would_wait, reason = False, "capacity_available"
        request_id = uuid4().hex
        db.execute(
            "INSERT INTO congestion_dry_run_requests VALUES(?,?,?,?,?,?,?,?,?,?)",
            (request_id, machine_id, guild_id, user_id, plan,
             policy["plans"][plan]["priority"], int(would_wait), reason, local_count, now),
        )
        return {"request_id": request_id, "would_wait": would_wait,
                "reason": reason, "observed_connections": local_count,
                "virtual": True}


def dry_run_stats(store, *, since: int | None = None) -> dict:
    since = int(time.time()) - 7 * 86400 if since is None else since
    with store.connect() as db:
        rows = db.execute(
            "SELECT machine_id,plan,COUNT(*) AS requests,SUM(would_wait) AS would_wait "
            "FROM congestion_dry_run_requests WHERE created_at>=? "
            "GROUP BY machine_id,plan ORDER BY machine_id,plan", (since,),
        ).fetchall()
    return {"virtual": True, "since": since, "groups": [dict(row) for row in rows]}


def list_instances(store) -> list[dict]:
    with store.connect() as db:
        rows = db.execute(
            "SELECT machine_id,observed_at,state FROM congestion_instance_heartbeats "
            "ORDER BY machine_id LIMIT 25",
        ).fetchall()
    return [dict(row) for row in rows]


def rotation_actions(store, *, machine_id: str, now: int | None = None) -> list[dict]:
    """Compute bounded, notice-first rotation actions without disconnecting anyone."""
    now = int(time.time()) if now is None else now
    with store.connect(write=True) as db:
        policy_row = db.execute("SELECT policy_json FROM congestion_policy WHERE singleton=1").fetchone()
        policy = validate_policy(json.loads(policy_row[0])) if policy_row else validate_policy(DEFAULT_POLICY)
        heartbeat = db.execute(
            "SELECT observed_at,state,state_since FROM congestion_instance_heartbeats WHERE machine_id=?",
            (machine_id,),
        ).fetchone()
        _expire_waiters(db, now)
        waiting = db.execute(
            "SELECT COUNT(*) FROM congestion_waiters WHERE machine_id=? AND status IN ('pending','claimed')",
            (machine_id,),
        ).fetchone()[0]
        eligible = (policy["mode"] == "ACTIVE" and not policy["emergency_stop"]
                    and policy["queue_enabled"] and policy["time_limits_enabled"] and waiting > 0
                    and heartbeat is not None and now - heartbeat["observed_at"] <= 30
                    and heartbeat["state"] in {"CONGESTED", "CRITICAL"})
        if not eligible:
            canceled = db.execute(
                "SELECT r.token,r.guild_id,s.user_id FROM congestion_rotation_sessions r "
                "JOIN congestion_slots s ON s.token=r.token "
                "WHERE r.machine_id=? AND s.user_id IS NOT NULL AND EXISTS "
                "(SELECT 1 FROM congestion_rotation_notices n WHERE n.token=r.token "
                "AND n.delivered_at IS NOT NULL)",
                (machine_id,),
            ).fetchall()
            db.execute("DELETE FROM congestion_rotation_sessions WHERE machine_id=?", (machine_id,))
            return [dict(action="cancel", **dict(row)) for row in canceled]
        slots = db.execute(
            "SELECT token,guild_id,user_id,plan,connected_at FROM congestion_slots "
            "WHERE machine_id=? AND status='connected' AND expires_at>? "
            "AND user_id IS NOT NULL AND connected_at IS NOT NULL", (machine_id, now),
        ).fetchall()
        actions = []
        for slot in slots:
            minutes = policy["plans"].get(slot["plan"], {}).get("session_minutes")
            if minutes is None:
                continue
            row = db.execute(
                "SELECT plan,deadline_at,state_since FROM congestion_rotation_sessions WHERE token=?",
                (slot["token"],),
            ).fetchone()
            if (row is None or row["state_since"] != heartbeat["state_since"]
                    or row["plan"] != slot["plan"]):
                db.execute("DELETE FROM congestion_rotation_notices WHERE token=?", (slot["token"],))
                db.execute("DELETE FROM congestion_rotation_cuts WHERE token=?", (slot["token"],))
                deadline = max(slot["connected_at"], heartbeat["state_since"]) + minutes * 60
                deadline = max(deadline, now + max(policy["notification_minutes"]) * 60)
                db.execute(
                    "INSERT INTO congestion_rotation_sessions VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(token) DO UPDATE SET deadline_at=excluded.deadline_at,"
                    "state_since=excluded.state_since,plan=excluded.plan",
                    (slot["token"], machine_id, slot["guild_id"], slot["plan"], deadline,
                     heartbeat["state_since"]),
                )
            else:
                deadline = row["deadline_at"]
            missing_notice = False
            for notice_minutes in policy["notification_minutes"]:
                notice = db.execute(
                    "SELECT attempted_at,delivered_at FROM congestion_rotation_notices "
                    "WHERE token=? AND minutes=?",
                    (slot["token"], notice_minutes),
                ).fetchone()
                if notice is not None and notice["delivered_at"] is not None:
                    continue
                missing_notice = True
                if deadline - now > notice_minutes * 60:
                    break
                if notice is not None and now - notice["attempted_at"] < 300:
                    break
                if deadline - now < notice_minutes * 60:
                    deadline = now + notice_minutes * 60
                    db.execute("UPDATE congestion_rotation_sessions SET deadline_at=? WHERE token=?",
                               (deadline, slot["token"]))
                actions.append({"action": "notify", "token": slot["token"],
                                "guild_id": slot["guild_id"], "user_id": slot["user_id"],
                                "minutes": notice_minutes, "deadline_at": deadline})
                break
            if not missing_notice and now >= deadline:
                cut = db.execute(
                    "SELECT attempts,last_attempt_at FROM congestion_rotation_cuts WHERE token=?",
                    (slot["token"],),
                ).fetchone()
                if cut is None or (cut["attempts"] < 3 and now - cut["last_attempt_at"] >= 60):
                    actions.append({"action": "disconnect", "token": slot["token"],
                                    "guild_id": slot["guild_id"], "user_id": slot["user_id"],
                                    "deadline_at": deadline})
        return actions


def record_rotation_notice(store, *, token: str, minutes: int, delivered: bool,
                           now: int | None = None) -> None:
    if not token or type(minutes) is not int or minutes < 1 or type(delivered) is not bool:
        raise ValueError("通知結果が不正です。")
    now = int(time.time()) if now is None else now
    with store.connect(write=True) as db:
        db.execute(
            "INSERT INTO congestion_rotation_notices VALUES(?,?,?,?) "
            "ON CONFLICT(token,minutes) DO UPDATE SET attempted_at=excluded.attempted_at,"
            "delivered_at=COALESCE(congestion_rotation_notices.delivered_at,excluded.delivered_at)",
            (token, minutes, now, now if delivered else None),
        )


def authorize_rotation_cut(store, *, token: str, machine_id: str,
                           now: int | None = None) -> bool:
    if not token or not machine_id:
        raise ValueError("交代対象が不正です。")
    now = int(time.time()) if now is None else now
    with store.connect(write=True) as db:
        policy_row = db.execute("SELECT policy_json FROM congestion_policy WHERE singleton=1").fetchone()
        policy = validate_policy(json.loads(policy_row[0])) if policy_row else validate_policy(DEFAULT_POLICY)
        if (policy["mode"] != "ACTIVE" or policy["emergency_stop"]
                or not policy["queue_enabled"] or not policy["time_limits_enabled"]):
            return False
        heartbeat = db.execute(
            "SELECT state,observed_at,state_since FROM congestion_instance_heartbeats WHERE machine_id=?",
            (machine_id,),
        ).fetchone()
        if (heartbeat is None or now - heartbeat["observed_at"] > 30
                or heartbeat["state"] not in {"CONGESTED", "CRITICAL"}):
            return False
        _expire_waiters(db, now)
        if not db.execute(
            "SELECT 1 FROM congestion_waiters WHERE machine_id=? AND status IN ('pending','claimed') LIMIT 1",
            (machine_id,),
        ).fetchone():
            return False
        slot = db.execute(
            "SELECT 1 FROM congestion_slots WHERE token=? AND machine_id=? "
            "AND status='connected' AND expires_at>?",
            (token, machine_id, now),
        ).fetchone()
        session = db.execute(
            "SELECT deadline_at,state_since FROM congestion_rotation_sessions WHERE token=? AND machine_id=?",
            (token, machine_id),
        ).fetchone()
        if (slot is None or session is None or session["deadline_at"] > now
                or session["state_since"] != heartbeat["state_since"]):
            return False
        for minutes in policy["notification_minutes"]:
            notice = db.execute(
                "SELECT delivered_at FROM congestion_rotation_notices WHERE token=? AND minutes=?",
                (token, minutes),
            ).fetchone()
            if notice is None or notice["delivered_at"] is None:
                return False
        old_cut = db.execute(
            "SELECT attempts,last_attempt_at FROM congestion_rotation_cuts WHERE token=?",
            (token,),
        ).fetchone()
        if old_cut is not None and (old_cut["attempts"] >= 3 or now - old_cut["last_attempt_at"] < 60):
            return False
        db.execute(
            "INSERT INTO congestion_rotation_cuts VALUES(?,1,?) "
            "ON CONFLICT(token) DO UPDATE SET attempts=attempts+1,last_attempt_at=excluded.last_attempt_at",
            (token, now),
        )
        return True
