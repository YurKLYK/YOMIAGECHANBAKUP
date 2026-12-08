from src.i18n import ui, ui_join, ui_send, locale_context
import time

import discord
from discord import app_commands

from src import timer_utils


def create_timer_handler(database):

    @locale_context
    async def timer_command(
        interaction: discord.Interaction,
        duration: str | None = None,
        label: str | None = None,
        cancel: int | None = None,
    ):
        if interaction.guild is None:
            await ui_send(interaction.response.send_message, ui('ui.9c47c580cdab'), ephemeral=True)
            return
        if cancel is not None:
            if database.delete_timer(cancel, interaction.guild.id, interaction.user.id):
                await ui_send(interaction.response.send_message, ui('ui.72762e4c53f4', v0=cancel), ephemeral=True)
            else:
                await ui_send(interaction.response.send_message, ui('ui.c32dcd100b42'), ephemeral=True)
            return
        if duration is None:
            timers = database.list_timers(interaction.guild.id, interaction.user.id)
            if not timers:
                await ui_send(interaction.response.send_message, ui('ui.55daa33c7566'), ephemeral=True)
                return
            lines = [
                ui('ui.5f3826cc2328', v0=item['id'], v1=item['label'], v2=item['expires_at'])
                for item in timers
            ]
            await ui_send(interaction.response.send_message, ui('ui.7954930c13f9') + ui_join("\n", lines), ephemeral=True)
            return
        try:
            seconds = timer_utils.parse_timer_duration(duration)
        except ValueError as error:
            await ui_send(interaction.response.send_message, str(error), ephemeral=True)
            return
        label = (label or ui('ui.89c25303ace0')).strip()
        if not label or len(label) > 50:
            await ui_send(interaction.response.send_message, ui('ui.a108d1fbb667'), ephemeral=True)
            return
        if len(database.list_timers(interaction.guild.id, interaction.user.id)) >= 10:
            await ui_send(interaction.response.send_message, ui('ui.f3f71063297e'), ephemeral=True)
            return
        expires_at = int(time.time()) + seconds
        timer_id = database.create_timer(
            interaction.guild.id,
            interaction.user.id,
            interaction.channel_id,
            label,
            expires_at,
        )
        await ui_send(interaction.response.send_message, ui('ui.e99e69a4da64', v0=timer_id, v1=label, v2=expires_at), ephemeral=True)
    return timer_command


def register_timer_command(tree: app_commands.CommandTree, database) -> None:
    timer_handler = create_timer_handler(database)

    @tree.command(name="timer", description=ui('ui.647189cdc326'))
    @app_commands.describe(
        duration=ui('ui.2bbdde5abf5d'),
        label=ui('ui.7789b998aec5'),
        cancel=ui('ui.5b12f303c8af'),
    )
    @locale_context
    async def timer_command(
        interaction: discord.Interaction,
        duration: str | None = None,
        label: str | None = None,
        cancel: int | None = None,
    ):
        await timer_handler(interaction, duration, label, cancel)
