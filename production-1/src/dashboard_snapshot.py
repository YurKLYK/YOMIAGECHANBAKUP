"""Build the dashboard-safe state payload.

This module deliberately exposes metadata only.  Server-local audio paths and
other private implementation details must never be sent to the dashboard.
"""

import math

from .background_tasks import displayed_guild_count


def _build_hourly_chime_snapshot(hourly_chime):
    if hourly_chime is None:
        return None

    return {
        "enabled": hourly_chime["enabled"],
        "message": hourly_chime["message"],
        "has_audio": bool(hourly_chime.get("audio_path")),
        "schedule": [
            {
                "time": item.get("time", ""),
                "message": item.get("message", ""),
                "mode": item.get(
                    "mode", "audio" if item.get("audio_path") else "message"
                ),
                "has_audio": bool(item.get("audio_path")),
            }
            for item in (hourly_chime.get("schedule") or [])
        ],
    }


def _build_guild_snapshot(guild, dashboard_data, speaker_choices):
    """Serialize one guild using only fields exposed by the dashboard API."""
    voice_channel = getattr(
        getattr(getattr(guild, "voice_client", None), "channel", None),
        "name",
        None,
    )
    return {
        "id": str(guild.id),
        "name": guild.name,
        "member_count": guild.member_count,
        "icon_url": str(guild.icon.url) if guild.icon else None,
        "ccfolia_voice_channel_name": voice_channel,
        "settings": dashboard_data["settings"],
        "channels": [
            {"id": str(channel.id), "name": channel.name}
            for channel in guild.text_channels
        ],
        "speakers": [
            {"id": int(choice.value), "name": choice.name}
            for choice in speaker_choices
        ],
        "roles": [
            {"id": str(role.id), "name": role.name}
            for role in guild.roles
            if not role.is_default()
        ],
        "dictionary": dashboard_data["dictionary"],
        "triggers": dashboard_data["triggers"],
        "has_join_sound": dashboard_data.get("has_join_sound", False),
        "music_playlists": dashboard_data["music_playlists"],
        "voice_message_enabled": dashboard_data["voice_message_enabled"],
        "hourly_chime": _build_hourly_chime_snapshot(dashboard_data["hourly_chime"]),
        "user_voice_settings": dashboard_data["user_voice_settings"],
        "user_dictionary": dashboard_data["user_dictionary"],
        # リロード直後に旧DBモジュールが残る場合もスナップショット配信を継続する。
        "radio_settings": dashboard_data.get(
            "radio_settings",
            {"quality_mode": "auto", "listener_quality_mode": "station"},
        ),
    }


def build_dashboard_snapshot(
    client, user_data_db, speaker_choices, started_at, radio_manager=None,
    voice_service=None, performance_monitor=None,
):
    """Return the current guild settings in the dashboard API format."""
    guilds = []
    for guild in client.guilds:
        dashboard_data = user_data_db.get_dashboard_guild_data(guild.id)
        guilds.append(_build_guild_snapshot(guild, dashboard_data, speaker_choices))
    radio_stations = []
    if radio_manager is not None:
        radio_stations = [
            {
                "id": str(station.guild_id),
                "name": station.name,
                "description": station.description,
                "genre": station.genre,
                "listener_count": radio_manager.listener_count(station),
                "server_count": len(station.listeners),
                "current_track": getattr(station, "current_track", ""),
                "official": bool(getattr(station, "official", False)),
                "high_quality": bool(getattr(station, "high_quality", False)),
                "quality_mode": getattr(station, "quality_mode", "radio"),
            }
            for station in radio_manager.active_stations()[:25]
        ]
    return {
        "guilds": guilds,
        "radio_stations": radio_stations,
        "bot_status": {
            "online": client.is_ready() and not client.is_closed(),
            "guild_count": displayed_guild_count(client),
            "latency_ms": (
                max(0, round(client.latency * 1000))
                if math.isfinite(client.latency) else None
            ),
            "voice_connections": len(client.voice_clients),
            "started_at": started_at,
            "maintenance": user_data_db.get_bot_state("maintenance", "0") == "1",
            "tts_metrics": (
                voice_service.metrics_snapshot()
                if voice_service is not None else {}
            ),
        },
        "performance": performance_monitor.latest if performance_monitor is not None else None,
    }


def build_public_bot_status(client, database, started_at):
    """Only public aggregate counts; never guild settings or user identities."""
    return {
        "online": client.is_ready() and not client.is_closed(),
        "guild_count": len(client.guilds),
        "voice_connections": len(client.voice_clients),
        "latency_ms": max(0, round(client.latency * 1000)) if math.isfinite(client.latency) else None,
        "started_at": started_at,
        "maintenance": database.get_bot_state("maintenance", "0") == "1",
    }
