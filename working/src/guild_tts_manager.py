from src.i18n import ui
from collections import defaultdict, deque
import logging
from pathlib import Path
from threading import Timer
import time
import discord

from src.audio_mixer import MusicSpeechMixer, has_pcm_tap
from src import user_data_db


logger = logging.getLogger(__name__)

queue_dict = defaultdict(deque)
active_dict = {}
mixer_dict = {}
blocked_mixer_dict = {}
speech_mixer_dict = {}

class guild_tts_manager:
    max_queue_size = 50

    def __init__(self, anomaly_reporter=None):
        self.anomaly_reporter = anomaly_reporter

    def report_playback_error(self, loop, guild_id, error):
        reporter = getattr(self, "anomaly_reporter", None)
        if reporter is None or loop is None or loop.is_closed():
            return

        async def send():
            guild = reporter.client.get_guild(guild_id)
            channel = getattr(getattr(guild, "voice_client", None), "channel", None)
            try:
                await reporter.report(
                    "tts_audio_playback_error",
                    ui('ui.35cf272c4cb0'),
                    error=error,
                    guild=guild,
                    channel=channel,
                )
            except Exception:
                logger.exception("TTS playback anomaly notification failed")

        loop.call_soon_threadsafe(
            lambda: loop.create_task(send(), name="tts-playback-anomaly")
        )

    @staticmethod
    def _unpack_queue_item(item):
        if len(item) == 2:
            source, cleanup_paths = item
            return source, cleanup_paths, 0
        return item

    @classmethod
    def _enqueue_by_priority(cls, queue, item):
        """Keep FIFO order inside each priority while moving paid items ahead."""
        priority = cls._unpack_queue_item(item)[2]
        if priority <= 0:
            queue.append(item)
            return
        for index, queued_item in enumerate(queue):
            if cls._unpack_queue_item(queued_item)[2] < priority:
                queue.insert(index, item)
                return
        queue.append(item)

    def register_mixer(self, guild_id, mixer):
        speech_mixer = speech_mixer_dict.pop(guild_id, None)
        if speech_mixer is not None:
            speech_mixer.cleanup()
        blocked_mixer_dict.pop(guild_id, None)
        previous = mixer_dict.get(guild_id)
        if previous is not None and previous is not mixer:
            previous.clear_foreground()
        mixer_dict[guild_id] = mixer

    def block_mixer(self, guild_id, mixer):
        speech_mixer = speech_mixer_dict.pop(guild_id, None)
        if speech_mixer is not None:
            speech_mixer.cleanup()
        current = mixer_dict.pop(guild_id, None)
        if current is not None:
            current.clear_foreground()
        blocked_mixer_dict[guild_id] = mixer

    def unregister_mixer(self, guild_id, mixer=None):
        current = mixer_dict.get(guild_id)
        if current is not None and (mixer is None or current is mixer):
            mixer_dict.pop(guild_id, None)
        blocked = blocked_mixer_dict.get(guild_id)
        if blocked is not None and (mixer is None or blocked is mixer):
            blocked_mixer_dict.pop(guild_id, None)

    def _schedule_play(self, voice_client, guild_id, queue, delay=0.05):
        """Start the next item after discord.py has released the current source.

        The ``after`` callback can run just before VoiceClient updates its
        playing flag.  Calling ``play`` immediately in that window used to
        silently return and leave the queue stuck forever.
        """
        loop = getattr(voice_client, "loop", None)
        if loop is None or loop.is_closed():
            return

        def attempt():
            if queue_dict.get(guild_id) is not queue or not queue:
                return
            if not self._voice_connected(voice_client):
                self._discard_queue(guild_id, queue)
                return
            if voice_client.is_playing() or voice_client.is_paused():
                loop.call_later(delay, attempt)
                return
            self.play(voice_client, guild_id, queue)

        loop.call_soon_threadsafe(attempt)

    @staticmethod
    def _voice_connected(voice_client):
        check = getattr(voice_client, "is_connected", None)
        return bool(check()) if callable(check) else True

    def _discard_queue(self, guild_id, queue):
        if queue_dict.get(guild_id) is queue:
            queue_dict.pop(guild_id, None)
        while queue:
            source, cleanup_paths, _ = self._unpack_queue_item(queue.popleft())
            try:
                source.cleanup()
            except Exception:
                logger.exception("queued audio cleanup failed: guild=%s", guild_id)
            self._cleanup(cleanup_paths)

    @staticmethod
    def _cleanup(paths, retry_delays=(0.25, 1.0, 3.0)):
        failed = []
        for path in paths:
            try:
                # Cached audio owns a reference-counted lease rather than a
                # temporary file. Queue rejection, reset and completion all
                # pass through this cleanup path.
                if callable(getattr(path, "cleanup", None)):
                    path.cleanup()
                    continue
                Path(path).unlink(missing_ok=True)
            except OSError:
                logger.exception("temporary audio cleanup failed: path=%s", path)
                failed.append(path)
        if failed and retry_delays:
            delay, *remaining = retry_delays
            timer = Timer(delay, guild_tts_manager._cleanup, args=(tuple(failed), tuple(remaining)))
            timer.daemon = True
            timer.start()

    @staticmethod
    def cleanup_stale_wavs(directory, older_than_seconds=3600):
        """Reclaim generated WAVs left behind by a crash or forced shutdown."""
        root = Path(directory)
        if not root.is_dir():
            return 0
        cutoff = time.time() - max(0, older_than_seconds)
        removed = 0
        for path in root.glob("*.wav"):
            try:
                if path.stat().st_mtime <= cutoff:
                    path.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                logger.exception("stale temporary audio cleanup failed: path=%s", path)
        return removed

    def enqueue(
        self,
        voice_client,
        guild,
        source,
        cleanup_paths=(),
        overlap=False,
        priority=0,
        allow_blocked=False,
        speech_volume=None,
    ):
        if guild.id in blocked_mixer_dict:
            if allow_blocked:
                mixer = blocked_mixer_dict[guild.id]
                if not mixer.closed:
                    return mixer.enqueue_foreground(
                        source,
                        after=lambda: self._cleanup(tuple(cleanup_paths)),
                        overlap=False,
                        max_queue_size=self.max_queue_size,
                        priority=priority,
                    )
            try:
                source.cleanup()
            except Exception:
                pass
            self._cleanup(tuple(cleanup_paths))
            return False
        mixer = mixer_dict.get(guild.id)
        if mixer is not None:
            if mixer.closed:
                mixer_dict.pop(guild.id, None)
            else:
                return mixer.enqueue_foreground(
                    source,
                    after=lambda: self._cleanup(tuple(cleanup_paths)),
                    overlap=overlap,
                    max_queue_size=self.max_queue_size,
                    priority=priority,
                )
        volume = (user_data_db.get_guild_mix_settings(guild.id)["speech_volume"]
                  if speech_volume is None else speech_volume)
        if volume != 1.0:
            source = discord.PCMVolumeTransformer(source, volume=volume)
        speech_mixer = speech_mixer_dict.get(guild.id)
        if speech_mixer is not None and speech_mixer.closed:
            speech_mixer_dict.pop(guild.id, None)
            speech_mixer = None
        if overlap or speech_mixer is not None or has_pcm_tap(guild.id):
            if speech_mixer is None:
                speech_mixer = MusicSpeechMixer(
                    music_volume=0.0,
                    speech_volume=1.0,
                    ducking_volume=0.0,
                    on_cleanup=lambda _mixer: speech_mixer_dict.pop(guild.id, None),
                    on_foreground_error=lambda error: self.report_playback_error(
                        getattr(voice_client, "loop", None), guild.id, error
                    ),
                    guild_id=guild.id,
                )
                speech_mixer_dict[guild.id] = speech_mixer
                self._start_speech_mixer(voice_client, guild.id, speech_mixer)
            return speech_mixer.enqueue_foreground(
                source,
                after=lambda: self._cleanup(tuple(cleanup_paths)),
                overlap=overlap,
                max_queue_size=self.max_queue_size,
                priority=priority,
            )
        queue = queue_dict[guild.id]
        if len(queue) >= self.max_queue_size:
            try:
                source.cleanup()
            except Exception:
                pass
            self._cleanup(cleanup_paths)
            return False
        self._enqueue_by_priority(
            queue, (source, tuple(cleanup_paths), int(priority))
        )
        if not voice_client.is_playing():
            self.play(voice_client, guild.id, queue)
        return True

    def _start_speech_mixer(self, voice_client, guild_id, mixer, delay=0.05):
        def start():
            if mixer.closed:
                return
            if voice_client.is_playing() or voice_client.is_paused():
                loop = getattr(voice_client, "loop", None)
                if loop is not None and not loop.is_closed():
                    loop.call_later(delay, start)
                return
            try:
                voice_client.play(
                    mixer,
                    after=lambda error: (
                        logger.error(
                            "speech mixer failed: guild=%s error=%r", guild_id, error
                        ),
                        self.report_playback_error(
                            getattr(voice_client, "loop", None), guild_id, error
                        ),
                    ) if error else None,
                )
            except Exception as error:
                logger.exception("speech mixer could not start: guild=%s", guild_id)
                self.report_playback_error(
                    getattr(voice_client, "loop", None), guild_id, error
                )
                mixer.cleanup()

        if voice_client.is_playing() or voice_client.is_paused():
            voice_client.stop()
            loop = getattr(voice_client, "loop", None)
            if loop is not None and not loop.is_closed():
                loop.call_later(delay, start)
            else:
                start()
        else:
            start()

    def clear(self, guild_id, voice_client=None):
        """Drop queued audio and reclaim files when leaving a voice channel."""
        mixer = mixer_dict.get(guild_id)
        if mixer is not None:
            mixer.clear_foreground()
        speech_mixer = speech_mixer_dict.pop(guild_id, None)
        if speech_mixer is not None:
            speech_mixer.cleanup()
        queue = queue_dict.pop(guild_id, None)
        while queue:
            source, cleanup_paths, _ = self._unpack_queue_item(queue.popleft())
            try:
                source.cleanup()
            except Exception:
                pass
            self._cleanup(cleanup_paths)

        active = active_dict.get(guild_id)
        if active is not None:
            if voice_client is not None and (
                voice_client.is_playing() or voice_client.is_paused()
            ):
        # この音声ソースはまだ AudioPlayer スレッドが使用中。
        # stop() により読み込みが終わった後、after callback で後始末する。
                voice_client.stop()
            else:
                active_dict.pop(guild_id, None)
                source, cleanup_paths = active
                try:
                    source.cleanup()
                except Exception:
                    pass
                self._cleanup(cleanup_paths)

    def play(self, voice_client, guild_id, queue):
        if not queue or voice_client.is_playing():
            return
        if not self._voice_connected(voice_client):
            self._discard_queue(guild_id, queue)
            return
        source, cleanup_paths, _ = self._unpack_queue_item(queue.popleft())
        active_dict[guild_id] = (source, cleanup_paths)

        def after(error):
            if error:
                logger.error("audio playback failed: guild=%s error=%r", guild_id, error)
                self.report_playback_error(
                    getattr(voice_client, "loop", None), guild_id, error
                )
            self._cleanup(cleanup_paths)
            current = active_dict.get(guild_id)
            if current is not None and current[0] is source:
                active_dict.pop(guild_id, None)
        # discord.py の after は音声スレッドから呼び出される。
        # asyncio ループへ次の項目を登録し、VoiceClient 状態との競合を防ぐ。
            loop = getattr(voice_client, "loop", None)
            if loop is not None and not loop.is_closed():
                self._schedule_play(voice_client, guild_id, queue)

        try:
            voice_client.play(source, after=after)
        except Exception as error:
            active_dict.pop(guild_id, None)
            try:
                source.cleanup()
            except Exception:
                logger.exception("audio source cleanup failed: guild=%s", guild_id)
            self._cleanup(cleanup_paths)
            if not self._voice_connected(voice_client):
                logger.info("speech playback skipped after voice disconnect: guild=%s", guild_id)
                self._discard_queue(guild_id, queue)
                return
            self.report_playback_error(
                getattr(voice_client, "loop", None), guild_id, error
            )
            raise
