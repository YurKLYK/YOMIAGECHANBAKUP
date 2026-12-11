"""TTS-free stand-in for src.voice_service.VoiceService (Tsukemono mode).

main.py wires many handlers against a ``voice_playback`` object. In
Tsukemono Edition there is no synthesis at all, so this stub provides the
same attribute surface with no-op behaviour:

* ``schedule`` admits the event (returns True) without synthesizing, so
  separately configured join sounds / audio triggers still play, and an
  attached intro audio file is enqueued as foreground audio.
* ``play`` is a no-op.
* cache / metrics snapshots report disabled/zero values.
* session resets are no-ops (there is no synthesis queue to clear).

It imports nothing from the TTS stack, so
``tsukemono.guard.assert_no_tts_loaded()`` passes with it in place.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict

logger = logging.getLogger(__name__)


class _NoopTTSCache:
    enabled = False

    async def initialize(self):
        return None

    async def cleanup(self):
        return None

    async def cleanup_loop(self):
        # Match TTSCache.cleanup_loop's long-lived shape without doing work.
        while True:
            await asyncio.sleep(3600)

    async def storage_snapshot(self):
        return {"cache_bytes": 0, "cache_files": 0}


class TsukemonoVoicePlayback:
    """Drop-in replacement for VoiceService when TTS is disabled."""

    def __init__(self, *, guild_tts_manager=None, ffmpeg_path=None):
        self.guild_tts_manager = guild_tts_manager
        self.ffmpeg_path = ffmpeg_path
        self.core_tts = None
        self.lightweight_tts = None
        self.rvc_client = None
        self.tts_cache = _NoopTTSCache()
        self.workers = {}
        self.pending_counts = defaultdict(int)
        self.pending_jobs = defaultdict(list)
        self.metrics = defaultdict(float)
        self.bert_pronunciation_corrector = None
        self.pronunciation_feedback_sessions = defaultdict(lambda: defaultdict(list))
        self.pronunciation_feedback_guilds = {}
        self.anomaly_reporter = None
        self.selected_speaker = None

    # -- synthesis entry points (never synthesize) ----------------------
    def schedule(self, guild, text, **kwargs):
        intro_audio_path = kwargs.get("intro_audio_path")
        if intro_audio_path and guild is not None and self.guild_tts_manager is not None:
            voice_client = getattr(guild, "voice_client", None)
            if voice_client is not None and voice_client.is_connected():
                try:
                    from src.deferred_audio import DeferredFFmpegAudio

                    self.guild_tts_manager.enqueue(
                        voice_client,
                        guild,
                        DeferredFFmpegAudio(
                            intro_audio_path, executable=self.ffmpeg_path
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

    async def play(self, *args, **kwargs):
        return None

    async def prepare_slow_tts_notice_audio(self):
        return False

    # -- session management (nothing queued, nothing to reset) ----------
    def reset_voice_session(self, guild_id, reason=None):
        return None

    def reset_slow_tts_notice(self, guild_id):
        return None

    # -- reporting -------------------------------------------------------
    def metrics_snapshot(self):
        return {
            "generated": 0,
            "average_generation_ms": 0,
            "maximum_generation_ms": 0,
            "cache_hits": 0,
            "cache_enabled": False,
            "cache_bytes": 0,
            "cache_files": 0,
            "tsukemono_mode": True,
        }

    async def cache_stats_snapshot(self):
        return self.metrics_snapshot()
