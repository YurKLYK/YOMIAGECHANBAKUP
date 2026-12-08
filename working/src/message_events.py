import asyncio
import logging
import inspect
import os
import re

from src.deferred_audio import DeferredFFmpegAudio

from src.i18n import ui


logger = logging.getLogger(__name__)


_URL = re.compile(r"(?:https?://|www\.)[^\s<]+", re.IGNORECASE)


def make_readable_message_text(message) -> str:
    content = str(getattr(message, "clean_content", "") or "")
    text = _URL.sub(
        ui("ui.ac1d9c4310df"),
        content,
    )
    if getattr(message, "attachments", None):
        text = (text.strip() + ui("ui.81d0aa9ad3cd")).strip()
    return text


def _read_message_settings(database, guild_id, user_id, channel_id, voice_channel_id,
                           trigger_text, author_bot, webhook):
    combined = getattr(database, "get_reading_message_settings", None)
    if combined is not None:
        return combined(guild_id, user_id, channel_id, voice_channel_id, trigger_text,
                        author_bot=author_bot, webhook=webhook)
    # Preserve adapters supplied by extensions while keeping their DB calls
    # together on one worker thread as well.
    if webhook:
        allowed = database.get_guild_read_webhook_messages(guild_id)
    else:
        allowed = not author_bot or database.get_guild_read_bot_messages(guild_id)
    if allowed and user_id is not None:
        allowed = not database.is_user_reading_muted(guild_id, user_id)
    if allowed:
        target_channel = database.get_guild_read_channel(guild_id)
        allowed = channel_id == voice_channel_id or target_channel in (0, channel_id)
    custom_wav = database.get_wav_trigger(guild_id, trigger_text) if allowed and trigger_text else None
    mix = getattr(database, "get_guild_mix_settings", None)
    volume = mix(guild_id)["speech_volume"] if allowed and mix else 1.0
    return {"allowed": bool(allowed), "custom_wav": custom_wav, "speech_volume": volume}


async def _play_audio_trigger(
    message,
    voice_client,
    *,
    user_data_db,
    guild_tts_manager,
    ffmpeg_path,
    allow_audio_trigger,
    settings,
    still_connected,
) -> bool:
    trigger_text = message.content.strip()
    if not trigger_text:
        return False

    custom_wav = settings["custom_wav"]
    if custom_wav is None:
        return False

    if allow_audio_trigger is not None and not allow_audio_trigger(
        message.guild.id, message.author.id
    ):
        logger.info(
            "audio-trigger rate limit reached: guild=%s user=%s",
            message.guild.id,
            message.author.id,
        )
        return True

    if await asyncio.to_thread(os.path.exists, custom_wav) and still_connected():
        guild_tts_manager.enqueue(
            voice_client,
            message.guild,
            DeferredFFmpegAudio(custom_wav, executable=ffmpeg_path),
            speech_volume=settings["speech_volume"],
        )
    else:
        logger.warning(
            "wav trigger file is missing: guild=%s path=%s",
            message.guild.id,
            custom_wav,
        )
    return True


async def _transcribe_voice_message(
    message,
    *,
    voice_transcriber,
    guild_voice_message_enabled,
    allow_voice_message,
    voice_message_semaphore,
    schedule_play_text,
    still_connected,
) -> bool:
    if (
        voice_transcriber is None
        or not getattr(message.flags, "voice", False)
        or not await asyncio.to_thread(guild_voice_message_enabled, message.guild.id)
    ):
        return False

    attachment = message.attachments[0] if message.attachments else None
    if attachment is None:
        return True
    if not allow_voice_message(message.guild.id, message.author.id):
        logger.info(
            "voice-message rate limit reached: guild=%s user=%s",
            message.guild.id,
            message.author.id,
        )
        return True

    try:
        async with voice_message_semaphore:
            transcribed = await voice_transcriber.transcribe(attachment)
    except Exception:
        logger.exception(
            "voice-message transcription failed: guild=%s user=%s",
            message.guild.id,
            message.author.id,
        )
        return True

    if transcribed and still_connected():
        schedule_play_text(
            message.guild,
            transcribed,
            user_id=message.author.id,
            notification_channel=message.channel,
        )
    return True


async def _schedule_text_message(
    message,
    *,
    schedule_play_text,
    normalize_read_text,
    checker,
    allow_text_message,
    still_connected,
) -> None:
    readable_text = make_readable_message_text(message)
    if inspect.iscoroutinefunction(normalize_read_text):
        content = await normalize_read_text(readable_text, message.guild.id, message.author.id)
    else:
        content = await asyncio.to_thread(
            normalize_read_text, readable_text, message.guild.id, message.author.id
        )
    if not still_connected():
        return
    if checker.ignore_check(content):
        return
    if allow_text_message is not None and not allow_text_message(
        message.guild.id, message.author.id
    ):
        logger.info(
            "text-reading rate limit reached: guild=%s user=%s",
            message.guild.id,
            message.author.id,
        )
        return
    if not schedule_play_text(
        message.guild,
        content,
        user_id=message.author.id,
        notification_channel=message.channel,
    ):
        logger.warning("TTS queue limit reached: guild=%s", message.guild.id)


async def handle_reading_message(
    message,
    *,
    music_mode_guilds,
    mixed_mode_guilds,
    user_data_db,
    guild_tts_manager,
    ffmpeg_path,
    voice_transcriber,
    guild_voice_message_enabled,
    allow_voice_message,
    voice_message_semaphore,
    schedule_play_text,
    normalize_read_text,
    checker,
    bot_user_id=None,
    allow_text_message=None,
    allow_audio_trigger=None,
):
    if message.guild is None or message.guild.voice_client is None:
        return
    voice_client = message.guild.voice_client
    if not voice_client.is_connected():
        return
    guild_id = message.guild.id
    if guild_id in music_mode_guilds and guild_id not in mixed_mode_guilds:
        return
    author = getattr(message, "author", None)
    author_id = getattr(author, "id", None)
    if bot_user_id is not None and author_id == bot_user_id:
        return
    voice_channel_id = voice_client.channel.id

    def still_connected():
        return (message.guild.voice_client is voice_client and voice_client.is_connected()
                and getattr(voice_client.channel, "id", None) == voice_channel_id)

    settings = await asyncio.to_thread(
        _read_message_settings, user_data_db, message.guild.id, author_id,
        message.channel.id, voice_channel_id, message.content.strip(),
        bool(getattr(author, "bot", False)), getattr(message, "webhook_id", None) is not None,
    )
    if not settings["allowed"] or not still_connected():
        return

    if await _play_audio_trigger(
        message,
        voice_client,
        user_data_db=user_data_db,
        guild_tts_manager=guild_tts_manager,
        ffmpeg_path=ffmpeg_path,
        allow_audio_trigger=allow_audio_trigger,
        settings=settings,
        still_connected=still_connected,
    ):
        return

    if await _transcribe_voice_message(
        message,
        voice_transcriber=voice_transcriber,
        guild_voice_message_enabled=guild_voice_message_enabled,
        allow_voice_message=allow_voice_message,
        voice_message_semaphore=voice_message_semaphore,
        schedule_play_text=schedule_play_text,
        still_connected=still_connected,
    ):
        return

    await _schedule_text_message(
        message,
        schedule_play_text=schedule_play_text,
        normalize_read_text=normalize_read_text,
        checker=checker,
        allow_text_message=allow_text_message,
        still_connected=still_connected,
    )
