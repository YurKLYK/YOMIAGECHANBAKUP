import asyncio
import logging
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands


def _tsukemono_mode_enabled() -> bool:
    """Tsukemono Edition (TTS-free) mode switch.

    Reads the process environment first, then the .env files Config would
    load (YOMIAGE_ENV_FILE, then working/.env), because the mode must be
    known before optional TTS-adjacent imports happen.
    """
    keys = ("YOMIAGE_TSUKEMONO", "TSUKEMONO_EDITION")
    for key in keys:
        if os.environ.get(key, "").strip().lower() in ("1", "true", "yes", "on"):
            return True
    candidates = []
    if os.environ.get("YOMIAGE_ENV_FILE"):
        candidates.append(Path(os.environ["YOMIAGE_ENV_FILE"]))
    candidates.append(Path(__file__).resolve().parent / ".env")
    for candidate in candidates:
        try:
            for line in candidate.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, _, value = line.partition("=")
                if name.strip() in keys and value.strip().strip("\"'").lower() in (
                    "1", "true", "yes", "on",
                ):
                    return True
        except OSError:
            continue
    return False


TSUKEMONO_MODE = _tsukemono_mode_enabled()

if TSUKEMONO_MODE:
    # Tsukemono: no VOICEVOX ENGINE HTTP client and no RVC/Gradio client.
    requests = None
    Client = None
else:
    import requests
    from gradio_client import Client

from src.cogs import feedback_cog
from src.custom_emojis import render as ui_emoji

from src import (
    checker,
    audio_upload_service,
    ambient_audio,
    ambient_views,
    autojoin_views,
    config,
    anomaly_reporter,
    background_tasks,
    admin_views,
    admin_service,
    announcement_views,
    command_timer,
    entry_commands,
    event_handlers,
    interaction_errors,
    control_api_sync,
    settings_db_bridge,
    dashboard_snapshot,
    dashboard_service,
    earthquake_service,
    chime_service,
    guild_tts_manager,
    logging_setup,
    music_player,
    music_service,
    music_views,
    message_events,
    menu_handlers,
    ohitashi_settings_views,
    personal_settings_views,
    plan_access,
    pinned_menu_service,
    voice_views,
    media,
    paths,
    performance_monitor,
    congestion_monitor,
    performance_events,
    voice_connection,
    voice_state_events,
    user_data_db,
    rate_limiter,
    radio_service,
    radio_views,
    restart_state,
    settings_views,
    system_message_format,
    tts_fallback_views,
)

if TSUKEMONO_MODE:
    lightweight_tts = None
    voice_message_transcriber = None
    voice_service = None
    tts_cache = None
    voicevox_core_tts = None
else:
    from src import (
        lightweight_tts,
        tts_cache,
        voice_message_transcriber,
        voice_service,
        voicevox_core_tts,
    )

if __name__ == "__main__":
    os.umask(0o077)
    log_path = logging_setup.configure_logging()
    logger = logging.getLogger("yomiage")
    logger.info("Bot process starting; log=%s", log_path)
    bot_started_at = int(__import__("time").time())
    config = config.Config()
    user_data_db.init_db()
    paths.ensure_runtime_directories()
    # Tsukemono: never construct any TTS backend (VOICEVOX CORE /
    # OpenJTalk / whisper / RVC). See tsukemono_edition/INTEGRATION.md.
    core_tts = (
        voicevox_core_tts.VoicevoxCoreTTS(config)
        if config.tts_backend == "core" and not TSUKEMONO_MODE
        else None
    )
    light_tts = None
    if config.lightweight_tts_enabled and not TSUKEMONO_MODE:
        try:
            light_tts = lightweight_tts.LightweightTTS()
            print("Lightweight TTS ready: OpenJTalk")
        except RuntimeError as error:
            print(f"軽量音声を無効化しました: {error}")
    voice_transcriber = (
        voice_message_transcriber.VoiceMessageTranscriber(config)
        if config.voice_message_enabled and not TSUKEMONO_MODE
        else None
    )
    rvc_client = None
    if not config.rvc_disabled and not TSUKEMONO_MODE:
        try:
            rvc_client = Client(f"http://{config.rvc_host}:{config.rvc_port}/")
            rvc_client.httpx_auth = (
                None  # hack : 定義されていない値を読み取ろうとするエラー修正
            )
            rvc_client.predict(
                f"{config.rvc_default_model}",
                0,
                0,
                api_name="/infer_change_voice",
            )
        except Exception as error:
            rvc_client = None
            config.rvc_disabled = True
            print(f"RVCに接続できないため無効化しました: {error}")

    guild_tts_manager_module = guild_tts_manager
    guild_tts_manager = guild_tts_manager.guild_tts_manager()
    perf_monitor = performance_monitor.PerformanceMonitor(
        machine_id=config.performance_machine_id,
        enabled=config.performance_monitoring_enabled,
        interval=config.performance_sample_seconds,
    )
    congestion_observer = congestion_monitor.CongestionObserver(config.performance_machine_id)
    congestion_admission = None
    if config.control_api_enabled and config.control_api_secret:
        congestion_admission = congestion_monitor.CongestionAdmission(
            congestion_observer, base_url=config.control_api_url,
            secret=config.control_api_secret,
        )
        voice_connection.configure_admission(congestion_admission)
    reclaimed_wavs = guild_tts_manager.cleanup_stale_wavs(
        paths.WAV_DIR, older_than_seconds=0
    )
    if reclaimed_wavs:
        print(f"Cleaned up {reclaimed_wavs} orphaned temporary WAV file(s).")
    music_players = {}
    music_mode_guilds = set()
    mixed_mode_guilds = set()
    pending_autojoin_choices = {}
    pending_setting_uploads = {}
    voice_message_rate = rate_limiter.SlidingWindowLimiter(
        window_seconds=60,
        limits={"user": 3, "guild": 20},
    )
    text_reading_rate = rate_limiter.SlidingWindowLimiter(
        window_seconds=10,
        limits={"user": 6, "guild": 30},
    )
    audio_trigger_rate = rate_limiter.SlidingWindowLimiter(
        window_seconds=10,
        limits={"user": 3, "guild": 12},
    )
    public_menu_rate = rate_limiter.SlidingWindowLimiter(
        window_seconds=10,
        limits={"user": 2, "channel": 6},
    )
    voice_message_semaphore = asyncio.Semaphore(2)

    def remove_managed_audio(path):
        """Delete an audio file only when it belongs to this bot's media tree."""
        if not path:
            return
        candidate = Path(str(path)).resolve()
        media_root = paths.CUSTOM_AUDIO_DIR.resolve()
        try:
            candidate.relative_to(media_root)
        except ValueError:
            return
        candidate.unlink(missing_ok=True)

    def allow_voice_message(guild_id, user_id):
        return voice_message_rate.allow(
            (guild_id, user_id),
            guild_id,
        )
    GLOBAL_DICTIONARY_REVIEWER_ID = config.bot_admin_user_id
    BOT_ADMIN_USER_ID = config.bot_admin_user_id

    class GlobalDictionaryReviewView(discord.ui.View):
        def __init__(self, request_id):
            super().__init__(timeout=None)
            self.request_id = request_id
            approve_button = discord.ui.Button(
                label="承認",
                style=discord.ButtonStyle.success,
                custom_id=f"global_dictionary:approve:{request_id}",
            )
            approve_button.callback = self.approve
            reject_button = discord.ui.Button(
                label="却下",
                style=discord.ButtonStyle.danger,
                custom_id=f"global_dictionary:reject:{request_id}",
            )
            reject_button.callback = self.reject
            self.add_item(approve_button)
            self.add_item(reject_button)

        async def _resolve(self, interaction, approved):
            if interaction.user.id != GLOBAL_DICTIONARY_REVIEWER_ID:
                await interaction.response.send_message(
                    "この申請を処理する権限がありません。", ephemeral=True
                )
                return
            result = user_data_db.resolve_global_dictionary_request(
                self.request_id, approved
            )
            if result is None:
                await interaction.response.send_message(
                    "この申請はすでに処理済みです。", ephemeral=True
                )
                return
            word, reading = result
            status = "承認" if approved else "却下"
            for child in self.children:
                child.disabled = True
            await interaction.response.edit_message(
                content=f"{status}済み: {word} → {reading}", view=self
            )

        async def approve(self, interaction):
            await self._resolve(interaction, True)

        async def reject(self, interaction):
            await self._resolve(interaction, False)

    def build_speaker_choices():
        if TSUKEMONO_MODE:
            # Tsukemono: no speakers, and no ENGINE /speakers request.
            return []
        def is_talk_style(style):
            # Some VOICEVOX versions expose singing and frame-decoder styles
            # through the same /speakers endpoint. They cannot synthesize
            # ordinary chat text and must not become Discord choices.
            style_type = str(style.get("type") or "").strip().lower()
            return style_type not in {"frame_decode", "sing", "singing"}

        fallback_choices = [
            app_commands.Choice(name="四国めたん (ノーマル)", value=2),
            app_commands.Choice(name="ずんだもん (ノーマル)", value=3),
            app_commands.Choice(name="春日部つむぎ (ノーマル)", value=8),
            app_commands.Choice(name="雨晴はう (ノーマル)", value=10),
        ]
        if config.tts_backend == "core":
            # CORE runs in this process, so there is no Engine /speakers API.
            return fallback_choices
        try:
            response = requests.get(
                f"http://{config.voicevox_host}:{config.voicevox_port}/speakers",
                timeout=5,
            )
            response.raise_for_status()
            speakers = response.json()
            choices = []
            for speaker in speakers:
                if not isinstance(speaker, dict):
                    continue
                speaker_name = speaker.get("name", "Speaker")
                for style in speaker.get("styles", []):
                    if not isinstance(style, dict):
                        continue
                    if not is_talk_style(style):
                        continue
                    style_id = style.get("id")
                    style_name = style.get("name", "style")
                    if style_id is None:
                        continue
                    choices.append(
                        app_commands.Choice(
                            name=f"{speaker_name} / {style_name}", value=int(style_id)
                        )
                    )
            if choices:
                return choices[:25]
        except Exception as e:
            print(f"VoiceVox speaker list fetch failed: {e}")
        return fallback_choices

    voicevox_speaker_choices = build_speaker_choices()
    voicevox_all_speaker_choices = voicevox_speaker_choices
    if core_tts is not None:
        try:
            normal_speakers = asyncio.run(core_tts.normal_speaker_choices())
            if normal_speakers:
                voicevox_all_speaker_choices = [
                    app_commands.Choice(name=name, value=style_id)
                    for style_id, name in normal_speakers
                ]
                # Discord limits slash-command choices to 25 entries.
                voicevox_speaker_choices = voicevox_all_speaker_choices[:25]
                print(f"VOICEVOX CORE normal speakers: {len(normal_speakers)} found")
        except Exception as error:
            print(f"VOICEVOX CORE speaker metadata unavailable: {error}")
    discord_access_token = config.discord_access_token
    discord_application_id = config.discord_application_id

    ffmpeg_path = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
    if ffmpeg_path is None:
        possible_paths = [
            r"C:\ffmpeg\bin\ffmpeg.exe",
            r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
            r"C:\Program Files\Git\usr\bin\ffmpeg.exe",
            r"C:\Users\YukiSannn\AppData\Local\Temp\ffmpeg\ffmpeg-master-latest-win64-gpl\bin\ffmpeg.exe",
        ]
        for candidate in possible_paths:
            if os.path.exists(candidate):
                ffmpeg_path = candidate
                break

    if ffmpeg_path is None:
        print("ffmpeg not found. Please install ffmpeg and ensure it is available on PATH.")
    else:
        print(f"ffmpeg path: {ffmpeg_path}")
    ytdlp_path = paths.find_executable("yt-dlp")
    if ytdlp_path is None:
        print("yt-dlp not found. Install requirements with the same Python used to run the bot.")
    else:
        print(f"yt-dlp path: {ytdlp_path}")

    from src.free_plan_grants import FreePlanGrants
    free_plan_grants = FreePlanGrants(paths.DB_PATH)
    entitlement_store = plan_access.PlanAccessStore(config.bot_admin_user_id, free_plan_grants)
    if congestion_admission is not None:
        congestion_admission.plan_access = entitlement_store
    if TSUKEMONO_MODE:
        from tsukemono.voice_stub import TsukemonoVoicePlayback

        voice_playback = TsukemonoVoicePlayback(
            guild_tts_manager=guild_tts_manager,
            ffmpeg_path=ffmpeg_path,
        )
    else:
        voice_playback = voice_service.VoiceService(
            config,
            user_data_db,
            paths,
            core_tts,
            guild_tts_manager,
            ffmpeg_path,
            rvc_client,
            plan_access=entitlement_store,
            lightweight_tts=light_tts,
            tts_cache=tts_cache.TTSCache(
                config.tts_cache_dir or paths.TTS_CACHE_DIR,
                enabled=config.tts_cache_enabled and not TSUKEMONO_MODE,
                max_bytes=config.tts_cache_max_bytes,
                ttl_seconds=config.tts_cache_ttl_seconds,
            ),
        )
    asyncio.run(voice_playback.tts_cache.initialize())
    asyncio.run(voice_playback.tts_cache.cleanup())
    play_text = voice_playback.play
    schedule_play_text = voice_playback.schedule
    if TSUKEMONO_MODE:
        # Tsukemono: text is never synthesized. schedule_play_text becomes
        # a no-op that still admits the event (so separately configured
        # join sounds / audio triggers keep working) and still plays an
        # intro audio file when one was attached (e.g. dice effects).
        def schedule_play_text(guild, text, **kwargs):  # noqa: F811
            intro_audio_path = kwargs.get("intro_audio_path")
            if intro_audio_path and guild is not None:
                voice_client = getattr(guild, "voice_client", None)
                if voice_client is not None and voice_client.is_connected():
                    try:
                        from src.deferred_audio import DeferredFFmpegAudio

                        guild_tts_manager.enqueue(
                            voice_client,
                            guild,
                            DeferredFFmpegAudio(
                                intro_audio_path, executable=ffmpeg_path
                            ),
                        )
                    except Exception:
                        logger.exception("tsukemono: intro audio enqueue failed")
            on_result = kwargs.get("on_result")
            if on_result is not None:
                try:
                    on_result("ignored")
                except Exception:
                    logger.exception("tsukemono: on_result callback failed")
            return True

        async def play_text(*args, **kwargs):  # noqa: F811
            return None

    intents = discord.Intents.all()
    intents.members = False
    intents.presences = False
    client_options = {
        "intents": intents,
        "allowed_mentions": discord.AllowedMentions.none(),
    }
    if config.discord_shard_count > 1:
        # Each host runs one explicitly assigned shard. This prevents two
        # hosts using the same token from handling the same guild events.
        client = commands.AutoShardedBot(
            **client_options,
            command_prefix=("y!", "!"),
            help_command=None,
            shard_count=config.discord_shard_count,
            shard_ids=[config.discord_shard_id],
        )
        print(
            f"Discord shard mode: {config.discord_shard_id + 1}/"
            f"{config.discord_shard_count}"
        )
    else:
        client = commands.Bot(
            **client_options,
            command_prefix=("y!", "!"),
            help_command=None,
        )
    tree = client.tree
    client.yomiage_admin_id = BOT_ADMIN_USER_ID
    client.yomiage_extensions = (
        # Tsukemono: no hot-reload sync cog (it swaps TTS classes) and no
        # CCFOLIA keys cog (CCFOLIA is disabled in the beta config).
        ("src.cogs.music_prefix_cog",)
        if TSUKEMONO_MODE
        else (
            "src.cogs.sync_cog",
            "src.cogs.music_prefix_cog",
            "src.cogs.ccfolia_keys_cog",
        )
    )
    admin_anomalies = anomaly_reporter.AdminAnomalyReporter(
        client, BOT_ADMIN_USER_ID
    )
    client.yomiage_anomaly_reporter = admin_anomalies
    interaction_errors.install_component_error_handlers(admin_anomalies)
    guild_tts_manager.anomaly_reporter = admin_anomalies
    radio_manager = radio_service.RadioManager(
        client,
        user_data_db,
        voice_connection.connect_voice_channel,
        voice_connection.disconnect_voice_channel,
        entitlement_store,
        ffmpeg_path=ffmpeg_path,
        ytdlp_path=ytdlp_path,
        official_name=config.official_radio_name,
        official_playlist_url=(
            config.official_radio_playlist_url
            if config.official_radio_enabled else ""
        ),
        tts_manager=guild_tts_manager,
    )
    voice_playback.anomaly_reporter = admin_anomalies
    async def announce_music_track(guild_id, track):
        guild = client.get_guild(guild_id)
        if guild is not None:
            await music_service.announce_now_playing(guild, user_data_db, track)
            if user_data_db.get_music_title_announce_enabled(guild_id):
                template = user_data_db.get_system_message_template(guild_id, "music_title")
                schedule_play_text(
                    guild,
                    system_message_format.format_system_message(
                        template,
                        user_data_db.SYSTEM_MESSAGE_DEFAULTS["music_title"],
                        title=track.title,
                    ),
                    allow_music=True,
                )

    def get_music_player(guild_id):
        player = music_players.get(guild_id)
        if player is None:
            player = music_player.MusicPlayer(
                asyncio.get_running_loop(),
                ffmpeg_path,
                ytdlp_path or "yt-dlp",
                guild_id=guild_id,
                tts_manager=guild_tts_manager,
                on_track_start=lambda track: announce_music_track(guild_id, track),
                anomaly_reporter=admin_anomalies,
            )
            music_players[guild_id] = player
        return player

    ambient_registry = ambient_audio.AmbientRegistry(ambient_audio.AmbientClipCache())
    perf_monitor.ambient_registry = ambient_registry
    open_ambient_menu = ambient_views.create_ambient_menu_handler(
        ambient_registry, user_data_db, get_music_player, guild_tts_manager,
        music_mode_guilds, mixed_mode_guilds,
    )

    async def apply_dashboard_command(command):
        return await dashboard_service.apply_command(
            command,
            client=client,
            user_data_db=user_data_db,
            config=config,
            paths=paths,
            media=media,
            speaker_choices=voicevox_all_speaker_choices,
            music_mode_guilds=music_mode_guilds,
            mixed_mode_guilds=mixed_mode_guilds,
            schedule_play_text=schedule_play_text,
            remove_managed_audio=remove_managed_audio,
            global_dictionary_review_view=GlobalDictionaryReviewView,
            global_dictionary_reviewer_id=GLOBAL_DICTIONARY_REVIEWER_ID,
            plan_access=entitlement_store,
            music_players=music_players,
            radio_manager=radio_manager,
            ffmpeg_path=ffmpeg_path,
        )

    from src.ccfolia_webhook import CCFoliaWebhookLogger

    ccfolia_webhook_logger = CCFoliaWebhookLogger()
    ccfolia_results = {}

    async def send_ccfolia_log(
        guild, character, message, portrait_url, log_channel_id
    ):
        return await ccfolia_webhook_logger.send(
            guild, character, message, portrait_url, log_channel_id
        )

    async def apply_ccfolia_message(item):
        settings = user_data_db.authenticate_ccfolia_key_hash(
            str(item.get("key_hash", ""))
        )
        if settings is None and item.get("key"):
            # Drain relay items created before key hashes replaced raw keys.
            settings = user_data_db.authenticate_ccfolia_key(str(item.get("key", "")))
        if not settings:
            return "invalid_key"
        if not settings.get("enabled"):
            return "disabled"
        if str(item.get("guild_id", settings["guild_id"])) != str(settings["guild_id"]):
            return "invalid_key"
        guild = client.get_guild(int(settings["guild_id"]))
        if guild is None:
            return "guild_unavailable"
        def remember(result):
            ccfolia_results[guild.id] = {
                "result": result,
                "usage_date": datetime.now(ZoneInfo("Asia/Tokyo")).date().isoformat(),
            }
            return result
        character = str(item.get("character", "")).strip()[:100]
        message = str(item.get("message", "")).strip()[:1000]
        if not character or not message:
            return "invalid_message"
        message_type = item.get("message_type", "chat")
        dice_outcome = item.get("dice_outcome")
        if (
            message_type not in {"chat", "dice"}
            or dice_outcome not in {None, "critical", "fumble"}
            or (message_type != "dice" and dice_outcome is not None)
        ):
            return "invalid_message"
        log_channel_id = settings.get("log_channel_id")
        async def log_message():
            if not log_channel_id:
                return False
            return await send_ccfolia_log(
                guild, character, message, item.get("portrait_url"), log_channel_id
            )

        if guild.voice_client is None or not guild.voice_client.is_connected():
            logged = await log_message()
            return remember("logged" if logged else "not_in_voice")
        if guild.id in music_mode_guilds and guild.id not in mixed_mode_guilds:
            logged = await log_message()
            return remember("logged" if logged else "music_only")
        speaker = user_data_db.ccfolia_character_speaker(guild.id, character)
        from src.ccfolia_service import DICE_EFFECT_TRIGGERS, daily_limit_milliseconds
        plan = entitlement_store.plan_for(
            settings.get("owner_user_id") or getattr(guild, "owner_id", None)
        )
        daily_limit_ms = daily_limit_milliseconds(plan)
        usage_date = datetime.now(ZoneInfo("Asia/Tokyo")).date().isoformat()
        if (
            daily_limit_ms is not None
            and user_data_db.get_ccfolia_daily_usage(guild.id, usage_date) >= daily_limit_ms
        ):
            await log_message()
            ccfolia_results[guild.id] = {
                "result": "daily_limit", "usage_date": usage_date
            }
            return "daily_limit"

        def reserve_usage(duration_ms):
            if daily_limit_ms is None:
                return True
            accepted, _ = user_data_db.reserve_ccfolia_usage(
                guild.id, usage_date, duration_ms,
                limit_milliseconds=daily_limit_ms,
            )
            if accepted:
                usage_reservation[0] = duration_ms
            return accepted

        usage_reservation = [None]

        def rollback_usage(duration_ms):
            if usage_reservation[0] is not None:
                user_data_db.release_ccfolia_usage(guild.id, usage_date, duration_ms)
                usage_reservation[0] = None

        def completed(result):
            ccfolia_results[guild.id] = {
                "result": result, "usage_date": usage_date
            }

        normalized_message = normalize_read_text(message, guild_id=guild.id)
        if not schedule_play_text(
            guild, normalized_message, speaker=speaker, engine="voicevox",
            before_enqueue=reserve_usage, on_result=completed,
            rollback_enqueue=rollback_usage,
            intro_audio_path=(
                user_data_db.get_wav_trigger(
                    guild.id, DICE_EFFECT_TRIGGERS[dice_outcome]
                ) if dice_outcome else None
            ),
        ):
            logged = await log_message()
            return remember("logged" if logged else "queue_full")
        # Start synthesis before waiting for Discord's webhook API. Webhook
        # discovery/creation can require extra round trips and must not hold up
        # the voice queue. Keep awaiting it to preserve logging result semantics.
        logged = await log_message()
        accepted_status = "queued_and_logged" if logged else "queued"
        remember(accepted_status)
        return accepted_status

    def build_dashboard_snapshot():
        snapshot = dashboard_snapshot.build_dashboard_snapshot(
            client,
            user_data_db,
            voicevox_all_speaker_choices,
            bot_started_at,
            radio_manager,
            voice_playback,
            perf_monitor,
        )
        for guild_data in snapshot["guilds"]:
            guild = client.get_guild(int(guild_data["id"]))
            identity = user_data_db.get_ccfolia_status_identity(guild_data["id"])
            if identity is None:
                continue
            connected = bool(
                guild and guild.voice_client and guild.voice_client.is_connected()
            )
            plan_owner = user_data_db.get_ccfolia_plan_owner(guild_data["id"])
            plan = entitlement_store.plan_for(
                plan_owner or getattr(guild, "owner_id", None)
            )
            from src.ccfolia_service import daily_limit_milliseconds
            daily_limit_ms = daily_limit_milliseconds(plan)
            usage_date = datetime.now(ZoneInfo("Asia/Tokyo")).date().isoformat()
            used_ms = user_data_db.get_ccfolia_daily_usage(
                guild_data["id"], usage_date
            )
            guild_data["ccfolia_status"] = {
                **identity,
                "voice_connected": connected,
                "music_only": bool(
                    guild and guild.id in music_mode_guilds
                    and guild.id not in mixed_mode_guilds
                ),
                "plan": plan,
                "daily_limit_seconds": (
                    None if daily_limit_ms is None else daily_limit_ms // 1000
                ),
                "daily_used_seconds": used_ms // 1000,
                "daily_remaining_seconds": (
                    None if daily_limit_ms is None
                    else max(0, daily_limit_ms - used_ms) // 1000
                ),
                "last_result": (
                    ccfolia_results.get(int(guild_data["id"]), {}).get("result")
                    if ccfolia_results.get(int(guild_data["id"]), {}).get("usage_date")
                    == datetime.now(ZoneInfo("Asia/Tokyo")).date().isoformat()
                    else None
                ),
            }
        return snapshot

    async def update_bot_presence():
        await background_tasks.update_public_presence(client, user_data_db)

    restart_voice_state_path = paths.RESTART_VOICE_STATE_PATH
    restart_state.install_signal_handlers(
        client,
        restart_voice_state_path,
        music_mode_guilds,
        mixed_mode_guilds,
        music_players,
    )

    def hourly_chime_enabled():
        value = user_data_db.get_bot_state("hourly_chime_enabled")
        return config.hourly_chime_enabled if value is None else value == "1"

    def guild_voice_message_enabled(guild_id):
        value = user_data_db.get_guild_voice_message_enabled(guild_id)
        return config.voice_message_enabled if value is None else value

    def hourly_chime_message():
        return user_data_db.get_bot_state("hourly_chime_message", config.hourly_chime_message)

    async def play_hourly_chime(current_time=None):
        await chime_service.play_hourly_chime(
            current_time,
            voice_clients=client.voice_clients,
            music_mode_guilds=music_mode_guilds,
            mixed_mode_guilds=mixed_mode_guilds,
            user_data_db=user_data_db,
            default_enabled=hourly_chime_enabled(),
            default_message=hourly_chime_message(),
            guild_tts_manager=guild_tts_manager,
            ffmpeg_path=ffmpeg_path,
            schedule_play_text=schedule_play_text,
        )

    async def report_startup_failure(kind, message, error):
        try:
            await admin_anomalies.report(kind, message, error=error)
        except Exception:
            logger.exception("Startup error reporting failed: kind=%s", kind)

    async def rotate_congestion_voice(guild_id):
        guild = client.get_guild(guild_id)
        if guild is None or guild.voice_client is None or not guild.voice_client.is_connected():
            return False
        if guild_id in radio_manager.stations:
            await radio_manager.stop(guild_id, reason="congestion_rotation")
        await radio_manager.leave(guild_id, disconnect=False)
        voice = guild.voice_client
        disconnected = await voice_connection.disconnect_voice_channel(
            guild, reason="congestion_rotation",
        )
        if disconnected or voice is not None and not voice.is_connected():
            guild_tts_manager.clear(guild_id, voice)
            voice_playback.reset_voice_session(guild_id, reason="congestion_rotation")
            music_mode_guilds.discard(guild_id)
            mixed_mode_guilds.discard(guild_id)
            player = music_players.pop(guild_id, None)
            if player:
                player.close()
            ambient_registry.close(guild_id)
            return True
        return False

    async def on_ready():
        performance_events.set_glitch_callback(None)
        perf_monitor.start(client, voice_playback, guild_tts_manager, music_mode_guilds, mixed_mode_guilds)
        if config.control_api_enabled and config.control_api_secret:
            congestion_task = getattr(client, "congestion_observer_task", None)
            if congestion_task is None or congestion_task.done():
                client.congestion_observer_task = admin_anomalies.supervise(
                    lambda: congestion_monitor.run_observer(
                        congestion_observer, perf_monitor,
                        base_url=config.control_api_url, secret=config.control_api_secret,
                    ),
                    "congestion_observer",
                )
            reconcile_task = getattr(client, "congestion_reconcile_task", None)
            if congestion_admission is not None and (reconcile_task is None or reconcile_task.done()):
                client.congestion_reconcile_task = admin_anomalies.supervise(
                    lambda: congestion_admission.run_reconcile(client),
                    "congestion_slots",
                )
            rotation_task = getattr(client, "congestion_rotation_task", None)
            if congestion_admission is not None and (rotation_task is None or rotation_task.done()):
                client.congestion_rotation_task = admin_anomalies.supervise(
                    lambda: congestion_admission.run_rotation(client, rotate_congestion_voice),
                    "congestion_rotation",
                )
        # Presence is independent of optional radio/view initialization. Start
        # its existing supervised loop first so an unrelated failure cannot
        # leave the status permanently stale.
        presence_task = getattr(client, "presence_task", None)
        if presence_task is None or presence_task.done():
            client.presence_task = admin_anomalies.supervise(
                lambda: background_tasks.presence_loop(client, update_bot_presence),
                "presence",
            )
        cache_task = getattr(client, "tts_cache_cleanup_task", None)
        if cache_task is None or cache_task.done():
            client.tts_cache_cleanup_task = admin_anomalies.supervise(
                lambda: voice_playback.tts_cache.cleanup_loop(), "tts_cache_cleanup"
            )
        if config.ccfolia_enabled and not config.control_api_enabled:
            await ccfolia_api.start(config.ccfolia_host, config.ccfolia_port)
        await radio_manager.start_official()
        await radio_manager.start_playlist_radios()
        await radio_manager.ensure_all_station_forums()
        if (
            radio_manager._official_task is not None
            and not hasattr(client, "official_radio_task_watched")
        ):
            admin_anomalies.watch_task(
                radio_manager._official_task, "official_radio"
            )
            client.official_radio_task_watched = True
        print("Bot started!")
        print(
            f"https://discord.com/api/oauth2/authorize?client_id={discord_application_id}&permissions=3148864&scope=bot%20applications.commands"
        )
        if not getattr(client, "yomiage_extensions_loaded", False):
            extension_errors = []
            for extension in client.yomiage_extensions:
                if extension not in client.extensions:
                    try:
                        await client.load_extension(extension)
                    except commands.ExtensionError as error:
                        extension_errors.append((extension, error))
                        print(
                            f"Cog extension load failed: {extension} "
                            f"{type(error).__name__}: {error}"
                        )
            client.yomiage_extensions_loaded = not extension_errors
            if not extension_errors:
                print(f"Cog extensions loaded: {', '.join(client.yomiage_extensions)}")
        for request_id in user_data_db.list_pending_global_dictionary_request_ids():
            client.add_view(GlobalDictionaryReviewView(request_id))
        if not hasattr(client, "slow_tts_fallback_view"):
            client.slow_tts_fallback_view = tts_fallback_views.SlowTTSFallbackView(
                user_data_db
            )
            client.add_view(client.slow_tts_fallback_view)
        if not hasattr(client, "pinned_reading_menu_view"):
            client.pinned_reading_menu_view = pinned_menu_service.PinnedReadingMenuView(
                pinned_menu_command
            )
            client.add_view(client.pinned_reading_menu_view)
        if not hasattr(client, "pinned_menu_onboarding_view"):
            client.pinned_menu_onboarding_view = pinned_menu_service.PinnedMenuOnboardingView(
                lambda interaction: setting_command(interaction, action="pinned_menu")
            )
            client.add_view(client.pinned_menu_onboarding_view)
        if not hasattr(client, "announcement_control_views"):
            client.announcement_control_views = tuple(
                announcement_views.create_announcement_view(user_data_db, kind)
                for kind in ("maintenance", "update")
            )
            for announcement_view in client.announcement_control_views:
                client.add_view(announcement_view)
        if not hasattr(client, "persistent_operation_views"):
            try:
                client.persistent_operation_views = register_persistent_operation_views()
            except Exception as error:
                logger.exception("Persistent operation view registration failed")
                await report_startup_failure(
                    "startup_operation_views_error",
                    "操作メニューの永続View登録に失敗しました。",
                    error,
                )
        if not hasattr(client, "slow_tts_notice_audio_ready"):
            client.slow_tts_notice_audio_ready = True
            if not TSUKEMONO_MODE and await voice_playback.prepare_slow_tts_notice_audio():
                print("遅延案内音声を事前生成しました")
        dashboard_task = getattr(client, "dashboard_sync_task", None)
        if config.control_api_enabled and (dashboard_task is None or dashboard_task.done()):
            if not config.control_api_secret:
                raise RuntimeError("CONTROL_API_SECRET is required when CONTROL_API_ENABLED=true")
            if config.control_api_entitlements_only:
                client.dashboard_sync_task = admin_anomalies.supervise(
                    lambda: control_api_sync.run_entitlement_loop(
                        base_url=config.control_api_url,
                        secret=config.control_api_secret,
                        update_entitlements=entitlement_store.replace,
                        build_status=lambda: dashboard_snapshot.build_public_bot_status(
                            client, user_data_db, bot_started_at
                        ),
                        application_id=config.discord_application_id,
                        build_performance=lambda: perf_monitor.latest,
                    ),
                    "control_api_entitlements",
                )
                print("Control API entitlement-only sync enabled")
            else:
                bridge_task = getattr(client, "settings_db_bridge_task", None)
                if bridge_task is None or bridge_task.done():
                    client.settings_db_bridge_task = admin_anomalies.supervise(
                        lambda: settings_db_bridge.run_database_bridge(
                            user_data_db._DB_PATH,
                            Path(config.control_notify_socket).with_name("settings.sock"),
                        ),
                        "settings_db_bridge",
                    )
                client.dashboard_sync_task = admin_anomalies.supervise(
                    lambda: control_api_sync.run_control_loop(
                        base_url=config.control_api_url,
                        secret=config.control_api_secret,
                        socket_path=Path(config.control_notify_socket),
                        apply_command=apply_dashboard_command,
                        build_snapshot=build_dashboard_snapshot,
                        result_store=user_data_db,
                        update_entitlements=entitlement_store.replace,
                        apply_ccfolia_message=apply_ccfolia_message,
                    ),
                    "control_api_sync",
                )
            print("Control API sync enabled")
        elif not config.control_api_enabled:
            print("Control API is disabled; web settings sync is unavailable")
        hourly_chime_task = getattr(client, "hourly_chime_task", None)
        if hourly_chime_task is None or hourly_chime_task.done():
            client.hourly_chime_task = admin_anomalies.supervise(
                lambda: background_tasks.hourly_chime_loop(
                    client, config.hourly_chime_timezone, play_hourly_chime
                ),
                "hourly_chime",
            )
        timer_task = getattr(client, "timer_task", None)
        if timer_task is None or timer_task.done():
            client.timer_task = admin_anomalies.supervise(
                lambda: background_tasks.timer_loop(
                    client,
                    user_data_db,
                    music_mode_guilds,
                    mixed_mode_guilds,
                    schedule_play_text,
                ),
                "timer",
            )
        eew_task = getattr(client, "eew_task", None)
        if eew_task is None or eew_task.done():
            client.eew_task = admin_anomalies.supervise(
                lambda: earthquake_service.eew_websocket_loop(
                    client,
                    user_data_db,
                    music_mode_guilds,
                    mixed_mode_guilds,
                    schedule_play_text,
                ),
                "earthquake_alert",
            )
        try:
            await update_bot_presence()
        except (discord.HTTPException, OSError) as error:
            logger.warning("Initial presence update failed: %s", error, exc_info=True)
            await report_startup_failure(
                "startup_presence_error",
                "起動時のステータス更新に失敗しました。",
                error,
            )
        voice_restore_task = getattr(client, "voice_restore_task", None)
        if voice_restore_task is None:
            client.voice_restore_task = asyncio.create_task(
                restart_state.restore_voice_connections(
                    client,
                    restart_voice_state_path,
                    music_mode_guilds,
                    mixed_mode_guilds,
                    get_music_player,
                    user_data_db.get_guild_mix_settings,
                ),
                name="restore-voice-connections",
            )
            admin_anomalies.watch_task(client.voice_restore_task, "voice_restore")
        checkpoint_task = getattr(client, "voice_state_checkpoint_task", None)
        if checkpoint_task is None or checkpoint_task.done():
            client.voice_state_checkpoint_task = admin_anomalies.supervise(
                lambda: restart_state.persist_voice_connections_loop(
                    client,
                    restart_voice_state_path,
                    music_mode_guilds,
                    mixed_mode_guilds,
                    music_players,
                    startup_restore_task=client.voice_restore_task,
                ),
                "voice_state_checkpoint",
            )
        if TSUKEMONO_MODE:
            from tsukemono.guard import assert_no_tts_loaded

            assert_no_tts_loaded()
            if tsukemono_manager is not None:
                for voice_client in list(client.voice_clients):
                    guild = getattr(voice_client, "guild", None)
                    if guild is not None:
                        tsukemono_manager.attach_voice_client(guild.id, voice_client)
        if not getattr(client, "commands_synced", False):
            await tree.sync()
            client.commands_synced = True

    def build_info_embed(title, description):
        embed = discord.Embed(title=title, description=description, color=0x2B8A3E)
        return embed

    def normalize_read_text(text, guild_id=None, user_id=None):
        guild = client.get_guild(guild_id) if guild_id is not None else None
        effective_max_length = entitlement_store.read_length_limit(user_id, guild=guild)
        return normalize_read_text_content(text, guild_id, user_id, effective_max_length)

    async def normalize_read_text_async(text, guild_id=None, user_id=None):
        guild = client.get_guild(guild_id) if guild_id is not None else None
        effective_max_length = entitlement_store.read_length_limit(user_id, guild=guild)
        return await asyncio.to_thread(
            normalize_read_text_content, text, guild_id, user_id, effective_max_length
        )

    def normalize_read_text_content(text, guild_id, user_id, effective_max_length):
        from src.romaji_reading import convert_romaji_words
        from src.tts_text import render_custom_emojis

        read_names = user_data_db.get_guild_read_custom_emoji_names(guild_id) if guild_id is not None else False
        content = render_custom_emojis(text, read_custom_emoji_names=read_names)
        if guild_id is not None:
            content = user_data_db.apply_dictionary(content, guild_id, user_id)
        content = checker.replace_urls(content)
        content = convert_romaji_words(content)
        if effective_max_length is not None and len(content) > effective_max_length:
            content = content[0:effective_max_length] + "以下省略"
        return content

    from src.ccfolia_service import CCFoliaService

    ccfolia_api = CCFoliaService(
        client, user_data_db, voice_playback, normalize_read_text,
        blocked=lambda guild_id: guild_id in music_mode_guilds and guild_id not in mixed_mode_guilds,
        log_message=send_ccfolia_log,
        plan_access=entitlement_store,
    )
    original_client_close = client.close

    async def close_with_ccfolia():
        cache_task = getattr(client, "tts_cache_cleanup_task", None)
        if cache_task is not None:
            cache_task.cancel()
            await asyncio.gather(cache_task, return_exceptions=True)
        await ccfolia_api.close()
        await original_client_close()

    client.close = close_with_ccfolia

    async def dictionary_add_global_command(
        interaction: discord.Interaction, word: str, reading: str
    ):
        if interaction.guild is None:
            await interaction.response.send_message(
                "このコマンドはサーバー内で使ってください。", ephemeral=True
            )
            return
        word, reading = word.strip(), reading.strip()
        if not word or not reading or len(word) > 100 or len(reading) > 100:
            await interaction.response.send_message(
                "単語と読み方は100文字以内で指定してください。", ephemeral=True
            )
            return
        request_id = user_data_db.create_global_dictionary_request(
            interaction.guild.id, interaction.user.id, word, reading
        )
        try:
            reviewer = await client.fetch_user(GLOBAL_DICTIONARY_REVIEWER_ID)
            await reviewer.send(
                f"全体辞書の申請 #{request_id}\n"
                f"単語: {word}\n読み方: {reading}\n"
                f"申請者: {interaction.user} ({interaction.user.id})\n"
                f"サーバー: {interaction.guild.name} ({interaction.guild.id})",
                view=GlobalDictionaryReviewView(request_id),
            )
        except discord.HTTPException:
            await interaction.response.send_message(
                "申請は保存しましたが、承認者へのDM送信に失敗しました。", ephemeral=True
            )
            return
        await interaction.response.send_message(
            "全体辞書への登録を申請しました。承認後に反映されます。", ephemeral=True
        )

    @app_commands.choices(speaker=voicevox_speaker_choices)
    async def join_command(
        interaction: discord.Interaction,
        speaker: app_commands.Choice[int] | None = None,
    ):
        if interaction.guild is None or interaction.user.voice is None:
            await interaction.response.send_message(
                "先に、ボイスチャンネルに接続してください。", ephemeral=True
            )
            return

        target_voice_channel = interaction.user.voice.channel
        voice_client = interaction.guild.voice_client
        def user_still_in_target():
            current = interaction.guild.get_member(interaction.user.id)
            return (
                current is not None
                and current.voice is not None
                and current.voice.channel is not None
                and current.voice.channel.id == target_voice_channel.id
            )

        if voice_client is not None and voice_client.is_connected():
            if voice_client.channel.id == target_voice_channel.id:
                if interaction.guild.id not in music_mode_guilds:
                    await interaction.response.send_message(
                        "すでに読み上げモードで同じボイスチャンネルへ接続しています。",
                        ephemeral=True,
                    )
                    return
                await interaction.response.defer()
                message = "読み上げモードへ切り替えました。CCFOLIAの読み上げもこのモードで使えます。"
            else:
                permissions = interaction.user.guild_permissions
                if not (permissions.administrator or permissions.move_members):
                    await interaction.response.send_message(
                        "別のVCへBotを移動する権限がありません。", ephemeral=True
                    )
                    return
                await interaction.response.defer()
                voice_playback.reset_voice_session(
                    interaction.guild.id,
                    reason=f"join_command_move user={interaction.user.id}",
                )
                await voice_connection.move_voice_channel(
                    interaction.guild,
                    target_voice_channel,
                    validator=user_still_in_target,
                    reason=f"join_command user={interaction.user.id}",
                )
                message = "ボイスチャンネルを移動しました。"
        else:
            await interaction.response.defer()
            try:
                voice_connection.invalidate_voice_requests(
                    interaction.guild.id,
                    reason=f"join_command user={interaction.user.id}",
                )
                await voice_connection.connect_voice_channel(
                    target_voice_channel,
                    validator=user_still_in_target,
                    reason=f"join command user={interaction.user.id}",
                    requester=interaction.user,
                )
            except RuntimeError as error:
                await interaction.edit_original_response(content=str(error))
                return
            message = "ボイスチャットに接続しました。CCFOLIAの読み上げもこのモードで使えます。"
        user_data_db.set_guild_read_channel(interaction.guild.id, interaction.channel_id)
        if interaction.guild.id in music_mode_guilds and not ambient_registry.active(interaction.guild.id):
            voice_playback.reset_voice_session(
                interaction.guild.id,
                reason=f"switch_to_reading user={interaction.user.id}",
            )
        music_mode_guilds.discard(interaction.guild.id)
        mixed_mode_guilds.discard(interaction.guild.id)
        if ambient_registry.active(interaction.guild.id):
            previous_music_player = music_players.get(interaction.guild.id)
            if previous_music_player:
                previous_music_player.stop()
                previous_music_player.set_mixing_enabled(True)
        else:
            previous_music_player = music_players.pop(interaction.guild.id, None)
            if previous_music_player:
                previous_music_player.close()
        if interaction.response.is_done():
            await interaction.edit_original_response(content=message)
        else:
            await interaction.response.send_message(message)
        speaker_id = None if speaker is None else int(speaker.value)
        schedule_play_text(
            interaction.guild,
            "接続しました。",
            speaker=speaker_id,
            user_id=interaction.user.id,
        )

    async def leave_command(interaction: discord.Interaction):
        if interaction.guild is None:
            await interaction.response.send_message(
                "このコマンドはサーバー内で使ってください。", ephemeral=True
            )
            return
        voice_client = interaction.guild.voice_client
        if voice_client is None:
            await interaction.response.send_message(
                "Botはボイスチャンネルに接続していません。", ephemeral=True
            )
            return
        same_channel = (
            interaction.user.voice is not None
            and interaction.user.voice.channel.id == voice_client.channel.id
        )
        if not (interaction.user.guild_permissions.administrator or same_channel):
            await interaction.response.send_message(
                "Botと同じボイスチャンネルに参加してから実行してください。", ephemeral=True
            )
            return
        guild_tts_manager.clear(interaction.guild.id, voice_client)
        voice_playback.reset_voice_session(
            interaction.guild.id,
            reason=f"leave_command user={interaction.user.id}",
        )
        music_mode_guilds.discard(interaction.guild.id)
        mixed_mode_guilds.discard(interaction.guild.id)
        player = music_players.pop(interaction.guild.id, None)
        if player:
            player.close()
        ambient_registry.close(interaction.guild.id)
        await interaction.response.defer()
        await voice_connection.disconnect_voice_channel(
            interaction.guild,
            reason=f"leave_command user={interaction.user.id}",
        )
        await interaction.edit_original_response(content="切断しました。")

    (
        music_join_command,
        music_mix_join_command,
        music_mix_settings_command,
        music_play_command,
        music_queue_command,
        music_pause_command,
        music_resume_command,
        music_skip_command,
        music_stop_command,
        music_leave_command,
        music_loop_command,
        music_play_autocomplete,
        music_search_count_command,
        music_seamless_command,
        music_quality_command,
        music_command,
    ) = music_service.create_music_handlers(
        user_data_db=user_data_db,
        music_mode_guilds=music_mode_guilds,
        mixed_mode_guilds=mixed_mode_guilds,
        music_players=music_players,
        guild_tts_manager=guild_tts_manager,
        get_music_player=get_music_player,
        music_views=music_views,
        reset_voice_session=voice_playback.reset_voice_session,
        ambient_registry=ambient_registry,
        ambient_menu=open_ambient_menu,
    )

    (
        handle_prefix_admin_command,
        *_unused_admin_slash_commands,
    ) = admin_service.create_admin_handlers(
        client=client,
        user_data_db=user_data_db,
        restart_state=restart_state,
        restart_voice_state_path=restart_voice_state_path,
        music_mode_guilds=music_mode_guilds,
        mixed_mode_guilds=mixed_mode_guilds,
        music_players=music_players,
        update_bot_presence=update_bot_presence,
        admin_views=admin_views,
        bot_admin_user_id=BOT_ADMIN_USER_ID,
        paths=paths,
        media=media,
        voice_playback=voice_playback,
        plan_access=entitlement_store,
        performance_monitor=perf_monitor,
        control_api_url=config.control_api_url if config.control_api_enabled else None,
        control_api_secret=config.control_api_secret if config.control_api_enabled else None,
        congestion_observer=congestion_observer,
    )

    async def help_command(interaction: discord.Interaction):
        embed = build_info_embed("使い方", "`/menu` から使いたい操作を選びます。")
        embed.add_field(name="読み上げ・音楽", value="先にVCへ参加し、`/menu` から読み上げ接続、音楽操作、同時再生、タイマーを選べます。再生中の曲やモードは「現在の状態」で確認できます。", inline=False)
        embed.add_field(name="ラジオ", value="`/menu` の「ラジオを聞く」で選局、「ラジオ」で放送、「自分の局を管理」でリンク更新や削除ができます。", inline=False)
        embed.add_field(name="個人設定", value="`/personal` で話者、速度、ピッチ、辞書、BOOSTを変更します。", inline=False)
        embed.add_field(name="フィードバック", value="`/feedback` またはメニューから、不具合や要望を運営へ送れます。", inline=False)
        embed.add_field(name="投票特典", value="`/menu` の「投票特典」または `/vote` から投票すると、次回投票まで読み上げが少し優先されます。", inline=False)
        if (
            interaction.guild is not None
            and interaction.user.guild_permissions.administrator
        ):
            embed.add_field(name="サーバー設定", value="`/setting` で読み上げ、音声トリガー、時報を管理します。\nhttps://yomiagechan.party/dashboard/", inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def vote_command(interaction: discord.Interaction):
        active = entitlement_store.has_vote_priority(interaction.user.id)
        embed = build_info_embed(
            "Top.gg 投票特典",
            (
                "投票特典は現在有効です。読み上げがLITE相当の優先度で処理されます。"
                if active
                else "Top.ggに投票すると、次回投票できる時刻まで読み上げが少し優先されます。反映まで少し待ってください。"
            ),
        )
        embed.add_field(
            name="現在の状態",
            value="優先処理中" if active else "未投票または有効期限切れ",
            inline=False,
        )
        view = discord.ui.View(timeout=300)
        view.add_item(
            discord.ui.Button(
                label="Top.ggで投票",
                emoji=ui_emoji("✅"),
                url=f"https://top.gg/bot/{discord_application_id}/vote",
            )
        )
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    timer_command = command_timer.create_timer_handler(user_data_db)

    audio_uploads = audio_upload_service.AudioUploadService(
        pending_setting_uploads, user_data_db, media, paths.CUSTOM_AUDIO_DIR,
        remove_managed_audio, plan_access=entitlement_store, ffmpeg_path=ffmpeg_path,
    )
    request_audio_upload = audio_uploads.request

    # Tsukemono: メニュー生成時点ではまだ manager/store が無いため、
    # 後段で埋める holder 経由でダッキング設定・状態を渡す。
    _tsukemono_ui = {}

    async def unified_settings_menu(interaction: discord.Interaction,
                                    section: str = "home"):
        """おひたしEdition 統合設定画面（自動音量調整・サーバー・個人）。"""
        store = _tsukemono_ui.get("store")
        manager = _tsukemono_ui.get("manager")
        if interaction.guild is None:
            await interaction.response.send_message(
                "この設定はサーバー内で使用してください。", ephemeral=True
            )
            return
        if store is None or manager is None:
            await interaction.response.send_message(
                "設定は現在利用できません。", ephemeral=True
            )
            return
        is_admin = bool(
            interaction.user.guild_permissions.administrator
        )
        if section in ("ducking", "server") and not is_admin:
            await interaction.response.send_message(
                "管理者権限が必要です。", ephemeral=True
            )
            return

        def server_view_factory(nav_items_factory):
            return settings_views.create_settings_view(
                user_data_db,
                voicevox_all_speaker_choices,
                music_mix_settings_command,
                lightweight_tts_available=light_tts is not None,
                configure_pinned_menu=configure_pinned_reading_menu,
                request_audio_upload=request_audio_upload,
                remove_managed_audio=remove_managed_audio,
                plan_access=entitlement_store,
                request_global_dictionary=dictionary_add_global_command,
                client=client,
                radio_manager=radio_manager,
                congestion_observer=congestion_observer,
                application_id=config.discord_application_id,
                nav_items_factory=nav_items_factory,
            )

        def personal_panel_factory(nav_items_factory):
            return personal_settings_views.create_personal_settings_panel(
                user_data_db,
                voicevox_all_speaker_choices,
                interaction.guild.id,
                interaction.user.id,
                nav_items_factory=nav_items_factory,
            )

        embed, view = ohitashi_settings_views.create_unified_settings(
            guild_id=interaction.guild.id,
            user_id=interaction.user.id,
            is_admin=is_admin,
            ducking_settings=store.load_settings(interaction.guild.id),
            save_ducking_settings=store.save_settings,
            on_ducking_changed=lambda gid, s: manager.refresh_guild(gid),
            server_view_factory=server_view_factory,
            personal_panel_factory=personal_panel_factory,
            section=section,
        )
        await interaction.response.send_message(
            embed=embed, view=view, ephemeral=True
        )
        view.message = await interaction.original_response()

    async def setting_command(interaction: discord.Interaction, action: str | None = None):
        if interaction.guild is None:
            await interaction.response.send_message(
                "この設定はサーバー内で使用してください。", ephemeral=True
            )
            return
        if TSUKEMONO_MODE and action is None:
            # 統合設定画面のサーバー設定セクションを開く。非管理者は
            # 従来どおり自分のラジオ局管理パネルへ。
            if interaction.user.guild_permissions.administrator:
                await unified_settings_menu(interaction, section="server")
            else:
                await interaction.response.send_message(
                    "自分で作成したラジオ局を管理できます。",
                    view=radio_views.RadioOwnerSettingsPanel(radio_manager),
                    ephemeral=True,
                )
            return
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "自分で作成したラジオ局を管理できます。",
                view=radio_views.RadioOwnerSettingsPanel(radio_manager), ephemeral=True,
            )
            return
        embed = build_info_embed(
            "サーバー設定",
            "変更したい項目を選びます。音声トリガーと時報もここで管理できます。",
        )
        view = settings_views.create_settings_view(
            user_data_db,
            voicevox_all_speaker_choices,
            music_mix_settings_command,
            lightweight_tts_available=light_tts is not None,
            configure_pinned_menu=configure_pinned_reading_menu,
            request_audio_upload=request_audio_upload,
            remove_managed_audio=remove_managed_audio,
            plan_access=entitlement_store,
            request_global_dictionary=dictionary_add_global_command,
            client=client,
            radio_manager=radio_manager,
            congestion_observer=congestion_observer,
            application_id=config.discord_application_id,
        )
        if action is not None:
            await view.run_action(interaction, action)
            return
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        view.message = await interaction.original_response()

    async def personal_settings_command(interaction: discord.Interaction):
        if interaction.guild is None:
            await interaction.response.send_message(
                "この設定はサーバー内で使用してください。", ephemeral=True
            )
            return
        if TSUKEMONO_MODE:
            # 統合設定画面の個人設定セクションを開く（BOOSTは出さない）。
            await unified_settings_menu(interaction, section="personal")
            return
        await interaction.response.defer(ephemeral=True)
        boost_status = None
        if config.control_api_enabled and config.control_api_secret:
            try:
                boost_status = await control_api_sync.request_server_boost(
                    config.control_api_url,
                    config.control_api_secret,
                    interaction.guild.id,
                    interaction.user.id,
                    "status",
                )
            except Exception as error:
                print(f"BOOST status failed: {error}")

        async def update_boost(guild_id, user_id, action):
            return await control_api_sync.request_server_boost(
                config.control_api_url,
                config.control_api_secret,
                guild_id,
                user_id,
                action,
            )

        embed, view = personal_settings_views.create_personal_settings_panel(
            user_data_db,
            voicevox_all_speaker_choices,
            interaction.guild.id,
            interaction.user.id,
            boost_status=boost_status,
            boost_request=update_boost if boost_status is not None else None,
        )
        await interaction.edit_original_response(embed=embed, view=view)
        view.message = await interaction.original_response()

    async def ducking_settings_menu(interaction: discord.Interaction):
        # /tsukemono は統合設定画面の自動音量調整セクションへのエイリアス。
        await unified_settings_menu(interaction, section="ducking")

    def ducking_status_text(guild_id):
        store = _tsukemono_ui.get("store")
        manager = _tsukemono_ui.get("manager")
        if store is None:
            return None
        settings = store.load_settings(guild_id)
        mode = getattr(settings, "mode", "bot")
        if not getattr(settings, "enabled", False) or mode == "off":
            return "自動音量調整：無効"
        mode_label = {"bot": "Botのみ", "human": "人間のみ",
                      "both": "Bot＋人間"}.get(mode, mode)
        if mode in ("bot", "both") and not getattr(
                settings, "target_bot_ids", ()):
            return f"自動音量調整：有効（{mode_label}・対象Bot未設定）"
        controller = manager.controller_for(guild_id) if manager else None
        if controller is not None and getattr(controller, "active", False):
            reason = {"bot": "読み上げBot発話中", "human": "人間発話中",
                      "both": "Bot＋人間発話中"}.get(
                          getattr(controller, "reason", None), "発話中")
            return f"自動音量調整：作動中（{reason}・音量を下げています）"
        waiting = getattr(controller, "human_waiting", None)
        if controller is not None and callable(waiting) and waiting():
            onset = getattr(settings, "human_onset_delay_seconds", 3.0)
            return (f"自動音量調整：発話検知中"
                    f"（{onset:g}秒続いたら下げます）")
        return f"自動音量調整：有効（{mode_label}）"

    menu_command, pinned_menu_command, register_persistent_operation_views = (
        menu_handlers.create_menu_handlers(
            client=client,
            user_data_db=user_data_db,
            voice_views=voice_views,
            music_views=music_views,
            checker=checker,
            feedback_cog=feedback_cog,
            public_menu_rate=public_menu_rate,
            music_mode_guilds=music_mode_guilds,
            mixed_mode_guilds=mixed_mode_guilds,
            music_players=music_players,
            vote_command=vote_command,
            build_info_embed=build_info_embed,
            join_command=join_command,
            leave_command=leave_command,
            normalize_read_text=normalize_read_text,
            schedule_play_text=schedule_play_text,
            music_command=music_command,
            timer_command=timer_command,
            personal_settings_command=personal_settings_command,
            setting_command=setting_command,
            help_command=help_command,
            music_join_command=music_join_command,
            music_mix_join_command=music_mix_join_command,
            music_mix_settings_command=music_mix_settings_command,
            music_play_command=music_play_command,
            music_queue_command=music_queue_command,
            music_pause_command=music_pause_command,
            music_resume_command=music_resume_command,
            music_skip_command=music_skip_command,
            music_stop_command=music_stop_command,
            music_leave_command=music_leave_command,
            music_loop_command=music_loop_command,
            music_search_count_command=music_search_count_command,
            music_seamless_command=music_seamless_command,
            music_quality_command=music_quality_command,
            ambient_menu=open_ambient_menu,
            ambient_registry=ambient_registry,
            radio_manager=radio_manager,
            congestion_observer=congestion_observer,
            congestion_admission=congestion_admission,
            application_id=config.discord_application_id,
            ducking_settings=unified_settings_menu if TSUKEMONO_MODE else None,
            ducking_status=ducking_status_text if TSUKEMONO_MODE else None,
        )
    )

    async def configure_pinned_reading_menu(
        interaction: discord.Interaction, category_id: int, channel_name: str
    ):
        """Create or update the optional server-owned reading menu channel."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await pinned_menu_service.configure_pinned_menu(
                interaction,
                user_data_db,
                pinned_menu_command,
                category_id,
                channel_name,
                panel_view=client.persistent_operation_views[1],
            )
        except (ValueError, discord.Forbidden, discord.HTTPException) as error:
            await interaction.edit_original_response(
                content=f"常設メニューを設定できませんでした: {error}"
            )
            return
        await interaction.edit_original_response(content=result)

    entry_commands.register_entry_commands(
        tree,
        menu_command,
        setting_command,
        personal_settings_command,
        vote_command,
    )

    # ---- Tsukemono Edition: external-TTS-bot ducking wiring ----
    tsukemono_manager = None
    if TSUKEMONO_MODE:
        from tsukemono.discord_adapter import TsukemonoDuckingManager
        from tsukemono.guard import assert_no_tts_loaded
        from tsukemono.store import TsukemonoStore

        assert_no_tts_loaded()
        _tsukemono_db_path = os.environ.get("TSUKEMONO_DB_PATH", "").strip() or str(
            paths.DATA_DIR / "tsukemono.db"
        )
        Path(_tsukemono_db_path).parent.mkdir(parents=True, exist_ok=True)
        tsukemono_store = TsukemonoStore(_tsukemono_db_path)

        def _tsukemono_mixers(guild_id):
            """All live mixers that may carry music/radio/ambient audio."""
            found = []
            seen = set()

            def _add(mixer):
                if mixer is not None and id(mixer) not in seen:
                    seen.add(id(mixer))
                    found.append(mixer)

            _add(guild_tts_manager_module.mixer_dict.get(guild_id))
            _add(guild_tts_manager_module.blocked_mixer_dict.get(guild_id))
            player = music_players.get(guild_id)
            if player is not None:
                _add(getattr(player, "mixer", None))
            listener_mixers = getattr(radio_manager, "listener_mixers", {}) or {}
            _add(listener_mixers.get(guild_id))
            return [mixer for mixer in found if not getattr(mixer, "closed", False)]

        def _tsukemono_primary_target(guild_id):
            settings = tsukemono_store.load_settings(guild_id)
            ids = getattr(settings, "target_bot_ids", ()) or ()
            return int(ids[0]) if ids else 0

        tsukemono_manager = TsukemonoDuckingManager(
            get_settings=tsukemono_store.load_settings,
            get_mixer=_tsukemono_mixers,
            own_user_id=lambda: client.user.id if client.user else None,
            on_stats=lambda guild_id, stats: tsukemono_store.save_stats(
                guild_id, _tsukemono_primary_target(guild_id), stats
            ),
        )
        # Packet detection needs the voice client attached after every
        # connect/move; voice_connection is the single choke point.
        voice_connection.configure_tsukemono_attach(
            tsukemono_manager.attach_voice_client
        )
        _tsukemono_ui["store"] = tsukemono_store
        _tsukemono_ui["manager"] = tsukemono_manager
        logger.info("Tsukemono Edition mode: TTS disabled, ducking manager ready")

        @tree.command(
            name="tsukemono",
            description="設定（自動音量調整・サーバー設定・個人設定）",
        )
        async def tsukemono_command(interaction: discord.Interaction):
            await ducking_settings_menu(interaction)

    async def on_guild_join(guild):
        if TSUKEMONO_MODE:
            # 常設読み上げメニューは Tsukemono では案内しない。
            return
        view = pinned_menu_service.PinnedMenuOnboardingView(
            lambda interaction: setting_command(interaction, action="pinned_menu")
        )
        await pinned_menu_service.offer_pinned_menu(guild, view)

    client.add_listener(on_guild_join, "on_guild_join")

    AutojoinModeView = autojoin_views.create_autojoin_mode_view(
        pending_autojoin_choices=pending_autojoin_choices,
        music_mode_guilds=music_mode_guilds,
        mixed_mode_guilds=mixed_mode_guilds,
        music_players=music_players,
        get_music_player=get_music_player,
        user_data_db=user_data_db,
        voice_connection=voice_connection,
        radio_manager=radio_manager,
        radio_views=radio_views,
    )

    async def on_voice_state_update(member, before, after):
        if tsukemono_manager is not None:
            await tsukemono_manager.on_voice_state_update(member, before, after)
        if member.id == client.user.id and before.channel is not None and after.channel is None:
            ambient_registry.close(member.guild.id)
        station = radio_manager.stations.get(member.guild.id)
        if station is not None:
            source_channel_id = station.voice_channel_id
            if member.id == client.user.id and (
                after.channel is None or after.channel.id != source_channel_id
            ):
                await radio_manager.stop(
                    member.guild.id, reason="source_voice_disconnected"
                )
            elif member.id == client.user.id and (after.mute or after.suppress):
                notice_channel = member.guild.get_channel(station.announcement_channel_id)
                if notice_channel is not None:
                    try:
                        await notice_channel.send(
                            "⏹️ Botがサーバーミュートまたは発言抑制されたため、ラジオ配信を停止しました。",
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                    except (discord.Forbidden, discord.HTTPException):
                        pass
                await radio_manager.stop(member.guild.id, reason="source_server_muted")
            elif (
                not member.bot
                and after.channel is not None
                and after.channel.id == source_channel_id
                and (before.channel is None or before.channel.id != source_channel_id)
            ):
                notice_channel = member.guild.get_channel(station.announcement_channel_id)
                if notice_channel is not None:
                    try:
                        await notice_channel.send(
                            f"📻 {member.display_name}さんへ: このVCは現在ラジオ配信中です。"
                            "音声は他のDiscordサーバーへリアルタイム配信されます。",
                            allowed_mentions=discord.AllowedMentions.none(),
                            delete_after=30,
                        )
                    except (discord.Forbidden, discord.HTTPException):
                        pass
        if (
            member.id == client.user.id
            and before.channel is not None
            and after.channel is None
            and member.guild.id in radio_manager.listener_station
        ):
            radio_manager.detach_listener(member.guild.id)
        await voice_state_events.handle_voice_state_update(
            member,
            before,
            after,
            client=client,
            user_data_db=user_data_db,
            guild_tts_manager=guild_tts_manager,
            music_mode_guilds=music_mode_guilds,
            mixed_mode_guilds=mixed_mode_guilds,
            music_players=music_players,
            pending_autojoin_choices=pending_autojoin_choices,
            get_music_player=get_music_player,
            autojoin_mode_view=AutojoinModeView,
            schedule_play_text=schedule_play_text,
            reset_slow_tts_notice=voice_playback.reset_slow_tts_notice,
            reset_voice_session=voice_playback.reset_voice_session,
            support_server_url=config.support_server_url,
            anomaly_reporter=admin_anomalies,
            ffmpeg_path=ffmpeg_path,
        )

    async def on_message(message):
        if await handle_prefix_admin_command(message):
            return
        if await radio_manager.relay_forum_message(message):
            return
        if not message.author.bot:
            context = await client.get_context(message)
            if context.valid:
                await client.invoke(context)
                return
        if await audio_uploads.handle(message):
            return
        if tsukemono_manager is not None:
            # Human text feeds the reading-duration estimate only;
            # handle_reading_message below keeps audio triggers working
            # while its text path no-ops via the schedule wrapper.
            await tsukemono_manager.on_message(message)
        await message_events.handle_reading_message(
            message,
            music_mode_guilds=music_mode_guilds,
            mixed_mode_guilds=mixed_mode_guilds,
            user_data_db=user_data_db,
            guild_tts_manager=guild_tts_manager,
            ffmpeg_path=ffmpeg_path,
            voice_transcriber=voice_transcriber,
            guild_voice_message_enabled=guild_voice_message_enabled,
            allow_voice_message=allow_voice_message,
            voice_message_semaphore=voice_message_semaphore,
            schedule_play_text=schedule_play_text,
            normalize_read_text=normalize_read_text_async,
            checker=checker,
            bot_user_id=getattr(client.user, "id", None),
            allow_text_message=lambda guild_id, user_id: text_reading_rate.allow(
                user_id, guild_id
            ),
            allow_audio_trigger=lambda guild_id, user_id: audio_trigger_rate.allow(
                user_id, guild_id
            ),
        )

    async def on_app_command_error(
        interaction: discord.Interaction, error: app_commands.AppCommandError
    ):
        message, code, trace, reportable = interaction_errors.describe_command_error(interaction, error)
        logger.warning("command_error code=%s trace=%s command=%s error=%s", code, trace, getattr(interaction.command, "qualified_name", "unknown"), type(getattr(error, "original", error)).__name__)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            pass
        if reportable is not None:
            await admin_anomalies.report(
                "slash_command_error",
                "スラッシュコマンドの実行に失敗しました。",
                error=reportable,
                guild=interaction.guild,
                channel=interaction.channel,
                details=f"code={code} trace={trace} command={getattr(interaction.command, 'qualified_name', 'unknown')} user={interaction.user.id}",
            )

    async def on_error(event_method: str, *_args, **_kwargs):
        error = sys.exc_info()[1]
        if error is None:
            error = RuntimeError(f"Discordイベント {event_method} で不明なエラー")
        print(f"Discord event failed: {event_method}: {type(error).__name__}: {error}")
        await admin_anomalies.report(
            "discord_event_error",
            f"Discordイベント「{event_method}」の処理に失敗しました。",
            error=error,
        )

    event_handlers.register_event_handlers(
        client,
        tree,
        on_ready,
        on_voice_state_update,
        on_message,
        on_app_command_error,
        on_error,
    )

    client.run(discord_access_token)
