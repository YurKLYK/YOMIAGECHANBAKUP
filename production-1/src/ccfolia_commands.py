"""Guild administrator controls; credentials are always ephemeral."""
from src.i18n import ui, ui_join, ui_send, locale_context
import asyncio
import logging

import discord
from discord import app_commands

from src.ccfolia_service import valid_text
from src.discord_markdown import escape_markdown

logger = logging.getLogger(__name__)


def register_ccfolia_commands(tree, database, speaker_choices):
    group = app_commands.Group(name='ccfolia', description=ui('ui.c7b41aa4cf42'),
                               guild_only=True,
                               default_permissions=discord.Permissions(administrator=True))
    speakers = {choice.value: choice.name for choice in speaker_choices}

    @locale_context
    async def reply(interaction, text):
        if interaction.response.is_done():
            await ui_send(interaction.edit_original_response, content=text, allowed_mentions=discord.AllowedMentions.none())
        else:
            await ui_send(interaction.response.send_message, text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @locale_context
    async def run_database(interaction, operation):
            # SQLite がロック中だと Discord の応答期限を超えることがある。
        await ui_send(interaction.response.defer, ephemeral=True, thinking=True)
        try:
            return True, await asyncio.to_thread(operation)
        except ValueError as error:
            await reply(interaction, str(error))
        except Exception:
            logger.exception('CCFOLIA command database operation failed: guild=%s',
                             interaction.guild_id)
            await reply(interaction, ui('ui.ea3d41602170'))
        return False, None

    @group.command(name='key', description=ui('ui.18498753209a'))
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.choices(action=[app_commands.Choice(name=n, value=v) for n, v in
                                 [(ui('ui.6350dbebeb43'), 'issue'), (ui('ui.c7e23bcce595'), 'rotate'), (ui('ui.926668ca24e9'), 'revoke')]])
    @locale_context
    async def key(interaction: discord.Interaction, action: str = 'issue'):
        if action == 'revoke':
            ok, _ = await run_database(interaction, lambda: database.update_ccfolia_settings(
                interaction.guild_id, revoke=True))
            if ok:
                await reply(interaction, ui('ui.6688e742af75'))
        elif action in {'issue', 'rotate'}:
            ok, value = await run_database(interaction, lambda: database.issue_ccfolia_key(
                    interaction.guild_id, rotate=action == 'rotate',
                    owner_user_id=interaction.user.id,
                ))
            if ok:
                await reply(interaction, ui('ui.80bd267930b0', v0=value))
        else:
            await reply(interaction, ui('ui.4726b4237f22'))

    @group.command(name='settings', description=ui('ui.18e80ac3595d'))
    @app_commands.checks.has_permissions(administrator=True)
    @locale_context
    async def settings(interaction: discord.Interaction, enabled: bool, speaker: int | None = None):
        if speaker is not None and speaker not in speakers:
            await reply(interaction, ui('ui.dd0c1175bb5f'))
            return
        ok, _ = await run_database(interaction, lambda: database.update_ccfolia_settings(
            interaction.guild_id, enabled=enabled, default_speaker_id=speaker))
        if ok:
            await reply(interaction, ui('ui.49ba390a224e'))

    @group.command(name='character', description=ui('ui.2918d55c50ca'))
    @app_commands.checks.has_permissions(administrator=True)
    @locale_context
    async def character(interaction: discord.Interaction, name: str, speaker: int | None = None):
        if not valid_text(name, 100) or (speaker is not None and speaker not in speakers):
            await reply(interaction, ui('ui.5b506b436785'))
            return
        def save():
            database.update_ccfolia_settings(interaction.guild_id)
            database.ccfolia_character_speaker(interaction.guild_id, name.strip(), speaker_id=speaker, update=True)

        ok, _ = await run_database(interaction, save)
        if ok:
            await reply(interaction, ui('ui.6e0742a2ad82'))

    @group.command(name='characters', description=ui('ui.fa9950e6679e'))
    @app_commands.checks.has_permissions(administrator=True)
    @locale_context
    async def characters(interaction: discord.Interaction, page: app_commands.Range[int, 1, 10000] = 1):
        ok, rows = await run_database(interaction, lambda: database.list_ccfolia_characters(interaction.guild_id))
        if not ok:
            return
        lines = [ui('ui.fee56db4c4a9', v0=escape_markdown(n), v1=speakers.get(s, str(s)) if s is not None else ui('ui.97da98f2bbf1'))
                 for n, s in rows[(page-1)*10:page*10]]
        await reply(interaction, ui_join('\n', lines) or ui('ui.bd4b6b6ea95c'))

    @locale_context
    async def autocomplete(_interaction, current):
        return [app_commands.Choice(name=name, value=value) for value, name in speakers.items()
                if current.casefold() in name.casefold() or current == str(value)][:25]

    settings.autocomplete('speaker')(autocomplete)
    character.autocomplete('speaker')(autocomplete)
    tree.add_command(group)
    return group
