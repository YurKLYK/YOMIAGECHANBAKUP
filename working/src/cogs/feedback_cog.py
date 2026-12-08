"""User feedback tickets with two-way administrator DM replies."""
from src.i18n import ui, ui_join, ui_send, locale_context
from src.custom_emojis import render as ui_emoji

import asyncio
import logging
import re

import discord
from discord import app_commands
from discord.ext import commands

from src import user_data_db
from src.discord_markdown import escape_markdown


logger = logging.getLogger(__name__)
_ARCHIVE_PAGE_SIZE = 10
_STATUS_LABELS = {
    "new": ui('ui.8a5c3497d405'),
    "delivered": ui('ui.8a5c3497d405'),
    "delivery_failed": ui('ui.f3f6420436fa'),
    "replied": ui('ui.17d627a39d62'),
    "reply_failed": ui('ui.e8eef79818e4'),
    "user_replied": ui('ui.44d23894a9e6'),
    "closed": ui('ui.73433665931c'),
}


def _archive_embed(*, closed: bool, page: int) -> discord.Embed:
    total, reports = user_data_db.list_feedback_reports(
        closed=closed, limit=_ARCHIVE_PAGE_SIZE,
        offset=(page - 1) * _ARCHIVE_PAGE_SIZE,
    )
    label = ui('ui.73433665931c') if closed else ui('ui.ba20e1fa4ae1')
    embed = discord.Embed(title=ui('ui.0e14463ea0c0', v0=label), color=0x3159A7)
    if reports:
        embed.description = ui_join("\n", (
            ui('ui.4330fa5fc043', v0=report['report_id'], v1=escape_markdown(str(report['subject'])[:70]), v2=_STATUS_LABELS.get(report['status'], report['status']), v3=report['updated_at'])
            for report in reports
        ))
    else:
        embed.description = ui('ui.0640eed1a369')
    pages = max(1, (total + _ARCHIVE_PAGE_SIZE - 1) // _ARCHIVE_PAGE_SIZE)
    embed.set_footer(
        text=ui('ui.571d96090475', v0=total, v1=page, v2=pages, v3=label)
    )
    return embed


def _report_embed(report: dict) -> discord.Embed:
    report_id = report["report_id"]
    embed = discord.Embed(
        title=ui('ui.ec1e4e2a35f7', v0=report_id, v1=str(report['subject'])[:100]),
        description=str(report["details"])[:1500],
        color=0x3159A7,
    )
    embed.add_field(name=ui('ui.165587692443'), value=str(report["category"])[:40], inline=True)
    embed.add_field(
        name=ui('ui.74785537a079'), value=_STATUS_LABELS.get(report["status"], report["status"]),
        inline=True,
    )
    embed.add_field(
        name=ui('ui.9032dace7846'), value=ui('ui.173e7f3ebb35', v0=report['reporter_id'], v1=report['reporter_id']),
        inline=False,
    )
    total, replies = user_data_db.list_feedback_replies(report_id)
    for reply in replies:
        sender = ui('ui.cdec2e04945b') if reply["sender_role"] == "admin" else ui('ui.9032dace7846')
        delivery = "" if reply["delivered"] else ui('ui.1df397f504a2')
        embed.add_field(
            name=ui('ui.8067c07deb24', v0=sender, v1=delivery, v2=reply['created_at']),
            value=str(reply["message"])[:450], inline=False,
        )
    embed.set_footer(text=ui('ui.494686aa15f6', v0=total, v1=len(replies)))
    return embed


def _is_admin(interaction: discord.Interaction) -> bool:
    admin_id = int(getattr(interaction.client, "yomiage_admin_id", 0))
    return interaction.user.id == admin_id


async def _fetch_user(client, user_id: int):
    user = client.get_user(user_id)
    return user if user is not None else await client.fetch_user(user_id)


async def _send_reply_to_report_channel(client, report: dict, embed: discord.Embed) -> bool:
    """Use only the exact guild and channel saved with this report."""
    guild_id, channel_id = report.get("guild_id"), report.get("channel_id")
    if not guild_id or not channel_id:
        return False
    guild = client.get_guild(int(guild_id))
    if guild is None:
        return False
    channel = guild.get_channel_or_thread(int(channel_id))
    if channel is None:
        try:
            channel = await client.fetch_channel(int(channel_id))
        except (discord.Forbidden, discord.HTTPException):
            return False
    if getattr(getattr(channel, "guild", None), "id", None) != int(guild_id):
        return False
    try:
        await ui_send(channel.send, content=ui('ui.e5e23340c98b', v0=report['reporter_id'], v1=report['report_id']), embed=embed, view=FeedbackReporterView(report["report_id"], report["reporter_id"]), allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=False,
                users=[discord.Object(id=int(report["reporter_id"]))],
                replied_user=False,
            ))
    except (discord.Forbidden, discord.HTTPException):
        logger.exception("feedback channel delivery failed: report=%s", report["report_id"])
        return False
    return True


class FeedbackReplyModal(discord.ui.Modal, title=ui('ui.a16e574d09b6')):
    reply = discord.ui.TextInput(
        label=ui('ui.2e25ff323f37'),
        placeholder=ui('ui.e0027dbbbdef'),
        style=discord.TextStyle.paragraph,
        min_length=1,
        max_length=1500,
    )

    def __init__(self, report_id: int, reporter_id: int):
        super().__init__()
        self.report_id = report_id
        self.reporter_id = reporter_id

    @locale_context
    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await ui_send(interaction.response.send_message, ui('ui.df4ea5855474'), ephemeral=True)
            return

        report = user_data_db.get_feedback_report(self.report_id)
        if report is None or int(report["reporter_id"]) != self.reporter_id:
            await ui_send(interaction.response.send_message, ui('ui.119da5db3368'), ephemeral=True)
            return
        if report["status"] == "closed":
            await ui_send(interaction.response.send_message, ui('ui.70e28600389c'), ephemeral=True)
            return

        await ui_send(interaction.response.defer, ephemeral=True, thinking=True)
        message = str(self.reply).strip()
        delivery = None
        embed = discord.Embed(
            title=ui('ui.a9ed36cc3f79', v0=self.report_id),
            description=message,
            color=0x3159A7,
        )
        embed.add_field(name=ui('ui.762d4a5294eb'), value=str(report["subject"])[:1024])
        embed.set_footer(text=ui('ui.cd1cca82d00d'))
        try:
            reporter = await _fetch_user(interaction.client, self.reporter_id)
            await ui_send(reporter.send, embed=embed, view=FeedbackReporterView(self.report_id, self.reporter_id))
            delivery = "dm"
        except (discord.Forbidden, discord.HTTPException):
            logger.warning("feedback DM delivery failed: report=%s", self.report_id)
            if await _send_reply_to_report_channel(interaction.client, report, embed):
                delivery = "channel"

        user_data_db.record_feedback_reply(
            self.report_id,
            interaction.user.id,
            message,
            delivery is not None,
            sender_role="admin",
        )
        await ui_send(interaction.edit_original_response, content={
                "dm": ui('ui.77c49831c79e'),
                "channel": ui('ui.0ecef1347d6b'),
                None: ui('ui.6f35565af2b2'),
            }[delivery])


class FeedbackReporterReplyModal(discord.ui.Modal, title=ui('ui.5faa5ad47acc')):
    reply = discord.ui.TextInput(
        label=ui('ui.2e25ff323f37'),
        placeholder=ui('ui.fd0b2298afa8'),
        style=discord.TextStyle.paragraph,
        min_length=1,
        max_length=1500,
    )

    def __init__(self, report_id: int, reporter_id: int):
        super().__init__()
        self.report_id = report_id
        self.reporter_id = reporter_id

    @locale_context
    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.reporter_id:
            await ui_send(interaction.response.send_message, ui('ui.8a319ae8015e'), ephemeral=True)
            return
        if user_data_db.is_feedback_reporter_blocked(self.reporter_id):
            await ui_send(interaction.response.send_message, ui('ui.d36d80863f10'), ephemeral=True)
            return

        report = user_data_db.get_feedback_report(self.report_id)
        if report is None or int(report["reporter_id"]) != self.reporter_id:
            await ui_send(interaction.response.send_message, ui('ui.119da5db3368'), ephemeral=True)
            return
        if report["status"] == "closed":
            await ui_send(interaction.response.send_message, ui('ui.c555946d1649'), ephemeral=True)
            return

        await ui_send(interaction.response.defer, ephemeral=True, thinking=True)
        message = str(self.reply).strip()
        delivered = False
        try:
            admin_id = int(getattr(interaction.client, "yomiage_admin_id", 0))
            admin = await _fetch_user(interaction.client, admin_id)
            embed = discord.Embed(
                title=ui('ui.4a10993d376a', v0=self.report_id),
                description=message,
                color=0x3159A7,
            )
            embed.add_field(name=ui('ui.762d4a5294eb'), value=str(report["subject"])[:1024])
            embed.add_field(
                name=ui('ui.9032dace7846'),
                value=ui('ui.d6086c174389', v0=interaction.user, v1=self.reporter_id),
                inline=False,
            )
            embed.timestamp = discord.utils.utcnow()
            await ui_send(admin.send, embed=embed, view=FeedbackAdminView(self.report_id, self.reporter_id))
            delivered = True
        except (discord.Forbidden, discord.HTTPException):
            logger.exception(
                "feedback reporter reply delivery failed: report=%s reporter=%s",
                self.report_id,
                self.reporter_id,
            )

        user_data_db.record_feedback_reply(
            self.report_id,
            self.reporter_id,
            message,
            delivered,
            sender_role="reporter",
        )
        await ui_send(interaction.edit_original_response, content=ui('ui.5df11337fb32')
                if delivered
                else ui('ui.49ea1fdc179e'))


class FeedbackReplyButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"feedback_reply:(?P<report_id>[0-9]+):(?P<reporter_id>[0-9]+)",
):
    def __init__(self, report_id: int, reporter_id: int):
        self.report_id = report_id
        self.reporter_id = reporter_id
        super().__init__(
            discord.ui.Button(
                label=ui('ui.a16e574d09b6'),
                style=discord.ButtonStyle.primary,
                custom_id=ui('ui.80761ef76fc2', v0=report_id, v1=reporter_id),
                emoji=ui_emoji("✉️"),
            )
        )

    @classmethod
    @locale_context
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(int(match["report_id"]), int(match["reporter_id"]))

    @locale_context
    async def callback(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await ui_send(interaction.response.send_message, ui('ui.db73876052c8'), ephemeral=True)
            return
        report = user_data_db.get_feedback_report(self.report_id)
        if report is None:
            await ui_send(interaction.response.send_message, ui('ui.119da5db3368'), ephemeral=True)
            return
        if report["status"] == "closed":
            await ui_send(interaction.response.send_message, ui('ui.c555946d1649'), ephemeral=True)
            return
        await ui_send(interaction.response.send_modal, FeedbackReplyModal(self.report_id, self.reporter_id))


class FeedbackReporterReplyButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"feedback_user_reply:(?P<report_id>[0-9]+):(?P<reporter_id>[0-9]+)",
):
    def __init__(self, report_id: int, reporter_id: int):
        self.report_id = report_id
        self.reporter_id = reporter_id
        super().__init__(
            discord.ui.Button(
                label=ui('ui.5faa5ad47acc'),
                style=discord.ButtonStyle.primary,
                custom_id=ui('ui.9a18ee23fbf8', v0=report_id, v1=reporter_id),
                emoji=ui_emoji("↩️"),
            )
        )

    @classmethod
    @locale_context
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(int(match["report_id"]), int(match["reporter_id"]))

    @locale_context
    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.reporter_id:
            await ui_send(interaction.response.send_message, ui('ui.5bf2ae8b853e'), ephemeral=True)
            return
        if user_data_db.is_feedback_reporter_blocked(self.reporter_id):
            await ui_send(interaction.response.send_message, ui('ui.d36d80863f10'), ephemeral=True)
            return
        report = user_data_db.get_feedback_report(self.report_id)
        if report is None or report["status"] == "closed":
            await ui_send(interaction.response.send_message, ui('ui.c555946d1649'), ephemeral=True)
            return
        await ui_send(interaction.response.send_modal, FeedbackReporterReplyModal(self.report_id, self.reporter_id))


class FeedbackCloseButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"feedback_close:(?P<report_id>[0-9]+):(?P<reporter_id>[0-9]+)",
):
    def __init__(self, report_id: int, reporter_id: int, *, closed=False):
        self.report_id = report_id
        self.reporter_id = reporter_id
        super().__init__(
            discord.ui.Button(
                label=ui('ui.cde3eb972d17') if closed else ui('ui.0aa11f85eb74'),
                style=(
                    discord.ButtonStyle.secondary
                    if closed
                    else discord.ButtonStyle.success
                ),
                custom_id=ui('ui.8174f0fc32f7', v0=report_id, v1=reporter_id),
                emoji=ui_emoji("🔓") if closed else ui_emoji("✅"),
            )
        )

    @classmethod
    @locale_context
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        report_id = int(match["report_id"])
        report = user_data_db.get_feedback_report(report_id)
        return cls(
            report_id,
            int(match["reporter_id"]),
            closed=bool(report and report["status"] == "closed"),
        )

    @locale_context
    async def callback(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await ui_send(interaction.response.send_message, ui('ui.db73876052c8'), ephemeral=True)
            return
        report = user_data_db.get_feedback_report(self.report_id)
        if report is None:
            await ui_send(interaction.response.send_message, ui('ui.119da5db3368'), ephemeral=True)
            return
        closed = report["status"] == "closed"
        user_data_db.set_feedback_status(
            self.report_id, "delivered" if closed else "closed"
        )
        await ui_send(interaction.response.edit_message, view=FeedbackAdminView(self.report_id, self.reporter_id))
        try:
            reporter = await _fetch_user(interaction.client, self.reporter_id)
            await ui_send(reporter.send, ui('ui.82b24052bab5', v0=self.report_id)
                    if closed
                    else ui('ui.063d5f55da90', v0=self.report_id))
        except (discord.Forbidden, discord.HTTPException):
            pass
        await ui_send(interaction.followup.send, ui('ui.998386b41713') if closed else ui('ui.c48996382a42'), ephemeral=True)


class FeedbackBlockButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"feedback_block:(?P<report_id>[0-9]+):(?P<reporter_id>[0-9]+)",
):
    def __init__(self, report_id: int, reporter_id: int, *, blocked=False):
        self.report_id = report_id
        self.reporter_id = reporter_id
        super().__init__(
            discord.ui.Button(
                label=ui('ui.a27969e65419') if blocked else ui('ui.0dc76df7f262'),
                style=(
                    discord.ButtonStyle.secondary
                    if blocked
                    else discord.ButtonStyle.danger
                ),
                custom_id=ui('ui.a4596acaa125', v0=report_id, v1=reporter_id),
                emoji=ui_emoji("🔓") if blocked else ui_emoji("🚫"),
            )
        )

    @classmethod
    @locale_context
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        reporter_id = int(match["reporter_id"])
        return cls(
            int(match["report_id"]),
            reporter_id,
            blocked=user_data_db.is_feedback_reporter_blocked(reporter_id),
        )

    @locale_context
    async def callback(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await ui_send(interaction.response.send_message, ui('ui.db73876052c8'), ephemeral=True)
            return
        blocked = user_data_db.is_feedback_reporter_blocked(self.reporter_id)
        if blocked:
            user_data_db.unblock_feedback_reporter(self.reporter_id)
        else:
            user_data_db.block_feedback_reporter(
                self.reporter_id,
                interaction.user.id,
                reason=ui('ui.ee448fcd4b0e', v0=self.report_id),
            )
        await ui_send(interaction.response.edit_message, view=FeedbackAdminView(self.report_id, self.reporter_id))
        await ui_send(interaction.followup.send, ui('ui.bdc140efa838')
            if blocked
            else ui('ui.1e014a9b0474'), ephemeral=True)


class FeedbackAdminView(discord.ui.View):
    def __init__(self, report_id: int, reporter_id: int):
        super().__init__(timeout=None)
        report = user_data_db.get_feedback_report(report_id)
        closed = bool(report and report["status"] == "closed")
        blocked = user_data_db.is_feedback_reporter_blocked(reporter_id)
        if not closed:
            self.add_item(FeedbackReplyButton(report_id, reporter_id))
        self.add_item(FeedbackCloseButton(report_id, reporter_id, closed=closed))
        self.add_item(FeedbackBlockButton(report_id, reporter_id, blocked=blocked))


class FeedbackReporterView(discord.ui.View):
    def __init__(self, report_id: int, reporter_id: int):
        super().__init__(timeout=None)
        self.add_item(FeedbackReporterReplyButton(report_id, reporter_id))


class FeedbackArchiveView(discord.ui.View):
    def __init__(self, *, closed: bool = False, page: int = 1):
        super().__init__(timeout=600)
        self.closed = closed
        self.page = page
        total, reports = user_data_db.list_feedback_reports(
            closed=closed, limit=_ARCHIVE_PAGE_SIZE,
            offset=(page - 1) * _ARCHIVE_PAGE_SIZE,
        )
        if reports:
            select = discord.ui.Select(
                placeholder=ui('ui.0aeaf532c8fa'),
                options=[
                    discord.SelectOption(
                        label=ui('ui.a7b65090829a', v0=report['report_id'], v1=str(report['subject']))[:100],
                        value=str(report["report_id"]),
                        description=_STATUS_LABELS.get(report["status"], report["status"]),
                    )
                    for report in reports
                ],
                row=0,
            )

            @locale_context
            async def show_report(interaction: discord.Interaction):
                report = user_data_db.get_feedback_report(int(select.values[0]))
                if report is None:
                    await ui_send(interaction.response.send_message, ui('ui.119da5db3368'), ephemeral=True)
                    return
                await ui_send(interaction.response.send_message, embed=_report_embed(report), view=FeedbackAdminView(report["report_id"], report["reporter_id"]), ephemeral=True)

            select.callback = show_report
            self.add_item(select)

        for label, target_closed, emoji in (
            (ui('ui.ba20e1fa4ae1'), False, ui_emoji("📬")),
            (ui('ui.73433665931c'), True, ui_emoji("✅")),
        ):
            button = discord.ui.Button(
                label=label, emoji=emoji, row=1,
                style=discord.ButtonStyle.primary if closed != target_closed else discord.ButtonStyle.secondary,
                disabled=closed == target_closed,
            )

            @locale_context
            async def switch(interaction: discord.Interaction, category=target_closed):
                await ui_send(interaction.response.edit_message, embed=_archive_embed(closed=category, page=1), view=FeedbackArchiveView(closed=category))

            button.callback = switch
            self.add_item(button)

        for label, target_page, disabled in (
            (ui('ui.09eab5614e07'), page - 1, page <= 1),
            (ui('ui.e572295bb224'), page + 1, page * _ARCHIVE_PAGE_SIZE >= total),
        ):
            button = discord.ui.Button(
                label=label, row=1, style=discord.ButtonStyle.secondary,
                disabled=disabled,
            )

            @locale_context
            async def turn_page(interaction: discord.Interaction, selected_page=target_page):
                await ui_send(interaction.response.edit_message, embed=_archive_embed(closed=self.closed, page=selected_page), view=FeedbackArchiveView(closed=self.closed, page=selected_page))

            button.callback = turn_page
            self.add_item(button)

    @locale_context
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _is_admin(interaction):
            return True
        await ui_send(interaction.response.send_message, ui('ui.04cd67a59d42'), ephemeral=True)
        return False


@locale_context
async def open_admin_feedback_archive(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await ui_send(interaction.response.send_message, ui('ui.df4ea5855474'), ephemeral=True)
        return
    await ui_send(interaction.response.send_message, embed=_archive_embed(closed=False, page=1), view=FeedbackArchiveView(), ephemeral=True)


class FeedbackModal(discord.ui.Modal, title=ui('ui.5225d8492047')):
    category = discord.ui.TextInput(
        label=ui('ui.165587692443'),
        placeholder=ui('ui.50919eb4599e'),
        min_length=1,
        max_length=40,
    )
    subject = discord.ui.TextInput(
        label=ui('ui.7a52d716ffef'),
        placeholder=ui('ui.b5cd237c771d'),
        min_length=1,
        max_length=100,
    )
    details = discord.ui.TextInput(
        label=ui('ui.d6cba2f8e38f'),
        placeholder=ui('ui.9884a1e6e22b'),
        style=discord.TextStyle.paragraph,
        min_length=5,
        max_length=1500,
    )

    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot

    @locale_context
    async def on_submit(self, interaction: discord.Interaction) -> None:
        if user_data_db.is_feedback_reporter_blocked(interaction.user.id):
            await ui_send(interaction.response.send_message, ui('ui.d36d80863f10'), ephemeral=True)
            return
        await ui_send(interaction.response.defer, ephemeral=True, thinking=True)
        guild_id = interaction.guild.id if interaction.guild is not None else None
        channel_id = interaction.channel.id if interaction.channel is not None else None
        category = str(self.category).strip()
        subject = str(self.subject).strip()
        details = str(self.details).strip()
        try:
            report_id = user_data_db.create_feedback_report(
                interaction.user.id,
                guild_id,
                channel_id,
                category,
                subject,
                details,
            )
        except ValueError as error:
            await ui_send(interaction.edit_original_response, content=str(error))
            return

        embed = discord.Embed(
            title=ui('ui.55dfd32ffec7', v0=report_id),
            description=details,
            color=0x3159A7,
        )
        embed.add_field(name=ui('ui.165587692443'), value=category, inline=True)
        embed.add_field(name=ui('ui.7a52d716ffef'), value=subject, inline=False)
        embed.add_field(
            name=ui('ui.9032dace7846'),
            value=ui('ui.d6086c174389', v0=interaction.user, v1=interaction.user.id),
            inline=False,
        )
        location = "DM"
        if interaction.guild is not None:
            location = (
                ui('ui.4aa637056cc4', v0=interaction.guild.name, v1=interaction.guild.id, v2=channel_id)
            )
        embed.add_field(name=ui('ui.acc53d0dad02'), value=location, inline=False)
        embed.timestamp = discord.utils.utcnow()

        try:
            admin_id = int(getattr(self.bot, "yomiage_admin_id", 0))
            admin = await _fetch_user(self.bot, admin_id)
            admin_message = await ui_send(admin.send, embed=embed, view=FeedbackAdminView(report_id, interaction.user.id))
        except (discord.Forbidden, discord.HTTPException):
            user_data_db.set_feedback_delivery(report_id, "delivery_failed")
            logger.exception("feedback admin delivery failed: report=%s", report_id)
            await ui_send(interaction.edit_original_response, content=ui('ui.e1e8e728045a', v0=report_id))
            return

        user_data_db.set_feedback_delivery(report_id, "delivered", admin_message.id)
        reporter_view = FeedbackReporterView(report_id, interaction.user.id)
        sent_confirmation_dm = False
        try:
            confirmation = discord.Embed(
                title=ui('ui.21740a589f78', v0=report_id),
                description=subject,
                color=0x3159A7,
            )
            confirmation.set_footer(text=ui('ui.0b2b8288985a'))
            await ui_send(interaction.user.send, embed=confirmation, view=reporter_view)
            sent_confirmation_dm = True
        except (discord.Forbidden, discord.HTTPException):
            pass

        await ui_send(interaction.edit_original_response, content=ui('ui.80d6ce53e652', v0=report_id)
                + (ui('ui.02f1c5f677b2') if sent_confirmation_dm else ""), view=None if sent_confirmation_dm else reporter_view)


@locale_context
async def open_feedback_modal(interaction: discord.Interaction) -> None:
    """Open the feedback form from either `/feedback` or the main menu."""

    if user_data_db.is_feedback_reporter_blocked(interaction.user.id):
        await ui_send(interaction.response.send_message, ui('ui.d36d80863f10'), ephemeral=True)
        return
    await ui_send(interaction.response.send_modal, FeedbackModal(interaction.client))


class FeedbackCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._refresh_task = None

    async def cog_load(self) -> None:
        user_data_db.init_feedback_schema()
        self.bot.add_dynamic_items(
            FeedbackReplyButton,
            FeedbackReporterReplyButton,
            FeedbackCloseButton,
            FeedbackBlockButton,
        )
        self._refresh_task = asyncio.create_task(
            self._refresh_existing_admin_messages(),
            name="feedback-admin-view-refresh",
        )

    async def cog_unload(self) -> None:
        if self._refresh_task is not None:
            self._refresh_task.cancel()
        self.bot.remove_dynamic_items(
            FeedbackReplyButton,
            FeedbackReporterReplyButton,
            FeedbackCloseButton,
            FeedbackBlockButton,
        )

    async def _refresh_existing_admin_messages(self) -> None:
        """Add the current controls to feedback DMs sent before this update."""

        try:
            admin_id = int(getattr(self.bot, "yomiage_admin_id", 0))
            admin = await _fetch_user(self.bot, admin_id)
            channel = admin.dm_channel or await admin.create_dm()
            for report in user_data_db.list_feedback_reports_with_admin_messages():
                try:
                    message = await channel.fetch_message(report["admin_message_id"])
                    await ui_send(message.edit, view=FeedbackAdminView(
                            report["report_id"], report["reporter_id"]
                        ))
                except discord.NotFound:
                    continue
                except (discord.Forbidden, discord.HTTPException):
                    logger.exception(
                        "feedback admin view refresh failed: report=%s",
                        report["report_id"],
                    )
        except asyncio.CancelledError:
            raise
        except (discord.Forbidden, discord.HTTPException):
            logger.exception("feedback admin view refresh unavailable")

    @app_commands.command(
        name="feedback",
        description=ui('ui.74a25ed30400'),
    )
    @app_commands.checks.cooldown(1, 60.0, key=lambda interaction: interaction.user.id)
    @locale_context
    async def feedback(self, interaction: discord.Interaction) -> None:
        await open_feedback_modal(interaction)

    @commands.command(name="Yfb", aliases=("yfb",))
    async def feedback_archive(self, ctx: commands.Context, *, query: str = "") -> None:
        """DM the administrator a fresh archive or a fresh ticket control panel."""
        admin_id = int(getattr(self.bot, "yomiage_admin_id", 0))
        if not admin_id or ctx.author.id != admin_id:
            await ui_send(ctx.reply, ui('ui.d4b71de18cfc'), mention_author=False)
            return

        parts = query.split()
        try:
            if not parts:
                embeds = [
                    _archive_embed(closed=False, page=1),
                    _archive_embed(closed=True, page=1),
                ]
                kwargs = {"embeds": embeds}
            elif len(parts) == 1 and parts[0].isdecimal():
                report = user_data_db.get_feedback_report(int(parts[0]))
                if report is None:
                    kwargs = {"content": ui('ui.9ceeaca03d0b', v0=parts[0])}
                else:
                    kwargs = {
                        "embed": _report_embed(report),
                        "view": FeedbackAdminView(
                            report["report_id"], report["reporter_id"]
                        ),
                    }
            elif parts[0] in {ui('ui.ba20e1fa4ae1'), ui('ui.73433665931c')} and len(parts) <= 2 and (
                len(parts) == 1 or parts[1].isdecimal()
            ):
                page = int(parts[1]) if len(parts) == 2 else 1
                if page < 1:
                    raise ValueError
                kwargs = {
                    "embed": _archive_embed(
                        closed=parts[0] == ui('ui.73433665931c'), page=page
                    )
                }
            else:
                raise ValueError
        except ValueError:
            await ui_send(ctx.reply, ui('ui.85b445dc3d78'), mention_author=False)
            return

        try:
            await ui_send(ctx.author.send, **kwargs)
        except (discord.Forbidden, discord.HTTPException):
            logger.exception("feedback archive DM delivery failed")
            if ctx.guild is not None:
                await ui_send(ctx.reply, ui('ui.11b72e67f6c2'), mention_author=False)
            return
        if ctx.guild is not None:
            await ui_send(ctx.reply, ui('ui.675c6fdf8405'), mention_author=False)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(FeedbackCog(bot))
