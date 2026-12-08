import time
import unittest
import asyncio
from array import array
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from src.audio_mixer import PCM_FRAME_BYTES
from src.music_player import MusicSourceUnavailable, _extraction_error
from src.radio_service import (
    RadioManager,
    RadioStation,
    _AMRadioFilter,
    _BroadcastRadioFilter,
    _FMRadioFilter,
    _FrameHub,
    _ShortwaveRadioFilter,
    radioize_pcm_frame,
)


def frame(value):
    return (array("h", [value]) * (PCM_FRAME_BYTES // 2)).tobytes()


def test_radio_playlist_skips_unavailable_song_and_plays_next():
    async def scenario():
        manager = RadioManager(Mock(), Mock(), Mock(), Mock(), ffmpeg_path="ffmpeg", ytdlp_path="yt-dlp")
        hub = Mock()
        hub.wait_for_subscriber.return_value = True
        hub.has_subscribers.return_value = True
        station = SimpleNamespace(
            hub=hub, official=False, playlist_url="https://www.youtube.com/playlist?list=PLexample",
            guild_id=1, name="Test", current_track="",
        )
        resolver = Mock()
        resolver.spotify_link_kind = AsyncMock(return_value=None)
        resolver.is_youtube_playlist_url.return_value = True
        resolver.resolve_youtube_playlist = AsyncMock(return_value=["bad", "good"])
        resolver.resolve = AsyncMock(side_effect=[
            _extraction_error(b"ERROR: This video has been removed for violating policy", "fallback"),
            SimpleNamespace(title="Good song", stream_url="https://media.example/audio", http_headers=None),
        ])

        def pump(_source, _hub, stop_event):
            manager._official_stop.set()

        manager._pump_track = pump
        with patch("src.radio_service.MusicPlayer", return_value=resolver), patch(
            "src.radio_service.discord.FFmpegPCMAudio", return_value=Mock()
        ):
            await manager._playlist_loop(station)
        assert resolver.resolve.await_count == 2
        assert station.current_track == "Good song"

    asyncio.run(scenario())


def test_radio_playlist_waits_when_all_tracks_unavailable_or_empty():
    async def scenario(queries):
        manager = RadioManager(Mock(), Mock(), Mock(), Mock(), ffmpeg_path="ffmpeg", ytdlp_path="yt-dlp")
        hub = Mock()
        hub.wait_for_subscriber.return_value = True
        hub.has_subscribers.return_value = True
        station = SimpleNamespace(
            hub=hub, official=False, playlist_url="playlist", guild_id=1,
            name="Test", current_track="Old song",
        )
        resolver = Mock()
        resolver.spotify_link_kind = AsyncMock(return_value=None)
        resolver.is_youtube_playlist_url.return_value = True
        resolver.resolve_youtube_playlist = AsyncMock(return_value=queries)
        resolver.resolve = AsyncMock(side_effect=MusicSourceUnavailable("unavailable"))

        async def stop_waiting():
            manager._official_stop.set()

        manager._wait_official_stop = AsyncMock(side_effect=stop_waiting)
        with patch("src.radio_service.MusicPlayer", return_value=resolver), patch(
            "src.radio_service.discord.FFmpegPCMAudio"
        ) as audio:
            await manager._playlist_loop(station)
        assert resolver.resolve.await_count == len(queries)
        resolver.resolve_youtube_playlist.assert_awaited_once()
        manager._wait_official_stop.assert_awaited_once()
        audio.assert_not_called()
        assert station.current_track == "再生できる曲を待機中"

    for queries in ([], ["bad", "also bad"]):
        asyncio.run(scenario(queries))


class RadioFrameHubTest(unittest.TestCase):
    def test_radio_server_mute_follows_broadcast_state(self):
        edits = []

        class Member:
            voice = type("State", (), {"channel": object(), "mute": True})()

            async def edit(self, **kwargs):
                edits.append(kwargs)
                self.voice.mute = kwargs["mute"]

        guild = type(
            "Guild",
            (),
            {
                "id": 1,
                "me": Member(),
                "voice_client": type(
                    "Voice", (), {"is_connected": lambda self: True}
                )(),
            },
        )()

        import asyncio

        self.assertTrue(asyncio.run(RadioManager._set_server_mute(guild, False)))
        self.assertTrue(asyncio.run(RadioManager._set_server_mute(guild, True)))
        self.assertEqual([item["mute"] for item in edits], [False, True])

    def test_frames_are_discarded_without_listeners(self):
        hub = _FrameHub()
        try:
            hub.push(10, frame(1000))
            self.assertEqual(dict(hub._inputs), {})
        finally:
            hub.close()

    def test_radio_effect_downmixes_and_softens_to_24khz_character(self):
        # Two stereo sample-pairs become the same averaged mono sample-pair.
        source = array("h", [1000, 3000, 5000, 7000])
        source.extend([0] * ((PCM_FRAME_BYTES // 2) - len(source)))
        processed = array("h")
        processed.frombytes(radioize_pcm_frame(source.tobytes()))
        self.assertEqual(processed[:4], array("h", [4000, 4000, 4000, 4000]))

    def test_strong_radio_effect_uses_12khz_mono_blocks_and_quantisation(self):
        source = array("h", [1000, 2000, 3000, 4000, 5000, 6000, 7000, 8000])
        source.extend([0] * ((PCM_FRAME_BYTES // 2) - len(source)))
        processed = array("h")
        processed.frombytes(
            radioize_pcm_frame(source.tobytes(), strong=True)
        )
        expected = round(4500 / 64) * 64
        self.assertEqual(processed[:8], array("h", [expected] * 8))

    def test_broadcast_filter_is_mono_and_adds_subtle_analogue_character(self):
        source = array("h", [4000, -2000] * (PCM_FRAME_BYTES // 4))
        processed = array("h")
        processed.frombytes(_BroadcastRadioFilter().process(source.tobytes()))
        self.assertTrue(any(value != 0 for value in processed))
        self.assertTrue(
            all(processed[index] == processed[index + 1]
                for index in range(0, len(processed), 2))
        )

    def test_am_filter_is_mono_and_holds_samples_at_8khz(self):
        source = array("h", [6000, -1000] * (PCM_FRAME_BYTES // 4))
        processed = array("h")
        processed.frombytes(_AMRadioFilter().process(source.tobytes()))
        self.assertTrue(any(value != 0 for value in processed))
        self.assertTrue(
            all(processed[index] == processed[index + 1]
                for index in range(0, len(processed), 2))
        )

    def test_fm_filter_keeps_stereo_separation(self):
        source = array("h", [7000, -3000] * (PCM_FRAME_BYTES // 4))
        processed = array("h")
        processed.frombytes(_FMRadioFilter().process(source.tobytes()))
        self.assertTrue(any(value != 0 for value in processed))
        self.assertTrue(
            any(processed[index] != processed[index + 1]
                for index in range(0, len(processed), 2))
        )

    def test_shortwave_filter_is_narrow_mono(self):
        source = array("h", [7000, -1000] * (PCM_FRAME_BYTES // 4))
        processed = array("h")
        processed.frombytes(_ShortwaveRadioFilter().process(source.tobytes()))
        self.assertTrue(any(value != 0 for value in processed))
        self.assertTrue(
            all(processed[index] == processed[index + 1]
                for index in range(0, len(processed), 2))
        )

    def test_mixes_once_and_fans_out_same_frame(self):
        hub = _FrameHub(vc_volume=0.5)
        first = hub.subscribe(1)
        second = hub.subscribe(2)
        try:
            hub.push(10, frame(1000))
            hub.push(20, frame(2000))
            time.sleep(0.03)
            # Discard any leading idle frame produced before input arrived.
            values = []
            for source in (first, second):
                samples = array("h")
                current = source.read()
                samples.frombytes(current)
                if samples[0] == 0:
                    samples = array("h")
                    samples.frombytes(source.read())
                values.append(samples[0])
            self.assertEqual(values, [1500, 1500])
        finally:
            first.cleanup()
            second.cleanup()
            hub.close()

    def test_one_station_can_fan_out_different_listener_qualities(self):
        hub = _FrameHub(radio_effect="am")
        station_quality = hub.subscribe_with_quality(1, "station")
        clean_quality = hub.subscribe_with_quality(2, False)
        try:
            source_frame = frame(4000)
            hub.push(10, source_frame)
            time.sleep(0.03)

            for _ in range(3):
                am_frame = station_quality.read()
                clean_frame = clean_quality.read()
                if any(clean_frame):
                    break
            self.assertNotEqual(am_frame, clean_frame)
            clean_samples = array("h")
            clean_samples.frombytes(clean_frame)
            self.assertEqual(clean_samples[0], 4000)
        finally:
            station_quality.cleanup()
            clean_quality.cleanup()
            hub.close()

    def test_subscriber_cleanup_is_idempotent(self):
        hub = _FrameHub()
        source = hub.subscribe(123)
        source.cleanup()
        source.cleanup()
        self.assertNotIn(123, hub._subscribers)
        hub.close()

    def test_listener_count_counts_humans_in_receiving_voice_channels(self):
        class Member:
            def __init__(self, bot):
                self.bot = bot

        class Channel:
            members = [Member(False), Member(False), Member(True)]

        class Voice:
            channel = Channel()

        class Guild:
            voice_client = Voice()

        class Bot:
            guilds = []

            @staticmethod
            def get_guild(guild_id):
                return Guild() if guild_id == 10 else None

        manager = RadioManager(Bot(), object(), None, None)
        station = RadioStation(1, 0, 0, 0, "test", "", "", 0, None, None)
        station.listeners.add(10)
        self.assertEqual(manager.listener_count(station), 2)

    def test_free_station_can_lower_quality_but_cannot_select_high(self):
        class Database:
            mode = None

            def set_radio_quality_mode(self, _guild_id, mode):
                self.mode = mode

        class Plans:
            @staticmethod
            def plan_for(_user_id):
                return "free"

        database = Database()
        manager = RadioManager(object(), database, None, None, Plans())
        self.assertEqual(manager.set_quality(1, 2, "retro"), "retro")
        self.assertEqual(database.mode, "retro")
        self.assertEqual(manager.set_quality(1, 2, "fm"), "fm")
        for mode in ("high", "broadcast", "am", "sw"):
            with self.assertRaises(PermissionError):
                manager.set_quality(1, 2, mode)

    def test_paid_station_can_select_high_quality(self):
        class Database:
            def set_radio_quality_mode(self, _guild_id, _mode):
                pass

        class Plans:
            @staticmethod
            def plan_for(_user_id):
                return "light"

        manager = RadioManager(object(), Database(), None, None, Plans())
        self.assertEqual(manager.set_quality(1, 2, "high"), "high")
        self.assertEqual(manager.set_quality(1, 2, "broadcast"), "broadcast")
        self.assertEqual(manager.set_quality(1, 2, "am"), "am")
        self.assertEqual(manager.set_quality(1, 2, "sw"), "sw")

    def test_listener_paid_modes_use_the_same_plan_gate(self):
        class Database:
            mode = None

            def set_radio_listener_quality_mode(self, _guild_id, mode):
                self.mode = mode

        class FreePlans:
            @staticmethod
            def plan_for(_user_id):
                return "free"

        database = Database()
        manager = RadioManager(object(), database, None, None, FreePlans())
        for mode in ("radio", "retro", "fm", "station"):
            self.assertEqual(manager.set_listener_quality(1, mode, 2), mode)
        for mode in ("high", "broadcast", "am", "sw"):
            with self.assertRaises(PermissionError):
                manager.set_listener_quality(1, mode, 2)


if __name__ == "__main__":
    unittest.main()


class RadioOwnerNotificationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = Mock()
        self.bot.yomiage_anomaly_reporter = None
        self.db = Mock()
        self.manager = RadioManager(self.bot, self.db, Mock(), Mock())
        self.station = SimpleNamespace(
            official=False, owner_id=99, guild_id=-1000001,
            home_guild_id=1, name="Test", playlist_url="old",
        )

    async def test_dm_is_rate_limited_per_station(self):
        owner = Mock(send=AsyncMock())
        self.bot.get_user.return_value = owner
        await self.manager._notify_unavailable_track(self.station, "https://youtu.be/deleted")
        await self.manager._notify_unavailable_track(self.station, "https://youtu.be/another")
        owner.send.assert_awaited_once()
        content = owner.send.call_args.args[0]
        self.assertIn("https://youtu.be/deleted", content)
        self.assertIn("リンクの変更", content)
        self.bot.get_guild.assert_not_called()

    async def test_broken_link_dm_has_owner_controls_when_station_is_saved(self):
        from src.radio_views import PlaylistRadioActionsView
        self.station.playlist_id = 7
        self.db.list_playlist_radios.return_value = [dict(
            id=7, name="Test", owner_id=99, guild_id=1, playlist_url="old",
        )]
        owner = Mock(send=AsyncMock())
        self.bot.get_user.return_value = owner
        await self.manager._notify_unavailable_track(self.station, "deleted")
        view = owner.send.call_args.kwargs["view"]
        self.assertIsInstance(view, PlaylistRadioActionsView)
        self.assertEqual(view.owner_id, 99)

    async def test_dm_failure_mentions_only_owner_in_home_server(self):
        import discord
        error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "blocked")
        owner = Mock(send=AsyncMock(side_effect=error))
        self.bot.get_user.return_value = owner
        channel = Mock(send=AsyncMock())
        self.bot.get_guild.return_value = SimpleNamespace(system_channel=channel)
        await self.manager._notify_unavailable_track(self.station, "deleted")
        self.bot.get_guild.assert_called_once_with(1)
        channel.send.assert_awaited_once()
        self.assertIn("<@99>", channel.send.call_args.args[0])
        mentions = channel.send.call_args.kwargs["allowed_mentions"]
        self.assertFalse(mentions.everyone)
        self.assertFalse(mentions.roles)
        self.assertEqual([user.id for user in mentions.users], [99])

    async def test_official_station_does_not_notify_owner(self):
        self.station.official = True
        await self.manager._notify_unavailable_track(self.station, "deleted")
        self.bot.get_user.assert_not_called()

    async def test_update_requires_owner_and_keeps_station_and_listeners(self):
        self.db.update_playlist_radio_url.return_value = False
        with self.assertRaises(PermissionError):
            await self.manager.update_playlist_radio_url(1, 100, "new")
        self.db.update_playlist_radio_url.return_value = True
        self.manager.stations[self.station.guild_id] = self.station
        old_cancelled = asyncio.Event()

        async def old_loop():
            try:
                await asyncio.Event().wait()
            finally:
                old_cancelled.set()

        old = asyncio.create_task(old_loop())
        await asyncio.sleep(0)
        self.manager._playlist_tasks[self.station.guild_id] = old
        self.manager._playlist_loop = AsyncMock()
        await self.manager.update_playlist_radio_url(1, 99, "new")
        self.assertTrue(old_cancelled.is_set())
        self.assertIs(self.manager.stations[self.station.guild_id], self.station)
        self.assertEqual(self.station.playlist_url, "new")
        await self.manager._playlist_tasks[self.station.guild_id]
        self.manager._playlist_loop.assert_awaited_once_with(self.station)


class RadioBrokenLinkTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = Mock()
        self.bot.yomiage_anomaly_reporter = None
        self.db = Mock()
        self.manager = RadioManager(self.bot, self.db, Mock(), Mock())
        self.station = SimpleNamespace(
            official=False, playlist_id=1, guild_id=-1000001, owner_id=99,
            home_guild_id=1, playlist_url="https://youtu.be/deleted",
            name="Test", link_broken=False, current_track="", hub=Mock(),
        )
        self.manager.stations[self.station.guild_id] = self.station

    async def test_broken_station_rejects_stale_join_before_changing_voice(self):
        self.station.link_broken = True
        interaction = SimpleNamespace(guild=Mock(), user=Mock())
        with self.assertRaisesRegex(ValueError, "リンク切れ中"):
            await self.manager.listen(interaction, self.station.guild_id)
        self.manager.connect_voice.assert_not_called()
        self.station.hub.subscribe_with_quality.assert_not_called()

    async def test_error_blocks_station_and_stops_playlist_until_updated(self):
        resolver = Mock()
        resolver.spotify_link_kind = AsyncMock(return_value=None)
        resolver.is_youtube_playlist_url.return_value = True
        resolver.resolve_youtube_playlist = AsyncMock(return_value=["bad", "good"])
        resolver.resolve = AsyncMock(side_effect=MusicSourceUnavailable("deleted"))
        self.manager._notify_unavailable_track = AsyncMock()
        self.station.hub.wait_for_subscriber.return_value = True
        self.station.hub.has_subscribers.return_value = True

        async def stop_waiting():
            self.manager._official_stop.set()

        self.manager._wait_official_stop = AsyncMock(side_effect=stop_waiting)
        with patch("src.radio_service.MusicPlayer", return_value=resolver):
            await self.manager._playlist_loop(self.station)
        self.assertTrue(self.station.link_broken)
        self.assertIn("リンク切れ中", self.station.current_track)
        resolver.resolve.assert_awaited_once_with("bad")
        self.db.mark_playlist_radio_link_broken.assert_called_once_with(1, self.station.playlist_url)
        self.manager._wait_official_stop.assert_awaited_once()

    async def test_removed_playlist_itself_blocks_station(self):
        resolver = Mock()
        resolver.spotify_link_kind = AsyncMock(return_value=None)
        resolver.is_youtube_playlist_url.return_value = True
        resolver.resolve_youtube_playlist = AsyncMock(side_effect=MusicSourceUnavailable("private"))
        self.station.hub.wait_for_subscriber.return_value = True
        self.manager._notify_unavailable_track = AsyncMock()

        async def stop_waiting():
            self.manager._official_stop.set()

        self.manager._wait_official_stop = AsyncMock(side_effect=stop_waiting)
        with patch("src.radio_service.MusicPlayer", return_value=resolver):
            await self.manager._playlist_loop(self.station)
        self.assertTrue(self.station.link_broken)
        self.manager._notify_unavailable_track.assert_awaited_once()

    async def test_failed_url_replacement_cannot_clear_block(self):
        self.station.link_broken = True
        self.db.update_playlist_radio_url.return_value = False
        with self.assertRaises(PermissionError):
            await self.manager.update_playlist_radio_url(1, 100, "new")
        self.assertTrue(self.station.link_broken)

    async def test_creator_url_update_clears_block_and_restarts(self):
        self.station.link_broken = True
        self.manager._playlist_loop = AsyncMock()
        await self.manager.update_playlist_radio_url(1, 99, "https://youtu.be/new")
        self.assertFalse(self.station.link_broken)
        await self.manager._playlist_tasks[self.station.guild_id]

    async def test_saved_broken_status_is_restored_on_startup(self):
        self.manager.ffmpeg_path = "ffmpeg"
        self.manager.ytdlp_path = "yt-dlp"
        self.manager.stations.clear()
        self.db.list_playlist_radios.return_value = [dict(
            id=1, owner_id=99, guild_id=1, name="Test", description="", genre="音楽",
            playlist_url="https://youtu.be/deleted", link_broken=1,
        )]
        self.manager.ensure_station_forum = AsyncMock()
        self.manager._playlist_loop = AsyncMock()
        with patch("src.radio_service._FrameHub", return_value=Mock()):
            await self.manager.start_playlist_radios()
        station = self.manager.stations[-1000001]
        self.assertTrue(station.link_broken)
        await self.manager._playlist_tasks[-1000001]
