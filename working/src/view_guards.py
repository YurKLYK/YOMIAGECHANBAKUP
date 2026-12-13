"""Shared ``interaction_check`` guards for Discord UI views.

Each helper returns ``True`` when the interaction may proceed.  Otherwise it
sends the given ephemeral rejection message and returns ``False``, matching
the behaviour the views previously implemented inline.
"""


async def check_bot_admin(interaction, is_bot_admin, message: str) -> bool:
    """Allow only bot administrators."""
    if not is_bot_admin(interaction.user):
        await interaction.response.send_message(message, ephemeral=True)
        return False
    return True


async def check_bot_admin_owner(interaction, is_bot_admin, owner_id, message: str) -> bool:
    """Allow only the bot administrator who opened the view."""
    if not is_bot_admin(interaction.user) or interaction.user.id != owner_id:
        await interaction.response.send_message(message, ephemeral=True)
        return False
    return True


async def check_owner(interaction, owner_id, message: str) -> bool:
    """Allow only the user who opened the view."""
    if interaction.user.id == owner_id:
        return True
    await interaction.response.send_message(message, ephemeral=True)
    return False


async def check_requester_in_guild(interaction, requester_id, guild_id, message: str) -> bool:
    """Allow only the requesting user, in the guild the view was opened in."""
    if (
        interaction.guild is not None
        and interaction.guild.id == guild_id
        and interaction.user.id == requester_id
    ):
        return True
    await interaction.response.send_message(message, ephemeral=True)
    return False
