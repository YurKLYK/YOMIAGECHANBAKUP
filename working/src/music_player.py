from src.i18n import ui, ui_join
import asyncio
import ipaddress
import json
import logging
import re
import shlex
import socket
import subprocess
import time
import unicodedata
from collections import deque
from dataclasses import dataclass, field
from functools import lru_cache
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlparse

import discord
import aiohttp

from src.audio_mixer import MusicSpeechMixer
from src.audio_quality import radioize_pcm_frame
from src import niconico_audio
from src import bgmore_loop


logger = logging.getLogger(__name__)

# ffmpeg 5.1 (Debian 12) の http プロトコルには無い新しい再接続オプション。
# 対応していない ffmpeg に渡すと起動直後に "Unrecognized option" で終了するため、
# 対応可否を一度だけ調べてキャッシュし、対応時のみ付ける。
_EXTENDED_RECONNECT_OPTIONS = ("reconnect_max_retries", "reconnect_delay_total_max")


@lru_cache(maxsize=4)
def _ffmpeg_supports_extended_reconnect(ffmpeg_path):
    try:
        result = subprocess.run(
            [ffmpeg_path or "ffmpeg", "-hide_banner", "-h", "protocol=http"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    help_text = result.stdout + result.stderr
    return all(name in help_text for name in _EXTENDED_RECONNECT_OPTIONS)


def music_before_options(ffmpeg_path):
    options = (
        "-rw_timeout 20000000 -reconnect 1 -reconnect_streamed 1 "
        "-reconnect_on_network_error 1 -reconnect_delay_max 5"
    )
    if _ffmpeg_supports_extended_reconnect(ffmpeg_path):
        options += " -reconnect_max_retries 6 -reconnect_delay_total_max 30"
    return options


@dataclass
class MusicTrack:
    title: str
    stream_url: str
    webpage_url: str
    duration: int | None = None
    http_headers: dict[str, str] | None = None
    thumbnail_url: str | None = None
    uploader: str | None = None
    resolved_at: float = field(default_factory=time.monotonic)
    source_query: str | None = None
    resolve_task: asyncio.Task | None = field(default=None, repr=False, compare=False)


class _MusicSource(discord.AudioSource):
    """Measure decoded audio, not wall time (which includes network stalls)."""

    def __init__(self, source, temporary_directory=None, quality_getter=None):
        self.source = source
        self.quality_getter = quality_getter
        self.temporary_directory = temporary_directory
        self.frames = 0
        self.failed = False

    def read(self):
        try:
            data = self.source.read()
        except Exception:
            logger.exception("music source read failed")
            self.failed = True
            return b""
        if data:
            self.frames += 1
            mode = self.quality_getter() if self.quality_getter else "high"
            if mode != "high":
                data = radioize_pcm_frame(data, strong=mode == "retro")
        else:
            process = getattr(self.source, "_process", None)
            return_code = process.poll() if process is not None else None
            if isinstance(return_code, int) and return_code != 0:
                self.failed = True
        return data

    def is_opus(self):
        return False

    def cleanup(self):
        try:
            if hasattr(self, "source"):
                self.source.cleanup()
        finally:
            directory = getattr(self, "temporary_directory", None)
            if directory is not None:
                directory.cleanup()
                self.temporary_directory = None


class MusicOperationCancelled(RuntimeError):
    """Raised when an old music operation outlives its player session."""


class MusicSourceUnavailable(RuntimeError):
    """An external video cannot be played; the bot itself is still healthy."""


class _ApplePlaylistSchema(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_schema = False
        self.content = ""

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "script" and attributes.get("id") == "schema:music-playlist":
            self.in_schema = True

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_schema = False

    def handle_data(self, data):
        if self.in_schema:
            self.content += data


def _extraction_error(stderr, fallback):
    detail = stderr.decode("utf-8", errors="replace").strip()
    lowered = detail.lower()
    if "music premium members" in lowered:
        return MusicSourceUnavailable(
            ui('ui.903dcc2610d2')
        )
    if any(phrase in lowered for phrase in (
        "sign in to confirm", "login required", "authentication required",
        "--cookies", "private video", "this video is not available",
        "video unavailable", "video is unavailable",
        "this video has been removed", "this video has been deleted",
        "video has been removed by the uploader",
    )):
        return MusicSourceUnavailable(
            ui('ui.d65162758598')
        )
    error_lines = [line for line in detail.splitlines() if "ERROR:" in line]
    return RuntimeError((error_lines[-1] if error_lines else detail)[-300:] or fallback)


class MusicPlayer:
    _global_resolve_semaphore = None
    default_anomaly_reporter = None
    LOOP_MODES = ("off", "track", "queue", "seamless")
    STREAM_RECOVERY_LIMIT = 3
    ALLOWED_HOST_SUFFIXES = (
        "youtube.com",
        "youtu.be",
        "googlevideo.com",
        "nicovideo.jp",
    )
    VIDEO_HOST_SUFFIXES = ("youtube.com", "youtu.be", "nicovideo.jp")
    SPOTIFY_HOSTS = ("open.spotify.com", "spotify.link")
    APPLE_MUSIC_HOST = "music.apple.com"

    def __init__(
        self,
        loop,
        ffmpeg_path,
        ytdlp_path,
        *,
        guild_id=None,
        tts_manager=None,
        music_volume=0.7,
        speech_volume=1.0,
        ducking_volume=0.25,
        on_track_start=None,
        anomaly_reporter=None,
    ):
        self.loop = loop
        self.ffmpeg_path = ffmpeg_path
        self.ytdlp_path = ytdlp_path
        self.queue = deque()
        self.current = None
        self.voice_client = None
        self.guild_id = guild_id
        self.tts_manager = tts_manager
        self.music_volume = music_volume
        self.speech_volume = speech_volume
        self.ducking_volume = ducking_volume
        self.mixing_enabled = False
        self.mixer = None
        self._resolve_lock = asyncio.Lock()
        self._queue_lock = asyncio.Lock()
        self._restore_lock = asyncio.Lock()
        self._background_tasks = set()
        self._generation = 0
        self.on_track_start = on_track_start
        self.anomaly_reporter = anomaly_reporter or self.default_anomaly_reporter
        self._current_started_at = None
        self._current_pause_started_at = None
        self._current_paused_seconds = 0.0
        self._current_start_offset = 0
        self.loop_mode = "off"
        self.quality_mode = "high"
        self.seamless_range = None
        self._seamless_analysis_task = None
        self._skip_requested = False
        self._prefetch_task = None

    def _report_playback_error(self, kind, summary, *, track=None, error=None, details=""):
        reporter = getattr(self, "anomaly_reporter", None)
        if reporter is None:
            return
        guild = reporter.client.get_guild(self.guild_id) if self.guild_id else None
        channel = getattr(getattr(guild, "voice_client", None), "channel", None)
        track_details = ""
        if track is not None:
            track_details = (
                ui('ui.cdc555803e86', v0=track.title, v1=track.webpage_url, v2=track.duration or 'unknown')
            )
        combined = ui_join("\n", (part for part in (track_details, details) if part))
        async def send():
            try:
                await reporter.report(
                    kind, summary, error=error, guild=guild,
                    channel=channel, details=combined,
                )
            except Exception:
                logger.exception("music anomaly notification failed")

        # Discord の音声完了 callback はプレイヤー用スレッドから呼ばれる。
        def schedule():
            self.loop.create_task(send(), name=ui('ui.574be52d80c5', v0=kind))

        if not self.loop.is_closed():
            self.loop.call_soon_threadsafe(schedule)

    @staticmethod
    def is_supported_video_url(value):
        try:
            parsed = urlparse(value)
            host = (parsed.hostname or "").lower().rstrip(".")
        except ValueError:
            return False
        return parsed.scheme.lower() in {"http", "https"} and any(
            host == suffix or host.endswith("." + suffix)
            for suffix in MusicPlayer.VIDEO_HOST_SUFFIXES
        )

    @staticmethod
    async def _public_http_url(value, *, stream=False):
        parsed = urlparse(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            raise ValueError(ui('ui.2d6c456a25f9'))
        if parsed.port not in (None, 80, 443):
            raise ValueError(ui('ui.2d9ab1235aac'))
        host = parsed.hostname.rstrip(".")
        allowed_hosts = MusicPlayer.ALLOWED_HOST_SUFFIXES if stream else MusicPlayer.VIDEO_HOST_SUFFIXES
        if not any(host == suffix or host.endswith("." + suffix) for suffix in allowed_hosts):
            if stream:
                raise ValueError(ui('ui.44f636fac556'))
            raise ValueError(ui('ui.d2e81233fc47'))
        try:
            addresses = await asyncio.to_thread(
                socket.getaddrinfo,
                host,
                parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
                type=socket.SOCK_STREAM,
            )
        except socket.gaierror as error:
            raise ValueError(ui('ui.0b585bff2a67')) from error
        for address in {item[4][0] for item in addresses}:
            if not ipaddress.ip_address(address).is_global:
                raise ValueError(ui('ui.9859aa76a74e'))
        return value

    @staticmethod
    def is_spotify_url(value):
        parsed = urlparse(str(value).strip())
        return (
            parsed.scheme.lower() in {"http", "https"}
            and (parsed.hostname or "").lower().rstrip(".")
            in MusicPlayer.SPOTIFY_HOSTS
        )

    @staticmethod
    def spotify_resource_kind(value):
        parsed = urlparse(str(value).strip())
        host = (parsed.hostname or "").lower().rstrip(".")
        if host == "open.spotify.com":
            parts = [part for part in parsed.path.split("/") if part]
            if len(parts) >= 2 and parts[0] in {"track", "playlist", "album"}:
                return parts[0]
        return None

    @classmethod
    async def spotify_link_kind(cls, value):
        kind = cls.spotify_resource_kind(value)
        if not cls.is_spotify_url(value) or kind is not None:
            return kind
        payload = await cls._spotify_oembed(value)
        path = urlparse(str(payload.get("iframe_url") or "")).path
        for candidate in ("track", "playlist", "album"):
            if path.startswith(ui('ui.bfba70173452', v0=candidate)):
                return candidate
        return None

    @staticmethod
    def is_apple_music_url(value):
        parsed = urlparse(str(value).strip())
        return (
            parsed.scheme.lower() in {"http", "https"}
            and (parsed.hostname or "").lower().rstrip(".")
            == MusicPlayer.APPLE_MUSIC_HOST
        )

    @staticmethod
    def apple_resource(value):
        if not MusicPlayer.is_apple_music_url(value):
            return None
        parsed = urlparse(str(value).strip())
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) < 3 or not re.fullmatch(r"[a-zA-Z]{2}", parts[0]):
            raise ValueError(ui('ui.f20d6d5dccc0'))
        country, kind, resource_id = parts[0].lower(), parts[1], parts[-1]
        if kind == "album" and parse_qs(parsed.query).get("i"):
            resource_id = parse_qs(parsed.query)["i"][0]
            kind = "song"
        if kind not in {"song", "album", "playlist"}:
            raise ValueError(ui('ui.f20d6d5dccc0'))
        if not re.fullmatch(r"\d+" if kind != "playlist" else r"pl\.[A-Za-z0-9._-]+", resource_id):
            raise ValueError(ui('ui.8fc26befd8a2'))
        return country, kind, resource_id

    @staticmethod
    async def _apple_lookup(resource_id, country, *, entity=None, limit=None):
        params = {"id": resource_id, "country": country}
        if entity:
            params["entity"] = entity
        if limit:
            params["limit"] = str(limit)
        timeout = aiohttp.ClientTimeout(total=10)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get("https://itunes.apple.com/lookup", params=params) as response:
                    if response.status != 200:
                        raise RuntimeError(ui('ui.b577a344a18c'))
                    payload = await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise RuntimeError(ui('ui.fa707ce01d5d')) from error
        return payload.get("results") or []

    @staticmethod
    def _apple_song_query(song):
        title = re.sub(r"\s+", " ", str(song.get("trackName") or "")).strip()
        artist = re.sub(r"\s+", " ", str(song.get("artistName") or "")).strip()
        return ui_join(" ", (part for part in (title, artist, "official audio") if part))[:500] if title else None

    @classmethod
    async def _apple_track_search(cls, value):
        country, kind, resource_id = cls.apple_resource(value)
        if kind != "song":
            raise ValueError(ui('ui.d28b038106e5'))
        songs = await cls._apple_lookup(resource_id, country)
        song = next(
            (item for item in songs if str(item.get("trackId")) == resource_id
             and item.get("kind") == "song"),
            None,
        )
        query = cls._apple_song_query(song or {})
        if not query:
            raise MusicSourceUnavailable(ui('ui.ff644fee4f37'))
        return query

    @classmethod
    async def resolve_apple_collection(cls, value, limit=100):
        limit = max(1, min(100, int(limit)))
        country, kind, resource_id = cls.apple_resource(value)
        if kind == "album":
            songs = await cls._apple_lookup(resource_id, country, entity="song", limit=limit + 1)
            queries = [cls._apple_song_query(song) for song in songs
                       if song.get("kind") == "song" and str(song.get("collectionId")) == resource_id]
            queries = [query for query in queries if query]
        elif kind == "playlist":
            timeout = aiohttp.ClientTimeout(total=15)
            try:
                headers = {
                    "Accept": "text/html",
                    "User-Agent": "Mozilla/5.0 (compatible; YomiageBot/1.0)",
                }
                async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                    async with session.get(value, allow_redirects=False) as response:
                        if response.status != 200:
                            raise RuntimeError(ui('ui.2c514cdcba31'))
                        body = await response.content.read(2_000_001)
            except (aiohttp.ClientError, asyncio.TimeoutError) as error:
                raise RuntimeError(ui('ui.fa707ce01d5d')) from error
            if len(body) > 2_000_000:
                raise RuntimeError(ui('ui.189108c551ec'))
            schema = _ApplePlaylistSchema()
            schema.feed(body.decode("utf-8", errors="replace"))
            try:
                playlist = json.loads(schema.content)
            except ValueError as error:
                raise RuntimeError(ui('ui.b1b6e9a6a30b')) from error
            if playlist.get("@type") != "MusicPlaylist":
                raise RuntimeError(ui('ui.b1b6e9a6a30b'))
            entries = playlist.get("track") or []
            if not isinstance(entries, list):
                raise RuntimeError(ui('ui.b1b6e9a6a30b'))
            entries = entries[:limit]
            ids = []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                url = entry.get("url") or ""
                try:
                    song_resource = cls.apple_resource(url)
                except ValueError:
                    continue
                if song_resource and song_resource[1] == "song":
                    ids.append(song_resource[2])
            try:
                songs = await cls._apple_lookup(ui_join(",", ids), country) if ids else []
            except RuntimeError:
                logger.info("Apple Music playlist song metadata unavailable; using titles")
                songs = []
            by_id = {str(song.get("trackId")): song for song in songs if song.get("kind") == "song"}
            queries = []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                try:
                    song_resource = cls.apple_resource(entry.get("url") or "")
                except ValueError:
                    continue
                if not song_resource or song_resource[1] != "song":
                    continue
                song = by_id.get(song_resource[2])
                query = cls._apple_song_query(song or {})
                if not query:
                    title = re.sub(r"\s+", " ", str(entry.get("name") or "")).strip()
                    query = ui('ui.8d17622287fc', v0=title)[:500] if title else None
                if query:
                    queries.append(query)
        else:
            raise ValueError(ui('ui.59bd956c940b'))
        if not queries:
            raise MusicSourceUnavailable(ui('ui.0a78dd543960'))
        return queries[:limit]

    @staticmethod
    def _spotify_oembed_unavailable_error(status):
        if status == 404:
            return MusicSourceUnavailable("Spotifyの曲が公開中か確認してください。")
        if status == 429:
            return MusicSourceUnavailable("Spotifyへのアクセスが制限されています。しばらくしてから再試行してください。")
        return MusicSourceUnavailable("Spotifyが一時的に利用できません。しばらくしてから再試行してください。")

    @staticmethod
    async def _spotify_oembed(value):
        timeout = aiohttp.ClientTimeout(total=10)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    "https://open.spotify.com/oembed", params={"url": value}
                ) as response:
                    if response.status != 200:
                        raise MusicPlayer._spotify_oembed_unavailable_error(response.status)
                    payload = await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise RuntimeError(ui('ui.0edde2714d03')) from error
        return payload

    @staticmethod
    async def _spotify_track_search(value):
        kind = MusicPlayer.spotify_resource_kind(value)
        if kind not in {None, "track"}:
            raise ValueError(ui('ui.600d7dcb6f59'))
        payload = await MusicPlayer._spotify_oembed(value)
        iframe_url = str(payload.get("iframe_url") or "")
        html = str(payload.get("html") or "")
        if "/embed/track/" not in iframe_url and "/embed/track/" not in html:
            raise ValueError(ui('ui.9f2d3a704e44'))
        title = re.sub(r"\s+", " ", str(payload.get("title") or "")).strip()
        if not title:
            raise RuntimeError(ui('ui.58749f5a84b2'))
        return ui('ui.8d17622287fc', v0=title[:200])

    @staticmethod
    def _spotify_embed_track_queries(html, limit=100):
        marker = '"trackList":'
        position = html.find(marker)
        if position < 0:
            raise RuntimeError(ui('ui.1cce1c827e26'))
        try:
            tracks, _ = json.JSONDecoder().raw_decode(
                html[position + len(marker):]
            )
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise RuntimeError(
                ui('ui.1cce1c827e26')
            ) from error
        if not isinstance(tracks, list):
            raise RuntimeError(ui('ui.bc84c452f838'))
        queries = []
        seen = set()
        for track in tracks:
            if not isinstance(track, dict) or track.get("entityType") != "track":
                continue
            title = re.sub(r"\s+", " ", str(track.get("title") or "")).strip()
            artist = re.sub(r"\s+", " ", str(track.get("subtitle") or "")).strip()
            if not title:
                continue
            query = ui('ui.50bc14f28ae3', v0=title, v1=artist).strip()[:500]
            key = query.casefold()
            if key in seen:
                continue
            seen.add(key)
            queries.append(query)
            if len(queries) >= max(1, min(100, int(limit))):
                break
        if not queries:
            raise RuntimeError(ui('ui.bfdeb4febc72'))
        return queries

    async def resolve_spotify_playlist(self, value, limit=100, *, kind="playlist"):
        label = ui('ui.d720ac115b29') if kind == "album" else ui('ui.9b07dbe9ff5d')
        if self.spotify_resource_kind(value) not in {None, kind}:
            raise ValueError(ui('ui.c2605b942770', v0=label))
        payload = await self._spotify_oembed(value)
        iframe_url = str(payload.get("iframe_url") or "").strip()
        parsed = urlparse(iframe_url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "open.spotify.com"
            or not parsed.path.startswith(ui('ui.bfba70173452', v0=kind))
        ):
            raise ValueError(ui('ui.c2605b942770', v0=label))
        timeout = aiohttp.ClientTimeout(total=15)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                last_error = None
                for attempt in range(3):
                    async with session.get(
                        iframe_url, headers={"Accept": "text/html"}
                    ) as response:
                        if response.status != 200:
                            last_error = RuntimeError(ui('ui.8d662b8d834d', v0=label))
                        else:
                            body = await response.content.read(2_000_001)
                            if len(body) > 2_000_000:
                                raise RuntimeError(
                                    ui('ui.556390ea2f01', v0=label)
                                )
                            try:
                                return self._spotify_embed_track_queries(
                                    body.decode("utf-8", errors="replace"), limit
                                )
                            except RuntimeError as error:
                                last_error = error
                    if attempt < 2:
                        await asyncio.sleep(0.25 * (attempt + 1))
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise RuntimeError(ui('ui.0edde2714d03')) from error
        raise last_error or RuntimeError(
            ui('ui.8d662b8d834d', v0=label)
        )

    async def resolve_spotify_album(self, value, limit=100):
        return await self.resolve_spotify_playlist(value, limit, kind="album")

    @staticmethod
    def is_youtube_playlist_url(value):
        parsed = urlparse(str(value).strip())
        host = (parsed.hostname or "").lower().rstrip(".")
        if not (host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")):
            return False
        return bool(parse_qs(parsed.query).get("list")) or parsed.path.rstrip("/").endswith("/playlist")

    @staticmethod
    def is_youtube_mix_url(value):
        parsed = urlparse(str(value).strip())
        host = (parsed.hostname or "").lower().rstrip(".")
        if not (
            host == "youtu.be"
            or host == "youtube.com"
            or host.endswith(".youtube.com")
        ):
            return False
        playlist_ids = parse_qs(parsed.query).get("list") or []
        return any(str(playlist_id).upper().startswith("RD") for playlist_id in playlist_ids)

    @staticmethod
    def _youtube_playlist_queries(payload, limit=100):
        queries = []
        seen = set()
        for entry in payload.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            video_id = str(entry.get("id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{6,32}", video_id) or video_id in seen:
                continue
            seen.add(video_id)
            queries.append(ui('ui.a91f6bcb407a', v0=video_id))
            if len(queries) >= limit:
                break
        return queries

    async def resolve_youtube_playlist(self, query, limit=100):
        query = query.strip()
        if not self.is_youtube_playlist_url(query):
            raise ValueError(
                ui('ui.42fa2007c25a')
            )
        await self._public_http_url(query)
        if MusicPlayer._global_resolve_semaphore is None:
            MusicPlayer._global_resolve_semaphore = asyncio.Semaphore(4)
        async with MusicPlayer._global_resolve_semaphore:
            async with self._resolve_lock:
                for attempt in range(2):
                    process = await asyncio.create_subprocess_exec(
                        self.ytdlp_path,
                        "--dump-single-json",
                        "--flat-playlist",
                        "--yes-playlist",
                        "--playlist-end",
                        str(max(1, min(100, int(limit)))),
                        "--no-warnings",
                        "--encoding",
                        "utf-8",
                        query,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    try:
                        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
                    except TimeoutError:
                        process.kill()
                        await process.wait()
                        raise RuntimeError(
                            ui('ui.1cf34714b998')
                        ) from None
                    except asyncio.CancelledError:
                        if process.returncode is None:
                            process.kill()
                        await process.wait()
                        raise
                    if process.returncode == 0:
                        break
                    if b"the playlist does not exist" not in stderr.lower():
                        raise _extraction_error(
                            stderr, ui('ui.2727bf78b755')
                        )
                    if attempt == 1:
                        raise MusicSourceUnavailable(
                            "プレイリストが見つかりません。公開範囲とURLを確認してください。"
                        )
                    await asyncio.sleep(1)
                payload = json.loads(stdout.decode("utf-8"))
                queries = self._youtube_playlist_queries(payload, limit)
                if not queries:
                    raise MusicSourceUnavailable(
                        ui('ui.a7d17de41139')
                    )
                return queries

    async def resolve(self, query):
        query = query.strip()
        if not query or len(query) > 500:
            raise ValueError(ui('ui.cbb84f099414'))
        if "://" in query and urlparse(query).scheme.lower() not in {"http", "https"}:
            raise ValueError(ui('ui.f183b02bdd5a'))
        if self.is_spotify_url(query):
            query = await self._spotify_track_search(query)
        elif self.is_apple_music_url(query):
            query = await self._apple_track_search(query)
        elif "://" in query:
            await self._public_http_url(query)
        if MusicPlayer._global_resolve_semaphore is None:
            MusicPlayer._global_resolve_semaphore = asyncio.Semaphore(4)
        async with MusicPlayer._global_resolve_semaphore:
            async with self._resolve_lock:
                source_url = query
                if "://" not in query:
                    videos, _ = await self._search_youtube_videos(query, limit=1)
                    if not videos:
                        raise MusicSourceUnavailable(ui('ui.c55dcf0e853e'))
                    source_url = ui('ui.a91f6bcb407a', v0=videos[0]['id'])
                payload = await self._extract_music_json(
                    source_url, timeout_message=ui('ui.eb8556dab330')
                )
                stream_url = payload.get("url")
                if not stream_url:
                    raise RuntimeError(ui('ui.93785337d098'))
                await self._public_http_url(str(stream_url), stream=True)
                thumbnail_url = str(payload.get("thumbnail") or "").strip()
                if not thumbnail_url.startswith(("http://", "https://")):
                    thumbnail_url = ""
                return MusicTrack(
                    title=str(payload.get("title") or query)[:200],
                    stream_url=stream_url,
                    webpage_url=str(payload.get("webpage_url") or source_url),
                    duration=payload.get("duration"),
                    http_headers={
                        str(key): str(value)
                        for key, value in (payload.get("http_headers") or {}).items()
                        if value is not None
                    },
                    thumbnail_url=thumbnail_url[:2048] or None,
                    uploader=str(
                        payload.get("uploader")
                        or payload.get("channel")
                        or payload.get("creator")
                        or ""
                    )[:100]
                    or None,
                )

    async def _search_youtube_videos(self, query, *, limit):
        search = await self._extract_music_json(
            ui('ui.4a0f437416c5', v0=min(50, max(10, limit * 2))) + query,
            flat=True,
            timeout_message=ui('ui.f48ff96f6b03'),
        )
        videos = []
        seen = set()
        for entry in search.get("entries") or []:
            if not isinstance(entry, dict) or entry.get("ie_key") != "Youtube":
                continue
            video_id = str(entry.get("id") or "")
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) or video_id in seen:
                continue
            seen.add(video_id)
            videos.append(entry)
            if len(videos) >= limit:
                break
        artist_search = False
        for entry in search.get("entries") or []:
            if not isinstance(entry, dict) or entry.get("ie_key") != "YoutubeTab":
                continue
            channel_id = str(entry.get("id") or "")
            if not re.fullmatch(r"UC[A-Za-z0-9_-]{22}", channel_id):
                continue
            title = unicodedata.normalize("NFKC", str(entry.get("title") or "")).casefold().strip()
            name = unicodedata.normalize("NFKC", query).casefold().strip()
            if title == name or any(title.startswith(name + separator) for separator in (" /", "/", " -", "-", " |", "|")):
                artist_search = True
                break
        return videos, artist_search

    async def add_search_results(self, query, *, limit=1):
        """Reserve search results, expanding artist names to five by default."""
        query = query.strip()
        if not query or len(query) > 500 or "://" in query:
            raise ValueError(ui('ui.fca5ecf8bf54'))
        if not isinstance(limit, int) or not 1 <= limit <= 20:
            raise ValueError(ui('ui.f54b873218d4'))
        generation = self._generation
        if MusicPlayer._global_resolve_semaphore is None:
            MusicPlayer._global_resolve_semaphore = asyncio.Semaphore(4)
        async with MusicPlayer._global_resolve_semaphore:
            async with self._resolve_lock:
                videos, artist_search = await self._search_youtube_videos(
                    query, limit=max(limit, 5)
                )
        if not videos:
            raise MusicSourceUnavailable(ui('ui.c55dcf0e853e'))
        count = max(limit, 5) if artist_search else limit
        async with self._queue_lock:
            if generation != self._generation:
                raise MusicOperationCancelled(ui('ui.9642951f10cd'))
            available = 100 - len(self.queue)
            if available <= 0:
                raise RuntimeError(ui('ui.c7526a1fde22'))
            tracks = []
            for video in videos[:min(available, count)]:
                url = ui('ui.a91f6bcb407a', v0=video['id'])
                tracks.append(MusicTrack(
                    title=str(video.get("title") or ui('ui.0c55f5378e41'))[:200],
                    stream_url="",
                    webpage_url=url,
                    resolved_at=0,
                    source_query=url,
                ))
            self.queue.extend(tracks)
        self._play_next()
        self._schedule_prefetch()
        return tracks

    async def _extract_music_json(self, source, *, flat=False, timeout_message):
        process = await asyncio.create_subprocess_exec(
            self.ytdlp_path,
            "--dump-single-json",
            "--no-playlist",
            "--no-warnings",
            *(["--flat-playlist"] if flat else []),
            "--encoding",
            "utf-8",
            "--format",
            "bestaudio/best",
            "--",
            source,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise RuntimeError(timeout_message) from None
        except asyncio.CancelledError:
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise
        if process.returncode != 0:
            raise _extraction_error(stderr, ui('ui.840a9a2fc9d3'))
        payload = json.loads(stdout.decode("utf-8"))
        if not flat and payload.get("entries"):
            payload = payload["entries"][0]
        return payload

    async def add(self, query, *, expected_generation=None):
        generation = (
            self._generation
            if expected_generation is None
            else int(expected_generation)
        )
        if len(self.queue) >= 100:
            raise RuntimeError(ui('ui.c7526a1fde22'))
        try:
            track = await self.resolve(query)
        except (MusicOperationCancelled, asyncio.CancelledError):
            raise
        except MusicSourceUnavailable:
            raise
        except Exception as error:
            self._report_playback_error(
                "music_resolve_error",
                ui('ui.c81f54a4b5d4'),
                error=error,
                details=ui('ui.2a54b11d66de', v0=query),
            )
            raise
        async with self._queue_lock:
            if generation != self._generation:
                raise MusicOperationCancelled(
                    ui('ui.9642951f10cd')
                )
            if len(self.queue) >= 100:
                raise RuntimeError(ui('ui.c7526a1fde22'))
            self.queue.append(track)
        self._play_next()
        self._schedule_prefetch()
        return track

    async def add_query(self, query):
        """Add one track or expand a supported playlist URL into the queue."""
        query = query.strip()
        generation = self._generation
        spotify_kind = await self.spotify_link_kind(query)
        is_spotify_playlist = (
            self.is_spotify_url(query)
            and spotify_kind == "playlist"
        )
        is_spotify_album = self.is_spotify_url(query) and spotify_kind == "album"
        apple_resource = self.apple_resource(query)
        is_apple_collection = apple_resource is not None and apple_resource[1] in {"album", "playlist"}
        if not self.is_youtube_playlist_url(query) and not is_spotify_playlist and not is_spotify_album and not is_apple_collection:
            return [await self.add(query, expected_generation=generation)]
        available = 100 - len(self.queue)
        if available <= 0:
            raise RuntimeError(ui('ui.c7526a1fde22'))
        try:
            if is_spotify_playlist:
                sources = await self.resolve_spotify_playlist(query, available)
            elif is_spotify_album:
                sources = await self.resolve_spotify_album(query, available)
            elif is_apple_collection:
                sources = await self.resolve_apple_collection(query, available)
            else:
                sources = await self.resolve_youtube_playlist(query, available)
        except (MusicOperationCancelled, asyncio.CancelledError):
            raise
        except MusicSourceUnavailable:
            # Empty or unavailable playlists are input/source failures, not
            # incidents in the bot itself.
            raise
        except Exception as error:
            self._report_playback_error(
                "music_playlist_resolve_error",
                ui('ui.b2513f764999'),
                error=error,
                details=ui('ui.2a54b11d66de', v0=query),
            )
            raise
        if not sources:
            raise MusicSourceUnavailable(
                ui('ui.a7d17de41139')
            )
        async with self._queue_lock:
            if generation != self._generation:
                raise MusicOperationCancelled(ui('ui.9642951f10cd'))
            remaining = 100 - len(self.queue)
            if remaining <= 0:
                raise RuntimeError(ui('ui.c7526a1fde22'))
            tracks = []
            for index, source in enumerate(sources[:remaining], 1):
                title = (
                    ui('ui.7331ccd44ddd', v0=index)
                    if "://" in source
                    else source.removesuffix(" official audio")[:200]
                )
                track = MusicTrack(
                    title=title,
                    stream_url="",
                    webpage_url=source if "://" in source else query,
                    resolved_at=0,
                    source_query=source,
                )
                tracks.append(track)
            self.queue.extend(tracks)
        self._play_next()
        self._schedule_prefetch()
        return tracks

    def bind(self, voice_client, *, mixing_enabled=False, mix_settings=None):
        replacing_voice = self.voice_client is not voice_client
        if replacing_voice:
            self._generation += 1
            for task in tuple(self._background_tasks):
                task.cancel()
        self.mixing_enabled = bool(mixing_enabled)
        if mix_settings:
            self.music_volume = mix_settings["music_volume"]
            self.speech_volume = mix_settings["speech_volume"]
            self.ducking_volume = mix_settings["ducking_volume"]
        if self.voice_client is not voice_client or self.mixer is None or self.mixer.closed:
            if self.mixer is not None and not self.mixer.closed:
                self.mixer.cleanup()
            self.mixer = MusicSpeechMixer(
                music_volume=self.music_volume,
                speech_volume=self.speech_volume,
                ducking_volume=self.ducking_volume,
                on_cleanup=self._mixer_cleaned,
                on_foreground_error=(
                    lambda error: self.tts_manager.report_playback_error(
                        self.loop, self.guild_id, error
                    )
                    if self.tts_manager is not None
                    else None
                ),
                guild_id=self.guild_id,
            )
        self.voice_client = voice_client
        self.mixer.configure(
            music_volume=self.music_volume,
            speech_volume=self.speech_volume,
            ducking_volume=self.ducking_volume,
        )
        self._update_mixer_registration()
        if not voice_client.is_playing() and not voice_client.is_paused():
            bound_mixer = self.mixer
            voice_client.play(
                bound_mixer,
                after=lambda error, mixer=bound_mixer: self._mixer_stopped(
                    mixer, error
                ),
            )
        self._play_next()

    def _update_mixer_registration(self):
        if self.tts_manager is None or self.guild_id is None or self.mixer is None:
            return
        if self.mixing_enabled:
            self.tts_manager.register_mixer(self.guild_id, self.mixer)
        else:
            self.tts_manager.block_mixer(self.guild_id, self.mixer)

    def configure_mix(self, settings):
        self.music_volume = settings["music_volume"]
        self.speech_volume = settings["speech_volume"]
        self.ducking_volume = settings["ducking_volume"]
        if self.mixer is not None and not self.mixer.closed:
            self.mixer.configure(**settings)

    def set_mixing_enabled(self, enabled):
        self.mixing_enabled = bool(enabled)
        self._update_mixer_registration()

    def _mixer_cleaned(self, mixer):
        if self.tts_manager is not None and self.guild_id is not None:
            self.tts_manager.unregister_mixer(self.guild_id, mixer)

    def _mixer_stopped(self, mixer, error):
        if error:
            logger.error(
                "music mixer playback failed: guild=%s error=%r",
                self.guild_id,
                error,
            )
            self._report_playback_error(
                "music_mixer_error",
                ui('ui.5e8a0033ec45'),
                track=self.current,
                error=error,
            )
        if mixer is not None:
            mixer.cleanup()

    def _background_finished(self, track, position=None, failed=False):
        if self.current is not track:
            return
        self._cancel_prefetch()
        skipped = self._skip_requested
        self._skip_requested = False
        interrupted = position is not None and (
            failed or position <= self._current_start_offset
            or (track.duration and position < track.duration - 3)
        )
        if (
            not skipped
            and interrupted
            and getattr(self, "_stream_retries", 0) < self.STREAM_RECOVERY_LIMIT
        ):
            self._stream_retries = getattr(self, "_stream_retries", 0) + 1
            self._current_start_offset = max(0, int(position))
            logger.warning("music stream interrupted: guild=%s position=%s retry=%s",
                           self.guild_id, position, self._stream_retries)
            if self._stream_retries == 1:
                self._schedule_track(track, refresh=True)
            else:
                self.create_background_task(
                    self._retry_interrupted_track(
                        track, self._generation, self._stream_retries,
                    ),
                    name="music-retry-interrupted-track",
                )
            return
        if interrupted and not skipped:
            logger.error("music stream recovery exhausted: guild=%s; advancing queue", self.guild_id)
            self._report_playback_error(
                "music_stream_recovery_exhausted",
                ui('ui.121be721363f'),
                track=track,
                error=(RuntimeError("FFmpeg audio stream ended unexpectedly") if failed else None),
                details=ui('ui.6262f6c6b502', v0=position, v1=getattr(self, '_stream_retries', 0)),
            )
        if not skipped and not interrupted:
            if self.loop_mode == "track":
                self.queue.appendleft(track)
            elif self.loop_mode == "queue":
                self.queue.append(track)
        if self.loop_mode == "seamless":
            self.loop_mode = "off"
            self.seamless_range = None
        self.current = None
        self._reset_current_position()
        self._play_next()

    def _reset_current_position(self):
        self._pending_pause = False
        self._current_started_at = None
        self._current_pause_started_at = None
        self._current_paused_seconds = 0.0
        self._current_start_offset = 0

    async def _retry_interrupted_track(self, track, generation, retry):
        """Refresh a failed CDN stream without retrying a stale player session."""
        await asyncio.sleep(min(3.0, 0.5 * (2 ** (retry - 2))))
        if (
            self.current is track
            and self._generation == generation
            and self.voice_client is not None
            and self.voice_client.is_connected()
            and self.mixer is not None
            and not self.mixer.closed
            and not self.mixer.has_background
        ):
            self._schedule_track(track, refresh=True)

    def _current_position_seconds(self):
        if self.current is None or self._current_started_at is None:
            return 0
        paused_seconds = self._current_paused_seconds
        if self._current_pause_started_at is not None:
            paused_seconds += time.monotonic() - self._current_pause_started_at
        return max(
            0,
            int(self._current_start_offset + time.monotonic() - self._current_started_at - paused_seconds),
        )

    def _play_next(self):
        voice = self.voice_client
        mixer = self.mixer
        if voice is None or not voice.is_connected() or mixer is None or mixer.closed:
            return
        if mixer.has_background or self.current is not None:
            return
        if not self.queue:
            self.current = None
            return
        self.current = self.queue.popleft()
        self._stream_retries = 0
        self._schedule_track(self.current)

    def _schedule_track(self, track, *, refresh=False):
        self._cancel_prefetch()
        token = self._playback_token = object()
        generation = self._generation
        mixer = self.mixer
        self.create_background_task(
            self._prepare_track(track, mixer, token, generation, refresh),
            name="music-prepare-track",
        )

    def _cancel_prefetch(self):
        task = self._prefetch_task
        if task is not None and not task.done():
            task.cancel()
        self._prefetch_task = None

    def _schedule_prefetch(self):
        if (
            self.current is None
            or not self.queue
            or not self.current.duration
            or not self.current.stream_url
            or self._current_started_at is None
        ):
            return
        if self._prefetch_task is not None and not self._prefetch_task.done():
            return
        self._prefetch_task = self.create_background_task(
            self._prefetch_next(self.current, self._playback_token, self._generation),
            name="music-prefetch-next",
        )

    async def _resolve_track(self, track):
        task = track.resolve_task
        if task is None:
            task = self.create_background_task(
                self.resolve(track.source_query or track.webpage_url),
                name="music-resolve-pending",
                log_errors=False,
            )
            track.resolve_task = task
        try:
            return await asyncio.shield(task)
        finally:
            if task.done() and track.resolve_task is task:
                track.resolve_task = None

    @staticmethod
    def _copy_resolved_track(track, fresh):
        track.title = fresh.title
        track.stream_url = fresh.stream_url
        track.webpage_url = fresh.webpage_url
        track.duration = fresh.duration
        track.http_headers = fresh.http_headers
        track.thumbnail_url = fresh.thumbnail_url
        track.uploader = fresh.uploader
        track.resolved_at = time.monotonic()

    async def _prefetch_next(self, current, token, generation):
        def active():
            return (
                self.current is current
                and self._playback_token is token
                and self._generation == generation
                and self.voice_client is not None
                and self.voice_client.is_connected()
            )

        while active() and self.queue:
            candidate = self.queue[0]
            if candidate.stream_url and time.monotonic() - candidate.resolved_at <= 300:
                return
            if self._current_pause_started_at is not None or getattr(self, "_pending_pause", False):
                await asyncio.sleep(1)
                continue
            remaining = current.duration - self._current_position_seconds()
            if remaining > 20:
                await asyncio.sleep(min(1, remaining - 20))
                continue
            try:
                fresh = await self._resolve_track(candidate)
            except MusicSourceUnavailable:
                if active() and self.queue and self.queue[0] is candidate:
                    self.queue.popleft()
                    logger.info("unavailable playlist entry skipped: guild=%s", self.guild_id)
                continue
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("music prefetch failed: guild=%s", self.guild_id)
                return
            if active() and self.queue and self.queue[0] is candidate:
                self._copy_resolved_track(candidate, fresh)
            return

    async def _prepare_track(self, track, mixer, token, generation, refresh):
        def active():
            return (self.current is track and self._playback_token is token
                    and self._generation == generation and self.mixer is mixer
                    and mixer is not None and not mixer.closed)

        try:
            if niconico_audio.is_niconico_url(track.webpage_url):
                await self._public_http_url(track.webpage_url)
                path, directory = await niconico_audio.download_audio(
                    track.webpage_url, ytdlp_path=self.ytdlp_path, ffmpeg_path=self.ffmpeg_path,
                )
                try:
                    if active():
                        self._start_track(track, mixer, token, local_path=str(path), temporary_directory=directory)
                        directory = None  # 音声ソースに後始末の所有権を移す。
                finally:
                    if directory is not None:
                        directory.cleanup()
                return
            if not track.stream_url or refresh or time.monotonic() - track.resolved_at > 300:
                fresh = await self._resolve_track(track)
                if not active():
                    return
                self._copy_resolved_track(track, fresh)
            if active():
                self._start_track(track, mixer, token)
        except asyncio.CancelledError:
            raise
        except MusicSourceUnavailable:
            if active():
                logger.info("unavailable playlist entry skipped: guild=%s", self.guild_id)
                self.current = None
                self._reset_current_position()
                self.loop.call_soon(self._play_next)
        except Exception as error:
            logger.exception("music playback could not start: guild=%s", self.guild_id)
            self._report_playback_error(
                "music_playback_start_error",
                ui('ui.5b5e83d2326f'),
                track=track,
                error=error,
                details=ui('ui.bf2f09b7616a', v0=refresh, v1=self._current_start_offset),
            )
            if active():
                self.current = None
                self._reset_current_position()
                self.loop.call_soon(self._play_next)

    def _start_track(self, track, mixer, token, *, local_path=None, temporary_directory=None):
        headers = ""
        if self.current.http_headers:
            headers = ui_join("", (ui('ui.6bae744a7533', v0=key, v1=value) for key, value in self.current.http_headers.items()))
        before_options = music_before_options(self.ffmpeg_path)
        if headers:
            before_options += ui('ui.2d9513c1ef7e', v0=shlex.quote(headers))
        if local_path is not None:
            before_options = ""
        seamless = self.seamless_range if self.loop_mode == "seamless" else None
        if self._current_start_offset > 0 and seamless is None:
            before_options += ui('ui.f1e5d73d4c8a', v0=self._current_start_offset)
        options = "-vn"
        if seamless is not None:
            start, end = seamless
            offset = float(self._current_start_offset)
            if offset >= end:
                offset = start + (offset - start) % (end - start)
            offset = max(0.0, offset)
            loop_samples = int((end - start) * 48000)
            # The first branch finishes the current pass; the second branch repeats
            # the detected section inside one FFmpeg process without a reconnect gap.
            options += (
                ' -filter_complex '
                + shlex.quote(
                    f'aresample=48000,asplit=2[intro][body];'
                    f'[intro]atrim=start={offset:.3f}:end={end:.3f},asetpts=PTS-STARTPTS[i];'
                    f'[body]atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS,'
                    f'aloop=loop=-1:size={loop_samples}[b];'
                    f'[i][b]concat=n=2:v=0:a=1[out]'
                )
                + ' -map [out]'
            )
        source = discord.FFmpegPCMAudio(
            local_path or self.current.stream_url,
            executable=self.ffmpeg_path,
            before_options=before_options,
            options=options,
        )

        source = _MusicSource(source, temporary_directory, lambda: self.quality_mode)
        start_offset = self._current_start_offset

        def after():
            def finished():
                if getattr(self, "_playback_token", None) is token:
                    self._background_finished(
                        track, start_offset + source.frames * 0.02, source.failed
                    )
            self.loop.call_soon_threadsafe(finished)

        try:
            if not mixer.set_background(source, after=after):
                raise RuntimeError("Music mixer was closed before playback")
            self._current_started_at = time.monotonic()
            self._current_pause_started_at = None
            self._current_paused_seconds = 0.0
            if getattr(self, "_pending_pause", False):
                self._pending_pause = False
                self.pause()
            if not getattr(self, "_stream_retries", 0):
                self._notify_track_start(track)
            self._schedule_prefetch()
        except Exception:
            source.cleanup()
            raise

    def _notify_track_start(self, track):
        if self.on_track_start is None:
            return
        task = self.loop.create_task(self.on_track_start(track))

        def notification_finished(completed):
            try:
                completed.result()
            except Exception:
                logger.exception("music announcement failed: guild=%s", self.guild_id)

        task.add_done_callback(notification_finished)

    def create_background_task(self, coroutine, *, name=None, log_errors=True):
        """Track long music commands so close/stop can cancel stale work."""

        task = self.loop.create_task(coroutine, name=name)
        self._background_tasks.add(task)

        def finished(completed):
            self._background_tasks.discard(completed)
            try:
                completed.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                if log_errors:
                    logger.exception("music background task failed: guild=%s", self.guild_id)

        task.add_done_callback(finished)
        return task

    def pause(self):
        if self.current is not None and self.mixer and not self.mixer.has_background:
            self._pending_pause = True
            return True
        paused = bool(self.mixer and self.mixer.pause_background())
        if paused:
            self._current_pause_started_at = time.monotonic()
        return paused

    def resume(self):
        if getattr(self, "_pending_pause", False):
            self._pending_pause = False
            return True
        resumed = bool(self.mixer and self.mixer.resume_background())
        if resumed and self._current_pause_started_at is not None:
            self._current_paused_seconds += time.monotonic() - self._current_pause_started_at
            self._current_pause_started_at = None
        return resumed

    def set_loop_mode(self, mode):
        if mode not in self.LOOP_MODES:
            raise ValueError(ui('ui.1e23903393b8'))
        was_seamless = self.loop_mode == "seamless" and self.seamless_range is not None
        offset = self._current_position_seconds() if was_seamless else 0
        if was_seamless:
            start, end = self.seamless_range
            offset = int(start + (offset - start) % (end - start)) if offset >= end else offset
        self.loop_mode = mode
        if mode != "seamless":
            self.seamless_range = None
        if was_seamless and mode != "seamless" and self.current is not None and self.mixer is not None:
            paused = bool(self.mixer.try_background_paused(timeout=0.05))
            self.mixer.clear_background(notify=False)
            self._current_start_offset = offset
            self._pending_pause = paused
            self._schedule_track(self.current)
        return mode

    def cycle_quality_mode(self):
        """Change only the music PCM effect; speech and playback position stay intact."""
        modes = ("high", "radio", "retro")
        current = self.quality_mode if self.quality_mode in modes else "high"
        self.quality_mode = modes[(modes.index(current) + 1) % len(modes)]
        return self.quality_mode

    def cycle_loop_mode(self):
        if self.loop_mode == "seamless":
            return self.set_loop_mode("off")
        current_index = self.LOOP_MODES.index(self.loop_mode)
        return self.set_loop_mode(
            self.LOOP_MODES[(current_index + 1) % 3]
        )

    async def enable_seamless_loop(self):
        """Analyze the current YouTube stream, then switch its playback to a gapless segment."""
        if self._seamless_analysis_task is not None and not self._seamless_analysis_task.done():
            raise ValueError("この曲のループを解析中です。")
        self._seamless_analysis_task = asyncio.current_task()
        try:
            return await self._analyze_and_enable_seamless_loop()
        finally:
            self._seamless_analysis_task = None

    async def _analyze_and_enable_seamless_loop(self):
        track = self.current
        if track is None or not self.voice_client or not self.voice_client.is_connected():
            raise ValueError("再生中の曲がありません。")
        host = (urlparse(track.webpage_url).hostname or "").lower()
        if host not in {"youtube.com", "www.youtube.com", "music.youtube.com", "youtu.be"}:
            raise ValueError("BGMoreループはYouTubeの曲に対応しています。")
        token, generation = self._playback_token, self._generation
        if not track.stream_url:
            fresh = await self._resolve_track(track)
            if self.current is not track or self._generation != generation:
                return None
            self._copy_resolved_track(track, fresh)
        bounds = await bgmore_loop.analyze_stream(
            self.ffmpeg_path, track.stream_url, track.http_headers,
        )
        if self.current is not track or self._playback_token is not token or self._generation != generation:
            return None
        if bounds is None:
            return None
        start, end = bounds
        if end - start > 180:
            raise ValueError("検出区間が3分を超えたため、メモリ保護のため適用しませんでした。")
        position = self._current_position_seconds()
        self.seamless_range = (start, end)
        self.loop_mode = "seamless"
        self._current_start_offset = position
        if self.mixer:
            paused = bool(self.mixer.try_background_paused(timeout=0.05))
            self.mixer.clear_background(notify=False)
            self._pending_pause = paused
            self._schedule_track(track)
        return bounds

    def skip(self):
        if self.mixer is None:
            return False
        if self.current is not None and self.current.resolve_task is not None:
            self.current.resolve_task.cancel()
        self._skip_requested = True
        skipped = bool(self.mixer.clear_background(notify=True))
        if not skipped and self.current is not None:
            self._background_finished(self.current)
            return True
        if not skipped:
            self._skip_requested = False
        return skipped

    def stop(self, *, invalidate=True):
        self._cancel_prefetch()
        if invalidate:
            self._generation += 1
            for task in tuple(self._background_tasks):
                task.cancel()
        self.queue.clear()
        self.current = None
        self.loop_mode = "off"
        self.seamless_range = None
        self._skip_requested = False
        self._reset_current_position()
        if self.mixer:
            self.mixer.clear_background()

    def close(self):
        self.stop()
        if self.mixer is not None:
            self.mixer.cleanup()
        if self.voice_client and (self.voice_client.is_playing() or self.voice_client.is_paused()):
            self.voice_client.stop()
        self.mixer = None
        self.voice_client = None

    def snapshot(self):
        return [self.current] + list(self.queue) if self.current else list(self.queue)

    def restart_snapshot(self):
        """Return serializable music state; stream URLs are refreshed on restore."""
        if self.current is None and not self.queue:
            return None
        paused = False
        if self.mixer is not None:
            state = self.mixer.try_background_paused(timeout=0.05)
            paused = bool(state) if state is not None else False
        return {
            "current": {
                "source": (
                    self.current.webpage_url if self.current.stream_url
                    else (self.current.source_query or self.current.webpage_url)
                ),
                "position_seconds": (
                    int(self.seamless_range[0] + (self._current_position_seconds() - self.seamless_range[0])
                        % (self.seamless_range[1] - self.seamless_range[0]))
                    if self.loop_mode == "seamless" and self.seamless_range is not None
                    and self._current_position_seconds() >= self.seamless_range[1]
                    else self._current_position_seconds()
                ),
                "paused": paused,
            } if self.current is not None else None,
            "queue": [
                track.webpage_url if track.stream_url else (track.source_query or track.webpage_url)
                for track in self.queue
            ],
            "loop_mode": self.loop_mode,
            "quality_mode": self.quality_mode,
            "seamless_range": self.seamless_range,
        }

    async def restore_restart_snapshot(self, snapshot):
        """Resolve saved pages again, then continue from the saved track position."""
        if not isinstance(snapshot, dict):
            return False
        current = snapshot.get("current")
        if current is not None and not isinstance(current, dict):
            return False
        source = str(current.get("source") or "").strip() if current is not None else ""
        queued_sources = [str(item).strip() for item in snapshot.get("queue", [])[:100]]
        queued_sources = [item for item in queued_sources if item]
        if not source and queued_sources:
            source = queued_sources.pop(0)
        if not source:
            return False
        try:
            offset = max(0, min(int(current.get("position_seconds", 0)), 86_400)) if current else 0
        except (TypeError, ValueError):
            offset = 0
        loop_mode = str(snapshot.get("loop_mode") or "off")
        if loop_mode not in self.LOOP_MODES:
            loop_mode = "off"
        seamless_range = snapshot.get("seamless_range")
        if (loop_mode == "seamless" and
                (not isinstance(seamless_range, (tuple, list)) or len(seamless_range) != 2 or
                 not all(isinstance(value, (int, float)) for value in seamless_range) or
                 not 0 <= seamless_range[0] < seamless_range[1] <= bgmore_loop.MAX_SCAN_SECONDS or
                 seamless_range[1] - seamless_range[0] > bgmore_loop.MAX_SCAN_SECONDS)):
            loop_mode = "off"
        sources = [source, *queued_sources[:99]]
        async with self._restore_lock:
            if self.current is not None or self.queue:
                return False
            generation = self._generation
            try:
                first = await self.resolve(sources[0])
            except Exception:
                logger.exception("music restore skipped a track: guild=%s", self.guild_id)
                return False
            restored = [first]
            restored.extend(
                MusicTrack(
                    title=ui('ui.7331ccd44ddd', v0=index),
                    stream_url="",
                    webpage_url=item,
                    resolved_at=0,
                    source_query=item,
                )
                for index, item in enumerate(sources[1:], 2)
            )
            async with self._queue_lock:
                if (
                    generation != self._generation
                    or self.current is not None
                    or self.queue
                ):
                    return False
                self.queue.extend(restored)
                self._current_start_offset = offset
                self.loop_mode = loop_mode
                quality = snapshot.get("quality_mode")
                self.quality_mode = quality if quality in {"high", "radio", "retro"} else "high"
                self.seamless_range = tuple(seamless_range) if loop_mode == "seamless" else None
            self._play_next()
            if current and current.get("paused"):
                self.pause()
            return True
