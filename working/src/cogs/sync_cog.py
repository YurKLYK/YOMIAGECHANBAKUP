"""開発者コマンドで稼働中の Bot を同期する。"""

import asyncio
import contextlib
import importlib
import logging
import pkgutil
import sys
import time
from collections import defaultdict
from pathlib import Path

import discord
from discord.ext import commands

from src.anomaly_reporter import AdminAnomalyReporter
from src.i18n import ui, ui_join, ui_send, locale_context
from src.logging_setup import configure_logging
from src import user_data_db


configure_logging()
logger = logging.getLogger(__name__)


def _watch_reload_task(bot, coroutine, label):
    task = asyncio.create_task(coroutine, name=ui('ui.8b4143332613', v0=label))
    reporter = getattr(bot, "yomiage_anomaly_reporter", None)
    if reporter is not None:
        reporter.watch_task(task, label)
    else:
        def finished(completed):
            if completed.cancelled():
                return
            error = completed.exception()
            if error is not None:
                logger.error(
                    "ysync background task failed: %s", label,
                    exc_info=(type(error), error, error.__traceback__),
                )

        task.add_done_callback(finished)
    return task


def discover_cog_extensions() -> tuple[str, ...]:
    """Return every public module in ``src.cogs`` as an extension name."""

    package = importlib.import_module("src.cogs")
    discovered = {
        module.name
        for module in pkgutil.iter_modules(
            package.__path__,
            prefix=ui('ui.9971e5c308e6', v0=package.__name__),
        )
        if not module.name.rsplit(".", 1)[-1].startswith("_")
    }
    return tuple(sorted(discovered))


def _reload_persistent_music_views(bot, runtime):
    """既存の ViewStore 登録を解除してから、新しい永続 View を登録する。"""
    for persistent_view in getattr(bot, "persistent_operation_views", ()):
        # discord.py 2.7 には remove_view() がない。
        stop = getattr(persistent_view, "stop", None)
        if callable(stop):
            stop()
    register_views = getattr(runtime, "register_persistent_operation_views", None)
    if register_views is not None:
        bot.persistent_operation_views = register_views()

    tree = getattr(runtime, "tree", None)
    if tree is not None:
        tree.remove_command("audio")
        return 1
    return 0


def _reload_radio_service(bot, runtime):
    """稼働中の局とリスナーを保持したまま radio manager を更新する。"""
    reloaded_ui_modules = 0
    radio_service_module = getattr(runtime, "radio_service", None)
    radio_manager = getattr(runtime, "radio_manager", None)
    if radio_service_module is not None and radio_manager is not None:
        radio_service_module = importlib.reload(radio_service_module)
        runtime.radio_service = radio_service_module
        radio_manager.__class__ = radio_service_module.RadioManager
        radio_manager.plan_access = getattr(runtime, "entitlement_store", None)
        radio_manager.ffmpeg_path = getattr(runtime, "ffmpeg_path", None)
        radio_manager.ytdlp_path = getattr(runtime, "ytdlp_path", None)
        radio_manager.tts_manager = getattr(runtime, "guild_tts_manager", None)
        if not hasattr(radio_manager, "listener_mixers"):
            radio_manager.listener_mixers = {}
        if not hasattr(radio_manager, "listener_mix_mode"):
            radio_manager.listener_mix_mode = {}
        if not hasattr(radio_manager, "_last_station_start"):
            radio_manager._last_station_start = {}
        if not hasattr(radio_manager, "_last_start_notification"):
            radio_manager._last_start_notification = {}
        config = getattr(runtime, "config", None)
        radio_manager.official_name = getattr(
            config,
            "official_radio_name",
            ui('ui.58b3d7470969'),
        )
        radio_manager.official_playlist_url = (
            getattr(
                config,
                "official_radio_playlist_url",
                "https://youtube.com/playlist?list=PLcL-y2B4gNaE",
            )
            if getattr(config, "official_radio_enabled", True) else ""
        )
        if not hasattr(radio_manager, "_official_task"):
            radio_manager._official_task = None
        if not hasattr(radio_manager, "_official_stop"):
            radio_manager._official_stop = __import__("threading").Event()
        if not hasattr(radio_manager, "_playlist_tasks"):
            radio_manager._playlist_tasks = {}
        if not hasattr(radio_manager, "_forum_webhooks"):
            radio_manager._forum_webhooks = {}
        if not hasattr(radio_manager, "_forum_message_rate"):
            radio_manager._forum_message_rate = (
                radio_service_module.SlidingWindowLimiter(
                    10, {"user": 8, "station": 40}
                )
            )
        for station in radio_manager.stations.values():
            station.__class__ = radio_service_module.RadioStation
            hub = station.hub
            # スレッドは生成時の _run 関数を保持する。キューを残して旧スレッドを停止する。
            hub._closed.set()
            hub._thread.join(timeout=1.0)
            hub.__class__ = radio_service_module._FrameHub
            hub._subscribers = {
                listener_id: (
                    value if isinstance(value, tuple) and len(value) == 2
                    else (value, "station")
                )
                for listener_id, value in hub._subscribers.items()
            }
            hub._closed = __import__("threading").Event()
            hub._has_subscribers = __import__("threading").Event()
            if hub._subscribers:
                hub._has_subscribers.set()
            if not hasattr(station.hub, "_broadcast_filter"):
                station.hub._broadcast_filter = (
                    radio_service_module._BroadcastRadioFilter()
                )
            if not hasattr(station.hub, "_am_filter"):
                station.hub._am_filter = radio_service_module._AMRadioFilter()
            if not hasattr(station.hub, "_fm_filter"):
                station.hub._fm_filter = radio_service_module._FMRadioFilter()
            if not hasattr(station.hub, "_sw_filter"):
                station.hub._sw_filter = (
                    radio_service_module._ShortwaveRadioFilter()
                )
            hub._thread = __import__("threading").Thread(
                target=hub._run,
                name="radio-pcm-hub",
                daemon=True,
            )
            hub._thread.start()
            if not hasattr(station, "quality_mode"):
                station.quality_mode = (
                    "high" if getattr(station, "high_quality", False) else "radio"
                )
            if not hasattr(station, "playlist_id"):
                station.playlist_id = None
            if not hasattr(station, "playlist_url"):
                station.playlist_url = ""
            if not hasattr(station, "home_guild_id"):
                station.home_guild_id = (
                    station.guild_id if station.guild_id > 0 else 0
                )
            if not hasattr(station, "forum_thread_id"):
                station.forum_thread_id = None
        official_station = radio_manager.stations.get(
            radio_service_module.OFFICIAL_STATION_ID
        )
        if official_station is not None:
            official_station.hub.radio_effect = True
            if not hasattr(official_station.hub, "_broadcast_filter"):
                official_station.hub._broadcast_filter = (
                    radio_service_module._BroadcastRadioFilter()
                )
            if not hasattr(official_station.hub, "_am_filter"):
                official_station.hub._am_filter = (
                    radio_service_module._AMRadioFilter()
                )
            official_station.high_quality = False
            official_station.quality_mode = "radio"
        radio_views_module = getattr(runtime, "radio_views", None)
        if radio_views_module is not None:
            radio_views_module = importlib.reload(radio_views_module)
            runtime.radio_views = radio_views_module
            reloaded_ui_modules += 1
        if radio_manager.official_playlist_url:
            _watch_reload_task(bot, radio_manager.start_official(), "radio_official_start")
        _watch_reload_task(bot, radio_manager.start_playlist_radios(), "radio_playlist_start")
        _watch_reload_task(bot, radio_manager.ensure_all_station_forums(), "radio_forum_sync")
        return reloaded_ui_modules, 1

    return reloaded_ui_modules, 0


def _reload_voice_runtime(bot, runtime, mixer_module):
    """VC と合成キューを維持しながら音声サービスのクラスを更新する。"""
    runtime_reload_count = 0
    # VoiceService と TTS manager は main.py で生成後も稼働し続ける。
    # インスタンスのクラスを差し替え、VC 接続・キュー・ミキサーを保ったまま
    # !ysync の修正を反映する。
    manager_module = sys.modules.get("src.guild_tts_manager")
    manager_instance = getattr(runtime, "guild_tts_manager", None)
    if manager_module is not None and manager_instance is not None:
        state_names = (
            "queue_dict",
            "active_dict",
            "mixer_dict",
            "blocked_mixer_dict",
            "speech_mixer_dict",
        )
        live_state = {
            name: getattr(manager_module, name)
            for name in state_names
            if hasattr(manager_module, name)
        }
        manager_module = importlib.reload(manager_module)
        for name, value in live_state.items():
            setattr(manager_module, name, value)
        manager_instance.__class__ = manager_module.guild_tts_manager
        manager_instance.anomaly_reporter = getattr(
            bot, "yomiage_anomaly_reporter", None
        )
        for guild_id, speech_mixer in live_state.get(
            "speech_mixer_dict", {}
        ).items():
            if mixer_module is not None:
                speech_mixer.__class__ = mixer_module.MusicSpeechMixer
            speech_mixer.guild_id = guild_id
            guild = bot.get_guild(guild_id)
            voice_client = getattr(guild, "voice_client", None)
            speech_mixer._on_foreground_error = (
                lambda error, current_guild_id=guild_id, voice=voice_client:
                manager_instance.report_playback_error(
                    getattr(voice, "loop", None), current_guild_id, error
                )
            )
        runtime_reload_count += 1

    voice_service_module = getattr(runtime, "voice_service", None)
    voice_playback = getattr(runtime, "voice_playback", None)
    cache = getattr(voice_playback, "tts_cache", None)
    if cache is not None:
        cache_module = importlib.import_module(type(cache).__module__)
        cache_module = importlib.reload(cache_module)
        cache.__class__ = cache_module.TTSCache
        cache.upgrade_runtime_state()
        cache_task = getattr(bot, "tts_cache_cleanup_task", None)
        if cache_task is None or cache_task.done():
            bot.tts_cache_cleanup_task = _watch_reload_task(
                bot, cache.cleanup_loop(), "tts-cache-cleanup"
            )
    core = getattr(runtime, "core_tts", None)
    if core is not None:
        core_module = importlib.import_module(type(core).__module__)
        core_module = importlib.reload(core_module)
        core.__class__ = core_module.VoicevoxCoreTTS
        core.upgrade_runtime_state()
    voice_playback = getattr(runtime, "voice_playback", None)
    light_module = getattr(runtime, "lightweight_tts", None)
    if light_module is not None:
        light_module = importlib.reload(light_module)
        engines = (
            getattr(runtime, "light_tts", None),
            getattr(voice_playback, "lightweight_tts", None),
        )
        for engine in engines:
            if engine is not None:
                engine.__class__ = light_module.LightweightTTS
        runtime_reload_count += 1
    if voice_service_module is not None and voice_playback is not None:
        voice_service_module = importlib.reload(voice_service_module)
        voice_playback.__class__ = voice_service_module.VoiceService
        upgrade_runtime_state = getattr(voice_playback, "upgrade_runtime_state", None)
        if callable(upgrade_runtime_state):
            upgrade_runtime_state()
        # main.py はイベントハンドラー用に bound method を別名で保持している。
        # クラスを更新しても既存の別名は旧関数を指すため、ここで再設定する。
        runtime.play_text = voice_playback.play
        runtime.schedule_play_text = voice_playback.schedule
        voice_playback.anomaly_reporter = getattr(
            bot, "yomiage_anomaly_reporter", None
        )
        # 設定だけの同期で BERT モデルを二重に確保しないよう、既存のモデルと
        # キャッシュを維持する。
        if not hasattr(voice_playback, "bert_pronunciation_corrector"):
            voice_playback.bert_pronunciation_corrector = None
        else:
            corrector = voice_playback.bert_pronunciation_corrector
            bert_module = sys.modules.get("src.bert_pronunciation")
            if corrector is not None and bert_module is not None:
                corrector.__class__ = bert_module.BertPronunciationCorrector
                corrector.upgrade_runtime_state()
                # 旧クラスのキャッシュ形式を引き継がず、依存関係の修復後に
                # 失敗していたモデル読み込みをすぐ再試行できる状態に戻す。
                corrector._cache.clear()
                corrector._unavailable = False
                corrector._last_load_failure = 0.0
        if not hasattr(voice_playback, "pronunciation_feedback_sessions"):
            voice_playback.pronunciation_feedback_sessions = defaultdict(
                lambda: defaultdict(list)
            )
        if not hasattr(voice_playback, "pronunciation_feedback_guilds"):
            voice_playback.pronunciation_feedback_guilds = {}
        runtime_reload_count += 1

    return runtime_reload_count


def reload_runtime_music_modules(bot: commands.Bot) -> int:
    """UI と長寿命サービスを実行順に再読込し、稼働中インスタンスを更新する。"""

    runtime = sys.modules.get("__main__")
    if runtime is None:
        return 0
    player_module = getattr(runtime, "music_player", None)
    if player_module is None:
        return 0

    # audio_mixer は music_player と guild_tts_manager の両方から使われる。
    # 先に再読み込みしないと、新しい呼び出し側が旧クラスを使い続ける。
    mixer_module = getattr(runtime, "audio_mixer", None)
    if mixer_module is None:
        mixer_module = sys.modules.get("src.audio_mixer")
    if mixer_module is not None:
        live_pcm_taps = getattr(mixer_module, "_pcm_taps", {})
        mixer_module = importlib.reload(mixer_module)
        mixer_module._pcm_taps = live_pcm_taps
        runtime.audio_mixer = mixer_module

    player_module = importlib.reload(player_module)
    reloaded_ui_modules = 0
    for attribute in (
        "music_views",
        "voice_views",
        "settings_views",
        "personal_settings_views",
    ):
        module = getattr(runtime, attribute, None)
        if module is not None:
            importlib.reload(module)
            reloaded_ui_modules += 1

    reloaded_ui_modules += _reload_persistent_music_views(bot, runtime)
    upgraded = 0
    player_module.MusicPlayer.default_anomaly_reporter = getattr(
        bot, "yomiage_anomaly_reporter", None
    )
    for player in getattr(runtime, "music_players", {}).values():
        if player.__class__.__module__ != player_module.__name__:
            continue
        player.__class__ = player_module.MusicPlayer
        if getattr(player, "loop_mode", "off") not in player_module.MusicPlayer.LOOP_MODES:
            player.loop_mode = "off"
        player._skip_requested = False
        player.anomaly_reporter = getattr(bot, "yomiage_anomaly_reporter", None)
        live_mixer = getattr(player, "mixer", None)
        if live_mixer is not None:
            if mixer_module is not None:
                live_mixer.__class__ = mixer_module.MusicSpeechMixer
            if not hasattr(live_mixer, "guild_id"):
                live_mixer.guild_id = getattr(player, "guild_id", None)
            live_mixer._on_foreground_error = (
                lambda error, current=player: current.tts_manager.report_playback_error(
                    current.loop, current.guild_id, error
                )
                if getattr(current, "tts_manager", None) is not None
                else None
            )
        upgraded += 1
    bot.yomiage_music_reload_count = upgraded
    bot.yomiage_ui_reload_count = reloaded_ui_modules
    runtime_reload_count = 0

    # 長時間動作するサービスもDBモジュールを参照しているため、サービスより先に
    # 同じモジュールを再読み込みしてマイグレーションを実行する。
    # 旧Cogからの最初の !ysync でも新しい再読み込み処理が有効になる。
    schema_module = sys.modules.get("src.user_data_schema")
    if schema_module is not None:
        importlib.reload(schema_module)
        runtime_reload_count += 1
    database_module = getattr(runtime, "user_data_db", None)
    if database_module is not None:
        database_module = importlib.reload(database_module)
        database_module.init_db()
        runtime.user_data_db = database_module
        runtime_reload_count += 1

    plan_module = getattr(runtime, "plan_access", None)
    entitlement_store = getattr(runtime, "entitlement_store", None)
    if plan_module is not None:
        plan_module = importlib.reload(plan_module)
        runtime.plan_access = plan_module
        if entitlement_store is not None:
            entitlement_store.__class__ = plan_module.PlanAccessStore
        runtime_reload_count += 1

    admin_module = getattr(runtime, "admin_service", None)
    admin_views_module = getattr(runtime, "admin_views", None)
    if admin_module is not None and admin_views_module is not None:
        admin_module = importlib.reload(admin_module)
        admin_views_module = importlib.reload(admin_views_module)
        runtime.admin_service = admin_module
        runtime.admin_views = admin_views_module
        handlers = admin_module.create_admin_handlers(
            client=runtime.client,
            user_data_db=runtime.user_data_db,
            restart_state=runtime.restart_state,
            restart_voice_state_path=runtime.restart_voice_state_path,
            music_mode_guilds=runtime.music_mode_guilds,
            mixed_mode_guilds=runtime.mixed_mode_guilds,
            update_bot_presence=runtime.update_bot_presence,
            admin_views=admin_views_module,
            bot_admin_user_id=runtime.BOT_ADMIN_USER_ID,
            paths=runtime.paths,
            media=runtime.media,
            voice_playback=runtime.voice_playback,
        )
        runtime.handle_prefix_admin_command = handlers[0]
        runtime_reload_count += 2

    announcement_module = getattr(runtime, "announcement_views", None)
    if announcement_module is not None:
        for view in getattr(bot, "announcement_control_views", ()):
            view.stop()
        announcement_module = importlib.reload(announcement_module)
        runtime.announcement_views = announcement_module
        bot.announcement_control_views = tuple(
            announcement_module.create_announcement_view(runtime.user_data_db, kind)
            for kind in ("maintenance", "update")
        )
        for view in bot.announcement_control_views:
            bot.add_view(view)
        runtime_reload_count += 1

    # 関数を直接 import する側より先に共有ヘルパーを再読み込みする。
    # 順序を誤ると、プロセス再起動まで旧処理が使われ続ける。
    for module_name in (
        "src.tts_text",
        "src.system_message_format",
        "src.bert_pronunciation",
        "src.pronunciation_feedback_views",
    ):
        module = sys.modules.get(module_name)
        if module is not None:
            importlib.reload(module)
            runtime_reload_count += 1

    # 起動中に huggingface_hub が更新された場合、以前の不完全な import が
    # XetAuthorizationError などの不足を残し、後続の BERT 再試行を妨げる。
    # エラー定義を再読み込みして、その状態を解消する。
    hf_errors = sys.modules.get("huggingface_hub.errors")
    if hf_errors is not None:
        importlib.reload(hf_errors)

    runtime_reload_count += _reload_voice_runtime(bot, runtime, mixer_module)

    radio_ui_count, radio_runtime_count = _reload_radio_service(bot, runtime)
    reloaded_ui_modules += radio_ui_count
    runtime_reload_count += radio_runtime_count

    for attribute in (
        "background_tasks", "message_events", "voice_state_events", "dashboard_service", "dashboard_snapshot"
    ):
        module = getattr(runtime, attribute, None)
        if module is not None:
            importlib.reload(module)
            runtime_reload_count += 1
    bot.yomiage_runtime_reload_count = runtime_reload_count
    return upgraded


async def restart_dashboard_sync(bot: commands.Bot) -> bool:
    """Replace the long-lived dashboard loop after a hot reload."""
    runtime = sys.modules.get("__main__")
    old_task = getattr(bot, "dashboard_sync_task", None)
    if runtime is None or not isinstance(old_task, asyncio.Task):
        return False
    module = getattr(runtime, "control_api_sync", None)
    required = (
        "config",
        "apply_dashboard_command",
        "build_dashboard_snapshot",
        "entitlement_store",
        "user_data_db",
        "admin_anomalies",
        "apply_ccfolia_message",
    )
    if (module is None or not runtime.config.control_api_enabled
            or any(not hasattr(runtime, name) for name in required)):
        return False

    module = importlib.reload(module)
    runtime.control_api_sync = module
    old_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await old_task
    new_task = runtime.admin_anomalies.supervise(
        lambda: module.run_control_loop(
            base_url=runtime.config.control_api_url,
            secret=runtime.config.control_api_secret,
            socket_path=Path(runtime.config.control_notify_socket),
            apply_command=runtime.apply_dashboard_command,
            build_snapshot=runtime.build_dashboard_snapshot,
            result_store=runtime.user_data_db,
            update_entitlements=runtime.entitlement_store.replace,
            apply_ccfolia_message=runtime.apply_ccfolia_message,
        ),
        "control_api_sync",
    )
    bot.dashboard_sync_task = new_task
    return True


async def restart_presence(bot: commands.Bot) -> bool:
    runtime = sys.modules.get("__main__")
    module = getattr(runtime, "background_tasks", None)
    database = getattr(runtime, "user_data_db", None)
    old_task = getattr(bot, "presence_task", None)
    if module is None or database is None or not isinstance(old_task, asyncio.Task):
        return False
    old_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await old_task
    bot.presence_task = bot.yomiage_anomaly_reporter.supervise(
        lambda: module.presence_loop(
            bot, lambda: module.update_public_presence(bot, database)
        ),
        "presence",
    )
    return True


class SyncCog(commands.Cog):
    """Reload extensions and publish the complete application-command tree."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        reporter = getattr(bot, "yomiage_anomaly_reporter", None)
        if reporter is None:
            reporter = AdminAnomalyReporter(
                bot, int(getattr(bot, "yomiage_admin_id", 0))
            )
            bot.yomiage_anomaly_reporter = reporter

        async def report_discord_event_error(event_method, *_args, **_kwargs):
            error = sys.exc_info()[1]
            if error is None:
                error = RuntimeError(
                    ui('ui.1a2ff50618a1', v0=event_method)
                )
            print(
                ui('ui.ba32df77c2cf', v0=event_method, v1=type(error).__name__, v2=error)
            )
            await reporter.report(
                "discord_event_error",
                ui('ui.209b64e97b61', v0=event_method),
                error=error,
            )

        # イベント配信時にインスタンスのハンドラーが参照されるため、Discord クライアントを
        # 再接続せずに !ysync から差し替えられる。
        bot.on_error = report_discord_event_error

        base_app_error_handler = getattr(
            bot, "yomiage_base_app_error_handler", None
        )
        if base_app_error_handler is None:
            base_app_error_handler = bot.tree.on_error
            bot.yomiage_base_app_error_handler = base_app_error_handler

        @locale_context
        async def report_app_command_error(interaction, error):
            await base_app_error_handler(interaction, error)

        bot.tree.error(report_app_command_error)
        for attribute, label in (
            ("dashboard_sync_task", "dashboard_sync"),
            ("presence_task", "presence"),
            ("hourly_chime_task", "hourly_chime"),
            ("timer_task", "timer"),
            ("eew_task", "earthquake_alert"),
            ("voice_restore_task", "voice_restore"),
            ("voice_state_checkpoint_task", "voice_state_checkpoint"),
        ):
            task = getattr(bot, attribute, None)
            if isinstance(task, asyncio.Task):
                reporter.watch_task(task, label)
        sync_lock = getattr(bot, "yomiage_sync_lock", None)
        if sync_lock is None:
            sync_lock = asyncio.Lock()
            bot.yomiage_sync_lock = sync_lock
        self._sync_lock = sync_lock

    async def cog_check(self, context: commands.Context) -> bool:
        admin_id = int(getattr(self.bot, "yomiage_admin_id", 0))
        return context.author.id == admin_id

    async def cog_command_error(
        self,
        context: commands.Context,
        error: commands.CommandError,
    ) -> None:
        if isinstance(error, commands.CheckFailure):
            return
        original = getattr(error, "original", error)
        reporter = getattr(self.bot, "yomiage_anomaly_reporter", None)
        if reporter is not None:
            await reporter.report(
                "command_sync_error",
                ui('ui.861563529558'),
                error=original,
                guild=getattr(context, "guild", None),
                channel=getattr(context, "channel", None),
            )
        await ui_send(context.reply, ui('ui.0e53a80d9dec', v0=type(original).__name__), mention_author=False)
        print(ui('ui.ccf1030994a0', v0=type(original).__name__, v1=repr(original)))

    @commands.command(name="ysync", aliases=("ysnyc",))
    async def ysync(self, context: commands.Context) -> None:
        """Reload every configured Cog and globally sync slash commands."""

        if self._sync_lock.locked():
            await ui_send(context.reply, ui('ui.093bb36304fa'), mention_author=False)
            return

        async with self._sync_lock:
            status = await ui_send(context.reply, ui('ui.51b60f96c64c'), mention_author=False)
            started = time.monotonic()
            importlib.invalidate_caches()
            # 新しい設定で SQLite の列が追加される場合に備え、起動時だけでなくここでも
            # 冪等なスキーマ移行を実行する。これにより再起動なしの !ysync を保つ。
            importlib.reload(user_data_db)
            user_data_db.init_db()
            reloaded = []
            loaded = []
            extensions = tuple(
                sorted(
                    {
                        *getattr(self.bot, "yomiage_extensions", ()),
                        *discover_cog_extensions(),
                    }
                )
            )

            for extension in extensions:
                if extension in self.bot.extensions:
                    await self.bot.reload_extension(extension)
                    reloaded.append(extension)
                else:
                    await self.bot.load_extension(extension)
                    loaded.append(extension)

            # extension の setup はコマンド登録に限定する。
            # 実行時の更新に失敗しても、復旧用コマンド自体は利用可能にしておく。
            reload_runtime_music_modules(self.bot)
            await restart_presence(self.bot)
            self.bot.yomiage_dashboard_sync_reloaded = await restart_dashboard_sync(
                self.bot
            )
            synced = await self.bot.tree.sync()
            elapsed = time.monotonic() - started
            details = [
                ui('ui.067f9ffd61aa', v0=len(synced)),
                ui('ui.6e8c22be6219', v0=len(reloaded)),
                ui('ui.c0d48b12165d', v0=len(loaded)),
                ui('ui.ac24b1018e63'),
                ui('ui.44251a6be534', v0=getattr(self.bot, 'yomiage_music_reload_count', 0)),
                ui('ui.ec9eaaef6dc5', v0=getattr(self.bot, 'yomiage_ui_reload_count', 0)),
                ui('ui.e1a9bc4a36c7', v0=getattr(self.bot, 'yomiage_runtime_reload_count', 0)),
                ui('ui.b60a2d538ba5')
                + (ui('ui.1cae18a9a401') if getattr(self.bot, "yomiage_dashboard_sync_reloaded", False) else ui('ui.33d9a1fb4e23')),
                ui('ui.9056877b2ac4', v0=format(elapsed, ui('ui.3f4ada49288b'))),
            ]
            await ui_send(status.edit, content=ui('ui.d46d9f6ce29f') + ui_join("\n", details))
            print(
                ui('ui.e7430a0fbc22', v0=len(synced), v1=reloaded, v2=loaded, v3=format(elapsed, ui('ui.3783b97d390d')))
            )

    @locale_context
    async def sync_from_panel(self, interaction: discord.Interaction) -> None:
        """Run the same sync command through an ephemeral panel response."""
        admin_id = int(getattr(self.bot, "yomiage_admin_id", 0))
        if interaction.user.id != admin_id:
            await ui_send(interaction.response.send_message, ui('ui.df4ea5855474'), ephemeral=True)
            return
        await ui_send(interaction.response.defer, ephemeral=True, thinking=True)

        class PanelStatus:
            async def edit(self, *, content):
                await ui_send(interaction.edit_original_response, content=content)

        class PanelContext:
            async def reply(self, content, *, mention_author=False):
                await ui_send(interaction.edit_original_response, content=content)
                return PanelStatus()

        try:
            await self.ysync.callback(self, PanelContext())
        except Exception as error:
            reporter = getattr(self.bot, "yomiage_anomaly_reporter", None)
            if reporter is not None:
                await reporter.report(
                    "command_sync_error", ui('ui.70a9d4b89180'),
                    error=error, guild=interaction.guild, channel=interaction.channel,
                )
            await ui_send(interaction.edit_original_response, content=ui('ui.23fc15f3dc87', v0=type(error).__name__))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SyncCog(bot))
