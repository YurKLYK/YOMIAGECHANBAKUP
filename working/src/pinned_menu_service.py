"""Create and maintain an optional dedicated reading-menu channel."""
from src.i18n import ui, ui_send, locale_context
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


class PinnedMenuOnboardingView(discord.ui.View):
    """Persistent invitation to configure a shared reading panel after joining."""

    def __init__(self, open_setup):
        super().__init__(timeout=None)
        self.open_setup = open_setup

    @discord.ui.button(label="常設パネルを設置", emoji=ui_emoji("📌"),
                       style=discord.ButtonStyle.primary, custom_id="pinned_menu_onboarding_setup_v1")
    async def setup(self, interaction, _button):
        if interaction.guild is None or not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("この設定はサーバー管理者のみ変更できます。", ephemeral=True)
            return
        await self.open_setup(interaction)

    @discord.ui.button(label="今はしない", style=discord.ButtonStyle.secondary,
                       custom_id="pinned_menu_onboarding_skip_v1")
    async def skip(self, interaction, _button):
        if interaction.guild is None or not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("この設定はサーバー管理者のみ変更できます。", ephemeral=True)
            return
        await interaction.response.edit_message(
            content="常設パネルはいつでも `/setting` →「常設メニュー」から設置できます。",
            view=None,
        )


async def offer_pinned_menu(guild, view):
    """Ask in a writable channel once when the bot joins a guild."""
    me = guild.me
    if me is None:
        return False
    candidates = [guild.system_channel, *guild.text_channels]
    for channel in dict.fromkeys(channel for channel in candidates if channel is not None):
        permissions = channel.permissions_for(me)
        if permissions.view_channel and permissions.send_messages:
            try:
                await channel.send(
                    "導入ありがとうございます。みんなが使える読み上げ操作パネルを常設しますか？"
                    " 設置先のカテゴリを選べます。",
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return True
            except (discord.Forbidden, discord.HTTPException):
                continue
    return False


@locale_context
async def configure_pinned_menu(interaction, database, open_menu, category_id, channel_name, panel_view=None):
    guild = interaction.guild
    if guild is None or not interaction.user.guild_permissions.administrator:
        raise ValueError(ui('ui.5e959fc62645'))
    name = str(channel_name).strip()
    if not 1 <= len(name) <= 100 or any(character in name for character in "\r\n"):
        raise ValueError(ui('ui.eaba0ab6071c'))
    category = guild.get_channel(int(category_id))
    if not isinstance(category, discord.CategoryChannel):
        raise ValueError(ui('ui.cce51d0806c5'))
    me = guild.me
    if me is None or not guild.me.guild_permissions.manage_channels:
        raise ValueError(ui('ui.92850bb441fc'))
    existing = database.get_guild_pinned_menu(guild.id)
    channel = guild.get_channel(existing["channel_id"]) if existing else None
    if isinstance(channel, discord.TextChannel):
        await ui_send(channel.edit, name=name, category=category, reason=ui('ui.9bab4a5626bf'))
    else:
        channel = await guild.create_text_channel(name, category=category, reason=ui('ui.d70054bd4917'))
    if not channel.permissions_for(me).send_messages:
        raise ValueError(
            ui('ui.f8ee6c16b800')
        )
    message = None
    if existing and existing["channel_id"] == channel.id:
        try:
            message = await channel.fetch_message(existing["message_id"])
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            message = None
    embed = discord.Embed(
        title=ui('ui.301694052896'),
        description=ui('ui.2f2dcfc6d74b'),
        color=0x45D987,
    )
    view = panel_view if panel_view is not None else PinnedReadingMenuView(open_menu)
    if message is None:
        message = await ui_send(channel.send, embed=embed, view=view)
        if channel.permissions_for(me).manage_messages:
            try:
                await message.pin(reason=ui('ui.a939bd44e511'))
            except discord.HTTPException:
                pass
    else:
        await ui_send(message.edit, embed=embed, view=view)
    database.set_guild_pinned_menu(guild.id, category.id, channel.id, message.id, name)
    return ui('ui.c3d34300a767', v0=category.name, v1=channel.mention)
