import os
from pathlib import Path

from dotenv import load_dotenv


class Config:
    discord_access_token = ""
    discord_application_id = ""
    discord_shard_count = 1
    discord_shard_id = 0
    bot_admin_user_id = 1290527159726637140

    # RVC is an optional local service. Keep it disabled unless a valid
    # configuration explicitly enables it.
    rvc_disabled = True
    rvc_host = "localhost"
    rvc_port = 7865
    rvc_default_model = "CHANGE_HERE.pth"

    voicevox_host = "localhost"
    voicevox_port = 50021
    tts_backend = "core"
    voicevox_core_dir = "voicevox_core"
    voicevox_core_max_loaded_models = 2
    voicevox_core_vvm_paths = ""
    voicevox_core_dict_dir = ""
    voicevox_core_onnxruntime_path = ""
    lightweight_tts_enabled = True
    tts_slow_threshold_seconds = 10.0
    tts_cache_enabled = True
    tts_cache_dir = ""
    tts_cache_max_bytes = 1_000_000_000
    tts_cache_ttl_seconds = 30 * 24 * 60 * 60
    bert_pronunciation_model = "akiFQC/bert-base-japanese-v3_nli-jsnli"
    bert_pronunciation_timeout_seconds = 1.5
    bert_pronunciation_confidence = 0.85
    support_server_url = "https://discord.gg/4cPqFJnRPy"

    ccfolia_enabled = False
    ccfolia_host = "127.0.0.1"
    ccfolia_port = 8766

    max_text_length = 80

    official_radio_enabled = True
    official_radio_name = "ボット作者のオススメ曲コーナー"
    official_radio_playlist_url = (
        "https://youtube.com/playlist?list=PLcL-y2B4gNaE"
    )

    voice_message_enabled = True
    whisper_model = "small"
    whisper_device = "cpu"
    whisper_compute_type = "int8"
    whisper_language = "ja"
    voice_message_max_bytes = 10 * 1024 * 1024

    hourly_chime_enabled = True
    hourly_chime_message = "読み上げちゃんが0時をお知らせします。"
    hourly_chime_audio_path = ""
    hourly_chime_timezone = "Asia/Tokyo"

    def __init__(self):
        _env_file = os.getenv("YOMIAGE_ENV_FILE", "").strip()
        load_dotenv(
            Path(_env_file)
            if _env_file
            else Path(__file__).resolve().parent.parent / ".env"
        )
        self.ccfolia_enabled = os.getenv("CCFOLIA_ENABLED", "false").lower() in ("1", "true", "yes", "on")
        self.ccfolia_host = os.getenv("CCFOLIA_HOST", "127.0.0.1")
        self.ccfolia_port = int(os.getenv("CCFOLIA_PORT", "8766"))
        # Configuration is environment-only. YAML is intentionally not read.
        self.discord_access_token = (
            os.getenv("DISCORD_ACCESS_TOKEN", "").strip()
            or os.getenv("DISCORD_TOKEN", "").strip()
        )
        self.discord_application_id = os.getenv("DISCORD_APPLICATION_ID", "").strip()
        self.discord_shard_count = max(1, int(os.getenv("DISCORD_SHARD_COUNT", "1")))
        self.discord_shard_id = int(os.getenv("DISCORD_SHARD_ID", "0"))
        if not 0 <= self.discord_shard_id < self.discord_shard_count:
            raise ValueError("DISCORD_SHARD_ID must be between 0 and DISCORD_SHARD_COUNT - 1")
        self.bot_admin_user_id = int(
            os.getenv("BOT_ADMIN_USER_ID", str(self.bot_admin_user_id))
        )
        if self.bot_admin_user_id <= 0:
            raise ValueError("BOT_ADMIN_USER_ID must be a positive Discord user ID")
        self.rvc_disabled = os.getenv("RVC_DISABLED", "true").lower() in ("1", "true", "yes", "on")
        self.rvc_host = os.getenv("RVC_HOST", "localhost")
        self.rvc_port = int(os.getenv("RVC_PORT", "7865"))
        self.rvc_default_model = os.getenv("RVC_DEFAULT_MODEL", "CHANGE_HERE.pth")
        self.voicevox_host = os.getenv("VOICEVOX_HOST", "localhost")
        self.voicevox_port = int(os.getenv("VOICEVOX_PORT", "50021"))
        self.tts_backend = os.getenv("TTS_BACKEND", "core").strip().lower()
        self.voicevox_core_dir = os.getenv("VOICEVOX_CORE_DIR", "voicevox_core").strip()
        self.voicevox_core_max_loaded_models = max(
            1, int(os.getenv("VOICEVOX_CORE_MAX_LOADED_MODELS", "2"))
        )
        self.voicevox_core_vvm_paths = os.getenv("VOICEVOX_CORE_VVM_PATHS", "").strip()
        self.voicevox_core_dict_dir = os.getenv("VOICEVOX_CORE_DICT_DIR", "").strip()
        self.voicevox_core_onnxruntime_path = os.getenv("VOICEVOX_CORE_ONNXRUNTIME_PATH", "").strip()
        self.lightweight_tts_enabled = os.getenv(
            "LIGHTWEIGHT_TTS_ENABLED", "true"
        ).lower() in ("1", "true", "yes", "on")
        self.tts_slow_threshold_seconds = max(
            0.1, float(os.getenv("TTS_SLOW_THRESHOLD_SECONDS", "10.0"))
        )
        self.tts_cache_enabled = os.getenv("TTS_CACHE_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        self.tts_cache_dir = os.getenv("TTS_CACHE_DIR", "").strip()
        self.tts_cache_max_bytes = max(0, int(os.getenv("TTS_CACHE_MAX_BYTES", str(1_000_000_000))))
        self.tts_cache_ttl_seconds = max(0, float(os.getenv("TTS_CACHE_TTL_SECONDS", str(30 * 24 * 60 * 60))))
        self.bert_pronunciation_model = os.getenv(
            "BERT_PRONUNCIATION_MODEL", self.bert_pronunciation_model
        ).strip() or self.bert_pronunciation_model
        self.bert_pronunciation_timeout_seconds = max(
            0.1, float(os.getenv("BERT_PRONUNCIATION_TIMEOUT_SECONDS", "1.5"))
        )
        self.bert_pronunciation_confidence = max(
            0.5, min(0.99, float(os.getenv("BERT_PRONUNCIATION_CONFIDENCE", "0.85")))
        )
        self.support_server_url = os.getenv(
            "SUPPORT_SERVER_URL", self.support_server_url
        ).strip()
        self.max_text_length = int(os.getenv("MAX_TEXT_LENGTH", "80"))
        self.control_api_enabled = os.getenv("CONTROL_API_ENABLED", "false").lower() in ("1", "true", "yes", "on")
        self.control_api_entitlements_only = os.getenv(
            "CONTROL_API_ENTITLEMENTS_ONLY", "false"
        ).lower() in ("1", "true", "yes", "on")
        self.control_api_url = os.getenv("CONTROL_API_URL", "http://127.0.0.1:8767").strip()
        self.control_api_secret = os.getenv("CONTROL_API_SECRET", "").strip()
        self.control_notify_socket = os.getenv("CONTROL_NOTIFY_SOCKET", str(Path(__file__).resolve().parents[1] / "data" / "control-notify.sock")).strip()
        self.official_radio_enabled = os.getenv(
            "OFFICIAL_RADIO_ENABLED", "true"
        ).lower() in ("1", "true", "yes", "on")
        self.official_radio_name = os.getenv(
            "OFFICIAL_RADIO_NAME", self.official_radio_name
        ).strip() or self.official_radio_name
        self.official_radio_playlist_url = os.getenv(
            "OFFICIAL_RADIO_PLAYLIST_URL", self.official_radio_playlist_url
        ).strip()
        self.voice_message_enabled = os.getenv("VOICE_MESSAGE_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        self.whisper_model = os.getenv("WHISPER_MODEL", "small").strip()
        self.whisper_device = os.getenv("WHISPER_DEVICE", "cpu").strip()
        self.whisper_compute_type = os.getenv("WHISPER_COMPUTE_TYPE", "int8").strip()
        self.whisper_language = os.getenv("WHISPER_LANGUAGE", "ja").strip() or "ja"
        self.voice_message_max_bytes = int(os.getenv("VOICE_MESSAGE_MAX_BYTES", str(10 * 1024 * 1024)))
        self.hourly_chime_enabled = os.getenv("HOURLY_CHIME_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        self.hourly_chime_message = os.getenv("HOURLY_CHIME_MESSAGE", "読み上げちゃんが0時をお知らせします。")
        self.hourly_chime_audio_path = os.getenv("HOURLY_CHIME_AUDIO_PATH", "").strip()
        self.hourly_chime_timezone = os.getenv("HOURLY_CHIME_TIMEZONE", "Asia/Tokyo").strip() or "Asia/Tokyo"
        self.performance_monitoring_enabled = os.getenv("PERFORMANCE_MONITORING_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        self.performance_machine_id = os.getenv("PERFORMANCE_MACHINE_ID", self.discord_application_id or "primary").strip() or "primary"
        self.performance_sample_seconds = max(5.0, float(os.getenv("PERFORMANCE_SAMPLE_SECONDS", "10")))


if __name__ == "__main__":
    Config()
