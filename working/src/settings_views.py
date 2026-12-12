import sys

import discord

from src.custom_emojis import render as ui_emoji
from src.i18n import ui, ui_join, ui_send, locale_context
from src.global_dictionary_views import GlobalDictionaryReviewView
from src.ccfolia_key_views import CCFoliaKeyView
from src.menu_button_config import (
    TSUKEMONO_HIDDEN_SETTING_VALUES, button_emoji,
    visible_setting_options,
)
from src.tsukemono_mode import tsukemono_mode
from src import speaker_pages
from src.trigger_permissions import can_manage_triggers


def _parse_chime_time(value):
    """時報設定の時刻を検証し、保存時の HH:MM 表記へ揃える。"""
    try:
        hour, minute = (int(part) for part in str(value).strip().split(":", 1))
    except (TypeError, ValueError) as error:
        raise ValueError(ui('ui.088f3d2f2911')) from error
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError(ui('ui.abdf54c6ae8e'))
    return ui(
        'ui.74cc5214f1b5',
        v0=format(hour, ui('ui.4bd9353c458f')),
        v1=format(minute, ui('ui.4bd9353c458f')),
    )


def create_settings_view(
    database,
    speaker_choices,
    set_mix_settings,
    lightweight_tts_available=True,
    configure_pinned_menu=None,
    request_audio_upload=None,
    remove_managed_audio=None,
    plan_access=None,
    request_global_dictionary=None,
    client=None,
    radio_manager=None,
    congestion_observer=None,
    application_id=None,
    nav_items_factory=None,
) -> discord.ui.View:
    """依存するDBと権限判定を共有する設定用 View 群を組み立てる。"""
    # 古い main.py のホットリロードでは、実体の PlanAccessStore ではなく
    # plan_access モジュールが渡る場合がある。ここで復元し、再起動なしの
    # !ysync で稼働中プロセスにも修正を反映する。
    if plan_access is not None and not hasattr(plan_access, "has_feature"):
        runtime = sys.modules.get("__main__")
        plan_access = getattr(runtime, "entitlement_store", None)

    @locale_context
    async def is_admin(interaction):
        allowed = bool(
            interaction.guild is not None
            and interaction.user.guild_permissions.administrator
        )
        if not allowed:
            await ui_send(interaction.response.send_message, ui('ui.780334a8266d'), ephemeral=True)
        return allowed

    @locale_context
    async def is_trigger_manager(interaction):
        if not await is_admin(interaction):
            return False
        if not can_manage_triggers(interaction.guild, interaction.user, database):
            await ui_send(interaction.response.send_message, ui('ux.trigger_role_denied'), ephemeral=True)
            return False
        return True

    class AdminView(discord.ui.View):
        @locale_context
        async def interaction_check(self, interaction):
            return await is_admin(interaction)

    class AdminModal(discord.ui.Modal):
        @locale_context
        async def interaction_check(self, interaction):
            return await is_admin(interaction)

    class ToggleSettingButton(discord.ui.Button):
        def __init__(self, setting, enabled, current=None):
            labels = {
                "overlap": ui('ui.4367719b5ccb'),
                "join_notice": ui('ui.38ce0110f240'),
                "voice_message": ui('ui.5e989d62d718'),
                "bot_messages": ui('ui.b5f99300e5d5'),
                "webhook_messages": ui('ui.ae45acc9f7a2'),
                "emoji_names": ui('ui.806dfe903c78'),
                "bert_pronunciation": ui('ui.3a91719fda29'),
                "music_title": ui('ui.137fbb699704'),
            }
            super().__init__(
                label=(ui('ui.7f9033afc9f7') if enabled else ui('ui.9b3ac8a1e694')) if enabled == current else (ui('ui.3a2bb8c35fca') if enabled else ui('ui.5c514cb0255e')),
                disabled=enabled == current,
                emoji=ui_emoji("✅") if enabled else ui_emoji("⏹️"),
                style=(
                    discord.ButtonStyle.success
                    if enabled
                    else discord.ButtonStyle.secondary
                ),
            )
            self.setting = setting
            self.enabled_value = enabled
            self.setting_label = labels[setting]

        @locale_context
        async def callback(self, interaction):
            if self.setting == "join_notice":
                if not await is_admin(interaction):
                    return
                database.set_guild_join_notice_enabled(interaction.guild.id, self.enabled_value)
            elif self.setting == "overlap":
                database.set_guild_voice_overlap(
                    interaction.guild.id, self.enabled_value
                )
            elif self.setting == "voice_message":
                database.set_guild_voice_message_enabled(
                    interaction.guild.id, self.enabled_value
                )
            elif self.setting == "bot_messages":
                database.set_guild_read_bot_messages(
                    interaction.guild.id, self.enabled_value
                )
            elif self.setting == "webhook_messages":
                database.set_guild_read_webhook_messages(
                    interaction.guild.id, self.enabled_value
                )
            elif self.setting == "emoji_names":
                database.set_guild_read_custom_emoji_names(
                    interaction.guild.id, self.enabled_value
                )
            elif self.setting == "bert_pronunciation":
                if self.enabled_value and plan_access is not None and not plan_access.has_feature(
                    interaction.user.id, "bert_pronunciation"
                ):
                    await ui_send(interaction.response.send_message, ui('ui.c3842046ab34'), ephemeral=True)
                    return
                database.set_guild_bert_pronunciation_enabled(
                    interaction.guild.id, self.enabled_value
                )
            else:
                database.set_music_title_announce_enabled(
                    interaction.guild.id, self.enabled_value
                )
            state = ui('ui.8dd88b62ef9a') if self.enabled_value else ui('ui.7a2074030369')
            await ui_send(interaction.response.edit_message, content=ui('ui.f8893f91dae7', v0=self.setting_label, v1=state), view=ToggleSettingView(self.setting, self.enabled_value))

    class ToggleSettingView(AdminView):
        def __init__(self, setting, current):
            super().__init__(timeout=600)
            self.add_item(ToggleSettingButton(setting, True, current))
            self.add_item(ToggleSettingButton(setting, False, current))

    class MessageSourceToggle(discord.ui.Button):
        def __init__(self, source, enabled):
            self.source = source
            name = ui('ui.dab4c035872a') if source == "bot" else ui('ui.fcbefd7ab0f3')
            super().__init__(
                label=ui('ui.af067827d71d', v0=name, v1=ui('ui.a369b1399e8e') if enabled else ui('ui.57ac9a771b40')),
                style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
            )

        @locale_context
        async def callback(self, interaction):
            guild_id = interaction.guild.id
            if self.source == "bot":
                database.set_guild_read_bot_messages(guild_id, not database.get_guild_read_bot_messages(guild_id))
            else:
                database.set_guild_read_webhook_messages(guild_id, not database.get_guild_read_webhook_messages(guild_id))
            bot_enabled = database.get_guild_read_bot_messages(guild_id)
            webhook_enabled = database.get_guild_read_webhook_messages(guild_id)
            await ui_send(interaction.response.edit_message, content=ui('ui.b1bfbd06bd9e', v0='ON' if bot_enabled else 'OFF', v1='ON' if webhook_enabled else 'OFF'), view=MessageSourceSettingsView(bot_enabled, webhook_enabled))

    class MessageSourceSettingsView(AdminView):
        def __init__(self, bot_enabled, webhook_enabled):
            super().__init__(timeout=600)
            self.add_item(MessageSourceToggle("bot", bot_enabled))
            self.add_item(MessageSourceToggle("webhook", webhook_enabled))

    class UserMuteSelect(discord.ui.UserSelect):
        def __init__(self):
            super().__init__(placeholder=ui('ui.dbf4510368bd'), min_values=1, max_values=1)

        @locale_context
        async def callback(self, interaction):
            user = self.values[0]
            muted = not database.is_user_reading_muted(interaction.guild.id, user.id)
            database.set_user_reading_muted(interaction.guild.id, user.id, muted)
            await ui_send(interaction.response.edit_message,
                          content=muted_users_label(interaction.guild.id),
                          view=UserMuteSettingsView(), allowed_mentions=discord.AllowedMentions.none())

    def muted_users_label(guild_id):
        users = database.list_muted_reading_users(guild_id, limit=100)
        shown = "、".join(f"<@{user_id}>" for user_id in users[:20])
        return ui('ux.muted_users_current', v0=shown or ui('ux.none'),
                  v1=ui('ux.more_users', v0=len(users) - 20) if len(users) > 20 else "")

    class UserMuteSettingsView(AdminView):
        def __init__(self):
            super().__init__(timeout=600)
            self.add_item(UserMuteSelect())

    def read_channel_label(interaction):
        channel_id = database.get_guild_read_channel(interaction.guild.id)
        if channel_id == 0:
            return ui('ux.read_channel_all')
        if channel_id is None:
            return ui('ux.read_channel_voice_only')
        channel = interaction.guild.get_channel(channel_id)
        return channel.mention if channel else ui('ux.read_channel_missing', v0=channel_id)

    class ReadChannelSelect(discord.ui.ChannelSelect):
        def __init__(self):
            super().__init__(placeholder=ui('ux.read_channel_choose'),
                             channel_types=[discord.ChannelType.text], min_values=1, max_values=1)

        @locale_context
        async def callback(self, interaction):
            channel = interaction.guild.get_channel(self.values[0].id)
            me = interaction.guild.me
            permissions = channel.permissions_for(me) if channel is not None and me is not None else None
            if permissions is None or not permissions.view_channel:
                await ui_send(interaction.response.send_message, ui('ux.read_channel_unavailable'), ephemeral=True)
                return
            database.set_guild_read_channel(interaction.guild.id, channel.id)
            await ui_send(interaction.response.edit_message,
                          content=ui('ux.read_channel_current', v0=read_channel_label(interaction)),
                          view=ReadChannelSettingsView())

    class ReadChannelSettingsView(AdminView):
        def __init__(self):
            super().__init__(timeout=600)
            self.add_item(ReadChannelSelect())

        @discord.ui.button(label=ui('ux.read_channel_voice_only'), style=discord.ButtonStyle.secondary)
        @locale_context
        async def voice_only(self, interaction, _button):
            database.clear_guild_read_channel(interaction.guild.id)
            await ui_send(interaction.response.edit_message,
                          content=ui('ux.read_channel_current', v0=read_channel_label(interaction)),
                          view=ReadChannelSettingsView())

        @discord.ui.button(label=ui('ux.read_channel_all'), style=discord.ButtonStyle.secondary)
        @locale_context
        async def all_channels(self, interaction, _button):
            database.set_guild_read_channel(interaction.guild.id, 0)
            await ui_send(interaction.response.edit_message,
                          content=ui('ux.read_channel_current', v0=read_channel_label(interaction)),
                          view=ReadChannelSettingsView())

    class AnnouncementChannelSelect(discord.ui.ChannelSelect):
        def __init__(self):
            super().__init__(
                placeholder=ui('ui.820b4040170e'),
                channel_types=[discord.ChannelType.text],
                min_values=1,
                max_values=1,
            )

        @locale_context
        async def callback(self, interaction):
            channel = interaction.guild.get_channel(self.values[0].id)
            if channel is None:
                await ui_send(interaction.response.send_message, ui('ui.11601244fec2'), ephemeral=True)
                return
            me = interaction.guild.me
            permissions = channel.permissions_for(me) if me is not None else None
            if permissions is None or not permissions.send_messages or not permissions.embed_links:
                await ui_send(interaction.response.send_message, ui('ui.67f67012b9ac'), ephemeral=True)
                return
            database.set_guild_announcement_channel(interaction.guild.id, channel.id)
            await ui_send(interaction.response.edit_message,
                          content=notification_content(interaction.guild),
                          view=NotificationSettingsView(interaction.guild.id))

    def notification_content(guild):
        channel_id = database.get_guild_announcement_channel(guild.id)
        channel = guild.get_channel(channel_id) if channel_id else None
        destination = channel.mention if channel else ui('ux.notification_auto')
        maintenance = ui('ui.8dd88b62ef9a') if database.get_guild_maintenance_notifications_enabled(guild.id) else ui('ui.7a2074030369')
        update = ui('ui.8dd88b62ef9a') if database.get_guild_update_notifications_enabled(guild.id) else ui('ui.7a2074030369')
        return ui('ux.notification_current', v0=destination, v1=maintenance, v2=update)

    class NotificationToggle(discord.ui.Button):
        def __init__(self, kind, enabled):
            self.kind = kind
            super().__init__(
                label=(ui('ui.607de35093bd') if kind == "maintenance" else ui('ui.e8c1b4d2957f'))
                + (ui('ui.0185500fe484') if enabled else ui('ui.70c9d8506fc1')),
                style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
                row=1,
            )

        @locale_context
        async def callback(self, interaction):
            guild_id = interaction.guild.id
            if self.kind == "maintenance":
                current = database.get_guild_maintenance_notifications_enabled(guild_id)
                database.set_guild_maintenance_notifications_enabled(guild_id, not current)
            else:
                current = database.get_guild_update_notifications_enabled(guild_id)
                database.set_guild_update_notifications_enabled(guild_id, not current)
            await ui_send(interaction.response.edit_message, content=notification_content(interaction.guild), view=NotificationSettingsView(guild_id))

    class NotificationSettingsView(AdminView):
        def __init__(self, guild_id):
            super().__init__(timeout=600)
            self.add_item(AnnouncementChannelSelect())
            self.add_item(NotificationToggle(
                "maintenance", database.get_guild_maintenance_notifications_enabled(guild_id)
            ))
            self.add_item(NotificationToggle(
                "update", database.get_guild_update_notifications_enabled(guild_id)
            ))

        @discord.ui.button(label=ui('ui.c20fd52306d6'), style=discord.ButtonStyle.secondary, row=2)
        @locale_context
        async def auto_channel(self, interaction, _button):
            database.set_guild_announcement_channel(interaction.guild.id, None)
            await ui_send(interaction.response.edit_message,
                          content=notification_content(interaction.guild),
                          view=NotificationSettingsView(interaction.guild.id))

        @discord.ui.button(label=ui('ui.2f158fe975b2'), style=discord.ButtonStyle.danger, row=2)
        @locale_context
        async def disable_owned(self, interaction, _button):
            if interaction.guild.owner_id != interaction.user.id:
                await ui_send(interaction.response.send_message, ui('ui.9c8e8ea72b8e'), ephemeral=True)
                return
            owned = [guild for guild in getattr(client, "guilds", ()) if guild.owner_id == interaction.user.id]
            for guild in owned:
                database.set_guild_maintenance_notifications_enabled(guild.id, False)
                database.set_guild_update_notifications_enabled(guild.id, False)
            await ui_send(interaction.response.edit_message,
                          content=notification_content(interaction.guild),
                          view=NotificationSettingsView(interaction.guild.id))
            await ui_send(interaction.followup.send, ui('ui.247c394c8743', v0=len(owned)), ephemeral=True)

    class VoiceTuningModal(AdminModal, title=ui('ui.58908f6f4b37')):
        def __init__(self, current, parent_message=None):
            super().__init__()
            self.parent_message = parent_message
            self.speed = discord.ui.TextInput(
                label=ui('ui.51764990bab3'),
                default=str(current.get("speed", 1.0)),
                max_length=4,
            )
            self.pitch = discord.ui.TextInput(
                label=ui('ui.c69f82c8dc77'),
                default=str(current.get("pitch", 0)),
                max_length=3,
            )
            self.add_item(self.speed)
            self.add_item(self.pitch)

        @locale_context
        async def on_submit(self, interaction: discord.Interaction):
            current = database.get_guild_voice_settings(interaction.guild.id)
            try:
                speaker = int(current.get("speaker", 2))
                speed = float(str(self.speed.value).strip())
                pitch = int(str(self.pitch.value).strip())
            except ValueError:
                await ui_send(interaction.response.send_message, ui('ui.88c3da3a6ccc'), ephemeral=True)
                return
            if not 0.5 <= speed <= 2.0 or not -24 <= pitch <= 24:
                await ui_send(interaction.response.send_message, ui('ui.2f59fc227d87'), ephemeral=True)
                return
            database.set_guild_voice_settings(interaction.guild.id, speaker, speed, pitch)
            await ui_send(interaction.response.send_message, ui('ui.1e27ec982f04', v0=speed, v1=pitch), ephemeral=True)
            if self.parent_message is not None:
                selected = next((str(choice.name) for choice in speaker_choices
                                 if int(choice.value) == speaker), str(speaker))
                try:
                    await ui_send(self.parent_message.edit,
                                  content=ui('ux.voice_current', v0=selected, v1=speed, v2=pitch),
                                  view=VoiceSettingsView(database.get_guild_voice_settings(interaction.guild.id)))
                except discord.HTTPException:
                    pass

    class SpeakerSelect(discord.ui.Select):
        def __init__(self, current, page=0):
            current_speaker = int(current.get("speaker", 2))
            available = bool(speaker_choices)
            options = speaker_pages.options(speaker_choices, page, current_speaker)
            if not options:
                options = [discord.SelectOption(label=ui('ui.8902ed6ac280'), value="unavailable")]
            super().__init__(
                placeholder=ui('ui.33d5d9c76e94'),
                options=options,
                disabled=not available,
            )

        @locale_context
        async def callback(self, interaction: discord.Interaction):
            current = database.get_guild_voice_settings(interaction.guild.id)
            speaker = int(self.values[0])
            database.set_guild_voice_settings(
                interaction.guild.id,
                speaker,
                float(current.get("speed", 1.0)),
                int(current.get("pitch", 0)),
            )
            selected = next(
                (str(choice.name) for choice in speaker_choices if int(choice.value) == speaker),
                str(speaker),
            )
            new_view = VoiceSettingsView(database.get_guild_voice_settings(interaction.guild.id))
            await ui_send(interaction.response.edit_message,
                          content=ui('ux.voice_current', v0=selected,
                                     v1=database.get_guild_voice_settings(interaction.guild.id)['speed'],
                                     v2=database.get_guild_voice_settings(interaction.guild.id)['pitch']),
                          view=new_view)

    class VoiceSpeakerPageButton(discord.ui.Button):
        def __init__(self, step):
            super().__init__(label=ui('ux.speaker_previous') if step < 0 else ui('ux.speaker_next'),
                             style=discord.ButtonStyle.secondary)
            self.step = step

        @locale_context
        async def callback(self, interaction):
            self.view.page += self.step
            self.view.sync_speaker_page()
            await ui_send(interaction.response.edit_message, view=self.view)

    class VoiceSettingsView(AdminView):
        def __init__(self, current):
            super().__init__(timeout=600)
            self.current = current
            self.page = speaker_pages.page_for(speaker_choices, current.get('speaker', 2))
            self.speaker_select = SpeakerSelect(current, self.page)
            self.add_item(self.speaker_select)
            if len(speaker_choices) > speaker_pages.PAGE_SIZE:
                self.add_item(VoiceSpeakerPageButton(-1))
                self.add_item(VoiceSpeakerPageButton(1))
                self.sync_speaker_page()

        def sync_speaker_page(self):
            self.speaker_select.options = speaker_pages.options(
                speaker_choices, self.page, self.current.get('speaker', 2)
            )
            for item in self.children:
                if isinstance(item, VoiceSpeakerPageButton):
                    item.disabled = self.page + item.step < 0 or self.page + item.step >= speaker_pages.page_count(speaker_choices)

        @discord.ui.button(label=ui('ui.40d6e9ca7856'), emoji=ui_emoji("🎛️"), style=discord.ButtonStyle.secondary)
        @locale_context
        async def tuning(self, interaction: discord.Interaction, _button):
            await ui_send(interaction.response.send_modal, VoiceTuningModal(
                database.get_guild_voice_settings(interaction.guild.id), interaction.message))

    class TTSEngineSelect(discord.ui.Select):
        def __init__(self, current):
            options = [
                discord.SelectOption(
                    label="VOICEVOX",
                    value="voicevox",
                    description=ui('ui.e54f1ec8ba3f'),
                    default=current == "voicevox",
                )
            ]
            if lightweight_tts_available:
                options.append(
                    discord.SelectOption(
                        label=ui('ui.c323f7e2fa0e'),
                        value="lightweight",
                        description=ui('ui.11a94a6c357b'),
                        default=current == "lightweight",
                    )
                )
            super().__init__(placeholder=ui('ui.13692ced7165'), options=options)

        @locale_context
        async def callback(self, interaction: discord.Interaction):
            engine = self.values[0]
            database.set_guild_tts_engine(interaction.guild.id, engine)
            label = "VOICEVOX" if engine == "voicevox" else ui('ui.fdd104e9b906')
            await ui_send(interaction.response.send_message, ui('ui.4a125eef50ca', v0=label), ephemeral=True)

    class TTSEngineSettingsView(AdminView):
        def __init__(self, current):
            super().__init__(timeout=600)
            self.add_item(TTSEngineSelect(current))

    class AutojoinModeSelect(discord.ui.Select):
        def __init__(self, enabled, mode):
            options = [
                discord.SelectOption(label=ui('ui.519ef76b5705'), value="off", emoji=ui_emoji("⏹️")),
                discord.SelectOption(label=ui('ui.9f2f10cd7a25'), value="voice", emoji=ui_emoji("🔊")),
                discord.SelectOption(label=ui('ui.d4d661c81fb3'), value="music", emoji=ui_emoji("🎵")),
                discord.SelectOption(label=ui('ui.5503b9fcd923'), value="mix", emoji=ui_emoji("🎚️")),
                discord.SelectOption(label=ui('ui.3fc22cc4aadf'), value="ask", emoji=ui_emoji("❔")),
            ]
            selected = mode if enabled else "off"
            for option in options:
                option.default = option.value == selected
            super().__init__(placeholder=ui('ui.a938741d34f6'), options=options)

        @locale_context
        async def callback(self, interaction: discord.Interaction):
            selected = self.values[0]
            enabled = selected != "off"
            database.set_guild_autojoin(interaction.guild.id, enabled)
            if enabled:
                database.set_guild_autojoin_mode(interaction.guild.id, selected)
            label = next(option.label for option in self.options if option.value == selected)
            await ui_send(interaction.response.send_message, ui('ui.51f20c1ee4b0', v0=label), ephemeral=True)

    class AutojoinSettingsView(AdminView):
        def __init__(self, enabled, mode):
            super().__init__(timeout=600)
            self.add_item(AutojoinModeSelect(enabled, mode))
            self.add_item(AutojoinDefaultChannelSelect())
            self.add_item(AutojoinVoiceChannelSelect())

        @discord.ui.button(label="共通: 送信しない", style=discord.ButtonStyle.secondary, row=3)
        @locale_context
        async def disable_notifications(self, interaction, _button):
            database.set_guild_autojoin_notification_enabled(interaction.guild.id, False)
            await ui_send(interaction.response.send_message, "自動参加時のメッセージ通知を無効にしました。", ephemeral=True)

        @discord.ui.button(label="共通: 自動（接続先VCのチャット）", style=discord.ButtonStyle.success, row=4)
        @locale_context
        async def clear_default_channel(self, interaction, _button):
            database.set_guild_autojoin_notification_channel(interaction.guild.id, None)
            database.set_guild_autojoin_notification_enabled(interaction.guild.id, True)
            await ui_send(interaction.response.send_message, "共通通知先を従来どおりの自動選択に戻しました。", ephemeral=True)

    class AutojoinDefaultChannelSelect(discord.ui.ChannelSelect):
        def __init__(self):
            super().__init__(placeholder="共通: チャンネルを指定（テキスト/VC）", channel_types=[discord.ChannelType.text, discord.ChannelType.voice, discord.ChannelType.stage_voice], min_values=1, max_values=1, row=1)

        @locale_context
        async def callback(self, interaction):
            database.set_guild_autojoin_notification_channel(interaction.guild.id, self.values[0].id)
            database.set_guild_autojoin_notification_enabled(interaction.guild.id, True)
            await ui_send(interaction.response.send_message, f"共通の通知先を {self.values[0].mention} に設定しました。", ephemeral=True)

    class AutojoinVoiceChannelSelect(discord.ui.ChannelSelect):
        def __init__(self):
            super().__init__(placeholder="詳細設定するボイスチャンネルを選択", channel_types=[discord.ChannelType.voice, discord.ChannelType.stage_voice], min_values=1, max_values=1, row=2)

        @locale_context
        async def callback(self, interaction):
            channel = self.values[0]
            await ui_send(interaction.response.send_message, _autojoin_channel_summary(interaction.guild.id, channel), view=AutojoinChannelSettingsView(interaction.guild.id, channel.id), ephemeral=True)

    def _autojoin_channel_summary(guild_id, channel):
        setting = database.get_autojoin_channel_setting(guild_id, channel.id) or {}

        def inherited(value):
            return "共通設定を使用" if value is None else ("有効" if bool(value) else "無効")

        if setting.get("notification_channel_override"):
            target_id = setting.get("notification_channel_id")
            target = f"<#{target_id}>" if target_id else "送信先なし"
        else:
            target = "共通設定を使用"
        return (
            f"**{channel.name} の自動参加設定**\n"
            f"自動参加: {inherited(setting.get('autojoin_enabled'))}\n"
            f"通知先: {target}\n"
            f"メッセージ通知: {inherited(setting.get('message_notification_enabled'))}"
        )

    def _update_autojoin_channel(guild_id, voice_channel_id, **changes):
        current = database.get_autojoin_channel_setting(guild_id, voice_channel_id) or {
            "autojoin_enabled": None,
            "notification_channel_id": None,
            "notification_channel_override": 0,
            "message_notification_enabled": None,
        }
        current.update(changes)
        database.set_autojoin_channel_setting(guild_id, voice_channel_id, **current)

    class AutojoinStateSelect(discord.ui.Select):
        def __init__(self, guild_id, voice_channel_id):
            self.guild_id = guild_id
            self.voice_channel_id = voice_channel_id
            super().__init__(placeholder="自動参加の状態を選択", options=[
                discord.SelectOption(label="共通設定を使用", value="inherit"),
                discord.SelectOption(label="このVCでは有効", value="on"),
                discord.SelectOption(label="このVCでは無効（除外）", value="off"),
            ], row=0)

        @locale_context
        async def callback(self, interaction):
            value = None if self.values[0] == "inherit" else self.values[0] == "on"
            _update_autojoin_channel(self.guild_id, self.voice_channel_id, autojoin_enabled=value)
            await ui_send(interaction.response.send_message, "自動参加設定を更新しました。", ephemeral=True)

    class AutojoinNoticeSelect(discord.ui.Select):
        def __init__(self, guild_id, voice_channel_id):
            self.guild_id = guild_id
            self.voice_channel_id = voice_channel_id
            super().__init__(placeholder="参加時メッセージ通知の状態を選択", options=[
                discord.SelectOption(label="共通設定を使用", value="inherit"),
                discord.SelectOption(label="このVCでは有効", value="on"),
                discord.SelectOption(label="このVCでは無効", value="off"),
            ], row=1)

        @locale_context
        async def callback(self, interaction):
            value = None if self.values[0] == "inherit" else self.values[0] == "on"
            _update_autojoin_channel(self.guild_id, self.voice_channel_id, message_notification_enabled=value)
            await ui_send(interaction.response.send_message, "メッセージ通知設定を更新しました。", ephemeral=True)

    class AutojoinChannelTargetSelect(discord.ui.ChannelSelect):
        def __init__(self, guild_id, voice_channel_id):
            self.guild_id = guild_id
            self.voice_channel_id = voice_channel_id
            super().__init__(placeholder="このVC: チャンネルを指定（テキスト/VC）", channel_types=[discord.ChannelType.text, discord.ChannelType.voice, discord.ChannelType.stage_voice], min_values=1, max_values=1, row=2)

        @locale_context
        async def callback(self, interaction):
            _update_autojoin_channel(self.guild_id, self.voice_channel_id, notification_channel_id=self.values[0].id, notification_channel_override=True, message_notification_enabled=True)
            await ui_send(interaction.response.send_message, f"このVCの通知先を {self.values[0].mention} に設定しました。", ephemeral=True)

    class AutojoinChannelSettingsView(AdminView):
        def __init__(self, guild_id, voice_channel_id):
            super().__init__(timeout=600)
            self.guild_id = guild_id
            self.voice_channel_id = voice_channel_id
            self.add_item(AutojoinStateSelect(guild_id, voice_channel_id))
            self.add_item(AutojoinNoticeSelect(guild_id, voice_channel_id))
            self.add_item(AutojoinChannelTargetSelect(guild_id, voice_channel_id))

        @discord.ui.button(label="通知先を共通設定に戻す", style=discord.ButtonStyle.secondary, row=3)
        @locale_context
        async def inherit_target(self, interaction, _button):
            _update_autojoin_channel(self.guild_id, self.voice_channel_id, notification_channel_id=None, notification_channel_override=False)
            await ui_send(interaction.response.send_message, "通知先を共通設定に戻しました。", ephemeral=True)

        @discord.ui.button(label="このVC: 自動（VCのチャット）", style=discord.ButtonStyle.success, row=3)
        @locale_context
        async def automatic_target(self, interaction, _button):
            _update_autojoin_channel(self.guild_id, self.voice_channel_id, notification_channel_id=None, notification_channel_override=True, message_notification_enabled=True)
            await ui_send(interaction.response.send_message, "このVCでは接続先VCのチャットへ送信します。", ephemeral=True)

        @discord.ui.button(label="個別設定をすべて削除", style=discord.ButtonStyle.danger, row=4)
        @locale_context
        async def clear_settings(self, interaction, _button):
            database.clear_autojoin_channel_setting(self.guild_id, self.voice_channel_id)
            await ui_send(interaction.response.send_message, "このVCの個別設定を削除しました。", ephemeral=True)

    class EEWScaleSelect(discord.ui.Select):
        def __init__(self, current):
            selected = str(current["min_scale"]) if current["enabled"] else "off"
            options = [
                discord.SelectOption(label=ui('ui.0003e63704a5'), value="off", emoji=ui_emoji("🔕")),
                discord.SelectOption(label=ui('ui.a2f716ba6c82'), value="40"),
                discord.SelectOption(label=ui('ui.644af4d807fb'), value="45"),
                discord.SelectOption(label=ui('ui.8c8086676f22'), value="50"),
                discord.SelectOption(label=ui('ui.c4989bb4c499'), value="55"),
                discord.SelectOption(label=ui('ui.4a8f93435e38'), value="60"),
                discord.SelectOption(label=ui('ui.66180029a56b'), value="70"),
            ]
            for option in options:
                option.default = option.value == selected
            super().__init__(placeholder=ui('ui.3b6a5c0b1cbc'), options=options)

        @locale_context
        async def callback(self, interaction: discord.Interaction):
            selected = self.values[0]
            if selected == "off":
                current = database.get_guild_eew_settings(interaction.guild.id)
                database.set_guild_eew_settings(interaction.guild.id, False, current["min_scale"])
                result = ui('ui.7a893acabf0f')
            else:
                database.set_guild_eew_settings(interaction.guild.id, True, int(selected))
                label = next(option.label for option in self.options if option.value == selected)
                result = ui('ui.e960af5122ba', v0=label)
            await ui_send(interaction.response.send_message, result, ephemeral=True)

    class EEWSettingsView(AdminView):
        def __init__(self, current):
            super().__init__(timeout=600)
            self.add_item(EEWScaleSelect(current))

    class DictionarySettingsModal(AdminModal, title=ui('ui.5b7818b5f87f')):
        word = discord.ui.TextInput(label=ui('ui.270ee44ce823'), placeholder=ui('ui.8c797513e549'), max_length=100)
        reading = discord.ui.TextInput(label=ui('ui.928f4b333a50'), placeholder=ui('ui.1d6aa424937f'), required=False, max_length=100)

        @locale_context
        async def on_submit(self, interaction: discord.Interaction):
            word = str(self.word.value).strip()
            reading = str(self.reading.value).strip()
            if not word:
                await ui_send(interaction.response.send_message, ui('ui.83359dd3fed5'), ephemeral=True)
                return
            if reading:
                database.set_guild_dictionary_entry(interaction.guild.id, word, reading)
                result = ui('ui.7a7d07f18715', v0=word, v1=reading)
            else:
                deleted = database.delete_guild_dictionary_entry(interaction.guild.id, word)
                result = ui('ui.50915f5ab01c', v0=word) if deleted else ui('ui.b0f6df4dc7e9')
            await ui_send(interaction.response.send_message, result, ephemeral=True)

    class GlobalDictionaryRequestModal(
        AdminModal, title=ui('ui.8305972794b7')
    ):
        word = discord.ui.TextInput(
            label=ui('ui.270ee44ce823'), placeholder=ui('ui.8c797513e549'), max_length=100
        )
        reading = discord.ui.TextInput(
            label=ui('ui.8f79d75a6085'), placeholder=ui('ui.1d6aa424937f'), max_length=100
        )

        @locale_context
        async def on_submit(self, interaction: discord.Interaction):
            word = str(self.word.value).strip()
            reading = str(self.reading.value).strip()
            if not word or not reading:
                await ui_send(interaction.response.send_message, ui('ui.7e4f211f40e3'), ephemeral=True)
                return
            if request_global_dictionary is not None:
                await request_global_dictionary(interaction, word, reading)
                return
            request_id = database.create_global_dictionary_request(
                interaction.guild.id, interaction.user.id, word, reading
            )
            reviewer_id = int(
                getattr(interaction.client, "yomiage_admin_id", 0) or 0
            )
            try:
                reviewer = await interaction.client.fetch_user(reviewer_id)
                await ui_send(reviewer.send, ui('ui.47a543889729', v0=request_id, v1=word, v2=reading, v3=interaction.user, v4=interaction.user.id, v5=interaction.guild.name, v6=interaction.guild.id), view=GlobalDictionaryReviewView(
                        database, reviewer_id, request_id
                    ))
            except discord.HTTPException:
                await ui_send(interaction.response.send_message, ui('ui.f8cf8ae5a41e'), ephemeral=True)
                return
            await ui_send(interaction.response.send_message, ui('ui.8def735b1efe'), ephemeral=True)

    class SpeechVolumeModal(AdminModal, title=ui('ui.c5d927f2e6a5')):
        def __init__(self, guild_id):
            super().__init__()
            self.volume = discord.ui.TextInput(
                label=ui('ui.b3b359a9688e'),
                default=str(round(database.get_guild_mix_settings(guild_id)["speech_volume"] * 100)),
                placeholder=ui('ui.c39d95ada7ba'),
            )
            self.add_item(self.volume)

        @locale_context
        async def on_submit(self, interaction):
            try:
                volume = int(str(self.volume.value).strip())
                if not 0 <= volume <= 200:
                    raise ValueError
            except ValueError:
                await ui_send(interaction.response.send_message, ui('ui.82387e3c9ebc'), ephemeral=True)
                return
            settings = database.get_guild_mix_settings(interaction.guild.id)
            await set_mix_settings(
                interaction, round(settings["music_volume"] * 100), volume,
                round(settings["ducking_volume"] * 100),
            )

    class MixSettingsModal(AdminModal, title=ui('ui.489236d7d4ff')):
        def __init__(self, settings):
            super().__init__()
            self.music = discord.ui.TextInput(
                label=ui('ui.32c79fd48d50'),
                default=str(round(settings["music_volume"] * 100)),
            )
            self.speech = discord.ui.TextInput(
                label=ui('ui.b3b359a9688e'),
                default=str(round(settings["speech_volume"] * 100)),
            )
            self.ducking = discord.ui.TextInput(
                label=ui('ui.cda20f4e5f18'),
                default=str(round(settings["ducking_volume"] * 100)),
            )
            self.add_item(self.music)
            self.add_item(self.speech)
            self.add_item(self.ducking)

        @locale_context
        async def on_submit(self, interaction: discord.Interaction):
            try:
                values = tuple(
                    int(str(item.value).strip())
                    for item in (self.music, self.speech, self.ducking)
                )
            except ValueError:
                await ui_send(interaction.response.send_message, ui('ui.82387e3c9ebc'), ephemeral=True)
                return
            await set_mix_settings(interaction, *values)

    class PinnedMenuNameModal(AdminModal, title=ui('ui.54b25f6a1e79')):
        def __init__(self, category, default_name):
            super().__init__()
            self.category = category
            self.channel_name = discord.ui.TextInput(
                label=ui('ui.b89c25038d58'),
                default=default_name,
                placeholder=ui('ui.b9146fe6d237'),
                max_length=100,
            )
            self.add_item(self.channel_name)

        @locale_context
        async def on_submit(self, interaction: discord.Interaction):
            if configure_pinned_menu is None:
                await ui_send(interaction.response.send_message, ui('ui.afff092ef8ec'), ephemeral=True)
                return
            await configure_pinned_menu(
                interaction,
                self.category.id,
                str(self.channel_name.value),
            )

    class PinnedMenuCategorySelect(discord.ui.ChannelSelect):
        def __init__(self):
            super().__init__(
                placeholder=ui('ui.198b9e559534'),
                channel_types=[discord.ChannelType.category],
                min_values=1,
                max_values=1,
            )

        @locale_context
        async def callback(self, interaction: discord.Interaction):
            existing = database.get_guild_pinned_menu(interaction.guild.id)
            default_name = (
                existing["channel_name"] if existing else ui('ui.93c1ef4f02a1')
            )
            await ui_send(interaction.response.send_modal, PinnedMenuNameModal(self.values[0], default_name))

    class PinnedMenuSettingsView(AdminView):
        def __init__(self, configured):
            super().__init__(timeout=600)
            self.add_item(PinnedMenuCategorySelect())
            self.clear.disabled = not configured

        @locale_context
        async def interaction_check(self, interaction):
            return await is_admin(interaction)

        @discord.ui.button(label=ui('ui.ae6232b69bea'), style=discord.ButtonStyle.secondary)
        @locale_context
        async def clear(self, interaction: discord.Interaction, _button):
            database.clear_guild_pinned_menu(interaction.guild.id)
            await ui_send(interaction.response.send_message, ui('ui.ab3e5036fb0c'), ephemeral=True)

    class TriggerUploadModal(AdminModal, title=ui('ui.f64e083aedc0')):
        keyword = discord.ui.TextInput(
            label=ui('ui.c4f9e60fb21a'), placeholder=ui('ui.c07d38949042'), max_length=100
        )

        @locale_context
        async def on_submit(self, interaction):
            if not await is_trigger_manager(interaction):
                return
            keyword = str(self.keyword.value).strip()
            if not keyword:
                await ui_send(interaction.response.send_message, ui('ui.442ec38b9556'), ephemeral=True)
                return
            if request_audio_upload is None:
                await ui_send(interaction.response.send_message, ui('ui.afff092ef8ec'), ephemeral=True)
                return
            await request_audio_upload(interaction, "trigger", keyword)

    class ChimeTextModal(AdminModal, title=ui('ui.63c56215176f')):
        time_text = discord.ui.TextInput(label=ui('ui.c95260f5e0c4'), placeholder=ui('ui.d28b8e8c2301'))
        message = discord.ui.TextInput(
            label=ui('ui.909c00224387'), placeholder=ui('ui.b08616bfa71c')
        )

        @locale_context
        async def on_submit(self, interaction):
            try:
                time_key = _parse_chime_time(self.time_text.value)
            except ValueError as error:
                await ui_send(interaction.response.send_message, str(error), ephemeral=True)
                return
            message = str(self.message.value).strip()
            if not message:
                await ui_send(interaction.response.send_message, ui('ui.b4860f6923ad'), ephemeral=True)
                return
            current = database.get_guild_hourly_chime(interaction.guild.id) or {
                "enabled": True,
                "schedule": [],
            }
            old = next(
                (item for item in current["schedule"] if item.get("time") == time_key),
                None,
            )
            limit = plan_access.chime_schedule_limit(interaction.user.id) if plan_access else None
            if old is None and limit is not None and len(current["schedule"]) >= limit:
                await ui_send(interaction.response.send_message, ui('ui.66beca6ba90d', v0=limit), ephemeral=True)
                return
            schedule = [
                item for item in current["schedule"] if item.get("time") != time_key
            ]
            schedule.append({"time": time_key, "message": message, "mode": "message"})
            schedule.sort(key=lambda item: item["time"])
            database.set_guild_hourly_chime_schedule(interaction.guild.id, schedule)
            if old and old.get("audio_path") and remove_managed_audio is not None:
                remove_managed_audio(old["audio_path"])
            await ui_send(interaction.response.send_message, ui('ui.2ebafb9ee0c4', v0=time_key), ephemeral=True)

    class ChimeUploadModal(AdminModal, title=ui('ui.e0f7636a6fce')):
        time_text = discord.ui.TextInput(label=ui('ui.c95260f5e0c4'), placeholder=ui('ui.d28b8e8c2301'))

        @locale_context
        async def on_submit(self, interaction):
            try:
                time_key = _parse_chime_time(self.time_text.value)
            except ValueError as error:
                await ui_send(interaction.response.send_message, str(error), ephemeral=True)
                return
            current = database.get_guild_hourly_chime(interaction.guild.id) or {"schedule": []}
            exists = any(item.get("time") == time_key for item in current.get("schedule", []))
            limit = plan_access.chime_schedule_limit(interaction.user.id) if plan_access else None
            if not exists and limit is not None and len(current.get("schedule", [])) >= limit:
                await ui_send(interaction.response.send_message, ui('ui.66beca6ba90d', v0=limit), ephemeral=True)
                return
            if request_audio_upload is None:
                await ui_send(interaction.response.send_message, ui('ui.afff092ef8ec'), ephemeral=True)
                return
            await request_audio_upload(interaction, "chime", time_key)

    class TriggerDeleteModal(AdminModal, title=ui('ui.625da5c6eb77')):
        keyword = discord.ui.TextInput(label=ui('ui.2f713854a8c4'), max_length=100)

        @locale_context
        async def on_submit(self, interaction):
            if not await is_trigger_manager(interaction):
                return
            keyword = str(self.keyword.value).strip()
            old_path = database.get_wav_trigger(interaction.guild.id, keyword)
            deleted = database.delete_wav_trigger(interaction.guild.id, keyword)
            if deleted and old_path:
                if remove_managed_audio is not None:
                    remove_managed_audio(old_path)
            await ui_send(interaction.response.send_message, ui('ui.db59712c0a48', v0=keyword)
                if deleted
                else ui('ui.8a637594a8cc'), ephemeral=True)

    class ChimeDeleteModal(AdminModal, title=ui('ui.cb6ebc4dfb23')):
        time_text = discord.ui.TextInput(label=ui('ui.41373c186f35'), placeholder=ui('ui.d28b8e8c2301'))

        @locale_context
        async def on_submit(self, interaction):
            try:
                time_key = _parse_chime_time(self.time_text.value)
            except ValueError as error:
                await ui_send(interaction.response.send_message, str(error), ephemeral=True)
                return
            current = database.get_guild_hourly_chime(interaction.guild.id) or {"schedule": []}
            old = next(
                (item for item in current["schedule"] if item.get("time") == time_key),
                None,
            )
            schedule = [item for item in current["schedule"] if item.get("time") != time_key]
            database.set_guild_hourly_chime_schedule(interaction.guild.id, schedule)
            if old and old.get("audio_path") and remove_managed_audio is not None:
                remove_managed_audio(old["audio_path"])
            await ui_send(interaction.response.send_message, ui('ui.19cef199617c', v0=time_key)
                if old
                else ui('ui.f991068aced7', v0=time_key), ephemeral=True)

    class AudioSettingsSelect(discord.ui.Select):
        def __init__(self):
            super().__init__(
                placeholder=ui('ui.786d9306440c'),
                options=[
                    discord.SelectOption(label=ui('ui.7f199c2e21b8'), value="trigger_add", emoji=ui_emoji("➕")),
                    discord.SelectOption(label=ui('ui.24ece2a09ea3'), value="trigger_list", emoji=ui_emoji("📋")),
                    discord.SelectOption(label=ui('ui.5ed3f4345101'), value="trigger_delete", emoji=ui_emoji("🗑️")),
                    discord.SelectOption(label=ui('ui.63c56215176f'), value="chime_text", emoji=ui_emoji("🕐")),
                    discord.SelectOption(label=ui('ui.e0f7636a6fce'), value="chime_audio", emoji=ui_emoji("🎵")),
                    discord.SelectOption(label=ui('ui.ecfdcc49d0ee'), value="join_sound", emoji=ui_emoji("👋")),
                    discord.SelectOption(label=ui('ui.9cf0d3d0607d'), value="join_sound_clear", emoji=ui_emoji("🗑️")),
                    discord.SelectOption(label=ui('ui.7616ad04c899'), value="chime_list", emoji=ui_emoji("📋")),
                    discord.SelectOption(label=ui('ui.cb6ebc4dfb23'), value="chime_delete", emoji=ui_emoji("🗑️")),
                    discord.SelectOption(label=ui('ui.120268dc055d'), value="chime_toggle", emoji=ui_emoji("⏯️")),
                ],
            )

        @locale_context
        async def callback(self, interaction):
            action = self.values[0]
            if action in {"trigger_add", "trigger_delete"} and not await is_trigger_manager(interaction):
                return
            if action == "trigger_add" and plan_access is not None:
                limit = plan_access.trigger_limit(interaction.user.id)
                count = len(database.list_wav_triggers(interaction.guild.id, limit=1000))
                if limit is not None and count >= limit:
                    await ui_send(interaction.response.send_message, ui('ui.4a4c9749de7b', v0=limit), ephemeral=True)
                    return
            if action == "join_sound" and plan_access is not None and not plan_access.has_feature(
                interaction.user.id, "join_sound"
            ):
                await ui_send(interaction.response.send_message, ui('ui.d5774bada581'), ephemeral=True)
                return
            if action == "trigger_add":
                await ui_send(interaction.response.send_modal, TriggerUploadModal())
            elif action == "trigger_delete":
                await ui_send(interaction.response.send_modal, TriggerDeleteModal())
            elif action == "chime_text":
                await ui_send(interaction.response.send_modal, ChimeTextModal())
            elif action == "chime_audio":
                await ui_send(interaction.response.send_modal, ChimeUploadModal())
            elif action == "join_sound":
                if request_audio_upload is None:
                    await ui_send(interaction.response.send_message, ui('ui.afff092ef8ec'), ephemeral=True)
                    return
                await request_audio_upload(interaction, "join_sound", "")
            elif action == "join_sound_clear":
                old_path = database.get_guild_join_sound(interaction.guild.id)
                database.set_guild_join_sound(interaction.guild.id, None)
                if old_path and remove_managed_audio is not None:
                    remove_managed_audio(old_path)
                await ui_send(interaction.response.send_message, ui('ui.f9793f7caebd'), ephemeral=True)
            elif action == "chime_delete":
                await ui_send(interaction.response.send_modal, ChimeDeleteModal())
            elif action == "trigger_list":
                page = TriggerListView(interaction.guild.id)
                await ui_send(interaction.response.send_message, page.content(), view=page, ephemeral=True)
            else:
                current = database.get_guild_hourly_chime(interaction.guild.id) or {
                    "enabled": True,
                    "schedule": [],
                }
                if action == "chime_toggle":
                    enabled = not bool(current.get("enabled"))
                    database.set_guild_hourly_chime(interaction.guild.id, enabled)
                    await ui_send(interaction.response.send_message, ui('ui.b96603454de4', v0=ui('ui.8dd88b62ef9a') if enabled else ui('ui.7a2074030369')), ephemeral=True)
                    return
                lines = [
                    ui('ui.39444afc462b', v0=item.get('time'))
                    + ("MP3" if item.get("mode") == "audio" else str(item.get("message") or ui('ui.a63c56cd6143')))
                    for item in current.get("schedule") or []
                ]
                await ui_send(interaction.response.send_message, ui('ui.f8a6ac8de083', v0=ui('ui.8dd88b62ef9a') if current.get('enabled') else ui('ui.7a2074030369'))
                    + (ui_join("\n", lines) if lines else ui('ui.f2a6dc905b8a')), ephemeral=True)

    def trigger_role_content(guild):
        role_id = database.get_guild_trigger_role(guild.id)
        role = guild.get_role(role_id) if role_id else None
        label = role.mention if role else ui('ux.trigger_role_none') if role_id is None else ui('ux.trigger_role_missing', v0=role_id)
        return ui('ux.trigger_role_current', v0=label)

    class TriggerRoleSelect(discord.ui.RoleSelect):
        def __init__(self):
            super().__init__(placeholder=ui('ux.trigger_role_choose'), row=1)

        @locale_context
        async def callback(self, interaction):
            role = self.values[0]
            if role.is_default():
                await ui_send(interaction.response.send_message, ui('ux.trigger_role_default_denied'), ephemeral=True)
                return
            database.set_guild_trigger_role(interaction.guild.id, role.id)
            await ui_send(interaction.response.edit_message,
                          content=trigger_role_content(interaction.guild),
                          view=AudioSettingsView(interaction.guild.id))

    class AudioSettingsView(AdminView):
        def __init__(self, guild_id):
            super().__init__(timeout=600)
            self.add_item(AudioSettingsSelect())
            self.add_item(TriggerRoleSelect())
            self.clear_trigger_role.disabled = database.get_guild_trigger_role(guild_id) is None

        @discord.ui.button(label=ui('ux.trigger_role_clear'), style=discord.ButtonStyle.secondary, row=2)
        @locale_context
        async def clear_trigger_role(self, interaction, _button):
            database.set_guild_trigger_role(interaction.guild.id, None)
            await ui_send(interaction.response.edit_message,
                          content=trigger_role_content(interaction.guild),
                          view=AudioSettingsView(interaction.guild.id))

    class TriggerListView(AdminView):
        def __init__(self, guild_id, page=0):
            super().__init__(timeout=600)
            self.guild_id, self.page = guild_id, page
            self.previous.disabled = page == 0
            self.next.disabled = len(database.list_wav_triggers(guild_id, limit=21, offset=page * 20)) <= 20

        def content(self):
            rows = database.list_wav_triggers(self.guild_id, limit=20, offset=self.page * 20)
            lines = [f"{self.page * 20 + index}. {word[:80]}" for index, (word, _path) in enumerate(rows, 1)]
            return ui('ux.trigger_list_page', v0=self.page + 1,
                      v1="\n".join(lines) or ui('ui.f2a6dc905b8a'))

        @discord.ui.button(label=ui('ux.trigger_previous'), style=discord.ButtonStyle.secondary)
        @locale_context
        async def previous(self, interaction, _button):
            view = TriggerListView(self.guild_id, max(0, self.page - 1))
            await ui_send(interaction.response.edit_message, content=view.content(), view=view)

        @discord.ui.button(label=ui('ux.trigger_next'), style=discord.ButtonStyle.secondary)
        @locale_context
        async def next(self, interaction, _button):
            view = TriggerListView(self.guild_id, self.page + 1)
            await ui_send(interaction.response.edit_message, content=view.content(), view=view)

    def ccfolia_speaker_options(current=None, *, include_default=False, page=0):
        return speaker_pages.options(speaker_choices, page, current, include_default=include_default)

    class CCFoliaDefaultSpeakerSelect(discord.ui.Select):
        def __init__(self, current, page=0):
            super().__init__(
                placeholder=ui('ui.1cc2e4758d6b'),
                options=ccfolia_speaker_options(current, page=page),
                row=1,
            )

        @locale_context
        async def callback(self, interaction):
            selected = int(self.values[0])
            database.update_ccfolia_settings(
                interaction.guild.id, default_speaker_id=selected
            )
            await ui_send(interaction.response.edit_message,
                          content=ui('ux.ccfolia_speaker_current', v0=next(
                              (str(choice.name) for choice in speaker_choices if int(choice.value) == selected), str(selected))),
                          view=CCFoliaSettingsView(interaction.guild.id))

    class CCFoliaLogChannelSelect(discord.ui.ChannelSelect):
        def __init__(self):
            super().__init__(
                placeholder=ui('ui.472da3096e18'),
                channel_types=[discord.ChannelType.text],
                min_values=1, max_values=1, row=2,
            )

        @locale_context
        async def callback(self, interaction):
            channel = interaction.guild.get_channel(self.values[0].id)
            me = interaction.guild.me
            permissions = channel.permissions_for(me) if channel and me else None
            if permissions is None or not permissions.send_messages or not permissions.manage_webhooks:
                await ui_send(interaction.response.send_message, ui('ui.e787215fda13'), ephemeral=True)
                return
            database.update_ccfolia_settings(
                interaction.guild.id, log_channel_id=channel.id
            )
            await ui_send(interaction.response.send_message, ui('ui.2a01114ff0b2', v0=channel.mention), ephemeral=True)

    class CCFoliaCharacterSpeakerSelect(discord.ui.Select):
        def __init__(self, character, current, page=0):
            self.character = character
            super().__init__(
                placeholder=ui('ui.fbda47a72ccd', v0=character[:80]),
                options=ccfolia_speaker_options(current, include_default=True, page=page),
            )

        @locale_context
        async def callback(self, interaction):
            value = None if self.values[0] == "default" else int(self.values[0])
            database.ccfolia_character_speaker(
                interaction.guild.id, self.character,
                speaker_id=value, update=True,
            )
            await ui_send(interaction.response.edit_message,
                          content=ui('ui.2541ae8bb99b', v0=self.character),
                          view=CCFoliaCharacterSpeakerView(self.character, value))

    class CCFoliaSpeakerPageButton(discord.ui.Button):
        def __init__(self, step, *, row):
            super().__init__(label=ui('ux.speaker_previous') if step < 0 else ui('ux.speaker_next'),
                             style=discord.ButtonStyle.secondary, row=row)
            self.step = step

        @locale_context
        async def callback(self, interaction):
            self.view.page += self.step
            self.view.sync_speaker_page()
            await ui_send(interaction.response.edit_message, view=self.view)

    class CCFoliaCharacterSpeakerView(AdminView):
        def __init__(self, character, current):
            super().__init__(timeout=600)
            self.character, self.current = character, current
            self.page = speaker_pages.page_for(speaker_choices, current, include_default=True)
            self.speaker_select = CCFoliaCharacterSpeakerSelect(character, current, self.page)
            self.add_item(self.speaker_select)
            if len(speaker_choices) > 24:
                self.add_item(CCFoliaSpeakerPageButton(-1, row=1))
                self.add_item(CCFoliaSpeakerPageButton(1, row=1))
                self.sync_speaker_page()

        def sync_speaker_page(self):
            self.speaker_select.options = ccfolia_speaker_options(self.current, include_default=True, page=self.page)
            for item in self.children:
                if isinstance(item, CCFoliaSpeakerPageButton):
                    item.disabled = self.page + item.step < 0 or self.page + item.step >= speaker_pages.page_count(speaker_choices, include_default=True)

    class CCFoliaCharacterModal(AdminModal, title=ui('ui.cf4080ae172b')):
        name = discord.ui.TextInput(
            label=ui('ui.db6e47b65b92'), min_length=1, max_length=100,
            placeholder="KP",
        )

        @locale_context
        async def on_submit(self, interaction):
            character = str(self.name.value).strip()
            current = database.ccfolia_character_speaker(
                interaction.guild.id, character
            )
            await ui_send(interaction.response.send_message, ui('ui.4397c0c00624', v0=character), view=CCFoliaCharacterSpeakerView(character, current), ephemeral=True)

    class CCFoliaSettingsView(CCFoliaKeyView):
        def __init__(self, guild_id):
            super().__init__(database, timeout=900)
            self.guild_id = guild_id
            current = database.get_ccfolia_settings(guild_id)
            self.add_item(discord.ui.Button(
                label=ui('ui.d985fda507c7') if current["enabled"] else ui('ui.fb00be2b766f'),
                style=discord.ButtonStyle.success,
                disabled=current["enabled"], row=0,
                custom_id="ccfolia_enable",
            ))
            self.add_item(discord.ui.Button(
                label=ui('ui.93464035f0d1') if not current["enabled"] else ui('ui.72e9afadbda9'),
                style=discord.ButtonStyle.secondary,
                disabled=not current["enabled"], row=0,
                custom_id="ccfolia_disable",
            ))
            self.children[-2].callback = self.enable
            self.children[-1].callback = self.disable
            self.add_item(CCFoliaDefaultSpeakerSelect(current["default_speaker_id"]))
            self.add_item(CCFoliaLogChannelSelect())
            self.page = speaker_pages.page_for(speaker_choices, current["default_speaker_id"])
            self.speaker_select = next(item for item in self.children if isinstance(item, CCFoliaDefaultSpeakerSelect))
            if len(speaker_choices) > speaker_pages.PAGE_SIZE:
                self.add_item(CCFoliaSpeakerPageButton(-1, row=0))
                self.add_item(CCFoliaSpeakerPageButton(1, row=0))
                self.sync_speaker_page()

        def sync_speaker_page(self):
            current = database.get_ccfolia_settings(self.guild_id)["default_speaker_id"]
            self.speaker_select.options = ccfolia_speaker_options(current, page=self.page)
            for item in self.children:
                if isinstance(item, CCFoliaSpeakerPageButton):
                    item.disabled = self.page + item.step < 0 or self.page + item.step >= speaker_pages.page_count(speaker_choices)

        @locale_context
        async def enable(self, interaction):
            database.update_ccfolia_settings(interaction.guild.id, enabled=True)
            await ui_send(interaction.response.edit_message, content=ui('ui.2c0f447ddd93'), view=CCFoliaSettingsView(interaction.guild.id))

        @locale_context
        async def disable(self, interaction):
            database.update_ccfolia_settings(interaction.guild.id, enabled=False)
            await ui_send(interaction.response.edit_message, content=ui('ui.5b115bde0587'), view=CCFoliaSettingsView(interaction.guild.id))

        @discord.ui.button(label=ui('ui.a9fd0d54ebf2'), emoji=ui_emoji("🎭"), style=discord.ButtonStyle.secondary, row=4)
        @locale_context
        async def character_speaker(self, interaction, _button):
            await ui_send(interaction.response.send_modal, CCFoliaCharacterModal())

        @discord.ui.button(label=ui('ui.8981eb38bafc'), style=discord.ButtonStyle.secondary, row=4)
        @locale_context
        async def clear_log(self, interaction, _button):
            database.update_ccfolia_settings(interaction.guild.id, log_channel_id=None)
            await ui_send(interaction.response.send_message, ui('ui.3a05285ec30a'), ephemeral=True)

        @discord.ui.button(label=ui('ui.f057be885c82'), emoji=ui_emoji("✨"), style=discord.ButtonStyle.secondary, row=4)
        @locale_context
        async def critical_effect(self, interaction, _button):
            if request_audio_upload is None:
                await ui_send(interaction.response.send_message, ui('ui.7c87c2188109'), ephemeral=True)
                return
            await request_audio_upload(interaction, "ccfolia_critical", "critical")

        @discord.ui.button(label=ui('ui.22a1e11c9750'), emoji=ui_emoji("💥"), style=discord.ButtonStyle.secondary, row=4)
        @locale_context
        async def fumble_effect(self, interaction, _button):
            if request_audio_upload is None:
                await ui_send(interaction.response.send_message, ui('ui.7c87c2188109'), ephemeral=True)
                return
            await request_audio_upload(interaction, "ccfolia_fumble", "fumble")

    async def _open_setting_action(interaction, action):
        if tsukemono_mode() and action in TSUKEMONO_HIDDEN_SETTING_VALUES:
            await ui_send(
                interaction.response.send_message,
                "この設定はおひたしEditionでは使えません。",
                ephemeral=True,
            )
            return
        if action == "radio":
            if radio_manager is None:
                await interaction.response.send_message("ラジオ設定は現在利用できません。", ephemeral=True)
                return
            from src.radio_views import RadioSettingsPanel
            await interaction.response.send_message(
                "ラジオ局と音質、フォーラムの設定を変更できます。",
                view=RadioSettingsPanel(radio_manager), ephemeral=True,
            )
            return
        """検証済みのサーバー設定操作を、対応する View または Modal へ接続する。"""
        if action == "language":
            from src.language_views import open_server_language
            await open_server_language(interaction)
        elif action == "tts_engine":
            current = database.get_guild_tts_engine(interaction.guild.id)
            await ui_send(interaction.response.send_message, ui('ui.84b782630179'), view=TTSEngineSettingsView(current), ephemeral=True)
        elif action == "voice":
            current = database.get_guild_voice_settings(interaction.guild.id)
            selected = next((str(choice.name) for choice in speaker_choices
                             if int(choice.value) == int(current['speaker'])), str(current['speaker']))
            await ui_send(interaction.response.send_message,
                          ui('ux.voice_current', v0=selected, v1=current['speed'], v2=current['pitch']),
                          view=VoiceSettingsView(current), ephemeral=True)
        elif action == "dictionary":
            await ui_send(interaction.response.send_modal, DictionarySettingsModal())
        elif action == "global_dictionary":
            await ui_send(interaction.response.send_modal, GlobalDictionaryRequestModal())
        elif action == "audio":
            await ui_send(interaction.response.send_message,
                          trigger_role_content(interaction.guild),
                          view=AudioSettingsView(interaction.guild.id), ephemeral=True)
        elif action == "speech_volume":
            await ui_send(interaction.response.send_modal, SpeechVolumeModal(interaction.guild.id))
        elif action == "mix":
            await ui_send(interaction.response.send_modal, MixSettingsModal(database.get_guild_mix_settings(interaction.guild.id)))
        elif action == "music_title":
            if plan_access is not None and not plan_access.has_feature(
                interaction.user.id, "music_title_announce"
            ):
                await ui_send(interaction.response.send_message, ui('ui.d0952d80c0a5'), ephemeral=True)
                return
            enabled = database.get_music_title_announce_enabled(interaction.guild.id)
            await ui_send(interaction.response.send_message, ui('ui.0a950f4f7d00', v0=ui('ui.8dd88b62ef9a') if enabled else ui('ui.7a2074030369')), view=ToggleSettingView("music_title", enabled), ephemeral=True)
        elif action == "autojoin":
            enabled = bool(database.get_guild_autojoin(interaction.guild.id))
            mode = database.get_guild_autojoin_mode(interaction.guild.id)
            excluded = []
            for item in database.list_autojoin_channel_settings(interaction.guild.id):
                if item["autojoin_enabled"] == 0:
                    channel = interaction.guild.get_channel(item["voice_channel_id"])
                    excluded.append(channel.mention if channel is not None else f"削除済みチャンネル (`{item['voice_channel_id']}`)")
            default_target = database.get_guild_autojoin_notification_channel(interaction.guild.id)
            notice_enabled = database.get_guild_autojoin_notification_enabled(interaction.guild.id)
            content = (
                f"{ui('ui.620217782093')}\n"
                f"共通通知: {'有効' if notice_enabled else '無効'} / "
                f"通知先: {f'<#{default_target}>' if default_target else '自動選択（従来設定）'}\n"
                f"除外中: {', '.join(excluded) if excluded else 'なし'}\n"
                "VCを選ぶと、継承状態を確認して個別設定を変更できます。"
            )
            await ui_send(interaction.response.send_message, content, view=AutojoinSettingsView(enabled, mode), ephemeral=True)
        elif action == "read_channel":
            await ui_send(interaction.response.send_message,
                          ui('ux.read_channel_current', v0=read_channel_label(interaction)),
                          view=ReadChannelSettingsView(), ephemeral=True)
        elif action == "eew":
            await ui_send(interaction.response.send_message, ui('ui.e6d5bb723d86'), view=EEWSettingsView(database.get_guild_eew_settings(interaction.guild.id)), ephemeral=True)
        elif action == "notifications":
            await ui_send(interaction.response.send_message, notification_content(interaction.guild), view=NotificationSettingsView(interaction.guild.id), ephemeral=True)
        elif action == "join_notice":
            enabled = database.get_guild_join_notice_enabled(interaction.guild.id)
            await ui_send(interaction.response.send_message, ui('ui.baf869bfe0f1', v0=ui('ui.8dd88b62ef9a') if enabled else ui('ui.7a2074030369')), view=ToggleSettingView("join_notice", enabled), ephemeral=True)
        elif action == "overlap":
            current = database.get_guild_voice_settings(interaction.guild.id)
            enabled = bool(current.get("overlap"))
            await ui_send(interaction.response.send_message, ui('ui.deeca9a54ecb', v0=ui('ui.8dd88b62ef9a') if enabled else ui('ui.7a2074030369')), view=ToggleSettingView("overlap", enabled), ephemeral=True)
        elif action == "message_sources":
            await ui_send(interaction.response.send_message, ui('ui.1ed42cc2b4fe'), view=MessageSourceSettingsView(
                    database.get_guild_read_bot_messages(interaction.guild.id),
                    database.get_guild_read_webhook_messages(interaction.guild.id),
                ), ephemeral=True)
        elif action == "emoji_names":
            enabled = database.get_guild_read_custom_emoji_names(interaction.guild.id)
            await ui_send(interaction.response.send_message, ui('ui.b4453bf670f6'), view=ToggleSettingView("emoji_names", enabled), ephemeral=True)
        elif action == "bert_pronunciation":
            if plan_access is not None and not plan_access.has_feature(
                interaction.user.id, "bert_pronunciation"
            ):
                await ui_send(interaction.response.send_message, ui('ui.c3842046ab34'), ephemeral=True)
                return
            enabled = database.get_guild_bert_pronunciation_enabled(
                interaction.guild.id
            )
            await ui_send(interaction.response.send_message, ui('ui.0d2a929dbbac'), view=ToggleSettingView("bert_pronunciation", enabled), ephemeral=True)
        elif action == "user_mute":
            await ui_send(interaction.response.send_message,
                          muted_users_label(interaction.guild.id), view=UserMuteSettingsView(),
                          ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        elif action == "pinned_menu":
            if configure_pinned_menu is None:
                await ui_send(interaction.response.send_message, ui('ui.0524cf37aef1'), ephemeral=True)
                return
            existing = database.get_guild_pinned_menu(interaction.guild.id)
            await ui_send(interaction.response.send_message, ui('ui.267ed96ea313'), view=PinnedMenuSettingsView(existing is not None), ephemeral=True)
        elif action == "ccfolia":
            current = database.get_ccfolia_settings(interaction.guild.id)
            channel = (
                interaction.guild.get_channel(current["log_channel_id"])
                if current["log_channel_id"] else None
            )
            await ui_send(interaction.response.send_message, ui('ui.05c426907cb9', v0='ON' if current['enabled'] else 'OFF', v1=ui('ui.ddb1d0f05f97') if current['has_key'] else ui('ui.608d2bb1e080'), v2=channel.mention if channel else 'OFF'), view=CCFoliaSettingsView(interaction.guild.id), ephemeral=True)
        else:
            current = database.get_guild_voice_message_enabled(interaction.guild.id)
            enabled = bool(current)
            await ui_send(interaction.response.send_message, ui('ui.ce0fa3a59658', v0=ui('ui.8dd88b62ef9a') if enabled else ui('ui.7a2074030369')), view=ToggleSettingView("voice_message", enabled), ephemeral=True)

    class SettingSelect(discord.ui.Select):
        def __init__(self):
            super().__init__(
                placeholder=ui('ui.5bac47b04b0e'),
                min_values=1,
                max_values=1,
                row=0,
                options=[
                    discord.SelectOption(**{**option, "emoji": button_emoji(ui('ui.3c9bcd8196fe', v0=option['value']))})
                    for option in visible_setting_options()
                ],
            )

        @locale_context
        async def callback(self, interaction: discord.Interaction):
            await self.run_action(interaction, self.values[0])

        @locale_context
        async def run_action(self, interaction, action):
            if not await is_admin(interaction):
                return
            if action not in {option["value"] for option in visible_setting_options()}:
                await ui_send(interaction.response.send_message, ui('ui.5ab40704e6c8'), ephemeral=True)
                return
            await _open_setting_action(interaction, action)

    class SettingView(AdminView):
        @locale_context
        async def run_action(self, interaction, action):
            await self.setting_select.run_action(interaction, action)

        def __init__(self):
            super().__init__(timeout=1800)
            self.setting_select = SettingSelect()
            self.message = None
            self.add_item(self.setting_select)
            if nav_items_factory is not None:
                # おひたしEdition 統合設定画面への戻り導線。
                for item in nav_items_factory():
                    self.add_item(item)
            if not tsukemono_mode():
                self.add_item(
                    discord.ui.Button(
                        label=ui('ui.2e759e930034'),
                        emoji=ui_emoji("🌐"),
                        url="https://yomiagechan.party/dashboard/",
                    )
                )

        async def on_timeout(self):
            self.setting_select.disabled = True
            self.setting_select.placeholder = ui('ui.f7f14b0fa79f')
            if self.message is not None:
                try:
                    await ui_send(self.message.edit, view=self)
                except discord.HTTPException:
                    pass

    return SettingView()
