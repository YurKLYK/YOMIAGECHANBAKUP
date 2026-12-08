"""Admin-issued plan grants, independent of Stripe subscription records."""

import sqlite3
import time
from pathlib import Path

from src.db_core import transaction
from src.plan_access import PLAN_LEVELS


class FreePlanGrants:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with transaction(self.path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS free_plan_grants (
                user_id TEXT PRIMARY KEY, plan TEXT NOT NULL, expires_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL, updated_by TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS free_plan_grant_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL,
                action TEXT NOT NULL, old_plan TEXT, old_expires_at INTEGER,
                new_plan TEXT, new_expires_at INTEGER, actor_id TEXT NOT NULL,
                created_at INTEGER NOT NULL)""")
        self._active = {}
        self._refreshed_at = 0.0
        self.refresh()

    def refresh(self):
        now = int(time.time())
        with sqlite3.connect(self.path) as db:
            self._active = {
                user_id: (plan, expiry)
                for user_id, plan, expiry in db.execute(
                    "SELECT user_id,plan,expires_at FROM free_plan_grants WHERE expires_at>?", (now,)
                )
            }
        self._refreshed_at = time.monotonic()

    def active_plan(self, user_id):
        if time.monotonic() - self._refreshed_at >= 10:
            self.refresh()
        entry = self._active.get(str(user_id))
        return entry[0] if entry and entry[1] > time.time() else None

    def inspect(self, user_id):
        with sqlite3.connect(self.path) as db:
            row = db.execute(
                "SELECT plan,expires_at,updated_by FROM free_plan_grants WHERE user_id=?",
                (str(user_id),),
            ).fetchone()
        return row if row and row[1] > time.time() else None

    def change(self, action, user_id, actor_id, *, plan=None, days=None):
        user_id, actor_id = str(user_id).strip(), str(actor_id).strip()
        if not user_id.isdecimal() or int(user_id) <= 0 or not actor_id.isdecimal():
            raise ValueError("DiscordユーザーIDを数字で入力してください。")
        if action not in {"grant", "extend", "revoke"}:
            raise ValueError("操作が不正です。")
        if action == "grant" and plan not in PLAN_LEVELS.keys() - {"free"}:
            raise ValueError("プランは light / premium / rich から選んでください。")
        if action in {"grant", "extend"} and (not isinstance(days, int) or not 1 <= days <= 36500):
            raise ValueError("期間は1～36500日で指定してください。")
        now = int(time.time())
        with transaction(self.path, immediate=True) as db:
            old = db.execute(
                "SELECT plan,expires_at FROM free_plan_grants WHERE user_id=?", (user_id,)
            ).fetchone()
            active = old if old and old[1] > now else None
            if action == "extend" and active is None:
                raise ValueError("有効な無料付与がありません。先に付与してください。")
            if action == "revoke" and active is None:
                raise ValueError("取り消す有効な無料付与がありません。")
            if action == "revoke":
                db.execute("DELETE FROM free_plan_grants WHERE user_id=?", (user_id,))
                new_plan, expiry = None, None
            else:
                new_plan = plan if action == "grant" else active[0]
                expiry = (now if action == "grant" else active[1]) + days * 86400
                db.execute("""INSERT INTO free_plan_grants VALUES(?,?,?,?,?)
                    ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan,
                    expires_at=excluded.expires_at,updated_at=excluded.updated_at,
                    updated_by=excluded.updated_by""", (user_id, new_plan, expiry, now, actor_id))
            db.execute("""INSERT INTO free_plan_grant_history
                (user_id,action,old_plan,old_expires_at,new_plan,new_expires_at,actor_id,created_at)
                VALUES(?,?,?,?,?,?,?,?)""", (
                user_id, action, old[0] if old else None, old[1] if old else None,
                new_plan, expiry, actor_id, now,
            ))
        self.refresh()
        return self.inspect(user_id)
