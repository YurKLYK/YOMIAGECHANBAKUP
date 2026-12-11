"""サーバー単位でDiscordのボイス接続を管理する。"""
from src.i18n import ui, ui_join, ui_send

import asyncio
import inspect
import os
import logging
import time
from contextlib import suppress

import discord


logger = logging.getLogger(__name__)


_connection_locks: dict[int, asyncio.Lock] = {}
_failure_counts: dict[tuple[int, int], int] = {}
_retry_after: dict[tuple[int, int], float] = {}
_request_generations: dict[int, int] = {}
_request_invalidation_events: dict[int, asyncio.Event] = {}
_permission_notice_sent_at: dict[tuple[int, int, int], float] = {}
PERMISSION_NOTICE_COOLDOWN_SECONDS = 180.0
_admission_manager = None


_tsukemono_attach = None


def configure_tsukemono_attach(callback) -> None:
    """Register a callback(guild_id, voice_client) for Tsukemono mode.

    Called after every successful connect/reuse/move so packet-arrival
    detection can hook the (possibly new) voice client. ``None`` disables.
    """
    global _tsukemono_attach
    _tsukemono_attach = callback


def _notify_tsukemono_attach(guild_id, voice_client) -> None:
    if _tsukemono_attach is None or voice_client is None:
        return
    try:
        _tsukemono_attach(guild_id, voice_client)
    except Exception:
        logger.exception("tsukemono attach callback failed: guild=%s", guild_id)


def _tsukemono_mode() -> bool:
    return any(
        os.environ.get(key, "").strip().lower() in ("1", "true", "yes", "on")
        for key in ("YOMIAGE_TSUKEMONO", "TSUKEMONO_EDITION")
    )


def configure_admission(manager) -> None:
    global _admission_manager
    _admission_manager = manager


class VoiceConnectionCancelled(RuntimeError):
    """待機中または接続中の要求が不要になった場合に送出する。"""


class VoiceConnectionBackoff(RuntimeError):
    """接続失敗後の待機期間中に自動接続を抑止する場合に送出する。"""


class VoicePermissionError(RuntimeError):
    """指定されたボイスチャンネルを閲覧または接続できない場合に送出する。"""

    def __init__(self, channel, missing: list[str]):
        self.channel = channel
        self.missing = missing
        super().__init__(
            ui('ui.e0f736e74a86', v0=channel.id, v1=ui_join(', ', missing))
        )


def check_voice_permissions(channel) -> None:
    me = getattr(channel.guild, "me", None)
    if me is None:
        return
    permissions = channel.permissions_for(me)
    missing = []
    if not permissions.view_channel:
        missing.append(ui('ui.da26085f367d'))
    if not permissions.connect:
        missing.append(ui('ui.5119847c0093'))
    if missing:
        raise VoicePermissionError(channel, missing)


async def notify_voice_permission_error(member, error: VoicePermissionError) -> bool:
    """不足しているVC権限を、要求したメンバーへDMで通知する。"""
    key = (error.channel.guild.id, error.channel.id, member.id)
    now = time.monotonic()
    if now - _permission_notice_sent_at.get(key, float("-inf")) < PERMISSION_NOTICE_COOLDOWN_SECONDS:
        return False
    try:
        await ui_send(member.send, ui('ui.1f2dd3b22f5c', v0=error.channel.guild.name, v1=error))
    except (discord.Forbidden, discord.HTTPException):
        logger.info("voice permission DM unavailable: %s member=%s", _channel_label(error.channel), member.id)
        return False
    _permission_notice_sent_at[key] = now
    return True


def _channel_label(channel) -> str:
    return ui('ui.845a0932fbd0', v0=channel.guild.id, v1=channel.id)


async def _request_is_valid(validator) -> bool:
    if validator is None:
        return True
    result = validator()
    if inspect.isawaitable(result):
        result = await result
    return bool(result)


async def _request_is_current(guild_id, generation, validator) -> bool:
    return (
        generation == _request_generations.get(guild_id, 0)
        and await _request_is_valid(validator)
    )


async def _disconnect_stale_client(guild) -> None:
    stale_client = guild.voice_client
    if stale_client is None:
        return
    with suppress(discord.DiscordException, TimeoutError):
        await stale_client.disconnect(force=True)


async def _connect_until_invalidated(
    channel,
    connect_options,
    invalidation_event,
    *,
    reason,
):
    """Discordの接続処理を実行し、新しい要求が来たら中断する。"""
    connect_task = asyncio.create_task(channel.connect(**connect_options))
    invalidation_task = asyncio.create_task(invalidation_event.wait())
    try:
        completed_tasks, _ = await asyncio.wait(
            {connect_task, invalidation_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if invalidation_task in completed_tasks and connect_task not in completed_tasks:
            logger.info(
                "voice connect cancelled: %s reason=%s stage=connecting",
                _channel_label(channel),
                reason,
            )
            connect_task.cancel()
            await asyncio.gather(connect_task, return_exceptions=True)
            await _disconnect_stale_client(channel.guild)
            raise VoiceConnectionCancelled(ui('ui.dfe14d4b714e'))
        return await connect_task
    finally:
        for task in (connect_task, invalidation_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(connect_task, invalidation_task, return_exceptions=True)


def _record_failure(key: tuple[int, int]) -> float:
    failures = _failure_counts.get(key, 0) + 1
    _failure_counts[key] = failures
    delay = min(120.0, 30.0 * (2 ** (failures - 1)))
    _retry_after[key] = time.monotonic() + delay
    return delay


def _record_success(key: tuple[int, int]) -> None:
    _failure_counts.pop(key, None)
    _retry_after.pop(key, None)


def invalidate_voice_requests(guild_id: int, *, reason: str) -> int:
    """Invalidate queued/in-progress connection requests for one guild."""

    generation = _request_generations.get(guild_id, 0) + 1
    _request_generations[guild_id] = generation
    previous_event = _request_invalidation_events.get(guild_id)
    if previous_event is not None:
        previous_event.set()
    _request_invalidation_events[guild_id] = asyncio.Event()
    logger.info(
        "voice requests invalidated: guild=%s generation=%s reason=%s",
        guild_id,
        generation,
        reason,
    )
    return generation


async def connect_voice_channel(
    channel,
    *,
    timeout: float = 8.0,  # noqa: ASYNC109 - discord の接続処理へ渡す値
    retries: int = 1,
    retry_delay: float = 1.0,
    validator=None,
    respect_backoff: bool = False,
    reason: str = "unspecified",
    cls=None,
    requester=None,
):
    """サーバーごとに接続を直列化し、回数を制限して再試行する。

    ``validator`` はロック取得後と各再試行の前に確認する。自動参加を起こした
    メンバーがすでに退出・移動している場合に、古い要求が接続を開始するのを防ぐ。
    ``respect_backoff`` は自動接続向けで、ユーザーが明示した接続要求は
    失敗後すぐに再試行できる。
    """

    guild = channel.guild
    channel_key = (guild.id, channel.id)
    request_generation = _request_generations.get(guild.id, 0)
    invalidation_event = _request_invalidation_events.setdefault(
        guild.id, asyncio.Event()
    )
    lock = _connection_locks.setdefault(guild.id, asyncio.Lock())
    logger.info("voice connect queued: %s reason=%s", _channel_label(channel), reason)
    async with lock:
        if not await _request_is_current(guild.id, request_generation, validator):
            logger.info(
                "voice connect cancelled: %s reason=%s stage=after_lock",
                _channel_label(channel),
                reason,
            )
            raise VoiceConnectionCancelled(ui('ui.682828385f05'))

        existing = guild.voice_client
        if existing is not None and existing.is_connected():
            if existing.channel.id == channel.id:
                _record_success(channel_key)
                logger.info("voice connect reused: %s reason=%s", _channel_label(channel), reason)
                _notify_tsukemono_attach(guild.id, existing)
                return existing
            raise RuntimeError(ui('ui.090ed90f8255'))

        if respect_backoff:
            remaining = _retry_after.get(channel_key, 0.0) - time.monotonic()
            if remaining > 0:
                logger.info(
                    "voice connect suppressed: %s reason=%s retry_after=%.1fs",
                    _channel_label(channel),
                    reason,
                    remaining,
                )
                raise VoiceConnectionBackoff(
                    ui('ui.1f429282136c', v0=max(1, round(remaining)))
                )

        try:
            check_voice_permissions(channel)
        except VoicePermissionError:
            # 自動参加はVCへの入室ごとに呼ばれるため、権限不足のままでは
            # 同じチャンネルへの接続試行とエラーログが連続する。
            # 明示コマンドは従来どおり即時に権限エラーを返す。
            if respect_backoff:
                cooldown = _record_failure(channel_key)
                logger.warning(
                    "voice connect permission cooldown: %s reason=%s delay=%.0fs",
                    _channel_label(channel),
                    reason,
                    cooldown,
                )
            raise

        admission = await _admission_manager.acquire(
            channel,
            validator=lambda: _request_is_current(guild.id, request_generation, validator),
            reason=reason, requester=requester,
        ) if _admission_manager is not None else None
        try:
            attempts = max(1, int(retries) + 1)
            for attempt in range(attempts):
                if not await _request_is_current(guild.id, request_generation, validator):
                    logger.info(
                        "voice connect cancelled: %s reason=%s stage=attempt_%s",
                        _channel_label(channel),
                        reason,
                        attempt + 1,
                    )
                    raise VoiceConnectionCancelled(ui('ui.6198f30c7272'))
                stale = guild.voice_client
                if stale is not None:
                    logger.info(
                        "voice stale client cleanup: %s reason=%s attempt=%s/%s",
                        _channel_label(channel),
                        reason,
                        attempt + 1,
                        attempts,
                    )
                    await _disconnect_stale_client(guild)
                try:
                    logger.info(
                        "voice connect start: %s reason=%s attempt=%s/%s",
                        _channel_label(channel),
                        reason,
                        attempt + 1,
                        attempts,
                    )
                    connect_options = {"timeout": timeout, "reconnect": True}
                    if _tsukemono_mode():
                        # Tsukemono packet detection needs other members'
                        # voice packets, so the bot must not join deafened.
                        connect_options["self_deaf"] = False
                    if cls is not None:
                        connect_options["cls"] = cls
                    voice = await _connect_until_invalidated(
                        channel,
                        connect_options,
                        invalidation_event,
                        reason=reason,
                    )
                    if not await _request_is_current(guild.id, request_generation, validator):
                        logger.info(
                            "voice connect cancelled: %s reason=%s stage=after_connect",
                            _channel_label(channel),
                            reason,
                        )
                        with suppress(discord.DiscordException, TimeoutError):
                            await voice.disconnect(force=True)
                        raise VoiceConnectionCancelled(
                            ui('ui.67cc5d713fdd')
                        )
                    if admission is not None:
                        try:
                            await admission.commit()
                        except Exception:
                            with suppress(discord.DiscordException, TimeoutError):
                                await voice.disconnect(force=True)
                            raise
                    _record_success(channel_key)
                    logger.info(
                        "voice connect success: %s reason=%s attempt=%s/%s",
                        _channel_label(channel),
                        reason,
                        attempt + 1,
                        attempts,
                    )
                    _notify_tsukemono_attach(guild.id, voice)
                    return voice
                except (TimeoutError, discord.ConnectionClosed, OSError) as error:
                    logger.warning(
                        "voice connect timeout: %s reason=%s attempt=%s/%s error=%s: %s",
                        _channel_label(channel),
                        reason,
                        attempt + 1,
                        attempts,
                        type(error).__name__,
                        error,
                    )
                    stale = guild.voice_client
                    if stale is not None:
                        await _disconnect_stale_client(guild)
                    if attempt + 1 >= attempts:
                        cooldown = _record_failure(channel_key)
                        logger.warning(
                            "voice connect cooldown: %s reason=%s delay=%.0fs",
                            _channel_label(channel),
                            reason,
                            cooldown,
                        )
                        raise RuntimeError(
                            ui('ui.84df159e1767')
                        ) from error
                    delay = max(0.0, retry_delay)
                    logger.info(
                        "voice connect retry scheduled: %s reason=%s delay=%.1fs",
                        _channel_label(channel),
                        reason,
                        delay,
                    )
                    try:
                        await asyncio.wait_for(
                            invalidation_event.wait(),
                            timeout=delay,
                        )
                    except TimeoutError:
                        pass

        except BaseException:
            if admission is not None:
                try:
                    await admission.release()
                except Exception:
                    logger.exception("Congestion slot release failed after connection error: guild=%s", guild.id)
            raise

async def move_voice_channel(guild, channel, *, reason: str, validator=None):
    """接続・切断と競合しないように、既存のVCを別チャンネルへ移動する。"""

    invalidate_voice_requests(guild.id, reason=ui('ui.2dbc0f36ca41', v0=reason))
    lock = _connection_locks.setdefault(guild.id, asyncio.Lock())
    async with lock:
        if not await _request_is_valid(validator):
            raise VoiceConnectionCancelled(ui('ui.1ec779d25290'))
        check_voice_permissions(channel)
        voice = guild.voice_client
        if voice is None or not voice.is_connected():
            raise RuntimeError(ui('ui.efba6a3fdc6c'))
        if voice.channel.id == channel.id:
            _notify_tsukemono_attach(guild.id, voice)
            return voice
        logger.info("voice move requested: guild=%s from=%s to=%s reason=%s", guild.id, voice.channel.id, channel.id, reason)
        await voice.move_to(channel)
        logger.info("voice move success: guild=%s channel=%s reason=%s", guild.id, channel.id, reason)
        _notify_tsukemono_attach(guild.id, voice)
        return voice


async def disconnect_voice_channel(guild, *, reason: str) -> bool:
    """待機中または進行中の接続要求を無効化してから切断する。"""

    invalidate_voice_requests(guild.id, reason=ui('ui.5843b912d349', v0=reason))
    lock = _connection_locks.setdefault(guild.id, asyncio.Lock())
    async with lock:
        voice = guild.voice_client
        if voice is None:
            return False
        logger.info("voice disconnect requested: guild=%s channel=%s reason=%s", guild.id, getattr(voice.channel, "id", None), reason)
        try:
            await voice.disconnect(force=True)
        except (discord.DiscordException, TimeoutError) as error:
            logger.warning("voice disconnect failed: guild=%s channel=%s reason=%s error=%s: %s", guild.id, getattr(voice.channel, "id", None), reason, type(error).__name__, error)
            return False
        logger.info("voice disconnect success: guild=%s reason=%s", guild.id, reason)
        if _admission_manager is not None:
            try:
                await _admission_manager.release(guild.id)
            except Exception:
                logger.exception("Congestion slot release failed: guild=%s", guild.id)
        return True
