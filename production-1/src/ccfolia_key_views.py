"""Persistent, administrator-only CCFOLIA credential controls."""
from src.i18n import ui, ui_send, locale_context
from src.custom_emojis import render as ui_emoji

import asyncio
import logging

import discord

logger = logging.getLogger(__name__)


class CCFoliaKeyView(discord.ui.View):
    def __init__(self, database, *, timeout=None):
        super().__init__(timeout=timeout)
        self.database = database

    @locale_context
    async def interaction_check(self, interaction):
        if interaction.guild is not None and interaction.user.guild_permissions.administrator:
            return True
        await ui_send(interaction.response.send_message, ui('ui.780334a8266d'), ephemeral=True)
        return False

    @locale_context
    async def change_key(self, interaction, action):
        # 一時的な設定ビューからも呼ばれるため、callback 内でも権限を確認する。
        if not await self.interaction_check(interaction):
            return
        await ui_send(interaction.response.defer, ephemeral=True, thinking=True)
        logger.info("CCFOLIA key operation started: guild=%s action=%s", interaction.guild.id, action)
        try:
            if action == "revoke":
                await asyncio.to_thread(
                    self.database.update_ccfolia_settings, interaction.guild.id, revoke=True
                )
                message = ui('ui.6688e742af75')
            else:
                key = await asyncio.to_thread(
                    self.database.issue_ccfolia_key, interaction.guild.id,
                    rotate=action == "rotate", owner_user_id=interaction.user.id,
                )
                message = (
                    (ui('ui.1e94c87e6738') if action == "rotate" else "")
                    + ui('ui.5e4d162aa901')
                    + ui('ui.65f95b1afd61')
                    + ui('ui.6f7314c787c2', v0=key)
                )
        except ValueError:
            await ui_send(interaction.edit_original_response, content=ui('ui.b8c519fc23ff'))
            return
        except Exception:
            logger.exception("CCFOLIA key operation failed: guild=%s action=%s", interaction.guild.id, action)
            await ui_send(interaction.edit_original_response, content=ui('ui.c20b61fa196a'))
            return
        try:
            await ui_send(interaction.edit_original_response, content=message, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.exception("CCFOLIA key delivery failed: guild=%s action=%s", interaction.guild.id, action)
            raise
        logger.info("CCFOLIA key operation completed: guild=%s action=%s", interaction.guild.id, action)

    @discord.ui.button(label=ui('ui.a8cc6185b463'), emoji=ui_emoji("🔑"), style=discord.ButtonStyle.primary,
                       row=3, custom_id="yomiage_ccfolia_key_issue_v1")
    @locale_context
    async def issue_key(self, interaction, _button):
        await self.change_key(interaction, "issue")

    @discord.ui.button(label=ui('ui.92474ce8ec1a'), style=discord.ButtonStyle.secondary,
                       row=3, custom_id="yomiage_ccfolia_key_rotate_v1")
    @locale_context
    async def rotate_key(self, interaction, _button):
        await self.change_key(interaction, "rotate")

    @discord.ui.button(label=ui('ui.904402294b9c'), style=discord.ButtonStyle.danger,
                       row=3, custom_id="yomiage_ccfolia_key_revoke_v1")
    @locale_context
    async def revoke_key(self, interaction, _button):
        await self.change_key(interaction, "revoke")
