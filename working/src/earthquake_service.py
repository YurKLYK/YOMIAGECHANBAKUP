"""Receive and announce JMA EEW warning data relayed by P2PQuake."""
from src.i18n import ui, ui_join, ui_send
from src.custom_emojis import render as ui_emoji

import asyncio
import time

import aiohttp
import discord


EEW_WEBSOCKET_URL = "wss://api.p2pquake.net/v2/ws"
SCALE_LABELS = {
    0: "0",
    10: "1",
    20: "2",
    30: "3",
    40: "4",
    45: ui('ui.850ceee01fd4'),
    50: ui('ui.681544ad1cb8'),
    55: ui('ui.7791aed0641a'),
    60: ui('ui.d3479f61655b'),
    70: "7",
}


def scale_label(scale):
    try:
        value = int(float(scale))
    except (TypeError, ValueError):
        return ui('ui.75e9dd8f7631')
    return SCALE_LABELS.get(value, ui('ui.75e9dd8f7631'))


def eew_max_scale(payload):
    values = []
    for area in payload.get("areas") or []:
        if not isinstance(area, dict):
            continue
        for key in ("scaleTo", "scaleFrom"):
            try:
                value = int(float(area.get(key, -1)))
            except (TypeError, ValueError):
                continue
            # 99 は「この震度以上」を表すため、絞り込みには scaleFrom を使う。
            if 0 <= value <= 70:
                values.append(value)
    return max(values, default=-1)


def eew_event_id(payload):
    issue = payload.get("issue") or {}
    return str(issue.get("eventId") or payload.get("id") or "")


class EEWAlertTracker:
    """Suppress duplicate/revised reports unless their maximum scale rises."""

    def __init__(self, retention_seconds=3600):
        self.retention_seconds = retention_seconds
        self._announced = {}

    def decide(self, guild_id, payload, min_scale, now=None):
        if payload.get("code") != 556 or payload.get("test") is True:
            return None
        event_id = eew_event_id(payload)
        if not event_id:
            return None
        now = time.monotonic() if now is None else now
        self._prune(now)
        key = (int(guild_id), event_id)
        if payload.get("cancelled"):
            return "cancel" if self._announced.pop(key, None) is not None else None
        maximum = eew_max_scale(payload)
        if maximum < int(min_scale):
            return None
        previous = self._announced.get(key)
        if previous is not None and maximum <= previous[0]:
            return None
        self._announced[key] = (maximum, now)
        return "alert"

    def _prune(self, now):
        expired = [
            key for key, (_scale, seen) in self._announced.items()
            if now - seen > self.retention_seconds
        ]
        for key in expired:
            self._announced.pop(key, None)


def _region_summary(payload, maximum, limit=5):
    names = []
    for area in payload.get("areas") or []:
        if not isinstance(area, dict):
            continue
        try:
            area_scale = max(
                int(float(area.get("scaleFrom", -1))),
                int(float(area.get("scaleTo", -1))) if area.get("scaleTo") != 99 else -1,
            )
        except (TypeError, ValueError):
            continue
        if area_scale == maximum:
            name = str(area.get("name") or area.get("pref") or "").strip()
            if name and name not in names:
                names.append(name)
    if not names:
        hypocenter = (payload.get("earthquake") or {}).get("hypocenter") or {}
        return str(hypocenter.get("name") or ui('ui.2952b8d28d74'))
    suffix = ui('ui.6b672baf5224') if len(names) > limit else ""
    return ui_join("、", names[:limit]) + suffix


def build_eew_message(payload, cancelled=False):
    if cancelled:
        return ui('ui.b4b6ce1b51b6')
    maximum = eew_max_scale(payload)
    region = _region_summary(payload, maximum)
    return (
        ui('ui.40fab4d0ce4b', v0=region, v1=scale_label(maximum))
    )


def build_eew_embed(payload, cancelled=False):
    maximum = eew_max_scale(payload)
    earthquake = payload.get("earthquake") or {}
    hypocenter = earthquake.get("hypocenter") or {}
    title = ui('ui.668d2f35d3ba') if cancelled else ui('ui.b6a29f008af1')
    embed = discord.Embed(
        title=ui('ui.a79fb214eaf6', v0=ui_emoji('⚠️'), v1=title),
        description=build_eew_message(payload, cancelled),
        color=0x808080 if cancelled else 0xE53935,
    )
    if not cancelled:
        embed.add_field(name=ui('ui.5d69a2379c03'), value=ui('ui.709822499f94', v0=scale_label(maximum)), inline=True)
        embed.add_field(name=ui('ui.c329acf6415f'), value=str(hypocenter.get("name") or ui('ui.75e9dd8f7631')), inline=True)
        magnitude = hypocenter.get("magnitude")
        if isinstance(magnitude, (int, float)) and magnitude >= 0:
            embed.add_field(name=ui('ui.d6db3a4c57c6'), value=ui('ui.2b46f867af1d', v0=format(magnitude, ui('ui.54fd1711209f'))), inline=True)
    embed.set_footer(text=ui('ui.183885e6f5c1'))
    return embed


def _notification_channel(guild, database):
    channel_id = database.get_guild_read_channel(guild.id)
    channel = guild.get_channel(channel_id) if channel_id not in (None, 0) else None
    if channel is None:
        channel = guild.system_channel
    if channel is None and guild.voice_client is not None:
        channel = guild.voice_client.channel
    return channel if callable(getattr(channel, "send", None)) else None


async def dispatch_eew(client, database, tracker, payload, music_mode_guilds,
                       mixed_mode_guilds, schedule_play_text):
    for guild in client.guilds:
        settings = database.get_guild_eew_settings(guild.id)
        if not settings["enabled"]:
            continue
        decision = tracker.decide(guild.id, payload, settings["min_scale"])
        if decision is None:
            continue
        cancelled = decision == "cancel"
        message = build_eew_message(payload, cancelled)
        channel = _notification_channel(guild, database)
        if channel is not None:
            try:
                await ui_send(channel.send, embed=build_eew_embed(payload, cancelled), allowed_mentions=discord.AllowedMentions.none())
            except (discord.Forbidden, discord.HTTPException) as error:
                print(ui('ui.b29b21afef48', v0=guild.id, v1=error))
        voice = guild.voice_client
        if (
            voice is not None
            and voice.is_connected()
            and (guild.id not in music_mode_guilds or guild.id in mixed_mode_guilds)
        ):
            schedule_play_text(guild, message)


async def eew_websocket_loop(client, database, music_mode_guilds,
                             mixed_mode_guilds, schedule_play_text,
                             websocket_url=EEW_WEBSOCKET_URL):
    """Reconnect forever; the provider intentionally closes WS periodically."""
    await client.wait_until_ready()
    tracker = EEWAlertTracker()
    retry_seconds = 2
    while not client.is_closed():
        if not any(
            database.get_guild_eew_settings(guild.id)["enabled"]
            for guild in client.guilds
        ):
            await asyncio.sleep(15)
            continue
        try:
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=None)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.ws_connect(websocket_url, heartbeat=30) as websocket:
                    retry_seconds = 2
                    async for message in websocket:
                        if message.type == aiohttp.WSMsgType.TEXT:
                            try:
                                payload = message.json()
                            except (TypeError, ValueError):
                                continue
                            if isinstance(payload, dict) and payload.get("code") == 556:
                                await dispatch_eew(
                                    client, database, tracker, payload,
                                    music_mode_guilds, mixed_mode_guilds,
                                    schedule_play_text,
                                )
                        elif message.type in {aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED}:
                            break
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            print(ui('ui.3b4e9d41d6c3', v0=error))
        await asyncio.sleep(retry_seconds)
        retry_seconds = min(retry_seconds * 2, 60)
