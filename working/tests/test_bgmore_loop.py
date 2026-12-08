import asyncio
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from src.bgmore_loop import SAMPLE_RATE, find_repeated_loop
from src.music_player import MusicPlayer, MusicTrack
from src.music_views import create_music_view


def test_detects_repeated_melody_and_rejects_short_audio():
    rng = np.random.default_rng(9)
    chunks = []
    for note in rng.choice([123, 154, 189, 231, 287, 345], 36):
        t = np.arange(SAMPLE_RATE // 2) / SAMPLE_RATE
        chunks.append(0.5 * np.sin(2 * np.pi * note * t) +
                      0.2 * np.sin(2 * np.pi * 2 * note * t))
    melody = np.concatenate(chunks)
    audio = np.concatenate((np.zeros(2 * SAMPLE_RATE), melody, melody, melody))
    result = find_repeated_loop((audio * 25000).astype('<i2').tobytes())
    assert result is not None
    assert abs(result[0] - 2) < 0.5
    assert abs(result[1] - 20) < 0.5
    assert find_repeated_loop(b'\0' * SAMPLE_RATE * 2) is None


def test_seamless_mode_stays_off_when_no_repeat_found():
    async def scenario():
        player = MusicPlayer(asyncio.get_running_loop(), '/usr/bin/ffmpeg', 'yt-dlp')
        player.current = MusicTrack('test', 'https://media.example/audio',
                                    'https://www.youtube.com/watch?v=example')
        player.voice_client = SimpleNamespace(is_connected=lambda: True)
        player.mixer = SimpleNamespace(clear_background=Mock(), try_background_paused=Mock(return_value=False))
        player._playback_token = object()
        with patch('src.bgmore_loop.analyze_stream', return_value=None) as analyze:
            result = await player.enable_seamless_loop()
        assert result is None
        assert player.loop_mode == 'off'
        player.mixer.clear_background.assert_not_called()
        analyze.assert_awaited_once()

    asyncio.run(scenario())


def test_enabling_and_disabling_restarts_the_same_track_without_skip():
    async def scenario():
        player = MusicPlayer(asyncio.get_running_loop(), '/usr/bin/ffmpeg', 'yt-dlp')
        track = MusicTrack('test', 'https://media.example/audio',
                           'https://www.youtube.com/watch?v=example')
        player.current = track
        player.voice_client = SimpleNamespace(is_connected=lambda: True)
        player.mixer = SimpleNamespace(clear_background=Mock(), try_background_paused=Mock(return_value=True))
        player._playback_token = object()
        player._schedule_track = Mock()
        with patch('src.bgmore_loop.analyze_stream', return_value=(2.0, 20.0)):
            assert await player.enable_seamless_loop() == (2.0, 20.0)
        assert player.loop_mode == 'seamless'
        assert player.seamless_range == (2.0, 20.0)
        player.mixer.clear_background.assert_called_once_with(notify=False)
        player._schedule_track.assert_called_once_with(track)
        assert player._pending_pause
        assert player.cycle_loop_mode() == 'off'
        assert player.seamless_range is None
        assert player.mixer.clear_background.call_count == 2
        assert player._schedule_track.call_count == 2

    asyncio.run(scenario())


def test_music_panel_exposes_bgmore_on_button_and_select():
    from unittest.mock import AsyncMock

    async def scenario():
        noop = AsyncMock()
        seamless = AsyncMock()
        view = create_music_view(
            noop, noop, noop, lambda _guild_id: {}, noop, noop, noop, noop,
            noop, noop, noop, seamless=seamless,
        )
        assert any(option.value == 'seamless' for option in view.music_select.options)
        button = next(item for item in view.children if
                      getattr(item, 'custom_id', '').endswith(':seamless'))
        interaction = object()
        await button.callback(interaction)
        seamless.assert_awaited_once_with(interaction)

    asyncio.run(scenario())
