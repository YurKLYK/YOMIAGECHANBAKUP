"""Hourly chime playback service."""

import asyncio
from pathlib import Path
import logging

import discord


logger = logging.getLogger(__name__)


async def play_hourly_chime(
    current_time,
    *,
    voice_clients,
    music_mode_guilds,
    mixed_mode_guilds,
    user_data_db,
    default_enabled,
    default_message,
    guild_tts_manager,
    ffmpeg_path,
    schedule_play_text,
):
    for voice_client in list(voice_clients):
        guild = voice_client.guild
        if not voice_client.is_connected():
            continue
        if guild.id in music_mode_guilds and guild.id not in mixed_mode_guilds:
            continue
        settings = user_data_db.get_guild_hourly_chime(guild.id)
        if settings is None:
            enabled, message, audio_path, schedule = default_enabled, default_message, "", None
        else:
            enabled = settings["enabled"]
            message = settings["message"]
            audio_path = settings["audio_path"]
            schedule = settings.get("schedule", [])
        if not enabled:
            continue
        if schedule is None:
            if current_time != "00:00":
                continue
            audio_path = ""
        else:
            entry = next((item for item in schedule if item.get("time") == current_time), None)
            if entry is None:
                continue
            message = str(entry.get("message") or message).strip()
            mode = str(entry.get("mode", "audio" if entry.get("audio_path") else "message")).lower()
            audio_path = str(entry.get("audio_path") or "") if mode == "audio" else ""
        if schedule is not None and mode == "audio":
            if not audio_path or not await asyncio.to_thread(Path(audio_path).is_file):
                logger.warning(
                    "Hourly chime MP3 is not configured: guild=%s time=%s",
                    guild.id,
                    current_time,
                )
                continue
        if audio_path and await asyncio.to_thread(Path(audio_path).is_file):
            try:
                guild_tts_manager.enqueue(
                    voice_client,
                    guild,
                    discord.FFmpegPCMAudio(audio_path, executable=ffmpeg_path),
                )
            except Exception:
                logger.exception("Hourly chime audio failed: guild=%s", guild.id)
        elif message.strip():
            schedule_play_text(guild, message.strip())
