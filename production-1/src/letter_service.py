"""Anonymous letters: menu management, validated panels, and shared TTS queue.

Only panel/session metadata is persisted. Sender IDs live in session cooldowns
and are never attached to public messages or speech jobs.
"""
from src.i18n import ui_icon
from src.i18n import ui, ui_send, locale_context
from src.custom_emojis import render as ui_emoji

import asyncio
from dataclasses import dataclass, field
import logging
import sqlite3
import time
import uuid

import discord

from src.db_core import transaction
from src.discord_markdown import escape_markdown

logger = logging.getLogger(__name__)


class LetterError(ValueError):
    pass


@dataclass
class LetterSession:
    guild_id: int
    voice_id: int
    channel_id: int
    starter_id: int
    theme: str
    token: str = field(default_factory=lambda: uuid.uuid4().hex)
    message_id: int = 0
    active: bool = True
    cooldowns: dict = field(default_factory=dict)


class LetterService:
    def __init__(self, client, database, playback, state_path, can_read):
        self.client = client
        self.database = database
        self.playback = playback
        self.state_path = state_path
        self.can_read = can_read
        self.sessions = {}
        self.locks = {}
        self.recovered = False
        self.recovery_lock = asyncio.Lock()
        self.back_to_menu = None
        with transaction(state_path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS letter_panels (
                token TEXT PRIMARY KEY, guild_id INTEGER, voice_id INTEGER,
                channel_id INTEGER, starter_id INTEGER, theme TEXT,
                message_id INTEGER, active INTEGER)""")

    def lock(self, guild_id):
        return self.locks.setdefault(guild_id, asyncio.Lock())

    def save(self, session):
        with transaction(self.state_path) as db:
            db.execute(
                "INSERT OR REPLACE INTO letter_panels VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (session.token, session.guild_id, session.voice_id, session.channel_id,
                 session.starter_id, session.theme, session.message_id, int(session.active)),
            )

    def ready_voice(self, guild, voice_id):
        vc = guild.voice_client
        state = getattr(guild.me, "voice", None)
        return bool(
            vc and vc.is_connected() and vc.channel.id == voice_id
            and not getattr(state, "mute", False)
            and not getattr(state, "self_mute", False)
            and not getattr(state, "suppress", False)
            and (not hasattr(vc.channel, "permissions_for")
                 or vc.channel.permissions_for(guild.me).speak)
            and self.can_read(guild.id)
        )

    def current(self, guild_id, token=None):
        session = self.sessions.get(guild_id)
        if not session or not session.active or (token and session.token != token):
            raise LetterError(ui('ui.5b14e1a38cbe'))
        return session

    def panel_session(self, interaction, token, *, modal=False):
        if interaction.guild is None or interaction.user.bot:
            raise LetterError(ui('ui.2b4017d810af'))
        session = self.current(interaction.guild.id, token)
        # Modal は作成元パネルの不変 token を使って要求元を検証する。
        if interaction.channel_id != session.channel_id or (
            not modal and getattr(interaction.message, "id", None) != session.message_id
        ):
            raise LetterError(ui('ui.a66071ef8074'))
        if not self.ready_voice(interaction.guild, session.voice_id):
            raise LetterError(ui('ui.f3db656a43f5'))
        return session

    @staticmethod
    def panel_embed(session):
        if session.active:
            embed = discord.Embed(
                title=ui_icon('ui.47c7a6941569', ui_emoji('📮 匿名お便り募集中！')),
                description=(ui('ui.952dc86edad0', v0=escape_markdown(session.theme))),
                color=discord.Color.green(),
            )
        else:
            embed = discord.Embed(
                title=ui_icon('ui.6608b1ce03da', ui_emoji('📪 お便り募集は終了しました')),
                description=ui('ui.bf79e03ee73f'),
                color=discord.Color.greyple(),
            )
        embed.add_field(name=ui('ui.ad5af4dc80e5'), value=ui('ui.30e2ec1d0058', v0=session.starter_id))
        embed.add_field(name=ui('ui.f94e6397d386'), value=ui('ui.457eb08fec27', v0=session.voice_id))
        embed.add_field(name=ui('ui.d0228e43a704'), value=ui('ui.6a190ca42c55') if session.active else ui('ui.ecc8edea5c44'))
        embed.set_footer(text=ui('ui.20ddd6326d0e'))
        return embed

    @locale_context
    async def start(self, interaction, theme):
        guild = interaction.guild
        theme = theme.strip()
        if guild is None or interaction.user.bot or not 1 <= len(theme) <= 500:
            raise LetterError(ui('ui.e675b7eef5ee'))
        async with self.lock(guild.id):
            if guild.id in self.sessions:
                raise LetterError(ui('ui.a1a4d433ae47'))
            voice = getattr(getattr(interaction.user, "voice", None), "channel", None)
            if voice is None or not self.ready_voice(guild, voice.id):
                raise LetterError(ui('ui.250d22cf9d38'))
            channel_id = self.database.get_guild_read_channel(guild.id)
            channel = guild.get_channel(channel_id) if channel_id else None
            if channel is None:
                raise LetterError(ui('ui.cb82c65ab9dc'))
            permissions = channel.permissions_for(guild.me)
            if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
                raise LetterError(ui('ui.d10005f36435'))
            session = LetterSession(guild.id, voice.id, channel.id, interaction.user.id, theme)
            # 公開前に token を保存する。
            # 送信後、メッセージID保存前に停止しても custom_id からパネルを復旧できる。
            self.save(session)
            try:
                message = await ui_send(channel.send, embed=self.panel_embed(session), view=LetterPanel(self, session), allowed_mentions=discord.AllowedMentions.none())
                session.message_id = message.id
                self.save(session)
            except Exception:
                session.active = False
                self.save(session)
                await self.update_panel(session)
                raise
            self.sessions[guild.id] = session
            if not self.ready_voice(guild, voice.id) or not any(not m.bot for m in voice.members):
                await self.finish(session)
                raise LetterError(ui('ui.c1806f7638f7'))
            return session

    @locale_context
    async def submit(self, interaction, token, text):
        text = text.strip()
        if not 1 <= len(text) <= 500:
            raise LetterError(ui('ui.024de2f3d09b'))
        if interaction.guild is None:
            raise LetterError(ui('ui.2b4017d810af'))
        async with self.lock(interaction.guild.id):
            session = self.panel_session(interaction, token, modal=True)
            now = time.monotonic()
            session.cooldowns = {uid: deadline for uid, deadline in session.cooldowns.items() if deadline > now}
            if interaction.user.id in session.cooldowns:
                raise LetterError(ui('ui.5bda142b78e7'))
            guild = interaction.guild
            channel = guild.get_channel(session.channel_id)
            if channel is None:
                raise LetterError(ui('ui.b73aaf5eb779'))
            # 送信前に上限付き再生キューの枠を確保する。
            # 再生ワーカーを送信完了まで待たせ、HTTP失敗時に未公開の便りを読まない。
            delivered = asyncio.Event()
            delivery_ok = [False]

            async def valid():
                await delivered.wait()
                return delivery_ok[0] and self.ready_voice(guild, session.voice_id)

            accepted = self.playback.schedule(
                guild, ui('ui.2faecc5fe26b', v0=text), user_id=None,
                anonymous=True, serial=True, should_play=valid,
            )
            if not accepted:
                raise LetterError(ui('ui.6b6a0ee7f848'))
            try:
                await ui_send(channel.send, ui('ui.7f940181e186', v0=ui_emoji('📨'), v1=text), allowed_mentions=discord.AllowedMentions.none())
                delivery_ok[0] = True
                session.cooldowns[interaction.user.id] = time.monotonic() + 5
            finally:
                delivered.set()

    async def finish(self, session):
        # HTTPやディスク処理の前に内部状態を終了させ、失敗時も再操作を防ぐ。
        session.active = False
        session.cooldowns.clear()
        if self.sessions.get(session.guild_id) is session:
            self.sessions.pop(session.guild_id, None)
        try:
            self.save(session)
        except (sqlite3.Error, OSError):
            logger.warning("Letter termination metadata write failed: guild=%s", session.guild_id)
        await self.update_panel(session)

    @locale_context
    async def stop(self, interaction, token):
        if interaction.guild is None:
            raise LetterError(ui('ui.2b4017d810af'))
        async with self.lock(interaction.guild.id):
            session = self.current(interaction.guild.id, token)
            if interaction.user.id != session.starter_id and not interaction.user.guild_permissions.administrator:
                raise LetterError(ui('ui.2f49249390e7'))
            await self.finish(session)

    async def update_panel(self, session):
        guild = self.client.get_guild(session.guild_id)
        if guild is None:
            return
        try:
            channel = guild.get_channel(session.channel_id) or await guild.fetch_channel(session.channel_id)
            if not session.message_id:
                # channel.send 直後にプロセスが停止した場合に限り、履歴から復旧する。
                async for message in channel.history(limit=None):
                    if message.author.id == self.client.user.id and any(
                        component.custom_id == ui('ui.ecfe30dd1269', v0=session.token)
                        for row in message.components for component in row.children
                        if hasattr(component, "custom_id")
                    ):
                        session.message_id = message.id
                        break
                if not session.message_id:
                    return
            message = await channel.fetch_message(session.message_id)
            await ui_send(message.edit, embed=self.panel_embed(session), view=LetterPanel(self, session), allowed_mentions=discord.AllowedMentions.none())
        except discord.NotFound:
            pass
        except discord.HTTPException:
            logger.warning("Letter panel update deferred: guild=%s", session.guild_id)
            return
        try:
            with transaction(self.state_path) as db:
                db.execute("DELETE FROM letter_panels WHERE token = ?", (session.token,))
        except (sqlite3.Error, OSError):
            logger.warning("Letter panel cleanup will retry after restart: guild=%s", session.guild_id)

    async def recover(self):
        async with self.recovery_lock:
            if self.recovered:
                return
            with transaction(self.state_path) as db:
                rows = db.execute("SELECT guild_id, voice_id, channel_id, starter_id, theme, token, message_id FROM letter_panels").fetchall()
            for row in rows:
                session = LetterSession(*row, active=False)
                if self.client.get_guild(session.guild_id) is None:
                    continue
                self.client.add_view(LetterPanel(self, session), message_id=session.message_id or None)
                self.save(session)
                await self.update_panel(session)
            self.recovered = True

    async def on_voice_state_update(self, member, before, after):
        session = self.sessions.get(member.guild.id)
        if session is None:
            return
        bot_moved = member.id == self.client.user.id and (
            after.channel is None or after.channel.id != session.voice_id
        )
        vc = member.guild.get_channel(session.voice_id)
        empty = vc is None or not any(not m.bot for m in vc.members)
        if bot_moved or empty:
            async with self.lock(member.guild.id):
                if session.active:
                    await self.finish(session)

    @locale_context
    async def open_menu(self, interaction):
        if interaction.guild is None:
            await ui_send(interaction.response.send_message, ui('ui.2b4017d810af'), ephemeral=True)
            return
        session = self.sessions.get(interaction.guild.id)
        embed = self.panel_embed(session) if session else discord.Embed(
            title=ui_icon('ui.13b60a8d0e0e', ui_emoji('📮 お便り機能')), description=ui('ui.4cd88afe7db9'), color=discord.Color.blurple()
        )
        await ui_send(interaction.response.send_message, embed=embed, view=LetterManagement(self, interaction.user.id, session), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@locale_context
async def notify_error(interaction, error):
    # interaction・payload・送信者ID・例外文はログへ出さない。
    text = str(error) if isinstance(error, LetterError) else ui('ui.b8d146432b68')
    if interaction.response.is_done():
        await ui_send(interaction.followup.send, text, ephemeral=True)
    else:
        await ui_send(interaction.response.send_message, text, ephemeral=True)


class LetterPanel(discord.ui.View):
    def __init__(self, service, session):
        super().__init__(timeout=None)
        self.service = service
        self.token = session.token
        button = discord.ui.Button(label=ui('ui.b8d77d12e2c5'), emoji=ui_emoji("📨"), style=discord.ButtonStyle.primary,
                                   custom_id=ui('ui.ecfe30dd1269', v0=session.token), disabled=not session.active)
        button.callback = self.send
        self.add_item(button)

    @locale_context
    async def send(self, interaction):
        try:
            self.service.panel_session(interaction, self.token)
            await ui_send(interaction.response.send_modal, LetterModal(self.service, self.token, interaction.user.id))
        except (LetterError, discord.HTTPException) as error:
            await notify_error(interaction, error)


class LetterModal(discord.ui.Modal, title=ui('ui.58e8257e872d')):
    body = discord.ui.TextInput(label=ui('ui.b07a8874846b'), style=discord.TextStyle.paragraph, max_length=500)

    def __init__(self, service, token, user_id):
        super().__init__(timeout=300)
        self.service, self.token, self.user_id = service, token, user_id

    @locale_context
    async def on_submit(self, interaction):
        try:
            if interaction.user.id != self.user_id:
                raise LetterError(ui('ui.c6f2338d24e0'))
            await ui_send(interaction.response.defer, ephemeral=True, thinking=True)
            await self.service.submit(interaction, self.token, str(self.body.value))
            await ui_send(interaction.followup.send, ui_icon('ui.5e3b445ee7be', ui_emoji('📨 お便りを送信しました！')), ephemeral=True)
        except (LetterError, discord.HTTPException, OSError, sqlite3.Error) as error:
            await notify_error(interaction, error)


class LetterStartModal(discord.ui.Modal, title=ui('ui.d2846daab720')):
    theme = discord.ui.TextInput(label=ui('ui.de4bb1987191'), style=discord.TextStyle.paragraph, max_length=500)

    def __init__(self, service, user_id):
        super().__init__(timeout=300)
        self.service, self.user_id = service, user_id

    @locale_context
    async def on_submit(self, interaction):
        try:
            if interaction.user.id != self.user_id:
                raise LetterError(ui('ui.c6f2338d24e0'))
            await ui_send(interaction.response.defer, ephemeral=True, thinking=True)
            session = await self.service.start(interaction, str(self.theme.value))
            await ui_send(interaction.followup.send, ui_icon('ui.05ee71a20e76', ui_emoji('📮 お便り募集を開始しました！')), ephemeral=True, embed=self.service.panel_embed(session), view=LetterManagement(self.service, self.user_id, session), allowed_mentions=discord.AllowedMentions.none())
        except (LetterError, discord.HTTPException, OSError, sqlite3.Error) as error:
            await notify_error(interaction, error)


class LetterManagement(discord.ui.View):
    def __init__(self, service, user_id, session):
        super().__init__(timeout=300)
        self.service, self.user_id = service, user_id
        self.token = session.token if session else None
        button = discord.ui.Button(
            label=ui('ui.e1aa9de315b2') if session else ui('ui.d2846daab720'),
            emoji=ui_emoji("📪") if session else ui_emoji("📮"),
            style=discord.ButtonStyle.danger if session else discord.ButtonStyle.success,
        )
        button.callback = self.manage
        self.add_item(button)

    @locale_context
    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id:
            await notify_error(interaction, LetterError(ui('ui.acac884020c2')))
            return False
        return True

    @locale_context
    async def manage(self, interaction):
        try:
            if self.token is None:
                await ui_send(interaction.response.send_modal, LetterStartModal(self.service, self.user_id))
            else:
                await ui_send(interaction.response.defer, ephemeral=True, thinking=True)
                await self.service.stop(interaction, self.token)
                await ui_send(interaction.followup.send, ui_icon('ui.283ae3d12ceb', ui_emoji('📪 お便り募集を終了しました。')), ephemeral=True)
                await ui_send(interaction.edit_original_response, embed=discord.Embed(
                    title=ui_icon('ui.13b60a8d0e0e', ui_emoji('📮 お便り機能')), description=ui('ui.4cd88afe7db9')
                ), view=LetterManagement(self.service, self.user_id, None))
        except (LetterError, discord.HTTPException, OSError, sqlite3.Error) as error:
            await notify_error(interaction, error)

    @discord.ui.button(label=ui('ui.1a54f7bba1f1'), emoji=ui_emoji("↩️"), style=discord.ButtonStyle.secondary, row=1)
    @locale_context
    async def back(self, interaction, _button):
        await self.service.back_to_menu(interaction)
