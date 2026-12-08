"""Discord UI for explicitly consenting pronunciation training feedback."""
from src.i18n import ui, ui_join, ui_send, locale_context

import discord


class ReadingSelect(discord.ui.Select):
    def __init__(self, index, entry, owner):
        self.index = index
        self.owner = owner
        options = [
            discord.SelectOption(
                label=reading[:100],
                value=reading,
                default=reading == entry["selected"],
            )
            for reading in entry["candidates"][:25]
        ]
        super().__init__(
            placeholder=ui('ui.4dcf733a9dac', v0=entry["surface"]),
            min_values=1,
            max_values=1,
            options=options,
            row=index,
        )

    @locale_context
    async def callback(self, interaction):
        self.owner.entries[self.index]["selected"] = self.values[0]
        await ui_send(interaction.response.defer)


class PronunciationFeedbackView(discord.ui.View):
    def __init__(self, *, database, guild_id, user_id, entries):
        super().__init__(timeout=15 * 60)
        self.database = database
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.entries = [dict(entry) for entry in entries[:4]]
        self.submitted = False
        for index, entry in enumerate(self.entries):
            self.add_item(ReadingSelect(index, entry, self))

    @locale_context
    async def interaction_check(self, interaction):
        if interaction.user.id == self.user_id or interaction.user.guild_permissions.administrator:
            return True
        await ui_send(interaction.response.send_message, ui('ui.06b11248fdbd'), ephemeral=True)
        return False

    @discord.ui.button(label=ui('ui.91be73ddb045'), style=discord.ButtonStyle.success, row=4)
    @locale_context
    async def submit(self, interaction, button):
        if self.submitted:
            await ui_send(interaction.response.send_message, ui('ui.6c088343ad96'), ephemeral=True)
            return
        count = self.database.add_pronunciation_feedback_batch(
            self.guild_id, self.user_id, self.entries
        )
        self.submitted = True
        for child in self.children:
            child.disabled = True
        await ui_send(interaction.response.edit_message, content=ui('ui.cd642713f681', v0=count), embed=None, view=self)


def build_feedback_embed(entries):
    lines = [
        ui('ui.9597738aeb8f'),
        ui('ui.41ea380b6bbd'),
        "",
        ui('ui.124ec06e4b1e'),
        ui('ui.c30c391e96f3'),
    ]
    embed = discord.Embed(
        title=ui('ui.c83769bc9370'),
        description=ui_join("\n", lines),
        color=discord.Color.blurple(),
    )
    for entry in entries[:4]:
        embed.add_field(
            name=entry["surface"],
            value=ui('ui.518f7777345e', v0=entry["selected"], v1=ui_join(" / ", entry["candidates"])),
            inline=False,
        )
    embed.set_footer(text=ui('ui.eb7f766df94d'))
    return embed
