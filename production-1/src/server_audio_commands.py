from src.i18n import ui, ui_join, ui_send, locale_context
import asyncio
import os
import uuid
from pathlib import Path

import discord
from discord import app_commands
from src.trigger_permissions import can_manage_triggers


def register_server_audio_commands(tree, database, paths, media, build_info_embed):
    def remove_managed_audio(path):
        if not path:
            return
        candidate = Path(str(path)).resolve()
        try:
            candidate.relative_to(paths.CUSTOM_AUDIO_DIR.resolve())
        except ValueError:
            return
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            return

    audio_group = app_commands.Group(
        name="audio",
        description=ui('ui.5b334c437983'),
        default_permissions=discord.Permissions(administrator=True),
    )
    trigger_group = app_commands.Group(
        name="trigger", description=ui('ui.9f6ef12c755f')
    )
    chime_group = app_commands.Group(
        name="chime", description=ui('ui.02781d35e894')
    )

    @locale_context
    async def require_admin(interaction):
        if interaction.guild is None:
            await ui_send(interaction.response.send_message, ui('ui.9c47c580cdab'), ephemeral=True)
            return False
        if not interaction.user.guild_permissions.administrator:
            await ui_send(interaction.response.send_message, ui('ui.780334a8266d'), ephemeral=True)
            return False
        return True

    @locale_context
    async def require_trigger_manager(interaction):
        if not await require_admin(interaction):
            return False
        if not can_manage_triggers(interaction.guild, interaction.user, database):
            await ui_send(interaction.response.send_message, ui('ux.trigger_role_denied'), ephemeral=True)
            return False
        return True

    def parse_time(value):
        try:
            hour, minute = (int(part) for part in value.strip().split(":", 1))
        except (AttributeError, TypeError, ValueError) as error:
            raise ValueError(ui('ui.b8e466fa40e8')) from error
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            raise ValueError(ui('ui.0e6b551612af'))
        return hour, minute, ui('ui.74cc5214f1b5', v0=format(hour, ui('ui.4bd9353c458f')), v1=format(minute, ui('ui.4bd9353c458f')))

    @trigger_group.command(name="add", description=ui('ui.d668d836d214'))
    @app_commands.describe(
        keyword=ui('ui.c4f9e60fb21a'),
        audio_file=ui('ui.14879632148c'),
    )
    @locale_context
    async def trigger_add(
        interaction: discord.Interaction,
        keyword: str,
        audio_file: discord.Attachment,
    ):
        if not await require_trigger_manager(interaction):
            return
        keyword = keyword.strip()
        if not keyword or len(keyword) > 100:
            await ui_send(interaction.response.send_message, ui('ui.5e2ea3d27ed7'), ephemeral=True)
            return
        filename = Path(audio_file.filename or "").name
        if not media.is_supported_audio_filename(filename):
            await ui_send(interaction.response.send_message, ui('ui.894922afc9c8'), ephemeral=True)
            return
        if (audio_file.size or 0) > media.AUDIO_MAX_BYTES:
            await ui_send(interaction.response.send_message, ui('ui.a9593fcfeb42'), ephemeral=True)
            return
        old_path = database.get_wav_trigger(interaction.guild.id, keyword)
        target_dir = paths.CUSTOM_AUDIO_DIR / str(interaction.guild.id)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = (target_dir / ui('ui.85222141505a', v0=uuid.uuid4(), v1=Path(filename).suffix.lower())).resolve()
        await audio_file.save(target)
        database.set_wav_trigger(interaction.guild.id, keyword, str(target))
        if old_path and await asyncio.to_thread(os.path.abspath, old_path) != str(target):
            remove_managed_audio(old_path)
        embed = build_info_embed(
            ui('ui.d7f1a5a860b7'), ui('ui.32f46bdc86f1', v0=keyword)
        )
        embed.add_field(name=ui('ui.6422db7e92b5'), value=filename, inline=False)
        await ui_send(interaction.response.send_message, embed=embed, ephemeral=True)

    @trigger_group.command(name="list", description=ui('ui.d60e99589291'))
    @locale_context
    async def trigger_list(interaction: discord.Interaction, page: app_commands.Range[int, 1, 10000] = 1):
        if not await require_admin(interaction):
            return
        rows = database.list_wav_triggers(interaction.guild.id, limit=20, offset=(page - 1) * 20)
        if not rows:
            await ui_send(interaction.response.send_message, ui('ui.4141c98e9786'), ephemeral=True)
            return
        embed = build_info_embed(ui('ui.bc9fee963fa5'), ui('ux.trigger_list_heading', v0=page))
        for index, (trigger, path) in enumerate(rows, 1):
            embed.add_field(name=ui('ui.6cf3c6caca82', v0=(page - 1) * 20 + index, v1=trigger[:80]),
                            value=Path(path).name[:100] or "-", inline=False)
        await ui_send(interaction.response.send_message, embed=embed, ephemeral=True)

    @trigger_group.command(name="remove", description=ui('ui.c0e9a1f4ec46'))
    @app_commands.describe(keyword=ui('ui.2f713854a8c4'))
    @locale_context
    async def trigger_remove(interaction: discord.Interaction, keyword: str):
        if not await require_trigger_manager(interaction):
            return
        keyword = keyword.strip()
        old_path = database.get_wav_trigger(interaction.guild.id, keyword)
        deleted = database.delete_wav_trigger(interaction.guild.id, keyword)
        if deleted and old_path:
            remove_managed_audio(old_path)
        await ui_send(interaction.response.send_message, ui('ui.db59712c0a48', v0=keyword)
            if deleted
            else ui('ui.226cf3fb032f'), ephemeral=True)

    @chime_group.command(name="add", description=ui('ui.b3b638e1f4e0'))
    @app_commands.describe(
        time_text=ui('ui.c95260f5e0c4'),
        message=ui('ui.232048c99ba8'),
        audio_file=ui('ui.4bb27dba5e21'),
    )
    @locale_context
    async def chime_add(
        interaction: discord.Interaction,
        time_text: str,
        message: str | None = None,
        audio_file: discord.Attachment | None = None,
    ):
        if not await require_admin(interaction):
            return
        try:
            hour, minute, time_key = parse_time(time_text)
        except ValueError as error:
            await ui_send(interaction.response.send_message, str(error), ephemeral=True)
            return
        message = (message or "").strip()
        if bool(message) == bool(audio_file):
            await ui_send(interaction.response.send_message, ui('ui.b66546a2f609'), ephemeral=True)
            return
        current = database.get_guild_hourly_chime(interaction.guild.id) or {"schedule": []}
        old_item = next(
            (item for item in current.get("schedule") or [] if item.get("time") == time_key),
            None,
        )
        schedule = [
            item for item in current.get("schedule") or [] if item.get("time") != time_key
        ]
        entry = {"time": time_key, "message": message, "mode": "message"}
        if audio_file is not None:
            filename = Path(audio_file.filename or "").name
            if not media.is_mp3_filename(filename) or (audio_file.size or 0) > media.MP3_MAX_BYTES:
                await ui_send(interaction.response.send_message, ui('ui.d7ce44bbfd0e'), ephemeral=True)
                return
            target_dir = paths.CUSTOM_AUDIO_DIR / str(interaction.guild.id)
            target_dir.mkdir(parents=True, exist_ok=True)
            target = (
                target_dir
                / ui('ui.277cf4793d34', v0=format(hour, ui('ui.4bd9353c458f')), v1=format(minute, ui('ui.4bd9353c458f')), v2=uuid.uuid4())
            ).resolve()
            await audio_file.save(target)
            entry.update({"message": "", "mode": "audio", "audio_path": str(target)})
        schedule.append(entry)
        schedule.sort(key=lambda item: item["time"])
        database.set_guild_hourly_chime_schedule(interaction.guild.id, schedule)
        if old_item and old_item.get("audio_path"):
            remove_managed_audio(old_item["audio_path"])
        await ui_send(interaction.response.send_message, ui('ui.090c4b765fd1', v0=time_key), ephemeral=True)

    @chime_group.command(name="list", description=ui('ui.52804b04ce54'))
    @locale_context
    async def chime_list(interaction: discord.Interaction):
        if not await require_admin(interaction):
            return
        current = database.get_guild_hourly_chime(interaction.guild.id) or {
            "enabled": True,
            "schedule": [],
        }
        lines = [
            ui('ui.9ed078bc6200', v0=item.get('time'))
            + (
                "MP3"
                if item.get("mode") == "audio"
                else str(item.get("message") or ui('ui.a63c56cd6143'))
            )
            for item in current.get("schedule") or []
        ]
        await ui_send(interaction.response.send_message, ui('ui.f8a6ac8de083', v0=ui('ui.8dd88b62ef9a') if current.get('enabled') else ui('ui.7a2074030369'))
            + (ui_join("\n", lines) if lines else ui('ui.f2a6dc905b8a')), ephemeral=True)

    @chime_group.command(name="remove", description=ui('ui.05c8dbc030be'))
    @app_commands.describe(time_text=ui('ui.41373c186f35'))
    @locale_context
    async def chime_remove(interaction: discord.Interaction, time_text: str):
        if not await require_admin(interaction):
            return
        try:
            _hour, _minute, time_key = parse_time(time_text)
        except ValueError as error:
            await ui_send(interaction.response.send_message, str(error), ephemeral=True)
            return
        current = database.get_guild_hourly_chime(interaction.guild.id) or {"schedule": []}
        old_item = next(
            (item for item in current.get("schedule") or [] if item.get("time") == time_key),
            None,
        )
        schedule = [
            item for item in current.get("schedule") or [] if item.get("time") != time_key
        ]
        database.set_guild_hourly_chime_schedule(interaction.guild.id, schedule)
        if old_item and old_item.get("audio_path"):
            remove_managed_audio(old_item["audio_path"])
        await ui_send(interaction.response.send_message, ui('ui.19cef199617c', v0=time_key)
            if old_item
            else ui('ui.f991068aced7', v0=time_key), ephemeral=True)

    @chime_group.command(name="enabled", description=ui('ui.bde3c88c4426'))
    @app_commands.describe(enabled=ui('ui.125babce29a5'))
    @locale_context
    async def chime_enabled(interaction: discord.Interaction, enabled: bool):
        if not await require_admin(interaction):
            return
        database.set_guild_hourly_chime(interaction.guild.id, enabled)
        await ui_send(interaction.response.send_message, ui('ui.b96603454de4', v0=ui('ui.8dd88b62ef9a') if enabled else ui('ui.7a2074030369')), ephemeral=True)

    audio_group.add_command(trigger_group)
    audio_group.add_command(chime_group)
    tree.add_command(audio_group)
    return audio_group
