import asyncio
import sqlite3

import discord

from src.custom_emojis import render as ui_emoji
from src.discord_markdown import escape_markdown
from src.i18n import ui, ui_join, ui_send, locale_context
from src.menu_customization_views import MenuCustomizationView
from src.tsukemono_mode import tsukemono_mode
from src import speaker_pages


def _speaker_name(speaker_choices, speaker_id):
    return next(
        (str(choice.name) for choice in speaker_choices if int(choice.value) == int(speaker_id)),
        ui('ui.09bdb5f35563', v0=speaker_id),
    )


def _dictionary_values(entry):
    try:
        return str(entry["word"]), str(entry["reading"])
    except (IndexError, KeyError, TypeError):
        return str(entry[0]), str(entry[1])


def _dictionary_embed(database, guild_id, user_id):
    entries = list(database.list_user_dictionary_entries(guild_id, user_id, limit=50))
    embed = discord.Embed(
        title=ui('ui.45e061500a82'),
        description=ui('ui.0e9c427cb4c2'),
        color=0x2B8A3E,
    )
    if entries:
        lines = []
        for entry in entries[:20]:
            word, reading = _dictionary_values(entry)
            word = escape_markdown(word.replace("\n", " ")[:60])
            reading = escape_markdown(reading.replace("\n", " ")[:60])
            lines.append(ui('ui.06876a83cdf9', v0=word, v1=reading))
        if len(entries) > 20:
            lines.append(ui('ui.8ed3f40a6cd2', v0=len(entries) - 20))
        embed.add_field(name=ui('ui.6077179b51b1', v0=len(entries)), value=ui_join("\n", lines), inline=False)
    else:
        embed.add_field(name=ui('ui.da1d6c15a6f2'), value=ui('ui.fd5cb4472581'), inline=False)
    return embed


def _boost_label(status):
    if not status:
        return ui('ui.c76afb07ff79')
    limit = status.get("slot_limit")
    slots = ui('ui.1d149c229da9', v0=status.get("used_slots", 0), v1=ui('ui.58c08f948f1c') if limit is None else limit)
    state = ui('ui.a363d0dd9f5d') if status.get("assigned") else ui('ui.cab64f85ac2c')
    return ui('ui.64710414319d', v0=status.get("plan_name", ui('ui.6c5da7f995bf')), v1=slots, v2=state)


def _personal_settings_embed(database, speaker_choices, guild_id, user_id, boost_status):
    """保存済みの個人設定と BOOST 状態をパネル表示へ変換する。"""
    if tsukemono_mode():
        return discord.Embed(
            title=ui('ui.2c99b40c734f'),
            description=(
                "おひたしEditionでは読み上げの個人設定はありません。"
                "表示言語とメニューのショートカットを変更できます。"
                "音楽・環境音・ラジオはメニューから操作してください。"
            ),
            color=0x2B8A3E,
        )
    current = database.get_user_voice_settings(guild_id, user_id)
    source = ui('ui.db3ed5c67df8') if current["has_override"] else ui('ui.444a691324fe')
    embed = discord.Embed(
        title=ui('ui.2c99b40c734f'),
        description=ui('ui.f14c478923e0'),
        color=0x2B8A3E,
    )
    embed.add_field(name=ui('ui.6b19225b067a'), value=source, inline=False)
    embed.add_field(name=ui('ui.a1eaa9dd4ae8'), value=_speaker_name(speaker_choices, current["speaker"]), inline=True)
    embed.add_field(name=ui('ui.f2fdffbb9ed5'), value=ui('ui.91060db39679', v0=format(current["speed"], ui('ui.3783b97d390d'))), inline=True)
    embed.add_field(name=ui('ui.baed775d5a3d'), value=str(current["pitch"]), inline=True)
    embed.add_field(name="BOOST", value=_boost_label(boost_status), inline=False)
    return embed


def create_personal_settings_panel(
    database,
    speaker_choices,
    guild_id,
    user_id,
    *,
    boost_status=None,
    boost_request=None,
    nav_items_factory=None,
):
    """所有者限定の個人設定パネルを現在の保存値から作る。"""
    embed = _personal_settings_embed(database, speaker_choices, guild_id, user_id, boost_status)

    def interaction_allowed(interaction):
        return (
            interaction.guild is not None
            and interaction.guild.id == guild_id
            and interaction.user.id == user_id
        )

    @locale_context
    async def reject(interaction):
        await ui_send(interaction.response.send_message, ui('ui.356845409dae'), ephemeral=True)

    class OwnedModal(discord.ui.Modal):
        @locale_context
        async def interaction_check(self, interaction):
            allowed = interaction_allowed(interaction)
            if not allowed:
                await reject(interaction)
            return allowed

    class OwnedView(discord.ui.View):
        @locale_context
        async def interaction_check(self, interaction):
            allowed = interaction_allowed(interaction)
            if not allowed:
                await reject(interaction)
            return allowed

    class PersonalTuningModal(OwnedModal, title=ui('ui.22b9f74b39f3')):
        def __init__(self, parent):
            super().__init__()
            self.parent = parent
            latest = database.get_user_voice_settings(guild_id, user_id)
            self.speed = discord.ui.TextInput(
                label=ui('ui.51764990bab3'),
                default=ui('ui.91060db39679', v0=format(latest["speed"], ui('ui.3783b97d390d'))),
                max_length=4,
            )
            self.pitch = discord.ui.TextInput(
                label=ui('ui.c69f82c8dc77'),
                default=str(latest["pitch"]),
                max_length=3,
            )
            self.add_item(self.speed)
            self.add_item(self.pitch)

        @locale_context
        async def on_submit(self, interaction: discord.Interaction):
            try:
                speed = float(str(self.speed.value).strip())
                pitch = int(str(self.pitch.value).strip())
            except ValueError:
                await ui_send(interaction.response.send_message, ui('ui.88c3da3a6ccc'), ephemeral=True)
                return
            if not 0.5 <= speed <= 2.0 or not -24 <= pitch <= 24:
                await ui_send(interaction.response.send_message, ui('ui.2f59fc227d87'), ephemeral=True)
                return
            database.set_user_speed(guild_id, user_id, speed)
            database.set_user_pitch(guild_id, user_id, pitch)
            await ui_send(interaction.response.send_message, ui('ui.1e27ec982f04', v0=format(speed, ui('ui.3783b97d390d')), v1=pitch), ephemeral=True)
            if self.parent.message is not None:
                try:
                    await ui_send(self.parent.message.edit, embed=_personal_settings_embed(
                        database, speaker_choices, guild_id, user_id, self.parent.boost_status))
                except discord.HTTPException:
                    pass

    class DictionaryAddModal(OwnedModal, title=ui('ui.fc34e1c5557f')):
        word = discord.ui.TextInput(label=ui('ui.270ee44ce823'), placeholder=ui('ui.8c797513e549'), max_length=100)
        reading = discord.ui.TextInput(label=ui('ui.8f79d75a6085'), placeholder=ui('ui.1d6aa424937f'), max_length=100)

        @locale_context
        async def on_submit(self, interaction: discord.Interaction):
            word = str(self.word.value).strip()
            reading = str(self.reading.value).strip()
            if not word or not reading:
                await ui_send(interaction.response.send_message, ui('ui.7e4f211f40e3'), ephemeral=True)
                return
            entries = list(database.list_user_dictionary_entries(guild_id, user_id, limit=50))
            registered_words = {_dictionary_values(entry)[0] for entry in entries}
            if word not in registered_words and len(entries) >= 50:
                await ui_send(interaction.response.send_message, ui('ui.80e5df3374aa'), ephemeral=True)
                return
            database.set_user_dictionary_entry(guild_id, user_id, word, reading)
            await ui_send(interaction.response.send_message, ui('ui.20ccc27ffe99', v0=word, v1=reading), embed=_dictionary_embed(database, guild_id, user_id), view=PersonalDictionaryView(), ephemeral=True)

    class DictionaryDeleteModal(OwnedModal, title=ui('ui.0f5428a03ede')):
        word = discord.ui.TextInput(label=ui('ui.6253917bda0f'), max_length=100)

        @locale_context
        async def on_submit(self, interaction: discord.Interaction):
            word = str(self.word.value).strip()
            deleted = bool(word) and database.delete_user_dictionary_entry(guild_id, user_id, word)
            message = ui('ui.db59712c0a48', v0=word) if deleted else ui('ui.16ee542d82cc')
            await ui_send(interaction.response.send_message, message, embed=_dictionary_embed(database, guild_id, user_id), view=PersonalDictionaryView(), ephemeral=True)

    class PersonalDictionaryView(OwnedView):
        def __init__(self):
            super().__init__(timeout=600)

        @discord.ui.button(label=ui('ui.91e0aac006ac'), emoji=ui_emoji("✏️"), style=discord.ButtonStyle.success)
        @locale_context
        async def add(self, interaction: discord.Interaction, _button):
            await ui_send(interaction.response.send_modal, DictionaryAddModal())

        @discord.ui.button(label=ui('ui.256a28e51ab7'), emoji=ui_emoji("🗑️"), style=discord.ButtonStyle.danger)
        @locale_context
        async def delete(self, interaction: discord.Interaction, _button):
            await ui_send(interaction.response.send_modal, DictionaryDeleteModal())

    class PersonalSpeakerSelect(discord.ui.Select):
        def __init__(self, page=0):
            latest = database.get_user_voice_settings(guild_id, user_id)
            options = speaker_pages.options(speaker_choices, page, latest["speaker"])
            available = bool(speaker_choices)
            if not options:
                options = [discord.SelectOption(label=ui('ui.8902ed6ac280'), value="unavailable")]
            super().__init__(placeholder=ui('ui.6c555f31ee21'), options=options, disabled=not available, row=0)

        @locale_context
        async def callback(self, interaction: discord.Interaction):
            speaker = int(self.values[0])
            database.set_user_speaker(guild_id, user_id, speaker)
            updated_embed, updated_view = create_personal_settings_panel(
                database, speaker_choices, guild_id, user_id,
                boost_status=self.view.boost_status, boost_request=boost_request,
                nav_items_factory=nav_items_factory,
            )
            updated_view.page = self.view.page
            updated_view.sync_speaker_page()
            updated_view.message = interaction.message
            await ui_send(interaction.response.edit_message, embed=updated_embed, view=updated_view)

    class SpeakerPageButton(discord.ui.Button):
        def __init__(self, step):
            super().__init__(label=ui('ux.speaker_previous') if step < 0 else ui('ux.speaker_next'),
                             style=discord.ButtonStyle.secondary, row=3)
            self.step = step

        @locale_context
        async def callback(self, interaction):
            self.view.page += self.step
            self.view.sync_speaker_page()
            await ui_send(interaction.response.edit_message, view=self.view)

    class PersonalSettingsView(OwnedView):
        def __init__(self):
            super().__init__(timeout=1800)
            self.message = None
            self.boost_status = dict(boost_status) if boost_status else None
            self.page = speaker_pages.page_for(speaker_choices, database.get_user_voice_settings(guild_id, user_id)["speaker"])
            self.speaker_select = PersonalSpeakerSelect(self.page)
            if not tsukemono_mode():
                self.add_item(self.speaker_select)
            from src.language_views import LanguageSelect

            async def refresh_language(interaction):
                updated_embed, updated_view = create_personal_settings_panel(
                    database, speaker_choices, guild_id, user_id,
                    boost_status=self.boost_status, boost_request=boost_request,
                    nav_items_factory=nav_items_factory)
                await ui_send(interaction.edit_original_response, content=None, embed=updated_embed, view=updated_view)
                updated_view.message = await interaction.original_response()

            language_select = LanguageSelect(personal=True, owner_id=user_id, on_change=refresh_language)
            language_select.row = 4
            self.add_item(language_select)
            if nav_items_factory is not None:
                # おひたしEdition 統合設定画面への戻り導線。
                for item in nav_items_factory():
                    self.add_item(item)
            self._update_boost_button()
            if tsukemono_mode():
                # 話者・速度/ピッチ・辞書・BOOST・音声リセットは出さない。
                for item in (self.tuning, self.dictionary, self.boost, self.reset):
                    self.remove_item(item)
            if not tsukemono_mode() and len(speaker_choices) > speaker_pages.PAGE_SIZE:
                self.add_item(SpeakerPageButton(-1))
                self.add_item(SpeakerPageButton(1))
                self.sync_speaker_page()

        def sync_speaker_page(self):
            self.speaker_select.options = speaker_pages.options(
                speaker_choices, self.page,
                database.get_user_voice_settings(guild_id, user_id)["speaker"],
            )
            for item in self.children:
                if isinstance(item, SpeakerPageButton):
                    item.disabled = self.page + item.step < 0 or self.page + item.step >= speaker_pages.page_count(speaker_choices)

        async def on_timeout(self):
            for item in self.children:
                item.disabled = True
            if self.message is not None:
                try:
                    await ui_send(self.message.edit, view=self)
                except discord.HTTPException:
                    pass

        def _update_boost_button(self):
            self.boost.disabled = boost_request is None
            assigned = bool(self.boost_status and self.boost_status.get("assigned"))
            self.boost.label = ui('ui.aafead7a500b') if assigned else ui('ui.5a1509a1d32b')
            self.boost.style = discord.ButtonStyle.danger if assigned else discord.ButtonStyle.success
            if not assigned and self.boost_status and not self.boost_status.get("can_assign", False):
                self.boost.disabled = True

        @discord.ui.button(label=ui('ui.22b9f74b39f3'), emoji=ui_emoji("🎛️"), style=discord.ButtonStyle.secondary, row=1)
        @locale_context
        async def tuning(self, interaction: discord.Interaction, _button):
            if tsukemono_mode():
                await ui_send(interaction.response.send_message, "この設定はおひたしEditionでは使えません。", ephemeral=True)
                return
            await ui_send(interaction.response.send_modal, PersonalTuningModal(self))

        @discord.ui.button(label=ui('ui.45e061500a82'), emoji=ui_emoji("📖"), style=discord.ButtonStyle.secondary, row=1)
        @locale_context
        async def dictionary(self, interaction: discord.Interaction, _button):
            if tsukemono_mode():
                await ui_send(interaction.response.send_message, "この設定はおひたしEditionでは使えません。", ephemeral=True)
                return
            await ui_send(interaction.response.send_message, embed=_dictionary_embed(database, guild_id, user_id), view=PersonalDictionaryView(), ephemeral=True)

        @discord.ui.button(label=ui('ui.5a1509a1d32b'), emoji=ui_emoji("🚀"), style=discord.ButtonStyle.success, row=1)
        @locale_context
        async def boost(self, interaction: discord.Interaction, _button):
            if tsukemono_mode():
                await ui_send(interaction.response.send_message, "この設定はおひたしEditionでは使えません。", ephemeral=True)
                return
            action = "release" if self.boost_status and self.boost_status.get("assigned") else "assign"
            await ui_send(interaction.response.defer)
            try:
                self.boost_status = await boost_request(guild_id, user_id, action)
            except Exception as error:
                await ui_send(interaction.followup.send, ui('ui.27f5d5e34212', v0=error), ephemeral=True)
                return
            self._update_boost_button()
            message = (
                ui('ui.76f5388b0aa6')
                if action == "release"
                else ui('ui.c190c56b2ba6')
            )
            await ui_send(interaction.edit_original_response, embed=_personal_settings_embed(
                database, speaker_choices, guild_id, user_id, self.boost_status), view=self)
            await ui_send(interaction.followup.send, message, ephemeral=True)

        @discord.ui.button(label=ui('ui.51029a402f30'), emoji=ui_emoji("🎛️"), style=discord.ButtonStyle.secondary, row=2)
        @locale_context
        async def menu_buttons(self, interaction: discord.Interaction, _button):
            if not interaction_allowed(interaction):
                await reject(interaction)
                return
            await ui_send(interaction.response.defer, ephemeral=True, thinking=True)
            try:
                layout = await asyncio.to_thread(database.get_user_menu_buttons, user_id)
            except (sqlite3.Error, OSError):
                await ui_send(interaction.followup.send, ui('ui.76eaf124eae6'), ephemeral=True)
                return

            @locale_context
            async def back_to_personal(back_interaction):
                updated_embed, updated_view = create_personal_settings_panel(
                    database, speaker_choices, guild_id, user_id,
                    boost_status=self.boost_status, boost_request=boost_request,
                    nav_items_factory=nav_items_factory,
                )
                await ui_send(back_interaction.response.edit_message, content=None, embed=updated_embed, view=updated_view)
                updated_view.message = await back_interaction.original_response()

            view = MenuCustomizationView(database, guild_id, user_id, layout, back_to_personal)
            view.message = await ui_send(interaction.followup.send, embed=view.embed(), view=view, ephemeral=True, wait=True)

        @discord.ui.button(label=ui('ui.91a5ee41b051'), emoji=ui_emoji("↩️"), style=discord.ButtonStyle.secondary, row=1)
        @locale_context
        async def reset(self, interaction: discord.Interaction, _button):
            if tsukemono_mode():
                await ui_send(interaction.response.send_message, "この設定はおひたしEditionでは使えません。", ephemeral=True)
                return
            database.clear_user_voice_settings(guild_id, user_id)
            defaults = database.get_user_voice_settings(guild_id, user_id)
            updated_embed, updated_view = create_personal_settings_panel(
                database, speaker_choices, guild_id, user_id,
                boost_status=self.boost_status, boost_request=boost_request,
                nav_items_factory=nav_items_factory,
            )
            updated_view.message = interaction.message
            await ui_send(interaction.response.edit_message,
                          content=ui('ui.f47d5cbd0476', v0=_speaker_name(speaker_choices, defaults['speaker']), v1=format(defaults['speed'], ui('ui.3783b97d390d')), v2=defaults['pitch']),
                          embed=updated_embed, view=updated_view)

    return embed, PersonalSettingsView()
