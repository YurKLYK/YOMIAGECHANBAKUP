import json
import os
import sqlite3
import threading
import time
import sys
from collections import OrderedDict
from urllib.parse import urlparse

from .paths import DB_PATH
from .db_core import connect as connect_database
from .menu_button_config import validate_layout
from .system_message_format import legacy_member_notice_template
from .pronunciation_dictionary import common_entries


_LOCK = threading.Lock()
_DB_PATH = DB_PATH
_DEFAULT_MIX_MUSIC_VOLUME = 0.7
_DEFAULT_MIX_SPEECH_VOLUME = 1.0
_DEFAULT_MIX_DUCKING_VOLUME = 0.25
_DICTIONARY_CACHE = OrderedDict()
_DICTIONARY_CACHE_LIMIT = 512
_DICTIONARY_CACHE_MAX_BYTES = 8 * 1024 * 1024
_DICTIONARY_CACHE_TTL = 300.0


def get_user_menu_buttons(user_id):
    """Return a validated personal menu layout, or None for the default."""
    row = _fetch_one(
        "SELECT layout_json FROM user_menu_buttons WHERE user_id=?",
        (int(user_id),),
    )
    if row is None:
        return None
    try:
        return validate_layout(json.loads(row[0]))
    except (ValueError, TypeError):
        return None


def set_user_menu_buttons(user_id, layout):
    layout = validate_layout(layout)
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO user_menu_buttons(user_id,layout_json) VALUES(?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET layout_json=excluded.layout_json",
                (int(user_id), json.dumps(layout)),
            )
            conn.commit()
        finally:
            conn.close()


def reset_user_menu_buttons(user_id):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("DELETE FROM user_menu_buttons WHERE user_id=?", (int(user_id),))
            conn.commit()
        finally:
            conn.close()


def get_radio_station(guild_id):
    """Return persistent station metadata, creating sensible defaults lazily."""
    with _LOCK:
        conn = _connect()
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM radio_stations WHERE guild_id=?", (guild_id,)
            ).fetchone()
            if row is None:
                return {
                    "guild_id": int(guild_id), "name": "", "description": "",
                    "genre": "", "vc_volume": 1.0, "music_volume": 0.2,
                    "speech_volume": 0.8, "se_volume": 0.7,
                    "quality_mode": "auto",
                    "listener_quality_mode": "station",
                    "owner_id": 0,
                    "forum_thread_id": None,
                }
            return dict(row)
        finally:
            conn.close()


def set_radio_station(guild_id, *, name, description="", genre="", owner_id=None):
    name = str(name).strip()[:80]
    if not name:
        raise ValueError("局名を入力してください。")
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO radio_stations(guild_id,name,description,genre,owner_id)
                VALUES(?,?,?,?,?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    name=excluded.name,
                    description=excluded.description,
                    genre=excluded.genre,
                    owner_id=CASE WHEN excluded.owner_id>0
                        THEN excluded.owner_id ELSE radio_stations.owner_id END
                """,
                (
                    int(guild_id), name, str(description).strip()[:200],
                    str(genre).strip()[:40], int(owner_id or 0),
                ),
            )
            conn.commit()
        finally:
            conn.close()


def set_radio_volumes(guild_id, **volumes):
    allowed = {"vc_volume", "music_volume", "speech_volume", "se_volume"}
    values = {key: max(0.0, min(2.0, float(value))) for key, value in volumes.items() if key in allowed}
    if not values:
        return
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO radio_stations(guild_id,name) VALUES(?,?)",
                (int(guild_id), "Radio"),
            )
            assignments = ",".join(f"{key}=?" for key in values)
            conn.execute(
                f"UPDATE radio_stations SET {assignments} WHERE guild_id=?",
                (*values.values(), int(guild_id)),
            )
            conn.commit()
        finally:
            conn.close()


_RADIO_QUALITY_MODES = frozenset({"auto", "high", "radio", "retro", "broadcast", "am", "fm", "sw"})


def _set_radio_quality(guild_id, column, mode):
    if column not in {"quality_mode", "listener_quality_mode"}:
        raise ValueError("ラジオ音質の指定が不正です。")
    mode = str(mode).strip().lower()
    allowed = (
        (_RADIO_QUALITY_MODES - {"auto"}) | {"station"}
        if column == "listener_quality_mode" else _RADIO_QUALITY_MODES
    )
    if mode not in allowed:
        raise ValueError("受信音質の指定が不正です。" if column == "listener_quality_mode" else "ラジオ音質の指定が不正です。")
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO radio_stations(guild_id,name) VALUES(?,?)",
                (int(guild_id), "Radio"),
            )
            conn.execute(
                f"UPDATE radio_stations SET {column}=? WHERE guild_id=?",
                (mode, int(guild_id)),
            )
            conn.commit()
        finally:
            conn.close()


def set_radio_quality_mode(guild_id, mode):
    _set_radio_quality(guild_id, "quality_mode", mode)


def set_radio_listener_quality_mode(guild_id, mode):
    _set_radio_quality(guild_id, "listener_quality_mode", mode)


def _validate_playlist_radio_url(playlist_url):
    parsed = urlparse(playlist_url)
    host = (parsed.hostname or "").lower().rstrip(".")
    is_youtube = (
        parsed.scheme.lower() in {"http", "https"}
        and (
            host == "youtu.be"
            or host == "youtube.com"
            or host.endswith(".youtube.com")
        )
    )
    if not is_youtube:
        raise ValueError(
            "局名とYouTubeの曲URLまたはプレイリストURLを入力してください。"
        )


def update_playlist_radio_url(station_id, owner_id, playlist_url):
    playlist_url = str(playlist_url).strip()
    if len(playlist_url) > 1000:
        raise ValueError("URLは1000文字以内で入力してください。")
    _validate_playlist_radio_url(playlist_url)
    with _LOCK:
        conn = _connect()
        try:
            cursor = conn.execute(
                "UPDATE playlist_radio_stations SET playlist_url=?, link_broken=0 WHERE id=? AND owner_id=?",
                (playlist_url, int(station_id), int(owner_id)),
            )
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def update_playlist_radio_details(station_id, owner_id, *, name=None, description=None, genre=None):
    fields = []
    values = []
    if name is not None:
        name = str(name).strip()[:80]
        if not name:
            raise ValueError("局名を入力してください。")
        fields.append("name=?")
        values.append(name)
    if description is not None:
        fields.append("description=?")
        values.append(str(description).strip()[:200])
    if genre is not None:
        fields.append("genre=?")
        values.append(str(genre).strip()[:40])
    if not fields:
        return False
    with _LOCK:
        conn = _connect()
        try:
            cursor = conn.execute(
                f"UPDATE playlist_radio_stations SET {', '.join(fields)} WHERE id=? AND owner_id=?",
                (*values, int(station_id), int(owner_id)),
            )
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def create_playlist_radio(guild_id, owner_id, name, playlist_url, description="", genre="音楽"):
    name = str(name).strip()[:80]
    playlist_url = str(playlist_url).strip()[:1000]
    _validate_playlist_radio_url(playlist_url)
    if not name:
        raise ValueError("局名を入力してください。")
    with _LOCK:
        conn = _connect()
        try:
            cursor = conn.execute(
                "INSERT INTO playlist_radio_stations(guild_id,owner_id,name,description,genre,playlist_url) VALUES(?,?,?,?,?,?)",
                (int(guild_id), int(owner_id), name, str(description).strip()[:200], str(genre).strip()[:40], playlist_url),
            )
            conn.commit()
            return int(cursor.lastrowid)
        finally:
            conn.close()


def mark_playlist_radio_link_broken(station_id, playlist_url):
    """Ignore a stale failure if the creator already changed the URL."""
    with _LOCK:
        conn = _connect()
        try:
            cursor = conn.execute(
                "UPDATE playlist_radio_stations SET link_broken=1 WHERE id=? AND playlist_url=?",
                (int(station_id), str(playlist_url)),
            )
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def list_playlist_radios(owner_id=None, *, enabled_only=False):
    clauses, params = [], []
    if owner_id is not None:
        clauses.append("owner_id=?")
        params.append(int(owner_id))
    if enabled_only:
        clauses.append("enabled=1")
    query = "SELECT * FROM playlist_radio_stations"
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY id"
    with _LOCK:
        conn = _connect()
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(query, params)]
        finally:
            conn.close()


def delete_playlist_radio(station_id, owner_id=None):
    with _LOCK:
        conn = _connect()
        try:
            if owner_id is None:
                cursor = conn.execute(
                    "DELETE FROM playlist_radio_stations WHERE id=?",
                    (int(station_id),),
                )
            else:
                cursor = conn.execute(
                    "DELETE FROM playlist_radio_stations WHERE id=? AND owner_id=?",
                    (int(station_id), int(owner_id)),
                )
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def delete_radio_station(guild_id):
    with _LOCK:
        conn = _connect()
        try:
            cursor = conn.execute(
                "DELETE FROM radio_stations WHERE guild_id=?", (int(guild_id),)
            )
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def set_radio_forum_channel(guild_id, channel_id):
    _set_guild_setting(guild_id, "radio_forum_channel_id", int(channel_id) if channel_id else None)


def get_radio_forum_channel(guild_id):
    return _get_guild_value_setting(guild_id, "radio_forum_channel_id")


def list_radio_forum_guilds():
    conn = _connect()
    try:
        return [
            int(row[0])
            for row in conn.execute(
                "SELECT guild_id FROM guild_settings WHERE radio_forum_channel_id IS NOT NULL"
            )
        ]
    finally:
        conn.close()


def list_saved_radio_stations():
    conn = _connect()
    conn.row_factory = sqlite3.Row
    try:
        return [
            dict(row) for row in conn.execute(
                "SELECT * FROM radio_stations WHERE TRIM(name)<>'' ORDER BY guild_id"
            )
        ]
    finally:
        conn.close()


def get_radio_forum_thread(guild_id, station_key):
    row = _fetch_one(
        "SELECT thread_id FROM radio_forum_threads "
        "WHERE target_guild_id=? AND station_key=?",
        (int(guild_id), str(station_key)),
    )
    return int(row[0]) if row else None


def set_radio_forum_thread_mapping(guild_id, station_key, thread_id):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO radio_forum_threads(target_guild_id,station_key,thread_id) "
                "VALUES(?,?,?) ON CONFLICT(target_guild_id,station_key) DO UPDATE SET "
                "thread_id=excluded.thread_id",
                (int(guild_id), str(station_key), int(thread_id)),
            )
            conn.commit()
        finally:
            conn.close()


def find_radio_forum_thread(thread_id):
    conn = _connect()
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT target_guild_id,station_key,thread_id FROM radio_forum_threads "
            "WHERE thread_id=?",
            (int(thread_id),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def list_radio_forum_threads(station_key):
    conn = _connect()
    conn.row_factory = sqlite3.Row
    try:
        return [
            dict(row) for row in conn.execute(
                "SELECT target_guild_id,station_key,thread_id FROM radio_forum_threads "
                "WHERE station_key=? ORDER BY target_guild_id",
                (str(station_key),),
            )
        ]
    finally:
        conn.close()


def delete_radio_forum_thread_mapping(guild_id, station_key):
    with _LOCK:
        conn = _connect()
        try:
            cursor = conn.execute(
                "DELETE FROM radio_forum_threads "
                "WHERE target_guild_id=? AND station_key=?",
                (int(guild_id), str(station_key)),
            )
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def suppress_radio_forum_station(station_key):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO suppressed_radio_forum_stations(station_key) "
                "VALUES(?)",
                (str(station_key),),
            )
            conn.commit()
        finally:
            conn.close()


def is_radio_forum_station_suppressed(station_key):
    return _fetch_one(
        "SELECT 1 FROM suppressed_radio_forum_stations WHERE station_key=?",
        (str(station_key),),
    ) is not None


def set_radio_forum_thread(station_id, thread_id, *, playlist=False):
    table = "playlist_radio_stations" if playlist else "radio_stations"
    key = "id" if playlist else "guild_id"
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                f"SELECT guild_id FROM {table} WHERE {key}=?",
                (int(station_id),),
            ).fetchone()
            conn.execute(
                f"UPDATE {table} SET forum_thread_id=? WHERE {key}=?",
                (int(thread_id) if thread_id else None, int(station_id)),
            )
            if row and thread_id:
                station_key = (
                    f"playlist:{int(station_id)}" if playlist
                    else f"live:{int(station_id)}"
                )
                conn.execute(
                    "INSERT INTO radio_forum_threads(target_guild_id,station_key,thread_id) "
                    "VALUES(?,?,?) ON CONFLICT(target_guild_id,station_key) DO UPDATE SET "
                    "thread_id=excluded.thread_id",
                    (int(row[0]), station_key, int(thread_id)),
                )
            conn.commit()
        finally:
            conn.close()


def is_radio_forum_thread(thread_id):
    return find_radio_forum_thread(thread_id) is not None


def get_official_radio_forum_thread(guild_id):
    row = _fetch_one(
        "SELECT thread_id FROM official_radio_forum_threads WHERE guild_id=?",
        (int(guild_id),),
    )
    return row[0] if row else None


def set_official_radio_forum_thread(guild_id, thread_id):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO official_radio_forum_threads(guild_id,thread_id) VALUES(?,?) "
                "ON CONFLICT(guild_id) DO UPDATE SET thread_id=excluded.thread_id",
                (int(guild_id), int(thread_id)),
            )
            conn.execute(
                "INSERT INTO radio_forum_threads(target_guild_id,station_key,thread_id) "
                "VALUES(?, 'official', ?) ON CONFLICT(target_guild_id,station_key) "
                "DO UPDATE SET thread_id=excluded.thread_id",
                (int(guild_id), int(thread_id)),
            )
            conn.commit()
        finally:
            conn.close()


def _connect():
    if os.getenv("YOMIAGE_SHARED_SETTINGS_API", "").lower() in {"1", "true", "yes", "on"}:
        from .remote_db import RemoteConnection
        return RemoteConnection(
            os.environ["CONTROL_API_URL"], os.environ["CONTROL_API_SECRET"]
        )
    return connect_database(_DB_PATH)


def _fetch_one(query, params=()):
    conn = _connect()
    try:
        return conn.execute(query, params).fetchone()
    finally:
        conn.close()


def get_tts_runtime_settings(guild_id, user_id=None, default_speaker=2):
    """Fetch the settings needed for one synthesis using one DB connection."""

    guild_id = int(guild_id)
    conn = _connect()
    conn.row_factory = sqlite3.Row
    try:
        guild = conn.execute(
            "SELECT default_speaker,default_speed,default_pitch,tts_engine "
            "FROM guild_settings WHERE guild_id=?",
            (guild_id,),
        ).fetchone()
        speaker = int(guild["default_speaker"]) if guild else int(default_speaker)
        speed = float(guild["default_speed"]) if guild else 1.0
        pitch = int(guild["default_pitch"]) if guild else 0
        engine = str(guild["tts_engine"] or "voicevox") if guild else "voicevox"
        if user_id is not None:
            user = conn.execute(
                "SELECT speaker_override,speed_override,pitch_override "
                "FROM user_settings "
                "WHERE guild_id=? AND user_id=?",
                (guild_id, int(user_id)),
            ).fetchone()
            if user is not None:
                if user["speaker_override"] is not None:
                    speaker = int(user["speaker_override"])
                if user["speed_override"] is not None:
                    speed = float(user["speed_override"])
                if user["pitch_override"] is not None:
                    pitch = int(user["pitch_override"])
        return {
            "speaker": speaker,
            "speed": speed,
            "pitch": pitch,
            "engine": engine,
        }
    finally:
        conn.close()


def init_db():
    init_language_settings()
    with _LOCK:
        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("CREATE TABLE IF NOT EXISTS user_menu_buttons (user_id INTEGER PRIMARY KEY, layout_json TEXT NOT NULL)")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS user_settings (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    speaker INTEGER NOT NULL DEFAULT 2,
                    pitch INTEGER NOT NULL DEFAULT 0,
                    speed REAL NOT NULL DEFAULT 1.0,
                    PRIMARY KEY (guild_id, user_id)
                )
                """
            )
            # Existing installations may already have this table.  SQLite's
            # CREATE TABLE IF NOT EXISTS does not add newly introduced columns.
            columns = {
                row[1] for row in cur.execute("PRAGMA table_info(user_settings)")
            }
            if "speed" not in columns:
                cur.execute(
                    "ALTER TABLE user_settings ADD COLUMN speed REAL NOT NULL DEFAULT 1.0"
                )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS wav_triggers (
                    guild_id INTEGER NOT NULL,
                    trigger_text TEXT NOT NULL,
                    wav_path TEXT NOT NULL,
                    PRIMARY KEY (guild_id, trigger_text)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS guild_settings (
                    guild_id INTEGER NOT NULL PRIMARY KEY,
                    read_channel_id INTEGER,
                    autojoin INTEGER NOT NULL DEFAULT 0,
                    autojoin_mode TEXT NOT NULL DEFAULT 'voice',
                    autojoin_notification_channel_id INTEGER,
                    autojoin_notification_enabled INTEGER NOT NULL DEFAULT 1,
                    announcement_channel_id INTEGER,
                    maintenance_notifications_enabled INTEGER NOT NULL DEFAULT 1,
                    update_notifications_enabled INTEGER NOT NULL DEFAULT 1,
                    radio_start_notifications_enabled INTEGER NOT NULL DEFAULT 0,
                    radio_notification_channel_id INTEGER,
                    radio_forum_channel_id INTEGER,
                    trigger_role_id INTEGER,
                    default_speaker INTEGER NOT NULL DEFAULT 2,
                    default_pitch INTEGER NOT NULL DEFAULT 0,
                    default_speed REAL NOT NULL DEFAULT 1.0,
                    tts_engine TEXT NOT NULL DEFAULT 'voicevox',
                    voice_overlap_enabled INTEGER NOT NULL DEFAULT 0,
                    voice_message_enabled INTEGER NOT NULL DEFAULT 1,
                    read_bot_messages INTEGER NOT NULL DEFAULT 0,
                    read_webhook_messages INTEGER NOT NULL DEFAULT 0,
                    read_custom_emoji_names INTEGER NOT NULL DEFAULT 0,
                    bert_pronunciation_enabled INTEGER NOT NULL DEFAULT 0,
                    join_sound_path TEXT,
                    mix_music_volume REAL NOT NULL DEFAULT 0.7,
                    mix_speech_volume REAL NOT NULL DEFAULT 1.0,
                    mix_ducking_volume REAL NOT NULL DEFAULT 0.25,
                    mix_settings_configured INTEGER NOT NULL DEFAULT 0,
                    music_title_announce_enabled INTEGER NOT NULL DEFAULT 0,
                    music_search_count INTEGER NOT NULL DEFAULT 1,
                    voice_member_notice_template TEXT NOT NULL DEFAULT '{name}さんが{action}しました',
                    eew_enabled INTEGER NOT NULL DEFAULT 0,
                    eew_min_scale INTEGER NOT NULL DEFAULT 45,
                    hourly_chime_enabled INTEGER NOT NULL DEFAULT 1,
                    hourly_chime_message TEXT NOT NULL DEFAULT '読み上げちゃんが0時をお知らせします。',
                    hourly_chime_audio_path TEXT,
                    hourly_chime_schedule TEXT
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS autojoin_channel_settings (
                    guild_id INTEGER NOT NULL,
                    voice_channel_id INTEGER NOT NULL,
                    autojoin_enabled INTEGER,
                    notification_channel_id INTEGER,
                    notification_channel_override INTEGER NOT NULL DEFAULT 0,
                    message_notification_enabled INTEGER,
                    PRIMARY KEY (guild_id, voice_channel_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS system_message_templates (
                    guild_id INTEGER NOT NULL,
                    message_key TEXT NOT NULL,
                    template TEXT NOT NULL,
                    PRIMARY KEY (guild_id, message_key)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS muted_reading_users (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, user_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS pronunciation_feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    context TEXT NOT NULL,
                    surface TEXT NOT NULL,
                    predicted_reading TEXT NOT NULL,
                    selected_reading TEXT NOT NULL,
                    candidates_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                )
                """
            )
            guild_columns = {
                row[1] for row in cur.execute("PRAGMA table_info(guild_settings)")
            }
            mix_settings_configured_added = "mix_settings_configured" not in guild_columns
            if "autojoin" not in guild_columns:
                cur.execute(
                    "ALTER TABLE guild_settings ADD COLUMN autojoin INTEGER NOT NULL DEFAULT 0"
                )
            if "autojoin_mode" not in guild_columns:
                cur.execute("ALTER TABLE guild_settings ADD COLUMN autojoin_mode TEXT NOT NULL DEFAULT 'voice'")
            if "announcement_channel_id" not in guild_columns:
                cur.execute("ALTER TABLE guild_settings ADD COLUMN announcement_channel_id INTEGER")
            if "trigger_role_id" not in guild_columns:
                cur.execute("ALTER TABLE guild_settings ADD COLUMN trigger_role_id INTEGER")
            for column, definition in (
                ("default_speaker", "INTEGER NOT NULL DEFAULT 2"),
                ("default_pitch", "INTEGER NOT NULL DEFAULT 0"),
                ("default_speed", "REAL NOT NULL DEFAULT 1.0"),
                ("tts_engine", "TEXT NOT NULL DEFAULT 'voicevox'"),
                ("voice_overlap_enabled", "INTEGER NOT NULL DEFAULT 0"),
                ("voice_message_enabled", "INTEGER NOT NULL DEFAULT 1"),
                ("read_bot_messages", "INTEGER NOT NULL DEFAULT 0"),
                ("read_webhook_messages", "INTEGER NOT NULL DEFAULT 0"),
                ("read_custom_emoji_names", "INTEGER NOT NULL DEFAULT 0"),
                ("bert_pronunciation_enabled", "INTEGER NOT NULL DEFAULT 0"),
                ("join_sound_path", "TEXT"),
                ("mix_music_volume", "REAL NOT NULL DEFAULT 0.7"),
                ("mix_speech_volume", "REAL NOT NULL DEFAULT 1.0"),
                ("mix_ducking_volume", "REAL NOT NULL DEFAULT 0.25"),
                ("mix_settings_configured", "INTEGER NOT NULL DEFAULT 0"),
                ("music_title_announce_enabled", "INTEGER NOT NULL DEFAULT 0"),
                ("music_search_count", "INTEGER NOT NULL DEFAULT 1"),
                ("voice_member_notice_template", "TEXT NOT NULL DEFAULT '{name}さんが{action}しました'"),
                ("join_notice_enabled", "INTEGER NOT NULL DEFAULT 1"),
                ("maintenance_notifications_enabled", "INTEGER NOT NULL DEFAULT 1"),
                ("update_notifications_enabled", "INTEGER NOT NULL DEFAULT 1"),
                ("radio_start_notifications_enabled", "INTEGER NOT NULL DEFAULT 0"),
                ("radio_notification_channel_id", "INTEGER"),
                ("radio_forum_channel_id", "INTEGER"),
                ("eew_enabled", "INTEGER NOT NULL DEFAULT 0"),
                ("eew_min_scale", "INTEGER NOT NULL DEFAULT 45"),
                ("hourly_chime_enabled", "INTEGER NOT NULL DEFAULT 1"),
                ("hourly_chime_message", "TEXT NOT NULL DEFAULT '読み上げちゃんが0時をお知らせします。'"),
                ("hourly_chime_audio_path", "TEXT"),
                ("hourly_chime_schedule", "TEXT"),
                ("autojoin_notification_channel_id", "INTEGER"),
                ("autojoin_notification_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ):
                if column not in guild_columns:
                    cur.execute(f"ALTER TABLE guild_settings ADD COLUMN {column} {definition}")
            if mix_settings_configured_added:
                # Keep volumes that were actually customized before this marker
                # existed. Rows still carrying every old default should adopt the
                # new 70% initial music volume.
                cur.execute(
                    """
                    UPDATE guild_settings
                    SET mix_settings_configured=1
                    WHERE mix_music_volume != 1.0
                       OR mix_speech_volume != 1.0
                       OR mix_ducking_volume != 0.25
                    """
                )
            for column, definition, legacy in (
                ("speaker_override", "INTEGER", "speaker"),
                ("pitch_override", "INTEGER", "pitch"),
                ("speed_override", "REAL", "speed"),
            ):
                if column not in columns:
                    cur.execute(f"ALTER TABLE user_settings ADD COLUMN {column} {definition}")
                    cur.execute(
                        f"UPDATE user_settings SET {column}={legacy} WHERE {column} IS NULL"
                    )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS guild_dictionary (
                    guild_id INTEGER NOT NULL,
                    word TEXT NOT NULL,
                    reading TEXT NOT NULL,
                    PRIMARY KEY (guild_id, word)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS user_dictionary (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    word TEXT NOT NULL,
                    reading TEXT NOT NULL,
                    PRIMARY KEY (guild_id, user_id, word)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS global_dictionary (
                    word TEXT NOT NULL PRIMARY KEY,
                    reading TEXT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS global_dictionary_requests (
                    request_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    requester_id INTEGER NOT NULL,
                    word TEXT NOT NULL,
                    reading TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS music_playlists (
                    guild_id INTEGER NOT NULL,
                    playlist_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    PRIMARY KEY (guild_id, playlist_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS music_playlist_tracks (
                    guild_id INTEGER NOT NULL,
                    playlist_id TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    PRIMARY KEY (guild_id, playlist_id, position),
                    FOREIGN KEY (guild_id, playlist_id)
                        REFERENCES music_playlists(guild_id, playlist_id)
                        ON DELETE CASCADE
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS timers (
                    timer_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    channel_id INTEGER,
                    label TEXT NOT NULL,
                    expires_at INTEGER NOT NULL,
                    created_at INTEGER NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_state (
                    state_key TEXT NOT NULL PRIMARY KEY,
                    state_value TEXT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS radio_stations (
                    guild_id INTEGER NOT NULL PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    genre TEXT NOT NULL DEFAULT '',
                    vc_volume REAL NOT NULL DEFAULT 1.0,
                    music_volume REAL NOT NULL DEFAULT 0.2,
                    speech_volume REAL NOT NULL DEFAULT 0.8,
                    se_volume REAL NOT NULL DEFAULT 0.7,
                    quality_mode TEXT NOT NULL DEFAULT 'auto',
                    listener_quality_mode TEXT NOT NULL DEFAULT 'station'
                    ,owner_id INTEGER NOT NULL DEFAULT 0
                    ,forum_thread_id INTEGER
                )
                """
            )
            radio_columns = {
                row[1] for row in cur.execute("PRAGMA table_info(radio_stations)")
            }
            if "quality_mode" not in radio_columns:
                cur.execute(
                    "ALTER TABLE radio_stations ADD COLUMN "
                    "quality_mode TEXT NOT NULL DEFAULT 'auto'"
                )
            if "listener_quality_mode" not in radio_columns:
                cur.execute(
                    "ALTER TABLE radio_stations ADD COLUMN "
                    "listener_quality_mode TEXT NOT NULL DEFAULT 'station'"
                )
            if "forum_thread_id" not in radio_columns:
                cur.execute("ALTER TABLE radio_stations ADD COLUMN forum_thread_id INTEGER")
            if "owner_id" not in radio_columns:
                cur.execute(
                    "ALTER TABLE radio_stations ADD COLUMN "
                    "owner_id INTEGER NOT NULL DEFAULT 0"
                )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS playlist_radio_stations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    owner_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    genre TEXT NOT NULL DEFAULT '音楽',
                    playlist_url TEXT NOT NULL,
                    quality_mode TEXT NOT NULL DEFAULT 'radio',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    forum_thread_id INTEGER,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            playlist_radio_columns = {
                row[1] for row in cur.execute("PRAGMA table_info(playlist_radio_stations)")
            }
            if "link_broken" not in playlist_radio_columns:
                cur.execute(
                    "ALTER TABLE playlist_radio_stations ADD COLUMN link_broken INTEGER NOT NULL DEFAULT 0"
                )
            if "forum_thread_id" not in playlist_radio_columns:
                cur.execute(
                    "ALTER TABLE playlist_radio_stations ADD COLUMN forum_thread_id INTEGER"
                )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS official_radio_forum_threads (
                    guild_id INTEGER NOT NULL PRIMARY KEY,
                    thread_id INTEGER NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS radio_forum_threads (
                    target_guild_id INTEGER NOT NULL,
                    station_key TEXT NOT NULL,
                    thread_id INTEGER NOT NULL UNIQUE,
                    PRIMARY KEY (target_guild_id, station_key)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS suppressed_radio_forum_stations (
                    station_key TEXT NOT NULL PRIMARY KEY
                )
                """
            )
            cur.execute(
                """
                INSERT OR IGNORE INTO radio_forum_threads(target_guild_id,station_key,thread_id)
                SELECT guild_id,'live:' || guild_id,forum_thread_id
                FROM radio_stations WHERE forum_thread_id IS NOT NULL
                """
            )
            cur.execute(
                """
                INSERT OR IGNORE INTO radio_forum_threads(target_guild_id,station_key,thread_id)
                SELECT guild_id,'playlist:' || id,forum_thread_id
                FROM playlist_radio_stations WHERE forum_thread_id IS NOT NULL
                """
            )
            cur.execute(
                """
                INSERT OR IGNORE INTO radio_forum_threads(target_guild_id,station_key,thread_id)
                SELECT guild_id,'official',thread_id FROM official_radio_forum_threads
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS dashboard_command_results (
                    command_id TEXT NOT NULL PRIMARY KEY,
                    success INTEGER NOT NULL,
                    message TEXT NOT NULL,
                    completed_at INTEGER NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS guild_pinned_menus (
                    guild_id INTEGER NOT NULL PRIMARY KEY,
                    category_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    channel_name TEXT NOT NULL
                )
                """
            )
            cur.execute("""CREATE TABLE IF NOT EXISTS ambient_presets (
                guild_id INTEGER NOT NULL,
                owner_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                config_json TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (guild_id, owner_id, name)
            )""")
            cur.execute("""CREATE TABLE IF NOT EXISTS ccfolia_settings (
                guild_id INTEGER PRIMARY KEY,
                key_hash TEXT UNIQUE,
                enabled INTEGER NOT NULL DEFAULT 1,
                default_speaker_id INTEGER NOT NULL DEFAULT 2,
                log_channel_id INTEGER,
                owner_user_id INTEGER
            )""")
            ccfolia_columns = {
                row[1] for row in cur.execute("PRAGMA table_info(ccfolia_settings)")
            }
            if "log_channel_id" not in ccfolia_columns:
                cur.execute("ALTER TABLE ccfolia_settings ADD COLUMN log_channel_id INTEGER")
            if "owner_user_id" not in ccfolia_columns:
                cur.execute("ALTER TABLE ccfolia_settings ADD COLUMN owner_user_id INTEGER")
            cur.execute("""CREATE TABLE IF NOT EXISTS ccfolia_characters (
                guild_id INTEGER NOT NULL REFERENCES ccfolia_settings(guild_id) ON DELETE CASCADE,
                character_name TEXT NOT NULL,
                speaker_id INTEGER,
                PRIMARY KEY (guild_id, character_name)
            )""")
            cur.execute("""CREATE TABLE IF NOT EXISTS ccfolia_daily_usage (
                guild_id INTEGER NOT NULL,
                usage_date TEXT NOT NULL,
                used_milliseconds INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, usage_date)
            )""")
            _create_feedback_tables(cur)
            # Migrate rows that still contain the old untouched defaults. A
            # deliberately changed setting is left alone.
            cur.execute(
                """
                UPDATE guild_settings
                SET hourly_chime_enabled=1,
                    hourly_chime_message='読み上げちゃんが0時をお知らせします。',
                    hourly_chime_schedule='[{"time":"00:00","message":"読み上げちゃんが0時をお知らせします。","mode":"message"}]'
                WHERE hourly_chime_enabled=0
                  AND hourly_chime_message='ただいまの時刻をお知らせします。'
                  AND hourly_chime_audio_path IS NULL
                  AND hourly_chime_schedule IS NULL
                """
            )
            conn.commit()
        finally:
            conn.close()


def _create_feedback_tables(cursor):
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS feedback_reports (
            report_id INTEGER PRIMARY KEY AUTOINCREMENT,
            reporter_id INTEGER NOT NULL,
            guild_id INTEGER,
            channel_id INTEGER,
            category TEXT NOT NULL,
            subject TEXT NOT NULL,
            details TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new',
            admin_message_id INTEGER,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS feedback_replies (
            reply_id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_id INTEGER NOT NULL,
            admin_id INTEGER NOT NULL,
            message TEXT NOT NULL,
            delivered INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            FOREIGN KEY (report_id) REFERENCES feedback_reports(report_id)
        )
        """
    )
    reply_columns = {
        row[1] for row in cursor.execute("PRAGMA table_info(feedback_replies)")
    }
    if "sender_role" not in reply_columns:
        cursor.execute(
            "ALTER TABLE feedback_replies "
            "ADD COLUMN sender_role TEXT NOT NULL DEFAULT 'admin'"
        )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS feedback_blocked_users (
            reporter_id INTEGER PRIMARY KEY,
            blocked_by INTEGER NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL
        )
        """
    )


def init_feedback_schema():
    """Create feedback tables when the Cog is hot-loaded without a restart."""

    with _LOCK:
        conn = _connect()
        try:
            _create_feedback_tables(conn.cursor())
            conn.commit()
        finally:
            conn.close()


def create_feedback_report(reporter_id, guild_id, channel_id, category, subject, details):
    now = int(time.time())
    reporter_id = int(reporter_id)
    with _LOCK:
        conn = _connect()
        try:
            recent_minute = conn.execute(
                "SELECT COUNT(*) FROM feedback_reports "
                "WHERE reporter_id=? AND created_at>?",
                (reporter_id, now - 60),
            ).fetchone()[0]
            recent_hour = conn.execute(
                "SELECT COUNT(*) FROM feedback_reports "
                "WHERE reporter_id=? AND created_at>?",
                (reporter_id, now - 3600),
            ).fetchone()[0]
            if recent_minute >= 1 or recent_hour >= 5:
                raise ValueError(
                    "フィードバックの連続送信はできません。少し待ってからお試しください。"
                )
            cursor = conn.execute(
                """
                INSERT INTO feedback_reports(
                    reporter_id, guild_id, channel_id, category, subject,
                    details, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'new', ?, ?)
                """,
                (
                    reporter_id,
                    int(guild_id) if guild_id is not None else None,
                    int(channel_id) if channel_id is not None else None,
                    str(category),
                    str(subject),
                    str(details),
                    now,
                    now,
                ),
            )
            conn.commit()
            return int(cursor.lastrowid)
        finally:
            conn.close()


def set_feedback_delivery(report_id, status, admin_message_id=None):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                UPDATE feedback_reports
                SET status=?, admin_message_id=?, updated_at=?
                WHERE report_id=?
                """,
                (
                    str(status),
                    int(admin_message_id) if admin_message_id is not None else None,
                    int(time.time()),
                    int(report_id),
                ),
            )
            conn.commit()
        finally:
            conn.close()


def get_feedback_report(report_id):
    with _LOCK:
        conn = _connect()
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM feedback_reports WHERE report_id=?",
                (int(report_id),),
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()


def list_feedback_reports(*, closed=False, limit=20, offset=0):
    with _LOCK:
        conn = _connect()
        conn.row_factory = sqlite3.Row
        try:
            condition = "status='closed'" if closed else "status!='closed'"
            total = conn.execute(
                f"SELECT COUNT(*) FROM feedback_reports WHERE {condition}"
            ).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM feedback_reports WHERE {condition} "
                "ORDER BY updated_at DESC, report_id DESC LIMIT ? OFFSET ?",
                (max(1, min(int(limit), 100)), max(0, int(offset))),
            ).fetchall()
            return total, [dict(row) for row in rows]
        finally:
            conn.close()


def list_feedback_replies(report_id, *, limit=100, offset=0):
    with _LOCK:
        conn = _connect()
        conn.row_factory = sqlite3.Row
        try:
            total = conn.execute(
                "SELECT COUNT(*) FROM feedback_replies WHERE report_id=?",
                (int(report_id),),
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT * FROM feedback_replies WHERE report_id=? "
                "ORDER BY created_at, reply_id LIMIT ? OFFSET ?",
                (int(report_id), max(1, min(int(limit), 500)), max(0, int(offset))),
            ).fetchall()
            return total, [dict(row) for row in rows]
        finally:
            conn.close()


def list_feedback_reports_with_admin_messages(limit=100):
    with _LOCK:
        conn = _connect()
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                SELECT report_id, reporter_id, admin_message_id
                FROM feedback_reports
                WHERE admin_message_id IS NOT NULL
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (max(1, min(int(limit), 500)),),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()


def set_feedback_status(report_id, status):
    allowed = {
        "new",
        "delivered",
        "delivery_failed",
        "replied",
        "reply_failed",
        "user_replied",
        "closed",
    }
    if status not in allowed:
        raise ValueError("Invalid feedback status")
    with _LOCK:
        conn = _connect()
        try:
            cursor = conn.execute(
                "UPDATE feedback_reports SET status=?, updated_at=? WHERE report_id=?",
                (str(status), int(time.time()), int(report_id)),
            )
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def is_feedback_reporter_blocked(reporter_id):
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT 1 FROM feedback_blocked_users WHERE reporter_id=?",
                (int(reporter_id),),
            ).fetchone()
            return row is not None
        finally:
            conn.close()


def block_feedback_reporter(reporter_id, blocked_by, reason=""):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO feedback_blocked_users(
                    reporter_id, blocked_by, reason, created_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(reporter_id) DO UPDATE SET
                    blocked_by=excluded.blocked_by,
                    reason=excluded.reason,
                    created_at=excluded.created_at
                """,
                (
                    int(reporter_id),
                    int(blocked_by),
                    str(reason)[:500],
                    int(time.time()),
                ),
            )
            conn.commit()
        finally:
            conn.close()


def unblock_feedback_reporter(reporter_id):
    with _LOCK:
        conn = _connect()
        try:
            cursor = conn.execute(
                "DELETE FROM feedback_blocked_users WHERE reporter_id=?",
                (int(reporter_id),),
            )
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def record_feedback_reply(
    report_id,
    sender_id,
    message,
    delivered,
    sender_role="admin",
):
    if sender_role not in {"admin", "reporter"}:
        raise ValueError("Invalid feedback reply sender")
    now = int(time.time())
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO feedback_replies(
                    report_id, admin_id, message, delivered, created_at, sender_role
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    int(report_id),
                    int(sender_id),
                    str(message),
                    int(bool(delivered)),
                    now,
                    sender_role,
                ),
            )
            conn.execute(
                """
                UPDATE feedback_reports
                SET status=?, updated_at=?
                WHERE report_id=? AND status!='closed'
                """,
                (
                    (
                        ("user_replied" if delivered else "reply_failed")
                        if sender_role == "reporter"
                        else ("replied" if delivered else "reply_failed")
                    ),
                    now,
                    int(report_id),
                ),
            )
            conn.commit()
        finally:
            conn.close()


def create_timer(guild_id, user_id, channel_id, label, expires_at):
    with _LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "INSERT INTO timers(guild_id,user_id,channel_id,label,expires_at,created_at) VALUES (?,?,?,?,?,strftime('%s','now'))",
                (guild_id, user_id, channel_id, label, int(expires_at)),
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()


def list_timers(guild_id, user_id=None):
    conn = _connect()
    try:
        if user_id is None:
            rows = conn.execute(
                "SELECT timer_id,user_id,channel_id,label,expires_at FROM timers WHERE guild_id=? ORDER BY expires_at",
                (guild_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT timer_id,user_id,channel_id,label,expires_at FROM timers WHERE guild_id=? AND user_id=? ORDER BY expires_at",
                (guild_id, user_id),
            ).fetchall()
        return [
            {"id": int(row[0]), "user_id": int(row[1]), "channel_id": row[2], "label": str(row[3]), "expires_at": int(row[4])}
            for row in rows
        ]
    finally:
        conn.close()


def delete_timer(timer_id, guild_id, user_id):
    with _LOCK:
        conn = _connect()
        try:
            cur = conn.execute("DELETE FROM timers WHERE timer_id=? AND guild_id=? AND user_id=?", (timer_id, guild_id, user_id))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


def take_due_timers(now):
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT timer_id,guild_id,user_id,channel_id,label,expires_at FROM timers WHERE expires_at<=? ORDER BY expires_at",
                (int(now),),
            ).fetchall()
            if rows:
                conn.executemany("DELETE FROM timers WHERE timer_id=?", [(row[0],) for row in rows])
                conn.commit()
            return [
                {"id": int(row[0]), "guild_id": int(row[1]), "user_id": int(row[2]), "channel_id": row[3], "label": str(row[4]), "expires_at": int(row[5])}
                for row in rows
            ]
        finally:
            conn.close()


_USER_VOICE_COLUMNS = frozenset({"speaker", "pitch", "speed"})


def _set_user_voice_override(guild_id, user_id, column, value):
    if column not in _USER_VOICE_COLUMNS:
        raise ValueError("unsupported voice setting")
    override = f"{column}_override"
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                f"INSERT INTO user_settings(guild_id,user_id,{column},{override}) "
                f"VALUES (?,?,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET "
                f"{column}=excluded.{column},{override}=excluded.{override}",
                (guild_id, user_id, value, value),
            )
            conn.commit()
        finally:
            conn.close()


def set_user_speaker(guild_id, user_id, speaker):
    _set_user_voice_override(guild_id, user_id, "speaker", speaker)


def set_user_pitch(guild_id, user_id, pitch):
    _set_user_voice_override(guild_id, user_id, "pitch", pitch)


def set_user_speed(guild_id, user_id, speed):
    _set_user_voice_override(guild_id, user_id, "speed", speed)


def get_user_voice_settings(guild_id, user_id):
    """Return effective voice settings and the user's optional overrides."""
    conn = _connect()
    try:
        row = conn.execute(
            """
            SELECT speaker_override, speed_override, pitch_override
            FROM user_settings
            WHERE guild_id=? AND user_id=?
            """,
            (guild_id, user_id),
        ).fetchone()
    finally:
        conn.close()

    speaker_override, speed_override, pitch_override = (
        row if row is not None else (None, None, None)
    )
    guild_defaults = get_guild_voice_settings(guild_id)
    return {
        "speaker": int(speaker_override) if speaker_override is not None else int(guild_defaults["speaker"]),
        "speed": float(speed_override) if speed_override is not None else float(guild_defaults["speed"]),
        "pitch": int(pitch_override) if pitch_override is not None else int(guild_defaults["pitch"]),
        "speaker_override": speaker_override,
        "speed_override": speed_override,
        "pitch_override": pitch_override,
        "has_override": any(value is not None for value in row or ()),
    }


def clear_user_voice_settings(guild_id, user_id):
    """Clear personal voice overrides so guild defaults apply again."""
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                UPDATE user_settings
                SET speaker_override=NULL, speed_override=NULL, pitch_override=NULL
                WHERE guild_id=? AND user_id=?
                """,
                (guild_id, user_id),
            )
            conn.commit()
        finally:
            conn.close()


def list_user_voice_overrides(guild_id):
    """Return only explicit per-user voice overrides for dashboard sync."""
    conn = _connect()
    try:
        rows = conn.execute(
            """
            SELECT user_id, speaker_override, speed_override, pitch_override
            FROM user_settings
            WHERE guild_id=?
              AND (speaker_override IS NOT NULL
                   OR speed_override IS NOT NULL
                   OR pitch_override IS NOT NULL)
            """,
            (guild_id,),
        ).fetchall()
        return {
            str(user_id): {
                "speaker": None if speaker is None else int(speaker),
                "speed": None if speed is None else float(speed),
                "pitch": None if pitch is None else int(pitch),
            }
            for user_id, speaker, speed, pitch in rows
        }
    finally:
        conn.close()


def set_bot_state(key, value):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO bot_state(state_key, state_value) VALUES (?, ?)
                ON CONFLICT(state_key) DO UPDATE SET state_value=excluded.state_value
                """,
                (str(key), str(value)),
            )
            conn.commit()
        finally:
            conn.close()


def get_bot_state(key, default=None):
    row = _fetch_one("SELECT state_value FROM bot_state WHERE state_key=?", (str(key),))
    return default if row is None else row[0]


def get_dashboard_command_result(command_id):
    """Return a previously applied dashboard command result, if any."""
    normalized_id = str(command_id).strip()
    if not normalized_id:
        return None
    row = _fetch_one(
        "SELECT success,message FROM dashboard_command_results WHERE command_id=?",
        (normalized_id,),
    )
    return None if row is None else {"success": bool(row[0]), "message": str(row[1])}


def get_guild_pinned_menu(guild_id):
    row = _fetch_one(
        "SELECT category_id,channel_id,message_id,channel_name FROM guild_pinned_menus WHERE guild_id=?",
        (int(guild_id),),
    )
    if row is None:
        return None
    return {"category_id": int(row[0]), "channel_id": int(row[1]), "message_id": int(row[2]), "channel_name": str(row[3])}


def set_guild_pinned_menu(guild_id, category_id, channel_id, message_id, channel_name):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO guild_pinned_menus(guild_id,category_id,channel_id,message_id,channel_name)
                VALUES (?,?,?,?,?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    category_id=excluded.category_id, channel_id=excluded.channel_id,
                    message_id=excluded.message_id, channel_name=excluded.channel_name
                """,
                (int(guild_id), int(category_id), int(channel_id), int(message_id), str(channel_name)),
            )
            conn.commit()
        finally:
            conn.close()


def clear_guild_pinned_menu(guild_id):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("DELETE FROM guild_pinned_menus WHERE guild_id=?", (int(guild_id),))
            conn.commit()
        finally:
            conn.close()


def save_dashboard_command_result(command_id, success, message):
    """Persist an acknowledgement payload before it is sent back to the web app."""
    normalized_id = str(command_id).strip()
    if not normalized_id:
        raise ValueError("dashboard command ID is required")
    with _LOCK:
        conn = _connect()
        try:
            now = int(__import__("time").time())
            conn.execute(
                """
                INSERT INTO dashboard_command_results(command_id,success,message,completed_at)
                VALUES (?,?,?,?)
                ON CONFLICT(command_id) DO UPDATE SET
                    success=excluded.success,
                    message=excluded.message,
                    completed_at=excluded.completed_at
                """,
                (normalized_id, int(bool(success)), str(message)[:300], now),
            )
            conn.execute(
                "DELETE FROM dashboard_command_results WHERE completed_at < ?",
                (now - 8 * 86400,),
            )
            conn.commit()
        finally:
            conn.close()


def _get_user_voice_override(guild_id, user_id, column, default, convert):
    if column not in _USER_VOICE_COLUMNS:
        raise ValueError("unsupported voice setting")
    row = _fetch_one(
        f"SELECT {column}_override FROM user_settings WHERE guild_id=? AND user_id=?",
        (guild_id, user_id),
    )
    if row is not None and row[0] is not None:
        return convert(row[0])
    return get_guild_voice_settings(guild_id)[column] if guild_id is not None else default


def get_user_speaker(guild_id, user_id, default=2):
    return _get_user_voice_override(guild_id, user_id, "speaker", default, int)


def get_user_pitch(guild_id, user_id, default=0):
    return _get_user_voice_override(guild_id, user_id, "pitch", default, int)


def get_user_speed(guild_id, user_id, default=1.0):
    return _get_user_voice_override(guild_id, user_id, "speed", default, float)


def set_wav_trigger(guild_id, trigger_text, wav_path):
    with _LOCK:
        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO wav_triggers(guild_id, trigger_text, wav_path)
                VALUES (?, ?, ?)
                ON CONFLICT(guild_id, trigger_text) DO UPDATE SET wav_path=excluded.wav_path
                """,
                (guild_id, trigger_text, wav_path),
            )
            conn.commit()
        finally:
            conn.close()


def get_reading_message_settings(guild_id, user_id, channel_id, voice_channel_id,
                                 trigger_text, *, author_bot=False, webhook=False):
    """Read message routing, mute status and an optional trigger in one connection."""
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT read_channel_id,read_bot_messages,read_webhook_messages, "
            "mix_speech_volume,mix_settings_configured "
            "FROM guild_settings WHERE guild_id=?", (guild_id,),
        ).fetchone()
        read_channel, read_bots, read_webhooks, volume, configured = (
            row if row is not None else (None, 0, 0, 1.0, 0)
        )
        allowed = (bool(read_webhooks) if webhook else not author_bot or bool(read_bots))
        allowed = allowed and (channel_id == voice_channel_id or read_channel in (0, channel_id))
        if allowed and user_id is not None:
            allowed = conn.execute(
                "SELECT 1 FROM muted_reading_users WHERE guild_id=? AND user_id=?",
                (guild_id, user_id),
            ).fetchone() is None
        trigger = None
        if allowed and trigger_text:
            found = conn.execute(
                "SELECT wav_path FROM wav_triggers WHERE guild_id=? AND trigger_text=?",
                (guild_id, trigger_text),
            ).fetchone()
            trigger = found[0] if found is not None else None
        return {"allowed": bool(allowed), "custom_wav": trigger,
                "speech_volume": float(volume) if configured else _DEFAULT_MIX_SPEECH_VOLUME}
    finally:
        conn.close()


def get_wav_trigger(guild_id, trigger_text):
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT wav_path FROM wav_triggers WHERE guild_id=? AND trigger_text=?",
            (guild_id, trigger_text),
        )
        row = cur.fetchone()
        return None if row is None else row[0]
    finally:
        conn.close()


def delete_wav_trigger(guild_id, trigger_text):
    with _LOCK:
        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute(
                "DELETE FROM wav_triggers WHERE guild_id=? AND trigger_text=?",
                (guild_id, trigger_text),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


def list_wav_triggers(guild_id, limit=20, offset=0):
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT trigger_text, wav_path FROM wav_triggers WHERE guild_id=? ORDER BY trigger_text LIMIT ? OFFSET ?",
            (guild_id, limit, offset),
        )
        return cur.fetchall()
    finally:
        conn.close()


def set_guild_read_channel(guild_id, channel_id):
    _set_guild_setting(guild_id, "read_channel_id", channel_id)


def clear_guild_read_channel(guild_id):
    _set_guild_setting(guild_id, "read_channel_id", None)


def get_guild_read_channel(guild_id):
    return _get_guild_value_setting(guild_id, "read_channel_id")


def _set_guild_setting(guild_id, column, value):
    """Store a value in a vetted guild_settings column."""
    allowed = {
        "read_channel_id", "read_bot_messages", "read_webhook_messages", "read_custom_emoji_names", "bert_pronunciation_enabled", "join_sound_path",
        "radio_start_notifications_enabled",
        "maintenance_notifications_enabled", "update_notifications_enabled",
        "radio_notification_channel_id",
        "radio_forum_channel_id",
        "music_title_announce_enabled",
        "autojoin", "autojoin_mode", "autojoin_notification_channel_id",
        "autojoin_notification_enabled", "announcement_channel_id",
        "trigger_role_id", "voice_overlap_enabled", "voice_message_enabled",
        "voice_member_notice_template", "join_notice_enabled",
    }
    if column not in allowed:
        raise ValueError("unsupported guild setting")
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                f"INSERT INTO guild_settings(guild_id, {column}) VALUES (?, ?) "
                f"ON CONFLICT(guild_id) DO UPDATE SET {column}=excluded.{column}",
                (guild_id, value),
            )
            conn.commit()
        finally:
            conn.close()


def _get_guild_bool_setting(guild_id, column, default):
    allowed = {
        "read_bot_messages", "read_webhook_messages", "read_custom_emoji_names", "bert_pronunciation_enabled",
        "radio_start_notifications_enabled",
        "maintenance_notifications_enabled", "update_notifications_enabled",
        "music_title_announce_enabled", "join_notice_enabled",
        "autojoin", "autojoin_notification_enabled",
    }
    if column not in allowed:
        raise ValueError("unsupported guild setting")
    row = _fetch_one(f"SELECT {column} FROM guild_settings WHERE guild_id=?", (guild_id,))
    return bool(row[0]) if row is not None else bool(default)


def _get_guild_value_setting(guild_id, column):
    if column not in {
        "read_channel_id", "radio_forum_channel_id", "autojoin_mode",
        "autojoin_notification_channel_id",
        "announcement_channel_id", "trigger_role_id", "voice_message_enabled",
        "voice_member_notice_template",
    }:
        raise ValueError("unsupported guild setting")
    row = _fetch_one(f"SELECT {column} FROM guild_settings WHERE guild_id=?", (guild_id,))
    return row[0] if row is not None else None


def set_guild_read_bot_messages(guild_id, enabled):
    _set_guild_setting(guild_id, "read_bot_messages", int(bool(enabled)))


def get_guild_read_bot_messages(guild_id):
    return _get_guild_bool_setting(guild_id, "read_bot_messages", False)


def set_guild_read_webhook_messages(guild_id, enabled):
    _set_guild_setting(guild_id, "read_webhook_messages", int(bool(enabled)))


def get_guild_read_webhook_messages(guild_id):
    return _get_guild_bool_setting(guild_id, "read_webhook_messages", False)


def set_guild_read_custom_emoji_names(guild_id, enabled):
    _set_guild_setting(guild_id, "read_custom_emoji_names", int(bool(enabled)))


def get_guild_read_custom_emoji_names(guild_id):
    return _get_guild_bool_setting(guild_id, "read_custom_emoji_names", False)


def set_guild_bert_pronunciation_enabled(guild_id, enabled):
    _set_guild_setting(guild_id, "bert_pronunciation_enabled", int(bool(enabled)))


def get_guild_bert_pronunciation_enabled(guild_id):
    return _get_guild_bool_setting(guild_id, "bert_pronunciation_enabled", False)


def set_guild_maintenance_notifications_enabled(guild_id, enabled):
    _set_guild_setting(guild_id, "maintenance_notifications_enabled", int(bool(enabled)))


def get_guild_maintenance_notifications_enabled(guild_id):
    return _get_guild_bool_setting(guild_id, "maintenance_notifications_enabled", True)


def set_guild_update_notifications_enabled(guild_id, enabled):
    _set_guild_setting(guild_id, "update_notifications_enabled", int(bool(enabled)))


def get_guild_update_notifications_enabled(guild_id):
    return _get_guild_bool_setting(guild_id, "update_notifications_enabled", True)


def add_pronunciation_feedback_batch(guild_id, user_id, entries):
    """Store only feedback the user explicitly submitted from the VC summary."""
    rows = []
    now = int(time.time())
    for entry in list(entries or [])[:4]:
        candidates = [str(value).strip()[:40] for value in entry.get("candidates", [])]
        selected = str(entry.get("selected", "")).strip()[:40]
        surface = str(entry.get("surface", "")).strip()[:80]
        if not surface or not selected or selected not in candidates:
            continue
        rows.append((
            int(guild_id), int(user_id), str(entry.get("context", ""))[:200],
            surface, str(entry.get("predicted", ""))[:40], selected,
            json.dumps(candidates, ensure_ascii=False), now,
        ))
    if not rows:
        return 0
    with _LOCK:
        conn = _connect()
        try:
            conn.executemany(
                """
                INSERT INTO pronunciation_feedback(
                    guild_id,user_id,context,surface,predicted_reading,
                    selected_reading,candidates_json,created_at
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                rows,
            )
            conn.commit()
            return len(rows)
        finally:
            conn.close()


def set_radio_start_notifications_enabled(guild_id, enabled):
    _set_guild_setting(
        guild_id, "radio_start_notifications_enabled", int(bool(enabled))
    )


def get_radio_start_notifications_enabled(guild_id):
    return _get_guild_bool_setting(
        guild_id, "radio_start_notifications_enabled", False
    )


def set_guild_radio_notification_channel(guild_id, channel_id):
    value = None if channel_id in (None, 0, "", "0") else int(channel_id)
    _set_guild_setting(guild_id, "radio_notification_channel_id", value)


def get_guild_radio_notification_channel(guild_id):
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT radio_notification_channel_id FROM guild_settings WHERE guild_id=?",
            (guild_id,),
        ).fetchone()
        return row[0] if row is not None else None
    finally:
        conn.close()


def set_guild_join_sound(guild_id, path):
    _set_guild_setting(guild_id, "join_sound_path", str(path or "") or None)


def get_guild_join_sound(guild_id):
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT join_sound_path FROM guild_settings WHERE guild_id=?", (guild_id,)
        ).fetchone()
        return str(row[0]) if row and row[0] else None
    finally:
        conn.close()


def set_user_reading_muted(guild_id, user_id, muted):
    with _LOCK:
        conn = _connect()
        try:
            if muted:
                conn.execute(
                    "INSERT OR IGNORE INTO muted_reading_users(guild_id,user_id) VALUES (?,?)",
                    (guild_id, user_id),
                )
            else:
                conn.execute(
                    "DELETE FROM muted_reading_users WHERE guild_id=? AND user_id=?",
                    (guild_id, user_id),
                )
            conn.commit()
        finally:
            conn.close()


def is_user_reading_muted(guild_id, user_id):
    conn = _connect()
    try:
        return conn.execute(
            "SELECT 1 FROM muted_reading_users WHERE guild_id=? AND user_id=?",
            (guild_id, user_id),
        ).fetchone() is not None
    finally:
        conn.close()


def list_muted_reading_users(guild_id, limit=100):
    conn = _connect()
    try:
        return [
            int(row[0])
            for row in conn.execute(
                "SELECT user_id FROM muted_reading_users WHERE guild_id=? ORDER BY user_id LIMIT ?",
                (guild_id, limit),
            ).fetchall()
        ]
    finally:
        conn.close()


def set_guild_autojoin(guild_id, enabled):
    _set_guild_setting(guild_id, "autojoin", int(enabled))


def get_guild_autojoin(guild_id):
    return _get_guild_bool_setting(guild_id, "autojoin", False)


def set_guild_autojoin_mode(guild_id, mode):
    mode = str(mode).lower()
    if mode not in {"voice", "music", "mix", "ask"}:
        raise ValueError("自動参加モードが不正です。")
    _set_guild_setting(guild_id, "autojoin_mode", mode)


def get_guild_autojoin_mode(guild_id):
    mode = _get_guild_value_setting(guild_id, "autojoin_mode")
    return mode if mode in {"voice", "music", "mix", "ask"} else "voice"


def set_guild_autojoin_notification_channel(guild_id, channel_id):
    value = None if channel_id in (None, 0, "", "0") else int(channel_id)
    _set_guild_setting(guild_id, "autojoin_notification_channel_id", value)


def get_guild_autojoin_notification_channel(guild_id):
    return _get_guild_value_setting(guild_id, "autojoin_notification_channel_id")


def set_guild_autojoin_notification_enabled(guild_id, enabled):
    _set_guild_setting(guild_id, "autojoin_notification_enabled", int(bool(enabled)))


def get_guild_autojoin_notification_enabled(guild_id):
    return _get_guild_bool_setting(guild_id, "autojoin_notification_enabled", True)


def get_autojoin_channel_setting(guild_id, voice_channel_id):
    """Return explicit per-VC values.  None means inherit from the guild."""
    with _LOCK:
        conn = _connect()
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                """
                SELECT autojoin_enabled, notification_channel_id,
                       notification_channel_override, message_notification_enabled
                FROM autojoin_channel_settings
                WHERE guild_id=? AND voice_channel_id=?
                """,
                (int(guild_id), int(voice_channel_id)),
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()


def set_autojoin_channel_setting(
    guild_id,
    voice_channel_id,
    *,
    autojoin_enabled=None,
    notification_channel_id=None,
    notification_channel_override=False,
    message_notification_enabled=None,
):
    """Replace a per-VC override; an entirely inherited row is removed."""
    guild_id = int(guild_id)
    voice_channel_id = int(voice_channel_id)
    autojoin_value = None if autojoin_enabled is None else int(bool(autojoin_enabled))
    notice_value = (
        None
        if message_notification_enabled is None
        else int(bool(message_notification_enabled))
    )
    channel_value = (
        None
        if notification_channel_id in (None, 0, "", "0")
        else int(notification_channel_id)
    )
    override = int(bool(notification_channel_override))
    if autojoin_value is None and notice_value is None and not override:
        clear_autojoin_channel_setting(guild_id, voice_channel_id)
        return
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO autojoin_channel_settings(
                    guild_id, voice_channel_id, autojoin_enabled,
                    notification_channel_id, notification_channel_override,
                    message_notification_enabled
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, voice_channel_id) DO UPDATE SET
                    autojoin_enabled=excluded.autojoin_enabled,
                    notification_channel_id=excluded.notification_channel_id,
                    notification_channel_override=excluded.notification_channel_override,
                    message_notification_enabled=excluded.message_notification_enabled
                """,
                (
                    guild_id, voice_channel_id, autojoin_value, channel_value,
                    override, notice_value,
                ),
            )
            conn.commit()
        finally:
            conn.close()


def clear_autojoin_channel_setting(guild_id, voice_channel_id):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "DELETE FROM autojoin_channel_settings WHERE guild_id=? AND voice_channel_id=?",
                (int(guild_id), int(voice_channel_id)),
            )
            conn.commit()
        finally:
            conn.close()


def list_autojoin_channel_settings(guild_id):
    with _LOCK:
        conn = _connect()
        conn.row_factory = sqlite3.Row
        try:
            return [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT voice_channel_id, autojoin_enabled,
                           notification_channel_id, notification_channel_override,
                           message_notification_enabled
                    FROM autojoin_channel_settings WHERE guild_id=?
                    ORDER BY voice_channel_id
                    """,
                    (int(guild_id),),
                )
            ]
        finally:
            conn.close()


def get_effective_autojoin_settings(guild_id, voice_channel_id):
    """Resolve guild defaults and per-channel overrides in one database query."""
    with _LOCK:
        conn = _connect()
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                """
                SELECT g.autojoin, g.autojoin_notification_enabled,
                       g.autojoin_notification_channel_id,
                       c.autojoin_enabled, c.message_notification_enabled,
                       c.notification_channel_id,
                       c.notification_channel_override
                FROM (SELECT ? AS guild_id) AS requested
                LEFT JOIN guild_settings AS g ON g.guild_id=requested.guild_id
                LEFT JOIN autojoin_channel_settings AS c
                  ON c.guild_id=requested.guild_id AND c.voice_channel_id=?
                """,
                (int(guild_id), int(voice_channel_id)),
            ).fetchone()
        finally:
            conn.close()
    guild_enabled = bool(row["autojoin"]) if row["autojoin"] is not None else False
    guild_notice = (
        bool(row["autojoin_notification_enabled"])
        if row["autojoin_notification_enabled"] is not None
        else True
    )
    enabled = (
        guild_enabled
        if row["autojoin_enabled"] is None
        else bool(row["autojoin_enabled"])
    )
    notification_enabled = (
        guild_notice
        if row["message_notification_enabled"] is None
        else bool(row["message_notification_enabled"])
    )
    notification_channel_id = row["autojoin_notification_channel_id"]
    if row["notification_channel_override"]:
        notification_channel_id = row["notification_channel_id"]
    return {
        "enabled": enabled,
        "notification_enabled": notification_enabled,
        "notification_channel_id": notification_channel_id,
    }


def set_guild_mix_settings(guild_id, music_volume, speech_volume, ducking_volume):
    values = tuple(float(value) for value in (music_volume, speech_volume, ducking_volume))
    if any(value < 0.0 or value > 2.0 for value in values):
        raise ValueError("音量は0%から200%の範囲で指定してください。")
    if values[2] > values[0]:
        raise ValueError("ダッキング時の音楽音量は通常の音楽音量以下にしてください。")
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO guild_settings(
                    guild_id, mix_music_volume, mix_speech_volume,
                    mix_ducking_volume, mix_settings_configured
                ) VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(guild_id) DO UPDATE SET
                    mix_music_volume=excluded.mix_music_volume,
                    mix_speech_volume=excluded.mix_speech_volume,
                    mix_ducking_volume=excluded.mix_ducking_volume,
                    mix_settings_configured=1
                """,
                (guild_id, *values),
            )
            conn.commit()
        finally:
            conn.close()


def get_tts_playback_settings(guild_id):
    row = _fetch_one(
        "SELECT voice_overlap_enabled,mix_speech_volume,mix_settings_configured "
        "FROM guild_settings WHERE guild_id=?", (guild_id,),
    )
    return {"overlap": bool(row[0]) if row else False,
            "speech_volume": float(row[1]) if row and row[2] else _DEFAULT_MIX_SPEECH_VOLUME}


def get_guild_mix_settings(guild_id):
    conn = _connect()
    try:
        row = conn.execute(
            """
            SELECT mix_music_volume, mix_speech_volume, mix_ducking_volume,
                   mix_settings_configured
            FROM guild_settings WHERE guild_id=?
            """,
            (guild_id,),
        ).fetchone()
        if row is None or not bool(row[3]):
            music = _DEFAULT_MIX_MUSIC_VOLUME
            speech = _DEFAULT_MIX_SPEECH_VOLUME
            ducking = _DEFAULT_MIX_DUCKING_VOLUME
        else:
            music, speech, ducking = map(float, row[:3])
        return {
            "music_volume": music,
            "speech_volume": speech,
            "ducking_volume": min(music, ducking),
        }
    finally:
        conn.close()


def set_guild_music_search_count(guild_id, count):
    count = int(count)
    if not 1 <= count <= 20:
        raise ValueError("検索件数は1〜20曲で指定してください。")
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO guild_settings(guild_id, music_search_count) VALUES (?, ?) "
                "ON CONFLICT(guild_id) DO UPDATE SET music_search_count=excluded.music_search_count",
                (guild_id, count),
            )
            conn.commit()
        finally:
            conn.close()


def get_guild_music_search_count(guild_id):
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT music_search_count FROM guild_settings WHERE guild_id=?", (guild_id,)
        ).fetchone()
        return max(1, min(20, int(row[0]))) if row else 1
    finally:
        conn.close()


_EEW_SCALES = {40, 45, 50, 55, 60, 70}


def set_guild_eew_settings(guild_id, enabled, min_scale=45):
    min_scale = int(min_scale)
    if min_scale not in _EEW_SCALES:
        raise ValueError("緊急地震速報の最低震度が不正です。")
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO guild_settings(guild_id, eew_enabled, eew_min_scale)
                VALUES (?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    eew_enabled=excluded.eew_enabled,
                    eew_min_scale=excluded.eew_min_scale
                """,
                (guild_id, int(bool(enabled)), min_scale),
            )
            conn.commit()
        finally:
            conn.close()


def get_guild_eew_settings(guild_id):
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT eew_enabled, eew_min_scale FROM guild_settings WHERE guild_id=?",
            (guild_id,),
        ).fetchone()
        if row is None:
            return {"enabled": False, "min_scale": 45}
        min_scale = int(row[1])
        return {
            "enabled": bool(row[0]),
            "min_scale": min_scale if min_scale in _EEW_SCALES else 45,
        }
    finally:
        conn.close()


def set_guild_announcement_channel(guild_id, channel_id):
    _set_guild_setting(guild_id, "announcement_channel_id", channel_id)


def get_guild_announcement_channel(guild_id):
    return _get_guild_value_setting(guild_id, "announcement_channel_id")


def set_guild_voice_settings(guild_id, speaker, speed, pitch):
    """Store the defaults used when a member has no personal override."""
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO guild_settings(guild_id, default_speaker, default_speed, default_pitch)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    default_speaker=excluded.default_speaker,
                    default_speed=excluded.default_speed,
                    default_pitch=excluded.default_pitch
                """,
                (guild_id, int(speaker), float(speed), int(pitch)),
            )
            conn.commit()
        finally:
            conn.close()


def get_guild_voice_settings(guild_id):
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT default_speaker, default_speed, default_pitch, voice_overlap_enabled "
            "FROM guild_settings WHERE guild_id=?",
            (guild_id,),
        ).fetchone()
        if row is None:
            return {"speaker": 2, "speed": 1.0, "pitch": 0, "overlap": False}
        return {"speaker": int(row[0]), "speed": float(row[1]), "pitch": int(row[2]), "overlap": bool(row[3])}
    finally:
        conn.close()


def set_guild_tts_engine(guild_id, engine):
    """Select the speech synthesizer for one guild."""
    engine = str(engine).strip().lower()
    if engine not in {"voicevox", "lightweight"}:
        raise ValueError("tts engine must be 'voicevox' or 'lightweight'")
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO guild_settings(guild_id, tts_engine) VALUES (?, ?) "
                "ON CONFLICT(guild_id) DO UPDATE SET tts_engine=excluded.tts_engine",
                (guild_id, engine),
            )
            conn.commit()
        finally:
            conn.close()


def set_music_title_announce_enabled(guild_id, enabled):
    _set_guild_setting(guild_id, "music_title_announce_enabled", int(bool(enabled)))


def get_music_title_announce_enabled(guild_id):
    return _get_guild_bool_setting(guild_id, "music_title_announce_enabled", False)


def set_voice_member_notice_template(guild_id, template):
    _set_guild_setting(guild_id, "voice_member_notice_template", str(template))


def get_voice_member_notice_template(guild_id):
    value = _get_guild_value_setting(guild_id, "voice_member_notice_template")
    return str(value) if value else "{name}さんが{action}しました"


SYSTEM_MESSAGE_DEFAULTS = {
    "member_join": "{name}さんが入室しました",
    "member_leave": "{name}さんが退出しました",
    "music_title": "次の曲は {title} です",
    "speaker_changed": "話者を{speaker}に変更しました",
}


def set_system_message_template(guild_id, message_key, template):
    if message_key not in SYSTEM_MESSAGE_DEFAULTS:
        raise ValueError("unknown system message key")
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO system_message_templates(guild_id,message_key,template) VALUES(?,?,?) "
                "ON CONFLICT(guild_id,message_key) DO UPDATE SET template=excluded.template",
                (guild_id, message_key, str(template)),
            )
            conn.commit()
        finally:
            conn.close()


def get_system_message_template(guild_id, message_key):
    default = SYSTEM_MESSAGE_DEFAULTS.get(message_key)
    if default is None:
        raise ValueError("unknown system message key")
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT template FROM system_message_templates WHERE guild_id=? AND message_key=?",
            (guild_id, message_key),
        ).fetchone()
        if row and row[0]:
            return str(row[0])
        if message_key in {"member_join", "member_leave"}:
            legacy = _get_guild_value_setting(guild_id, "voice_member_notice_template")
            converted = legacy_member_notice_template(
                legacy, joined=message_key == "member_join"
            )
            if converted:
                return converted
        return default
    finally:
        conn.close()


def get_system_message_templates(guild_id):
    return {
        key: get_system_message_template(guild_id, key)
        for key in SYSTEM_MESSAGE_DEFAULTS
    }


def get_guild_tts_engine(guild_id):
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT tts_engine FROM guild_settings WHERE guild_id=?", (guild_id,)
        ).fetchone()
        if row is None or row[0] not in {"voicevox", "lightweight"}:
            return "voicevox"
        return str(row[0])
    finally:
        conn.close()


def set_guild_voice_overlap(guild_id, enabled):
    _set_guild_setting(guild_id, "voice_overlap_enabled", int(bool(enabled)))


def set_guild_voice_message_enabled(guild_id, enabled):
    _set_guild_setting(guild_id, "voice_message_enabled", 1 if enabled else 0)


def get_guild_voice_message_enabled(guild_id):
    value = _get_guild_value_setting(guild_id, "voice_message_enabled")
    return None if value is None else bool(value)


def set_guild_hourly_chime(guild_id, enabled, message=None, audio_path=None):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("INSERT OR IGNORE INTO guild_settings(guild_id) VALUES (?)", (guild_id,))
            fields = ["hourly_chime_enabled=?"]
            values = [1 if enabled else 0]
            if message is not None:
                fields.append("hourly_chime_message=?")
                values.append(str(message))
            if audio_path is not None:
                fields.append("hourly_chime_audio_path=?")
                values.append(str(audio_path) if audio_path else None)
            values.append(guild_id)
            conn.execute("UPDATE guild_settings SET " + ", ".join(fields) + " WHERE guild_id=?", values)
            conn.commit()
        finally:
            conn.close()


def get_guild_hourly_chime(guild_id):
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT hourly_chime_enabled, hourly_chime_message, hourly_chime_audio_path, hourly_chime_schedule FROM guild_settings WHERE guild_id=?",
            (guild_id,),
        ).fetchone()
        if row is None:
            return {
                "enabled": True,
                "message": "読み上げちゃんが0時をお知らせします。",
                "audio_path": "",
                "schedule": [{"time": "00:00", "message": "読み上げちゃんが0時をお知らせします。", "mode": "message"}],
            }
        try:
            schedule = json.loads(row[3]) if row[3] is not None else None
        except (TypeError, json.JSONDecodeError):
            schedule = []
        if schedule is not None and not isinstance(schedule, list):
            schedule = []
        if isinstance(schedule, list):
            schedule = [item for item in schedule if isinstance(item, dict)]
        if (
            schedule is None
            and bool(row[0])
            and str(row[1] or "") == "読み上げちゃんが0時をお知らせします。"
            and not row[2]
        ):
            schedule = [{"time": "00:00", "message": "読み上げちゃんが0時をお知らせします。", "mode": "message"}]
        return {"enabled": bool(row[0]), "message": str(row[1] or ""), "audio_path": str(row[2] or ""), "schedule": schedule}
    finally:
        conn.close()


def set_guild_hourly_chime_schedule(guild_id, schedule):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("INSERT OR IGNORE INTO guild_settings(guild_id) VALUES (?)", (guild_id,))
            conn.execute(
                "UPDATE guild_settings SET hourly_chime_schedule=? WHERE guild_id=?",
                (json.dumps(schedule, ensure_ascii=False, separators=(",", ":")), guild_id),
            )
            conn.commit()
        finally:
            conn.close()


def set_guild_trigger_role(guild_id, role_id):
    _set_guild_setting(guild_id, "trigger_role_id", role_id)


def get_guild_trigger_role(guild_id):
    return _get_guild_value_setting(guild_id, "trigger_role_id")


def set_guild_dictionary_entry(guild_id, word, reading):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO guild_dictionary(guild_id, word, reading)
                VALUES (?, ?, ?)
                ON CONFLICT(guild_id, word) DO UPDATE SET reading=excluded.reading
                """,
                (guild_id, word, reading),
            )
            conn.commit()
            _DICTIONARY_CACHE.clear()
        finally:
            conn.close()


def delete_guild_dictionary_entry(guild_id, word):
    with _LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "DELETE FROM guild_dictionary WHERE guild_id=? AND word=?",
                (guild_id, word),
            )
            conn.commit()
            _DICTIONARY_CACHE.clear()
            return cur.rowcount > 0
        finally:
            conn.close()


def list_guild_dictionary_entries(guild_id, limit=30):
    conn = _connect()
    try:
        return conn.execute(
            "SELECT word, reading FROM guild_dictionary WHERE guild_id=? ORDER BY word LIMIT ?",
            (guild_id, limit),
        ).fetchall()
    finally:
        conn.close()


def set_user_dictionary_entry(guild_id, user_id, word, reading):
    """Add or update a dictionary entry used only for one member's messages."""
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO user_dictionary(guild_id, user_id, word, reading)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(guild_id, user_id, word)
                DO UPDATE SET reading=excluded.reading
                """,
                (guild_id, user_id, word, reading),
            )
            conn.commit()
            _DICTIONARY_CACHE.clear()
        finally:
            conn.close()


def delete_user_dictionary_entry(guild_id, user_id, word):
    """Delete one member-only dictionary entry."""
    with _LOCK:
        conn = _connect()
        try:
            cursor = conn.execute(
                "DELETE FROM user_dictionary WHERE guild_id=? AND user_id=? AND word=?",
                (guild_id, user_id, word),
            )
            conn.commit()
            _DICTIONARY_CACHE.clear()
            return cursor.rowcount > 0
        finally:
            conn.close()


def list_user_dictionary_entries(guild_id, user_id, limit=50):
    """List one member's personal dictionary for a guild."""
    conn = _connect()
    try:
        return conn.execute(
            """
            SELECT word, reading FROM user_dictionary
            WHERE guild_id=? AND user_id=? ORDER BY word LIMIT ?
            """,
            (guild_id, user_id, limit),
        ).fetchall()
    finally:
        conn.close()


def create_global_dictionary_request(guild_id, requester_id, word, reading):
    with _LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                """
                INSERT INTO global_dictionary_requests(guild_id, requester_id, word, reading)
                VALUES (?, ?, ?, ?)
                """,
                (guild_id, requester_id, word, reading),
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()


def resolve_global_dictionary_request(request_id, approved):
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT word, reading, status FROM global_dictionary_requests WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if row is None or row[2] != "pending":
                return None
            status = "approved" if approved else "rejected"
            conn.execute(
                "UPDATE global_dictionary_requests SET status=? WHERE request_id=?",
                (status, request_id),
            )
            if approved:
                conn.execute(
                    """
                    INSERT INTO global_dictionary(word, reading) VALUES (?, ?)
                    ON CONFLICT(word) DO UPDATE SET reading=excluded.reading
                    """,
                    (row[0], row[1]),
                )
            conn.commit()
            if approved:
                _DICTIONARY_CACHE.clear()
            return row[0], row[1]
        finally:
            conn.close()


def list_pending_global_dictionary_request_ids():
    conn = _connect()
    try:
        return [
            row[0]
            for row in conn.execute(
                "SELECT request_id FROM global_dictionary_requests WHERE status='pending'"
            ).fetchall()
        ]
    finally:
        conn.close()


def _dictionary_entries(scope, guild_id=None, user_id=None):
    # Callers hold _LOCK, shared with dictionary writers. A completed write
    # cannot be followed by an in-flight read publishing stale cached data.
    cache_key = (str(_DB_PATH), scope, guild_id, user_id)
    now = time.monotonic()
    for key, (created, _entries, _size) in list(_DICTIONARY_CACHE.items()):
        if now - created >= _DICTIONARY_CACHE_TTL:
            del _DICTIONARY_CACHE[key]
    cached = _DICTIONARY_CACHE.get(cache_key)
    if cached is not None:
        _DICTIONARY_CACHE.move_to_end(cache_key)
        return cached[1]
    queries = {
        "global": ("SELECT word, reading FROM global_dictionary", ()),
        "guild": ("SELECT word, reading FROM guild_dictionary WHERE guild_id=?", (guild_id,)),
        "user": ("SELECT word, reading FROM user_dictionary WHERE guild_id=? AND user_id=?",
                 (guild_id, user_id)),
    }
    query, parameters = queries[scope]
    conn = _connect()
    try:
        entries = dict(conn.execute(query, parameters).fetchall())
    finally:
        conn.close()
    size = sys.getsizeof(entries) + sum(
        sys.getsizeof(word) + sys.getsizeof(reading) for word, reading in entries.items()
    )
    if size <= _DICTIONARY_CACHE_MAX_BYTES:
        _DICTIONARY_CACHE[cache_key] = (now, entries, size)
        while (len(_DICTIONARY_CACHE) > _DICTIONARY_CACHE_LIMIT
               or sum(item[2] for item in _DICTIONARY_CACHE.values()) > _DICTIONARY_CACHE_MAX_BYTES):
            _DICTIONARY_CACHE.popitem(last=False)
    return entries


def apply_dictionary(text, guild_id, user_id=None):
    guild_id = int(guild_id)
    # Cache shared and personal dictionaries separately; never retain a full
    # copy of the global/guild dictionaries for every member.
    with _LOCK:
        entries = dict(_dictionary_entries("global"))
        entries.update(_dictionary_entries("guild", guild_id))
        if user_id is not None:
            entries.update(_dictionary_entries("user", guild_id, int(user_id)))
    return _apply_dictionary_entries(text, entries)


def _apply_dictionary_entries(text, entries):
    """Apply DB dictionaries and reviewed common entries in one non-chaining pass."""
    import re

    merged = dict(entries)
    # Common entries are deliberately lowest priority.
    all_entries = common_entries()
    all_entries.update(merged)
    alternatives = sorted((re.escape(word) for word in all_entries), key=len, reverse=True)
    pattern = re.compile(
        r"(?<![A-Za-z0-9_])(?:" + "|".join(alternatives) + r")(?![A-Za-z0-9_])",
        re.IGNORECASE,
    )
    folded = {word.casefold(): reading for word, reading in all_entries.items()}
    protected = re.compile(r"https?://\S+|`[^`\n]*`")
    result = []
    cursor = 0
    for match in protected.finditer(text):
        result.append(pattern.sub(lambda m: folded.get(m.group(0).casefold(), m.group(0)), text[cursor:match.start()]))
        result.append(match.group(0))
        cursor = match.end()
    result.append(pattern.sub(lambda m: folded.get(m.group(0).casefold(), m.group(0)), text[cursor:]))
    return "".join(result)


def init_language_settings():
    """Keep UI language preferences independent of guild voice settings."""
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS guild_languages (guild_id INTEGER PRIMARY KEY, language TEXT NOT NULL DEFAULT 'ja', welcome_channel_id INTEGER, welcome_message_id INTEGER)")
            conn.execute("CREATE TABLE IF NOT EXISTS user_languages (user_id INTEGER PRIMARY KEY, language TEXT NOT NULL DEFAULT 'default')")
            conn.commit()
        finally:
            conn.close()


def get_guild_language(guild_id):
    try:
        row = _fetch_one("SELECT language FROM guild_languages WHERE guild_id=?", (int(guild_id),))
    except sqlite3.OperationalError as error:
        if "no such table" not in str(error):
            raise
        return "ja"
    return str(row[0]) if row else "ja"


def set_guild_language(guild_id, language):
    from src.i18n import CATALOGS
    if language not in CATALOGS:
        raise ValueError("Unsupported UI language")
    init_language_settings()
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("INSERT INTO guild_languages(guild_id,language) VALUES(?,?) ON CONFLICT(guild_id) DO UPDATE SET language=excluded.language", (int(guild_id), language))
            conn.commit()
        finally:
            conn.close()


def initialize_guild_language(guild_id, language="ja"):
    from src.i18n import normalize_locale
    init_language_settings()
    with _LOCK:
        conn = _connect()
        try:
            cursor = conn.execute("INSERT OR IGNORE INTO guild_languages(guild_id,language) VALUES(?,?)", (int(guild_id), normalize_locale(language)))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def get_user_language(user_id):
    try:
        row = _fetch_one("SELECT language FROM user_languages WHERE user_id=?", (int(user_id),))
    except sqlite3.OperationalError as error:
        if "no such table" not in str(error):
            raise
        return "default"
    return str(row[0]) if row else "default"


def set_user_language(user_id, language):
    from src.i18n import CATALOGS
    if language != "default" and language not in CATALOGS:
        raise ValueError("Unsupported UI language")
    init_language_settings()
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("INSERT INTO user_languages(user_id,language) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET language=excluded.language", (int(user_id), language))
            conn.commit()
        finally:
            conn.close()


def set_welcome_message(guild_id, channel_id, message_id):
    init_language_settings()
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("INSERT INTO guild_languages(guild_id,welcome_channel_id,welcome_message_id) VALUES(?,?,?) ON CONFLICT(guild_id) DO UPDATE SET welcome_channel_id=excluded.welcome_channel_id,welcome_message_id=excluded.welcome_message_id", (int(guild_id), int(channel_id), int(message_id)))
            conn.commit()
        finally:
            conn.close()


def get_welcome_message(guild_id):
    try:
        row = _fetch_one("SELECT welcome_channel_id,welcome_message_id FROM guild_languages WHERE guild_id=?", (int(guild_id),))
    except sqlite3.OperationalError as error:
        if "no such table" not in str(error):
            raise
        return None
    return tuple(row) if row and row[0] and row[1] else None


def set_guild_join_notice_enabled(guild_id, enabled):
    with _LOCK:
        conn = _connect()
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(guild_settings)")}
            if "join_notice_enabled" not in columns:
                conn.execute("ALTER TABLE guild_settings ADD COLUMN join_notice_enabled INTEGER NOT NULL DEFAULT 1")
            conn.execute("INSERT INTO guild_settings(guild_id,join_notice_enabled) VALUES(?,?) ON CONFLICT(guild_id) DO UPDATE SET join_notice_enabled=excluded.join_notice_enabled", (int(guild_id), int(bool(enabled))))
            conn.commit()
        finally:
            conn.close()


def get_guild_join_notice_enabled(guild_id):
    try:
        return _get_guild_bool_setting(guild_id, "join_notice_enabled", True)
    except sqlite3.OperationalError as error:
        if "no such column" not in str(error):
            raise
        return True


def save_music_playlist(guild_id, playlist_id, name, tracks):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                """
                INSERT INTO music_playlists(guild_id, playlist_id, name)
                VALUES (?, ?, ?)
                ON CONFLICT(guild_id, playlist_id) DO UPDATE SET name=excluded.name
                """,
                (guild_id, playlist_id, name),
            )
            conn.execute(
                "DELETE FROM music_playlist_tracks WHERE guild_id=? AND playlist_id=?",
                (guild_id, playlist_id),
            )
            conn.executemany(
                """
                INSERT INTO music_playlist_tracks(guild_id, playlist_id, position, source)
                VALUES (?, ?, ?, ?)
                """,
                [(guild_id, playlist_id, position, source) for position, source in enumerate(tracks)],
            )
            conn.commit()
        finally:
            conn.close()


def delete_music_playlist(guild_id, playlist_id):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            cur = conn.execute(
                "DELETE FROM music_playlists WHERE guild_id=? AND playlist_id=?",
                (guild_id, playlist_id),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


def list_music_playlists(guild_id):
    conn = _connect()
    try:
        playlists = conn.execute(
            "SELECT playlist_id, name FROM music_playlists WHERE guild_id=? ORDER BY name",
            (guild_id,),
        ).fetchall()
        result = []
        for playlist_id, name in playlists:
            tracks = [
                row[0]
                for row in conn.execute(
                    """
                    SELECT source FROM music_playlist_tracks
                    WHERE guild_id=? AND playlist_id=? ORDER BY position
                    """,
                    (guild_id, playlist_id),
                ).fetchall()
            ]
            result.append({"id": playlist_id, "name": name, "tracks": tracks})
        return result
    finally:
        conn.close()


def get_music_playlist(guild_id, playlist_id):
    for playlist in list_music_playlists(guild_id):
        if playlist["id"] == playlist_id:
            return playlist
    return None


def get_dashboard_guild_data(
    guild_id,
    dictionary_limit=500,
    trigger_limit=500,
    personal_dictionary_limit=500,
):
    """Read all dashboard-visible settings with one SQLite connection.

    The dashboard snapshot runs for every guild on each sync cycle. Calling the
    individual getters opened more than a dozen SQLite connections per guild;
    this grouped reader keeps the same payload while avoiding that churn.
    """
    conn = _connect()
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            """
            SELECT read_channel_id, autojoin, autojoin_mode,
                   announcement_channel_id, trigger_role_id,
                   radio_start_notifications_enabled,
                   radio_notification_channel_id,
                   default_speaker, default_pitch, default_speed,
                   voice_overlap_enabled, voice_message_enabled,
                   read_bot_messages, read_webhook_messages,
                   read_custom_emoji_names, bert_pronunciation_enabled,
                   join_sound_path,
                   mix_music_volume, mix_speech_volume, mix_ducking_volume,
                   mix_settings_configured, music_title_announce_enabled,
                   voice_member_notice_template,
                   eew_enabled, eew_min_scale,
                   hourly_chime_enabled, hourly_chime_message,
                   hourly_chime_audio_path, hourly_chime_schedule
            FROM guild_settings WHERE guild_id=?
            """,
            (guild_id,),
        ).fetchone()

        if row is None:
            settings = {
                "speaker": 2,
                "speed": 1.0,
                "pitch": 0,
                "overlap": False,
                "music_title_announce": False,
                "voice_member_notice_template": "{name}さんが{action}しました",
                "autojoin": False,
                "autojoin_mode": "voice",
                "mix": {
                    "music_volume": _DEFAULT_MIX_MUSIC_VOLUME,
                    "speech_volume": _DEFAULT_MIX_SPEECH_VOLUME,
                    "ducking_volume": _DEFAULT_MIX_DUCKING_VOLUME,
                },
                "eew": {"enabled": False, "min_scale": 45},
                "announcement_channel_id": None,
                "radio_start_notifications": False,
                "radio_notification_channel_id": None,
                "read_channel_id": None,
                "trigger_role_id": None,
                "read_bot_messages": False,
                "read_webhook_messages": False,
                "read_custom_emoji_names": False,
                "bert_pronunciation_enabled": False,
                "has_join_sound": False,
            }
            voice_message_enabled = None
            hourly_chime = {
                "enabled": True,
                "message": "読み上げちゃんが0時をお知らせします。",
                "audio_path": "",
                "schedule": [
                    {
                        "time": "00:00",
                        "message": "読み上げちゃんが0時をお知らせします。",
                        "mode": "message",
                    }
                ],
            }
        else:
            autojoin_mode = str(row["autojoin_mode"])
            if autojoin_mode not in {"voice", "music", "mix", "ask"}:
                autojoin_mode = "voice"
            if bool(row["mix_settings_configured"]):
                music_volume = float(row["mix_music_volume"])
                speech_volume = float(row["mix_speech_volume"])
                ducking_volume = min(music_volume, float(row["mix_ducking_volume"]))
            else:
                music_volume = _DEFAULT_MIX_MUSIC_VOLUME
                speech_volume = _DEFAULT_MIX_SPEECH_VOLUME
                ducking_volume = _DEFAULT_MIX_DUCKING_VOLUME
            eew_scale = int(row["eew_min_scale"])
            settings = {
                "speaker": int(row["default_speaker"]),
                "speed": float(row["default_speed"]),
                "pitch": int(row["default_pitch"]),
                "overlap": bool(row["voice_overlap_enabled"]),
                "music_title_announce": bool(row["music_title_announce_enabled"]),
                "voice_member_notice_template": str(row["voice_member_notice_template"] or "{name}さんが{action}しました"),
                "autojoin": bool(row["autojoin"]),
                "autojoin_mode": autojoin_mode,
                "mix": {
                    "music_volume": music_volume,
                    "speech_volume": speech_volume,
                    "ducking_volume": ducking_volume,
                },
                "eew": {
                    "enabled": bool(row["eew_enabled"]),
                    "min_scale": eew_scale if eew_scale in _EEW_SCALES else 45,
                },
                "announcement_channel_id": row["announcement_channel_id"],
                "radio_start_notifications": bool(
                    row["radio_start_notifications_enabled"]
                ),
                "radio_notification_channel_id": row[
                    "radio_notification_channel_id"
                ],
                "read_channel_id": row["read_channel_id"],
                "trigger_role_id": row["trigger_role_id"],
                "read_bot_messages": bool(row["read_bot_messages"]),
                "read_webhook_messages": bool(row["read_webhook_messages"]),
                "read_custom_emoji_names": bool(row["read_custom_emoji_names"]),
                "bert_pronunciation_enabled": bool(row["bert_pronunciation_enabled"]),
                "has_join_sound": bool(row["join_sound_path"]),
            }
            voice_message_enabled = bool(row["voice_message_enabled"])
            try:
                schedule = (
                    json.loads(row["hourly_chime_schedule"])
                    if row["hourly_chime_schedule"] is not None
                    else None
                )
            except (TypeError, json.JSONDecodeError):
                schedule = []
            if schedule is not None and not isinstance(schedule, list):
                schedule = []
            if (
                schedule is None
                and bool(row["hourly_chime_enabled"])
                and str(row["hourly_chime_message"] or "")
                == "読み上げちゃんが0時をお知らせします。"
                and not row["hourly_chime_audio_path"]
            ):
                schedule = [
                    {
                        "time": "00:00",
                        "message": "読み上げちゃんが0時をお知らせします。",
                        "mode": "message",
                    }
                ]
            hourly_chime = {
                "enabled": bool(row["hourly_chime_enabled"]),
                "message": str(row["hourly_chime_message"] or ""),
                "audio_path": str(row["hourly_chime_audio_path"] or ""),
                "schedule": schedule,
            }

        dictionary = [
            {"word": item["word"], "reading": item["reading"]}
            for item in conn.execute(
                "SELECT word, reading FROM guild_dictionary "
                "WHERE guild_id=? ORDER BY word LIMIT ?",
                (guild_id, dictionary_limit),
            ).fetchall()
        ]
        triggers = [
            {"trigger": item["trigger_text"]}
            for item in conn.execute(
                "SELECT trigger_text FROM wav_triggers "
                "WHERE guild_id=? ORDER BY trigger_text LIMIT ?",
                (guild_id, trigger_limit),
            ).fetchall()
        ]
        playlist_rows = conn.execute(
            """
            SELECT p.playlist_id, p.name, t.position, t.source
            FROM music_playlists AS p
            LEFT JOIN music_playlist_tracks AS t
              ON t.guild_id=p.guild_id AND t.playlist_id=p.playlist_id
            WHERE p.guild_id=?
            ORDER BY p.name, t.position
            """,
            (guild_id,),
        ).fetchall()
        playlists_by_id = {}
        for item in playlist_rows:
            playlist = playlists_by_id.setdefault(
                item["playlist_id"],
                {"id": item["playlist_id"], "name": item["name"], "tracks": []},
            )
            if item["source"] is not None:
                playlist["tracks"].append(item["source"])

        override_rows = conn.execute(
            """
            SELECT user_id, speaker_override, speed_override, pitch_override
            FROM user_settings
            WHERE guild_id=?
              AND (speaker_override IS NOT NULL
                   OR speed_override IS NOT NULL
                   OR pitch_override IS NOT NULL)
            """,
            (guild_id,),
        ).fetchall()
        overrides = {
            str(item["user_id"]): {
                "speaker": None
                if item["speaker_override"] is None
                else int(item["speaker_override"]),
                "speed": None
                if item["speed_override"] is None
                else float(item["speed_override"]),
                "pitch": None
                if item["pitch_override"] is None
                else int(item["pitch_override"]),
            }
            for item in override_rows
        }
        personal_dictionary = {}
        for item in conn.execute(
            """
            SELECT user_id, word, reading FROM user_dictionary
            WHERE guild_id=? ORDER BY user_id, word LIMIT ?
            """,
            (guild_id, personal_dictionary_limit),
        ).fetchall():
            personal_dictionary.setdefault(str(item["user_id"]), []).append(
                {"word": item["word"], "reading": item["reading"]}
            )
        template_rows = conn.execute(
            "SELECT message_key,template FROM system_message_templates WHERE guild_id=?",
            (guild_id,),
        ).fetchall()
        system_messages = dict(SYSTEM_MESSAGE_DEFAULTS)
        legacy = settings.get("voice_member_notice_template")
        for key, joined in (("member_join", True), ("member_leave", False)):
            converted = legacy_member_notice_template(legacy, joined=joined)
            if converted:
                system_messages[key] = converted
        system_messages.update({str(item["message_key"]): str(item["template"]) for item in template_rows})
        settings["system_messages"] = system_messages
        radio_row = conn.execute(
            "SELECT quality_mode,listener_quality_mode FROM radio_stations "
            "WHERE guild_id=?",
            (guild_id,),
        ).fetchone()
        radio_settings = {
            "quality_mode": str(radio_row["quality_mode"] or "auto")
            if radio_row is not None else "auto",
            "listener_quality_mode": str(
                radio_row["listener_quality_mode"] or "station"
            ) if radio_row is not None else "station",
        }
        return {
            "settings": settings,
            "dictionary": dictionary,
            "triggers": triggers,
            "music_playlists": list(playlists_by_id.values()),
            "voice_message_enabled": voice_message_enabled,
            "hourly_chime": hourly_chime,
            "user_voice_settings": overrides,
            "user_dictionary": personal_dictionary,
            "radio_settings": radio_settings,
        }
    finally:
        conn.close()


# CCFOLIA keys are only returned at creation; never persist bearer credentials.
def issue_ccfolia_key(guild_id, *, rotate=False, owner_user_id=None):
    import hashlib
    import secrets

    with _LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO ccfolia_settings(guild_id) VALUES(?)", (int(guild_id),))
            existing = conn.execute("SELECT key_hash FROM ccfolia_settings WHERE guild_id=?", (int(guild_id),)).fetchone()[0]
            if existing and not rotate:
                raise ValueError("発行済みです。紛失した場合は再発行してください。")
            key = "ccf_" + secrets.token_urlsafe(32)
            conn.execute(
                "UPDATE ccfolia_settings SET key_hash=?,enabled=1,"
                "owner_user_id=COALESCE(?,owner_user_id) WHERE guild_id=?",
                (hashlib.sha256(key.encode()).hexdigest(),
                 None if owner_user_id is None else int(owner_user_id), int(guild_id)),
            )
            conn.commit()
            return key
        finally:
            conn.close()


def authenticate_ccfolia_key(key):
    import hashlib
    return authenticate_ccfolia_key_hash(hashlib.sha256(key.encode()).hexdigest())


def authenticate_ccfolia_key_hash(key_hash):
    if not isinstance(key_hash, str) or len(key_hash) != 64 or any(
        character not in "0123456789abcdef" for character in key_hash
    ):
        return None
    row = _fetch_one("SELECT guild_id,enabled,default_speaker_id,log_channel_id,owner_user_id FROM ccfolia_settings WHERE key_hash=?",
                     (key_hash,))
    return dict(zip(("guild_id", "enabled", "default_speaker_id", "log_channel_id", "owner_user_id"), row, strict=True)) if row else None


def update_ccfolia_settings(guild_id, *, enabled=None, default_speaker_id=None,
                            log_channel_id=Ellipsis, revoke=False):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("INSERT OR IGNORE INTO ccfolia_settings(guild_id) VALUES(?)", (int(guild_id),))
            if revoke:
                conn.execute("UPDATE ccfolia_settings SET key_hash=NULL,enabled=0 WHERE guild_id=?", (int(guild_id),))
            if enabled is not None:
                conn.execute("UPDATE ccfolia_settings SET enabled=? WHERE guild_id=?", (int(enabled), int(guild_id)))
            if default_speaker_id is not None:
                conn.execute("UPDATE ccfolia_settings SET default_speaker_id=? WHERE guild_id=?", (int(default_speaker_id), int(guild_id)))
            if log_channel_id is not Ellipsis:
                value = None if log_channel_id is None else int(log_channel_id)
                conn.execute("UPDATE ccfolia_settings SET log_channel_id=? WHERE guild_id=?", (value, int(guild_id)))
            conn.commit()
        finally:
            conn.close()


def ccfolia_character_speaker(guild_id, name, *, speaker_id=None, update=False):
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("INSERT OR IGNORE INTO ccfolia_characters(guild_id,character_name) VALUES(?,?)", (int(guild_id), name))
            if update:
                conn.execute("UPDATE ccfolia_characters SET speaker_id=? WHERE guild_id=? AND character_name=?", (speaker_id, int(guild_id), name))
            row = conn.execute("""SELECT COALESCE(c.speaker_id,s.default_speaker_id)
                FROM ccfolia_characters c JOIN ccfolia_settings s ON c.guild_id=s.guild_id
                WHERE c.guild_id=? AND c.character_name=?""", (int(guild_id), name)).fetchone()
            conn.commit()
            return row[0]
        finally:
            conn.close()


def list_ccfolia_characters(guild_id):
    conn = _connect()
    try:
        return conn.execute("SELECT character_name,speaker_id FROM ccfolia_characters WHERE guild_id=? ORDER BY character_name", (int(guild_id),)).fetchall()
    finally:
        conn.close()


def get_ccfolia_settings(guild_id):
    row = _fetch_one(
        "SELECT enabled,default_speaker_id,log_channel_id,key_hash IS NOT NULL "
        "FROM ccfolia_settings WHERE guild_id=?",
        (int(guild_id),),
    )
    if row is None:
        return {
            "enabled": True, "default_speaker_id": 2,
            "log_channel_id": None, "has_key": False,
        }
    return {
        "enabled": bool(row[0]), "default_speaker_id": int(row[1]),
        "log_channel_id": None if row[2] is None else int(row[2]),
        "has_key": bool(row[3]),
    }


def get_ccfolia_status_identity(guild_id):
    """Return a one-way key identity for the relay status bridge."""
    row = _fetch_one(
        "SELECT key_hash,enabled,log_channel_id FROM ccfolia_settings WHERE guild_id=?",
        (int(guild_id),),
    )
    if row is None or row[0] is None:
        return None
    return {
        "key_hash": str(row[0]),
        "enabled": bool(row[1]),
        "log_enabled": row[2] is not None,
        "log_channel_id": None if row[2] is None else str(row[2]),
    }


def get_ccfolia_plan_owner(guild_id):
    row = _fetch_one(
        "SELECT owner_user_id FROM ccfolia_settings WHERE guild_id=?",
        (int(guild_id),),
    )
    return None if row is None or row[0] is None else int(row[0])


def reserve_ccfolia_usage(guild_id, usage_date, milliseconds, *, limit_milliseconds=3_600_000):
    """Atomically reserve generated speech time from a guild's daily allowance."""
    amount = max(1, int(milliseconds))
    limit = max(1, int(limit_milliseconds))
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT used_milliseconds FROM ccfolia_daily_usage "
                "WHERE guild_id=? AND usage_date=?",
                (int(guild_id), str(usage_date)),
            ).fetchone()
            used = int(row[0]) if row else 0
            if used >= limit or amount > limit - used:
                conn.rollback()
                return False, used
            updated = used + amount
            conn.execute(
                "INSERT INTO ccfolia_daily_usage(guild_id,usage_date,used_milliseconds) "
                "VALUES(?,?,?) ON CONFLICT(guild_id,usage_date) DO UPDATE SET "
                "used_milliseconds=excluded.used_milliseconds",
                (int(guild_id), str(usage_date), updated),
            )
            conn.commit()
            return True, updated
        finally:
            conn.close()


def get_ccfolia_daily_usage(guild_id, usage_date):
    row = _fetch_one(
        "SELECT used_milliseconds FROM ccfolia_daily_usage "
        "WHERE guild_id=? AND usage_date=?",
        (int(guild_id), str(usage_date)),
    )
    return int(row[0]) if row else 0


def list_ambient_presets(guild_id, owner_id):
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT name,config_json,version FROM ambient_presets "
            "WHERE guild_id=? AND owner_id=? ORDER BY name LIMIT 20",
            (int(guild_id), int(owner_id)),
        ).fetchall()
    finally:
        conn.close()
    return [{"name": row[0], "config": json.loads(row[1]), "version": row[2]}
            for row in rows]


def save_ambient_preset(guild_id, owner_id, name, config, expected_version=0):
    normalized = str(name).strip()
    if not 1 <= len(normalized) <= 40:
        raise ValueError("プリセット名は1〜40文字にしてください。")
    if not isinstance(config, dict):
        raise ValueError("プリセット設定が不正です。")
    payload = json.dumps(config, ensure_ascii=False, separators=(",", ":"))
    if len(payload) > 4000:
        raise ValueError("プリセット設定が大きすぎます。")
    version = int(expected_version)
    with _LOCK:
        conn = _connect()
        try:
            result = conn.execute(
                "INSERT INTO ambient_presets(guild_id,owner_id,name,config_json,version,updated_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(guild_id,owner_id,name) DO UPDATE SET "
                "config_json=excluded.config_json,version=excluded.version,updated_at=excluded.updated_at "
                "WHERE ambient_presets.version=?",
                (int(guild_id), int(owner_id), normalized, payload, version + 1, int(time.time()), version),
            )
            if result.rowcount != 1:
                raise RuntimeError("他の操作でプリセットが更新されました。再度開いてください。")
            conn.commit()
            return version + 1
        finally:
            conn.close()


def delete_ambient_preset(guild_id, owner_id, name):
    with _LOCK:
        conn = _connect()
        try:
            result = conn.execute("DELETE FROM ambient_presets WHERE guild_id=? AND owner_id=? AND name=?",
                                  (int(guild_id), int(owner_id), str(name)))
            conn.commit()
            return result.rowcount > 0
        finally:
            conn.close()
