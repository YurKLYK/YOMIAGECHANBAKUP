"""Persist and restore Discord voice connections across a process restart."""

import asyncio
import json
import logging
import os
import signal
import tempfile
from pathlib import Path
from typing import Callable

import discord

from src.voice_connection import VoiceConnectionCancelled, VoicePermissionError, connect_voice_channel


logger = logging.getLogger(__name__)

RESTART_REASON_LABELS = {
    "feature": "機能追加",
    "bugfix": "バグ修正",
    "maintenance": "メンテナンス",
}


def voice_restart_notice(reason="maintenance"):
    if reason not in RESTART_REASON_LABELS:
        raise ValueError("再起動理由が不正です。")
    purpose = {
        "feature": "新しい機能を反映するため",
        "bugfix": "バグ修正を反映するため",
        "maintenance": "メンテナンスのため",
    }[reason]
    return f"{purpose}、これから再起動します。しばらく読み上げに応答しません。再接続までお待ちください。"


VOICE_RESTART_NOTICE = voice_restart_notice("maintenance")


async def announce_voice_restart(client, voice_playback, *, reason="maintenance", notice_timeout=30.0, playback_grace=12.0):
    """Queue a spoken notice in connected VCs and leave time for playback."""
    notice = voice_restart_notice(reason)

    async def announce(voice_client):
        guild = getattr(getattr(voice_client, "channel", None), "guild", None)
        try:
            if guild is None or not voice_client.is_connected():
                return False
            result = await voice_playback.play(
                guild, notice, priority=1000,
                allow_music=True, engine="voicevox",
            )
            if result != "audio_queued":
                logger.warning("Restart voice notice not queued: guild=%s result=%s", guild.id, result)
            return result == "audio_queued"
        except Exception:
            logger.exception("Restart voice notice failed: guild=%s", guild.id)
            return False

    tasks = [asyncio.create_task(announce(voice_client))
             for voice_client in tuple(client.voice_clients)]
    if not tasks:
        return 0, 0
    done, pending = await asyncio.wait(tasks, timeout=notice_timeout)
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
        logger.warning("Restart voice notice timed out in %s VC(s)", len(pending))
    queued = sum(task.result() is True for task in done)
    if queued:
        await asyncio.sleep(playback_grace)
    return queued, len(tasks) - queued


def _write_json_atomic(path: Path, value) -> None:
    """Replace a JSON state file atomically, including from a signal handler."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            json.dump(value, temporary, ensure_ascii=False)
            temporary.flush()
            os.fsync(temporary.fileno())
        temporary_path.chmod(0o600)
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def save_voice_connections(
    client,
    state_path: Path,
    music_mode_guilds: set[int],
    mixed_mode_guilds: set[int],
    music_players=None,
) -> list[dict]:
    """Write the currently connected voice channels to a private state file."""
    connections = []
    for voice_client in client.voice_clients:
        channel = voice_client.channel
        if channel is None:
            continue
        connection = {
            "guild_id": channel.guild.id,
            "channel_id": channel.id,
            "mode": (
                "mix"
                if channel.guild.id in mixed_mode_guilds
                else "music"
                if channel.guild.id in music_mode_guilds
                else "voice"
            ),
        }
        player = (music_players or {}).get(channel.guild.id)
        if player is not None and hasattr(player, "restart_snapshot"):
            music = player.restart_snapshot()
            if music is not None:
                connection["music"] = music
        connections.append(connection)

    _write_json_atomic(state_path, connections)
    return connections


def install_signal_handlers(
    client,
    state_path: Path,
    music_mode_guilds: set[int],
    mixed_mode_guilds: set[int],
    music_players=None,
) -> None:
    """Save voice state before allowing SIGTERM/SIGINT to terminate the process."""

    def on_shutdown(signum, _frame):
        try:
            connections = save_voice_connections(
                client, state_path, music_mode_guilds, mixed_mode_guilds, music_players
            )
            logger.info("Saved %s voice connection(s) for restart.", len(connections))
        except Exception:
            logger.exception("Could not save voice connections during shutdown")
        finally:
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

    signal.signal(signal.SIGTERM, on_shutdown)
    signal.signal(signal.SIGINT, on_shutdown)


async def persist_voice_connections_loop(
    client,
    state_path: Path,
    music_mode_guilds: set[int],
    mixed_mode_guilds: set[int],
    music_players=None,
    interval: float = 10.0,
    startup_restore_task=None,
) -> None:
    """Periodically checkpoint voice connections so crash recovery has recent state."""
    if startup_restore_task is not None:
        try:
            await asyncio.shield(startup_restore_task)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Voice restore task ended with an error")
    while True:
        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    save_voice_connections,
                    client,
                    state_path,
                    music_mode_guilds,
                    mixed_mode_guilds,
                    music_players,
                ),
                timeout=3.0,
            )
            await asyncio.sleep(interval)
        except asyncio.TimeoutError:
            logger.error("Voice connection checkpoint timed out; continuing without blocking the bot")
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Could not checkpoint voice connections")
            await asyncio.sleep(interval)


async def _restore_music_player(
    guild_id,
    voice_client,
    mode,
    music_snapshot,
    *,
    music_mode_guilds,
    mixed_mode_guilds,
    get_music_player,
    get_mix_settings,
):
    """音楽・ミックスモードの状態を復元する。"""
    music_mode_guilds.add(guild_id)
    mixing_enabled = mode == "mix"
    if mixing_enabled:
        mixed_mode_guilds.add(guild_id)
    else:
        mixed_mode_guilds.discard(guild_id)

    player = get_music_player(guild_id)
    player.bind(
        voice_client,
        mixing_enabled=mixing_enabled,
        mix_settings=get_mix_settings(guild_id),
    )
    restored = await player.restore_restart_snapshot(music_snapshot)
    if (
        not restored
        and isinstance(music_snapshot, dict)
        and (music_snapshot.get("current") or music_snapshot.get("queue"))
        and player.current is None
        and not player.queue
    ):
        raise RuntimeError(f"Saved music could not be restored for guild {guild_id}")


async def restore_voice_connections(
    client,
    state_path: Path,
    music_mode_guilds: set[int],
    mixed_mode_guilds: set[int],
    get_music_player: Callable,
    get_mix_settings: Callable,
    attempt: int = 0,
) -> None:
    """Reconnect saved voice channels, retrying transient Discord failures."""
    if not await asyncio.to_thread(state_path.is_file):
        return
    if attempt == 0:
        await asyncio.sleep(3)

    try:
        connections = json.loads(await asyncio.to_thread(state_path.read_text, encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.exception("Voice reconnect state could not be read")
        connections = []
    if not isinstance(connections, list):
        await asyncio.to_thread(state_path.unlink, missing_ok=True)
        return

    pending = []
    for item in connections:
        try:
            guild_id = int(item["guild_id"])
            channel_id = int(item["channel_id"])
            mode = str(item.get("mode", "voice"))
            if mode not in {"voice", "music", "mix"}:
                mode = "voice"
            guild = client.get_guild(guild_id)
            channel = guild.get_channel(channel_id) if guild else None
            if guild is None or not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                logger.warning(
                    "Voice reconnect skipped: guild or channel not found (%s/%s)",
                    guild_id,
                    channel_id,
                )
                continue
            if guild.voice_client is not None and guild.voice_client.is_connected():
                if mode in {"music", "mix"}:
                    await _restore_music_player(
                        guild.id,
                        guild.voice_client,
                        mode,
                        item.get("music"),
                        music_mode_guilds=music_mode_guilds,
                        mixed_mode_guilds=mixed_mode_guilds,
                        get_music_player=get_music_player,
                        get_mix_settings=get_mix_settings,
                    )
                continue
            if not any(not member.bot for member in channel.members):
                logger.info(
                    "Voice reconnect skipped: no human members (%s/%s)",
                    guild_id,
                    channel_id,
                )
                continue
            voice = await connect_voice_channel(
                channel,
                reason="restart_restore",
                validator=lambda channel=channel: any(not member.bot for member in channel.members),
            )
            if mode in {"music", "mix"}:
                await _restore_music_player(
                    guild.id,
                    voice,
                    mode,
                    item.get("music"),
                    music_mode_guilds=music_mode_guilds,
                    mixed_mode_guilds=mixed_mode_guilds,
                    get_music_player=get_music_player,
                    get_mix_settings=get_mix_settings,
                )
            else:
                music_mode_guilds.discard(guild.id)
                mixed_mode_guilds.discard(guild.id)
            logger.info(
                "Rejoined voice channel: %s / %s (%s)", guild.name, channel.name, mode
            )
        except VoiceConnectionCancelled:
            logger.info("Voice reconnect cancelled: guild=%s channel=%s", guild_id, channel_id)
        except VoicePermissionError as error:
            logger.warning("Voice reconnect skipped due to missing permissions: %s", error)
        except (
            KeyError,
            TypeError,
            ValueError,
            RuntimeError,
            TimeoutError,
            OSError,
            discord.DiscordException,
        ):
            pending.append(item)
            logger.exception("Voice reconnect failed")

    if pending:
        _write_json_atomic(state_path, pending)
        if attempt < 99:
            retry_delay = min(120, 3 * (2 ** min(attempt, 6)))
            logger.info(
                "Voice reconnect retry scheduled: pending=%s attempt=%s/100 delay=%ss",
                len(pending),
                attempt + 2,
                retry_delay,
            )
            await asyncio.sleep(retry_delay)
            await restore_voice_connections(
                client,
                state_path,
                music_mode_guilds,
                mixed_mode_guilds,
                get_music_player,
                get_mix_settings,
                attempt + 1,
            )
    else:
        await asyncio.to_thread(state_path.unlink, missing_ok=True)
