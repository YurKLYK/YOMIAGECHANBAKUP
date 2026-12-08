"""Keep key buttons usable across settings-view timeouts and bot restarts."""

import importlib

from discord.ext import commands

from src import ccfolia_key_views, user_data_db


class CCFoliaKeysCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.view = ccfolia_key_views.CCFoliaKeyView(user_data_db)

    async def cog_load(self):
        self.bot.add_view(self.view)

    async def cog_unload(self):
        self.view.stop()


async def setup(bot):
    importlib.reload(ccfolia_key_views)
    await bot.add_cog(CCFoliaKeysCog(bot))
