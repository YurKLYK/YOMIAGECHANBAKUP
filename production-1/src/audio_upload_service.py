"""Handle audio files submitted after a server setting prompt."""
from src.i18n import ui, ui_send, locale_context

import asyncio
import time
import uuid
from pathlib import Path

from src.audio_compression import AudioCompressionError, compress_if_needed
from src.ccfolia_service import DICE_EFFECT_TRIGGERS
from src.trigger_permissions import can_manage_triggers


class AudioUploadService:
    def __init__(
        self, pending, database, media, audio_dir, remove_managed_audio,
        *, plan_access=None, ffmpeg_path=None,
    ):
        self.pending = pending
        self.database = database
        self.media = media
        self.audio_dir = audio_dir
        self.remove_managed_audio = remove_managed_audio
        self.plan_access = plan_access
        self.ffmpeg_path = ffmpeg_path

    @locale_context
    async def request(self, interaction, kind, value):
        if interaction.guild is None:
            await ui_send(interaction.response.send_message, ui('ui.9c47c580cdab'), ephemeral=True)
            return
        self.pending[(interaction.guild.id, interaction.user.id)] = {
            "kind": kind,
            "value": str(value),
            "channel_id": interaction.channel_id,
            "expires": time.time() + 300,
        }
        label = {
            "trigger": ui('ui.369a8228a957', v0=value),
            "join_sound": ui('ui.b6cb168e598d'),
            "ccfolia_critical": ui('ui.480ac73da190'),
            "ccfolia_fumble": ui('ui.611c37b526bd'),
        }.get(kind, ui('ui.17d42a443e06', v0=value))
        await ui_send(interaction.response.send_message, ui('ui.02174a3df7e3', v0=label), ephemeral=True)

    async def handle(self, message) -> bool:
        if message.guild is None or message.author.bot:
            return False
        key = (message.guild.id, message.author.id)
        request = self.pending.get(key)
        if request is None:
            return False
        if time.time() > request["expires"]:
            self.pending.pop(key, None)
            return False
        if message.channel.id != request["channel_id"]:
            return False

        try:
            attachment = message.attachments[0] if message.attachments else None
            if attachment is None:
                await self._reply(message, ui('ui.a39506547ba5'))
                return True
            kind = request["kind"]
            filename = Path(attachment.filename or "").name
            if kind == "trigger":
                await self._save_trigger(message, attachment, filename, request)
            elif kind == "chime":
                await self._save_chime(message, attachment, filename, request)
            elif kind == "join_sound":
                await self._save_join_sound(message, attachment, filename)
            elif kind in {"ccfolia_critical", "ccfolia_fumble"}:
                await self._save_ccfolia_effect(message, attachment, filename, kind)
            else:
                await self._reply(message, ui('ui.9ad5b7a4c61c'))
            return True
        except AudioCompressionError as error:
            await self._reply(message, str(error))
            return True
        finally:
            if self.pending.get(key) is request:
                self.pending.pop(key, None)

    async def _save(self, message, attachment, filename):
        directory = self.audio_dir / str(message.guild.id)
        directory.mkdir(parents=True, exist_ok=True)
        target = (directory / filename).resolve()
        await attachment.save(target)
        try:
            return await compress_if_needed(
                target, plan_access=self.plan_access, user_id=message.author.id,
                ffmpeg_path=self.ffmpeg_path,
            )
        except AudioCompressionError:
            target.unlink(missing_ok=True)
            raise

    async def _save_trigger(self, message, attachment, filename, request):
        if not can_manage_triggers(message.guild, message.author, self.database):
            await self._reply(message, ui('ux.trigger_role_denied'))
            return
        trigger = str(request.get("value") or message.content).strip()
        suffix = Path(filename).suffix.lower()
        if not trigger or suffix not in self.media.AUDIO_EXTENSIONS or (attachment.size or 0) > self.media.AUDIO_MAX_BYTES:
            await self._reply(message, ui('ui.b673e01a0d8e'))
            return
        target = await self._save(message, attachment, ui('ui.85222141505a', v0=uuid.uuid4(), v1=suffix))
        old_path = self.database.get_wav_trigger(message.guild.id, trigger)
        self.database.set_wav_trigger(message.guild.id, trigger, str(target))
        if old_path and await asyncio.to_thread(Path(old_path).resolve) != target:
            self.remove_managed_audio(old_path)
        await self._reply(message, ui('ui.8afade93628f', v0=trigger))

    async def _save_join_sound(self, message, attachment, filename):
        if not self.media.is_mp3_filename(filename) or (attachment.size or 0) > self.media.MP3_MAX_BYTES:
            await self._reply(message, ui('ui.654a076d0361'))
            return
        target = await self._save(message, attachment, ui('ui.1f23c9a2f65c', v0=uuid.uuid4()))
        old_path = self.database.get_guild_join_sound(message.guild.id)
        self.database.set_guild_join_sound(message.guild.id, str(target))
        if old_path and await asyncio.to_thread(Path(old_path).resolve) != target:
            self.remove_managed_audio(old_path)
        await self._reply(message, ui('ui.56363865d09e'))

    async def _save_ccfolia_effect(self, message, attachment, filename, kind):
        suffix = Path(filename).suffix.lower()
        if suffix not in self.media.AUDIO_EXTENSIONS or (attachment.size or 0) > self.media.AUDIO_MAX_BYTES:
            await self._reply(message, ui('ui.b673e01a0d8e'))
            return
        outcome = kind.removeprefix("ccfolia_")
        trigger = DICE_EFFECT_TRIGGERS[outcome]
        target = await self._save(message, attachment, ui('ui.dc482157cd5b', v0=kind, v1=uuid.uuid4(), v2=suffix))
        old_path = self.database.get_wav_trigger(message.guild.id, trigger)
        self.database.set_wav_trigger(message.guild.id, trigger, str(target))
        if old_path and await asyncio.to_thread(Path(old_path).resolve) != target:
            self.remove_managed_audio(old_path)
        label = ui('ui.e7d0d2013b10') if outcome == "critical" else ui('ui.cb7da3c5fc02')
        await self._reply(message, ui('ui.fa24442b4b14', v0=label))

    async def _save_chime(self, message, attachment, filename, request):
        if not self.media.is_mp3_filename(filename) or (attachment.size or 0) > self.media.MP3_MAX_BYTES:
            await self._reply(message, ui('ui.50c5ab45ba1c'))
            return
        try:
            hour, minute = (int(part) for part in str(request.get("value") or message.content).strip().split(":", 1))
        except (TypeError, ValueError):
            hour = minute = -1
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            await self._reply(message, ui('ui.088f3d2f2911'))
            return
        time_key = ui('ui.74cc5214f1b5', v0=format(hour, ui('ui.4bd9353c458f')), v1=format(minute, ui('ui.4bd9353c458f')))
        target = await self._save(message, attachment, ui('ui.277cf4793d34', v0=format(hour, ui('ui.4bd9353c458f')), v1=format(minute, ui('ui.4bd9353c458f')), v2=uuid.uuid4()))
        current = self.database.get_guild_hourly_chime(message.guild.id) or {"enabled": True, "schedule": []}
        old_schedule = current.get("schedule") or []
        old_item = next((item for item in old_schedule if item.get("time") == time_key), None)
        schedule = [item for item in old_schedule if item.get("time") != time_key]
        schedule.append({"time": time_key, "message": "", "mode": "audio", "audio_path": str(target)})
        schedule.sort(key=lambda item: item["time"])
        self.database.set_guild_hourly_chime_schedule(message.guild.id, schedule)
        self.database.set_guild_hourly_chime(message.guild.id, bool(current.get("enabled", True)))
        if old_item and old_item.get("audio_path"):
            self.remove_managed_audio(old_item["audio_path"])
        await self._reply(message, ui('ui.98d58a7699a8', v0=time_key))

    @staticmethod
    async def _reply(message, content):
        await ui_send(message.channel.send, content, delete_after=10)
