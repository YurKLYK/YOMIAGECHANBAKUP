"""Short prefix commands for the shared music player."""

from __future__ import annotations
from src.i18n import ui, ui_send

import sys

from discord.ext import commands


class _PrefixResponse:
    def __init__(self, interaction):
        self.interaction = interaction

    async def defer(self, **_kwargs):
        self.interaction.deferred = True

    async def send_message(self, content=None, **kwargs):
        return await ui_send(self.interaction.edit_original_response, content=content, **kwargs)


class PrefixInteraction:
    """Provide the small Interaction surface used by music_play_command."""

    def __init__(self, context: commands.Context):
        self.context = context
        self.guild = context.guild
        self.user = context.author
        self.channel = context.channel
        self.channel_id = getattr(context.channel, "id", None)
        self.response = _PrefixResponse(self)
        self.deferred = False
        self._response_message = None

    async def edit_original_response(self, *, content=None, embed=None, **kwargs):
        # Prefixコマンドの返信は通常のチャンネルメッセージで、ephemeralにはできない。
        kwargs.pop("ephemeral", None)
        payload = {"content": content, "embed": embed, **kwargs}
        if self._response_message is None:
            self._response_message = await ui_send(self.context.send, **payload)
        else:
            await ui_send(self._response_message.edit, **payload)
        return self._response_message


class MusicPrefixCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @staticmethod
    def _runtime_handler(name):
        runtime = sys.modules.get("__main__")
        return getattr(runtime, name, None)

    async def _run_control(self, context: commands.Context, handler_name: str):
        if context.guild is None:
            await ui_send(context.send, ui('ui.e9a6704e2a69'))
            return
        handler = self._runtime_handler(handler_name)
        if handler is None:
            await ui_send(context.send, ui('ui.44315bfeb005'))
            return
        await handler(PrefixInteraction(context))

    @commands.command(name="p")
    @commands.cooldown(1, 3.0, commands.BucketType.user)
    async def play(self, context: commands.Context, *, query: str = "") -> None:
        """Add a URL, search, playlist, or mix to the shared music queue."""

        if context.guild is None:
            await ui_send(context.send, ui('ui.e9a6704e2a69'))
            return
        query = query.strip()
        if not query:
            await ui_send(context.send, ui('ui.098982cfd4a6'))
            return
        handler = self._runtime_handler("music_play_command")
        if handler is None:
            await ui_send(context.send, ui('ui.44315bfeb005'))
            return
        await handler(PrefixInteraction(context), query)

    @commands.command(name="pause", aliases=("pa",))
    @commands.cooldown(1, 2.0, commands.BucketType.user)
    async def pause(self, context: commands.Context) -> None:
        """Pause the current track."""
        await self._run_control(context, "music_pause_command")

    @commands.command(name="resume", aliases=("r",))
    @commands.cooldown(1, 2.0, commands.BucketType.user)
    async def resume(self, context: commands.Context) -> None:
        """Resume a paused track."""
        await self._run_control(context, "music_resume_command")

    @commands.command(name="skip", aliases=("s",))
    @commands.cooldown(1, 2.0, commands.BucketType.user)
    async def skip(self, context: commands.Context) -> None:
        """Skip the current track."""
        await self._run_control(context, "music_skip_command")

    @commands.command(name="stop", aliases=("st",))
    @commands.cooldown(1, 2.0, commands.BucketType.user)
    async def stop(self, context: commands.Context) -> None:
        """Stop playback and clear the queue."""
        await self._run_control(context, "music_stop_command")

    @commands.command(name="queue", aliases=("q",))
    @commands.cooldown(1, 3.0, commands.BucketType.user)
    async def queue(self, context: commands.Context) -> None:
        """Show the shared music queue."""
        await self._run_control(context, "music_queue_command")

    @commands.command(name="loop", aliases=("l",))
    @commands.cooldown(1, 3.0, commands.BucketType.user)
    async def loop(self, context: commands.Context) -> None:
        """Cycle through off, track, and queue loop modes."""
        await self._run_control(context, "music_loop_command")

    @commands.command(name="leave", aliases=("disconnect", "d", "lv"))
    @commands.cooldown(1, 3.0, commands.BucketType.user)
    async def leave(self, context: commands.Context) -> None:
        """End music mode and leave voice."""
        await self._run_control(context, "music_leave_command")

    @play.error
    async def play_error(
        self, context: commands.Context, error: commands.CommandError
    ) -> None:
        if isinstance(error, commands.CommandOnCooldown):
            await ui_send(context.send, ui('ui.62d4fd4a51ad', v0=format(error.retry_after, ui('ui.3f4ada49288b'))))
            return
        original = getattr(error, "original", error)
        reporter = getattr(self.bot, "yomiage_anomaly_reporter", None)
        if reporter is not None:
            await reporter.report(
                "music_prefix_command_error",
                ui('ui.d40d3e319b81'),
                error=original,
                guild=context.guild,
                channel=context.channel,
            )
        await ui_send(context.send, ui('ui.5e647f4e4ef1'))

    async def cog_command_error(
        self, context: commands.Context, error: commands.CommandError
    ) -> None:
        if isinstance(error, commands.CommandOnCooldown):
            await ui_send(context.send, ui('ui.e8b651ff020b', v0=format(error.retry_after, ui('ui.3f4ada49288b'))))
            return
        original = getattr(error, "original", error)
        reporter = getattr(self.bot, "yomiage_anomaly_reporter", None)
        if reporter is not None:
            await reporter.report(
                "music_prefix_command_error",
                ui('ui.34a2b08cc392'),
                error=original,
                guild=context.guild,
                channel=context.channel,
                details=ui('ui.b962f07af1aa', v0=getattr(context.command, 'qualified_name', 'unknown')),
            )
        await ui_send(context.send, ui('ui.b805a1b0322e'))


async def setup(bot: commands.Bot) -> None:
        # setup は !ysync 時にも実行されるため、再起動せず新しい prefix を反映できる。
    bot.command_prefix = ("y!", "!")
    await bot.add_cog(MusicPrefixCog(bot))
