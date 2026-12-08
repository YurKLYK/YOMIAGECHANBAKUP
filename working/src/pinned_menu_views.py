"""Persistent entry point for a server's dedicated reading-menu channel."""
from src.i18n import ui, locale_context
from src.custom_emojis import render as ui_emoji

import discord


class PinnedReadingMenuView(discord.ui.View):
    def __init__(self, open_menu):
        super().__init__(timeout=None)
        self.open_menu = open_menu

    @discord.ui.button(
        label=ui('ui.e6037162e7cf'),
        emoji=ui_emoji("🔊"),
        style=discord.ButtonStyle.primary,
        custom_id="pinned_reading_menu_open",
    )
    @locale_context
    async def open_reading_menu(self, interaction, _button):
        await self.open_menu(interaction)
