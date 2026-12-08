"""ボイス状態イベントに伴う自動接続と後片付けを扱う。"""
import asyncio
import logging
import os
import time
import unicodedata
from collections import deque
from datetime import datetime, timezone

import discord

from src.custom_emojis import render as ui_emoji
from src.i18n import ui, ui_join, ui_send
from src.voice_connection import (
    VoiceConnectionBackoff,
    VoiceConnectionCancelled,
    VoicePermissionError,
    connect_voice_channel,
    disconnect_voice_channel,
    notify_voice_permission_error,
)
from src.romaji_reading import convert_romaji_words
from src.rate_limiter import SlidingWindowLimiter
from src.system_message_format import format_system_message


logger = logging.getLogger(__name__)
_DEFAULT_VOICE_MEMBER_TEMPLATE = ui('ui.e7230b108e1d')

AUTOJOIN_PROMPT_COOLDOWN_SECONDS = 180.0
_autojoin_prompt_last_sent: dict[int, float] = {}


def _autojoin_prompt_on_cooldown(guild_id: int, *, now: float | None = None) -> bool:
    """Keep repeated VC joins from producing channel-notification spam."""
    current = time.monotonic() if now is None else now
    previous = _autojoin_prompt_last_sent.get(guild_id)
    return previous is not None and current - previous < AUTOJOIN_PROMPT_COOLDOWN_SECONDS


def _mark_autojoin_prompt_sent(guild_id: int, *, now: float | None = None) -> None:
    _autojoin_prompt_last_sent[guild_id] = time.monotonic() if now is None else now


EMPTY_CHANNEL_GRACE_SECONDS = 10.0
VOICE_FLAP_WINDOW_SECONDS = 60.0
VOICE_FLAP_EVENT_THRESHOLD = 3
VOICE_DUPLICATE_DISCONNECT_DEDUPE_SECONDS = 10.0
VOICE_FLAP_NOTICE_COOLDOWN_SECONDS = 15 * 60.0
_empty_channel_disconnect_tasks: dict[int, asyncio.Task] = {}
_bot_voice_transitions: dict[int, deque] = {}
_voice_flap_notice_after: dict[int, float] = {}
_member_notice_limiter = SlidingWindowLimiter(
    window_seconds=30,
    limits={"user": 4, "guild": 20},
)


def _record_bot_voice_transition(
    guild_id: int,
    before_channel_id: int | None,
    after_channel_id: int | None,
    *,
    now: float | None = None,
    occurred_at: datetime | None = None,
) -> str | None:
    """Return a diagnostic after repeated unexpected bot disconnects."""

    if before_channel_id == after_channel_id:
        return None
    now = time.monotonic() if now is None else now
    transitions = _bot_voice_transitions.setdefault(guild_id, deque(maxlen=12))
    # Discord.py は一度のVC WebSocket切断中に、同じ channel -> None を
    # 複数回通知することがある。再接続中の重複を別障害として数えない。
    if transitions:
        last_time, last_source, last_destination = transitions[-1]
        if (
            now - last_time < VOICE_DUPLICATE_DISCONNECT_DEDUPE_SECONDS
            and last_source == before_channel_id
            and last_destination == after_channel_id
        ):
            logger.info(
                "duplicate bot voice transition ignored: guild=%s channel=%s age=%.1fs",
                guild_id,
                before_channel_id,
                max(0.0, now - last_time),
            )
            return None
    transitions.append((now, before_channel_id, after_channel_id))
    cutoff = now - VOICE_FLAP_WINDOW_SECONDS
    while transitions and transitions[0][0] < cutoff:
        transitions.popleft()
    if (
        len(transitions) < VOICE_FLAP_EVENT_THRESHOLD
        or now < _voice_flap_notice_after.get(guild_id, 0.0)
    ):
        return None

    _voice_flap_notice_after[guild_id] = now + VOICE_FLAP_NOTICE_COOLDOWN_SECONDS
    event_time = occurred_at or datetime.now(timezone.utc)
    timestamp = event_time.astimezone(timezone.utc).isoformat(timespec="seconds")
    trace_id = ui('ui.0c4a369232d2', v0=guild_id, v1=int(event_time.timestamp()))
    recent = ui_join(",", (
        ui('ui.932f3371c91e', v0=source or '-', v1=destination or '-')
        for _, source, destination in transitions
    ))
    return ui_join("\n", (
            ui('ui.4d27e7c51e36', v0=trace_id),
            ui('ui.d2776d260ce7', v0=timestamp),
            ui('ui.3e8a06e695cd', v0=guild_id),
            ui('ui.fabf4a0aa2dc', v0=len(transitions), v1=int(VOICE_FLAP_WINDOW_SECONDS)),
            ui('ui.ebd89eda7350', v0=recent),
        ))


def _voice_diagnostic_channel(guild, user_data_db):
    me = guild.me
    if me is None:
        return None
    configured_id = user_data_db.get_guild_read_channel(guild.id)
    configured = guild.get_channel(configured_id) if configured_id else None
    candidates = [configured, guild.system_channel, *guild.text_channels]
    seen = set()
    for channel in candidates:
        if channel is None or channel.id in seen:
            continue
        seen.add(channel.id)
        permissions = channel.permissions_for(me)
        if permissions.send_messages and permissions.embed_links:
            return channel
    return None


async def _send_voice_instability_notice(
    guild,
    diagnostic: str,
    *,
    user_data_db,
    support_server_url: str,
    anomaly_reporter=None,
) -> None:
    logger.warning("voice instability detected: guild=%s\n%s", guild.id, diagnostic)
    if anomaly_reporter is not None:
        await anomaly_reporter.report(
            "voice_connection_flapping",
            ui('ui.354e5570061b'),
            guild=guild,
            details=diagnostic,
        )
    channel = _voice_diagnostic_channel(guild, user_data_db)
    if channel is None:
        logger.warning("voice instability notice skipped: guild=%s reason=no_channel", guild.id)
        return
    embed = discord.Embed(
        title=ui('ui.30bc34e21f2c'),
        description=(
            ui('ui.6a1efced33ac')
            + "\nDiscordの音声サーバーまたは通信経路が一時的に不安定な可能性があります。"
            + "\n少し待ってからもう一度接続してください。"
        ),
        color=discord.Color.orange(),
    )
    embed.add_field(name=ui('ui.e254b011d503'), value=ui('ui.43d873afabb5', v0=diagnostic), inline=False)
    view = discord.ui.View()
    if support_server_url:
        view.add_item(
            discord.ui.Button(
                label=ui('ui.b2134773de4c'),
                url=support_server_url,
            )
        )
    try:
        await ui_send(channel.send, embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException):
        logger.exception("voice instability notice failed: guild=%s", guild.id)


def _cancel_empty_channel_disconnect(guild_id: int, *, reason: str) -> None:
    task = _empty_channel_disconnect_tasks.pop(guild_id, None)
    if task is not None and not task.done():
        task.cancel()
        logger.info("voice empty-channel disconnect cancelled: guild=%s reason=%s", guild_id, reason)


async def _voice_disconnect_was_transient(
    guild,
    disconnected_client,
    *,
    grace_seconds: float = 5.0,
) -> bool:
    await asyncio.sleep(grace_seconds)
    current = guild.voice_client
    return current is not None and (
        current is not disconnected_client or current.is_connected()
    )


def _has_human_members(channel) -> bool:
    return any(not voice_member.bot for voice_member in channel.members)


def _has_human_members_after_update(channel, member, after) -> bool:
    """Check occupancy without relying on Discord's member-cache timing.

    A voice-state event can arrive while channel.members still contains the
    member who just left. Treat that member according to after.channel so the
    final human leaving always starts the disconnect timer.
    """

    channel_id = getattr(channel, "id", None)
    after_channel_id = getattr(getattr(after, "channel", None), "id", None)
    for voice_member in channel.members:
        if voice_member.bot:
            continue
        if voice_member.id == member.id and after_channel_id != channel_id:
            continue
        return True
    return False


def _voice_member_notice(member, *, joined: bool, template=_DEFAULT_VOICE_MEMBER_TEMPLATE) -> str:
    raw_name = getattr(member, "display_name", None) or getattr(member, "name", "")
    normalized = unicodedata.normalize("NFKC", str(raw_name))
        # Discord の名前に絵文字や制御文字が含まれると OpenJTalk が失敗することがある。
        # 発音可能な文字だけを残し、何も残らない場合は一般的な呼び方を使う。
    name = ui_join("", (
        character
        for character in normalized
        if unicodedata.category(character)[0] in {"L", "N"}
        or character in {" ", "_", "-", "ー"}
    )).strip()[:32]
    if not name:
        name = ui('ui.e6073ae328e6')
    name = convert_romaji_words(name)
    action = ui('ui.6800a9f6bb39') if joined else ui('ui.feecb1e6adec')
    return format_system_message(
        template,
        ui('ui.e7230b108e1d'),
        name=name,
        action=action,
    )[:200]


def _schedule_voice_member_notice(member, *, joined: bool, schedule_play_text) -> bool:
    """Admit a rate-limited notice event, including intentionally silent joins.

    True also lets the caller play a separately configured entry MP3 when the
    spoken entry notice is disabled; the MP3 has its own existing setting.
    """
    if schedule_play_text is None:
        return False
    if not _member_notice_limiter.allow((member.guild.id, member.id), member.guild.id):
        logger.info(
            "voice member notice rate limit reached: guild=%s member=%s event=%s",
            member.guild.id,
            member.id,
            "join" if joined else "leave",
        )
        return False
    try:
        from src import user_data_db
        if joined and not user_data_db.get_guild_join_notice_enabled(member.guild.id):
            return True
        template = user_data_db.get_system_message_template(
            member.guild.id, "member_join" if joined else "member_leave"
        )
    except Exception:
        logger.exception("voice member notice template fallback: guild=%s", member.guild.id)
        template = ui('ui.e7230b108e1d')
    text = _voice_member_notice(member, joined=joined, template=template)
    accepted = bool(
        schedule_play_text(member.guild, text, allow_music=True)
    )
    logger.info(
        "voice member notice: guild=%s member=%s event=%s queued=%s text=%r",
        member.guild.id,
        member.id,
        "join" if joined else "leave",
        accepted,
        text,
    )
    return accepted


def _schedule_join_sound(member, *, database, guild_tts_manager, ffmpeg_path) -> bool:
    """Queue the server's optional MP3 after a member joins the active VC."""
    try:
        path = database.get_guild_join_sound(member.guild.id)
    except Exception:
        logger.exception("join sound lookup failed: guild=%s", member.guild.id)
        return False
    voice = member.guild.voice_client
    if not path or voice is None or not voice.is_connected() or not os.path.isfile(path):
        return False
    try:
        return bool(
            guild_tts_manager.enqueue(
                voice,
                member.guild,
                discord.FFmpegPCMAudio(path, executable=ffmpeg_path),
                priority=1,
            )
        )
    except (discord.DiscordException, OSError):
        logger.exception("join sound queue failed: guild=%s", member.guild.id)
        return False


async def _schedule_notice_when_voice_ready(
    member,
    *,
    joined: bool,
    channel_id: int,
    schedule_play_text,
) -> None:
    """Wait for Discord's voice handshake before queuing an auto-join notice."""

    for _ in range(50):
        voice_client = member.guild.voice_client
        if (
            voice_client is not None
            and voice_client.is_connected()
            and getattr(getattr(voice_client, "channel", None), "id", None)
            == channel_id
        ):
            _schedule_voice_member_notice(
                member,
                joined=joined,
                schedule_play_text=schedule_play_text,
            )
            return
        await asyncio.sleep(0.1)
    logger.warning(
        "voice member notice skipped: guild=%s member=%s reason=voice_not_ready",
        member.guild.id,
        member.id,
    )


def _schedule_empty_channel_disconnect(
    guild,
    channel,
    *,
    guild_tts_manager,
    grace_seconds: float = EMPTY_CHANNEL_GRACE_SECONDS,
) -> None:
    _cancel_empty_channel_disconnect(guild.id, reason="rescheduled")

    async def disconnect_if_still_empty():
        try:
            logger.info(
                "voice empty-channel grace started: guild=%s channel=%s delay=%.1fs",
                guild.id,
                channel.id,
                grace_seconds,
            )
            await asyncio.sleep(grace_seconds)
            voice_client = guild.voice_client
            if (
                voice_client is None
                or voice_client.channel is None
                or voice_client.channel.id != channel.id
            ):
                logger.info(
                    "voice empty-channel disconnect skipped: guild=%s channel=%s reason=connection_changed",
                    guild.id,
                    channel.id,
                )
                return
            if _has_human_members(voice_client.channel):
                logger.info(
                    "voice empty-channel disconnect skipped: guild=%s channel=%s reason=member_returned",
                    guild.id,
                    channel.id,
                )
                return
            guild_tts_manager.clear(guild.id, voice_client)
            await disconnect_voice_channel(
                guild,
                reason="empty_channel_after_grace",
            )
        except asyncio.CancelledError:
            raise
        except (discord.DiscordException, TimeoutError):
            logger.exception(
                "voice disconnect failed: guild=%s channel=%s reason=empty_channel",
                guild.id,
                channel.id,
            )
        finally:
            current = _empty_channel_disconnect_tasks.get(guild.id)
            if current is asyncio.current_task():
                _empty_channel_disconnect_tasks.pop(guild.id, None)

    _empty_channel_disconnect_tasks[guild.id] = asyncio.create_task(
        disconnect_if_still_empty(),
        name=ui('ui.d01bfd13f2be', v0=guild.id),
    )


async def _handle_bot_disconnect(
    guild,
    before_channel,
    disconnected_client,
    *,
    user_data_db,
    guild_tts_manager,
    music_mode_guilds,
    mixed_mode_guilds,
    music_players,
    reset_slow_tts_notice,
    reset_voice_session,
    support_server_url,
    anomaly_reporter,
):
    """Clear voice-session state after a confirmed bot disconnect."""
    # discord.py は WebSocket の再接続中に channel=None を通知する場合がある。
    # 音楽・ミックス状態を消す前に短時間だけ再接続を待つ。
    if await _voice_disconnect_was_transient(guild, disconnected_client):
        current_voice_client = guild.voice_client
        logger.info(
            "transient bot disconnect ignored: guild=%s old_channel=%s current_channel=%s",
            guild.id,
            getattr(before_channel, "id", None),
            getattr(current_voice_client.channel, "id", None),
        )
        return

    voice_client = guild.voice_client
    if voice_client is not None and voice_client.is_connected():
        logger.info(
            "stale bot disconnect event ignored: guild=%s old_channel=%s current_channel=%s",
            guild.id,
            getattr(before_channel, "id", None),
            getattr(voice_client.channel, "id", None),
        )
        return

    # 自動参加後に最後の人が退出した場合は接続障害ではない。
    # リスナーが残った状態で切断された場合だけ障害として記録する。
    empty_disconnect = _empty_channel_disconnect_tasks.get(guild.id)
    if (
        before_channel is not None
        and not (empty_disconnect is not None and not empty_disconnect.done())
        and _has_human_members(before_channel)
    ):
        diagnostic = _record_bot_voice_transition(
            guild.id,
            before_channel.id,
            None,
        )
        if diagnostic is not None:
            notice_task = asyncio.create_task(
                _send_voice_instability_notice(
                    guild,
                    diagnostic,
                    user_data_db=user_data_db,
                    support_server_url=support_server_url,
                    anomaly_reporter=anomaly_reporter,
                ),
                name=ui('ui.f3dc6dcd7753', v0=guild.id),
            )
            watch_task = getattr(anomaly_reporter, "watch_task", None)
            if callable(watch_task):
                watch_task(notice_task, "voice_instability_notice")

    _cancel_empty_channel_disconnect(guild.id, reason="bot_disconnected")
    logger.info(
        "voice disconnected: guild=%s channel=%s reason=voice_state_update",
        guild.id,
        getattr(before_channel, "id", None),
    )
    if reset_slow_tts_notice is not None:
        reset_slow_tts_notice(guild.id)
    if reset_voice_session is not None:
        reset_voice_session(guild.id, reason="bot_disconnected")
    guild_tts_manager.clear(guild.id, voice_client)
    music_mode_guilds.discard(guild.id)
    mixed_mode_guilds.discard(guild.id)
    player = music_players.pop(guild.id, None)
    if player:
        player.close()


def _handle_connected_channel_member_change(
    member,
    before,
    after,
    voice_client,
    *,
    user_data_db,
    guild_tts_manager,
    schedule_play_text,
    ffmpeg_path,
):
    """Handle notices and empty-channel cleanup for the bot's current VC."""
    voice_channel = voice_client.channel if voice_client is not None else None
    voice_channel_id = getattr(voice_channel, "id", None)
    before_channel_id = getattr(before.channel, "id", None)
    after_channel_id = getattr(after.channel, "id", None)
    left_connected_channel = (
        voice_channel_id is not None
        and before_channel_id == voice_channel_id
        and after_channel_id != voice_channel_id
    )
    joined_connected_channel = (
        voice_channel_id is not None
        and after_channel_id == voice_channel_id
        and before_channel_id != voice_channel_id
    )

    if (
        voice_client is not None
        and voice_channel is not None
        and after_channel_id == voice_channel_id
    ):
        _cancel_empty_channel_disconnect(member.guild.id, reason="human_joined")

    if (
        schedule_play_text is not None
        and voice_client is not None
        and voice_client.is_connected()
        and (joined_connected_channel or left_connected_channel)
    ):
        notice_accepted = _schedule_voice_member_notice(
            member,
            joined=joined_connected_channel,
            schedule_play_text=schedule_play_text,
        )
        if joined_connected_channel and notice_accepted:
            _schedule_join_sound(
                member,
                database=user_data_db,
                guild_tts_manager=guild_tts_manager,
                ffmpeg_path=ffmpeg_path,
            )

    # 短い再接続やチャンネル移動が落ち着くまで、空チャンネルからの退出を待つ。
    if (
        voice_client is not None
        and voice_channel is not None
        and before_channel_id == voice_channel_id
        and not _has_human_members_after_update(voice_channel, member, after)
    ):
        _schedule_empty_channel_disconnect(
            member.guild,
            voice_channel,
            guild_tts_manager=guild_tts_manager,
        )
        return True
    return False


def _resolve_autojoin_prompt_channel(guild, voice_channel, configured_channel_id):
    """明示先を優先し、未設定なら従来どおり接続先VCのチャットを使う。"""
    if configured_channel_id not in (None, 0):
        channel = guild.get_channel(int(configured_channel_id))
        source = "configured"
    else:
        channel = voice_channel
        source = "voice_channel"
    if channel is None:
        logger.warning(
            "autojoin prompt destination missing: guild=%s voice_channel=%s configured_channel=%s source=%s",
            guild.id, getattr(voice_channel, "id", None), configured_channel_id, source,
        )
        return None
    try:
        can_send = bool(channel.permissions_for(guild.me).send_messages)
    except (AttributeError, discord.HTTPException) as error:
        logger.warning(
            "autojoin prompt permission check failed: guild=%s channel=%s source=%s error=%s",
            guild.id, getattr(channel, "id", None), source, error,
        )
        return None
    if not can_send:
        logger.warning(
            "autojoin prompt destination lacks send permission: guild=%s channel=%s source=%s",
            guild.id, getattr(channel, "id", None), source,
        )
        return None
    logger.info(
        "autojoin prompt destination resolved: guild=%s voice_channel=%s channel=%s source=%s",
        guild.id, getattr(voice_channel, "id", None), getattr(channel, "id", None), source,
    )
    return channel


async def _send_autojoin_mode_prompt(
    member,
    voice_channel,
    *,
    pending_autojoin_choices,
    user_data_db,
    autojoin_mode_view,
    notification_channel_id=None,
):
    """モード選択を通知し、送信競合時に無効なビューを片付ける。"""
    guild = member.guild
    text_channel = _resolve_autojoin_prompt_channel(
        guild, voice_channel, notification_channel_id
    )
    if text_channel is None:
        return False

    request_token = object()
    pending_autojoin_choices[guild.id] = (
        request_token,
        member.id,
        voice_channel.id,
    )
    embed = discord.Embed(
        title=ui('ui.d87a48ba23fa'),
        description=(
            ui(
                'ui.b1a90a91270a',
                v0=member.mention,
                v1=voice_channel.name,
                v2=ui_emoji('🎵'),
                v3=ui_emoji('🎚️'),
            )
        ),
        color=0x38D878,
    )
    try:
        view = autojoin_mode_view(member, voice_channel, request_token)
        message = await ui_send(
            text_channel.send,
            embed=embed,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        pending = pending_autojoin_choices.get(guild.id)
        if pending is not None and pending[0] is request_token:
            pending_autojoin_choices[guild.id] = (*pending[:3], message)
            view.message = message
            _mark_autojoin_prompt_sent(guild.id)
            logger.info(
                "autojoin prompt sent: guild=%s voice_channel=%s channel=%s message=%s",
                guild.id, voice_channel.id, text_channel.id, getattr(message, "id", None),
            )
        else:
            # 送信中に退出した場合、選択できないビューだけが残らないよう削除する。
            try:
                await message.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                logger.debug(
                    "stale autojoin choice cleanup failed: guild=%s member=%s",
                    guild.id,
                    member.id,
                    exc_info=True,
                )
    except (discord.Forbidden, discord.HTTPException) as error:
        pending = pending_autojoin_choices.get(guild.id)
        if pending is not None and pending[0] is request_token:
            pending_autojoin_choices.pop(guild.id, None)
        logger.warning(
            "autojoin prompt send failed: guild=%s voice_channel=%s channel=%s error=%s",
            guild.id, voice_channel.id, getattr(text_channel, "id", None), error,
            exc_info=True,
        )
        return False
    return True


async def _connect_for_autojoin(
    member, after, mode, *, user_data_db, guild_tts_manager,
    music_mode_guilds, mixed_mode_guilds, music_players,
    get_music_player, schedule_play_text, ffmpeg_path,
):
    """接続後にモードと入室通知を設定し、失敗時の音声状態を片付ける。"""
    voice = None
    try:
        target_channel = after.channel

        def autojoin_still_valid():
            current_member = member.guild.get_member(member.id)
            effective_getter = getattr(
                user_data_db, "get_effective_autojoin_settings", None
            )
            enabled = (
                effective_getter(member.guild.id, target_channel.id)["enabled"]
                if callable(effective_getter)
                else user_data_db.get_guild_autojoin(member.guild.id)
            )
            return (
                current_member is not None
                and current_member.voice is not None
                and current_member.voice.channel is not None
                and current_member.voice.channel.id == target_channel.id
                and enabled
            )

        logger.info(
            "autojoin requested: guild=%s channel=%s member=%s mode=%s",
            member.guild.id,
            target_channel.id,
            member.id,
            mode,
        )
        voice = await connect_voice_channel(
            target_channel,
            validator=autojoin_still_valid,
            respect_backoff=True,
            reason=ui('ui.f7309cbae0fc', v0=member.id, v1=mode),
            requester=member,
        )
        if mode in {"music", "mix"}:
            music_mode_guilds.add(member.guild.id)
            mixing_enabled = mode == "mix"
            if mixing_enabled:
                mixed_mode_guilds.add(member.guild.id)
            else:
                mixed_mode_guilds.discard(member.guild.id)
            get_music_player(member.guild.id).bind(
                voice,
                mixing_enabled=mixing_enabled,
                mix_settings=user_data_db.get_guild_mix_settings(member.guild.id),
            )
        else:
            music_mode_guilds.discard(member.guild.id)
            mixed_mode_guilds.discard(member.guild.id)
        # 自動参加の契機となったイベント時点では、再生可能な VoiceClient がまだない。
        # 接続とモード設定を終えてから入室通知を行う。
        notice_accepted = _schedule_voice_member_notice(
            member,
            joined=True,
            schedule_play_text=schedule_play_text,
        )
        if notice_accepted:
            _schedule_join_sound(
                member,
                database=user_data_db,
                guild_tts_manager=guild_tts_manager,
                ffmpeg_path=ffmpeg_path,
            )
    except VoiceConnectionCancelled as error:
        logger.info(
            "autojoin cancelled: guild=%s channel=%s member=%s error=%s",
            member.guild.id,
            getattr(after.channel, "id", None),
            member.id,
            error,
        )
    except VoiceConnectionBackoff as error:
        logger.warning(
            "autojoin suppressed: guild=%s channel=%s member=%s error=%s",
            member.guild.id,
            getattr(after.channel, "id", None),
            member.id,
            error,
        )
    except (
        discord.ClientException,
        discord.Forbidden,
        discord.HTTPException,
        RuntimeError,
        TimeoutError,
    ) as error:
        if isinstance(error, VoicePermissionError):
            await notify_voice_permission_error(member, error)
        music_mode_guilds.discard(member.guild.id)
        mixed_mode_guilds.discard(member.guild.id)
        player = music_players.pop(member.guild.id, None)
        if player:
            player.close()
        if voice is not None and voice.is_connected():
            await disconnect_voice_channel(
                member.guild,
                reason=ui('ui.3a0445ecfe05', v0=member.id),
            )
        logger.exception(
            "autojoin failed: guild=%s channel=%s member=%s mode=%s",
            member.guild.id,
            getattr(after.channel, "id", None),
            member.id,
            mode,
        )


async def handle_voice_state_update(
    member,
    before,
    after,
    *,
    client,
    user_data_db,
    guild_tts_manager,
    music_mode_guilds,
    mixed_mode_guilds,
    music_players,
    pending_autojoin_choices,
    get_music_player,
    autojoin_mode_view,
    schedule_play_text=None,
    reset_slow_tts_notice=None,
    reset_voice_session=None,
    support_server_url="",
    anomaly_reporter=None,
    ffmpeg_path="ffmpeg",
):
    if member.guild is None:
        return
    if anomaly_reporter is None:
        anomaly_reporter = getattr(client, "yomiage_anomaly_reporter", None)
    voice_client = member.guild.voice_client
    if member.id == client.user.id and after.channel is not None:
        pending = pending_autojoin_choices.get(member.guild.id)
        if pending is not None and len(pending) >= 3 and pending[2] == after.channel.id:
            joining_member = member.guild.get_member(pending[1])
            if joining_member is not None:
                asyncio.create_task(
                    _schedule_notice_when_voice_ready(
                        joining_member,
                        joined=True,
                        channel_id=after.channel.id,
                        schedule_play_text=schedule_play_text,
                    ),
                    name=ui('ui.e10a35ce842d', v0=member.guild.id),
                )
    if member.id == client.user.id and after.channel is None:
        await _handle_bot_disconnect(
            member.guild,
            before.channel,
            voice_client,
            user_data_db=user_data_db,
            guild_tts_manager=guild_tts_manager,
            music_mode_guilds=music_mode_guilds,
            mixed_mode_guilds=mixed_mode_guilds,
            music_players=music_players,
            reset_slow_tts_notice=reset_slow_tts_notice,
            reset_voice_session=reset_voice_session,
            support_server_url=support_server_url,
            anomaly_reporter=anomaly_reporter,
        )
        return
    if (
        member.id == client.user.id
        and before.channel is not None
        and after.channel is not None
        and before.channel != after.channel
    ):
        if reset_voice_session is not None:
            reset_voice_session(member.guild.id, reason="bot_moved")
        return
    if member.bot:
        return

    if _handle_connected_channel_member_change(
        member,
        before,
        after,
        voice_client,
        user_data_db=user_data_db,
        guild_tts_manager=guild_tts_manager,
        schedule_play_text=schedule_play_text,
        ffmpeg_path=ffmpeg_path,
    ):
        return
    if after.channel is None:
        pending = pending_autojoin_choices.get(member.guild.id)
        if pending is not None and pending[1] == member.id:
            pending_autojoin_choices.pop(member.guild.id, None)
            if len(pending) >= 4 and pending[3] is not None:
                try:
                    await pending[3].delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    logger.debug(
                        "autojoin choice cleanup failed: guild=%s member=%s",
                        member.guild.id,
                        member.id,
                        exc_info=True,
                    )
        return
    if before.channel == after.channel:
        return
    effective_getter = getattr(user_data_db, "get_effective_autojoin_settings", None)
    autojoin_settings = (
        effective_getter(member.guild.id, after.channel.id)
        if callable(effective_getter)
        else {
            "enabled": user_data_db.get_guild_autojoin(member.guild.id),
            "notification_enabled": True,
            "notification_channel_id": None,
        }
    )
    if not autojoin_settings["enabled"]:
        return
    existing_voice_client = member.guild.voice_client
    if existing_voice_client is not None and existing_voice_client.is_connected():
        return
    # 接続完了前のクライアントをここで切断しない。
    # 別の自動参加処理が接続中かもしれず、古い接続の掃除は
    # connect_voice_channel のサーバー単位ロックに任せる。
    mode = user_data_db.get_guild_autojoin_mode(member.guild.id)
    if mode == "ask":
        if not autojoin_settings["notification_enabled"]:
            return
        else:
            if member.guild.id in pending_autojoin_choices:
                return
            if _autojoin_prompt_on_cooldown(member.guild.id):
                logger.info(
                    "autojoin choice suppressed by cooldown: guild=%s member=%s cooldown=%.0fs",
                    member.guild.id,
                    member.id,
                    AUTOJOIN_PROMPT_COOLDOWN_SECONDS,
                )
                return
            await _send_autojoin_mode_prompt(
                member,
                after.channel,
                pending_autojoin_choices=pending_autojoin_choices,
                user_data_db=user_data_db,
                autojoin_mode_view=autojoin_mode_view,
                notification_channel_id=autojoin_settings["notification_channel_id"],
            )
            return
    await _connect_for_autojoin(
        member, after, mode,
        user_data_db=user_data_db, guild_tts_manager=guild_tts_manager,
        music_mode_guilds=music_mode_guilds, mixed_mode_guilds=mixed_mode_guilds,
        music_players=music_players, get_music_player=get_music_player,
        schedule_play_text=schedule_play_text, ffmpeg_path=ffmpeg_path,
    )
