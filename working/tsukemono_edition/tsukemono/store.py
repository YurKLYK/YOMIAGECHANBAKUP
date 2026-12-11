"""SQLite persistence for Tsukemono settings/stats (beta-dedicated DB).

New tables only; existing production tables are never touched. The caller
chooses the DB path (beta VM must use its own file, spec section 8).
"""
from __future__ import annotations

import json
import sqlite3
import threading

from .settings import DuckingSettings
from .stats import CorrectionStats

_DDL = """
CREATE TABLE IF NOT EXISTS tsukemono_settings (
    guild_id INTEGER PRIMARY KEY,
    settings_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tsukemono_stats (
    guild_id INTEGER NOT NULL,
    bot_id INTEGER NOT NULL,
    stats_json TEXT NOT NULL,
    PRIMARY KEY (guild_id, bot_id)
);
"""


class TsukemonoStore:
    def __init__(self, path: str):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        with self._lock:
            self._conn.executescript(_DDL)
            self._conn.commit()

    def load_settings(self, guild_id: int) -> DuckingSettings:
        with self._lock:
            row = self._conn.execute(
                "SELECT settings_json FROM tsukemono_settings WHERE guild_id=?",
                (int(guild_id),)).fetchone()
        if row is None:
            return DuckingSettings()
        return DuckingSettings.from_dict(json.loads(row[0]))

    def save_settings(self, guild_id: int, settings: DuckingSettings) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO tsukemono_settings(guild_id, settings_json) VALUES(?,?) "
                "ON CONFLICT(guild_id) DO UPDATE SET settings_json=excluded.settings_json",
                (int(guild_id), json.dumps(settings.to_dict())))
            self._conn.commit()

    def load_stats(self, guild_id: int, bot_id: int) -> CorrectionStats:
        with self._lock:
            row = self._conn.execute(
                "SELECT stats_json FROM tsukemono_stats WHERE guild_id=? AND bot_id=?",
                (int(guild_id), int(bot_id))).fetchone()
        if row is None:
            return CorrectionStats()
        return CorrectionStats.from_dict(json.loads(row[0]))

    def save_stats(self, guild_id: int, bot_id: int, stats: CorrectionStats) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO tsukemono_stats(guild_id, bot_id, stats_json) VALUES(?,?,?) "
                "ON CONFLICT(guild_id, bot_id) DO UPDATE SET stats_json=excluded.stats_json",
                (int(guild_id), int(bot_id), json.dumps(stats.to_dict())))
            self._conn.commit()

    def reset_stats(self, guild_id: int, bot_id: int | None = None) -> None:
        with self._lock:
            if bot_id is None:
                self._conn.execute(
                    "DELETE FROM tsukemono_stats WHERE guild_id=?", (int(guild_id),))
            else:
                self._conn.execute(
                    "DELETE FROM tsukemono_stats WHERE guild_id=? AND bot_id=?",
                    (int(guild_id), int(bot_id)))
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
