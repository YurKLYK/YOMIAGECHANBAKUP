from src.i18n import ui, ui_send, locale_context
from src.custom_emojis import render as ui_emoji
import sys

import discord

from src.rate_limiter import SlidingWindowLimiter


LOOP_MODE_LABELS = {
    "off": ui('ui.17b500293e98'),
    "track": ui('ui.32f3d22f1c2a'),
    "queue": ui('ui.ea557c7fba00'),
    "seamless": "BGMore 自動ループ",
}

_legacy_public_action_rate = SlidingWindowLimiter(
    window_seconds=10,
    limits={"user": 3, "guild": 10},
)


@locale_context
async def _cycle_runtime_loop(interaction: discord.Interaction) -> None:
    """Handle loop mode when an older music service is still running.

    ``!ysync`` can reload this view without recreating the closures built in
    ``main.py``.  Looking up the shared player registry keeps the new menu
    usable immediately, while a normal startup continues to use the explicit
    callback supplied by ``music_service``.
    """

    guild = interaction.guild
    voice = guild.voice_client if guild is not None else None
    permissions = getattr(interaction.user, "guild_permissions", None)
    is_admin = bool(permissions and permissions.administrator)
    user_voice = getattr(interaction.user, "voice", None)
    same_voice_channel = bool(
        voice is not None
        and user_voice is not None
        and user_voice.channel is not None
        and voice.channel is not None
        and user_voice.channel.id == voice.channel.id
    )
    if guild is None or not (is_admin or same_voice_channel):
        await ui_send(interaction.response.send_message, ui('ui.19ad26ec84e2'), ephemeral=True)
        return

    if not _legacy_public_action_rate.allow(
        interaction.user.id, guild.id
    ):
        await ui_send(interaction.response.send_message, ui('ui.16059f648ea2'), ephemeral=True)
        return

    runtime = sys.modules.get("__main__")
    players = getattr(runtime, "music_players", {}) if runtime is not None else {}
    player = players.get(guild.id)
    if player is None:
        await ui_send(interaction.response.send_message, ui('ui.52a042754b5e'), ephemeral=True)
        return

    mode = player.cycle_loop_mode()
    await ui_send(interaction.response.send_message, ui('ui.a96c1b212093', v0=LOOP_MODE_LABELS.get(mode, ui('ui.17b500293e98'))))


def create_music_view(
    join,
    mix_join,
    mix_settings,
    get_mix_settings,
    play,
    queue,
    pause,
    resume,
    skip,
    stop,
    leave,
    show_mix_settings=True,
    *,
    loop=None,
    seamless=None,
    quality=None,
    ambient_menu=None,
    set_search_count=None,
    get_search_count=None,
    menu_custom_id="yomiage_music_menu_v1",
) -> discord.ui.View:

    class MusicPlayModal(discord.ui.Modal, title=ui('ui.6cc0f63e28ea')):
        query = discord.ui.TextInput(
            label=ui('ui.98fa1e96d351'),
            placeholder=ui('ui.eadbe19f2a0a'),
            max_length=1000,
        )

        @locale_context
        async def on_submit(self, interaction: discord.Interaction):
            await play(interaction, str(self.query.value).strip())

    class ModeStartModal(discord.ui.Modal):
        def __init__(self, mixing):
            super().__init__(title=ui('ui.0834b722bfb9') if mixing else ui('ui.7310674d7d84'))
            self.mixing = mixing
            self.query = discord.ui.TextInput(
                label=ui('ui.9ee053b6cdcc'),
                placeholder=ui('ui.2867d65d691b'),
                required=False, max_length=1000,
            )
            self.add_item(self.query)

        @locale_context
        async def on_submit(self, interaction: discord.Interaction):
            callback = mix_join if self.mixing else join
            query = str(self.query.value).strip()
            if query:
                await callback(interaction, query=query)
            else:
                await callback(interaction)

    class MixSettingsModal(discord.ui.Modal, title=ui('ui.489236d7d4ff')):
        def __init__(self, settings):
            super().__init__()
            self.music_volume = discord.ui.TextInput(
                label=ui('ui.32c79fd48d50'),
                placeholder=ui('ui.7b310fa7744e'),
                default=str(round(settings["music_volume"] * 100)),
            )
            self.speech_volume = discord.ui.TextInput(
                label=ui('ui.b3b359a9688e'),
                default=str(round(settings["speech_volume"] * 100)),
            )
            self.ducking_volume = discord.ui.TextInput(
                label=ui('ui.cda20f4e5f18'),
                default=str(round(settings["ducking_volume"] * 100)),
            )
            self.add_item(self.music_volume)
            self.add_item(self.speech_volume)
            self.add_item(self.ducking_volume)

        @locale_context
        async def on_submit(self, interaction: discord.Interaction):
            try:
                values = tuple(
                    int(str(value.value).strip())
                    for value in (self.music_volume, self.speech_volume, self.ducking_volume)
                )
            except ValueError:
                await ui_send(interaction.response.send_message, ui('ui.82387e3c9ebc'), ephemeral=True)
                return
            await mix_settings(interaction, *values)

    class SearchCountModal(discord.ui.Modal, title=ui('ui.d49278d4cf82')):
        def __init__(self, count):
            super().__init__()
            self.count = discord.ui.TextInput(
                label=ui('ui.285659140342'),
                default=str(count),
                max_length=2,
            )
            self.add_item(self.count)

        @locale_context
        async def on_submit(self, interaction: discord.Interaction):
            try:
                count = int(str(self.count.value).strip())
            except ValueError:
                await ui_send(interaction.response.send_message, ui('ui.691cfb948a2c'), ephemeral=True)
                return
            await set_search_count(interaction, count)

    class MusicSelect(discord.ui.Select):
        def __init__(self):
            super().__init__(
                placeholder=ui('ui.8b2175e8fff9'),
                min_values=1,
                max_values=1,
                custom_id=menu_custom_id,
                options=[
                    discord.SelectOption(label=ui('ui.452a54c92100'), value="join", emoji=ui_emoji("🔊"), description=ui('ui.df68836a4b3e')),
                    discord.SelectOption(
                        label=ui('ui.c8ac161d7aa7'),
                        value="mix",
                        emoji=ui_emoji("🎚️"),
                        description=ui('ui.7de2e40c1c30'),
                    ),
                    discord.SelectOption(label=ui('ui.4e881358565a'), value="play", emoji=ui_emoji("▶️"), description=ui('ui.c88a98841fd7')),
                    discord.SelectOption(label=ui('ui.49ba36a21a85'), value="queue", emoji=ui_emoji("📋")),
                    discord.SelectOption(label=ui('ui.21941967f1cf'), value="pause", emoji=ui_emoji("⏸️")),
                    discord.SelectOption(label=ui('ui.cde3eb972d17'), value="resume", emoji=ui_emoji("▶️")),
                    discord.SelectOption(label=ui('ui.a91a8a6ac7ce'), value="skip", emoji=ui_emoji("⏭️")),
                    discord.SelectOption(
                        label=ui('ui.900d34d533d2'),
                        value="loop",
                        emoji=ui_emoji("🔁"),
                        description=ui('ui.3a5aa5507ae2'),
                    ),
                    *([discord.SelectOption(label="BGMore 自動ループ", value="seamless",
                                           emoji=ui_emoji("✨"),
                                           description="YouTube曲の繰り返し区間を検出して再生")]
                      if seamless is not None else []),
                    *([discord.SelectOption(label="環境音", value="ambient", emoji=ui_emoji("🎧"))]
                      if ambient_menu is not None else []),
                    *([discord.SelectOption(label="音質を変更", value="quality", emoji=ui_emoji("🎚️"),
                                           description="高音質 → ラジオ → レトロ")] if quality is not None else []),
                    discord.SelectOption(label=ui('ui.b52ba912a518'), value="stop", emoji=ui_emoji("⏹️"), description=ui('ui.272a9b25496a')),
                    discord.SelectOption(label=ui('ui.cf43cc8f62a1'), value="leave", emoji=ui_emoji("🚪")),
                ],
            )
            if show_mix_settings:
                self.add_option(
                    label=ui('ui.7a2b2b62da6b'),
                    value="mix_settings",
                    emoji=ui_emoji("⚙️"),
                    description=ui('ui.7d6c1feddcde'),
                )
            if set_search_count is not None and get_search_count is not None:
                self.add_option(
                    label=ui('ui.77ac6b4e91a5'),
                    value="search_count",
                    emoji=ui_emoji("🔎"),
                    description=ui('ui.1227187f6e48'),
                )

        @locale_context
        async def callback(self, interaction: discord.Interaction):
            await self.run_action(interaction, self.values[0])

        @locale_context
        async def run_action(self, interaction: discord.Interaction, action: str):
            if action == "join_now":
                await join(interaction)
            elif action == "mix_now":
                await mix_join(interaction)
            elif action == "join":
                await ui_send(interaction.response.send_modal, ModeStartModal(False))
            elif action == "mix":
                await ui_send(interaction.response.send_modal, ModeStartModal(True))
            elif action == "mix_settings":
                if interaction.guild is None:
                    await ui_send(interaction.response.send_message, ui('ui.d017eaa4b7ac'), ephemeral=True)
                    return
                if not interaction.user.guild_permissions.administrator:
                    await ui_send(interaction.response.send_message, ui('ui.cfe0eb2a80f9'), ephemeral=True)
                    return
                settings = get_mix_settings(interaction.guild.id)
                await ui_send(interaction.response.send_modal, MixSettingsModal(settings))
            elif action == "search_count":
                if interaction.guild is None:
                    await ui_send(interaction.response.send_message, ui('ui.d017eaa4b7ac'), ephemeral=True)
                    return
                if not interaction.user.guild_permissions.administrator:
                    await ui_send(interaction.response.send_message, ui('ui.cfe0eb2a80f9'), ephemeral=True)
                    return
                await ui_send(interaction.response.send_modal, SearchCountModal(get_search_count(interaction.guild.id)))
            elif action == "play":
                await ui_send(interaction.response.send_modal, MusicPlayModal())
            elif action == "queue":
                await queue(interaction)
            elif action == "pause":
                await pause(interaction)
            elif action == "resume":
                await resume(interaction)
            elif action == "skip":
                await skip(interaction)
            elif action == "loop":
                await (loop or _cycle_runtime_loop)(interaction)
            elif action == "seamless" and seamless is not None:
                await seamless(interaction)
            elif action == "ambient" and ambient_menu is not None:
                await ambient_menu(interaction)
            elif action == "quality" and quality is not None:
                await quality(interaction)
            elif action == "stop":
                await stop(interaction)
            elif action == "leave":
                await leave(interaction)

    class MusicMenuView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)
            self.music_select = MusicSelect()
            self.message = None
            self.add_item(self.music_select)
            controls = (
                ("join_now", None, "🎵", discord.ButtonStyle.secondary, 1),
                ("mix_now", "読み上げと同時再生", "🎚️", discord.ButtonStyle.primary, 1),
                ("play", None, "➕", discord.ButtonStyle.success, 1),
                ("queue", None, "📋", discord.ButtonStyle.secondary, 2),
                ("pause", None, "⏸️", discord.ButtonStyle.secondary, 2),
                ("resume", None, "▶️", discord.ButtonStyle.secondary, 2),
                ("skip", None, "⏭️", discord.ButtonStyle.primary, 2),
                ("loop", None, "🔁", discord.ButtonStyle.secondary, 2),
                ("stop", None, "⏹️", discord.ButtonStyle.danger, 3),
                ("leave", None, "🚪", discord.ButtonStyle.secondary, 3),
            )
            if show_mix_settings:
                controls += (("mix_settings", None, "🔊", discord.ButtonStyle.secondary, 3),)
            if set_search_count is not None and get_search_count is not None:
                controls += (("search_count", None, "🔎", discord.ButtonStyle.secondary, 3),)
            if seamless is not None:
                controls += (("seamless", "BGMore 自動ループ", "✨", discord.ButtonStyle.secondary, 4),)
            if quality is not None:
                controls += (("quality", "音質変更", "🎚️", discord.ButtonStyle.secondary, 4),)
            if ambient_menu is not None:
                controls += (("ambient", "環境音", "🎧", discord.ButtonStyle.secondary, 4),)
            for action, label, emoji, style, row in controls:
                custom_id = (
                    ui('ui.2281efa9a1da', v0=menu_custom_id) if action == "mix_settings"
                    else ui('ui.74cc5214f1b5', v0=menu_custom_id, v1=action)
                )
                button = discord.ui.Button(label=label, emoji=ui_emoji(emoji), style=style,
                    row=row, custom_id=custom_id)

                @locale_context
                async def on_click(interaction, selected=action):
                    await self.music_select.run_action(interaction, selected)

                button.callback = on_click
                self.add_item(button)

    return MusicMenuView()
