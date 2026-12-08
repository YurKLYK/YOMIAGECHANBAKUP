"""ユーザーデータベースのテーブル定義と互換マイグレーション。"""


def _create_radio_tables(cur):
    """既存の接続とトランザクション内で関連テーブルを準備する。"""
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


def _create_ccfolia_tables(cur):
    """既存の接続とトランザクション内で関連テーブルを準備する。"""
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


def _migrate_legacy_settings(cur, user_columns):
    """既存DBに不足列を追加し、利用者が変更した値を保持する。"""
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
        ("join_notice_enabled", "INTEGER NOT NULL DEFAULT 1"),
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
    ):
        if column not in guild_columns:
            cur.execute(f"ALTER TABLE guild_settings ADD COLUMN {column} {definition}")
    if mix_settings_configured_added:
        # 設定済みマーカー導入前に変更された音量は維持する。
        # 旧既定値のままの行だけ、新しい初期音量70%へ移行する。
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
        if column not in user_columns:
            cur.execute(f"ALTER TABLE user_settings ADD COLUMN {column} {definition}")
            cur.execute(
                f"UPDATE user_settings SET {column}={legacy} WHERE {column} IS NULL"
            )


def create_feedback_tables(cursor):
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


def initialize_tables(cur):
    """呼び出し側の接続・トランザクションを使い、従来の順序でスキーマを準備する。"""
    cur.execute("PRAGMA journal_mode=WAL")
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
    # 既存環境ではテーブルがすでに存在することがある。
    # CREATE TABLE IF NOT EXISTS では既存テーブルに列が追加されない。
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
            join_notice_enabled INTEGER NOT NULL DEFAULT 1,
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
    _migrate_legacy_settings(cur, columns)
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
    _create_radio_tables(cur)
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
    cur.execute("""CREATE TABLE IF NOT EXISTS user_menu_buttons (
        user_id INTEGER PRIMARY KEY,
        layout_json TEXT NOT NULL
    )""")
    _create_ccfolia_tables(cur)
    create_feedback_tables(cur)
    # 旧既定値がそのまま残っている行だけを移行し、
    # ユーザーが変更した設定には手を加えない。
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
