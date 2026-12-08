"""ダッシュボードから届いた設定変更を検証して適用する。"""
import asyncio
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Callable

import discord

from src.audio_compression import AudioCompressionError, compress_if_needed
from src.custom_emojis import render as ui_emoji
from src.system_message_format import (
    format_system_message,
    is_valid_system_message_template,
)
from src.trigger_permissions import can_manage_triggers


_SPEAKER_CHANGED_DEFAULT = "話者を{speaker}に変更しました"
_DICTIONARY_ACTIONS = frozenset(
    {
        "set_personal_dictionary",
        "delete_personal_dictionary",
        "set_dictionary",
        "delete_dictionary",
        "request_global_dictionary",
    }
)


async def _require_guild_member(guild, user_id: int, error_message: str):
    """Confirm membership even when the Guild Members gateway intent is disabled."""
    if user_id <= 0:
        raise ValueError(error_message)
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user_id)
    except discord.HTTPException as error:
        raise ValueError(error_message) from error


async def _download_custom_audio(
    config, asset_id, target, *, plan_access, requester_id,
    ffmpeg_path,
):
    """Control APIから音声を取得し、プランに応じて圧縮する。"""
    from src.control_api_sync import download_asset

    await download_asset(config.control_api_url, config.control_api_secret, asset_id, target)
    try:
        return str(await compress_if_needed(
            target, plan_access=plan_access, user_id=requester_id,
            ffmpeg_path=ffmpeg_path,
        ))
    except AudioCompressionError:
        await asyncio.to_thread(Path(target).unlink, missing_ok=True)
        raise


def _asset_api_available(config) -> bool:
    return bool(getattr(config, "control_api_enabled", False) and config.control_api_secret)


def _command_bool(
    command: Mapping[str, object],
    key: str,
    *,
    default: bool = False,
) -> bool:
    """文字列の ``false`` を真として扱わず、ダッシュボードの真偽値を読む。"""
    value = command.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off", ""}:
            return False
    raise ValueError(f"{key} の真偽値が不正です。")


async def announce_server_boost(guild, requester_id, plan_access):
    """サーバーの通知設定と権限を確認してブースト通知を送る。"""
    if plan_access.server_priority(guild.id) <= 0:
        raise ValueError("このサーバーは読み上げ優先処理を使用していません。")
    channel = guild.system_channel
    if channel is None:
        return "読み上げ優先処理を反映しました（システムチャンネル未設定のため通知なし）。"
    if not guild.system_channel_flags.premium_subscriptions:
        return "読み上げ優先処理を反映しました（ブースト通知が無効のため通知なし）。"
    bot_member = guild.me
    if bot_member is None or not channel.permissions_for(bot_member).send_messages:
        return "読み上げ優先処理を反映しました（システムチャンネルへ投稿する権限がありません）。"
    member = guild.get_member(requester_id)
    booster = member.mention if member is not None else f"<@{requester_id}>"
    await channel.send(
        f"{ui_emoji('🚀')} **サーバーがブーストされました！**\n{booster}さんがこのサーバーの読み上げ優先処理を有効にしました。"
    )
    return "読み上げ優先処理を反映し、システムチャンネルへお知らせしました。"


async def notify_owner_payment(client, config, command):
    """Stripeの支払い確定後、設定されたBotオーナーへDMを送る。"""
    owner_id = int(getattr(config, "bot_admin_user_id", 0) or 0)
    purchaser_id = int(command.get("purchaser_id", 0) or 0)
    plan_key = str(command.get("plan", "")).strip().lower()
    quantity = int(command.get("quantity", 1) or 1)
    amount_paid = int(command.get("amount_paid", 0) or 0)
    currency = str(command.get("currency", "")).strip().lower()
    billing_reason = str(command.get("billing_reason", "")).strip().lower()
    invoice_id = str(command.get("invoice_id", "")).strip()
    plan_names = {
        "light": "LITEプラン",
        "premium": "プレミアムプラン",
        "rich": "リッチプラン",
        "boost": "BOOST枠",
    }
    if (
        owner_id <= 0
        or purchaser_id <= 0
        or plan_key not in plan_names
        or not 1 <= quantity <= 100
        or not 0 <= amount_paid <= 10_000_000
        or currency != "jpy"
        or billing_reason not in {"subscription_create", "subscription_cycle", "subscription_update"}
        or not invoice_id.startswith("in_")
        or len(invoice_id) > 128
    ):
        raise ValueError("課金通知の内容が不正です。")

    owner = client.get_user(owner_id)
    if owner is None:
        owner = await client.fetch_user(owner_id)
    payment_type = "初回・変更" if billing_reason in {"subscription_create", "subscription_update"} else "更新"
    item = plan_names[plan_key] + (f" × {quantity}" if plan_key == "boost" and quantity > 1 else "")
    await owner.send(
        f"{ui_emoji('💳')} Stripeで支払いが確定しました\n内容: {item}\n金額: ¥{amount_paid:,}\n種別: {payment_type}\n購入者Discord ID: {purchaser_id}\n請求ID: {invoice_id}"
    )
    return "オーナーへ課金確定DMを送信しました。"


async def _apply_dictionary_command(
    action,
    command,
    *,
    guild,
    guild_id,
    client,
    user_data_db,
    global_dictionary_review_view,
    global_dictionary_reviewer_id,
):
    """個人・サーバー・全体辞書の操作を検証して適用する。"""
    if action in {"set_personal_dictionary", "delete_personal_dictionary"}:
        user_id = int(command.get("user_id", 0))
        await _require_guild_member(guild, user_id, "このサーバーのメンバー情報を確認できません。")

        word = str(command.get("word", "")).strip()
        if not word or len(word) > 100:
            raise ValueError("個人辞書の単語が不正です。")
        if action == "delete_personal_dictionary":
            user_data_db.delete_user_dictionary_entry(guild_id, user_id, word)
            return f"自分専用辞書から削除しました: {word}"

        reading = str(command.get("reading", "")).strip()
        if not reading or len(reading) > 100:
            raise ValueError("個人辞書の読み方が不正です。")
        existing = user_data_db.list_user_dictionary_entries(guild_id, user_id, 51)
        existing_words = {str(item[0]) for item in existing}
        if word not in existing_words and len(existing) >= 50:
            raise ValueError("自分専用辞書は1サーバー50件まで登録できます。")
        user_data_db.set_user_dictionary_entry(guild_id, user_id, word, reading)
        return f"自分専用辞書を更新しました: {word} → {reading}"

    if action == "set_dictionary":
        word = str(command.get("word", "")).strip()
        reading = str(command.get("reading", "")).strip()
        if not word or not reading or len(word) > 100 or len(reading) > 100:
            raise ValueError("辞書の単語または読み方が不正です。")
        user_data_db.set_guild_dictionary_entry(guild_id, word, reading)
        return f"辞書を更新しました: {word} → {reading}"

    if action == "delete_dictionary":
        word = str(command.get("word", "")).strip()
        if not word:
            raise ValueError("削除する単語が指定されていません。")
        user_data_db.delete_guild_dictionary_entry(guild_id, word)
        return f"辞書から削除しました: {word}"

    word = str(command.get("word", "")).strip()
    reading = str(command.get("reading", "")).strip()
    requester_id = int(command.get("requester_id", 0))
    if not word or not reading or len(word) > 100 or len(reading) > 100 or not requester_id:
        raise ValueError("グローバル辞書の単語・読み方が不正です。")

    request_id = user_data_db.create_global_dictionary_request(
        guild_id, requester_id, word, reading
    )
    try:
        reviewer = await client.fetch_user(global_dictionary_reviewer_id)
        await reviewer.send(
            f"全体辞書の申請 #{request_id}\n単語: {word}\n読み方: {reading}\n"
            f"申請者ID: {requester_id}\nサーバー: {guild.name} ({guild_id})",
            view=global_dictionary_review_view(request_id),
        )
    except discord.HTTPException:
        return "申請を保存しましたが、承認者への通知に失敗しました。"
    return "グローバル辞書への登録を申請しました。承認後に反映されます。"


def _apply_notification_command(
    action: str,
    command: Mapping[str, object],
    *,
    guild: discord.Guild,
    guild_id: int,
    user_data_db: Any,
) -> str:
    """通知先を検証し、サーバーの通知設定を保存する。"""
    channel_id = command.get("channel_id")
    announcement_channel = None
    if channel_id not in (None, "", 0, "0"):
        announcement_channel = guild.get_channel(int(channel_id))
        if not isinstance(announcement_channel, discord.TextChannel):
            raise ValueError("選択された通知チャンネルが見つかりません。")

    if action == "set_notification_settings":
        radio_enabled = _command_bool(command, "radio_start_notifications")
        radio_channel_id = command.get("radio_notification_channel_id")
        if radio_enabled and radio_channel_id in (None, "", 0, "0"):
            raise ValueError(
                "ラジオ開始通知を有効にする場合は専用チャンネルを選んでください。"
            )

        radio_channel = None
        if radio_channel_id not in (None, "", 0, "0"):
            radio_channel = guild.get_channel(int(radio_channel_id))
            if not isinstance(radio_channel, discord.TextChannel):
                raise ValueError("選択されたラジオ通知チャンネルが見つかりません。")

        user_data_db.set_radio_start_notifications_enabled(guild_id, radio_enabled)
        user_data_db.set_guild_radio_notification_channel(
            guild_id,
            radio_channel.id if radio_channel is not None else None,
        )

    user_data_db.set_guild_announcement_channel(
        guild_id,
        announcement_channel.id if announcement_channel is not None else None,
    )
    return "通知設定を更新しました。"


def _normalize_hourly_chime_schedule(
    raw_schedule: object,
    previous_schedule: Sequence[object],
    limit: int | None,
) -> tuple[list[dict[str, str]], list[str]]:
    """時報の入力を検証し、保存用スケジュールと削除対象音声を作る。"""
    if (
        not isinstance(raw_schedule, list)
        or (limit is not None and len(raw_schedule) > limit)
    ):
        limit_text = "無制限" if limit is None else f"{limit}件"
        raise ValueError(f"現在のプランでは時報は{limit_text}までです。")

    previous_by_time = {
        item.get("time"): item
        for item in previous_schedule
        if isinstance(item, dict)
    }
    normalized_schedule = []
    used_times = set()
    obsolete_audio_paths = []

    for item in raw_schedule:
        if not isinstance(item, dict):
            raise ValueError("時報設定の形式が不正です。")

        time_text = str(item.get("time", "")).strip()
        message = str(item.get("message", "")).strip()
        mode = str(item.get("mode", "message")).strip().lower()
        hour, minute, normalized_time = _parse_hourly_chime_time(
            time_text,
            format_error="時刻はHH:MM形式で指定してください。",
            range_error="時刻が不正、または重複しています。",
        )
        if normalized_time in used_times:
            raise ValueError("時刻が不正、または重複しています。")
        if len(message) > 200 or mode not in {"message", "audio"}:
            raise ValueError("時報メッセージまたは再生方法が不正です。")

        used_times.add(normalized_time)
        previous_item = previous_by_time.get(normalized_time, {})
        normalized_item = {
            "time": normalized_time,
            "message": message if mode == "message" else "",
            "mode": mode,
        }
        previous_audio_path = previous_item.get("audio_path")
        if mode == "message" and previous_audio_path:
            obsolete_audio_paths.append(previous_audio_path)
        elif mode == "audio" and previous_audio_path:
            normalized_item["audio_path"] = previous_audio_path

        normalized_schedule.append(normalized_item)

    for previous_item in previous_by_time.values():
        if (
            previous_item.get("time") not in used_times
            and previous_item.get("audio_path")
        ):
            obsolete_audio_paths.append(previous_item["audio_path"])

    normalized_schedule.sort(key=lambda item: item["time"])
    return normalized_schedule, obsolete_audio_paths


def _parse_hourly_chime_time(
    value: object,
    *,
    format_error: str,
    range_error: str,
) -> tuple[int, int, str]:
    """時報の時刻を検証し、時・分と ``HH:MM`` 表記を返す。"""
    try:
        hour, minute = (int(part) for part in str(value).strip().split(":", 1))
    except (TypeError, ValueError):
        raise ValueError(format_error) from None

    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError(range_error)
    return hour, minute, f"{hour:02d}:{minute:02d}"


def _save_audio_replacement(
    new_path: str,
    previous_path: str | None,
    *,
    save: Callable[[], None],
    remove_managed_audio: Callable[[str], None],
) -> None:
    """DB更新に失敗した新音声を戻し、成功後に旧音声を削除する。"""
    try:
        save()
    except Exception:
        Path(new_path).unlink(missing_ok=True)
        raise

    if previous_path and previous_path != new_path:
        remove_managed_audio(previous_path)


async def apply_command(
    command,
    *,
    client,
    user_data_db,
    config,
    paths,
    media,
    speaker_choices,
    music_mode_guilds,
    mixed_mode_guilds,
    schedule_play_text,
    remove_managed_audio,
    global_dictionary_review_view,
    global_dictionary_reviewer_id,
    plan_access,
    music_players,
    dashboard_sync=None,
    radio_manager=None,
    ffmpeg_path=None,
):
    """操作を検証して適用する。dashboard_sync は旧呼び出し元との互換用。"""
    action = command.get("action")
    if action == "notify_owner_payment":
        return await notify_owner_payment(client, config, command)

    guild_id = int(command["guild_id"])
    guild = client.get_guild(guild_id)
    if guild is None:
        raise ValueError("Botがこのサーバーに参加していません。")

    if action == "announce_server_boost":
        requester_id = int(command.get("requester_id", 0))
        if requester_id <= 0:
            raise ValueError("読み上げ優先処理を設定したユーザーを確認できません。")
        return await announce_server_boost(guild, requester_id, plan_access)

    if action == "set_radio_listener_quality":
        if radio_manager is None:
            raise RuntimeError("ラジオ設定を反映できません。")
        mode = str(command.get("mode", "station"))
        requester_id = int(command.get("requester_id", 0))
        radio_manager.set_listener_quality(guild_id, mode, requester_id)
        return "ラジオの受信音質を更新しました。"

    if action in _DICTIONARY_ACTIONS:
        return await _apply_dictionary_command(
            action,
            command,
            guild=guild,
            guild_id=guild_id,
            client=client,
            user_data_db=user_data_db,
            global_dictionary_review_view=global_dictionary_review_view,
            global_dictionary_reviewer_id=global_dictionary_reviewer_id,
        )

    if action in {"set_personal_voice_settings", "clear_personal_voice_settings"}:
        user_id = int(command.get("user_id", 0))
        await _require_guild_member(guild, user_id, "このサーバーのメンバー情報を確認できません。")
        if action == "clear_personal_voice_settings":
            user_data_db.clear_user_voice_settings(guild_id, user_id)
            return "個人設定を解除し、サーバー設定に戻しました。"

        speaker = int(command.get("speaker", 2))
        speed = float(command.get("speed", 1.0))
        pitch = int(command.get("pitch", 0))
        valid_speakers = {int(choice.value) for choice in speaker_choices}
        if (
            speaker not in valid_speakers
            or not 0.5 <= speed <= 2.0
            or not -24 <= pitch <= 24
        ):
            raise ValueError("個人設定の話者・速度・ピッチが不正です。")
        user_data_db.set_user_speaker(guild_id, user_id, speaker)
        user_data_db.set_user_speed(guild_id, user_id, speed)
        user_data_db.set_user_pitch(guild_id, user_id, pitch)
        return "あなたの話者・速度・ピッチを更新しました。"

    if action == "set_autojoin":
        user_data_db.set_guild_autojoin(guild_id, _command_bool(command, "enabled"))
        user_data_db.set_guild_autojoin_mode(guild_id, command.get("mode", "voice"))
        return "自動参加の設定を更新しました。"
    if action == "set_mix_settings":
        music_volume = float(command.get("music_volume", 1.0))
        speech_volume = float(command.get("speech_volume", 1.0))
        ducking_volume = float(command.get("ducking_volume", 0.25))
        user_data_db.set_guild_mix_settings(
            guild_id, music_volume, speech_volume, ducking_volume
        )
        player = music_players.get(guild_id)
        if player is not None:
            player.configure_mix(user_data_db.get_guild_mix_settings(guild_id))
        return "ミックスモードの音量を更新しました。"
    if action == "set_music_title_announce":
        requester_id = int(command.get("requester_id", 0) or 0)
        if not plan_access.has_feature(requester_id, "music_title_announce"):
            raise ValueError("曲名読み上げはLITEプラン以上で利用できます。")
        user_data_db.set_music_title_announce_enabled(guild_id, _command_bool(command, "enabled"))
        return "曲名の読み上げ設定を更新しました。"
    if action == "set_system_message_template":
        requester_id = int(command.get("requester_id", 0) or 0)
        if not plan_access.has_feature(requester_id, "system_messages"):
            raise ValueError("システムメッセージの変更はプレミアムプラン限定です。")
        key = str(command.get("message_key", ""))
        template = str(command.get("template", "")).strip()
        required = {"member_join": "{name}", "member_leave": "{name}", "music_title": "{title}", "speaker_changed": "{speaker}"}
        if (
            key not in required
            or not template
            or len(template) > 200
            or not is_valid_system_message_template(template, required[key])
        ):
            raise ValueError("システムメッセージの形式が不正です。")
        user_data_db.set_system_message_template(guild_id, key, template)
        return "システムメッセージを更新しました。"
    if action == "set_eew_settings":
        enabled = _command_bool(command, "enabled")
        min_scale = int(command.get("min_scale", 45))
        user_data_db.set_guild_eew_settings(guild_id, enabled, min_scale)
        return "緊急地震速報の放送設定を更新しました。"
    if action in {"set_announcement_channel", "set_notification_settings"}:
        return _apply_notification_command(
            action,
            command,
            guild=guild,
            guild_id=guild_id,
            user_data_db=user_data_db,
        )
    if action == "set_voice_settings":
        speaker = int(command.get("speaker", 2))
        speed, pitch = float(command.get("speed", 1.0)), int(command.get("pitch", 0))
        valid_speakers = {int(choice.value) for choice in speaker_choices}
        if speaker not in valid_speakers or not 0.5 <= speed <= 2.0 or not -24 <= pitch <= 24:
            raise ValueError("話者の速度またはピッチが不正です。")
        user_data_db.set_guild_voice_settings(guild_id, speaker, speed, pitch)
        if "overlap" in command:
            user_data_db.set_guild_voice_overlap(guild_id, _command_bool(command, "overlap"))
        if (
            guild.voice_client is not None
            and guild.voice_client.is_connected()
            and (guild_id not in music_mode_guilds or guild_id in mixed_mode_guilds)
        ):
            speaker_name = next((choice.name for choice in speaker_choices if int(choice.value) == speaker), f"話者ID {speaker}")
            template = user_data_db.get_system_message_template(
                guild_id, "speaker_changed"
            )
            schedule_play_text(
                guild,
                format_system_message(
                    template,
                    _SPEAKER_CHANGED_DEFAULT,
                    speaker=speaker_name,
                ),
                speaker=speaker,
            )
        return "読み上げのサーバー既定値を更新しました。"
    if action == "set_voice_overlap":
        user_data_db.set_guild_voice_overlap(guild_id, _command_bool(command, "enabled"))
        return "重複読み上げを更新しました。"
    if action == "set_read_channel":
        channel_id = command.get("channel_id")
        if channel_id in (None, "", 0):
            user_data_db.set_guild_read_channel(guild_id, 0)
            return "すべてのテキストチャンネルを読み上げ対象にしました。"
        channel = guild.get_channel(int(channel_id))
        if not isinstance(channel, discord.TextChannel):
            raise ValueError("選択されたテキストチャンネルが見つかりません。")
        user_data_db.set_guild_read_channel(guild_id, channel.id)
        return "読み上げ対象チャンネルを更新しました。"
    if action == "set_message_source_settings":
        bert_enabled = _command_bool(command, "bert_pronunciation_enabled")
        requester_id = int(command.get("requester_id", 0) or 0)
        if bert_enabled and not plan_access.has_feature(
            requester_id, "bert_pronunciation"
        ):
            raise ValueError("BERT読み補正（β）はプレミアムプラン以上で利用できます。")
        user_data_db.set_guild_read_bot_messages(
            guild_id, _command_bool(command, "read_bot_messages")
        )
        user_data_db.set_guild_read_webhook_messages(
            guild_id, _command_bool(command, "read_webhook_messages")
        )
        user_data_db.set_guild_read_custom_emoji_names(guild_id, _command_bool(command, "read_custom_emoji_names"))
        user_data_db.set_guild_bert_pronunciation_enabled(
            guild_id, bert_enabled
        )
        return "投稿とカスタム絵文字の読み上げ設定を更新しました。"
    if action == "set_user_reading_mute":
        user_id = int(command.get("user_id", 0) or 0)
        await _require_guild_member(guild, user_id, "対象ユーザーを確認できません。")
        user_data_db.set_user_reading_muted(
            guild_id, user_id, _command_bool(command, "muted")
        )
        return "ユーザーごとの読み上げミュートを更新しました。"
    if action == "set_trigger_role":
        role_id = command.get("role_id")
        if role_id in (None, "", 0):
            user_data_db.set_guild_trigger_role(guild_id, None)
            return "トリガー管理ロールの制限を解除しました。"
        role = guild.get_role(int(role_id))
        if role is None:
            raise ValueError("選択されたロールが見つかりません。")
        user_data_db.set_guild_trigger_role(guild_id, role.id)
        return "トリガー管理ロールを更新しました。"
    if action == "set_voice_message_enabled":
        user_data_db.set_guild_voice_message_enabled(guild_id, _command_bool(command, "enabled"))
        return "ボイスメッセージ読み上げ設定を更新しました。"
    if action == "set_hourly_chime":
        enabled = _command_bool(command, "enabled")
        message = str(command.get("message", "")).strip()
        if len(message) > 200:
            raise ValueError("時報メッセージは200文字以内で指定してください。")
        current = user_data_db.get_guild_hourly_chime(guild_id) or {"audio_path": ""}
        user_data_db.set_guild_hourly_chime(guild_id, enabled, message=message, audio_path=current.get("audio_path", ""))
        return "時報設定を更新しました。"
    if action == "set_hourly_chime_schedule":
        raw_schedule = command.get("schedule", [])
        previous = user_data_db.get_guild_hourly_chime(guild_id) or {}
        requester_id = int(command.get("requester_id", 0))
        schedule_limit = plan_access.chime_schedule_limit(requester_id)
        previous_count = len(previous.get("schedule") or [])
        effective_limit = (
            None
            if schedule_limit is None
            else max(schedule_limit, previous_count)
        )
        schedule, obsolete_audio = _normalize_hourly_chime_schedule(
            raw_schedule,
            previous.get("schedule") or [],
            effective_limit,
        )
        user_data_db.set_guild_hourly_chime_schedule(guild_id, schedule)
        for audio_path in dict.fromkeys(obsolete_audio):
            remove_managed_audio(audio_path)
        return "時報の再生時刻とメッセージを更新しました。"
    if action == "set_hourly_chime_schedule_asset":
        time_text, asset_id = str(command.get("time", "")).strip(), str(command.get("asset_id", "")).strip()
        if not asset_id or not _asset_api_available(config):
            raise ValueError("時報MP3の指定が不正です。")
        hour, minute, normalized_time = _parse_hourly_chime_time(
            time_text,
            format_error="時報の時刻はHH:MM形式で指定してください。",
            range_error="時報の時刻が不正です。",
        )
        target = str((paths.CUSTOM_AUDIO_DIR / str(guild_id) / f"hourly_chime_{hour:02d}{minute:02d}_{uuid.uuid4()}.mp3").resolve())
        target = await _download_custom_audio(
            config, asset_id, target,
            plan_access=plan_access, requester_id=int(command.get("requester_id", 0) or 0),
            ffmpeg_path=ffmpeg_path,
        )
        current = user_data_db.get_guild_hourly_chime(guild_id) or {"enabled": False, "message": config.hourly_chime_message, "schedule": []}
        schedule, old_path, updated = current.get("schedule") or [], "", False
        for item in schedule:
            if item.get("time") == normalized_time:
                old_path, item["audio_path"], updated = str(item.get("audio_path", "")), target, True
                break
        if not updated:
            await asyncio.to_thread(Path(target).unlink, missing_ok=True)
            raise ValueError("先にその時刻の時報設定を保存してください。")
        await asyncio.to_thread(
            _save_audio_replacement,
            target,
            old_path,
            save=lambda: user_data_db.set_guild_hourly_chime_schedule(
                guild_id, schedule
            ),
            remove_managed_audio=remove_managed_audio,
        )
        return f"{hour:02d}:{minute:02d}の時報MP3を更新しました。"
    if action == "set_hourly_chime_asset":
        asset_id = str(command.get("asset_id", "")).strip()
        if not asset_id or not _asset_api_available(config):
            raise ValueError("時報MP3の指定が不正です。")
        target = str((paths.CUSTOM_AUDIO_DIR / str(guild_id) / f"hourly_chime_{uuid.uuid4()}.mp3").resolve())
        target = await _download_custom_audio(
            config, asset_id, target,
            plan_access=plan_access, requester_id=int(command.get("requester_id", 0) or 0),
            ffmpeg_path=ffmpeg_path,
        )
        current = user_data_db.get_guild_hourly_chime(guild_id) or {"enabled": False, "message": config.hourly_chime_message, "audio_path": ""}
        await asyncio.to_thread(
            _save_audio_replacement,
            target,
            current.get("audio_path"),
            save=lambda: user_data_db.set_guild_hourly_chime(
                guild_id,
                current["enabled"],
                message=current["message"],
                audio_path=target,
            ),
            remove_managed_audio=remove_managed_audio,
        )
        return "時報MP3を更新しました。"
    if action == "set_trigger_asset":
        requester_id = int(command.get("requester_id", 0) or 0)
        member = guild.get_member(requester_id)
        if member is None:
            try:
                member = await guild.fetch_member(requester_id)
            except discord.HTTPException as error:
                raise ValueError("トリガーを変更する管理者を確認できません。") from error
        if not can_manage_triggers(guild, member, user_data_db):
            raise ValueError("音声トリガーの変更には管理者権限と設定済みの管理ロールが必要です。")
        trigger, asset_id = str(command.get("trigger", "")).strip(), str(command.get("asset_id", "")).strip()
        trigger_limit = plan_access.trigger_limit(requester_id)
        existing_triggers = user_data_db.list_wav_triggers(guild_id, limit=1000)
        is_update = any(str(item[0]) == trigger for item in existing_triggers)
        if not is_update and trigger_limit is not None and len(existing_triggers) >= trigger_limit:
            raise ValueError(f"現在のプランでは音声トリガーは{trigger_limit}件までです。")
        extension = str(command.get("extension", "")).lower()
        if not trigger or len(trigger) > 100 or not asset_id or extension not in media.AUDIO_EXTENSIONS or not _asset_api_available(config):
            raise ValueError("トリガー音声の指定が不正です。")
        target = str((paths.CUSTOM_AUDIO_DIR / str(guild_id) / f"{uuid.uuid4()}{extension}").resolve())
        target = await _download_custom_audio(
            config, asset_id, target,
            plan_access=plan_access, requester_id=requester_id,
            ffmpeg_path=ffmpeg_path,
        )
        old_path = user_data_db.get_wav_trigger(guild_id, trigger)
        await asyncio.to_thread(
            _save_audio_replacement,
            target,
            old_path,
            save=lambda: user_data_db.set_wav_trigger(guild_id, trigger, target),
            remove_managed_audio=remove_managed_audio,
        )
        return f"音声トリガーを更新しました: {trigger}"
    if action == "set_join_sound_asset":
        requester_id = int(command.get("requester_id", 0) or 0)
        if not plan_access.has_feature(requester_id, "join_sound"):
            raise ValueError("入室時のMP3はプレミアムプラン以上で利用できます。")
        asset_id = str(command.get("asset_id", "")).strip()
        extension = str(command.get("extension", "")).lower()
        if not asset_id or extension != ".mp3" or not _asset_api_available(config):
            raise ValueError("入室時MP3の指定が不正です。")
        target = str(
            (paths.CUSTOM_AUDIO_DIR / str(guild_id) / f"join_sound_{uuid.uuid4()}.mp3").resolve()
        )
        target = await _download_custom_audio(
            config, asset_id, target,
            plan_access=plan_access, requester_id=requester_id,
            ffmpeg_path=ffmpeg_path,
        )
        old_path = user_data_db.get_guild_join_sound(guild_id)
        await asyncio.to_thread(
            _save_audio_replacement,
            target,
            old_path,
            save=lambda: user_data_db.set_guild_join_sound(guild_id, target),
            remove_managed_audio=remove_managed_audio,
        )
        return "入室時のMP3を更新しました。"
    if action == "clear_join_sound":
        old_path = user_data_db.get_guild_join_sound(guild_id)
        user_data_db.set_guild_join_sound(guild_id, None)
        if old_path:
            remove_managed_audio(old_path)
        return "入室時のMP3を解除しました。"
    if action == "delete_trigger":
        requester_id = int(command.get("requester_id", 0) or 0)
        member = guild.get_member(requester_id)
        if member is None:
            try:
                member = await guild.fetch_member(requester_id)
            except discord.HTTPException as error:
                raise ValueError("トリガーを変更する管理者を確認できません。") from error
        if not can_manage_triggers(guild, member, user_data_db):
            raise ValueError("音声トリガーの変更には管理者権限と設定済みの管理ロールが必要です。")
        trigger = str(command.get("trigger", "")).strip()
        old_path = user_data_db.get_wav_trigger(guild_id, trigger)
        if user_data_db.delete_wav_trigger(guild_id, trigger) and old_path:
            remove_managed_audio(old_path)
        return "音声トリガーを削除しました。"
    if action == "save_music_playlist":
        playlist_id, name = str(command.get("playlist_id", "")).strip(), str(command.get("name", "")).strip()
        tracks = [str(item).strip() for item in command.get("tracks", []) if str(item).strip()]
        if not playlist_id or len(playlist_id) > 64 or not name or len(name) > 50:
            raise ValueError("プレイリスト名が不正です。")
        if len(tracks) > 100 or any(len(track) > 500 for track in tracks):
            raise ValueError("プレイリストは100曲以内、1項目500文字以内です。")
        existing = user_data_db.list_music_playlists(guild_id)
        if len(existing) >= 20 and not any(item["id"] == playlist_id for item in existing):
            raise ValueError("プレイリストは20個まで作成できます。")
        user_data_db.save_music_playlist(guild_id, playlist_id, name, tracks)
        return f"プレイリストを保存しました: {name}"
    if action == "delete_music_playlist":
        user_data_db.delete_music_playlist(guild_id, str(command.get("playlist_id", "")).strip())
        return "プレイリストを削除しました。"
    raise ValueError("未対応のダッシュボード操作です。")
