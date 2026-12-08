import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import discord

from src.settings_views import create_settings_view
from src.music_views import create_music_view
from src.music_service import create_music_handlers
from src.music_player import MusicTrack


def test_message_sources_toggle_independently_and_keep_both_controls():
    async def scenario():
        state = {'bot': False, 'webhook': True}
        database = SimpleNamespace(
            get_guild_read_bot_messages=lambda _: state['bot'],
            get_guild_read_webhook_messages=lambda _: state['webhook'],
            set_guild_read_bot_messages=lambda _, enabled: state.update(bot=enabled),
            set_guild_read_webhook_messages=lambda _, enabled: state.update(webhook=enabled),
        )
        view = create_settings_view(database, [], AsyncMock())
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
            user=SimpleNamespace(guild_permissions=SimpleNamespace(administrator=True)),
            response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()))
        view.children[0]._values = ['message_sources']
        await view.children[0].callback(interaction)
        panel = interaction.response.send_message.call_args.kwargs['view']
        await panel.children[0].callback(interaction)
        assert state == {'bot': True, 'webhook': True}
        panel = interaction.response.edit_message.call_args.kwargs['view']
        assert len(panel.children) == 2
        await panel.children[1].callback(interaction)
        assert state == {'bot': True, 'webhook': False}
        interaction.user.guild_permissions.administrator = False
        assert not await panel.interaction_check(interaction)
    asyncio.run(scenario())


def test_audio_settings_panel_keeps_trigger_list_and_admin_check():
    async def scenario():
        database = SimpleNamespace(
            list_wav_triggers=lambda _guild_id, limit, offset=0: [("挨拶", "/audio/hello.mp3")],
            get_guild_trigger_role=lambda _guild_id: None,
        )
        settings = create_settings_view(database, [], AsyncMock())
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            user=SimpleNamespace(guild_permissions=SimpleNamespace(administrator=True)),
            response=SimpleNamespace(send_message=AsyncMock()),
        )
        settings.setting_select._values = ["audio"]
        await settings.setting_select.callback(interaction)
        audio_panel = interaction.response.send_message.call_args.kwargs["view"]
        assert await audio_panel.interaction_check(interaction)

        audio_select = next(item for item in audio_panel.children if isinstance(item, discord.ui.Select))
        audio_select._values = ["trigger_list"]
        await audio_select.callback(interaction)
        assert "挨拶" in interaction.response.send_message.call_args.args[0]

        interaction.user.guild_permissions.administrator = False
        assert not await audio_panel.interaction_check(interaction)

    asyncio.run(scenario())


def test_music_shortcuts_dispatch_and_keep_persistent_ids():
    async def scenario():
        handlers = [AsyncMock() for _ in range(11)]
        handlers[3] = lambda _guild_id: {
            'music_volume': 1.0,
            'speech_volume': 1.0,
            'ducking_volume': 0.5,
        }
        loop = AsyncMock()
        search_count = AsyncMock()
        view = create_music_view(*handlers, loop=loop,
            set_search_count=search_count, get_search_count=lambda _: 3)
        assert view.is_persistent()
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            user=SimpleNamespace(guild_permissions=SimpleNamespace(administrator=True)),
            response=SimpleNamespace(send_modal=AsyncMock()),
        )
        for button in view.children[1:]:
            await button.callback(interaction)
        assert interaction.response.send_modal.await_count == 3
        assert len(view.children) == 13  # named select plus every music control
        assert [button.label for button in view.children[1:] if button.label] == ['読み上げと同時再生']
        for index in (0, 1, 5, 6, 7, 8, 9, 10):
            handlers[index].assert_awaited_once_with(interaction)
        loop.assert_awaited_once_with(interaction)
    asyncio.run(scenario())


def test_queue_pages_refresh_after_queue_shrinks_and_fit_discord_limits():
    async def scenario():
        track = MusicTrack('長い曲名' * 150, 'https://example.com/audio', 'https://youtu.be/example')
        player = SimpleNamespace(current=track, queue=[track] * 12, loop_mode='off')
        handlers = create_music_handlers(user_data_db=SimpleNamespace(), music_mode_guilds=set(),
            mixed_mode_guilds=set(), music_players={1:player}, guild_tts_manager=SimpleNamespace(),
            get_music_player=lambda _:player, music_views=SimpleNamespace())
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
            response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()))
        await handlers[4](interaction)
        result = interaction.response.send_message.call_args.kwargs
        for _ in range(2):
            assert len(result['embed']) <= 6000
            assert all(len(field.value) <= 1024 for field in result['embed'].fields)
            await result['view'].children[2].callback(interaction)
            result = interaction.response.edit_message.call_args.kwargs
        assert result['view'].children[2].disabled
        player.queue.clear()
        player.current = None
        await result['view'].children[1].callback(interaction)
        result = interaction.response.edit_message.call_args.kwargs
        assert '空です' in result['embed'].description
        assert result['view'].children[0].disabled
    asyncio.run(scenario())
