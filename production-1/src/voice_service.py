"""Voice synthesis and playback queue service."""

import asyncio
import heapq
import itertools
import logging
import os
import time
import uuid
import wave
import weakref
from collections import OrderedDict, defaultdict
from contextlib import asynccontextmanager
from pathlib import Path

import aiohttp
import discord

from src.tts_fallback_views import SlowTTSFallbackView
from src.tts_cache import TTSCache, CacheLease
from src.romaji_reading import convert_romaji_words
from src.tts_text import normalize_tts_text
from src import tts_timing
from src.deferred_audio import DeferredFFmpegAudio


logger = logging.getLogger(__name__)


class SequentialAudioSource(discord.AudioSource):
    """Play an intro and speech as one queue item."""

    def __init__(self, intro, speech):
        self.intro = intro
        self.speech = speech

    def read(self):
        if self.intro is not None:
            chunk = self.intro.read()
            if chunk:
                return chunk
            self.intro.cleanup()
            self.intro = None
        return self.speech.read()

    def is_opus(self):
        return False

    def cleanup(self):
        if self.intro is not None:
            self.intro.cleanup()
            self.intro = None
        self.speech.cleanup()


class ScheduledSpeech(tuple):
    @property
    def allow_music(self):
        return self[14]


def _audio_duration_milliseconds(path, text=""):
    try:
        with wave.open(str(path), "rb") as audio:
            rate = audio.getframerate()
            if rate > 0:
                return max(1, round(audio.getnframes() * 1000 / rate))
    except (OSError, EOFError, wave.Error):
        # RVC backends may return a container that wave cannot inspect. Keep
        # quota enforcement available with a conservative text-based estimate.
        return max(1000, len(str(text)) * 120)
    return max(1000, len(str(text)) * 120)


def _remove_audio_paths(paths):
    for path in paths:
        Path(path).unlink(missing_ok=True)


def _is_text_analysis_error(error) -> bool:
    """Recognize VOICEVOX/Open JTalk text errors without importing an optional SDK."""

    current = error
    seen = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if type(current).__name__ == "AnalyzeTextError":
            return True
        current = current.__cause__
    return False


class PriorityGenerationGate:
    """Limit shared synthesis work while admitting the highest priority first."""

    def __init__(self, capacity=2):
        self.capacity = max(1, int(capacity))
        self.active = 0
        self.waiters = []
        self.sequence = itertools.count()
        self.lock = asyncio.Lock()

    async def _acquire(self, priority):
        async with self.lock:
            if self.active < self.capacity and not self.waiters:
                self.active += 1
                return
            future = asyncio.get_running_loop().create_future()
            heapq.heappush(
                self.waiters,
                (-int(priority), next(self.sequence), future),
            )
        try:
            await future
        except BaseException:
            if future.done() and not future.cancelled():
                await self._release()
            else:
                future.cancel()
            raise

    async def _release(self):
        async with self.lock:
            while self.waiters:
                _, _, future = heapq.heappop(self.waiters)
                if future.cancelled():
                    continue
                future.set_result(None)
                return
            self.active = max(0, self.active - 1)

    @asynccontextmanager
    async def slot(self, priority=0):
        await self._acquire(priority)
        try:
            yield
        finally:
            await self._release()


class VoiceService:
    """Generate speech and enqueue it without exposing bot-wide state."""

    SLOW_TTS_NOTICE_TEXT = "読み上げが遅延しています。軽いモデルに変更しますか？"
    SLOW_TTS_NOTICE_PRIORITY = 6

    def __init__(
        self,
        config,
        database,
        paths,
        core_tts,
        tts_manager,
        ffmpeg_path,
        rvc_client,
        plan_access=None,
        lightweight_tts=None,
        max_pending=50,
        generation_concurrency=2,
        tts_cache=None,
    ):
        self.config = config
        self.database = database
        self.paths = paths
        self.core_tts = core_tts
        self.tts_manager = tts_manager
        self.ffmpeg_path = ffmpeg_path
        self.rvc_client = rvc_client
        self.plan_access = plan_access
        self.lightweight_tts = lightweight_tts
        self.selected_speaker = 2
        self.generation_locks = defaultdict(asyncio.Lock)
        self.pending_counts = defaultdict(int)
        self.pending_jobs = defaultdict(list)
        self.workers = {}
        self.session_generations = defaultdict(int)
        self.job_sequence = itertools.count()
        self.max_pending = max_pending
        self.generation_gate = PriorityGenerationGate(generation_concurrency)
        self.tts_cache = tts_cache
        self.cache_generation_locks = weakref.WeakValueDictionary()
        self.slow_prompted_guilds = set()
        self.slow_notice_path = None
        self.anomaly_reporter = None
        self._audio_cache = OrderedDict()
        self._audio_cache_ttl = 300.0
        self._audio_cache_limit = 128
        self._audio_cache_max_bytes = 32 * 1024 * 1024
        self.metrics = defaultdict(float)
        self.bert_pronunciation_corrector = None
        self.pronunciation_feedback_sessions = defaultdict(lambda: defaultdict(list))
        self.pronunciation_feedback_guilds = {}

    def upgrade_runtime_state(self):
        self._audio_cache_max_bytes = getattr(self, "_audio_cache_max_bytes", 32 * 1024 * 1024)
        self.cache_generation_locks = weakref.WeakValueDictionary(self.cache_generation_locks)
        while (len(self._audio_cache) > self._audio_cache_limit
               or sum(len(item[2]) for item in self._audio_cache.values())
               > self._audio_cache_max_bytes):
            self._audio_cache.popitem(last=False)

    def _get_bert_pronunciation_corrector(self):
        if self.bert_pronunciation_corrector is None:
            from src.bert_pronunciation import BertPronunciationCorrector

            self.bert_pronunciation_corrector = BertPronunciationCorrector(
                model_name=getattr(
                    self.config,
                    "bert_pronunciation_model",
                    "akiFQC/bert-base-japanese-v3_nli-jsnli",
                ),
                confidence_threshold=getattr(
                    self.config, "bert_pronunciation_confidence", 0.85
                ),
            )
        return self.bert_pronunciation_corrector

    def _cached_audio(self, key):
        item = self._audio_cache.pop(key, None)
        if item is None:
            self.metrics["cache_misses"] += 1
            return None
        created_at, used_engine, audio = item
        if time.monotonic() - created_at > self._audio_cache_ttl:
            self.metrics["cache_misses"] += 1
            return None
        self._audio_cache[key] = item
        self.metrics["cache_hits"] += 1
        return used_engine, audio

    def _store_cached_audio(self, key, used_engine, audio):
        now = time.monotonic()
        self._audio_cache.pop(key, None)
        for old_key, (created_at, _, _) in list(self._audio_cache.items()):
            if now - created_at > self._audio_cache_ttl:
                del self._audio_cache[old_key]
        if len(audio) > self._audio_cache_max_bytes:
            return
        self._audio_cache[key] = (now, str(used_engine), bytes(audio))
        self._audio_cache.move_to_end(key)
        while (len(self._audio_cache) > self._audio_cache_limit
               or sum(len(item[2]) for item in self._audio_cache.values())
               > self._audio_cache_max_bytes):
            self._audio_cache.popitem(last=False)

    def metrics_snapshot(self):
        generated = int(self.metrics["generated"])
        total = float(self.metrics["generation_seconds"])
        snapshot = {
            "generated": generated,
            "average_generation_ms": round(total * 1000 / generated)
            if generated else 0,
            "maximum_generation_ms": round(
                self.metrics["generation_max_seconds"] * 1000
            ),
            "cache_hits": int(self.metrics["cache_hits"]),
            "cache_misses": int(self.metrics["cache_misses"]),
            "queue_rejected": int(self.metrics["queue_rejected"]),
            "queue_evicted": int(self.metrics["queue_evicted"]),
        }
        if self.tts_cache is not None:
            snapshot.update(self.tts_cache.stats_snapshot())
        return snapshot

    async def cache_stats_snapshot(self):
        snapshot = self.metrics_snapshot()
        if self.tts_cache is None:
            snapshot["cache_enabled"] = False
            snapshot["cache_bytes"] = 0
            snapshot["cache_files"] = 0
            return snapshot
        snapshot["cache_enabled"] = self.tts_cache.enabled
        snapshot.update(await self.tts_cache.storage_snapshot())
        return snapshot

    async def prepare_slow_tts_notice_audio(self):
        """Create the delay notice at startup so it is ready during an incident."""
        if self.lightweight_tts is None:
            return False
        notice_path = (self.paths.WAV_DIR / "slow-tts-notice.wav").resolve()
        try:
            notice_path.parent.mkdir(parents=True, exist_ok=True)
            audio = await self.lightweight_tts.synthesize(self.SLOW_TTS_NOTICE_TEXT)
            if not audio:
                return False
            notice_path.write_bytes(audio)
        except Exception as error:
            logger.exception("遅延案内音声の事前生成に失敗しました")
            if self.anomaly_reporter is not None:
                await self.anomaly_reporter.report(
                    "tts_notice_prepare_error",
                    "起動時の遅延案内音声を生成できませんでした。",
                    error=error,
                )
            return False
        self.slow_notice_path = str(notice_path)
        return True

    def reset_slow_tts_notice(self, guild_id):
        """Allow one new delay notice after the bot leaves a voice channel."""
        self.slow_prompted_guilds.discard(int(guild_id))

    def reset_voice_session(self, guild_id, *, reason="unknown"):
        """Invalidate speech created for an older VC connection."""

        guild_id = int(guild_id)
        self.session_generations[guild_id] += 1
        queue = self.pending_jobs.get(guild_id)
        removed = len(queue) if queue is not None else 0
        if queue is not None:
            queue.clear()
        if removed:
            self.pending_counts[guild_id] = max(
                0, self.pending_counts[guild_id] - removed
            )
        self.reset_slow_tts_notice(guild_id)
        if reason == "bot_disconnected":
            guild = self.pronunciation_feedback_guilds.pop(guild_id, None)
            if guild is not None:
                asyncio.create_task(
                    self._send_pronunciation_feedback(guild),
                    name=f"pronunciation-feedback-{guild_id}",
                )
        logger.info(
            "voice speech session reset: guild=%s generation=%s discarded=%s reason=%s",
            guild_id,
            self.session_generations[guild_id],
            removed,
            reason,
        )

    def _record_pronunciation_feedback(self, guild, user_id, channel_id, entries):
        if user_id is None or not entries:
            return
        self.pronunciation_feedback_guilds[guild.id] = guild
        bucket = self.pronunciation_feedback_sessions[guild.id][int(user_id)]
        existing = {(item["surface"], item["context"]) for item in bucket}
        for entry in entries:
            key = (entry["surface"], entry["context"])
            if key in existing or len(bucket) >= 4:
                continue
            value = dict(entry)
            value["predicted"] = value["selected"]
            value["channel_id"] = int(channel_id or 0)
            bucket.append(value)
            existing.add(key)
        logger.info(
            "pronunciation feedback candidates recorded: guild=%s user=%s count=%s",
            guild.id, user_id, len(bucket),
        )

    async def _send_pronunciation_feedback(self, guild):
        sessions = self.pronunciation_feedback_sessions.pop(guild.id, {})
        if not sessions:
            logger.info("pronunciation feedback skipped: guild=%s candidates=0", guild.id)
            return
        from src.pronunciation_feedback_views import (
            PronunciationFeedbackView,
            build_feedback_embed,
        )
        for user_id, entries in sessions.items():
            channel_id = next((item.get("channel_id") for item in entries if item.get("channel_id")), 0)
            channel = guild.get_channel(channel_id) if channel_id else None
            if channel is None:
                configured = self.database.get_guild_read_channel(guild.id)
                channel = guild.get_channel(configured) if configured else None
            if channel is None:
                logger.warning(
                    "pronunciation feedback channel unavailable: guild=%s user=%s",
                    guild.id, user_id,
                )
                continue
            view = PronunciationFeedbackView(
                database=self.database,
                guild_id=guild.id,
                user_id=user_id,
                entries=entries,
            )
            try:
                await channel.send(
                    content=f"<@{user_id}>",
                    embed=build_feedback_embed(entries),
                    view=view,
                    allowed_mentions=discord.AllowedMentions(
                        everyone=False, roles=False, users=True, replied_user=False
                    ),
                )
                logger.info(
                    "pronunciation feedback prompt sent: guild=%s user=%s count=%s channel=%s",
                    guild.id, user_id, len(entries), channel.id,
                )
            except (discord.Forbidden, discord.HTTPException):
                logger.exception("pronunciation feedback prompt failed: guild=%s", guild.id)

    def _enqueue_slow_tts_notice_audio(self, guild):
        """Play the already-generated prompt without blocking voice synthesis."""
        voice_client = getattr(guild, "voice_client", None)
        if (
            not self.slow_notice_path
            or voice_client is None
            or not voice_client.is_connected()
        ):
            return False
        try:
            return self.tts_manager.enqueue(
                voice_client,
                guild,
                DeferredFFmpegAudio(
                    self.slow_notice_path, executable=self.ffmpeg_path
                ),
                cleanup_paths=(),
                overlap=False,
                priority=self.SLOW_TTS_NOTICE_PRIORITY,
            )
        except Exception:
            logger.exception("遅延案内音声をキューに追加できませんでした")
            return False

    def _rvc(self, filepath, pitch):
        result = self.rvc_client.predict(
            0, filepath, pitch, filepath, "pm", "Howdy!", "null", 0, 0, 0, 0, 0,
            api_name="/infer_convert",
        )
        logger.debug("RVC conversion completed: pitch=%s", pitch)
        return result[1]

    def _resolve_voice_parameters(self, guild_id, user_id, speaker):
        """Read related SQLite settings together on a worker thread."""
        combined = getattr(self.database, "get_tts_runtime_settings", None)
        if combined is not None:
            settings = combined(guild_id, user_id, self.selected_speaker)
            speaker_id = speaker if speaker is not None else settings["speaker"]
            return speaker_id, settings["speed"], settings["pitch"], settings["engine"]

        # Hot reload can temporarily expose the previous database API.
        speaker_id = speaker
        settings = self.database.get_guild_voice_settings(guild_id)
        if user_id is None:
            speaker_id = speaker_id if speaker_id is not None else settings["speaker"]
            speed, pitch = settings["speed"], settings["pitch"]
        else:
            if speaker_id is None:
                speaker_id = self.database.get_user_speaker(
                    guild_id, user_id, default=self.selected_speaker
                )
            speed = self.database.get_user_speed(guild_id, user_id, default=1.0)
            pitch = self.database.get_user_pitch(guild_id, user_id, default=0)
        engine = self.database.get_guild_tts_engine(guild_id)
        return speaker_id, speed, pitch, engine

    async def _generate_wav(
        self, text, speaker=None, guild_id=None, user_id=None,
        feedback_guild=None, feedback_channel_id=None, engine=None, anonymous=False,
    ):
        # System notices bypass message normalization.
        bert_enabled = getattr(
            self.database, "get_guild_bert_pronunciation_enabled", None
        )
        if guild_id is not None and bert_enabled and await asyncio.to_thread(bert_enabled, guild_id):
            corrector = self._get_bert_pronunciation_corrector()
            text, feedback = await corrector.analyze(
                text,
                timeout=getattr(
                    self.config, "bert_pronunciation_timeout_seconds", 1.5
                ),
            )
            if feedback_guild is not None and not anonymous:
                self._record_pronunciation_feedback(
                    feedback_guild, user_id, feedback_channel_id, feedback
                )
        emoji_setting = getattr(self.database, "get_guild_read_custom_emoji_names", None)
        read_emoji_names = bool(await asyncio.to_thread(emoji_setting, guild_id)) if emoji_setting and guild_id is not None else False
        # Discord emoji markup has to be removed before romaji conversion.
        # Otherwise the animated marker ``a`` and an emoji name can be
        # converted to Japanese first, leaving the numeric emoji ID behind.
        text = convert_romaji_words(normalize_tts_text(text, read_custom_emoji_names=read_emoji_names))
        if not text:
            return None, (), "ignored"
        wav_path = (self.paths.WAV_DIR / f"{uuid.uuid4()}.wav").resolve()
        wav_path.parent.mkdir(parents=True, exist_ok=True)
        if guild_id is not None:
            speaker_id, speed_scale, pitch, selected_engine = await asyncio.to_thread(
                self._resolve_voice_parameters, guild_id, user_id, speaker
            )
        else:
            speaker_id, speed_scale, pitch, selected_engine = (
                speaker if speaker is not None else self.selected_speaker,
                1.0,
                0,
                "voicevox",
            )
        if engine is not None:
            selected_engine = engine
        pitch_scale = 0.0 if not self.config.rvc_disabled else max(-0.15, min(0.15, pitch / 160))
        engine_version = getattr(self.config, "voicevox_core_dir", "")
        cache_key = TTSCache.make_key(
            engine=selected_engine, engine_version=engine_version,
            speaker_id=int(speaker_id), speaker_style=int(speaker_id),
            speed=round(float(speed_scale), 6), pitch=round(float(pitch_scale), 6),
            intonation=round(float(pitch), 6), volume=1.0, text=text,
            rvc_disabled=bool(self.config.rvc_disabled),
            voicevox_host=getattr(self.config, "voicevox_host", ""),
            voicevox_port=getattr(self.config, "voicevox_port", 0),
        )
        persistent_path = None
        cache_enabled = self.tts_cache is None or self.tts_cache.enabled
        cached = self._cached_audio(cache_key) if cache_enabled else None
        timing = tts_timing.current.get()
        # A strong local reference keeps the shared lock alive for waiters;
        # the weak map releases per-text entries after the last caller exits.
        cache_lock = self.cache_generation_locks.get(cache_key)
        if cache_lock is None:
            cache_lock = asyncio.Lock()
            self.cache_generation_locks[cache_key] = cache_lock
        async with cache_lock:
            if self.tts_cache is not None and self.tts_cache.enabled:
                persistent_path = await self.tts_cache.get(cache_key, retain=True)
                if persistent_path is not None:
                    if timing is not None:
                        timing["cache_hit"] = True
                    return str(persistent_path), [CacheLease(self.tts_cache, persistent_path)], selected_engine
            if timing is not None:
                timing["cache_hit"] = cached is not None
            if cached is not None:
                used_engine, audio_data = cached
            else:
                audio_data, used_engine = await self._synthesize_uncached(
                    text, selected_engine, speaker_id, speed_scale, pitch_scale, pitch
                )
                if not audio_data:
                    return None, (), "ignored"
                if self.config.rvc_disabled and cache_enabled:
                    self._store_cached_audio(cache_key, used_engine, audio_data)
                if self.tts_cache is not None and self.tts_cache.enabled and self.config.rvc_disabled:
                    persistent_path = await self.tts_cache.put(cache_key, audio_data, retain=True)
                    if persistent_path is not None:
                        return str(persistent_path), [CacheLease(self.tts_cache, persistent_path)], used_engine
        if not audio_data:
            return None, (), "ignored"
        try:
            await asyncio.to_thread(wav_path.write_bytes, audio_data)
            if not self.config.rvc_disabled:
                converted = await asyncio.to_thread(self._rvc, str(wav_path), pitch)
                cleanup = [str(wav_path)]
                if converted and await asyncio.to_thread(os.path.abspath, converted) != str(wav_path):
                    cleanup.append(converted)
                if self.tts_cache is not None and self.tts_cache.enabled and converted:
                    final_audio = await asyncio.to_thread(Path(converted).read_bytes)
                    persistent_path = await self.tts_cache.put(cache_key, final_audio, retain=True)
                    if persistent_path is not None:
                        lease = CacheLease(self.tts_cache, persistent_path)
                        try:
                            await asyncio.to_thread(_remove_audio_paths, cleanup)
                        except BaseException:
                            lease.cleanup()
                            raise
                        return str(persistent_path), [lease], used_engine
                return converted, cleanup, used_engine
            return str(wav_path), [str(wav_path)], used_engine
        except Exception:
            wav_path.unlink(missing_ok=True)
            raise

    async def _synthesize_uncached(self, text, selected_engine, speaker_id,
                                   speed_scale, pitch_scale, pitch):
        if selected_engine == "lightweight" and self.lightweight_tts is not None:
            return await self.lightweight_tts.synthesize(
                text, speed_scale=speed_scale, pitch_semitones=pitch
            ), "lightweight"
        if self.core_tts is not None:
            try:
                return await self.core_tts.synthesize(
                    text, speaker_id, speed_scale, pitch_scale
                ), "voicevox"
            except Exception as error:
                if self.lightweight_tts is None or not _is_text_analysis_error(error):
                    raise
                logger.warning(
                    "VOICEVOX text analysis failed; using lightweight fallback: %s: %s",
                    type(error).__name__, error,
                )
                return await self.lightweight_tts.synthesize(
                    text, speed_scale=speed_scale, pitch_semitones=pitch
                ), "lightweight"
        host = self.config.voicevox_host
        port = self.config.voicevox_port
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30, connect=5)
        ) as session:
            async with session.post(
                f"http://{host}:{port}/audio_query",
                params={"text": text, "speaker": speaker_id,
                        "enable_interrogative_upspeak": "true"},
            ) as response:
                response.raise_for_status()
                query = await response.json()
            query["speedScale"] = speed_scale
            query["pitchScale"] = pitch_scale
            async with session.post(
                f"http://{host}:{port}/synthesis", params={"speaker": speaker_id},
                json=query,
            ) as response:
                response.raise_for_status()
                audio_data = await response.read()
        return audio_data, "voicevox"

    async def _maybe_prompt_lightweight(
        self, guild, channel, elapsed, used_engine, expected_session
    ):
        if (
            self.session_generations[guild.id] != expected_session
            or guild.voice_client is None
            or not guild.voice_client.is_connected()
            or channel is None
            or used_engine != "voicevox"
            or self.lightweight_tts is None
            or elapsed < self.config.tts_slow_threshold_seconds
        ):
            return
        if await asyncio.to_thread(
            self.database.get_guild_tts_engine, guild.id
        ) != "voicevox":
            return
        if guild.id in self.slow_prompted_guilds:
            return
        self.slow_prompted_guilds.add(guild.id)
        embed = discord.Embed(
            title="読み上げが遅れています",
            description=(
                f"今回の読み上げは開始まで約 {elapsed:.1f} 秒かかりました。\n"
                "軽量音声（OpenJTalk・ゆっくり風）に切り替えますか？\n\n"
                "混雑時の優先処理はプレミアムで使えます。\n"
                "https://yomiagechan.party/dashboard/support.html"
            ),
            color=discord.Color.orange(),
        )
        embed.set_footer(text="変更できるのはサーバー管理者だけです。")
        try:
            await channel.send(
                embed=embed,
                view=SlowTTSFallbackView(self.database),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            self._enqueue_slow_tts_notice_audio(guild)
        except (discord.Forbidden, discord.HTTPException):
            logger.exception("軽量音声の切替案内を送信できませんでした")
            self.slow_prompted_guilds.discard(guild.id)
            return

    async def _report_synthesis_failure(self, error, guild, channel, anonymous=False):
        connection_error = isinstance(error, aiohttp.ClientError)
        logger.exception("読み上げ音声の生成に失敗しました")
        if self.anomaly_reporter is not None and not anonymous:
            await self.anomaly_reporter.report(
                "tts_backend_connection_error" if connection_error else "tts_generation_error",
                "読み上げ音声エンジンへ接続できませんでした。" if connection_error else "読み上げ音声の生成に失敗しました。",
                error=error, guild=guild, channel=channel,
            )
        return "voicevox_unavailable"

    async def play(
        self,
        guild,
        text,
        speaker=None,
        user_id=None,
        priority=None,
        notification_channel=None,
        enqueued_at=None,
        expected_session=None,
        allow_music=False,
        engine=None,
        before_enqueue=None,
        intro_audio_path=None,
        anonymous=False,
        serial=False,
        should_play=None,
        rollback_enqueue=None,
    ):
        if should_play is not None and not await should_play():
            return "not_in_voice"
        if guild is None or guild.voice_client is None:
            return "not_in_voice"
        timing_started = enqueued_at if enqueued_at is not None else time.monotonic()
        timing = {"guild_id": guild.id, "characters": len(text)}
        if expected_session is None:
            expected_session = self.session_generations[guild.id]
        if priority is None:
            priority = (
                self.plan_access.queue_priority(user_id, guild.id, guild=guild)
                if self.plan_access is not None
                else 0
            )
        async with self.generation_locks[guild.id]:
            voice_client = guild.voice_client
            if (
                self.session_generations[guild.id] != expected_session
                or voice_client is None
                or not voice_client.is_connected()
            ):
                return "not_in_voice"
            channel_id = getattr(getattr(voice_client, "channel", None), "id", None)
            try:
                async with self.generation_gate.slot(priority):
                    generation_started = time.monotonic()
                    timing["queue_wait_ms"] = round((generation_started - timing_started) * 1000, 1)
                    token = tts_timing.current.set(timing)
                    try:
                        wav_path, cleanup_paths, used_engine = await self._generate_wav(
                            text,
                            speaker=speaker,
                            guild_id=guild.id,
                            user_id=user_id,
                            engine=engine,
                            feedback_guild=guild,
                            feedback_channel_id=getattr(notification_channel, "id", None),
                            anonymous=anonymous,
                        )
                    finally:
                        tts_timing.current.reset(token)
                    generation_elapsed = time.monotonic() - generation_started
                    timing["generation_ms"] = round(generation_elapsed * 1000, 1)
                    timing["engine"] = used_engine
                    if not timing.get("cache_hit"):
                        self.metrics["generated"] += 1
                        self.metrics["generation_seconds"] += generation_elapsed
                        self.metrics["generation_max_seconds"] = max(
                            self.metrics["generation_max_seconds"], generation_elapsed
                        )
            except Exception as error:
                return await self._report_synthesis_failure(error, guild, notification_channel, anonymous)
            if wav_path is None:
                return "ignored"
            elapsed = time.monotonic() - (enqueued_at or time.monotonic())
            handed_off = False
            source = None
            duration_ms = None
            reserved = False
            try:
                def session_valid():
                    return (self.session_generations[guild.id] == expected_session
                            and guild.voice_client is voice_client
                            and voice_client.is_connected()
                            and getattr(getattr(voice_client, "channel", None), "id", None) == channel_id)

                if not session_valid():
                    return "not_in_voice"
                if before_enqueue is not None:
                    duration_ms = await asyncio.to_thread(
                        _audio_duration_milliseconds, wav_path, text
                    )
                    if not before_enqueue(duration_ms):
                        return "daily_limit"
                    reserved = True
                settings = await asyncio.to_thread(self._playback_settings, guild.id)
                intro_exists = intro_audio_path and await asyncio.to_thread(os.path.isfile, intro_audio_path)
                if not session_valid():
                    return "not_in_voice"
                source = DeferredFFmpegAudio(wav_path, executable=self.ffmpeg_path)
                if intro_exists:
                    source = SequentialAudioSource(
                        DeferredFFmpegAudio(intro_audio_path, executable=self.ffmpeg_path), source
                    )
                accepted = self.tts_manager.enqueue(
                    voice_client, guild, tts_timing.TimedAudio(source, timing, timing_started, guild.id),
                    cleanup_paths=cleanup_paths,
                    overlap=False if serial else bool(settings.get("overlap")),
                    priority=priority,
                    allow_blocked=allow_music, speech_volume=settings["speech_volume"],
                )
                # The manager owns source/file cleanup even when it rejects.
                handed_off = True
                if accepted:
                    reserved = False
                asyncio.create_task(
                    self._maybe_prompt_lightweight(
                        guild, notification_channel, elapsed, used_engine, expected_session
                    )
                )
                return "audio_queued" if accepted else "queue_full"
            finally:
                try:
                    if reserved and rollback_enqueue is not None:
                        rollback_enqueue(duration_ms)
                finally:
                    if not handed_off:
                        try:
                            if source is not None:
                                source.cleanup()
                        finally:
                            self.tts_manager._cleanup(cleanup_paths)

    def _playback_settings(self, guild_id):
        combined = getattr(self.database, "get_tts_playback_settings", None)
        if combined is not None:
            return combined(guild_id)
        settings = dict(self.database.get_guild_voice_settings(guild_id))
        mix = getattr(self.database, "get_guild_mix_settings", None)
        settings["speech_volume"] = mix(guild_id)["speech_volume"] if mix else 1.0
        return settings

    async def _run_scheduled(self, guild_id):
        try:
            queue = self.pending_jobs[guild_id]
            while queue:
                item = heapq.heappop(queue)
                (
                    _,
                    _,
                    guild,
                    text,
                    speaker,
                    user_id,
                    priority,
                    notification_channel,
                    enqueued_at,
                    expected_session,
                    engine,
                    on_result,
                    before_enqueue,
                    intro_audio_path,
                    allow_music,
                ) = item[:15]
                options = item[-1] if isinstance(item[-1], dict) else {}
                if len(item) > 16 and isinstance(item[-1], dict):
                    allow_music = item[-2]
                try:
                    try:
                        result = await self.play(
                            guild,
                            text,
                            speaker=speaker,
                            user_id=user_id,
                            priority=priority,
                            notification_channel=notification_channel,
                            enqueued_at=enqueued_at,
                            expected_session=expected_session,
                            allow_music=allow_music,
                            engine=engine,
                            before_enqueue=before_enqueue,
                            intro_audio_path=intro_audio_path,
                            **options,
                        )
                    except Exception:
                        logger.exception("scheduled speech failed: guild=%s", guild_id)
                        result = "playback_failed"
                    if on_result is not None:
                        try:
                            on_result(result)
                        except Exception:
                            logger.exception(
                                "scheduled speech result callback failed: guild=%s",
                                guild_id,
                            )
                finally:
                    self.pending_counts[guild_id] = max(
                        0, self.pending_counts[guild_id] - 1
                    )
        finally:
            self.workers.pop(guild_id, None)
            if not self.pending_jobs[guild_id]:
                self.pending_jobs.pop(guild_id, None)

    def schedule(
        self,
        guild,
        text,
        speaker=None,
        user_id=None,
        notification_channel=None,
        allow_music=False,
        engine=None,
        on_result=None,
        before_enqueue=None,
        intro_audio_path=None,
        anonymous=False,
        serial=False,
        should_play=None,
        rollback_enqueue=None,
    ):
        # Only reject text that cannot produce speech even with emoji names
        # enabled. The async generation path applies the actual DB setting.
        if not normalize_tts_text(text, read_custom_emoji_names=True):
            if on_result is not None:
                on_result("ignored")
            return True
        if guild is None:
            return False
        priority = (
            self.plan_access.queue_priority(user_id, guild.id, guild=guild)
            if self.plan_access is not None
            else 0
        )
        queue = self.pending_jobs[guild.id]
        if self.pending_counts[guild.id] >= self.max_pending:
            worst = max(queue, key=lambda item: (item[0], item[1]), default=None)
            if worst is None or priority <= worst[6]:
                self.metrics["queue_rejected"] += 1
                return False
            queue.remove(worst)
            heapq.heapify(queue)
            self.pending_counts[guild.id] -= 1
            self.metrics["queue_evicted"] += 1
            evicted_callback = worst[11]
            if evicted_callback is not None:
                try:
                    evicted_callback("queue_evicted")
                except Exception:
                    logger.exception("evicted speech result callback failed: guild=%s", guild.id)
        self.pending_counts[guild.id] += 1
        heapq.heappush(
            queue,
            ScheduledSpeech((
                -priority,
                next(self.job_sequence),
                guild,
                text,
                speaker,
                user_id,
                priority,
                notification_channel,
                time.monotonic(),
                self.session_generations[guild.id],
                engine,
                on_result,
                before_enqueue,
                intro_audio_path,
                bool(allow_music),
                {"anonymous": anonymous, "serial": serial, "should_play": should_play,
                 "rollback_enqueue": rollback_enqueue},
            )),
        )
        worker = self.workers.get(guild.id)
        if worker is None or worker.done():
            self.workers[guild.id] = asyncio.create_task(
                self._run_scheduled(guild.id)
            )
        return True
