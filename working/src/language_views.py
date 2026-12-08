"""Independent personal/server language selectors and persistent onboarding."""
import logging

import discord
from discord import app_commands

from src import user_data_db as database
from src.custom_emojis import render as ui_emoji
from src.i18n import (CATALOGS, UIString, locale_context,
                      normalize_locale, translate, ui, ui_send)

logger = logging.getLogger(__name__)


def can_manage_language(interaction):
    permissions = getattr(interaction.user, "guild_permissions", None)
    return bool(interaction.guild and permissions and
                (permissions.manage_guild or permissions.administrator))


async def require_manager(interaction):
    if can_manage_language(interaction):
        return True
    await ui_send(interaction.response.send_message, ui("language.permission"), ephemeral=True)
    return False


def welcome_embed(locale="ja"):
    return discord.Embed(title="🔊 YOMIAGECHAN", description=translate("welcome.body", locale), color=0x45D987)


async def refresh_welcome(guild, *, message=None):
    """Edit the existing welcome message only. Missing messages are harmless."""
    saved = database.get_welcome_message(guild.id)
    try:
        if message is None:
            if not saved:
                return
            channel = guild.get_channel(saved[0])
            if channel is None:
                channel = await guild.fetch_channel(saved[0])
            message = await channel.fetch_message(saved[1])
        locale = database.get_guild_language(guild.id)
        await message.edit(embed=welcome_embed(locale), view=WelcomeLanguageView())
    except discord.HTTPException:
        logger.info("Could not update welcome panel in guild %s", guild.id)


class LanguageSelect(discord.ui.Select):
    def __init__(self, *, personal=False, owner_id=None, guild_id=None, welcome_message=None, on_change=None):
        self.personal = personal
        self.owner_id = owner_id
        self.welcome_message = welcome_message
        self.on_change = on_change
        language_names = {"ja": "日本語", "en": "English"}
        current = (database.get_user_language(owner_id) if personal and owner_id is not None
                   else database.get_guild_language(guild_id) if guild_id is not None else None)
        options = [discord.SelectOption(label=language_names.get(language, language), value=language,
                                        default=current == language)
                   for language in CATALOGS]
        if personal:
            options.insert(0, discord.SelectOption(label=ui("language.follow_server"), value="default",
                                                   default=current == "default"))
        super().__init__(placeholder=ui("language.choose"), options=options,
                         custom_id="yomiage:personal_language:v1" if personal else "yomiage:guild_language:v1")

    @locale_context
    async def callback(self, interaction):
        if self.personal:
            if interaction.user.id != self.owner_id:
                await ui_send(interaction.response.send_message, ui("language.owner"), ephemeral=True)
                return
        elif not await require_manager(interaction):
            return
        language = self.values[0]
        # 保存やネットワーク処理の前に応答する。
        # セレクターを開いた時点の権限を信用せず、送信のたびに再確認する。
        await ui_send(interaction.response.defer, ephemeral=True)
        if self.personal:
            database.set_user_language(interaction.user.id, language)
        else:
            database.set_guild_language(interaction.guild.id, language)
        if self.on_change is not None:
            await self.on_change(interaction)
        else:
            await ui_send(interaction.edit_original_response,
                          content=ui("language.personal_saved" if self.personal else "language.server_saved"),
                          view=LanguageView(personal=self.personal, owner_id=self.owner_id,
                                            guild_id=interaction.guild.id if interaction.guild else None,
                                            welcome_message=self.welcome_message))
        if not self.personal:
            await refresh_welcome(interaction.guild, message=self.welcome_message)


class LanguageView(discord.ui.View):
    def __init__(self, *, personal=False, owner_id=None, guild_id=None, welcome_message=None, on_change=None):
        super().__init__(timeout=600)
        self.add_item(LanguageSelect(personal=personal, owner_id=owner_id,
                                     guild_id=guild_id,
                                     welcome_message=welcome_message, on_change=on_change))


@locale_context
async def open_server_language(interaction, *, welcome_message=None):
    if not await require_manager(interaction):
        return
    await ui_send(interaction.response.send_message, ui("language.server_prompt"),
                  view=LanguageView(guild_id=interaction.guild.id, welcome_message=welcome_message), ephemeral=True)


class WelcomeLanguageView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Language / 言語設定", emoji=ui_emoji("🌐"), custom_id="yomiage:welcome_language:v1",
                       style=discord.ButtonStyle.secondary)
    @locale_context
    async def language(self, interaction, _button):
        await open_server_language(interaction, welcome_message=interaction.message)


class ServerLanguageButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Language / 言語設定", emoji=ui_emoji("🌐"), custom_id="yomiage:menu_language:v1",
                         style=discord.ButtonStyle.secondary, row=2)

    @locale_context
    async def callback(self, interaction):
        await open_server_language(interaction)


async def send_welcome(guild):
    # 初回オンボーディングでは日本語を初期値にする。
    # 再参加時も、保存済みの言語設定はリセットしない。
    created = database.initialize_guild_language(guild.id, "ja")
    candidates = [guild.system_channel, *guild.text_channels]
    seen = set()
    for channel in candidates:
        if channel is None or channel.id in seen:
            continue
        seen.add(channel.id)
        permissions = channel.permissions_for(guild.me)
        if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
            continue
        try:
            message = await channel.send(embed=welcome_embed("ja" if created else database.get_guild_language(guild.id)),
                                         view=WelcomeLanguageView(), allowed_mentions=discord.AllowedMentions.none())
            database.set_welcome_message(guild.id, channel.id, message.id)
            return
        except discord.HTTPException:
            continue
    logger.info("No welcome destination in guild %s; language can be changed with /menu", guild.id)


class CatalogTranslator(app_commands.Translator):
    async def translate(self, string, locale, context):
        # コマンド名は翻訳せず、既存のAPI名を維持する。
        if context.location in {app_commands.TranslationContextLocation.command_name,
                                 app_commands.TranslationContextLocation.group_name,
                                 app_commands.TranslationContextLocation.parameter_name}:
            return None
        language = normalize_locale(locale)
        if isinstance(string.message, UIString):
            from src.i18n import render
            return render(string.message, language)
        key = next((key for key, value in CATALOGS.get("ja", {}).items() if value == string.message), None)
        return translate(key, language) if key else None
