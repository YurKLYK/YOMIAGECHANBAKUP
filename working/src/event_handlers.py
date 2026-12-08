import discord
from discord import app_commands


def register_event_handlers(
    client: discord.Client,
    tree: app_commands.CommandTree,
    on_ready,
    on_voice_state_update,
    on_message,
    on_app_command_error,
    on_error,
) -> None:
    client.event(on_ready)
    client.event(on_voice_state_update)
    client.event(on_message)
    client.event(on_error)
    tree.error(on_app_command_error)
