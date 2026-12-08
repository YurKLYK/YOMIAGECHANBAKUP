import asyncio
import unittest
from types import SimpleNamespace

import discord
from discord import app_commands

from src.entry_commands import register_entry_commands
from src.server_audio_commands import register_server_audio_commands
from src.settings_views import create_settings_view
from src.pinned_menu_service import PinnedReadingMenuView, PinnedMenuOnboardingView
from src.voice_views import create_command_menu_view


async def noop(*_args, **_kwargs):
    pass


class MenuViewTest(unittest.TestCase):
    def test_shortcuts_route_to_existing_operations(self):
        calls = []

        async def join(*args):
            calls.append("join")

        async def music(*args):
            calls.append("music")

        async def leave(*args):
            calls.append("leave")

        view = create_command_menu_view(
            join=join, leave=leave, music_menu=music,
            normalize_read_text=lambda text, *args: text,
            ignore_check=lambda text: False, schedule_play_text=lambda *args, **kwargs: True,
            timer=noop, personal_settings=noop, settings=noop, help_callback=noop,
            confirm_reading_switch=False,
        )
        buttons = [item for item in view.children if isinstance(item, discord.ui.Button)]
        self.assertEqual(len(buttons), 3)
        for button in buttons:
            asyncio.run(button.callback(SimpleNamespace(guild=None)))
        self.assertEqual(calls, ["join", "music", "leave"])
        self.assertTrue(view.is_persistent())

    def test_main_menu_contains_everyday_operations(self):
        view = create_command_menu_view(
            join=noop,
            leave=noop,
            normalize_read_text=lambda text, _guild: text,
            ignore_check=lambda _text: False,
            schedule_play_text=lambda *_args, **_kwargs: True,
            music_menu=noop,
            timer=noop,
            personal_settings=noop,
            settings=noop,
            help_callback=noop,
            feedback=noop,
            show_feedback=True,
        )
        values = {option.value for option in view.children[0].options}
        self.assertTrue(
            {
                "join",
                "say",
                "music",
                "timer",
                "personal_settings",
                "feedback",
                "leave",
            }.issubset(values)
        )
        self.assertEqual(len(values), 9)
        self.assertTrue({"music_play", "music_pause", "music_skip"}.isdisjoint(values))
        self.assertNotIn("settings", values)
        self.assertIsNone(view.timeout)
        self.assertEqual(view.children[0].custom_id, "yomiage_command_menu_v1")

    def test_admin_menu_contains_server_settings(self):
        view = create_command_menu_view(
            join=noop,
            leave=noop,
            normalize_read_text=lambda text, _guild: text,
            ignore_check=lambda _text: False,
            schedule_play_text=lambda *_args, **_kwargs: True,
            music_menu=noop,
            timer=noop,
            personal_settings=noop,
            settings=noop,
            help_callback=noop,
            show_settings=True,
        )
        values = {option.value for option in view.children[0].options}
        self.assertIn("settings", values)

    def test_pinned_menu_excludes_settings(self):
        view = create_command_menu_view(
            join=noop,
            leave=noop,
            normalize_read_text=lambda text, _guild: text,
            ignore_check=lambda _text: False,
            schedule_play_text=lambda *_args, **_kwargs: True,
            music_menu=noop,
            timer=noop,
            personal_settings=noop,
            settings=noop,
            help_callback=noop,
            show_personal_settings=False,
            show_say=False,
        )
        values = {option.value for option in view.children[0].options}
        self.assertNotIn("personal_settings", values)
        self.assertNotIn("settings", values)
        self.assertNotIn("say", values)
        self.assertNotIn("feedback", values)

    def test_reading_switch_explains_that_music_will_stop(self):
        view = create_command_menu_view(
            join=noop,
            leave=noop,
            normalize_read_text=lambda text, _guild: text,
            ignore_check=lambda _text: False,
            schedule_play_text=lambda *_args, **_kwargs: True,
            music_menu=noop,
            timer=noop,
            personal_settings=noop,
            settings=noop,
            help_callback=noop,
            confirm_reading_switch=True,
        )
        option = next(
            option for option in view.children[0].options if option.value == "join"
        )
        self.assertEqual(option.label, "読み上げモードへ切り替え")
        self.assertIn("音楽を停止", option.description)

    def test_settings_menu_contains_mix_volume(self):
        view = create_settings_view(object(), [], noop)
        values = {option.value for option in view.children[0].options}
        self.assertIn("mix", values)
        self.assertIn("eew", values)
        self.assertIn("tts_engine", values)
        self.assertIn("pinned_menu", values)
        self.assertIn("audio", values)
        self.assertIn("notifications", values)
        self.assertIn("ccfolia", values)
        links = [item.url for item in view.children if isinstance(item, discord.ui.Button)]
        self.assertIn("https://yomiagechan.party/dashboard/", links)

    def test_pinned_reading_menu_is_persistent(self):
        view = PinnedReadingMenuView(noop)
        self.assertIsNone(view.timeout)
        self.assertEqual(view.children[0].custom_id, "pinned_reading_menu_open")

    def test_onboarding_requires_admin_and_opens_setup(self):
        calls = []

        async def open_setup(interaction):
            calls.append(interaction)

        async def scenario():
            view = PinnedMenuOnboardingView(open_setup)
            self.assertTrue(view.is_persistent())
            messages = []

            async def send_message(*args, **kwargs):
                messages.append((args, kwargs))

            guest = SimpleNamespace(guild=SimpleNamespace(id=1),
                user=SimpleNamespace(guild_permissions=SimpleNamespace(administrator=False)),
                response=SimpleNamespace(send_message=send_message))
            await view.setup.callback(guest)
            self.assertEqual(calls, [])
            self.assertTrue(messages[0][1]['ephemeral'])
            admin = SimpleNamespace(guild=SimpleNamespace(id=1),
                user=SimpleNamespace(guild_permissions=SimpleNamespace(administrator=True)),
                response=SimpleNamespace(send_message=send_message))
            await view.setup.callback(admin)
            self.assertEqual(calls, [admin])

        asyncio.run(scenario())

    def test_settings_menu_rejects_non_admin(self):
        view = create_settings_view(object(), [], noop)
        messages = []

        async def send_message(message, **kwargs):
            messages.append((message, kwargs))

        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            user=SimpleNamespace(
                guild_permissions=SimpleNamespace(administrator=False)
            ),
            response=SimpleNamespace(send_message=send_message),
        )

        self.assertFalse(asyncio.run(view.interaction_check(interaction)))
        self.assertEqual(
            messages,
            [("サーバー管理者だけが変更できます。", {"ephemeral": True})],
        )

    def test_menu_and_setting_entries_are_registered(self):
        client = discord.Client(intents=discord.Intents.none())
        tree = app_commands.CommandTree(client)
        register_entry_commands(tree, noop, noop)
        self.assertEqual(
            [command.name for command in tree.get_commands()], ["menu", "setting"]
        )
        setting = tree.get_command("setting")
        self.assertIsNone(setting.default_permissions)

    def test_personal_entry_is_registered_when_callback_is_supplied(self):
        client = discord.Client(intents=discord.Intents.none())
        tree = app_commands.CommandTree(client)
        register_entry_commands(tree, noop, noop, noop)
        self.assertEqual(
            [command.name for command in tree.get_commands()],
            ["menu", "setting", "personal"],
        )

    def test_vote_entry_is_registered_when_callback_is_supplied(self):
        client = discord.Client(intents=discord.Intents.none())
        tree = app_commands.CommandTree(client)
        register_entry_commands(tree, noop, noop, None, noop)
        self.assertEqual(
            [command.name for command in tree.get_commands()],
            ["menu", "setting", "vote"],
        )

    def test_audio_settings_are_one_admin_only_group(self):
        client = discord.Client(intents=discord.Intents.none())
        tree = app_commands.CommandTree(client)
        group = register_server_audio_commands(
            tree, object(), object(), object(), noop
        )

        self.assertEqual(group.name, "audio")
        self.assertTrue(group.default_permissions.administrator)
        self.assertEqual(
            {command.name for command in group.commands}, {"trigger", "chime"}
        )
        trigger = group.get_command("trigger")
        chime = group.get_command("chime")
        self.assertEqual({command.name for command in trigger.commands}, {"add", "list", "remove"})
        self.assertEqual(
            {command.name for command in chime.commands},
            {"add", "list", "remove", "enabled"},
        )


if __name__ == "__main__":
    unittest.main()
