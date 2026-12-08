"""Owner-only controls for a personal menu button layout."""
from src.i18n import ui, ui_join, ui_send, locale_context
from src.custom_emojis import render as ui_emoji

import asyncio
import sqlite3

import discord

from src.menu_button_config import BUTTON_LABELS, default_layout, validate_layout


class MenuCustomizationView(discord.ui.View):
    def __init__(self, database, guild_id, user_id, layout, back):
        super().__init__(timeout=600)
        self.database, self.guild_id, self.user_id = database, guild_id, user_id
        self.layout = validate_layout(layout) if layout is not None else default_layout()
        self.page = 0
        self.selected = self.layout["order"][0]
        self.back_callback = back
        self.lock = asyncio.Lock()
        self.message = None
        self.sync_controls()

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            try:
                await ui_send(self.message.edit, view=self)
            except discord.HTTPException:
                pass

    @locale_context
    async def interaction_check(self, interaction):
        if interaction.guild is None or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await ui_send(interaction.response.send_message, ui('ui.356845409dae'), ephemeral=True)
            return False
        return True

    def embed(self):
        lines = [
            ui('ui.ccb55942179f', v0=index, v1=ui('ui.dc9c6d6082c3') if key in self.layout['hidden'] else ui('ui.a46924362170'), v2=BUTTON_LABELS[key])
            for index, key in enumerate(self.layout["order"], 1)
        ]
        return discord.Embed(
            title=ui('ui.51029a402f30'),
            description=(
                ui('ui.fd01029ed624')
                + ui_join("\n", lines)
                + ui('ui.10ecdf0a17be')
            ),
            color=0x2B8A3E,
        )

    def sync_controls(self):
        self.target.options = [
            discord.SelectOption(label=BUTTON_LABELS[key], value=key, default=key == self.selected,
                                 description=ui('ui.dc9c6d6082c3') if key in self.layout["hidden"] else ui('ui.a46924362170'))
            for key in self.layout["order"][self.page * 25:(self.page + 1) * 25]
        ]
        self.previous.disabled = self.page == 0
        self.next.disabled = (self.page + 1) * 25 >= len(self.layout["order"])
        self.target.placeholder = ui('ui.810ac12157f4', v0=self.page + 1, v1=(len(self.layout['order']) + 24) // 25)
        self.toggle.label = ui('ui.a1c14fd1e78b') if self.selected in self.layout["hidden"] else ui('ui.2a8684f69e36')
        index = self.layout["order"].index(self.selected)
        self.up.disabled = index == 0
        self.down.disabled = index == len(self.layout["order"]) - 1

    @locale_context
    async def change(self, interaction, action):
        # Discord の View dispatch だけに頼らず、操作のたびに所有者を再確認する。
        if not await self.interaction_check(interaction):
            return
        async with self.lock:
            content = None
            if action == "select":
                if len(self.target.values) != 1 or self.target.values[0] not in BUTTON_LABELS:
                    await ui_send(interaction.response.send_message, ui('ui.ea891f9d7c9b'), ephemeral=True)
                    return
                self.selected = self.target.values[0]
            elif action in {"previous", "next"}:
                self.page = max(0, min((len(self.layout["order"]) - 1) // 25,
                                       self.page + (-1 if action == "previous" else 1)))
                self.selected = self.layout["order"][self.page * 25]
            elif action == "toggle":
                if self.selected in self.layout["hidden"]:
                    self.layout["hidden"].remove(self.selected)
                else:
                    self.layout["hidden"].append(self.selected)
            elif action in {"up", "down"}:
                index = self.layout["order"].index(self.selected)
                destination = index + (-1 if action == "up" else 1)
                if 0 <= destination < len(self.layout["order"]):
                    order = self.layout["order"]
                    order[index], order[destination] = order[destination], order[index]
                    self.page = destination // 25
            elif action in {"save", "reset"}:
                await ui_send(interaction.response.defer)
                try:
                    if action == "save":
                        await asyncio.to_thread(self.database.set_user_menu_buttons, self.user_id, self.layout)
                        content = ui('ui.0697274fdc03')
                    else:
                        await asyncio.to_thread(self.database.reset_user_menu_buttons, self.user_id)
                        self.layout = default_layout()
                        self.page = 0
                        self.selected = self.layout["order"][0]
                        content = ui('ui.4c1a2bff2d23')
                except (sqlite3.Error, OSError, ValueError):
                    await ui_send(interaction.followup.send, ui('ui.9b6d9f02c6c9'), ephemeral=True)
                    return
            self.sync_controls()
            if interaction.response.is_done():
                await ui_send(interaction.edit_original_response, content=content, embed=self.embed(), view=self)
            else:
                await ui_send(interaction.response.edit_message, content=content, embed=self.embed(), view=self)

    @discord.ui.select(placeholder=ui('ui.85b045c196e2'), row=0)
    @locale_context
    async def target(self, interaction, _select):
        await self.change(interaction, "select")

    @discord.ui.button(label=ui('ui.2a8684f69e36'), emoji=ui_emoji("🎛️"), row=1)
    @locale_context
    async def toggle(self, interaction, _button):
        await self.change(interaction, "toggle")

    @discord.ui.button(label=ui('ui.020e3dc4301a'), emoji=ui_emoji("✏️"), row=1)
    @locale_context
    async def up(self, interaction, _button):
        await self.change(interaction, "up")

    @discord.ui.button(label=ui('ui.94f249cf6cc0'), emoji=ui_emoji("✏️"), row=1)
    @locale_context
    async def down(self, interaction, _button):
        await self.change(interaction, "down")

    @discord.ui.button(label=ui('ui.fadf24dbc5a9'), emoji=ui_emoji("✅"), style=discord.ButtonStyle.success, row=2)
    @locale_context
    async def save(self, interaction, _button):
        await self.change(interaction, "save")

    @discord.ui.button(label=ui('ui.0a0f7695cb76'), emoji=ui_emoji("🔄"), row=2)
    @locale_context
    async def reset(self, interaction, _button):
        await self.change(interaction, "reset")

    @discord.ui.button(label=ui('ui.57ba10c02e20'), emoji=ui_emoji("↩️"), row=2)
    @locale_context
    async def back(self, interaction, _button):
        if await self.interaction_check(interaction):
            await self.back_callback(interaction)

    @discord.ui.button(label=ui('ui.a14d58600eb3'), row=3)
    @locale_context
    async def previous(self, interaction, _button):
        await self.change(interaction, "previous")

    @discord.ui.button(label=ui('ui.a02a6c52fae1'), row=3)
    @locale_context
    async def next(self, interaction, _button):
        await self.change(interaction, "next")
