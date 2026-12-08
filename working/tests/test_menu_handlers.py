from types import SimpleNamespace
from unittest.mock import Mock

from src.menu_handlers import _congestion_notice, create_menu_handlers


def test_congestion_notice_links_second_bot_only_for_measured_busy_first_bot():
    snapshot = {"mode": "MONITOR", "state": "CONGESTED"}
    notice = _congestion_notice(snapshot, "1532309518828961823")
    assert "2号機なら空いている可能性" in notice
    assert "https://discord.com/oauth2/authorize?client_id=1563048922199359589" in notice
    assert _congestion_notice(snapshot, "1563048922199359589") == ""
    assert _congestion_notice({"mode": "OFF", "state": "CONGESTED"}, "1532309518828961823") == ""
    assert _congestion_notice({"mode": "MONITOR", "state": "DEGRADED"}, "1532309518828961823") == ""


def test_persistent_menus_share_the_same_base_controls():
    created = []

    def make_command_view(**kwargs):
        created.append(kwargs)
        return SimpleNamespace()

    client = SimpleNamespace(add_view=Mock())
    dependencies = {
        "client": client,
        "user_data_db": SimpleNamespace(get_guild_mix_settings=lambda _id: {}),
        "voice_views": SimpleNamespace(create_command_menu_view=make_command_view),
        "music_views": SimpleNamespace(create_music_view=lambda *_args, **_kwargs: SimpleNamespace()),
        "checker": SimpleNamespace(ignore_check=lambda _text: False),
        "feedback_cog": SimpleNamespace(open_feedback_modal=object()),
        "public_menu_rate": SimpleNamespace(allow=lambda *_args: True),
        "music_mode_guilds": set(),
        "mixed_mode_guilds": set(),
        "build_info_embed": Mock(),
    }
    for name in (
        "join_command", "leave_command", "normalize_read_text", "schedule_play_text",
        "music_command", "timer_command", "personal_settings_command",
        "setting_command", "help_command", "music_join_command", "music_mix_join_command",
        "music_mix_settings_command", "music_play_command", "music_queue_command",
        "music_pause_command", "music_resume_command", "music_skip_command",
        "music_stop_command", "music_leave_command", "music_loop_command",
    ):
        dependencies[name] = Mock()

    _, _, register = create_menu_handlers(**dependencies)
    views = register()

    assert len(views) == 3
    assert client.add_view.call_count == 3
    assert [item["menu_custom_id"] for item in created] == [
        "yomiage_command_menu_v1", "yomiage_pinned_command_menu_v1"
    ]
    assert created[0]["join"] is created[1]["join"]
    assert created[0]["show_feedback"] is True
    assert created[1]["show_feedback"] is False
    assert created[1]["show_say"] is False
    assert created[0]["radio_listen"] is None


def test_menu_status_and_mix_actions_route_to_supplied_handlers():
    import asyncio
    from unittest.mock import AsyncMock
    from src.voice_views import create_command_menu_view

    async def scenario():
        noop = AsyncMock()
        mix, status, listen, manage, vote = (AsyncMock() for _ in range(5))
        view = create_command_menu_view(
            join=noop, leave=noop, normalize_read_text=noop, ignore_check=noop,
            schedule_play_text=noop, music_menu=noop, timer=noop,
            personal_settings=noop, settings=noop, help_callback=noop,
            music_mix_join=mix, status=status, radio_listen=listen,
            radio_manage=manage, vote=vote,
        )
        values = {option.value for option in view.menu_select.options}
        assert {"music_mix_join", "status", "radio_listen", "radio_manage", "vote"} <= values
        interaction = object()
        for action, handler in (
            ("music_mix_join", mix), ("status", status),
            ("radio_listen", listen), ("radio_manage", manage), ("vote", vote),
        ):
            await view.menu_select.run_action(interaction, action)
            handler.assert_awaited_once_with(interaction)

    asyncio.run(scenario())


def test_radio_shortcuts_route_buttons_and_select_to_same_handlers():
    import asyncio
    from unittest.mock import AsyncMock
    from src.voice_views import create_command_menu_view

    async def scenario():
        noop = AsyncMock()
        start, listen = AsyncMock(), AsyncMock()
        view = create_command_menu_view(
            join=noop, leave=noop, normalize_read_text=noop, ignore_check=noop,
            schedule_play_text=noop, music_menu=noop, timer=noop,
            personal_settings=noop, settings=noop, help_callback=noop,
            radio_start=start, radio_listen=listen,
        )
        values = {option.value for option in view.menu_select.options}
        assert {"radio_start", "radio_listen"} <= values
        assert view.is_persistent()
        interaction = object()
        for action, handler in (("radio_start", start), ("radio_listen", listen)):
            button = next(child for child in view.children if child.custom_id.endswith(":" + action))
            await button.callback(interaction)
            await view.menu_select.run_action(interaction, action)
            assert handler.await_count == 2

    asyncio.run(scenario())
