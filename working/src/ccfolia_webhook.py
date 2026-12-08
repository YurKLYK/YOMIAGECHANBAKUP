"""Discord webhook delivery for CCFOLIA session logs."""
from src.i18n import ui_send

import logging

import discord


logger = logging.getLogger(__name__)
WEBHOOK_NAME = "YOMIAGECHAN CCFOLIA Log"


class CCFoliaWebhookLogger:
    def __init__(self):
        self._cache = {}

    async def _webhook(self, guild, channel):
        cached = self._cache.get(channel.id)
        if cached is not None:
            return cached
        webhooks = await channel.webhooks()
        bot_id = getattr(getattr(guild, "me", None), "id", None)
        webhook = next(
            (
                item for item in webhooks
                if item.name == WEBHOOK_NAME
                and getattr(getattr(item, "user", None), "id", None) == bot_id
                and getattr(item, "token", None)
            ),
            None,
        )
        if webhook is None:
            webhook = await channel.create_webhook(
                name=WEBHOOK_NAME,
                reason="CCFOLIA session log",
            )
        self._cache[channel.id] = webhook
        return webhook

    async def send(self, guild, character, message, portrait_url, channel_id):
        channel = guild.get_channel(int(channel_id))
        if channel is None or not hasattr(channel, "webhooks"):
            return False
        avatar_url = (
            portrait_url[:2048]
            if isinstance(portrait_url, str) and portrait_url.startswith("https://")
            else None
        )
        try:
            webhook = await self._webhook(guild, channel)
            await ui_send(webhook.send, content=message, username=character[:80], avatar_url=avatar_url, allowed_mentions=discord.AllowedMentions.none(), wait=True)
            return True
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            self._cache.pop(channel.id, None)
            logger.warning(
                "CCFOLIA webhook delivery failed: guild=%s channel=%s",
                guild.id, channel_id,
            )
            return False
