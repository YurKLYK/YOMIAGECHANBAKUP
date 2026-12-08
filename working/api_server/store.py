from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from . import performance as performance_stats
from . import congestion


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()
        with self.connect(write=True) as db:
            performance_stats.initialize(db)
            congestion.initialize(db)

    @contextmanager
    def connect(self, *, write: bool = False):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.commit()
        except BaseException:
            if write:
                db.rollback()
            raise
        finally:
            db.close()

    def initialize(self):
        with self.connect(write=True) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS bot_heartbeats (
                    application_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    synced_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_free_grants (
                    application_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    plan TEXT NOT NULL,
                    expires_at INTEGER NOT NULL,
                    PRIMARY KEY(application_id,user_id)
                );
                CREATE INDEX IF NOT EXISTS bot_free_grants_user_idx ON bot_free_grants(user_id,expires_at);
                CREATE TABLE IF NOT EXISTS oauth_states (
                    state_hash TEXT PRIMARY KEY,
                    expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    session_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    user_json TEXT NOT NULL,
                    access_token_cipher TEXT NOT NULL,
                    refresh_token_cipher TEXT NOT NULL,
                    token_expires_at INTEGER NOT NULL,
                    csrf_hash TEXT NOT NULL,
                    expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS commands (
                    id TEXT PRIMARY KEY,
                    guild_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending','processing','applied','failed')),
                    lease_until INTEGER,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    message TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS commands_claim_idx ON commands(status, lease_until, created_at);
                CREATE TABLE IF NOT EXISTS dashboard_snapshot (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    payload_json TEXT NOT NULL,
                    synced_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS performance_samples (
                    machine_id TEXT NOT NULL,
                    recorded_at INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY(machine_id, recorded_at)
                );
                CREATE INDEX IF NOT EXISTS performance_samples_time_idx ON performance_samples(recorded_at);
                CREATE TABLE IF NOT EXISTS bot_nonces (
                    nonce TEXT PRIMARY KEY,
                    expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS site_visitors (
                    visitor_hash TEXT PRIMARY KEY,
                    visitor_number INTEGER NOT NULL UNIQUE,
                    first_seen_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS site_metrics (
                    name TEXT PRIMARY KEY,
                    value INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS stripe_events (
                    event_id TEXT PRIMARY KEY,
                    event_created INTEGER NOT NULL,
                    processed_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS billing_subscriptions (
                    subscription_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    customer_id TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('plan','boost')),
                    plan TEXT NOT NULL,
                    status TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    period_end INTEGER NOT NULL,
                    event_created INTEGER NOT NULL,
                    event_id TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS billing_user_idx ON billing_subscriptions(user_id);
                CREATE TABLE IF NOT EXISTS billing_customers (
                    customer_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS legacy_supporters (
                    user_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS lottery_records (
                    user_id TEXT PRIMARY KEY,
                    record_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS boost_assignments (
                    user_id TEXT NOT NULL,
                    guild_id TEXT NOT NULL,
                    assigned_at INTEGER NOT NULL,
                    PRIMARY KEY(user_id,guild_id)
                );
                CREATE TABLE IF NOT EXISTS topgg_votes (
                    user_id TEXT PRIMARY KEY,
                    vote_id TEXT NOT NULL,
                    expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rate_limits (
                    rate_key TEXT NOT NULL,
                    bucket INTEGER NOT NULL,
                    hits INTEGER NOT NULL,
                    PRIMARY KEY(rate_key,bucket)
                );
                CREATE TABLE IF NOT EXISTS assets (
                    asset_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    guild_id TEXT NOT NULL,
                    purpose TEXT NOT NULL,
                    extension TEXT NOT NULL,
                    byte_count INTEGER NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ccfolia_identities (
                    key_hash TEXT PRIMARY KEY,
                    guild_id TEXT NOT NULL,
                    status_json TEXT NOT NULL,
                    synced_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ccfolia_events (
                    id TEXT PRIMARY KEY,
                    guild_id TEXT NOT NULL,
                    key_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending','processing','applied','failed')),
                    result TEXT NOT NULL DEFAULT '',
                    lease_until INTEGER,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ccfolia_events_claim_idx
                    ON ccfolia_events(status, lease_until, created_at);
            """)
        os.chmod(self.path, 0o600)

    def save_oauth_state(self, state_hash: str, expires_at: int):
        with self.connect(write=True) as db:
            db.execute("DELETE FROM oauth_states WHERE expires_at<?", (int(time.time()),))
            db.execute("INSERT INTO oauth_states VALUES (?,?)", (state_hash, expires_at))

    def consume_oauth_state(self, state_hash: str) -> bool:
        with self.connect(write=True) as db:
            row = db.execute("SELECT expires_at FROM oauth_states WHERE state_hash=?", (state_hash,)).fetchone()
            db.execute("DELETE FROM oauth_states WHERE state_hash=?", (state_hash,))
            return row is not None and row[0] >= int(time.time())

    def save_session(self, *, session_hash: str, user_id: str, user: dict,
                     access_cipher: str, refresh_cipher: str, token_expires_at: int,
                     csrf_hash: str, expires_at: int):
        with self.connect(write=True) as db:
            db.execute("DELETE FROM sessions WHERE expires_at<?", (int(time.time()),))
            db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?)", (
                session_hash, user_id, json.dumps(user, ensure_ascii=False),
                access_cipher, refresh_cipher, token_expires_at, csrf_hash, expires_at,
            ))

    def get_session(self, session_hash: str):
        with self.connect() as db:
            row = db.execute("SELECT * FROM sessions WHERE session_hash=? AND expires_at>=?", (session_hash, int(time.time()))).fetchone()
            return dict(row) if row else None

    def update_tokens(self, session_hash: str, access_cipher: str, refresh_cipher: str, expires_at: int):
        with self.connect(write=True) as db:
            db.execute("UPDATE sessions SET access_token_cipher=?, refresh_token_cipher=?, token_expires_at=? WHERE session_hash=?",
                       (access_cipher, refresh_cipher, expires_at, session_hash))

    def delete_session(self, session_hash: str):
        with self.connect(write=True) as db:
            db.execute("DELETE FROM sessions WHERE session_hash=?", (session_hash,))

    def register_visitor(self, visitor_hash: str) -> int:
        with self.connect(write=True) as db:
            old = db.execute("SELECT visitor_number FROM site_visitors WHERE visitor_hash=?", (visitor_hash,)).fetchone()
            if old:
                return int(old[0])
            row = db.execute("SELECT value FROM site_metrics WHERE name='visitors'").fetchone()
            number = int(row[0]) + 1 if row else 1
            db.execute("INSERT INTO site_visitors VALUES (?,?,?)", (visitor_hash, number, int(time.time())))
            db.execute("INSERT INTO site_metrics(name,value) VALUES ('visitors',?) ON CONFLICT(name) DO UPDATE SET value=excluded.value", (number,))
            return number

    def visitor_total(self) -> int:
        with self.connect() as db:
            row = db.execute("SELECT value FROM site_metrics WHERE name='visitors'").fetchone()
            return int(row[0]) if row else 0

    def stripe_event_seen(self, event_id: str) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM stripe_events WHERE event_id=?", (event_id,)).fetchone() is not None

    def consume_rate(self, rate_key: str, *, limit: int, window_seconds: int) -> bool:
        bucket = int(time.time()) // window_seconds
        with self.connect(write=True) as db:
            db.execute("DELETE FROM rate_limits WHERE bucket<?", (bucket - 2,))
            row = db.execute("SELECT hits FROM rate_limits WHERE rate_key=? AND bucket=?",
                             (rate_key, bucket)).fetchone()
            if row and int(row[0]) >= limit:
                return False
            db.execute("INSERT INTO rate_limits VALUES (?,?,1) ON CONFLICT(rate_key,bucket) DO UPDATE SET hits=hits+1",
                       (rate_key, bucket))
            return True

    def register_asset(self, asset_id: str, owner_user_id: str, guild_id: str,
                       purpose: str, extension: str, byte_count: int):
        with self.connect(write=True) as db:
            db.execute("INSERT INTO assets VALUES (?,?,?,?,?,?,?)",
                       (asset_id, owner_user_id, guild_id, purpose, extension,
                        byte_count, int(time.time())))

    def get_asset(self, asset_id: str):
        with self.connect() as db:
            row = db.execute("SELECT * FROM assets WHERE asset_id=?", (asset_id,)).fetchone()
            return dict(row) if row else None

    def consume_bot_nonce(self, nonce: str, expires_at: int) -> bool:
        with self.connect(write=True) as db:
            db.execute("DELETE FROM bot_nonces WHERE expires_at<?", (int(time.time()),))
            try:
                db.execute("INSERT INTO bot_nonces VALUES (?,?)", (nonce, expires_at))
                return True
            except sqlite3.IntegrityError:
                return False

    def enqueue(self, guild_id: str, action: str, payload: dict) -> str:
        now = int(time.time())
        command_id = uuid4().hex[:24]
        with self.connect(write=True) as db:
            count = db.execute("SELECT COUNT(*) FROM commands WHERE status IN ('pending','processing')").fetchone()[0]
            if count >= 1000:
                raise RuntimeError("setting queue full")
            db.execute("INSERT INTO commands(id,guild_id,action,payload_json,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                       (command_id, guild_id, action, json.dumps(payload, ensure_ascii=False), 'pending', now, now))
        return command_id

    def claim(self, limit: int = 30) -> list[dict]:
        now = int(time.time())
        with self.connect(write=True) as db:
            db.execute("UPDATE commands SET status='failed', message='Timed out', updated_at=?,lease_until=NULL WHERE status IN ('pending','processing') AND created_at<?",
                       (now, now - 3600))
            rows = db.execute("SELECT * FROM commands WHERE status='pending' OR (status='processing' AND lease_until<=?) ORDER BY created_at,rowid LIMIT ?", (now, limit)).fetchall()
            for row in rows:
                db.execute("UPDATE commands SET status='processing',lease_until=?,updated_at=? WHERE id=?", (now + 300, now, row['id']))
            result = []
            for row in rows:
                command = json.loads(row['payload_json'])
                command.update(id=row['id'], guild_id=row['guild_id'], action=row['action'], created_at=row['created_at'])
                result.append(command)
            return result

    def ack(self, command_id: str, success: bool, message: str) -> bool:
        now = int(time.time())
        with self.connect(write=True) as db:
            row = db.execute("SELECT status FROM commands WHERE id=?", (command_id,)).fetchone()
            if row is None:
                return False
            if row['status'] in {'applied', 'failed'}:
                return True
            db.execute("UPDATE commands SET status=?,message=?,lease_until=NULL,updated_at=? WHERE id=?",
                       ('applied' if success else 'failed', message[:300], now, command_id))
            return True

    def get_command(self, command_id: str):
        with self.connect() as db:
            row = db.execute("SELECT id,guild_id,action,payload_json,status,created_at,updated_at,message FROM commands WHERE id=?", (command_id,)).fetchone()
            if not row:
                return None
            result = dict(row)
            result["requester_id"] = str(json.loads(result.pop("payload_json")).get("requester_id", ""))
            return result

    def put_snapshot(self, snapshot: dict):
        now = int(time.time())
        with self.connect(write=True) as db:
            db.execute("INSERT INTO dashboard_snapshot VALUES (1,?,?) ON CONFLICT(singleton) DO UPDATE SET payload_json=excluded.payload_json,synced_at=excluded.synced_at",
                       (json.dumps(snapshot, ensure_ascii=False), now))
            performance = snapshot.get("performance")
            performance_stats.safe_ingest(db, performance, now)
            db.execute("DELETE FROM ccfolia_identities")
            for guild in snapshot.get("guilds", []):
                identity = guild.get("ccfolia_status") or {}
                key_hash = identity.get("key_hash")
                guild_id = str(guild.get("id", ""))
                if (not isinstance(key_hash, str) or len(key_hash) != 64
                        or any(char not in "0123456789abcdef" for char in key_hash)
                        or not guild_id.isdecimal()):
                    continue
                public = {key: value for key, value in identity.items() if key != "key_hash"}
                public["server_name"] = str(guild.get("name", ""))[:100]
                public["voice_channel_name"] = guild.get("ccfolia_voice_channel_name")
                channels = guild.get("channels") or []
                public["log_channel_name"] = next(
                    (channel.get("name") for channel in channels
                     if str(channel.get("id")) == str(identity.get("log_channel_id"))), None)
                db.execute("INSERT OR REPLACE INTO ccfolia_identities VALUES (?,?,?,?)",
                           (key_hash, guild_id, json.dumps(public, ensure_ascii=False), now))

    def performance_history(self, *, seconds: int = 86400, machine_id: str | None = None) -> list[dict]:
        cutoff = int(time.time()) - max(3600, min(seconds, 31 * 86400))
        with self.connect() as db:
            if machine_id:
                rows = db.execute("SELECT machine_id,recorded_at,payload_json FROM performance_samples WHERE machine_id=? AND recorded_at>=? ORDER BY recorded_at", (machine_id, cutoff)).fetchall()
            else:
                rows = db.execute("SELECT machine_id,recorded_at,payload_json FROM performance_samples WHERE recorded_at>=? ORDER BY recorded_at", (cutoff,)).fetchall()
        return [{"machine_id": row["machine_id"], "recorded_at": row["recorded_at"], **json.loads(row["payload_json"])} for row in rows]

    def performance_peak_voice_connections(self) -> int | None:
        """Largest observed VC count in persisted weekly rollups."""
        with self.connect() as db:
            row = db.execute(
                "SELECT MAX(json_extract(payload_json, '$.metrics.\"bot.voice_connections\".max')) "
                "FROM performance_rollups WHERE resolution=604800"
            ).fetchone()
        return row[0] if row else None

    def performance_current(self):
        with self.connect() as db:
            rows = db.execute("SELECT payload_json,synced_at FROM dashboard_snapshot UNION ALL SELECT payload_json,synced_at FROM bot_heartbeats").fetchall()
        current = {}
        for row in rows:
            value = json.loads(row[0]).get("performance")
            if isinstance(value, dict) and value.get("available") and isinstance(value.get("machine_id"), str):
                previous = current.get(value["machine_id"])
                if previous is None or previous["received_at"] < row[1]:
                    current[value["machine_id"]] = {**value, "received_at": row[1]}
        return list(current.values())

    def performance_machines(self):
        with self.connect() as db:
            rows = db.execute("SELECT machine_id FROM performance_cursors WHERE machine_id!='__fleet__' ORDER BY machine_id").fetchall()
        return [{"machine_id": row[0]} for row in rows]

    def ccfolia_identity(self, key_hash: str):
        with self.connect() as db:
            row = db.execute("SELECT guild_id,status_json,synced_at FROM ccfolia_identities WHERE key_hash=?",
                             (key_hash,)).fetchone()
        if row is None:
            return None
        return {"guild_id": row["guild_id"], "status": json.loads(row["status_json"]),
                "synced_at": row["synced_at"]}

    def has_snapshot(self) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM dashboard_snapshot WHERE singleton=1").fetchone() is not None

    def enqueue_ccfolia(self, guild_id: str, key_hash: str, payload: dict,
                        event_id: str | None) -> tuple[str, bool]:
        import hashlib
        event_key = (hashlib.sha256((guild_id + ":" + event_id).encode()).hexdigest()
                     if event_id is not None else uuid4().hex)
        now = int(time.time())
        with self.connect(write=True) as db:
            db.execute("DELETE FROM ccfolia_events WHERE status IN ('applied','failed') AND updated_at<?",
                       (now - 8 * 86400,))
            existing = db.execute("SELECT id FROM ccfolia_events WHERE id=?", (event_key,)).fetchone()
            if existing:
                return event_key, False
            count = db.execute("SELECT COUNT(*) FROM ccfolia_events WHERE status IN ('pending','processing')").fetchone()[0]
            if count >= 1000:
                raise RuntimeError("CCFOLIA queue full")
            db.execute("INSERT INTO ccfolia_events(id,guild_id,key_hash,payload_json,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                       (event_key, guild_id, key_hash, json.dumps(payload, ensure_ascii=False), "pending", now, now))
        return event_key, True

    def claim_ccfolia(self, limit: int = 30) -> list[dict]:
        now = int(time.time())
        with self.connect(write=True) as db:
            db.execute("UPDATE ccfolia_events SET status='failed',result='expired',lease_until=NULL,updated_at=? WHERE status IN ('pending','processing') AND created_at<?",
                       (now, now - 3600))
            rows = db.execute("SELECT * FROM ccfolia_events WHERE status='pending' OR (status='processing' AND lease_until<=?) ORDER BY created_at,rowid LIMIT ?",
                              (now, limit)).fetchall()
            for row in rows:
                db.execute("UPDATE ccfolia_events SET status='processing',lease_until=?,updated_at=? WHERE id=?",
                           (now + 300, now, row["id"]))
            return [{**json.loads(row["payload_json"]), "id": row["id"],
                     "guild_id": row["guild_id"], "key_hash": row["key_hash"]}
                    for row in rows]

    def ack_ccfolia(self, event_id: str, result: str) -> bool:
        now = int(time.time())
        with self.connect(write=True) as db:
            row = db.execute("SELECT status FROM ccfolia_events WHERE id=?", (event_id,)).fetchone()
            if row is None:
                return False
            if row["status"] in {"applied", "failed"}:
                return True
            db.execute("UPDATE ccfolia_events SET status=?,result=?,lease_until=NULL,updated_at=? WHERE id=?",
                       ("applied" if result in {"queued", "queued_and_logged", "logged"} else "failed",
                        result[:100], now, event_id))
            return True

    def get_snapshot(self):
        with self.connect() as db:
            row = db.execute("SELECT payload_json,synced_at FROM dashboard_snapshot WHERE singleton=1").fetchone()
            if not row:
                return None
            value = json.loads(row['payload_json'])
            value['synced_at'] = row['synced_at']
            return value


    def put_bot_heartbeat(self, application_id, status):
        with self.connect(write=True) as db:
            db.execute("INSERT INTO bot_heartbeats VALUES(?,?,?) "
                       "ON CONFLICT(application_id) DO UPDATE SET payload_json=excluded.payload_json,synced_at=excluded.synced_at",
                       (application_id, json.dumps(status), int(time.time())))
            performance = status.get("performance")
            performance_stats.safe_ingest(db, performance)

    def replace_free_grants(self, application_id, grants):
        now = int(time.time())
        validated = []
        for grant in grants:
            user_id = str(grant.get("user_id", ""))
            plan = str(grant.get("plan", ""))
            expires_at = grant.get("expires_at")
            if (not user_id.isdecimal() or plan not in {"light", "premium", "rich"}
                    or not isinstance(expires_at, int) or expires_at <= now):
                raise ValueError("Invalid free plan grant")
            validated.append((application_id, user_id, plan, expires_at))
        with self.connect(write=True) as db:
            db.execute("DELETE FROM bot_free_grants WHERE application_id=?", (application_id,))
            db.executemany("INSERT INTO bot_free_grants VALUES(?,?,?,?)", validated)

    def get_active_free_grant(self, user_id):
        with self.connect() as db:
            rows = db.execute(
                "SELECT plan,expires_at FROM bot_free_grants WHERE user_id=? AND expires_at>?",
                (str(user_id), int(time.time())),
            ).fetchall()
        levels = {"light": 1, "premium": 2, "rich": 3}
        return max(rows, key=lambda row: levels.get(row["plan"], 0), default=None)

    def get_bot_heartbeat(self, application_id):
        with self.connect() as db:
            row = db.execute("SELECT payload_json,synced_at FROM bot_heartbeats WHERE application_id=?", (application_id,)).fetchone()
            return {"bot_status": json.loads(row["payload_json"]), "synced_at": row["synced_at"]} if row else None
