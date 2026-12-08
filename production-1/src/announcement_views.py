from src.i18n import ui, ui_send, locale_context
import discord


def create_announcement_view(database, kind, *, stopped=False):
    """Buttons attached to operation announcements; persistent across restarts."""
    if kind not in {"maintenance", "update"}:
        raise ValueError("unsupported announcement kind")

    @locale_context
    async def require_manager(interaction):
        allowed = bool(
            interaction.guild is not None
            and interaction.user.guild_permissions.manage_guild
        )
        if not allowed:
            await ui_send(interaction.response.send_message, ui('ui.e04758613987'), ephemeral=True)
        return allowed

    class ChannelSelect(discord.ui.ChannelSelect):
        def __init__(self):
            super().__init__(
                placeholder=ui('ui.35885b403976'),
                channel_types=[discord.ChannelType.text],
                min_values=1,
                max_values=1,
                custom_id=ui('ui.1b02dfd31d5b', v0=kind),
            )

        @locale_context
        async def callback(self, interaction):
            if not await require_manager(interaction):
                return
            channel = interaction.guild.get_channel(self.values[0].id)
            me = interaction.guild.me
            permissions = channel.permissions_for(me) if channel and me else None
            if permissions is None or not permissions.send_messages or not permissions.embed_links:
                await ui_send(interaction.response.send_message, ui('ui.cbc96d55c009'), ephemeral=True)
                return
            database.set_guild_announcement_channel(interaction.guild.id, channel.id)
            await ui_send(interaction.response.edit_message, content=ui('ui.a3889b78f5ca', v0=channel.mention), view=None)

    class ChannelSelectView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=300)
            self.add_item(ChannelSelect())

    class AnnouncementView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)
            stop = discord.ui.Button(
                label=ui('ui.d3973d3520c4') if stopped else ui('ui.2763a787b215'),
                style=discord.ButtonStyle.secondary if stopped else discord.ButtonStyle.danger,
                custom_id=ui('ui.5bb2b00ae7d1', v0=kind),
                disabled=stopped,
            )
            stop.callback = self.stop_notifications
            change = discord.ui.Button(
                label=ui('ui.6e0b15963703'),
                style=discord.ButtonStyle.secondary,
                custom_id=ui('ui.2ed1b0dae78b', v0=kind),
            )
            change.callback = self.change_channel
            self.add_item(stop)
            self.add_item(change)

        @locale_context
        async def interaction_check(self, interaction):
            return await require_manager(interaction)

        @locale_context
        async def stop_notifications(self, interaction):
            if kind == "maintenance":
                database.set_guild_maintenance_notifications_enabled(
                    interaction.guild.id, False
                )
                label = ui('ui.2d9bcf725389')
            else:
                database.set_guild_update_notifications_enabled(
                    interaction.guild.id, False
                )
                label = ui('ui.64d0c16854a0')
            await ui_send(interaction.response.edit_message, view=create_announcement_view(database, kind, stopped=True))
            await ui_send(interaction.followup.send, ui('ui.85aeb9fccddb', v0=label), ephemeral=True)

        @locale_context
        async def change_channel(self, interaction):
            await ui_send(interaction.response.send_message, ui('ui.8009a6198b94'), view=ChannelSelectView(), ephemeral=True)

    return AnnouncementView()
