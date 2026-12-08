"""Discord view for choosing the mode of an automatic voice connection."""
from src.i18n import ui_icon
from src.i18n import ui, ui_send, locale_context
from src.custom_emojis import render as ui_emoji

import discord


def create_autojoin_mode_view(
    *,
    pending_autojoin_choices,
    music_mode_guilds,
    mixed_mode_guilds,
    music_players,
    get_music_player,
    user_data_db,
    voice_connection,
    radio_manager,
    radio_views,
):
    class AutojoinModeView(discord.ui.View):
        def __init__(self, member, voice_channel, request_token):
            super().__init__(timeout=120)
            self.member_id = member.id
            self.guild_id = member.guild.id
            self.voice_channel_id = voice_channel.id
            self.request_token = request_token
            self.message = None

        def is_current_request(self):
            pending = pending_autojoin_choices.get(self.guild_id)
            return pending is not None and pending[0] is self.request_token

        def finish_request(self):
            if self.is_current_request():
                pending_autojoin_choices.pop(self.guild_id, None)

        @locale_context
        async def choose(self, interaction, mode, query=None):
            if not self.is_current_request():
                await ui_send(interaction.response.send_message, ui('ui.ac55b8a6b6f0'), ephemeral=True)
                return
            if interaction.guild is None or interaction.guild.id != self.guild_id:
                await ui_send(interaction.response.send_message, ui('ui.1a043f7d257d'), ephemeral=True)
                return
            if interaction.user.id != self.member_id and not interaction.user.guild_permissions.administrator:
                await ui_send(interaction.response.send_message, ui('ui.daf83dd364fd'), ephemeral=True)
                return
            member = interaction.guild.get_member(self.member_id)
            target = interaction.guild.get_channel(self.voice_channel_id)
            if member is None or member.voice is None or member.voice.channel != target:
                await ui_send(interaction.response.send_message, ui('ui.5da671ff3ed7'), ephemeral=True)
                return
            if interaction.guild.voice_client is not None:
                await ui_send(interaction.response.send_message, ui('ui.deca799eb538'), ephemeral=True)
                return
            if mode in {"music", "mix"} and query is None:
                owner = self

                class StartMusicModal(discord.ui.Modal):
                    def __init__(self):
                        super().__init__(title=ui('ui.0834b722bfb9') if mode == "mix" else ui('ui.7310674d7d84'))
                        self.query = discord.ui.TextInput(
                            label=ui('ui.33cf4acac58d'),
                            placeholder=ui('ui.eadbe19f2a0a'),
                            required=False, max_length=1000,
                        )
                        self.add_item(self.query)

                    async def on_submit(self, submitted):
                        await owner.choose(submitted, mode, str(self.query.value).strip())

                await ui_send(interaction.response.send_modal, StartMusicModal())
                return
            await ui_send(interaction.response.defer)
            voice = None
            try:
                voice_connection.invalidate_voice_requests(
                    self.guild_id,
                    reason=ui('ui.76859ec54fcb', v0=interaction.user.id, v1=mode),
                )

                def choice_still_valid():
                    current = interaction.guild.get_member(self.member_id)
                    return (
                        current is not None
                        and current.voice is not None
                        and current.voice.channel == target
                    )

                voice = await voice_connection.connect_voice_channel(
                    target,
                    validator=choice_still_valid,
                    reason=ui('ui.76859ec54fcb', v0=interaction.user.id, v1=mode),
                    requester=interaction.user,
                )
                if mode == "music":
                    music_mode_guilds.add(self.guild_id)
                    mixed_mode_guilds.discard(self.guild_id)
                    get_music_player(self.guild_id).bind(
                        voice,
                        mixing_enabled=False,
                        mix_settings=user_data_db.get_guild_mix_settings(self.guild_id),
                    )
                elif mode == "mix":
                    music_mode_guilds.add(self.guild_id)
                    mixed_mode_guilds.add(self.guild_id)
                    user_data_db.set_guild_read_channel(
                        self.guild_id, interaction.channel_id
                    )
                    get_music_player(self.guild_id).bind(
                        voice,
                        mixing_enabled=True,
                        mix_settings=user_data_db.get_guild_mix_settings(self.guild_id),
                    )
                else:
                    music_mode_guilds.discard(self.guild_id)
                    mixed_mode_guilds.discard(self.guild_id)
                self.finish_request()
                for child in self.children:
                    child.disabled = True
                label = {
                    "music": ui('ui.d4d661c81fb3'),
                    "mix": ui('ui.24be180fed42'),
                }.get(mode, ui('ui.9f2f10cd7a25'))
                await ui_send(interaction.edit_original_response, content=ui('ui.4dfe1ba953af', v0=ui_emoji('✅'), v1=label, v2=target.name), embed=None, view=self)
            except (discord.ClientException, discord.Forbidden, discord.HTTPException, RuntimeError, TimeoutError) as error:
                if isinstance(error, voice_connection.VoicePermissionError):
                    await voice_connection.notify_voice_permission_error(interaction.user, error)
                music_mode_guilds.discard(self.guild_id)
                mixed_mode_guilds.discard(self.guild_id)
                player = music_players.pop(self.guild_id, None)
                if player:
                    player.close()
                if voice is not None and voice.is_connected():
                    await voice_connection.disconnect_voice_channel(
                        interaction.guild,
                        reason=ui('ui.369884b40db0', v0=interaction.user.id),
                    )
                self.finish_request()
                await ui_send(interaction.edit_original_response, content=ui('ui.ddcc75b8cea5', v0=error), embed=None, view=None)
                return
            if query:
                await ui_send(interaction.followup.send, ui_icon('ui.74fb69e86b2a', ui_emoji('🎵 曲を取得しています…')), ephemeral=True)
                try:
                    tracks = await get_music_player(self.guild_id).add_query(query)
                    await ui_send(interaction.followup.send, ui('ui.d60dd69ef786', v0=ui_emoji('🎵'), v1=len(tracks)), ephemeral=True)
                except Exception:
                    await ui_send(interaction.followup.send, ui('ui.7ac584403e76'), ephemeral=True)

        @discord.ui.button(label=ui('ui.9f2f10cd7a25'), emoji=ui_emoji("🔊"), style=discord.ButtonStyle.success)
        @locale_context
        async def voice_mode(self, interaction, _button):
            await self.choose(interaction, "voice")

        @discord.ui.button(label=ui('ui.d4d661c81fb3'), emoji=ui_emoji("🎵"), style=discord.ButtonStyle.primary)
        @locale_context
        async def music_mode(self, interaction, _button):
            await self.choose(interaction, "music")

        @discord.ui.button(label=ui('ui.5503b9fcd923'), emoji=ui_emoji("🎚️"), style=discord.ButtonStyle.secondary)
        @locale_context
        async def mix_mode(self, interaction, _button):
            await self.choose(interaction, "mix")

        @discord.ui.button(label=ui('ui.b200d85ec951'), emoji=ui_emoji("📡"), style=discord.ButtonStyle.danger)
        @locale_context
        async def radio_broadcast_mode(self, interaction, _button):
            if not self.is_current_request():
                await ui_send(interaction.response.send_message, ui('ui.ac55b8a6b6f0'), ephemeral=True)
                return
            if interaction.user.id != self.member_id and not interaction.user.guild_permissions.administrator:
                await ui_send(interaction.response.send_message, ui('ui.daf83dd364fd'), ephemeral=True)
                return
            member = interaction.guild.get_member(self.member_id)
            target = interaction.guild.get_channel(self.voice_channel_id)
            if member is None or member.voice is None or member.voice.channel != target:
                await ui_send(interaction.response.send_message, ui('ui.5da671ff3ed7'), ephemeral=True)
                return
            if not interaction.user.guild_permissions.administrator:
                await ui_send(interaction.response.send_message, ui('ui.e1cc4ed6cc5d'), ephemeral=True)
                return
            self.finish_request()
            await ui_send(interaction.response.edit_message, content=None, embed=radio_views.broadcast_consent_embed(), view=radio_views.BroadcastConsentView(
                    radio_manager, interaction.user.id
                ))

        @discord.ui.button(label=ui('ui.bf633faae947'), emoji=ui_emoji("📻"), style=discord.ButtonStyle.primary)
        @locale_context
        async def radio_listener_mode(self, interaction, _button):
            if not self.is_current_request():
                await ui_send(interaction.response.send_message, ui('ui.ac55b8a6b6f0'), ephemeral=True)
                return
            if interaction.user.id != self.member_id and not interaction.user.guild_permissions.administrator:
                await ui_send(interaction.response.send_message, ui('ui.daf83dd364fd'), ephemeral=True)
                return
            member = interaction.guild.get_member(self.member_id)
            target = interaction.guild.get_channel(self.voice_channel_id)
            if member is None or member.voice is None or member.voice.channel != target:
                await ui_send(interaction.response.send_message, ui('ui.5da671ff3ed7'), ephemeral=True)
                return
            stations = radio_manager.active_stations()[:25]
            if not stations:
                await ui_send(interaction.response.send_message, ui('ui.17bb56643eb9'), ephemeral=True)
                return
            self.finish_request()
            await ui_send(interaction.response.edit_message, content=None, embed=radio_views.station_embed(radio_manager), view=radio_views.RadioStationSelectView(
                    radio_manager, interaction.user.id
                ))

        async def on_timeout(self):
            was_current = self.is_current_request()
            self.finish_request()
            if was_current and self.message is not None:
                try:
                    await self.message.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass

    return AutojoinModeView
