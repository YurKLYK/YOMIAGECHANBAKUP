from src.i18n import ui, locale_context
import discord
from discord import app_commands


def register_entry_commands(
    tree: app_commands.CommandTree,
    menu_command,
    setting_command,
    personal_settings_command=None,
    vote_command=None,
) -> None:

    @tree.command(name="menu", description=ui('ui.d926c2be5497'))
    @locale_context
    async def menu_entry(interaction: discord.Interaction):
        await menu_command(interaction)

    @tree.command(name="setting", description=ui('ui.f500a901a7b9'))
    @locale_context
    async def setting_entry(interaction: discord.Interaction):
        await setting_command(interaction)

    if personal_settings_command is not None:
        @tree.command(name="personal", description=ui('ui.8df4c1d4fc10'))
        @locale_context
        async def personal_entry(interaction: discord.Interaction):
            await personal_settings_command(interaction)

    if vote_command is not None:
        @tree.command(name="vote", description=ui('ui.90405a06e022'))
        @locale_context
        async def vote_entry(interaction: discord.Interaction):
            await vote_command(interaction)
