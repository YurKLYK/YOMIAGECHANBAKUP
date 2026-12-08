"""Per-utterance timings; no message text or user identifiers are recorded."""
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar

import discord
from src import performance_events

logger = logging.getLogger(__name__)
current = ContextVar("tts_timing", default=None)


@contextmanager
def stage(name):
    timing = current.get()
    start = time.monotonic()
    try:
        yield
    finally:
        if timing is not None:
            timing[name] = round((time.monotonic() - start) * 1000, 1)


class TimedAudio(discord.AudioSource):
    def __init__(self, source, timing, started, guild_id=None):
        self.source = source
        self.timing = dict(timing)
        self.started = started
        self.queued = time.monotonic()
        self.reported = False
        self.guild_id = guild_id
        self._last_frame_at = None

    def read(self):
        frame_started = time.monotonic()
        data = self.source.read()
        if data:
            performance_events.audio_frame_gap(self.guild_id, self._last_frame_at, frame_started)
            self._last_frame_at = frame_started
        else:
            self._last_frame_at = None
        if data and not self.reported:
            self.reported = True
            now = time.monotonic()
            self.timing["playback_wait_ms"] = round((now - self.queued) * 1000, 1)
            self.timing["total_ms"] = round((now - self.started) * 1000, 1)
            performance_events.observe("total_ms", self.timing["total_ms"])
            performance_events.observe("tts_playbacks", 1)
            logger.info("tts_latency %s", self.timing)
        return data

    def is_opus(self):
        return self.source.is_opus()

    def cleanup(self):
        if not self.reported:
            self.reported = True
            logger.info("tts_latency_unplayed %s", self.timing)
        self.source.cleanup()
