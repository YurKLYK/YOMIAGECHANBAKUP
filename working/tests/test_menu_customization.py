import asyncio
import json
import sqlite3
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from src import user_data_db as db, voice_views
from src.menu_button_config import BUTTON_LABELS, SETTING_OPTIONS, DEFAULT_BUTTON_ORDER, available_button_order, default_layout, validate_layout
from src.menu_customization_views import MenuCustomizationView
from src.menu_handlers import create_menu_handlers
from src.personal_settings_views import create_personal_settings_panel


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setattr(db, '_DB_PATH', tmp_path / 'bot.db')
    db.init_db()
    return db


def interaction(user_id=42, guild_id=1):
    response = NS(is_done=Mock(return_value=False), send_message=AsyncMock(),
                  edit_message=AsyncMock(), send_modal=AsyncMock())
    async def defer(**_kwargs):
        response.is_done.return_value = True
    response.defer = AsyncMock(side_effect=defer)
    return NS(user=NS(id=user_id, guild_permissions=NS(administrator=False, manage_guild=False)),
              guild=NS(id=guild_id, voice_client=None), channel_id=2,
              response=response, followup=NS(send=AsyncMock()),
              original_response=AsyncMock(), edit_original_response=AsyncMock(),
              channel=NS(send=AsyncMock()), delete_original_response=AsyncMock())


def test_preferences_persist_per_user_and_reset_without_touching_server_settings(database):
    database.set_guild_voice_settings(1, 8, 1.0, 0)
    database.set_user_speaker(1, 42, 3)
    original_voice = database.get_user_voice_settings(1, 42)
    assert database.get_user_menu_buttons(42) is None
    custom = {'order': ['web', 'music', 'leave', 'join'], 'hidden': ['join']}
    database.set_user_menu_buttons(42, custom)
    database.init_db()  # rerunning migration and reopening connections preserves layout
    assert database.get_user_menu_buttons(42) == validate_layout(custom)
    assert database.get_user_menu_buttons(99) is None
    database.reset_user_menu_buttons(42)
    assert database.get_user_menu_buttons(42) is None
    assert database.get_user_voice_settings(1, 42) == original_voice
    assert database.get_guild_voice_settings(1)['speaker'] == 8
    database.reset_user_menu_buttons(42)  # idempotent


@pytest.mark.parametrize('layout', [None, [], {'order': []},
    {'order': ['join', 'music', 'leave', 'settings'], 'hidden': []},
    {'order': ['join', 'join', 'leave', 'web'], 'hidden': []},
    {'order': list(DEFAULT_BUTTON_ORDER), 'hidden': ['unknown']},
    {'order': list(DEFAULT_BUTTON_ORDER), 'hidden': ['join', 'join']},
    {'order': list(DEFAULT_BUTTON_ORDER), 'hidden': [1]},
])
def test_invalid_layouts_cannot_add_actions_or_write_settings(database, layout):
    with pytest.raises(ValueError):
        database.set_user_menu_buttons(42, layout)
    assert database.get_user_menu_buttons(42) is None


def test_corrupt_saved_layout_falls_back_to_default(database):
    with sqlite3.connect(database._DB_PATH) as conn:
        conn.execute('INSERT INTO user_menu_buttons VALUES (?, ?)', (42, '{bad'))
        conn.execute('INSERT INTO user_menu_buttons VALUES (?, ?)', (43, json.dumps({'order': [], 'hidden': []})))
    assert database.get_user_menu_buttons(42) is None
    assert database.get_user_menu_buttons(43) is None


def test_editor_can_hide_reorder_save_and_reset(database):
    async def run():
        view = MenuCustomizationView(database, 1, 42, None, AsyncMock())
        view.target._values = ['join']
        await view.target.callback(interaction())
        await view.change(interaction(), 'toggle')
        assert database.get_user_menu_buttons(42) is None  # draft until saved
        assert set(view.layout['hidden']) == set(default_layout()['hidden']) | {'join'}
        await view.change(interaction(), 'down')
        assert view.layout['order'][:5] == ['language', 'music', 'join', 'ambient', 'leave']
        await view.change(interaction(), 'save')
        assert database.get_user_menu_buttons(42) == view.layout
        assert database.get_user_menu_buttons(99) is None
        await view.change(interaction(), 'reset')
        assert view.layout == default_layout()
        assert database.get_user_menu_buttons(42) is None
    asyncio.run(run())


@pytest.mark.parametrize('user_id,guild_id', [(99, 1), (42, 2), (99, 2)])
def test_editor_rejects_other_users_and_guilds(database, user_id, guild_id):
    async def run():
        view = MenuCustomizationView(database, 1, 42, None, AsyncMock())
        i = interaction(user_id, guild_id)
        await view.change(i, 'toggle')
        await view.change(i, 'save')
        await view.change(i, 'reset')
        assert view.layout == default_layout()
        assert database.get_user_menu_buttons(user_id) is None
        assert i.response.send_message.call_args.kwargs['ephemeral']
    asyncio.run(run())


def test_editor_select_and_boundary_moves(database):
    async def run():
        view = MenuCustomizationView(database, 1, 42, None, AsyncMock())
        assert view.up.disabled
        await view.change(interaction(), 'up')
        assert view.layout == default_layout()
        view.target._values = ['web']
        await view.target.callback(interaction())
        assert view.selected == 'web'
        assert not view.down.disabled
        await view.change(interaction(), 'up')
        assert view.layout['order'][:6] == ['language', 'join', 'music', 'ambient', 'web', 'leave']
        view.target._values = ['unknown']
        await view.target.callback(interaction())
        assert view.selected == 'web'
    asyncio.run(run())


def test_editor_database_error_is_ephemeral_and_does_not_reset_draft():
    async def run():
        database = NS(set_user_menu_buttons=Mock(side_effect=sqlite3.OperationalError('locked')))
        view = MenuCustomizationView(database, 1, 42, None, AsyncMock())
        i = interaction()
        await view.change(i, 'save')
        assert i.followup.send.call_args.kwargs['ephemeral']
        assert view.layout == default_layout()
    asyncio.run(run())


def menu_view(**extra):
    noop = AsyncMock()
    return voice_views.create_command_menu_view(
        join=noop, leave=noop, normalize_read_text=lambda text, *_: text,
        ignore_check=lambda _: False, schedule_play_text=Mock(), music_menu=noop,
        timer=noop, personal_settings=noop, settings=noop, help_callback=noop,
        feedback=noop, show_web_settings=True, **extra,
    )


def test_menu_layout_only_changes_shortcuts_keeps_all_select_options():
    async def run():
        base = menu_view()
        custom = menu_view(button_layout={'order': ['web', 'music', 'leave', 'join'], 'hidden': ['join']},
                           owner_id=42, owner_guild_id=1)
        assert [b.label for b in custom.children if isinstance(b, discord.ui.Button)] == [
            'Webで設定を開く', '音楽を操作', 'VCから切断']
        assert [o.value for o in custom.menu_select.options] == [o.value for o in base.menu_select.options]
        assert await custom.interaction_check(interaction())
        assert not await custom.interaction_check(interaction(99))
        assert not await custom.interaction_check(interaction(42, 2))
        assert base.is_persistent()
        assert not custom.is_persistent()
        assert [(b.label, b.row) for b in base.children if isinstance(b, discord.ui.Button)] == [
            ('読み上げで接続', 1), ('音楽を操作', 1), ('VCから切断', 1), ('Webで設定を開く', 2)]
    asyncio.run(run())


def test_default_persistent_menu_with_ambient_and_radio_fits_discord_rows():
    """Both /menu and the on_ready persistent panel use this no-layout path."""
    view = menu_view(
        ambient_menu=AsyncMock(), music_mix_join=AsyncMock(),
        radio_start=AsyncMock(), radio_listen=AsyncMock(), radio_manage=AsyncMock(),
        menu_customization=AsyncMock(),
    )
    assert view.is_persistent()
    assert len(view.children) <= 25
    buttons = [item for item in view.children if isinstance(item, discord.ui.Button)]
    assert {'環境音', '同時再生', 'ラジオ', 'ラジオを聞く'} <= {item.label for item in buttons}
    assert all(1 <= item.row <= 4 for item in buttons)
    assert all(sum(item.row == row for item in buttons) <= 5 for row in range(1, 5))


def test_hidden_buttons_keep_actions_and_existing_permission_handler():
    async def run():
        view = menu_view(button_layout={'order': list(DEFAULT_BUTTON_ORDER), 'hidden': list(DEFAULT_BUTTON_ORDER)},
                         owner_id=42, owner_guild_id=1, show_settings=True)
        assert len(view.children) == 1
        # Hiding shortcuts does not remove action dispatch or replace permission checks.
        calls = []
        async def settings(i):
            if not i.user.guild_permissions.administrator:
                calls.append('denied')
                await i.response.send_message('管理者専用', ephemeral=True)
        secured = voice_views.create_command_menu_view(
            join=AsyncMock(), leave=AsyncMock(), music_menu=AsyncMock(),
            normalize_read_text=Mock(), ignore_check=Mock(), schedule_play_text=Mock(),
            timer=AsyncMock(), personal_settings=AsyncMock(), settings=settings, help_callback=AsyncMock(),
            show_settings=True, button_layout=default_layout(), owner_id=42, owner_guild_id=1,
        )
        i = interaction()
        await secured.menu_select.run_action(i, 'settings')
        assert calls == ['denied']
        assert i.response.send_message.call_args.kwargs['ephemeral']
    asyncio.run(run())


def handlers(database, **overrides):
    dependencies = dict(
        client=NS(add_view=Mock()), user_data_db=database, voice_views=voice_views,
        music_views=NS(create_music_view=Mock()), checker=NS(ignore_check=lambda _: False),
        feedback_cog=NS(open_feedback_modal=AsyncMock()), public_menu_rate=NS(allow=lambda *_: True),
        music_mode_guilds=set(), mixed_mode_guilds=set(), build_info_embed=lambda *args: discord.Embed(),
    )
    for name in ('join_command', 'leave_command', 'normalize_read_text', 'schedule_play_text',
                 'music_command', 'timer_command', 'personal_settings_command', 'setting_command',
                 'help_command', 'music_join_command', 'music_mix_join_command', 'music_mix_settings_command',
                 'music_play_command', 'music_queue_command', 'music_pause_command', 'music_resume_command',
                 'music_skip_command', 'music_stop_command', 'music_leave_command', 'music_loop_command'):
        dependencies[name] = AsyncMock()
    dependencies.update(overrides)
    return create_menu_handlers(**dependencies)


def test_menu_is_shared_and_personal_layout_opens_separately(database):
    async def run():
        database.set_user_menu_buttons(42, {'order': list(DEFAULT_BUTTON_ORDER), 'hidden': ['leave']})
        menu, pinned, register = handlers(database)
        i = interaction()
        await menu(i)
        public = i.channel.send.call_args.kwargs
        i.delete_original_response.assert_awaited_once()
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        assert any(getattr(b, 'label', None) == 'VCから切断' for b in public['view'].children)
        assert public['view'].is_persistent()
        personal_interaction = interaction()
        await public['view'].menu_select.run_action(personal_interaction, 'personal_menu')
        own = personal_interaction.edit_original_response.call_args.kwargs
        assert not any(getattr(b, 'label', None) == 'VCから切断' for b in own['view'].children)
        assert not own['view'].is_persistent()
        other = interaction(99)
        await menu(other)
        other_public = other.channel.send.call_args.kwargs
        other.delete_original_response.assert_awaited_once()
        assert any(getattr(b, 'label', None) == 'VCから切断' for b in other_public['view'].children)
        assert public['view'].menu_select.custom_id == other_public['view'].menu_select.custom_id
        await pinned(i)
        common = i.channel.send.call_args.kwargs
        assert any(getattr(b, 'label', None) == 'VCから切断' for b in common['view'].children)
        assert all(v.is_persistent() for v in register()[:2])
    asyncio.run(run())


def test_personal_keeps_existing_features_and_opens_customization(database):
    async def run():
        embed, view = create_personal_settings_panel(database, [NS(value=2, name='話者')], 1, 42)
        labels = {getattr(item, 'label', None) for item in view.children}
        assert {'速度・ピッチ', '辞書', 'BOOSTを付与', '声の設定をサーバー既定に戻す',
                'メニューボタンのカスタマイズ'} <= labels
        assert len(embed.fields) == 5
        i = interaction()
        await view.menu_buttons.callback(i)
        assert i.followup.send.call_args.kwargs['ephemeral']
        editor = i.followup.send.call_args.kwargs['view']
        assert isinstance(editor, MenuCustomizationView)
        back = interaction()
        await editor.back.callback(back)
        returned = back.response.edit_message.call_args.kwargs['view']
        assert {getattr(item, 'label', None) for item in returned.children} == labels
    asyncio.run(run())


def test_menu_still_opens_when_preferences_cannot_be_read():
    async def run():
        database = NS(get_user_menu_buttons=Mock(side_effect=sqlite3.OperationalError('locked')))
        menu, _, _ = handlers(database)
        i = interaction()
        await menu(i)
        result = i.channel.send.call_args.kwargs
        i.delete_original_response.assert_awaited_once()
        assert any(getattr(b, 'label', None) == 'VCから切断' for b in result['view'].children)
    asyncio.run(run())


def test_editor_timeout_disables_controls(database):
    async def run():
        view = MenuCustomizationView(database, 1, 42, None, AsyncMock())
        view.message = NS(edit=AsyncMock())
        await view.on_timeout()
        assert all(item.disabled for item in view.children)
        view.message.edit.assert_awaited_once_with(view=view)
    asyncio.run(run())


def test_all_menu_and_setting_entries_are_available_as_buttons(database):
    from src.settings_views import create_settings_view
    async def run():
        settings = create_settings_view(database, [], AsyncMock())
        assert {f'setting:{o.value}' for o in settings.setting_select.options} <= set(BUTTON_LABELS)
        main = menu_view(letter_menu=AsyncMock(), show_settings=True)
        assert {o.value for o in main.menu_select.options} <= set(BUTTON_LABELS)
        editor = MenuCustomizationView(database, 1, 42, None, AsyncMock())
        candidates = set()
        while True:
            candidates.update(o.value for o in editor.target.options)
            assert len(editor.target.options) <= 25
            if editor.next.disabled:
                break
            await editor.next.callback(interaction())
        assert candidates == set(available_button_order())
        key = editor.target.options[-1].value
        editor.target._values = [key]
        await editor.target.callback(interaction())
        await editor.toggle.callback(interaction())
        await editor.save.callback(interaction())
        assert key not in database.get_user_menu_buttons(42)['hidden']
    asyncio.run(run())


def test_all_visible_buttons_paginate_without_discord_component_overflow():
    async def run():
        layout = {'order': list(available_button_order()), 'hidden': []}
        view = menu_view(button_layout=layout, owner_id=42, owner_guild_id=1)
        seen = []
        while True:
            assert len(view.children) <= 25
            rows = {0: 0, 1: 0, 2: 0, 3: 0, 4: 0}
            rows[0] = 5  # operation select
            for item in view.children[1:]:
                rows[item.row] += 1
                if ':page:' not in (item.custom_id or ''):
                    seen.append(item.label)
            assert max(rows.values()) <= 5
            if view.page == view.page_count - 1:
                break
            next_button = next(b for b in view.children if getattr(b, 'label', '').startswith('次のページ'))
            await next_button.callback(interaction())
        unavailable = {'ambient', 'radio_start', 'radio_listen', 'radio_manage', 'music_mix_join', 'status', 'vote', 'menu_customization'}
        assert seen == [BUTTON_LABELS[key] for key in available_button_order() if key not in unavailable]
    asyncio.run(run())


@pytest.mark.parametrize('option', SETTING_OPTIONS, ids=lambda option: option['value'])
def test_setting_shortcut_reuses_real_settings_action_and_checks_admin(database, option):
    from src.settings_views import create_settings_view
    async def run():
        settings = create_settings_view(database, [NS(value=2, name='話者')], AsyncMock())
        denied = interaction()
        await settings.run_action(denied, option['value'])
        assert denied.response.send_message.call_args.kwargs['ephemeral']
        denied.response.send_modal.assert_not_awaited()
        admin = interaction()
        admin.user.guild_permissions.administrator = True
        await settings.run_action(admin, option['value'])
        assert admin.response.send_message.await_count + admin.response.send_modal.await_count == 1
    asyncio.run(run())


def test_setting_button_checks_current_permission_even_after_menu_open():
    async def run():
        dispatch = AsyncMock()
        layout = default_layout()
        layout['hidden'].remove('setting:voice')
        view = menu_view(button_layout=layout, owner_id=42, owner_guild_id=1, settings_action=dispatch)
        button = next(b for b in view.children if getattr(b, 'label', '') == '設定：話者・速度・ピッチ')
        denied = interaction()
        await button.callback(denied)
        dispatch.assert_not_awaited()
        admin = interaction()
        admin.user.guild_permissions.administrator = True
        await button.callback(admin)
        dispatch.assert_awaited_once_with(admin, 'voice')
    asyncio.run(run())


def test_legacy_saved_json_keeps_visible_order_and_hides_new_candidates(database):
    legacy = {'order': ['leave', 'web', 'join', 'music'], 'hidden': ['web']}
    with sqlite3.connect(database._DB_PATH) as conn:
        conn.execute('INSERT INTO user_menu_buttons VALUES(?, ?)', (42, json.dumps(legacy)))
    current = database.get_user_menu_buttons(42)
    assert [key for key in current['order'] if key not in current['hidden']] == ['leave', 'join', 'music']
    assert set(current['order']) == set(available_button_order())
