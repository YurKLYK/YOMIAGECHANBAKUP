"""Bounded, local PCM ambience layers for the shared voice mixer."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import json
import hashlib
import logging
from pathlib import Path
import random
import subprocess
from threading import RLock
import time

import numpy as np

from src import performance_events
from src.audio_mixer import PCM_FRAME_BYTES

logger = logging.getLogger(__name__)
ASSET_DIR = Path(__file__).resolve().parents[1] / "assets" / "ambient"
FRAME_SAMPLES = PCM_FRAME_BYTES // 4  # 20 ms, 48 kHz, stereo int16
MAX_LAYERS = 3
MAX_ACTIVE_VCS = 32
MAX_TRANSITION_LAYERS = 6
MAX_CACHE_BYTES = 48 * 1024 * 1024
DECODE_SECONDS = 16
DEFAULT_VOLUME = 0.16
PRESETS = {
    "rainy_cafe": ("雨の日の喫茶店", (("light_rain", .16), ("cafe", .12))),
    "night_camp": ("深夜のキャンプ", (("campfire", .17), ("night_insects", .10))),
    "night_train": ("夜行列車", (("train", .12), ("light_rain", .15))),
    "forest": ("静かな森林", (("wind", .09), ("stream", .10), ("birds", .07))),
    "seaside": ("海辺の休息", (("waves", .15), ("wind", .07))),
    "thunderstorm": ("雷雨", (("heavy_rain", .18),)),
    "study": ("静かな作業部屋", (("clock", .06), ("air_conditioner", .10))),
}
DEFAULT_RANDOM = {
    "min_interval": 35.0, "max_interval": 80.0, "frequency": .55,
    "volume_min": .05, "volume_max": .12, "candidates": ["thunder"],
    "max_simultaneous": 1, "fade_seconds": .5,
}


class AmbientAssetError(RuntimeError):
    pass


class AmbientClipCache:
    """One process-wide LRU. Decoding runs in a worker thread, never in the event loop."""

    def __init__(self, directory=ASSET_DIR, limit_bytes=MAX_CACHE_BYTES):
        self.directory = Path(directory)
        self.limit_bytes = limit_bytes
        self._lock = RLock()
        self._clips = OrderedDict()
        self._bytes = 0
        self._decode_gate = asyncio.Semaphore(1)
        self.catalog = json.loads((self.directory / "manifest.json").read_text())

    def _decode(self, asset_id):
        item = self.catalog.get(asset_id)
        if item is None:
            raise AmbientAssetError("環境音の種類が見つかりません。")
        path = self.directory / item["file"]
        if not path.is_file():
            raise AmbientAssetError(f"素材「{asset_id}」がありません。管理者に連絡してください。")
        if hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
            raise AmbientAssetError(f"素材「{asset_id}」が破損しています。管理者に連絡してください。")
        try:
            result = subprocess.run(
                ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(path),
                 "-t", str(DECODE_SECONDS), "-f", "s16le", "-ac", "2", "-ar", "48000", "-"],
                capture_output=True, check=False, timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise AmbientAssetError(f"素材「{asset_id}」を読み込めませんでした。") from error
        if result.returncode or len(result.stdout) < PCM_FRAME_BYTES * 5:
            raise AmbientAssetError(f"素材「{asset_id}」を再生できませんでした。")
        raw = np.frombuffer(result.stdout, dtype="<i2").reshape(-1, 2).copy()
        # The last 250 ms blend into the first 250 ms. The next pass starts
        # after that overlap, so neither boundary is repeated or silent.
        overlap = min(len(raw) // 8, 12000)
        tail = raw[-overlap:].astype(np.float32)
        head = raw[:overlap].astype(np.float32)
        ramp = np.linspace(0, 1, overlap, dtype=np.float32)[:, None]
        raw[-overlap:] = np.clip(tail * (1-ramp) + head * ramp, -32768, 32767).astype("<i2")
        return raw, overlap

    async def get(self, asset_id):
        with self._lock:
            hit = self._clips.get(asset_id)
            if hit is not None:
                self._clips.move_to_end(asset_id)
                return hit
        async with self._decode_gate:
            with self._lock:
                hit = self._clips.get(asset_id)
                if hit is not None:
                    self._clips.move_to_end(asset_id)
                    return hit
            clip = await asyncio.to_thread(self._decode, asset_id)
            with self._lock:
                self._clips[asset_id] = clip
                self._bytes += clip[0].nbytes
                while self._bytes > self.limit_bytes and len(self._clips) > 1:
                    _, old = self._clips.popitem(last=False)
                    self._bytes -= old[0].nbytes
            return clip

    @property
    def bytes_used(self):
        with self._lock:
            return self._bytes


@dataclass
class AmbientLayer:
    layer_id: int
    asset_id: str
    clip: tuple
    volume: float
    gain: float = 0.0
    position: int = 0
    muted: bool = False
    paused: bool = False
    retiring: bool = False
    fade_seconds: float = 1.0


@dataclass
class RandomEvent:
    asset_id: str
    clip: tuple
    volume: float
    fade_seconds: float
    position: int = 0


class AmbientEngine:
    """A guild-local source read from the existing MusicSpeechMixer audio thread."""

    def __init__(self, cache: AmbientClipCache, guild_id: int):
        self.cache = cache
        self.guild_id = guild_id
        self._lock = RLock()
        self.layers = {}
        self._next_layer_id = 1
        self.ducking = True
        self.random_config = None
        self._random_clips = {}
        self._events = []
        self._last_random = None
        self._played_seconds = 0.0
        self._next_random_at = 0.0
        self._closed = False
        self.errors = 0
        self._frames_rendered = 0

    async def add(self, asset_id, volume=DEFAULT_VOLUME, *, fade_seconds=1.0):
        if not 0 <= volume <= 0.5 or not 0 <= fade_seconds <= 10:
            raise ValueError("音量またはフェード時間が範囲外です。")
        with self._lock:
            if len([x for x in self.layers.values() if not x.retiring]) >= MAX_LAYERS:
                raise ValueError("環境音は同時に3種類までです。")
        clip = await self.cache.get(asset_id)
        with self._lock:
            if self._closed:
                raise AmbientAssetError("環境音の再生は終了しました。")
            if len([x for x in self.layers.values() if not x.retiring]) >= MAX_LAYERS:
                raise ValueError("環境音は同時に3種類までです。")
            layer_id = self._next_layer_id
            self._next_layer_id += 1
            self.layers[layer_id] = AmbientLayer(layer_id, asset_id, clip, volume,
                                                  fade_seconds=fade_seconds)
            return layer_id

    def update(self, layer_id, *, volume=None, muted=None, paused=None, fade_seconds=None):
        with self._lock:
            layer = self.layers.get(int(layer_id))
            if layer is None or layer.retiring:
                raise ValueError("環境音レイヤーが見つかりません。")
            if volume is not None:
                if not 0 <= volume <= .5:
                    raise ValueError("音量は0〜50%で指定してください。")
                layer.volume = float(volume)
            if muted is not None:
                layer.muted = bool(muted)
            if paused is not None:
                layer.paused = bool(paused)
            if fade_seconds is not None:
                if not 0 <= fade_seconds <= 10:
                    raise ValueError("フェード時間は0〜10秒で指定してください。")
                layer.fade_seconds = float(fade_seconds)

    def remove(self, layer_id, *, immediate=False):
        with self._lock:
            layer = self.layers.get(int(layer_id))
            if layer is None:
                raise ValueError("環境音レイヤーが見つかりません。")
            if immediate:
                del self.layers[int(layer_id)]
            else:
                layer.retiring = True

    def stop(self):
        with self._lock:
            self.layers.clear()
            self._events.clear()
            self.random_config = None
            self._random_clips.clear()

    def close(self):
        self.stop()
        with self._lock:
            self._closed = True

    async def preset(self, items):
        if len(items) > MAX_LAYERS:
            raise ValueError("プリセットの環境音が多すぎます。")
        clips = []
        for asset_id, volume in items:
            if not 0 <= volume <= .5:
                raise ValueError("音量は0〜50%で指定してください。")
            clips.append((asset_id, float(volume), await self.cache.get(asset_id)))
        with self._lock:
            if self._closed:
                raise AmbientAssetError("環境音の再生は終了しました。")
            for layer in self.layers.values():
                layer.retiring = True
            if len(self.layers) + len(clips) > MAX_TRANSITION_LAYERS:
                self.layers = {key: value for key, value in self.layers.items() if not value.retiring}
            for asset_id, volume, clip in clips:
                layer_id = self._next_layer_id
                self._next_layer_id += 1
                self.layers[layer_id] = AmbientLayer(layer_id, asset_id, clip, volume)

    async def configure_random(self, config):
        if config is None:
            with self._lock:
                self.random_config = None
                self._events.clear()
                self._random_clips.clear()
            return
        config = dict(config)
        minimum = float(config.get("min_interval", 35))
        maximum = float(config.get("max_interval", 80))
        frequency = float(config.get("frequency", .55))
        low = float(config.get("volume_min", .05))
        high = float(config.get("volume_max", .12))
        cap = int(config.get("max_simultaneous", 1))
        fade = float(config.get("fade_seconds", .5))
        candidates = list(dict.fromkeys(config.get("candidates", [])))
        if not (3 <= minimum <= maximum <= 600 and 0 <= frequency <= 1 and
                0 <= low <= high <= .5 and 1 <= cap <= 2 and 0 <= fade <= 5 and
                1 <= len(candidates) <= 5):
            raise ValueError("ランダム再生設定が範囲外です。")
        clips = {asset_id: await self.cache.get(asset_id) for asset_id in candidates}
        with self._lock:
            self.random_config = {"min_interval": minimum, "max_interval": maximum,
                                  "frequency": frequency, "volume_min": low,
                                  "volume_max": high, "max_simultaneous": cap,
                                  "fade_seconds": fade, "candidates": candidates}
            self._random_clips = clips
            self._next_random_at = self._played_seconds + random.uniform(minimum, maximum)

    def status(self):
        with self._lock:
            return {"layers": [{"id": x.layer_id, "asset": x.asset_id,
                                "volume": x.volume, "muted": x.muted,
                                "paused": x.paused, "fade_seconds": x.fade_seconds}
                               for x in self.layers.values() if not x.retiring],
                    "ducking": self.ducking, "random": dict(self.random_config) if self.random_config else None}

    def _take(self, clip, position, count, *, loop):
        data, overlap = clip
        result = np.zeros((count, 2), dtype=np.float32)
        filled = 0
        while filled < count:
            if position >= len(data):
                if not loop:
                    break
                position = overlap
            amount = min(count - filled, len(data) - position)
            result[filled:filled + amount] = data[position:position + amount]
            filled += amount
            position += amount
        return result, position

    def read(self, *, speech_active=False):
        started = time.perf_counter()
        try:
            with self._lock:
                if self._closed or (not self.layers and not self._events and not self.random_config):
                    return b""
                self._played_seconds += .02
                config = self.random_config
                if config and self._played_seconds >= self._next_random_at:
                    self._next_random_at += random.uniform(config["min_interval"], config["max_interval"])
                    if random.random() <= config["frequency"] and len(self._events) < config["max_simultaneous"]:
                        choices = [x for x in config["candidates"] if x != self._last_random]
                        choice = random.choice(choices or config["candidates"])
                        self._last_random = choice
                        self._events.append(RandomEvent(choice, self._random_clips[choice],
                                           random.uniform(config["volume_min"], config["volume_max"]),
                                           config["fade_seconds"]))
                if not self.layers and not self._events:
                    return b""
                result = np.zeros((FRAME_SAMPLES, 2), dtype=np.float32)
                remove = []
                duck = .32 if self.ducking and speech_active else 1.0
                for layer in self.layers.values():
                    target = 0.0 if layer.retiring or layer.muted or layer.paused else layer.volume
                    if layer.paused and layer.gain <= 0:
                        continue
                    frame, layer.position = self._take(layer.clip, layer.position, FRAME_SAMPLES, loop=True)
                    change = .02 / max(.02, layer.fade_seconds)
                    new_gain = layer.gain + max(-change, min(change, target - layer.gain))
                    ramp = np.linspace(layer.gain, new_gain, FRAME_SAMPLES, dtype=np.float32)[:, None]
                    result += frame * ramp * duck
                    layer.gain = new_gain
                    if layer.retiring and layer.gain <= 0:
                        remove.append(layer.layer_id)
                for layer_id in remove:
                    self.layers.pop(layer_id, None)
                events = []
                for event in self._events:
                    frame, event.position = self._take(event.clip, event.position, FRAME_SAMPLES, loop=False)
                    length = len(event.clip[0])
                    fade_samples = max(1, round(event.fade_seconds * 48000))
                    positions = np.arange(event.position - FRAME_SAMPLES, event.position)
                    envelope = np.minimum(1, np.minimum(positions / fade_samples,
                                                        (length - positions) / fade_samples))
                    result += frame * np.clip(envelope, 0, 1)[:, None] * event.volume * duck
                    if event.position < length:
                        events.append(event)
                self._events = events
                return np.clip(result, -32768, 32767).astype("<i2").tobytes()
        except Exception:
            self.errors += 1
            performance_events.observe("ambient_errors", 1)
            logger.exception("Ambient render failed: guild=%s", self.guild_id)
            self.stop()
            return b""
        finally:
            self._frames_rendered += 1
            if self._frames_rendered % 50 == 0:
                performance_events.observe("ambient_mix_ms", (time.perf_counter() - started) * 1000)


class AmbientRegistry:
    def __init__(self, cache):
        self.cache = cache
        self.engines = {}

    def get(self, guild_id):
        engine = self.engines.get(guild_id)
        if engine is None or engine._closed:
            if sum(self.active(key) for key in self.engines) >= MAX_ACTIVE_VCS:
                raise AmbientAssetError("現在、環境音の利用枠が満員です。しばらくしてからお試しください。")
            engine = AmbientEngine(self.cache, guild_id)
            self.engines[guild_id] = engine
        return engine

    def active(self, guild_id):
        engine = self.engines.get(guild_id)
        return bool(engine and (engine.status()["layers"] or engine.random_config))

    def close(self, guild_id):
        engine = self.engines.pop(guild_id, None)
        if engine is not None:
            engine.close()

    def metrics(self):
        states = [engine.status() for engine in self.engines.values()]
        return {"voice_connections": sum(bool(x["layers"] or x["random"]) for x in states),
                "layers": sum(len(x["layers"]) for x in states),
                "cache_bytes": self.cache.bytes_used,
                "errors": sum(x.errors for x in self.engines.values())}
