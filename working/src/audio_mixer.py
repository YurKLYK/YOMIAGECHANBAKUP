"""PCM audio mixing for music playback with speech ducking."""

from array import array
from collections import deque
import logging
import os
from threading import RLock
import sys
import time

import discord
import numpy as np
from src import performance_events


logger = logging.getLogger(__name__)


PCM_FRAME_BYTES = 3840  # 20 ms of 48 kHz, stereo, signed 16-bit PCM.
# Tsukemono: one read() frame is 20 ms; external-ducking ramps step per frame.
_FRAME_SECONDS = 0.02
_pcm_taps = {}
_pcm_taps_lock = RLock()

# Diagnostic only: YOMIAGE_AUDIO_RMS_DEBUG=1 logs per-layer RMS every
# ~5 s of frames so silent-playback reports can be split into
# source/mixer/transport causes. Off by default; read() stays cheap.
_RMS_DEBUG = os.environ.get("YOMIAGE_AUDIO_RMS_DEBUG") == "1"
_RMS_LOG_EVERY_FRAMES = 250


def _frame_rms(data):
    if not data:
        return 0.0
    samples = np.frombuffer(data[: len(data) - len(data) % 2], dtype="<i2")
    if samples.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)))


def register_pcm_tap(guild_id, callback):
    """Observe the final mixed PCM for a guild without consuming its source."""
    with _pcm_taps_lock:
        _pcm_taps[int(guild_id)] = callback


def unregister_pcm_tap(guild_id, callback=None):
    with _pcm_taps_lock:
        current = _pcm_taps.get(int(guild_id))
        if callback is None or current is callback:
            _pcm_taps.pop(int(guild_id), None)


def has_pcm_tap(guild_id):
    with _pcm_taps_lock:
        return int(guild_id) in _pcm_taps


def _emit_pcm_tap(guild_id, frame):
    if guild_id is None:
        return
    with _pcm_taps_lock:
        callback = _pcm_taps.get(int(guild_id))
    if callback is not None:
        try:
            callback(frame)
        except Exception:
            logger.exception("PCM tap failed: guild=%s", guild_id)


class MusicSpeechMixer(discord.AudioSource):
    """Mix one music source with a queue of speech sources.

    Discord only permits one active ``VoiceClient.play`` source. This source
    stays attached while music mode is active and mixes generated speech into
    the music PCM stream. Music is smoothly ducked only while speech has data.
    """

    def __init__(
        self,
        *,
        music_volume=1.0,
        speech_volume=1.0,
        ducking_volume=0.25,
        attack_step=0.20,
        release_step=0.05,
        on_cleanup=None,
        on_foreground_error=None,
        guild_id=None,
    ):
        self.music_volume = max(0.0, min(2.0, float(music_volume)))
        self.speech_volume = max(0.0, min(2.0, float(speech_volume)))
        self.ducking_volume = max(0.0, min(self.music_volume, float(ducking_volume)))
        self.attack_step = max(0.01, float(attack_step))
        self.release_step = max(0.01, float(release_step))
        self._music_gain = self.music_volume
        self._background = None
        self._ambient = None
        self._background_after = None
        self._background_paused = False
        self._foreground = None
        self._foreground_after = None
        self._foreground_queue = deque()
        self._foreground_overlays = []
        self._closed = False
        self._lock = RLock()
        self._on_cleanup = on_cleanup
        self._on_foreground_error = on_foreground_error
        self.guild_id = guild_id
        self._last_active_frame_at = None
        # Tsukemono: external (other-bot) ducking state. Ratios multiply the
        # normal gain; the *_ratio_current values ramp toward their targets
        # one 20 ms frame at a time in read(). Inactive + ratio 1.0 = legacy.
        self._external_ducking_active = False
        self._external_music_ratio = 1.0
        self._external_ambient_ratio = 1.0
        self._external_music_ratio_current = 1.0
        self._external_ambient_ratio_current = 1.0
        self._external_attack_seconds = 0.15
        self._external_release_seconds = 0.8
        self._rms_debug_frames = 0

    def is_opus(self):
        return False

    def configure(self, *, music_volume, speech_volume, ducking_volume):
        with self._lock:
            self.music_volume = max(0.0, min(2.0, float(music_volume)))
            self.speech_volume = max(0.0, min(2.0, float(speech_volume)))
            self.ducking_volume = max(
                0.0, min(self.music_volume, float(ducking_volume))
            )
            self._music_gain = min(self._music_gain, self.music_volume)

    # Tsukemono: external ducking API. Safe to call from the event-loop
    # thread while read() runs on the Discord player thread (guarded by
    # the existing _lock). No FFmpeg restart; playback position is kept.
    def set_external_ducking(
        self,
        active,
        *,
        music_ratio=0.35,
        ambient_ratio=0.32,
        attack_seconds=0.15,
        release_seconds=0.8,
    ):
        """Duck music/ambient for an external TTS bot speaking in this VC.

        Ratios are multipliers (0..1) of the normal gain. ``active=False``
        ramps back to ratio 1.0 over ``release_seconds``. Repeated calls
        with the same values are harmless (the ramp just continues).
        """
        with self._lock:
            self._external_ducking_active = bool(active)
            self._external_music_ratio = max(0.0, min(1.0, float(music_ratio)))
            self._external_ambient_ratio = max(0.0, min(1.0, float(ambient_ratio)))
            self._external_attack_seconds = max(0.0, float(attack_seconds))
            self._external_release_seconds = max(0.0, float(release_seconds))

    def clear_external_ducking(self):
        """Release external ducking, ramping back over the last release time."""
        with self._lock:
            self._external_ducking_active = False

    @property
    def external_ducking_active(self):
        with self._lock:
            return self._external_ducking_active

    def _next_external_ratios(self):
        # Tsukemono: advance the music/ambient ratios one frame toward
        # their targets. The step is sized so a full 1.0 -> ratio (attack)
        # or ratio -> 1.0 (release) transition takes the configured
        # seconds; a mid-ramp reversal therefore finishes proportionally
        # sooner. Returns (music_ratio, ambient_ratio) for this frame.
        with self._lock:
            if (
                not self._external_ducking_active
                and self._external_music_ratio_current == 1.0
                and self._external_ambient_ratio_current == 1.0
            ):
                return 1.0, 1.0
            current = []
            for ratio, value in (
                (self._external_music_ratio, self._external_music_ratio_current),
                (self._external_ambient_ratio, self._external_ambient_ratio_current),
            ):
                target = ratio if self._external_ducking_active else 1.0
                if value == target:
                    current.append(value)
                    continue
                attacking = target < value
                seconds = (
                    self._external_attack_seconds
                    if attacking
                    else self._external_release_seconds
                )
                # Span of a full transition in this direction.
                span = abs(1.0 - ratio)
                if seconds <= 0.0 or span == 0.0:
                    current.append(target)
                    continue
                step = span * _FRAME_SECONDS / seconds
                if attacking:
                    current.append(max(target, value - step))
                else:
                    current.append(min(target, value + step))
            (
                self._external_music_ratio_current,
                self._external_ambient_ratio_current,
            ) = current
            return current[0], current[1]

    def performance_activity(self):
        """Nonblocking numeric state for optional telemetry; None means unavailable."""
        if not self._lock.acquire(blocking=False):
            return None
        try:
            music = not self._closed and self._background is not None and not self._background_paused
            speech = self._foreground is not None or bool(self._foreground_overlays)
            return music, music and speech
        finally:
            self._lock.release()

    @property
    def closed(self):
        with self._lock:
            return self._closed

    @property
    def has_background(self):
        with self._lock:
            return self._background is not None

    @property
    def background_paused(self):
        with self._lock:
            return self._background is not None and self._background_paused

    def try_background_paused(self, timeout=0.05):
        """Read pause state without ever stalling the Discord event loop."""
        if not self._lock.acquire(timeout=max(0.0, float(timeout))):
            logger.warning("audio mixer state lock timed out: guild=%s", self.guild_id)
            return None
        try:
            return self._background is not None and self._background_paused
        finally:
            self._lock.release()

    @staticmethod
    def _finish_source(source, after):
        if source is not None:
            try:
                source.cleanup()
            except Exception:
                logger.exception("audio source cleanup failed")
        if after is not None:
            try:
                after()
            except Exception:
                logger.exception("audio source completion callback failed")

    def set_background(self, source, after=None):
        if source.is_opus():
            raise TypeError("MusicSpeechMixer requires PCM audio sources.")
        with self._lock:
            if self._closed:
                source.cleanup()
                return False
            previous = (self._background, self._background_after)
            self._background = source
            self._background_after = after
            self._background_paused = False
            self._last_active_frame_at = None
        self._finish_source(*previous)
        return True

    def clear_background(self, *, notify=False):
        with self._lock:
            source = self._background
            after = self._background_after if notify else None
            self._background = None
            self._background_after = None
            self._background_paused = False
        self._finish_source(source, after)
        return source is not None

    def set_ambient(self, source):
        """Attach an independent ambience source without touching music or speech."""
        with self._lock:
            self._ambient = source

    def clear_ambient(self, source=None):
        with self._lock:
            if source is None or self._ambient is source:
                self._ambient = None

    def pause_background(self):
        with self._lock:
            if self._background is None or self._background_paused:
                return False
            self._background_paused = True
            self._last_active_frame_at = None
            return True

    def resume_background(self):
        with self._lock:
            if self._background is None or not self._background_paused:
                return False
            self._background_paused = False
            return True

    def enqueue_foreground(
        self,
        source,
        after=None,
        *,
        overlap=False,
        max_queue_size=50,
        priority=0,
    ):
        if source.is_opus():
            raise TypeError("MusicSpeechMixer requires PCM audio sources.")
        discarded = []
        with self._lock:
            if self._closed:
                discarded.append((source, after))
                accepted = False
            else:
                queued_count = (
                    len(self._foreground_queue)
                    + len(self._foreground_overlays)
                    + (self._foreground is not None)
                )
                if queued_count >= max_queue_size:
                    discarded.append((source, after))
                    accepted = False
                elif overlap:
                    self._foreground_overlays.append((source, after))
                    accepted = True
                else:
                    item = (source, after, int(priority))
                    for index, queued_item in enumerate(self._foreground_queue):
                        if queued_item[2] < item[2]:
                            self._foreground_queue.insert(index, item)
                            break
                    else:
                        self._foreground_queue.append(item)
                    accepted = True
        for item in discarded:
            self._finish_source(*item)
        return accepted

    def clear_foreground(self):
        with self._lock:
            discarded = [item[:2] for item in self._foreground_queue]
            self._foreground_queue.clear()
            discarded.extend(self._foreground_overlays)
            self._foreground_overlays.clear()
            if self._foreground is not None:
                discarded.insert(0, (self._foreground, self._foreground_after))
                self._foreground = None
                self._foreground_after = None
        for item in discarded:
            self._finish_source(*item)

    def _read_primary_foreground(self):
        while True:
            with self._lock:
                if self._foreground is None and self._foreground_queue:
                    item = self._foreground_queue.popleft()
                    self._foreground, self._foreground_after = item[:2]
                source = self._foreground
                if source is None:
                    return b""
            # Never hold the shared state lock across source I/O. FFmpeg pipes
            # can stall; keeping the lock here used to freeze snapshotting and
            # consequently the entire asyncio/Discord heartbeat thread.
            try:
                data = source.read()
            except Exception as error:
                logger.exception("speech source read failed: guild=%s", self.guild_id)
                data = b""
                if self._on_foreground_error is not None:
                    try:
                        self._on_foreground_error(error)
                    except Exception:
                        logger.exception(
                            "speech source error callback failed: guild=%s",
                            self.guild_id,
                        )
            with self._lock:
                if data:
                    return data if self._foreground is source else b""
                if self._foreground is source:
                    finished = (self._foreground, self._foreground_after)
                    self._foreground = None
                    self._foreground_after = None
                else:
                    finished = (None, None)
            self._finish_source(*finished)

    def _read_foregrounds(self):
        frames = []
        primary = self._read_primary_foreground()
        if primary:
            frames.append(primary)
        finished = []
        with self._lock:
            overlays = list(self._foreground_overlays)
        for source, after in overlays:
            try:
                data = source.read()
            except Exception as error:
                logger.exception("overlap speech source read failed: guild=%s", self.guild_id)
                data = b""
                if self._on_foreground_error is not None:
                    try:
                        self._on_foreground_error(error)
                    except Exception:
                        logger.exception(
                            "speech source error callback failed: guild=%s",
                            self.guild_id,
                        )
            if data:
                with self._lock:
                    if (source, after) in self._foreground_overlays:
                        frames.append(data)
                continue
            with self._lock:
                item = (source, after)
                if item in self._foreground_overlays:
                    self._foreground_overlays.remove(item)
                    finished.append(item)
        for item in finished:
            self._finish_source(*item)
        return frames

    def _read_background(self):
        with self._lock:
            source = self._background
            paused = self._background_paused
            if source is None or paused:
                return b""
        data = source.read()
        with self._lock:
            if data:
                return data if self._background is source else b""
            if self._background is source:
                finished = (self._background, self._background_after)
                self._background = None
                self._background_after = None
                self._background_paused = False
            else:
                finished = (None, None)
        self._finish_source(*finished)
        return b""

    def _next_music_gain(self, speech_active, external_music_ratio=1.0):
        foreground_target = self.ducking_volume if speech_active else self.music_volume
        # Tsukemono: external ducking targets music_volume * ratio. When
        # both own-foreground and external ducking apply, take the lower
        # target only -- never multiply the two duckings together.
        external_target = self.music_volume * max(
            0.0, min(1.0, float(external_music_ratio))
        )
        target = min(foreground_target, external_target)
        if self._music_gain > target and external_target < foreground_target:
            # Tsukemono: the external ratio is already ramped per frame,
            # so track its target directly instead of lagging behind it
            # with attack_step (matters when attack_seconds is very short).
            self._music_gain = target
            return self._music_gain
        step = self.attack_step if target < self._music_gain else self.release_step
        if self._music_gain < target:
            self._music_gain = min(target, self._music_gain + step)
        elif self._music_gain > target:
            self._music_gain = max(target, self._music_gain - step)
        return self._music_gain

    @staticmethod
    def _pcm_samples(data):
        samples = array("h")
        samples.frombytes(data[: len(data) - len(data) % 2])
        if sys.byteorder != "little":
            samples.byteswap()
        return samples

    @classmethod
    def _mix_pcm(cls, music, speech, music_gain, speech_gain=1.0):
        return cls._mix_pcm_frames(music, [speech], music_gain, speech_gain)

    @classmethod
    def _mix_pcm_frames(cls, music, speech_frames, music_gain, speech_gain=1.0):
        music_samples = cls._pcm_samples(
            music[:PCM_FRAME_BYTES].ljust(PCM_FRAME_BYTES, b"\0")
        )
        speeches = [
            cls._pcm_samples(frame[:PCM_FRAME_BYTES].ljust(PCM_FRAME_BYTES, b"\0"))
            for frame in speech_frames
        ]
        output = array("h", [0]) * len(music_samples)
        sample_count = len(output)
        for index in range(sample_count):
            mixed = int(music_samples[index] * music_gain)
            for speech_samples in speeches:
                mixed += int(speech_samples[index] * speech_gain)
            output[index] = max(-32768, min(32767, mixed))
        if sys.byteorder != "little":
            output.byteswap()
        return output.tobytes()

    def read(self):
        frame_started = time.monotonic()
        with self._lock:
            if self._closed:
                return b""
        speeches = self._read_foregrounds()
        music = self._read_background()
        with self._lock:
            ambient_source = self._ambient
        ambient = b""
        if ambient_source is not None:
            try:
                ambient = ambient_source.read(speech_active=bool(speeches))
            except Exception:
                logger.exception("ambient source read failed: guild=%s", self.guild_id)
                self.clear_ambient(ambient_source)
                performance_events.observe("ambient_errors", 1)
        # Tsukemono: advance external-ducking ramps every frame, even
        # while silent, so they track wall-clock time. The ambient
        # engine still only self-ducks for own foreground speech
        # (speech_active above); the external share is applied here as
        # the ambient frame gain, not by also flagging speech_active.
        external_music_ratio, external_ambient_ratio = self._next_external_ratios()
        gain = self._next_music_gain(bool(speeches), external_music_ratio)
        if speeches or ambient:
            frames = [music, *speeches]
            gains = [gain, *([self.speech_volume] * len(speeches))]
            if ambient:
                frames.append(ambient)
                gains.append(external_ambient_ratio)  # Tsukemono: was 1.0
            frame = mix_pcm_frames(frames, gains)
        elif music:
            frame = music if gain == 1.0 else self._mix_pcm(music, b"", gain)
        else:
            frame = b"\0" * PCM_FRAME_BYTES
        if music or speeches or ambient:
            glitched = performance_events.audio_frame_gap(self.guild_id, self._last_active_frame_at, frame_started)
            if glitched and ambient:
                performance_events.observe("ambient_underruns", 1)
            self._last_active_frame_at = frame_started
        else:
            self._last_active_frame_at = None
        _emit_pcm_tap(self.guild_id, frame)
        if _RMS_DEBUG and (music or ambient or speeches):
            self._rms_debug_frames += 1
            if self._rms_debug_frames >= _RMS_LOG_EVERY_FRAMES:
                self._rms_debug_frames = 0
                logger.info(
                    "audio rms debug: guild=%s music_rms=%.1f ambient_rms=%.1f "
                    "final_rms=%.1f gain=%.3f music_volume=%.3f "
                    "external_music_ratio=%.3f external_ambient_ratio=%.3f "
                    "speeches=%d",
                    self.guild_id,
                    _frame_rms(music),
                    _frame_rms(ambient),
                    _frame_rms(frame),
                    gain,
                    self.music_volume,
                    external_music_ratio,
                    external_ambient_ratio,
                    len(speeches),
                )
        return frame

    def cleanup(self):
        # AudioSource.__del__ may call cleanup when __init__ failed before the
        # lock was created (for example during a live module upgrade).
        if not hasattr(self, "_lock"):
            return
        with self._lock:
            if self._closed:
                return
            self._closed = True
            # Tsukemono: drop external-ducking state with the mixer.
            self._external_ducking_active = False
            self._external_music_ratio_current = 1.0
            self._external_ambient_ratio_current = 1.0
        self.clear_background()
        self.clear_ambient()
        self.clear_foreground()
        if self._on_cleanup is not None:
            self._on_cleanup(self)


def mix_pcm_frames(frames, gains=None):
    """Mix arbitrary 20 ms PCM frames using the same clipping rules as TTS/music.

    This is the common primitive used by the radio receiver and the existing
    music/speech mixer. Inputs are 48 kHz stereo signed 16-bit PCM.
    """

    frames = list(frames)
    if not frames:
        return b"\0" * PCM_FRAME_BYTES
    gains = list(gains) if gains is not None else [1.0] * len(frames)
    if len(gains) != len(frames):
        raise ValueError("gains must have the same length as frames")
    # Keep the existing per-source truncation-before-sum behavior. NumPy runs
    # the sample loop outside Python, so concurrent VC player threads do not
    # contend over thousands of Python iterations every 20 ms.
    mixed = np.zeros(PCM_FRAME_BYTES // 2, dtype=np.int32)
    for frame, gain in zip(frames, gains, strict=True):
        samples = np.frombuffer(
            frame[:PCM_FRAME_BYTES].ljust(PCM_FRAME_BYTES, b"\0"), dtype="<i2"
        )
        mixed += np.trunc(samples.astype(np.float64) * gain).astype(np.int32)
    return np.clip(mixed, -32768, 32767).astype("<i2").tobytes()
