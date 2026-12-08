import asyncio
import logging
import time
from datetime import datetime
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import discord

from src.i18n import ui, ui_send


logger = logging.getLogger(__name__)


def ensure_supervised_task(
    client: Any,
    reporter: Any,
    attribute: str,
    task_factory: Callable[[], Awaitable[Any]],
    label: str,
) -> Any:
    """稼働中のタスクを維持し、未起動または終了済みなら監視付きで起動する。"""
    current_task = getattr(client, attribute, None)
    if current_task is not None and not current_task.done():
        return current_task

    task = reporter.supervise(task_factory, label)
    setattr(client, attribute, task)
    return task


def displayed_guild_count(client) -> int:
    if getattr(client, "_use_realtime_guild_count", False):
        return len(client.guilds)
    public_guild_count = getattr(client, "_public_guild_count", None)
    if type(public_guild_count) is int and public_guild_count >= 0:
        return public_guild_count
    return len(client.guilds)


async def refresh_guild_count(client) -> None:
    now = time.monotonic()
    if now < getattr(client, "_public_guild_count_retry_at", 0):
        return
    # 失敗後や複数の presence 更新が重なった場合も、再試行を一定間隔に抑える。
    client._public_guild_count_retry_at = now + 300
    try:
        application_info = await asyncio.wait_for(client.application_info(), timeout=15)
        guild_count = application_info.approximate_guild_count
        if type(guild_count) is not int or guild_count < 0:
            raise ValueError("Invalid approximate guild count")
        client._public_guild_count = guild_count
    except Exception:
        logger.warning("Could not refresh public guild count; retaining previous value", exc_info=True)


async def update_public_presence(client, database) -> None:
    if not getattr(client, "_use_realtime_guild_count", False):
        await refresh_guild_count(client)
    maintenance = database.get_bot_state("maintenance", "0") == "1"
    await client.change_presence(
        status=discord.Status.dnd if maintenance else discord.Status.online,
        activity=discord.Activity(
            type=discord.ActivityType.watching,
            name=ui('ui.5ff703283ffe', v0=displayed_guild_count(client), v1=len(client.voice_clients)),
        ),
    )


async def presence_loop(client, update_presence: Callable[[], Awaitable[None]], interval: int = 60) -> None:
    await client.wait_until_ready()
    while not client.is_closed():
        try:
            await update_presence()
        except Exception:
            logger.exception("Bot presence update failed")
        await asyncio.sleep(interval)


async def hourly_chime_loop(
    client,
    timezone_name: str,
    play_hourly_chime: Callable[[str], Awaitable[None]],
    interval: int = 20,
) -> None:
    try:
        timezone = ZoneInfo(timezone_name)
    except Exception:
        timezone = ZoneInfo("UTC")
    await client.wait_until_ready()
    last_slot = datetime.now(timezone).strftime("%Y-%m-%d-%H-%M")
    while not client.is_closed():
        now = datetime.now(timezone)
        slot = now.strftime("%Y-%m-%d-%H-%M")
        if last_slot != slot:
            last_slot = slot
            try:
                await play_hourly_chime(now.strftime("%H:%M"))
            except Exception:
                logger.exception("Hourly chime failed")
        await asyncio.sleep(interval)


async def timer_loop(
    client,
    database,
    music_mode_guilds: set[int],
    mixed_mode_guilds: set[int],
    schedule_play_text: Callable[..., bool],
    interval: int = 1,
) -> None:
    await client.wait_until_ready()
    while not client.is_closed():
        try:
            due_timers = await asyncio.to_thread(
                database.take_due_timers, int(time.time())
            )
            for timer in due_timers:
                guild = client.get_guild(timer["guild_id"])
                if guild is None:
                    continue
                announcement = ui('ui.77e1eea2ce18', v0=timer['label'])
                voice_client = guild.voice_client
                if (
                    voice_client is not None
                    and voice_client.is_connected()
                    and (
                        guild.id not in music_mode_guilds
                        or guild.id in mixed_mode_guilds
                    )
                ):
                    schedule_play_text(guild, announcement, user_id=timer["user_id"])
                    continue
                channel = (
                    guild.get_channel(timer.get("channel_id"))
                    if timer.get("channel_id")
                    else None
                )
                if isinstance(channel, discord.TextChannel):
                    await ui_send(channel.send, announcement, allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            logger.exception("Timer loop failed")
        await asyncio.sleep(interval)
