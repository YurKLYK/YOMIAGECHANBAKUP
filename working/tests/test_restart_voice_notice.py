"""A restart announces itself in active VCs before replacing the process."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from src import admin_service, admin_views, restart_state


def test_voice_notice_uses_connected_channels_and_music_mixer():
    async def scenario():
        guilds = [NS(id=i) for i in (1, 2, 3)]
        voices = [NS(channel=NS(guild=g), is_connected=lambda: True) for g in guilds]
        voices[2].is_connected = lambda: False
        playback = NS(play=AsyncMock(side_effect=['audio_queued', 'queue_full']))
        queued, failed = await restart_state.announce_voice_restart(
            NS(voice_clients=voices), playback, playback_grace=0,
        )
        assert (queued, failed) == (1, 2)
        assert playback.play.await_count == 2
        for call in playback.play.await_args_list:
            assert 'メンテナンス' in call.args[1]
            assert 'しばらく読み上げに応答しません' in call.args[1]
            assert call.kwargs == {
                'priority': 1000, 'allow_music': True, 'engine': 'voicevox',
            }
    asyncio.run(scenario())


def test_yadmin_stats_is_bot_admin_only():
    async def scenario():
        channel = NS(send=AsyncMock())
        playback = NS(cache_stats_snapshot=AsyncMock(return_value={
            "cache_enabled": True, "cache_hits": 3, "cache_misses": 1,
            "cache_hit_rate": 0.75, "cache_bytes": 2048, "cache_files": 2,
            "generated": 1, "average_generation_ms": 120,
            "cache_lookup_ms": 0.5,
        }))
        handlers = admin_service.create_admin_handlers(
            client=NS(voice_clients=[]), user_data_db=Mock(), restart_state=restart_state,
            restart_voice_state_path=NS(), music_mode_guilds=set(), mixed_mode_guilds=set(),
            update_bot_presence=AsyncMock(), admin_views=admin_views,
            bot_admin_user_id=42, paths=NS(), media=NS(), voice_playback=playback,
        )
        assert await handlers[0](NS(content="!yadmin stats", author=NS(id=42), channel=channel))
        playback.cache_stats_snapshot.assert_awaited_once()
        embed = channel.send.call_args.kwargs["embed"]
        assert "音声キャッシュ統計" in embed.title
        assert "75.0%" in embed.fields[1].value

        channel.send.reset_mock()
        assert await handlers[0](NS(content="!yadmin stats", author=NS(id=99), channel=channel))
        playback.cache_stats_snapshot.assert_awaited_once()
        channel.send.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize('from_panel', [False, True])
def test_admin_restart_acknowledges_and_announces_before_process_replacement(monkeypatch, from_panel):
    async def scenario():
        events = []
        async def announce(*_args, reason='maintenance'):
            assert reason == ('feature' if from_panel else 'maintenance')
            events.append('announce')
            return 2, 0
        players = {1: object()}
        def save(*_args):
            events.append('save')
            assert _args[-1] is players
            return [{'guild_id': 1}, {'guild_id': 2}]
        def schedule(coroutine):
            events.append('schedule_restart')
            coroutine.close()  # Never replace the test process.
            return Mock()
        monkeypatch.setattr(restart_state, 'announce_voice_restart', announce)
        monkeypatch.setattr(restart_state, 'save_voice_connections', save)
        monkeypatch.setattr(admin_service.asyncio, 'create_task', schedule)
        handlers = admin_service.create_admin_handlers(
            client=NS(voice_clients=[]), user_data_db=Mock(), restart_state=restart_state,
            restart_voice_state_path=NS(), music_mode_guilds=set(), mixed_mode_guilds=set(),
            music_players=players,
            update_bot_presence=AsyncMock(), admin_views=admin_views,
            bot_admin_user_id=42, paths=NS(), media=NS(), voice_playback=NS(),
        )
        interaction = NS(
            user=NS(id=42), response=NS(defer=AsyncMock(side_effect=lambda **_: events.append('defer')),
                                       send_message=AsyncMock()),
            edit_original_response=AsyncMock(side_effect=lambda **_: events.append('reply')),
        )
        if from_panel:
            channel = NS(send=AsyncMock())
            message = NS(content='!yadmin', author=NS(id=42), channel=channel)
            assert await handlers[0](message)
            view = channel.send.call_args.kwargs['view']
            button = next(item for item in view.children if item.label == 'Bot再起動')
            await button.callback(interaction)
            assert events == []  # Opening the chooser must not restart the Bot.
            chooser = interaction.response.send_message.call_args.kwargs['view']
            chosen = next(item for item in chooser.children if item.label == '機能追加')
            await chosen.callback(interaction)
        else:
            await handlers[3](interaction)
        assert events == ['defer', 'announce', 'save', 'reply', 'schedule_restart']
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        assert 'VC 2件へ再接続' in interaction.edit_original_response.call_args.kwargs['content']
    asyncio.run(scenario())


@pytest.mark.parametrize('reason, phrase', [
    ('feature', '新しい機能を反映するため'),
    ('bugfix', 'バグ修正を反映するため'),
    ('maintenance', 'メンテナンスのため'),
])
def test_restart_voice_reason_text(reason, phrase):
    notice = restart_state.voice_restart_notice(reason)
    assert phrase in notice
    assert '再接続までお待ちください' in notice


def test_restart_voice_rejects_unknown_reason():
    with pytest.raises(ValueError):
        restart_state.voice_restart_notice('other')
