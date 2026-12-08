"""User-facing command errors with a log-searchable interaction trace."""

from __future__ import annotations

import uuid
import logging

import discord
from discord import app_commands


def describe_command_error(interaction, error):
    """Return (message, code, trace, reportable_error)."""
    trace = str(getattr(interaction, "id", None) or uuid.uuid4().hex[:16])
    original = getattr(error, "original", error)
    if isinstance(error, app_commands.BotMissingPermissions):
        permissions = "、".join(error.missing_permissions)
        code = "BOT-403"
        message = f"Botに必要な権限がありません（{permissions}）。サーバー管理者へ連絡してください。"
        reportable = original
    elif isinstance(error, app_commands.MissingPermissions):
        code = "USR-403"
        message = "この操作に必要な権限がありません。サーバー管理者に権限を確認してください。"
        reportable = None
    elif isinstance(error, app_commands.CommandOnCooldown):
        code = "USR-429"
        message = f"操作の間隔が短すぎます。{error.retry_after:.1f}秒後に再試行してください。"
        reportable = None
    elif isinstance(error, app_commands.NoPrivateMessage):
        code = "USR-400"
        message = "このコマンドはサーバー内で使ってください。"
        reportable = None
    elif isinstance(error, app_commands.CheckFailure):
        code = "USR-403"
        message = "この操作の利用条件を満たしていません。権限や利用場所を確認してください。"
        reportable = None
    elif isinstance(original, discord.Forbidden):
        code = "BOT-403"
        message = "Botに必要なDiscord権限がありません。サーバー管理者へ連絡してください。"
        reportable = original
    elif isinstance(original, discord.HTTPException):
        code = "BOT-502"
        message = "Discordとの通信でエラーが発生しました。少し待ってから同じ操作を再試行してください。"
        reportable = original
    else:
        code = "BOT-500"
        message = "Bot側で操作を完了できませんでした。`/menu` からもう一度試してください。続く場合は、下の追跡コードを添えてフィードバックから報告してください。"
        reportable = original
    return f"{message}\nエラーコード: {code} / 追跡コード: {trace}", code, trace, reportable


def install_component_error_handlers(reporter):
    """Make unhandled View/Modal failures visible and searchable by trace ID."""
    logger = logging.getLogger(__name__)

    async def report_component(interaction, error):
        message, code, trace, reportable = describe_command_error(interaction, error)
        logger.error("component_error code=%s trace=%s error=%s", code, trace, type(error).__name__, exc_info=(type(error), error, error.__traceback__))
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            logger.warning("component_error_response_failed trace=%s", trace)
        if reportable is not None:
            await reporter.report(
                "component_error", "メニュー操作に失敗しました。",
                error=reportable, guild=interaction.guild, channel=interaction.channel,
                details=f"code={code} trace={trace} user={interaction.user.id}",
            )

    async def view_on_error(self, interaction, error, item):
        await report_component(interaction, error)

    async def modal_on_error(self, interaction, error):
        await report_component(interaction, error)

    discord.ui.View.on_error = view_on_error
    discord.ui.Modal.on_error = modal_on_error
