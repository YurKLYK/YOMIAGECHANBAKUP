"""Bounded, thread-safe numeric telemetry. Never stores utterance metadata."""

import math
import threading
import time
import uuid

BOOT_ID = uuid.uuid4().hex
_lock = threading.Lock()
_values = {
    name: {"hist": {}, "sum": 0.0, "count": 0}
    for name in ("tts_requests", "tts_errors", "tts_playbacks", "playback_errors", "audio_glitches")
}
_glitch_callback = None
_last_glitch = {}


def set_glitch_callback(callback):
    global _glitch_callback
    _glitch_callback = callback


def audio_frame_gap(guild_id, previous, now=None):
    """Record a delayed 20 ms audio frame, excluding starts and long pauses."""
    if guild_id is None or previous is None:
        return False
    now = time.monotonic() if now is None else now
    gap = now - previous
    if not 0.15 <= gap <= 5.0:
        return False
    with _lock:
        if now - _last_glitch.get(guild_id, -1e9) < 30:
            return False
        _last_glitch[guild_id] = now
    observe("audio_glitches", 1)
    callback = _glitch_callback
    if callback is not None:
        try:
            callback(guild_id, round(gap * 1000))
        except Exception:
            pass
    return True


def observe(name, value):
    try:
        value = float(value)
        if not math.isfinite(value) or value < 0:
            return
        bucket = str(min(800, round(math.log1p(value) / math.log(1.05))))
        with _lock:
            item = _values.setdefault(name, {"hist": {}, "sum": 0.0, "count": 0})
            item["hist"][bucket] = item["hist"].get(bucket, 0) + 1
            item["sum"] += value
            item["count"] += 1
    except Exception:
        pass


def snapshot():
    with _lock:
        return {key: {**value, "hist": dict(value["hist"])} for key, value in _values.items()}
