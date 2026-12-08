from src.i18n import ui, ui_send, locale_context
import discord


class GlobalDictionaryReviewView(discord.ui.View):
    def __init__(self, database, reviewer_id, request_id):
        super().__init__(timeout=None)
        self.database = database
        self.reviewer_id = int(reviewer_id)
        self.request_id = int(request_id)
        approve = discord.ui.Button(
            label=ui('ui.eff915ce93b9'),
            style=discord.ButtonStyle.success,
            custom_id=ui('ui.f7301ebfd665', v0=request_id),
        )
        approve.callback = self.approve
        reject = discord.ui.Button(
            label=ui('ui.e19f0e50fb63'),
            style=discord.ButtonStyle.danger,
            custom_id=ui('ui.98cb33b90243', v0=request_id),
        )
        reject.callback = self.reject
        self.add_item(approve)
        self.add_item(reject)

    @locale_context
    async def _resolve(self, interaction, approved):
        if interaction.user.id != self.reviewer_id:
            await ui_send(interaction.response.send_message, ui('ui.30d33cd9330f'), ephemeral=True)
            return
        result = self.database.resolve_global_dictionary_request(
            self.request_id, approved
        )
        if result is None:
            await ui_send(interaction.response.send_message, ui('ui.5b326bfde067'), ephemeral=True)
            return
        word, reading = result
        for child in self.children:
            child.disabled = True
        await ui_send(interaction.response.edit_message, content=ui('ui.d57e44d234c2', v0=ui('ui.eff915ce93b9') if approved else ui('ui.e19f0e50fb63'), v1=word, v2=reading), view=self)

    @locale_context
    async def approve(self, interaction):
        await self._resolve(interaction, True)

    @locale_context
    async def reject(self, interaction):
        await self._resolve(interaction, False)
