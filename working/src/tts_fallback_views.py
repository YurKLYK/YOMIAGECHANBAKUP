"""Discord controls shown when VOICEVOX synthesis becomes slow."""
from src.i18n import ui, ui_send, locale_context
from src.custom_emojis import render as ui_emoji

import discord


class SlowTTSFallbackView(discord.ui.View):
    def __init__(self, database):
        super().__init__(timeout=None)
        self.database = database

    @locale_context
    async def interaction_check(self, interaction):
        allowed = bool(
            interaction.guild is not None
            and interaction.user.guild_permissions.administrator
        )
        if not allowed:
            await ui_send(interaction.response.send_message, ui('ui.780334a8266d'), ephemeral=True)
        return allowed

    @discord.ui.button(
        label=ui('ui.9633242b19dd'),
        emoji=ui_emoji("⚡"),
        style=discord.ButtonStyle.primary,
        custom_id="slow_tts_switch_lightweight",
    )
    @locale_context
    async def switch_to_lightweight(self, interaction, _button):
        self.database.set_guild_tts_engine(interaction.guild.id, "lightweight")
        await ui_send(interaction.response.edit_message, content=ui('ui.930df20f9b74'), embed=None, view=None)
        self.stop()

    @discord.ui.button(
        label=ui('ui.f014bed33221'),
        style=discord.ButtonStyle.secondary,
        custom_id="slow_tts_keep_voicevox",
    )
    @locale_context
    async def keep_voicevox(self, interaction, _button):
        await ui_send(interaction.response.edit_message, content=ui('ui.d4c4bf975467'), embed=None, view=None)
        self.stop()
