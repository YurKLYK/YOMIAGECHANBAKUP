"""Opt-in, guild-to-guild live radio built on decoded Discord PCM frames."""

from __future__ import annotations
from src.custom_emojis import render as ui_emoji

import asyncio
import logging
import math
import queue
import shlex
import threading
import time
import sys
from array import array
from collections import defaultdict, deque
from dataclasses import dataclass, field

import discord
from discord.opus import Decoder as OpusDecoder, OpusError

from src.audio_mixer import (
    MusicSpeechMixer,
    PCM_FRAME_BYTES,
    mix_pcm_frames,
    register_pcm_tap,
    unregister_pcm_tap,
)
from src.music_player import MusicPlayer, MusicSourceUnavailable
from src.rate_limiter import SlidingWindowLimiter

try:
    from discord.ext import voice_recv
except ImportError:  # The bot remains usable without the optional receive extra.
    voice_recv = None


logger = logging.getLogger(__name__)
OFFICIAL_STATION_ID = -1
RADIO_QUALITY_LABELS = {
    "high": "高音質",
    "radio": "ラジオ",
    "retro": "レトロラジオ",
    "broadcast": "ガチラジオ",
    "am": "AMラジオ",
    "fm": "FMラジオ",
    "sw": "SWラジオ",
}
FREE_RADIO_QUALITY_MODES = {"radio", "retro", "fm"}
PAID_RADIO_QUALITY_MODES = {"high", "broadcast", "am", "sw"}


from src.audio_quality import radioize_pcm_frame


class _BroadcastRadioFilter:
    """Stateful AM/FM-style band limiting, levelling, and subtle hiss."""

    def __init__(self):
        self._previous_input = 0.0
        self._highpass = 0.0
        self._lowpass = 0.0
        self._noise_state = 0x594F4D49

    def process(self, pcm):
        samples = array("h")
        samples.frombytes(pcm[:PCM_FRAME_BYTES].ljust(PCM_FRAME_BYTES, b"\0"))
        if sys.byteorder != "little":
            samples.byteswap()
        output = array("h", [0]) * len(samples)
        # One-pole filters at 48 kHz: remove rumble below about 180 Hz and
        # brightness above about 5.2 kHz, close to a speech-focused broadcast.
        highpass_alpha = 0.977
        lowpass_alpha = 0.405
        for offset in range(0, len(samples), 2):
            value = (samples[offset] + samples[offset + 1]) / 2
            self._highpass = highpass_alpha * (
                self._highpass + value - self._previous_input
            )
            self._previous_input = value
            self._lowpass += lowpass_alpha * (self._highpass - self._lowpass)
            # Gentle broadcast levelling/saturation keeps voices forward and
            # rounds peaks instead of producing digital clipping.
            levelled = 22000 * math.tanh((self._lowpass * 1.65) / 22000)
            self._noise_state = (
                1664525 * self._noise_state + 1013904223
            ) & 0xFFFFFFFF
            hiss = ((self._noise_state >> 24) - 128) * 0.22
            rendered = max(-32768, min(32767, round(levelled + hiss)))
            output[offset] = rendered
            output[offset + 1] = rendered
        if sys.byteorder != "little":
            output.byteswap()
        return output.tobytes()


class _AMRadioFilter:
    """Very low-fidelity AM/telephone-band radio effect."""

    def __init__(self):
        self._previous_input = 0.0
        self._highpass = 0.0
        self._lowpass = 0.0
        self._held_sample = 0
        self._sample_index = 0
        self._noise_state = 0x414D5244

    def process(self, pcm):
        samples = array("h")
        samples.frombytes(pcm[:PCM_FRAME_BYTES].ljust(PCM_FRAME_BYTES, b"\0"))
        if sys.byteorder != "little":
            samples.byteswap()
        output = array("h", [0]) * len(samples)
        # Roughly 300-3400 Hz, matching the narrow voice band associated with
        # distant AM broadcasts and old telephone/radio links.
        highpass_alpha = 0.962
        lowpass_alpha = 0.308
        for offset in range(0, len(samples), 2):
            value = (samples[offset] + samples[offset + 1]) / 2
            self._highpass = highpass_alpha * (
                self._highpass + value - self._previous_input
            )
            self._previous_input = value
            self._lowpass += lowpass_alpha * (self._highpass - self._lowpass)
            # Hold one in every six 48 kHz samples: an 8 kHz effective rate.
            if self._sample_index % 6 == 0:
                levelled = 19000 * math.tanh((self._lowpass * 2.0) / 19000)
                self._held_sample = round(levelled / 256) * 256
            self._sample_index += 1
            self._noise_state = (
                1103515245 * self._noise_state + 12345
            ) & 0x7FFFFFFF
            hiss = ((self._noise_state >> 23) - 128) * 0.55
            rendered = max(
                -32768, min(32767, round(self._held_sample + hiss))
            )
            output[offset] = rendered
            output[offset + 1] = rendered
        if sys.byteorder != "little":
            output.byteswap()
        return output.tobytes()


class _FMRadioFilter:
    """Stereo FM-style levelling with a light broadcast hiss."""

    def __init__(self):
        self._previous = [0.0, 0.0]
        self._highpass = [0.0, 0.0]
        self._lowpass = [0.0, 0.0]
        self._noise_state = 0x464D5244

    def process(self, pcm):
        samples = array("h")
        samples.frombytes(pcm[:PCM_FRAME_BYTES].ljust(PCM_FRAME_BYTES, b"\0"))
        if sys.byteorder != "little":
            samples.byteswap()
        output = array("h", [0]) * len(samples)
        for offset in range(0, len(samples), 2):
            self._noise_state = (
                1664525 * self._noise_state + 1013904223
            ) & 0xFFFFFFFF
            hiss = ((self._noise_state >> 24) - 128) * 0.08
            for channel in (0, 1):
                value = samples[offset + channel]
                self._highpass[channel] = 0.9935 * (
                    self._highpass[channel] + value - self._previous[channel]
                )
                self._previous[channel] = value
                self._lowpass[channel] += 0.663 * (
                    self._highpass[channel] - self._lowpass[channel]
                )
                levelled = 26000 * math.tanh(
                    (self._lowpass[channel] * 1.25) / 26000
                )
                output[offset + channel] = max(
                    -32768, min(32767, round(levelled + hiss))
                )
        if sys.byteorder != "little":
            output.byteswap()
        return output.tobytes()


class _ShortwaveRadioFilter:
    """Narrow-band shortwave sound with slow fading and radio noise."""

    def __init__(self):
        self._previous_input = 0.0
        self._highpass = 0.0
        self._lowpass = 0.0
        self._held_sample = 0
        self._sample_index = 0
        self._noise_state = 0x53575244

    def process(self, pcm):
        samples = array("h")
        samples.frombytes(pcm[:PCM_FRAME_BYTES].ljust(PCM_FRAME_BYTES, b"\0"))
        if sys.byteorder != "little":
            samples.byteswap()
        output = array("h", [0]) * len(samples)
        for offset in range(0, len(samples), 2):
            value = (samples[offset] + samples[offset + 1]) / 2
            self._highpass = 0.962 * (
                self._highpass + value - self._previous_input
            )
            self._previous_input = value
            self._lowpass += 0.269 * (self._highpass - self._lowpass)
            if self._sample_index % 6 == 0:
                # Two slow, shallow fades make the level drift without causing
                # the severe drop-outs of a deliberately broken connection.
                fade = 0.76 + 0.14 * math.sin(self._sample_index / 10500)
                fade += 0.08 * math.sin(self._sample_index / 3700)
                levelled = 18000 * math.tanh(
                    (self._lowpass * 2.1 * fade) / 18000
                )
                self._held_sample = round(levelled / 256) * 256
            self._sample_index += 1
            self._noise_state = (
                1103515245 * self._noise_state + 12345
            ) & 0x7FFFFFFF
            noise_byte = (self._noise_state >> 23) - 128
            hiss = noise_byte * 0.9
            crackle = noise_byte * 5 if (self._noise_state & 0x3FFF) == 0 else 0
            rendered = max(
                -32768,
                min(32767, round(self._held_sample + hiss + crackle)),
            )
            output[offset] = rendered
            output[offset + 1] = rendered
        if sys.byteorder != "little":
            output.byteswap()
        return output.tobytes()


class RadioUnavailable(RuntimeError):
    pass


class _FrameHub:
    """Render each station frame once, then copy it to bounded listener queues."""

    def __init__(self, *, vc_volume=1.0, radio_effect=False):
        self.vc_volume = float(vc_volume)
        self.radio_effect = radio_effect
        self._broadcast_filter = _BroadcastRadioFilter()
        self._am_filter = _AMRadioFilter()
        self._fm_filter = _FMRadioFilter()
        self._sw_filter = _ShortwaveRadioFilter()
        self._inputs = defaultdict(deque)
        self._subscribers = {}
        self._lock = threading.RLock()
        self._closed = threading.Event()
        self._has_subscribers = threading.Event()
        self._thread = threading.Thread(target=self._run, name="radio-pcm-hub", daemon=True)
        self._thread.start()

    def push(self, user_id, pcm):
        if self._closed.is_set() or not self._has_subscribers.is_set() or not pcm:
            return
        with self._lock:
            frames = self._inputs[int(user_id)]
            for offset in range(0, len(pcm), PCM_FRAME_BYTES):
                frames.append(pcm[offset:offset + PCM_FRAME_BYTES])
            while len(frames) > 10:
                frames.popleft()

    def subscribe(self, listener_id):
        return self.subscribe_with_quality(listener_id, "station")

    def subscribe_with_quality(self, listener_id, quality_mode="station"):
        frames = queue.Queue(maxsize=10)
        with self._lock:
            self._subscribers[int(listener_id)] = (frames, quality_mode)
            self._has_subscribers.set()
        return RadioAudioSource(self, int(listener_id), frames)

    def unsubscribe(self, listener_id):
        with self._lock:
            self._subscribers.pop(int(listener_id), None)
            if not self._subscribers:
                self._has_subscribers.clear()
                self._inputs.clear()

    def has_subscribers(self):
        return self._has_subscribers.is_set()

    def wait_for_subscriber(self, stop_event, interval=0.25):
        while not stop_event.is_set() and not self._closed.is_set():
            if self._has_subscribers.wait(interval):
                return True
        return False

    def set_subscriber_quality(self, listener_id, quality_mode):
        with self._lock:
            current = self._subscribers.get(int(listener_id))
            if current is None:
                return False
            frames, _old_mode = current
            self._subscribers[int(listener_id)] = (frames, quality_mode)
            return True

    def _render(self):
        with self._lock:
            active = []
            gains = []
            stale = []
            for user_id, frames in self._inputs.items():
                if frames:
                    active.append(frames.popleft())
                    # Bot-generated music/TTS/SE is already volume-adjusted by
                    # MusicSpeechMixer; vc_volume applies only to human input.
                    gains.append(1.0 if user_id == -1 else self.vc_volume)
                if not frames:
                    stale.append(user_id)
            for user_id in stale:
                self._inputs.pop(user_id, None)
        return mix_pcm_frames(active, gains)

    def _apply_effect(self, frame, effect):
        if effect == "broadcast":
            return self._broadcast_filter.process(frame)
        if effect == "am":
            return self._am_filter.process(frame)
        if effect == "fm":
            return self._fm_filter.process(frame)
        if effect == "sw":
            return self._sw_filter.process(frame)
        if effect:
            return radioize_pcm_frame(frame, strong=effect == "strong")
        return frame

    def _run(self):
        deadline = time.monotonic()
        while not self._closed.is_set():
            if not self._has_subscribers.is_set():
                with self._lock:
                    self._inputs.clear()
                deadline = time.monotonic()
                self._closed.wait(0.1)
                continue
            deadline += 0.02
            frame = self._render()
            with self._lock:
                subscribers = list(self._subscribers.values())
            rendered = {False: frame}
            for frames, preference in subscribers:
                effect = self.radio_effect if preference == "station" else preference
                if effect not in rendered:
                    rendered[effect] = self._apply_effect(frame, effect)
                try:
                    frames.put_nowait(rendered[effect])
                except queue.Full:
                    try:
                        frames.get_nowait()
                        frames.put_nowait(rendered[effect])
                    except queue.Empty:
                        pass
            self._closed.wait(max(0.0, deadline - time.monotonic()))

    def close(self):
        self._closed.set()
        self._has_subscribers.set()
        self._thread.join(timeout=1.0)
        with self._lock:
            self._inputs.clear()
            self._subscribers.clear()


class RadioAudioSource(discord.AudioSource):
    def __init__(self, hub, listener_id, frames):
        self._hub = hub
        self._listener_id = listener_id
        self._frames = frames
        self._closed = False

    def is_opus(self):
        return False

    def read(self):
        if self._closed:
            return b""
        try:
            return self._frames.get(timeout=0.04)
        except queue.Empty:
            return b"\0" * PCM_FRAME_BYTES

    def cleanup(self):
        if not self._closed:
            self._closed = True
            self._hub.unsubscribe(self._listener_id)


if voice_recv is not None:
    class _RadioSink(voice_recv.AudioSink):
        def __init__(self, hub):
            super().__init__()
            self.hub = hub
            self._decoders = {}
            self._decode_errors = defaultdict(int)

        def wants_opus(self):
            # Decode locally so a single malformed/DAVE-transition packet can
            # be dropped without terminating voice_recv's PacketRouter thread.
            return True

        def write(self, user, data):
            if (
                not self.hub.has_subscribers()
                or user is None
                or getattr(user, "bot", False)
                or not data.opus
            ):
                return
            decoder = self._decoders.setdefault(user.id, OpusDecoder())
            try:
                pcm = decoder.decode(data.opus, fec=False)
            except OpusError as error:
                count = self._decode_errors[user.id] + 1
                self._decode_errors[user.id] = count
                self._decoders[user.id] = OpusDecoder()
                if count == 1 or count % 100 == 0:
                    logger.warning(
                        "radio opus frame dropped: guild=%s user=%s count=%s error=%r",
                        getattr(getattr(self.voice_client, "guild", None), "id", None),
                        user.id,
                        count,
                        error,
                    )
                return
            self.hub.push(user.id, pcm)

        def cleanup(self):
            self._decoders.clear()
            self._decode_errors.clear()
else:
    _RadioSink = None


@dataclass
class RadioStation:
    guild_id: int
    voice_channel_id: int
    announcement_channel_id: int
    owner_id: int
    name: str
    description: str
    genre: str
    started_at: float
    hub: _FrameHub
    sink: object
    listeners: set[int] = field(default_factory=set)
    listener_channels: dict[int, int] = field(default_factory=dict)
    pcm_tap: object = None
    high_quality: bool = False
    official: bool = False
    current_track: str = ""
    link_broken: bool = False
    quality_mode: str = "radio"
    playlist_id: int | None = None
    playlist_url: str = ""
    home_guild_id: int = 0
    forum_thread_id: int | None = None


class RadioManager:
    """Own live station state. A relay backend can replace this class later."""

    def __init__(
        self, bot, database, connect_voice, disconnect_voice, plan_access=None,
        *, ffmpeg_path=None, ytdlp_path=None, official_name="",
        official_playlist_url="", tts_manager=None,
    ):
        self.bot = bot
        self.database = database
        self.connect_voice = connect_voice
        self.disconnect_voice = disconnect_voice
        self.plan_access = plan_access
        self.stations = {}
        self.listener_station = {}
        self.listener_mixers = {}
        self.listener_mix_mode = {}
        self.tts_manager = tts_manager
        self.ffmpeg_path = ffmpeg_path
        self.ytdlp_path = ytdlp_path
        self.official_name = official_name
        self.official_playlist_url = official_playlist_url
        self._official_task = None
        self._official_stop = threading.Event()
        self._playlist_tasks = {}
        self._forum_webhooks = {}
        self._forum_message_rate = SlidingWindowLimiter(
            10, {"user": 8, "station": 40}
        )
        self._last_start_notification = {}
        self._last_station_start = {}
        self._last_unavailable_notification = {}

    @property
    def available(self):
        return voice_recv is not None

    def active_stations(self):
        return sorted(
            self.stations.values(),
            key=lambda item: (
                not getattr(item, "official", False),
                -self.listener_count(item),
                item.name.lower(),
            ),
        )

    @staticmethod
    async def _set_server_mute(guild, enabled):
        member = getattr(guild, "me", None)
        voice = getattr(guild, "voice_client", None)
        state = getattr(member, "voice", None)
        if (
            member is None
            or voice is None
            or not voice.is_connected()
            or state is None
            or getattr(state, "channel", None) is None
        ):
            return False
        if bool(getattr(state, "mute", False)) == bool(enabled):
            return True
        try:
            await member.edit(
                mute=bool(enabled),
                reason=(
                    "YOMIAGECHAN radio stopped"
                    if enabled else "YOMIAGECHAN radio started"
                ),
            )
            return True
        except (AttributeError, discord.Forbidden, discord.HTTPException, TypeError):
            logger.warning(
                "radio server mute update failed: guild=%s enabled=%s",
                guild.id,
                enabled,
            )
            return False

    def listener_count(self, station):
        """Count humans currently present in every receiving voice channel."""
        total = 0
        for guild_id in station.listeners:
            guild = self.bot.get_guild(guild_id)
            voice = guild.voice_client if guild is not None else None
            channel = getattr(voice, "channel", None)
            total += sum(
                1 for member in getattr(channel, "members", ())
                if not getattr(member, "bot", False)
            )
        return total

    def resolve_quality(self, user_id, requested_mode):
        mode = str(requested_mode or "auto").strip().lower()
        if mode not in {"auto", "high", "radio", "retro", "broadcast", "am", "fm", "sw"}:
            mode = "auto"
        paid = (
            self.plan_access is not None
            and self.plan_access.plan_for(user_id) != "free"
        )
        if mode == "auto":
            return "high" if paid else "radio"
        if mode in PAID_RADIO_QUALITY_MODES and not paid:
            return "radio"
        return mode

    @staticmethod
    def quality_effect(mode):
        return {
            "high": False,
            "radio": True,
            "retro": "strong",
            "broadcast": "broadcast",
            "am": "am",
            "fm": "fm",
            "sw": "sw",
        }[mode]

    def set_quality(self, guild_id, user_id, mode):
        requested = str(mode).strip().lower()
        if requested not in {"auto", "high", "radio", "retro", "broadcast", "am", "fm", "sw"}:
            raise ValueError("ラジオ音質の指定が不正です。")
        if (
            requested in PAID_RADIO_QUALITY_MODES
            and self.resolve_quality(user_id, requested) != requested
        ):
            raise PermissionError("この音質はLITEプラン以上で利用できます。")
        self.database.set_radio_quality_mode(guild_id, requested)
        effective = self.resolve_quality(user_id, requested)
        station = self.stations.get(int(guild_id))
        if station is not None:
            station.quality_mode = effective
            station.high_quality = effective == "high"
            station.hub.radio_effect = self.quality_effect(effective)
        return effective

    def set_listener_quality(self, guild_id, mode, user_id=None):
        requested = str(mode).strip().lower()
        if requested not in {
            "station", "high", "radio", "retro", "broadcast", "am", "fm", "sw"
        }:
            raise ValueError("受信音質の指定が不正です。")
        if requested in PAID_RADIO_QUALITY_MODES and self.resolve_quality(
            user_id, requested
        ) != requested:
            raise PermissionError("この音質はLITEプラン以上で利用できます。")
        self.database.set_radio_listener_quality_mode(guild_id, requested)
        station_id = self.listener_station.get(int(guild_id))
        station = self.stations.get(station_id)
        if station is not None:
            effect = (
                "station" if requested == "station"
                else self.quality_effect(requested)
            )
            station.hub.set_subscriber_quality(guild_id, effect)
        return requested

    async def start_official(self):
        """Start the built-in looping playlist station once per process."""
        if self._official_task is not None and not self._official_task.done():
            return self.stations.get(OFFICIAL_STATION_ID)
        if not all((self.ffmpeg_path, self.ytdlp_path, self.official_playlist_url)):
            logger.warning("official radio disabled: ffmpeg, yt-dlp, or playlist missing")
            return None
        hub = _FrameHub(radio_effect=True)
        station = RadioStation(
            OFFICIAL_STATION_ID, 0, 0, 0,
            self.official_name or "ボット作者のオススメ曲コーナー",
            "ボット作者が選んだ曲を順番に流しています。",
            "音楽", time.time(), hub, None,
            high_quality=False, official=True, quality_mode="radio",
        )
        self.stations[OFFICIAL_STATION_ID] = station
        self._official_stop.clear()
        self._official_task = asyncio.create_task(
            self._playlist_loop(station), name="official-radio"
        )
        reporter = getattr(self.bot, "yomiage_anomaly_reporter", None)
        if reporter is not None:
            reporter.watch_task(self._official_task, "official_radio")
        return station

    @staticmethod
    def playlist_station_id(playlist_id):
        return -1_000_000 - int(playlist_id)

    async def start_playlist_radios(self):
        if not all((self.ffmpeg_path, self.ytdlp_path)):
            return
        for row in self.database.list_playlist_radios(enabled_only=True):
            station_id = self.playlist_station_id(row["id"])
            if station_id in self.stations:
                continue
            hub = _FrameHub(radio_effect=True)
            station = RadioStation(
                station_id, 0, 0, row["owner_id"], row["name"],
                row["description"], row["genre"], time.time(), hub, None,
                quality_mode="radio", playlist_id=row["id"],
                playlist_url=row["playlist_url"],
                link_broken=bool(row.get("link_broken", False)),
                home_guild_id=row["guild_id"],
                forum_thread_id=row.get("forum_thread_id"),
            )
            self.stations[station_id] = station
            await self.ensure_station_forum(station)
            task = asyncio.create_task(
                self._playlist_loop(station),
                name=f"playlist-radio-{row['id']}",
            )
            self._playlist_tasks[station_id] = task
            reporter = getattr(self.bot, "yomiage_anomaly_reporter", None)
            if reporter is not None:
                reporter.watch_task(task, f"playlist_radio_{row['id']}")

    async def create_playlist_radio(self, guild_id, owner_id, name, url, description="", genre="音楽"):
        limit = self.plan_access.playlist_radio_limit(owner_id) if self.plan_access else 1
        current = self.database.list_playlist_radios(owner_id)
        if limit is not None and len(current) >= limit:
            raise ValueError(f"現在のプランではプレイリスト局を{limit}局まで作成できます。")
        playlist_id = self.database.create_playlist_radio(
            guild_id, owner_id, name, url, description, genre
        )
        await self.start_playlist_radios()
        return self.stations.get(self.playlist_station_id(playlist_id))

    async def update_playlist_radio_url(self, playlist_id, owner_id, url):
        if not self.database.update_playlist_radio_url(playlist_id, owner_id, url):
            raise PermissionError("局が見つからないか、作成者ではありません。")
        station_id = self.playlist_station_id(playlist_id)
        station = self.stations.get(station_id)
        if station is not None:
            task = self._playlist_tasks.pop(station_id, None)
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            station.playlist_url = str(url).strip()
            station.link_broken = False
            station.current_track = "再接続中"
            task = asyncio.create_task(self._playlist_loop(station), name=f"playlist-radio-{playlist_id}")
            self._playlist_tasks[station_id] = task
            reporter = getattr(self.bot, "yomiage_anomaly_reporter", None)
            if reporter is not None:
                reporter.watch_task(task, f"playlist_radio_{playlist_id}")

    async def update_playlist_radio_details(self, playlist_id, owner_id, **details):
        if not self.database.update_playlist_radio_details(playlist_id, owner_id, **details):
            raise PermissionError("局が見つからないか、作成者ではありません。")
        station = self.stations.get(self.playlist_station_id(playlist_id))
        if station is not None:
            for key in ("name", "description", "genre"):
                if key in details and details[key] is not None:
                    setattr(station, key, str(details[key]).strip())

    async def delete_playlist_radio_thread(self, playlist_id, owner_id):
        rows = self.database.list_playlist_radios(owner_id)
        station = next((row for row in rows if int(row["id"]) == int(playlist_id)), None)
        if station is None:
            raise PermissionError("局が見つからないか、作成者ではありません。")
        station_key = f"playlist:{int(playlist_id)}"
        deleted = 0
        for mapping in self.database.list_radio_forum_threads(station_key):
            guild = self.bot.get_guild(int(mapping["target_guild_id"]))
            thread = await self._resolve_forum_thread(guild, mapping["thread_id"]) if guild else None
            if thread is not None:
                try:
                    await thread.delete(reason="Radio station thread deleted by owner")
                except (discord.Forbidden, discord.HTTPException):
                    continue
            self.database.delete_radio_forum_thread_mapping(
                mapping["target_guild_id"], station_key
            )
            deleted += 1
        return deleted

    async def _mark_link_broken(self, station):
        if station.official or getattr(station, "playlist_id", None) is None:
            return False
        if not self.database.mark_playlist_radio_link_broken(station.playlist_id, station.playlist_url):
            return False
        station.link_broken = True
        station.current_track = "リンク切れ中（作成者のリンク更新待ち）"
        return True

    async def _notify_unavailable_track(self, station, query):
        if station.official or not getattr(station, "owner_id", 0):
            return
        now = time.monotonic()
        if now < self._last_unavailable_notification.get(station.guild_id, 0):
            return
        self._last_unavailable_notification[station.guild_id] = now + 86400
        content = (
            f"ラジオ局「{station.name}」の動画を再生できませんでした。"
            "動画の削除・非公開・視聴制限などが考えられます。この局はリンク切れ中として、新しい参加と再生を停止しました。\n"
            f"対象: {str(query)[:1000]}\n"
            "下のボタン、または作成元サーバーの `/menu` →「自分の局を管理」から、"
            "リンクの変更または局の削除ができます。"
        )
        view = None
        playlist_id = getattr(station, "playlist_id", None)
        if playlist_id is not None:
            from src.radio_views import PlaylistRadioActionsView
            row = next((row for row in self.database.list_playlist_radios(station.owner_id)
                        if row["id"] == playlist_id), None)
            if row is not None:
                view = PlaylistRadioActionsView(self, station.owner_id, row)
        if view is not None:
            view.timeout = 600
        else:
            content = content.replace("下のボタン、または", "")
        try:
            owner = self.bot.get_user(station.owner_id) or await self.bot.fetch_user(station.owner_id)
            await owner.send(content, view=view, allowed_mentions=discord.AllowedMentions.none())
            return
        except (discord.HTTPException, discord.Forbidden):
            pass
        guild = self.bot.get_guild(station.home_guild_id)
        if guild is None:
            return
        channel = guild.system_channel
        if channel is None:
            channel_id = self.database.get_guild_radio_notification_channel(guild.id)
            channel = guild.get_channel(channel_id) if channel_id else None
        if channel is not None:
            try:
                await channel.send(
                    f"<@{station.owner_id}>\n{content}",
                    view=view,
                    allowed_mentions=discord.AllowedMentions(
                        users=[discord.Object(id=station.owner_id)], roles=False, everyone=False,
                    ),
                )
            except discord.HTTPException:
                logger.warning("radio owner notification failed: station=%s", station.guild_id)

    async def _forum_webhook(self, forum):
        cached = self._forum_webhooks.get(forum.id)
        if cached is not None:
            return cached
        webhooks = await forum.webhooks()
        webhook = next((item for item in webhooks if item.name == "YOMIAGECHAN Radio"), None)
        if webhook is None:
            webhook = await forum.create_webhook(
                name="YOMIAGECHAN Radio", reason="Radio station forum"
            )
        self._forum_webhooks[forum.id] = webhook
        return webhook

    @staticmethod
    async def _resolve_forum_thread(guild, thread_id):
        if not thread_id:
            return None
        thread = guild.get_thread(int(thread_id))
        if thread is None:
            try:
                thread = await guild.fetch_channel(int(thread_id))
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                return None
        if not isinstance(thread, discord.Thread):
            return None
        if thread.archived:
            try:
                await thread.edit(archived=False)
            except (discord.Forbidden, discord.HTTPException):
                return None
        return thread

    @staticmethod
    def station_key(station):
        if station.official:
            return "official"
        if station.playlist_id is not None:
            return f"playlist:{station.playlist_id}"
        return f"live:{station.home_guild_id or station.guild_id}"

    def station_catalogue(self):
        catalogue = {}
        official = self.stations.get(OFFICIAL_STATION_ID)
        if official is not None:
            catalogue["official"] = (official.name, official.description)
        for row in self.database.list_saved_radio_stations():
            catalogue[f"live:{row['guild_id']}"] = (
                row["name"], row.get("description", "")
            )
        for row in self.database.list_playlist_radios(enabled_only=True):
            catalogue[f"playlist:{row['id']}"] = (
                row["name"], row.get("description", "")
            )
        for station in self.stations.values():
            catalogue[self.station_key(station)] = (
                station.name, station.description
            )
        return {
            key: value for key, value in catalogue.items()
            if not self.database.is_radio_forum_station_suppressed(key)
        }

    async def ensure_forum_thread(self, target_guild_id, station_key, name, description):
        guild = self.bot.get_guild(int(target_guild_id))
        if guild is None:
            return None
        thread_id = self.database.get_radio_forum_thread(guild.id, station_key)
        existing = await self._resolve_forum_thread(guild, thread_id)
        if existing is not None:
            return existing
        forum_id = self.database.get_radio_forum_channel(guild.id)
        forum = guild.get_channel(forum_id) if forum_id else None
        if not isinstance(forum, discord.ForumChannel):
            return None
        try:
            webhook = await self._forum_webhook(forum)
            avatar = getattr(getattr(self.bot.user, "display_avatar", None), "url", None)
            message = await webhook.send(
                f"**{name}**\n{description or 'この局について話せるスレッドです。'}",
                username="YOMIAGECHAN",
                avatar_url=avatar,
                thread_name=name[:100],
                wait=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            thread = message.channel
            self.database.set_radio_forum_thread_mapping(
                guild.id, station_key, thread.id
            )
            return thread
        except (discord.Forbidden, discord.HTTPException):
            logger.warning(
                "radio forum creation failed: guild=%s station=%s",
                guild.id, station_key,
            )
            return None

    async def ensure_station_forum(self, station):
        if self.database.is_radio_forum_station_suppressed(
            self.station_key(station)
        ):
            return
        for guild_id in self.database.list_radio_forum_guilds():
            await self.ensure_forum_thread(
                guild_id, self.station_key(station),
                station.name, station.description,
            )

    async def ensure_guild_station_forums(self, guild_id):
        synced = 0
        for station_key, (name, description) in self.station_catalogue().items():
            thread = await self.ensure_forum_thread(
                guild_id, station_key, name, description
            )
            if thread is not None:
                synced += 1
        return synced

    async def ensure_official_forum(self, guild_id):
        station = self.stations.get(OFFICIAL_STATION_ID)
        if station is None:
            return None
        return await self.ensure_forum_thread(
            guild_id, "official", station.name, station.description
        )

    async def ensure_all_station_forums(self):
        for guild_id in self.database.list_radio_forum_guilds():
            await self.ensure_guild_station_forums(guild_id)

    def deletable_forum_stations(
        self, guild_id, user_id, *, allow_legacy_admin=False
    ):
        guild_id, user_id = int(guild_id), int(user_id)
        choices = {}
        live = self.stations.get(guild_id)
        if live is not None and live.owner_id == user_id:
            choices[self.station_key(live)] = live.name
        saved = self.database.get_radio_station(guild_id)
        saved_owner = int(saved.get("owner_id") or 0)
        if saved.get("name") and saved_owner == user_id:
            choices[f"live:{guild_id}"] = saved["name"]
        for row in self.database.list_playlist_radios(user_id):
            if int(row["guild_id"]) == guild_id:
                choices[f"playlist:{row['id']}"] = row["name"]
        return list(choices.items())

    async def delete_station_forum_threads(
        self, guild_id, user_id, station_key, *, allow_legacy_admin=False
    ):
        allowed = dict(self.deletable_forum_stations(
            guild_id, user_id, allow_legacy_admin=allow_legacy_admin
        ))
        if station_key not in allowed:
            raise PermissionError(
                "この局のチャットは、局を作った本人かBot管理者が削除できます。"
            )
        self.database.suppress_radio_forum_station(station_key)
        deleted = 0
        for mapping in self.database.list_radio_forum_threads(station_key):
            target_guild = self.bot.get_guild(int(mapping["target_guild_id"]))
            thread = await self._resolve_forum_thread(
                target_guild, mapping["thread_id"]
            ) if target_guild else None
            if thread is not None:
                try:
                    await thread.delete(reason="Radio chat deleted by station owner")
                except (discord.Forbidden, discord.HTTPException):
                    logger.warning(
                        "radio forum deletion failed: guild=%s station=%s",
                        mapping["target_guild_id"], station_key,
                    )
                    continue
            self.database.delete_radio_forum_thread_mapping(
                mapping["target_guild_id"], station_key
            )
            deleted += 1
        if station_key.startswith("playlist:"):
            playlist_id = int(station_key.split(":", 1)[1])
            station_id = self.playlist_station_id(playlist_id)
            task = self._playlist_tasks.pop(station_id, None)
            if task is not None:
                task.cancel()
            station = self.stations.pop(station_id, None)
            if station is not None:
                for listener_id in tuple(station.listeners):
                    await self.leave(listener_id)
                station.hub.close()
            self.database.delete_playlist_radio(playlist_id)
        elif station_key.startswith("live:"):
            source_guild_id = int(station_key.split(":", 1)[1])
            if source_guild_id in self.stations:
                await self.stop(source_guild_id)
            self.database.delete_radio_station(source_guild_id)
        return deleted, allowed[station_key]

    async def relay_forum_message(self, message):
        mapping = (
            self.database.find_radio_forum_thread(message.channel.id)
            if isinstance(message.channel, discord.Thread) else None
        )
        if (
            message.guild is None
            or message.webhook_id is not None
            or message.author.bot
            or mapping is None
        ):
            return False
        station_key = mapping["station_key"]
        if not self._forum_message_rate.allow(
            (message.guild.id, message.author.id), station_key
        ):
            return True
        content = message.content
        if message.attachments:
            content = "\n".join(filter(None, (content, *(item.url for item in message.attachments))))
        if not content:
            return False
        for target in self.database.list_radio_forum_threads(station_key):
            if int(target["thread_id"]) == message.channel.id:
                continue
            guild = self.bot.get_guild(int(target["target_guild_id"]))
            thread = await self._resolve_forum_thread(
                guild, target["thread_id"]
            ) if guild else None
            target_forum = getattr(thread, "parent", None)
            if not isinstance(target_forum, discord.ForumChannel):
                continue
            try:
                target_webhook = await self._forum_webhook(target_forum)
                await target_webhook.send(
                    content[:2000],
                    username=(
                        f"{message.author.display_name}｜{message.guild.name}"
                    )[:80],
                    avatar_url=message.author.display_avatar.url,
                    thread=thread,
                    wait=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.Forbidden, discord.HTTPException):
                logger.warning(
                    "radio forum broadcast failed: guild=%s station=%s",
                    target["target_guild_id"], station_key,
                )
        return True

    async def delete_playlist_radio(self, playlist_id, owner_id):
        if not self.database.delete_playlist_radio(playlist_id, owner_id):
            return False
        station_id = self.playlist_station_id(playlist_id)
        task = self._playlist_tasks.pop(station_id, None)
        if task is not None:
            task.cancel()
        station = self.stations.pop(station_id, None)
        if station is not None:
            for listener_id in tuple(station.listeners):
                await self.leave(listener_id)
            station.hub.close()
        return True

    @staticmethod
    def _pump_track(source, hub, stop_event):
        try:
            while not stop_event.is_set() and hub.has_subscribers():
                frame = source.read()
                if not frame:
                    break
                hub.push(-1, frame)
        finally:
            source.cleanup()

    async def _playlist_loop(self, station):
        resolver = MusicPlayer(
            asyncio.get_running_loop(), self.ffmpeg_path, self.ytdlp_path
        )
        while not self._official_stop.is_set():
            try:
                if getattr(station, "link_broken", False):
                    await self._wait_official_stop()
                    return
                if not await asyncio.to_thread(
                    station.hub.wait_for_subscriber, self._official_stop
                ):
                    return
                playlist_url = (
                    self.official_playlist_url
                    if station.official else station.playlist_url
                )
                spotify_kind = await resolver.spotify_link_kind(playlist_url)
                if resolver.is_youtube_playlist_url(playlist_url):
                    queries = await resolver.resolve_youtube_playlist(playlist_url)
                elif spotify_kind == "playlist":
                    queries = await resolver.resolve_spotify_playlist(playlist_url)
                elif spotify_kind == "album":
                    queries = await resolver.resolve_spotify_album(playlist_url)
                elif (
                    resolver.is_apple_music_url(playlist_url)
                    and resolver.apple_resource(playlist_url)[1] in {"album", "playlist"}
                ):
                    queries = await resolver.resolve_apple_collection(playlist_url)
                else:
                    queries = [playlist_url]
                refresh_at = time.monotonic() + 600
                played_track = False
                for query in queries:
                    if self._official_stop.is_set():
                        return
                    if not station.hub.has_subscribers():
                        break
                    try:
                        track = await resolver.resolve(query)
                    except MusicSourceUnavailable:
                        blocked = await self._mark_link_broken(station)
                        await self._notify_unavailable_track(station, query)
                        if blocked:
                            break
                        logger.info(
                            "unavailable radio playlist entry skipped: station=%s",
                            station.guild_id,
                        )
                        continue
                    station.current_track = track.title
                    headers = "".join(
                        f"{key}: {value}\r\n"
                        for key, value in (track.http_headers or {}).items()
                    )
                    before = "-re -rw_timeout 20000000 -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
                    if headers:
                        before += f" -headers {shlex.quote(headers)}"
                    source = discord.FFmpegPCMAudio(
                        track.stream_url,
                        executable=self.ffmpeg_path,
                        before_options=before,
                        options="-vn",
                    )
                    track_stop = threading.Event()
                    pump_task = asyncio.create_task(asyncio.to_thread(
                        self._pump_track, source, station.hub, track_stop
                    ))
                    try:
                        await asyncio.shield(pump_task)
                    finally:
                        track_stop.set()
                        await asyncio.shield(pump_task)
                    played_track = True
                    if time.monotonic() >= refresh_at:
                        break
                if getattr(station, "link_broken", False):
                    continue
                if not played_track and station.hub.has_subscribers():
                    station.current_track = "再生できる曲を待機中"
                    try:
                        await asyncio.wait_for(self._wait_official_stop(), timeout=60)
                    except TimeoutError:
                        pass
            except asyncio.CancelledError:
                raise
            except MusicSourceUnavailable:
                if await self._mark_link_broken(station):
                    await self._notify_unavailable_track(station, playlist_url)
                    continue
                try:
                    await asyncio.wait_for(self._wait_official_stop(), timeout=60)
                except TimeoutError:
                    pass
            except Exception as error:
                logger.exception("playlist radio playback failed: station=%s", station.guild_id)
                reporter = getattr(self.bot, "yomiage_anomaly_reporter", None)
                if reporter is not None:
                    guild = self.bot.get_guild(station.guild_id)
                    await reporter.report(
                        "radio_playlist_playback_error",
                        "ラジオ局の音楽再生に失敗しました。",
                        error=error,
                        guild=guild,
                        channel=getattr(getattr(guild, "voice_client", None), "channel", None),
                        details=(
                            f"station={station.name}\n"
                            f"official={station.official}\n"
                            f"playlist={station.playlist_url or self.official_playlist_url}"
                        ),
                    )
                station.current_track = "再接続中"
                try:
                    await asyncio.wait_for(self._wait_official_stop(), timeout=15)
                except TimeoutError:
                    pass

    async def _wait_official_stop(self):
        # 停止通知は再生スレッドでも使う threading.Event。短い間隔で監視する。
        while not self._official_stop.is_set():  # noqa: ASYNC110
            await asyncio.sleep(0.25)

    async def start(self, interaction):
        if not self.available:
            raise RadioUnavailable("音声受信ライブラリがありません。requirements.txtを再インストールしてください。")
        guild = interaction.guild
        member_voice = getattr(interaction.user, "voice", None)
        if guild is None or member_voice is None or member_voice.channel is None:
            raise ValueError("ラジオを開始するVCに参加してください。")
        if not interaction.user.guild_permissions.administrator:
            raise PermissionError("ラジオの公開開始はサーバー管理者だけが実行できます。")
        if guild.id in self.stations:
            raise ValueError("このサーバーはすでにラジオ配信中です。")
        now = time.monotonic()
        last_start = self._last_station_start.get(guild.id, 0.0)
        if now - last_start < 60.0:
            raise ValueError("ラジオを停止した直後です。少し待ってから開始してください。")
        voice = guild.voice_client
        connected_here = voice is None
        if voice is None:
            voice = await self.connect_voice(
                member_voice.channel, cls=voice_recv.VoiceRecvClient,
                reason=f"radio_start user={interaction.user.id}",
            )
        if not isinstance(voice, voice_recv.VoiceRecvClient):
            raise ValueError("現在のVC接続は受信非対応です。一度Botを切断してから開始してください。")
        await self._set_server_mute(guild, False)
        bot_state = getattr(guild.me, "voice", None)
        if bot_state is not None and (bot_state.mute or bot_state.suppress):
            if connected_here:
                await self.disconnect_voice(guild, reason="radio_source_muted")
            raise ValueError(
                "Botがサーバーミュートまたは発言抑制されています。解除してからラジオを開始してください。"
            )
        settings = self.database.get_radio_station(guild.id)
        name = settings["name"] or f"{guild.name} Radio"
        quality_mode = self.resolve_quality(
            interaction.user.id, settings.get("quality_mode", "auto")
        )
        high_quality = quality_mode == "high"
        hub = _FrameHub(
            vc_volume=settings["vc_volume"],
            radio_effect=self.quality_effect(quality_mode),
        )
        sink = _RadioSink(hub)
        station = RadioStation(
            guild.id, member_voice.channel.id, interaction.channel_id,
            interaction.user.id, name, settings["description"], settings["genre"],
            time.time(), hub, sink, high_quality=high_quality,
            quality_mode=quality_mode,
            home_guild_id=guild.id,
            forum_thread_id=settings.get("forum_thread_id"),
        )
        try:
            voice.listen(sink, after=lambda error: self._receive_stopped(guild.id, error))
        except Exception:
            hub.close()
            raise
        self.stations[guild.id] = station
        self._last_station_start[guild.id] = time.monotonic()
        await self.ensure_station_forum(station)
        try:
            await member_voice.channel.edit(
                status="On Air", reason="YOMIAGECHAN radio started"
            )
        except (AttributeError, discord.Forbidden, discord.HTTPException, TypeError):
            logger.info("voice status update unavailable: guild=%s", guild.id)
        station.pcm_tap = lambda frame: hub.push(-1, frame)
        register_pcm_tap(guild.id, station.pcm_tap)
        notification_task = asyncio.create_task(
            self._notify_radio_started(station),
            name=f"radio-start-notification-{guild.id}",
        )
        reporter = getattr(self.bot, "yomiage_anomaly_reporter", None)
        if reporter is not None:
            reporter.watch_task(notification_task, "radio_start_notification")
        return station

    async def _notify_radio_started(self, station):
        now = time.monotonic()
        previous = self._last_start_notification.get(station.guild_id, 0.0)
        if now - previous < 600.0:
            logger.info(
                "radio start notification suppressed: guild=%s",
                station.guild_id,
            )
            return
        self._last_start_notification[station.guild_id] = now
        content = (
            f"{ui_emoji('📻')} **{station.name}** が放送を開始しました。\n`/radio` から聴けます。"
        )
        for guild in self.bot.guilds:
            if guild.id == station.guild_id:
                continue
            if not self.database.get_radio_start_notifications_enabled(guild.id):
                continue
            channel_id = self.database.get_guild_radio_notification_channel(
                guild.id
            )
            if not channel_id:
                continue
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                continue
            try:
                await channel.send(
                    content, allowed_mentions=discord.AllowedMentions.none()
                )
            except (discord.Forbidden, discord.HTTPException):
                logger.warning("radio start notification failed: guild=%s", guild.id)

    def _receive_stopped(self, guild_id, error):
        if error:
            logger.error("radio receive stopped: guild=%s error=%r", guild_id, error)
        if guild_id not in self.stations:
            return
        loop = getattr(self.bot, "loop", None)
        if loop is not None and not loop.is_closed():
            def schedule_stop():
                task = loop.create_task(
                    self.stop(guild_id, reason="receiver_stopped"),
                    name=f"radio-receiver-stop-{guild_id}",
                )
                reporter = getattr(self.bot, "yomiage_anomaly_reporter", None)
                if reporter is not None:
                    reporter.watch_task(task, "radio_receiver_stop")

            loop.call_soon_threadsafe(schedule_stop)

    async def stop(self, guild_id, *, reason="requested", notify=True):
        station = self.stations.pop(int(guild_id), None)
        if station is None:
            return False
        unregister_pcm_tap(station.guild_id, getattr(station, "pcm_tap", None))
        source_guild = self.bot.get_guild(station.guild_id)
        voice = source_guild.voice_client if source_guild else None
        source_channel = (
            source_guild.get_channel(station.voice_channel_id)
            if source_guild is not None else None
        )
        if source_channel is not None:
            try:
                await source_channel.edit(
                    status=None, reason="YOMIAGECHAN radio stopped"
                )
            except (AttributeError, discord.Forbidden, discord.HTTPException, TypeError):
                logger.info("voice status clear unavailable: guild=%s", station.guild_id)
        if voice is not None and hasattr(voice, "stop_listening") and voice.is_listening():
            voice.stop_listening()
        if source_guild is not None:
            await self._set_server_mute(source_guild, True)
        for listener_id in tuple(station.listeners):
            listener_guild = self.bot.get_guild(listener_id)
            if listener_guild is not None:
                if notify:
                    channel = listener_guild.get_channel(
                        station.listener_channels.get(listener_id, 0)
                    ) or listener_guild.system_channel
                    if channel is not None:
                        try:
                            await channel.send(
                                ui_emoji("📻 このラジオ局は放送を終了しました。"),
                                allowed_mentions=discord.AllowedMentions.none(),
                            )
                        except (discord.Forbidden, discord.HTTPException):
                            pass
                await self.leave(listener_id, disconnect=True)
        station.hub.close()
        logger.info("radio stopped: guild=%s reason=%s", guild_id, reason)
        return True

    async def listen(self, interaction, station_id, *, mix_reading=False):
        guild = interaction.guild
        member_voice = getattr(interaction.user, "voice", None)
        station = self.stations.get(int(station_id))
        if station is None:
            raise ValueError("このラジオ局は放送を終了しました。")
        if getattr(station, "link_broken", False):
            raise ValueError("このラジオ局はリンク切れ中です。作成者がリンクを更新するまで参加できません。")
        if guild is None or member_voice is None or member_voice.channel is None:
            raise ValueError("ラジオを聞くVCに参加してください。")
        if guild.id == station.guild_id:
            raise ValueError("放送元と同じサーバーではラジオを再受信できません。")
        if guild.id in self.listener_station:
            await self.leave(guild.id, disconnect=False)
        voice = guild.voice_client
        if voice is None:
            voice = await self.connect_voice(
                member_voice.channel, reason=f"radio_listen station={station_id} user={interaction.user.id}"
            )
        elif voice.channel.id != member_voice.channel.id:
            raise ValueError("Botはこのサーバーの別VCで使用中です。")
        bot_state = getattr(guild.me, "voice", None)
        if bot_state is not None and (bot_state.mute or bot_state.suppress):
            raise ValueError(
                "Botがサーバーミュートまたは発言抑制されています。解除してからラジオを聞いてください。"
            )
        if voice.is_playing() or voice.is_paused():
            raise ValueError("Botは読み上げ・音楽を再生中です。停止してからラジオを聞いてください。")
        listener_mode = self.database.get_radio_station(guild.id).get(
            "listener_quality_mode", "station"
        )
        listener_effect = (
            "station"
            if listener_mode == "station"
            else self.quality_effect(listener_mode)
        )
        if getattr(station, "link_broken", False):
            raise ValueError("このラジオ局はリンク切れ中です。作成者がリンクを更新するまで参加できません。")
        source = station.hub.subscribe_with_quality(guild.id, listener_effect)
        mixer = None
        try:
            if self.tts_manager is not None:
                settings = self.database.get_guild_mix_settings(guild.id)
                mixer = MusicSpeechMixer(
                    music_volume=settings["music_volume"],
                    speech_volume=settings["speech_volume"],
                    ducking_volume=settings["ducking_volume"],
                    guild_id=guild.id,
                    on_cleanup=lambda current: self.tts_manager.unregister_mixer(
                        guild.id, current
                    ),
                )
                mixer.set_background(source)
                if mix_reading:
                    self.tts_manager.register_mixer(guild.id, mixer)
                else:
                    self.tts_manager.block_mixer(guild.id, mixer)
                voice.play(
                    mixer,
                    after=lambda error: logger.error(
                        "radio listener failed: guild=%s error=%r", guild.id, error
                    ) if error else None,
                )
                self.listener_mixers[guild.id] = mixer
            else:
                voice.play(source, after=lambda error: logger.error("radio listener failed: guild=%s error=%r", guild.id, error) if error else None)
        except Exception:
            if mixer is not None:
                mixer.cleanup()
            else:
                source.cleanup()
            raise
        station.listeners.add(guild.id)
        station.listener_channels[guild.id] = interaction.channel_id
        self.listener_station[guild.id] = station.guild_id
        self.listener_mix_mode[guild.id] = bool(mix_reading)
        return station

    def detach_listener(self, guild_id):
        guild_id = int(guild_id)
        station_id = self.listener_station.pop(guild_id, None)
        station = self.stations.get(station_id)
        if station is not None:
            station.listeners.discard(guild_id)
            station.listener_channels.pop(guild_id, None)
            station.hub.unsubscribe(guild_id)
        mixer = self.listener_mixers.pop(guild_id, None)
        self.listener_mix_mode.pop(guild_id, None)
        if mixer is not None:
            mixer.cleanup()
        elif self.tts_manager is not None:
            self.tts_manager.unregister_mixer(guild_id)
        return station_id is not None

    async def leave(self, guild_id, *, disconnect=True):
        if not self.detach_listener(guild_id):
            return False
        guild = self.bot.get_guild(int(guild_id))
        if guild and guild.voice_client:
            if hasattr(guild.voice_client, "stop_playing"):
                guild.voice_client.stop_playing()
            else:
                guild.voice_client.stop()
            if disconnect:
                await self.disconnect_voice(guild, reason="radio_leave")
        return True

    async def _notify(self, guild, content):
        station_id = self.listener_station.get(guild.id)
        station = self.stations.get(station_id) if station_id else None
        channel = guild.get_channel(station.announcement_channel_id) if station else None
        channel = channel or guild.system_channel
        if channel is not None:
            try:
                await channel.send(content, allowed_mentions=discord.AllowedMentions.none())
            except (discord.Forbidden, discord.HTTPException):
                pass

    async def close(self):
        self._official_stop.set()
        if self._official_task is not None:
            self._official_task.cancel()
        for task in self._playlist_tasks.values():
            task.cancel()
        self._playlist_tasks.clear()
        for guild_id in tuple(self.stations):
            await self.stop(guild_id, reason="shutdown", notify=False)
