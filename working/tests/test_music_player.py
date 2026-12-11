import unittest
import asyncio
import json
import time
from unittest.mock import AsyncMock, Mock, patch

from src.audio_mixer import MusicSpeechMixer
from src.music_player import MusicPlayer, MusicSourceUnavailable, MusicTrack, _ApplePlaylistSchema, _MusicSource, _extraction_error, _ffmpeg_supports_extended_reconnect, music_before_options


class MusicPlayerTest(unittest.IsolatedAsyncioTestCase):
    async def test_video_urls_only_allow_youtube_and_niconico(self):
        for url in (
            "https://www.youtube.com/watch?v=abcdefghijk",
            "https://youtu.be/abcdefghijk",
            "https://www.nicovideo.jp/watch/sm12345678",
        ):
            self.assertTrue(MusicPlayer.is_supported_video_url(url))
        for url in (
            "https://soundcloud.com/artist/song",
            "https://www.dailymotion.com/video/example",
            "https://googlevideo.com/example",
        ):
            self.assertFalse(MusicPlayer.is_supported_video_url(url))
            with self.assertRaisesRegex(ValueError, "YouTube・ニコニコ動画のみ"):
                await MusicPlayer._public_http_url(url)
        with patch("src.music_player.socket.getaddrinfo", return_value=[
            (None, None, None, None, ("8.8.8.8", 443)),
        ]):
            self.assertEqual(
                await MusicPlayer._public_http_url(
                    "https://rr1.googlevideo.com/videoplayback", stream=True
                ),
                "https://rr1.googlevideo.com/videoplayback",
            )

    def playback_player(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        player.voice_client = Mock()
        player.mixer = MusicSpeechMixer()
        self.addCleanup(player.stop)
        return player

    async def settle_playback(self):
        for _ in range(4):
            await asyncio.sleep(0)

    async def test_eof_advances_to_next_song(self):
        player = self.playback_player()
        first = MusicTrack("first", "stream1", "page1")
        second = MusicTrack("second", "stream2", "page2")
        player.queue.extend([first, second])
        audio = Mock()
        audio.read.side_effect = [b"\0" * 3840, b""]
        with patch("src.music_player.discord.FFmpegPCMAudio", return_value=audio):
            player._play_next()
            await self.settle_playback()
            player.mixer.read()
            player.mixer.read()
            await self.settle_playback()
        self.assertIs(player.current, second)
        self.assertTrue(player.mixer.has_background)

    async def test_short_stream_refreshes_and_resumes_from_audio_not_wall_time(self):
        player = self.playback_player()
        track = MusicTrack("long", "expired", "page", duration=600)
        player.current = track
        player._current_started_at = -10000
        player.resolve = AsyncMock(return_value=MusicTrack("long", "fresh", "page"))
        with patch("src.music_player.discord.FFmpegPCMAudio") as ffmpeg:
            player._background_finished(track, position=42.5)
            await self.settle_playback()
        player.resolve.assert_awaited_once_with("page")
        self.assertEqual(ffmpeg.call_args.args[0], "fresh")
        self.assertIn("-ss 42", ffmpeg.call_args.kwargs["before_options"])
        self.assertIn("-rw_timeout 20000000", ffmpeg.call_args.kwargs["before_options"])
        self.assertIs(player.current, track)

    async def test_failed_start_does_not_strand_queue(self):
        player = self.playback_player()
        second = MusicTrack("second", "stream2", "page2")
        player.queue.extend([MusicTrack("first", "stream1", "page1"), second])
        with patch("src.music_player.discord.FFmpegPCMAudio",
                   side_effect=[OSError("spawn failed"), Mock()]):
            with self.assertLogs("src.music_player", level="ERROR"):
                player._play_next()
                await self.settle_playback()
        self.assertIs(player.current, second)
        self.assertTrue(player.mixer.has_background)

    async def test_failed_start_is_reported_to_admin(self):
        reporter = Mock()
        reporter.client.get_guild.return_value = None
        reporter.report = AsyncMock(return_value=True)
        player = MusicPlayer(
            asyncio.get_running_loop(), "ffmpeg", "yt-dlp",
            guild_id=123, anomaly_reporter=reporter,
        )
        player.voice_client = Mock()
        player.mixer = MusicSpeechMixer()
        self.addCleanup(player.stop)
        player.queue.append(MusicTrack("broken", "stream", "page"))
        with patch("src.music_player.discord.FFmpegPCMAudio",
                   side_effect=OSError("spawn failed")):
            with self.assertLogs("src.music_player", level="ERROR"):
                player._play_next()
                await self.settle_playback()
        reporter.report.assert_awaited_once()
        self.assertEqual(reporter.report.await_args.args[0], "music_playback_start_error")

    def test_default_reporter_is_used_for_players_created_after_hot_sync(self):
        reporter = Mock()
        previous = MusicPlayer.default_anomaly_reporter
        try:
            MusicPlayer.default_anomaly_reporter = reporter
            player = MusicPlayer(asyncio.new_event_loop(), "ffmpeg", "yt-dlp")
            self.assertIs(player.anomaly_reporter, reporter)
            player.loop.close()
        finally:
            MusicPlayer.default_anomaly_reporter = previous

    async def test_resolve_error_is_reported_and_reraised(self):
        reporter = Mock()
        reporter.client.get_guild.return_value = None
        reporter.report = AsyncMock(return_value=True)
        player = MusicPlayer(
            asyncio.get_running_loop(), "ffmpeg", "yt-dlp",
            guild_id=123, anomaly_reporter=reporter,
        )
        player.resolve = AsyncMock(side_effect=RuntimeError("video unavailable"))
        with self.assertRaisesRegex(RuntimeError, "video unavailable"):
            await player.add("https://example.test/watch")
        await self.settle_playback()
        reporter.report.assert_awaited_once()
        self.assertEqual(reporter.report.await_args.args[0], "music_resolve_error")

    async def test_unavailable_video_does_not_send_bot_anomaly(self):
        reporter = Mock()
        reporter.report = AsyncMock(return_value=True)
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp", anomaly_reporter=reporter)
        player.resolve = AsyncMock(side_effect=MusicSourceUnavailable("再生できません"))
        with self.assertRaises(MusicSourceUnavailable):
            await player.add("https://example.test/unavailable")
        reporter.report.assert_not_awaited()

    async def test_playlist_skips_unavailable_video(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        player.resolve_youtube_playlist = AsyncMock(return_value=["first", "second"])
        pending = await player.add_query("https://www.youtube.com/playlist?list=PLexample")
        first = player.queue.popleft()
        player.current = first
        player.mixer = MusicSpeechMixer()
        token = player._playback_token = object()
        player.resolve = AsyncMock(side_effect=MusicSourceUnavailable("unavailable"))
        player._play_next = Mock()

        await player._prepare_track(first, player.mixer, token, player._generation, False)
        await asyncio.sleep(0)

        self.assertIsNone(player.current)
        self.assertEqual(list(player.queue), [pending[1]])
        player._play_next.assert_called_once()

    def test_youtube_login_error_has_actionable_message(self):
        error = _extraction_error(b"ERROR: Sign in to confirm you are not a bot. Use --cookies", "fallback")
        self.assertIsInstance(error, MusicSourceUnavailable)
        self.assertIn("ログイン必須", str(error))

    def test_removed_video_is_unavailable_source(self):
        for message in (
            "ERROR: [youtube] example: This video has been removed for violating YouTube's policy",
            "ERROR: This video has been deleted",
            "ERROR: Video has been removed by the uploader",
        ):
            with self.subTest(message=message):
                self.assertIsInstance(
                    _extraction_error(message.encode(), "fallback"),
                    MusicSourceUnavailable,
                )
        self.assertIsInstance(
            _extraction_error(b"ERROR: connection timed out", "fallback"), RuntimeError
        )
        self.assertNotIsInstance(
            _extraction_error(b"ERROR: connection timed out", "fallback"), MusicSourceUnavailable
        )

    def test_music_premium_video_is_unavailable_source(self):
        error = _extraction_error(
            b"ERROR: This video is only available to Music Premium members", "fallback"
        )
        self.assertIsInstance(error, MusicSourceUnavailable)
        self.assertIn("Music Premium限定", str(error))

    async def test_audio_thread_error_reports_even_when_player_stops(self):
        player = self.playback_player()
        reporter = Mock()
        reporter.client.get_guild.return_value = None
        reporter.report = AsyncMock(return_value=True)
        player.anomaly_reporter = reporter
        await asyncio.to_thread(player._mixer_stopped, player.mixer, OSError("audio failed"))
        player.stop()
        await self.settle_playback()
        reporter.report.assert_awaited_once()
        self.assertEqual(reporter.report.await_args.args[0], "music_mixer_error")

    async def test_broken_track_is_not_looped_forever(self):
        player = self.playback_player()
        track = MusicTrack("broken", "stream", "page", duration=600)
        player.current = track
        player.loop_mode = "track"
        player._stream_retries = player.STREAM_RECOVERY_LIMIT
        player._play_next = Mock()
        with self.assertLogs("src.music_player", level="ERROR"):
            player._background_finished(track, position=20)
        self.assertIsNone(player.current)
        self.assertFalse(player.queue)
        player._play_next.assert_called_once()

    async def test_exhausted_stream_recovery_is_reported(self):
        player = self.playback_player()
        reporter = Mock()
        reporter.client.get_guild.return_value = None
        reporter.report = AsyncMock(return_value=True)
        player.anomaly_reporter = reporter
        track = MusicTrack("broken", "stream", "page", duration=600)
        player.current = track
        player._stream_retries = player.STREAM_RECOVERY_LIMIT
        player._play_next = Mock()
        with self.assertLogs("src.music_player", level="ERROR"):
            player._background_finished(track, position=20, failed=True)
        await self.settle_playback()
        reporter.report.assert_awaited_once()
        self.assertEqual(
            reporter.report.await_args.args[0],
            "music_stream_recovery_exhausted",
        )

    async def test_skip_during_url_refresh_does_not_restart_old_track(self):
        player = self.playback_player()
        gate = asyncio.Event()
        track = MusicTrack("old", "stream", "page", resolved_at=0)
        second = MusicTrack("next", "next-stream", "next-page")

        async def resolve(query):
            await gate.wait()
            return track

        player.resolve = resolve
        player.queue.extend([track, second])
        with patch("src.music_player.discord.FFmpegPCMAudio") as ffmpeg:
            player._play_next()
            await self.settle_playback()
            self.assertTrue(player.skip())
            gate.set()
            await self.settle_playback()
        ffmpeg.assert_called_once()
        self.assertEqual(ffmpeg.call_args.args[0], "next-stream")
        self.assertIs(player.current, second)

    def test_audio_read_error_becomes_recoverable_eof(self):
        audio = Mock()
        audio.read.side_effect = OSError("closed pipe")
        source = _MusicSource(audio)
        with self.assertLogs("src.music_player", level="ERROR"):
            self.assertEqual(source.read(), b"")
        self.assertTrue(source.failed)

    def test_nonzero_ffmpeg_exit_becomes_recoverable_eof(self):
        audio = Mock()
        audio.read.return_value = b""
        audio._process.poll.return_value = 1
        source = _MusicSource(audio)

        self.assertEqual(source.read(), b"")
        self.assertTrue(source.failed)

    def test_clean_ffmpeg_exit_is_not_marked_as_failure(self):
        audio = Mock()
        audio.read.return_value = b""
        audio._process.poll.return_value = 0
        source = _MusicSource(audio)

        self.assertEqual(source.read(), b"")
        self.assertFalse(source.failed)

    async def test_pause_while_preparing_is_applied_on_start(self):
        player = self.playback_player()
        player.queue.append(MusicTrack("one", "stream", "page"))
        with patch("src.music_player.discord.FFmpegPCMAudio"):
            player._play_next()
            self.assertTrue(player.pause())
            await self.settle_playback()
        self.assertTrue(player.mixer.background_paused)

    async def test_enqueue_between_eof_and_callback_keeps_current_track(self):
        player = self.playback_player()
        track = MusicTrack("one", "stream", "page")
        player.current = track
        player.queue.append(MusicTrack("two", "stream2", "page2"))
        player._play_next()
        self.assertIs(player.current, track)
        self.assertEqual(len(player.queue), 1)

    def test_detects_youtube_playlist_urls(self):
        self.assertTrue(
            MusicPlayer.is_youtube_playlist_url(
                "https://www.youtube.com/playlist?list=PL123456789"
            )
        )
        self.assertTrue(
            MusicPlayer.is_youtube_playlist_url(
                "https://www.youtube.com/watch?v=abcdefghijk&list=PL123456789"
            )
        )
        mix_url = (
            "https://music.youtube.com/watch?v=abcdefghijk&list=RDAMVMabcdefghijk"
        )
        self.assertTrue(MusicPlayer.is_youtube_playlist_url(mix_url))
        self.assertTrue(MusicPlayer.is_youtube_mix_url(mix_url))
        self.assertFalse(
            MusicPlayer.is_youtube_mix_url(
                "https://www.youtube.com/playlist?list=PL123456789"
            )
        )
        self.assertFalse(
            MusicPlayer.is_youtube_playlist_url(
                "https://www.youtube.com/watch?v=abcdefghijk"
            )
        )

    def test_builds_safe_deduplicated_playlist_queries(self):
        payload = {
            "entries": [
                {"id": "abcdefghijk"},
                {"id": "abcdefghijk"},
                {"id": "lmnopqrstuv"},
                {"id": "bad/id"},
            ]
        }
        self.assertEqual(
            MusicPlayer._youtube_playlist_queries(payload, 100),
            [
                "https://www.youtube.com/watch?v=abcdefghijk",
                "https://www.youtube.com/watch?v=lmnopqrstuv",
            ],
        )

    async def test_resolves_playlist_with_flat_metadata_request(self):
        class Process:
            returncode = 0

            async def communicate(self):
                return json.dumps({"entries": [{"id": "abcdefghijk"}]}).encode(), b""

        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        MusicPlayer._global_resolve_semaphore = None
        with patch.object(
            MusicPlayer, "_public_http_url", new=AsyncMock(return_value=None)
        ), patch(
            "asyncio.create_subprocess_exec", new=AsyncMock(return_value=Process())
        ) as create_process:
            queries = await player.resolve_youtube_playlist(
                "https://www.youtube.com/playlist?list=PL123456789"
            )
        self.assertEqual(
            queries, ["https://www.youtube.com/watch?v=abcdefghijk"]
        )
        arguments = create_process.await_args.args
        self.assertIn("--flat-playlist", arguments)
        self.assertIn("--playlist-end", arguments)
        MusicPlayer._global_resolve_semaphore = None

    async def test_empty_playlist_is_unavailable_without_bot_anomaly(self):
        class Process:
            returncode = 0

            async def communicate(self):
                return json.dumps({"entries": []}).encode(), b""

        reporter = Mock()
        reporter.report = AsyncMock(return_value=True)
        player = MusicPlayer(
            asyncio.get_running_loop(), "ffmpeg", "yt-dlp",
            anomaly_reporter=reporter,
        )
        MusicPlayer._global_resolve_semaphore = None
        with patch.object(
            MusicPlayer, "_public_http_url", new=AsyncMock(return_value=None)
        ), patch(
            "asyncio.create_subprocess_exec", new=AsyncMock(return_value=Process())
        ):
            with self.assertRaises(MusicSourceUnavailable):
                await player.add_query(
                    "https://www.youtube.com/playlist?list=PL123456789"
                )
        reporter.report.assert_not_awaited()
        MusicPlayer._global_resolve_semaphore = None

    async def test_playlist_not_found_retries_then_succeeds(self):
        class Process:
            def __init__(self, returncode):
                self.returncode = returncode

            async def communicate(self):
                if self.returncode:
                    return b"", b"ERROR: YouTube said: The playlist does not exist."
                return json.dumps({"entries": [{"id": "abcdefghijk"}]}).encode(), b""

        player = self.playback_player()
        MusicPlayer._global_resolve_semaphore = None
        with patch.object(MusicPlayer, "_public_http_url", new=AsyncMock()), patch(
            "asyncio.create_subprocess_exec",
            new=AsyncMock(side_effect=[Process(1), Process(0)]),
        ) as create_process, patch("src.music_player.asyncio.sleep", new=AsyncMock()):
            result = await player.resolve_youtube_playlist(
                "https://www.youtube.com/playlist?list=PL123456789"
            )
        self.assertEqual(result, ["https://www.youtube.com/watch?v=abcdefghijk"])
        self.assertEqual(create_process.await_count, 2)
        MusicPlayer._global_resolve_semaphore = None

    async def test_playlist_not_found_twice_is_user_error(self):
        class Process:
            returncode = 1

            async def communicate(self):
                return b"", b"ERROR: YouTube said: The playlist does not exist."

        reporter = Mock()
        reporter.report = AsyncMock(return_value=True)
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp", anomaly_reporter=reporter)
        MusicPlayer._global_resolve_semaphore = None
        with patch.object(MusicPlayer, "_public_http_url", new=AsyncMock()), patch(
            "asyncio.create_subprocess_exec", new=AsyncMock(return_value=Process())
        ) as create_process, patch("src.music_player.asyncio.sleep", new=AsyncMock()):
            with self.assertRaisesRegex(MusicSourceUnavailable, "プレイリストが見つかりません"):
                await player.add_query("https://www.youtube.com/playlist?list=PL123456789")
        self.assertEqual(create_process.await_count, 2)
        reporter.report.assert_not_awaited()
        MusicPlayer._global_resolve_semaphore = None

    async def test_add_query_expands_every_playlist_entry(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        sources = [
            "https://www.youtube.com/watch?v=abcdefghijk",
            "https://www.youtube.com/watch?v=lmnopqrstuv",
        ]
        player.resolve_youtube_playlist = AsyncMock(return_value=sources)
        player.resolve = AsyncMock()

        result = await player.add_query(
            "https://www.youtube.com/playlist?list=PL123456789"
        )

        self.assertEqual([track.source_query for track in result], sources)
        self.assertEqual(list(player.queue), result)
        self.assertTrue(all(not track.stream_url for track in result))
        player.resolve.assert_not_awaited()

    async def test_bound_playlist_resolves_only_first_song_initially(self):
        player = self.playback_player()
        sources = ["https://www.youtube.com/watch?v=abcdefghijk", "https://www.youtube.com/watch?v=lmnopqrstuv"]
        player.resolve_youtube_playlist = AsyncMock(return_value=sources)
        player.resolve = AsyncMock(return_value=MusicTrack("First", "fresh", sources[0], duration=100))
        with patch("src.music_player.discord.FFmpegPCMAudio", return_value=Mock()):
            tracks = await player.add_query("https://www.youtube.com/playlist?list=PL123456789")
            await self.settle_playback()
        player.resolve.assert_awaited_once_with(sources[0])
        self.assertIs(player.current, tracks[0])
        self.assertEqual(tracks[0].title, "First")
        self.assertEqual([track.source_query for track in player.queue], sources[1:])
        self.assertFalse(player.queue[0].stream_url)

    async def test_leaving_cancels_in_flight_playlist_resolution(self):
        player = self.playback_player()
        player.resolve_youtube_playlist = AsyncMock(return_value=["first", "second"])
        gate = asyncio.Event()
        cancelled = asyncio.Event()

        async def resolve(_source):
            try:
                await gate.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        player.resolve = AsyncMock(side_effect=resolve)
        await player.add_query("https://www.youtube.com/playlist?list=PL123456789")
        await self.settle_playback()
        player.close()
        await self.settle_playback()
        self.assertTrue(cancelled.is_set())
        player.resolve.assert_awaited_once_with("first")

    async def test_playlist_prefetch_starts_only_at_twenty_seconds_remaining(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        current = MusicTrack("Current", "stream", "page", duration=100)
        pending = MusicTrack("Pending", "", "pending", resolved_at=0, source_query="pending")
        player.current = current
        player.queue.append(pending)
        player.voice_client = Mock(is_connected=Mock(return_value=True))
        player._playback_token = object()
        player._current_started_at = time.monotonic()
        player._current_position_seconds = Mock(return_value=79)
        player.resolve = AsyncMock(return_value=MusicTrack("Resolved", "fresh", "resolved"))

        player._schedule_prefetch()
        await asyncio.sleep(0.01)
        player.resolve.assert_not_awaited()
        player._cancel_prefetch()
        await asyncio.sleep(0)

        player._current_position_seconds.return_value = 80
        player._schedule_prefetch()
        await player._prefetch_task
        player.resolve.assert_awaited_once_with("pending")
        self.assertEqual(pending.stream_url, "fresh")
        self.assertEqual(pending.title, "Resolved")

    async def test_playlist_prefetch_waits_while_paused(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        current = MusicTrack("Current", "stream", "page", duration=100)
        player.current = current
        player.queue.append(MusicTrack("Pending", "", "pending", resolved_at=0))
        player.voice_client = Mock(is_connected=Mock(return_value=True))
        player._playback_token = object()
        player._current_started_at = time.monotonic()
        player._current_pause_started_at = time.monotonic()
        player._current_position_seconds = Mock(return_value=80)
        player.resolve = AsyncMock()

        player._schedule_prefetch()
        await asyncio.sleep(0.01)
        player.resolve.assert_not_awaited()
        player.stop()

    async def test_prefetch_and_playback_share_the_same_resolution(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        pending = MusicTrack("Pending", "", "pending", resolved_at=0, source_query="pending")
        gate = asyncio.Event()

        async def resolve(_query):
            await gate.wait()
            return MusicTrack("Resolved", "fresh", "resolved")

        player.resolve = AsyncMock(side_effect=resolve)
        first = asyncio.create_task(player._resolve_track(pending))
        second = asyncio.create_task(player._resolve_track(pending))
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(first, second)
        player.resolve.assert_awaited_once_with("pending")

    async def test_rejects_non_http_url_scheme(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        with self.assertRaises(ValueError):
            await player.resolve("file:///private/audio.mp3")

    def test_detects_spotify_urls(self):
        self.assertTrue(
            MusicPlayer.is_spotify_url(
                "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl"
            )
        )
        self.assertTrue(MusicPlayer.is_spotify_url("https://spotify.link/example"))
        self.assertFalse(MusicPlayer.is_spotify_url("https://example.com/track/one"))

    def test_spotify_oembed_failures_are_normal_source_errors(self):
        private_link = MusicPlayer._spotify_oembed_unavailable_error(404)
        temporary_failure = MusicPlayer._spotify_oembed_unavailable_error(503)
        rate_limited = MusicPlayer._spotify_oembed_unavailable_error(429)

        self.assertIsInstance(private_link, MusicSourceUnavailable)
        self.assertIn("公開中", str(private_link))
        self.assertIsInstance(temporary_failure, MusicSourceUnavailable)
        self.assertIn("一時的", str(temporary_failure))
        self.assertIsInstance(rate_limited, MusicSourceUnavailable)

    async def test_spotify_short_album_link_is_identified(self):
        with patch.object(MusicPlayer, "_spotify_oembed", new=AsyncMock(return_value={
            "iframe_url": "https://open.spotify.com/embed/album/abc123",
        })):
            self.assertEqual(
                await MusicPlayer.spotify_link_kind("https://spotify.link/short"),
                "album",
            )

    async def test_rejects_spotify_playlist_before_network_request(self):
        with self.assertRaisesRegex(ValueError, "曲単体"):
            await MusicPlayer._spotify_track_search(
                "https://open.spotify.com/playlist/example"
            )

    async def test_spotify_track_is_searched_on_youtube(self):
        class Process:
            def __init__(self, payload):
                self.payload = payload
            returncode = 0

            async def communicate(self):
                return json.dumps(self.payload).encode(), b""

        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        MusicPlayer._global_resolve_semaphore = None
        with patch.object(
            MusicPlayer,
            "_spotify_track_search",
            new=AsyncMock(return_value="Cut To The Feeling official audio"),
        ) as spotify, patch.object(
            MusicPlayer, "_public_http_url", new=AsyncMock(return_value=None)
        ), patch(
            "asyncio.create_subprocess_exec", new=AsyncMock(side_effect=[
                Process({"entries": [
                    {"id": "UC4GXMHCwmONp6XFRB5SayAg", "ie_key": "YoutubeTab"},
                    {"id": "abcdefghijk", "ie_key": "Youtube"},
                ]}),
                Process({"title": "Matched song", "url": "https://media.example/audio",
                         "webpage_url": "https://www.youtube.com/watch?v=abcdefghijk"}),
            ])
        ) as create_process:
            track = await player.resolve(
                "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl"
            )
        spotify.assert_awaited_once()
        self.assertEqual(create_process.await_args_list[0].args[-1], "ytsearch10:Cut To The Feeling official audio")
        self.assertIn("--flat-playlist", create_process.await_args_list[0].args)
        self.assertEqual(create_process.await_args_list[1].args[-1], "https://www.youtube.com/watch?v=abcdefghijk")
        self.assertEqual(track.title, "Matched song")
        MusicPlayer._global_resolve_semaphore = None

    async def test_search_skips_channel_and_resolves_first_video(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        with patch.object(player, "_extract_music_json", new=AsyncMock(side_effect=[
            {"entries": [
                {"id": "UC4GXMHCwmONp6XFRB5SayAg", "ie_key": "YoutubeTab"},
                {"id": "Jx7Pw8F3z0g", "ie_key": "Youtube"},
            ]},
            {"title": "pupa", "url": "https://media.example/audio"},
        ])) as extract, patch.object(player, "_public_http_url", new=AsyncMock()):
            track = await player.resolve("なとり")
        self.assertEqual(extract.await_args_list[0].args[0], "ytsearch10:なとり")
        self.assertEqual(extract.await_args_list[1].args[0], "https://www.youtube.com/watch?v=Jx7Pw8F3z0g")
        self.assertEqual(track.title, "pupa")

    async def test_search_adds_five_videos_in_result_order(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        entries = [{"id": "UC4GXMHCwmONp6XFRB5SayAg", "ie_key": "YoutubeTab", "title": "なとり / natori"}]
        entries.extend(
            {"id": f"video{i:06d}", "ie_key": "Youtube", "title": f"Song {i}"}
            for i in range(7)
        )
        player._extract_music_json = AsyncMock(return_value={"entries": entries})

        tracks = await player.add_search_results("なとり")

        self.assertEqual(len(tracks), 5)
        self.assertEqual([track.title for track in tracks], [f"Song {i}" for i in range(5)])
        self.assertEqual(list(player.queue), tracks)
        self.assertTrue(all(track.source_query == track.webpage_url for track in tracks))
        self.assertTrue(all(not track.stream_url for track in tracks))
        player._extract_music_json.assert_awaited_once_with(
            "ytsearch10:なとり", flat=True,
            timeout_message="曲の検索がタイムアウトしました。",
        )

    async def test_song_search_defaults_to_one_and_setting_can_raise_count(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        entries = [
            {"id": f"video{i:06d}", "ie_key": "Youtube", "title": f"Song {i}"}
            for i in range(9)
        ]
        player._extract_music_json = AsyncMock(return_value={"entries": entries})

        one = await player.add_search_results("Overdose")
        many = await player.add_search_results("Overdose", limit=7)

        self.assertEqual(len(one), 1)
        self.assertEqual(len(many), 7)
        self.assertEqual(player._extract_music_json.await_args_list[1].args[0], "ytsearch14:Overdose")

    def test_extracts_spotify_playlist_tracks_safely(self):
        tracks = [
            {
                "entityType": "track",
                "title": "Song One",
                "subtitle": "Artist A",
            },
            {
                "entityType": "track",
                "title": "Song Two",
                "subtitle": "Artist B",
            },
            {
                "entityType": "episode",
                "title": "Not music",
                "subtitle": "Podcast",
            },
        ]
        html = '<script>{"trackList":' + json.dumps(tracks) + "}</script>"
        self.assertEqual(
            MusicPlayer._spotify_embed_track_queries(html),
            [
                "Song One Artist A official audio",
                "Song Two Artist B official audio",
            ],
        )

    async def test_add_query_expands_spotify_playlist(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        playlist = "https://open.spotify.com/playlist/example"
        sources = ["Song One Artist A official audio", "Song Two Artist B official audio"]
        player.resolve_spotify_playlist = AsyncMock(return_value=sources)
        player.resolve = AsyncMock()

        result = await player.add_query(playlist)

        self.assertEqual([track.source_query for track in result], sources)
        self.assertEqual(list(player.queue), result)
        player.resolve_spotify_playlist.assert_awaited_once_with(playlist, 100)
        player.resolve.assert_not_awaited()

    async def test_add_query_expands_spotify_album(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        album = "https://open.spotify.com/album/example"
        player.resolve_spotify_album = AsyncMock(return_value=["One Artist official audio"])
        player.resolve = AsyncMock()
        tracks = await player.add_query(album)
        self.assertEqual([track.source_query for track in tracks], ["One Artist official audio"])
        player.resolve_spotify_album.assert_awaited_once_with(album, 100)
        player.resolve.assert_not_awaited()

    def test_apple_music_link_kinds_are_strictly_parsed(self):
        self.assertEqual(
            MusicPlayer.apple_resource("https://music.apple.com/jp/album/example/123?i=456"),
            ("jp", "song", "456"),
        )
        self.assertEqual(
            MusicPlayer.apple_resource("https://music.apple.com/us/playlist/example/pl.abc123"),
            ("us", "playlist", "pl.abc123"),
        )
        self.assertIsNone(MusicPlayer.apple_resource("https://music.apple.com.evil.test/us/song/x/123"))
        with self.assertRaises(ValueError):
            MusicPlayer.apple_resource("https://music.apple.com/us/artist/example/123")

    async def test_apple_music_song_is_searched_by_title_and_artist(self):
        song = "https://music.apple.com/us/song/example/456"
        with patch.object(MusicPlayer, "_apple_lookup", new=AsyncMock(return_value=[
            {"kind": "song", "trackId": 456, "trackName": "Song", "artistName": "Artist"},
        ])):
            self.assertEqual(await MusicPlayer._apple_track_search(song), "Song Artist official audio")

    async def test_apple_music_song_uses_existing_audio_search(self):
        class Process:
            def __init__(self, payload):
                self.payload = payload
            returncode = 0

            async def communicate(self):
                return json.dumps(self.payload).encode(), b""

        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        MusicPlayer._global_resolve_semaphore = None
        with patch.object(MusicPlayer, "_apple_track_search", new=AsyncMock(
            return_value="Song Artist official audio"
        )), patch.object(MusicPlayer, "_public_http_url", new=AsyncMock(
            return_value=None
        )), patch("asyncio.create_subprocess_exec", new=AsyncMock(
            side_effect=[
                Process({"entries": [{"id": "abcdefghijk", "ie_key": "Youtube"}]}),
                Process({"title": "Matched song", "url": "https://media.example/audio",
                         "webpage_url": "https://www.youtube.com/watch?v=abcdefghijk"}),
            ]
        )) as create_process:
            track = await player.resolve("https://music.apple.com/us/song/example/456")
        self.assertEqual(track.title, "Matched song")
        self.assertEqual(create_process.await_args_list[0].args[-1], "ytsearch10:Song Artist official audio")
        MusicPlayer._global_resolve_semaphore = None

    async def test_apple_music_album_expands_songs(self):
        album = "https://music.apple.com/us/album/example/123"
        with patch.object(MusicPlayer, "_apple_lookup", new=AsyncMock(return_value=[
            {"wrapperType": "collection", "collectionId": 123},
            {"kind": "song", "collectionId": 123, "trackName": "One", "artistName": "Singer"},
            {"kind": "song", "collectionId": 999, "trackName": "Other", "artistName": "Singer"},
        ])):
            self.assertEqual(
                await MusicPlayer.resolve_apple_collection(album),
                ["One Singer official audio"],
            )

    def test_apple_music_playlist_schema_reads_tracks(self):
        schema = _ApplePlaylistSchema()
        schema.feed('<script id="schema:music-playlist" type="application/ld+json">'
                    + json.dumps({"@type": "MusicPlaylist", "track": [{"name": "One"}]})
                    + '</script>')
        self.assertEqual(json.loads(schema.content)["track"][0]["name"], "One")

    async def test_apple_music_playlist_expands_tracks_and_falls_back_to_titles(self):
        playlist = "https://music.apple.com/us/playlist/example/pl.abc123"
        html = '<script id="schema:music-playlist" type="application/ld+json">' + json.dumps({
            "@type": "MusicPlaylist",
            "track": [
                {"name": "One", "url": "https://music.apple.com/us/song/one/111"},
                {"name": "Two", "url": "https://music.apple.com/us/song/two/222"},
            ],
        }) + '</script>'

        class Response:
            status = 200
            content = Mock(read=AsyncMock(return_value=html.encode()))

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

        class Session:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            def get(self, *_args, **_kwargs):
                return Response()

        with patch("src.music_player.aiohttp.ClientSession", Session), patch.object(
            MusicPlayer, "_apple_lookup", new=AsyncMock(return_value=[
                {"kind": "song", "trackId": 111, "trackName": "One", "artistName": "Artist"},
            ]),
        ):
            self.assertEqual(
                await MusicPlayer.resolve_apple_collection(playlist),
                ["One Artist official audio", "Two official audio"],
            )

    async def test_add_query_expands_apple_music_album(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        album = "https://music.apple.com/us/album/example/123"
        player.resolve_apple_collection = AsyncMock(return_value=["One Artist official audio"])
        player.resolve = AsyncMock()
        tracks = await player.add_query(album)
        self.assertEqual([track.source_query for track in tracks], ["One Artist official audio"])
        player.resolve_apple_collection.assert_awaited_once_with(album, 100)
        player.resolve.assert_not_awaited()

    async def test_rejects_more_than_one_hundred_queued_tracks(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        player.queue.extend([object()] * 100)
        with self.assertRaises(RuntimeError):
            await player.add("test song")

    async def test_only_registers_tts_mixer_in_mix_mode(self):
        registrations = []

        class TTSManager:
            def register_mixer(self, guild_id, mixer):
                registrations.append(("register", guild_id, mixer))

            def unregister_mixer(self, guild_id, mixer):
                registrations.append(("unregister", guild_id, mixer))

            def block_mixer(self, guild_id, mixer):
                registrations.append(("block", guild_id, mixer))

        class VoiceClient:
            def __init__(self):
                self.playing = False

            def is_connected(self):
                return True

            def is_playing(self):
                return self.playing

            def is_paused(self):
                return False

            def play(self, _source, after=None):
                self.playing = True
                self.after = after

        player = MusicPlayer(
            asyncio.get_running_loop(),
            "ffmpeg",
            "yt-dlp",
            guild_id=123,
            tts_manager=TTSManager(),
        )
        voice = VoiceClient()
        settings = {
            "music_volume": 0.8,
            "speech_volume": 1.1,
            "ducking_volume": 0.2,
        }
        player.bind(voice, mixing_enabled=False, mix_settings=settings)
        self.assertEqual(registrations[-1][0], "block")
        player.bind(voice, mixing_enabled=True, mix_settings=settings)
        self.assertEqual(registrations[-1][0], "register")

    async def test_notifies_when_track_starts(self):
        notified = []

        async def on_track_start(track):
            notified.append(track.title)

        player = MusicPlayer(
            asyncio.get_running_loop(),
            "ffmpeg",
            "yt-dlp",
            on_track_start=on_track_start,
        )
        track = MusicTrack("Test song", "https://example.test/audio", "https://example.test/watch")
        player._notify_track_start(track)
        await asyncio.sleep(0)

        self.assertEqual(notified, ["Test song"])

    async def test_restart_snapshot_keeps_position_and_queue_sources(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        player.current = MusicTrack("one", "https://media.example/one", "https://example.test/one")
        player.queue.append(MusicTrack("two", "https://media.example/two", "https://example.test/two"))
        player.set_loop_mode("queue")
        player._current_started_at = 100.0
        player._current_start_offset = 7
        with patch("src.music_player.time.monotonic", return_value=112.9):
            snapshot = player.restart_snapshot()

        self.assertEqual(snapshot["current"]["source"], "https://example.test/one")
        self.assertEqual(snapshot["current"]["position_seconds"], 19)
        self.assertEqual(snapshot["queue"], ["https://example.test/two"])
        self.assertEqual(snapshot["loop_mode"], "queue")

    async def test_restart_snapshot_preserves_queue_while_track_is_switching(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        player.queue.append(MusicTrack("next", "", "https://example.test/next"))
        snapshot = player.restart_snapshot()
        self.assertIsNone(snapshot["current"])
        self.assertEqual(snapshot["queue"], ["https://example.test/next"])

        restored_player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        restored_player.resolve = AsyncMock(return_value=MusicTrack(
            "next", "https://media.example/next", "https://example.test/next"
        ))
        restored_player._play_next = Mock()
        self.assertTrue(await restored_player.restore_restart_snapshot(snapshot))
        self.assertEqual(restored_player._current_start_offset, 0)
        restored_player.resolve.assert_awaited_once_with("https://example.test/next")

    async def test_restore_restart_snapshot_resolves_only_current_track(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        first = MusicTrack("one", "https://media.example/one", "https://example.test/one")
        player.resolve = AsyncMock(return_value=first)
        player._play_next = Mock()

        restored = await player.restore_restart_snapshot(
            {
                "current": {"source": "https://example.test/one", "position_seconds": 42},
                "queue": ["https://example.test/two"],
                "loop_mode": "track",
            }
        )

        self.assertTrue(restored)
        self.assertIs(player.queue[0], first)
        self.assertEqual(player.queue[1].source_query, "https://example.test/two")
        self.assertFalse(player.queue[1].stream_url)
        player.resolve.assert_awaited_once_with("https://example.test/one")
        self.assertEqual(player._current_start_offset, 42)
        self.assertEqual(player.loop_mode, "track")
        player._play_next.assert_called_once()

    async def test_track_loop_replays_the_finished_track_before_the_queue(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        current = MusicTrack("one", "https://media.example/one", "one")
        following = MusicTrack("two", "https://media.example/two", "two")
        player.current = current
        player.queue.append(following)
        player.set_loop_mode("track")
        player._play_next = Mock()

        player._background_finished(current)

        self.assertEqual(list(player.queue), [current, following])
        player._play_next.assert_called_once()

    async def test_queue_loop_moves_the_finished_track_to_the_end(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        current = MusicTrack("one", "https://media.example/one", "one")
        following = MusicTrack("two", "https://media.example/two", "two")
        player.current = current
        player.queue.append(following)
        player.set_loop_mode("queue")
        player._play_next = Mock()

        player._background_finished(current)

        self.assertEqual(list(player.queue), [following, current])
        player._play_next.assert_called_once()

    async def test_skip_does_not_put_the_track_back_into_a_loop(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        current = MusicTrack("one", "https://media.example/one", "one")
        following = MusicTrack("two", "https://media.example/two", "two")
        player.current = current
        player.queue.append(following)
        player.set_loop_mode("track")
        player._play_next = Mock()

        class Mixer:
            @staticmethod
            def clear_background(*, notify=False):
                return notify

        player.mixer = Mixer()
        self.assertTrue(player.skip())
        player._background_finished(current)

        self.assertEqual(list(player.queue), [following])
        player._play_next.assert_called_once()

    async def test_old_voice_callback_does_not_close_replacement_mixer(self):
        class VoiceClient:
            def __init__(self):
                self.playing = False
                self.after = None

            def is_connected(self):
                return True

            def is_playing(self):
                return self.playing

            def is_paused(self):
                return False

            def play(self, _source, after=None):
                self.playing = True
                self.after = after

            def stop(self):
                self.playing = False

        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        old_voice = VoiceClient()
        new_voice = VoiceClient()
        player.bind(old_voice)
        old_callback = old_voice.after
        player.bind(new_voice)
        replacement = player.mixer

        old_callback(None)

        self.assertFalse(replacement.closed)

    async def test_concurrent_adds_cannot_exceed_queue_limit(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        player.queue.extend([object()] * 99)
        gate = asyncio.Event()

        async def resolve(query):
            await gate.wait()
            return MusicTrack(query, "https://media.example/audio", query)

        player.resolve = resolve
        first = asyncio.create_task(player.add("first"))
        second = asyncio.create_task(player.add("second"))
        await asyncio.sleep(0)
        gate.set()
        results = await asyncio.gather(first, second, return_exceptions=True)

        self.assertEqual(len(player.queue), 100)
        self.assertEqual(sum(isinstance(item, RuntimeError) for item in results), 1)

    async def test_restore_does_not_overwrite_live_queue_activity(self):
        player = MusicPlayer(asyncio.get_running_loop(), "ffmpeg", "yt-dlp")
        gate = asyncio.Event()
        restored_track = MusicTrack(
            "restored", "https://media.example/restored", "https://example.test/restored"
        )

        async def resolve(_source):
            await gate.wait()
            return restored_track

        player.resolve = resolve
        player._play_next = Mock()
        restore = asyncio.create_task(
            player.restore_restart_snapshot(
                {"current": {"source": "saved", "position_seconds": 0}, "queue": []}
            )
        )
        await asyncio.sleep(0)
        live_track = MusicTrack("live", "https://media.example/live", "live")
        player.queue.append(live_track)
        gate.set()

        self.assertFalse(await restore)
        self.assertEqual(list(player.queue), [live_track])


class MusicBeforeOptionsTest(unittest.TestCase):
    def setUp(self):
        _ffmpeg_supports_extended_reconnect.cache_clear()
        self.addCleanup(_ffmpeg_supports_extended_reconnect.cache_clear)

    def options_with_help(self, help_text):
        result = Mock(stdout=help_text, stderr="")
        with patch("src.music_player.subprocess.run", return_value=result) as run:
            options = music_before_options("ffmpeg-test")
            # 2回目はキャッシュされ、ffmpeg を再実行しない。
            self.assertEqual(music_before_options("ffmpeg-test"), options)
            run.assert_called_once()
        return options

    def test_extended_reconnect_options_included_when_supported(self):
        options = self.options_with_help(
            "-reconnect_max_retries  <int>  ...\n-reconnect_delay_total_max  <int>  ...\n"
        )
        self.assertIn("-reconnect_max_retries 6", options)
        self.assertIn("-reconnect_delay_total_max 30", options)
        self.assertIn("-reconnect_delay_max 5", options)

    def test_extended_reconnect_options_omitted_on_ffmpeg_51(self):
        # ffmpeg 5.1 の protocol=http ヘルプには新しい2オプションが無い。
        options = self.options_with_help(
            "-reconnect  <boolean>  ...\n-reconnect_delay_max  <int>  ...\n"
        )
        self.assertNotIn("reconnect_max_retries", options)
        self.assertNotIn("reconnect_delay_total_max", options)
        self.assertIn("-rw_timeout 20000000", options)
        self.assertIn("-reconnect_on_network_error 1", options)

    def test_detection_failure_falls_back_to_supported_set(self):
        with patch("src.music_player.subprocess.run", side_effect=OSError("missing")):
            options = music_before_options("ffmpeg-missing")
        self.assertNotIn("reconnect_max_retries", options)
        self.assertIn("-reconnect 1", options)


if __name__ == "__main__":
    unittest.main()
