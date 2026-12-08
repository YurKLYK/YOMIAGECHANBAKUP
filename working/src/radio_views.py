"""Mobile-friendly Discord controls for live radio."""
from src.custom_emojis import render as ui_emoji

import discord

from src.radio_service import RADIO_QUALITY_LABELS


def broadcast_consent_embed():
    embed = discord.Embed(
        title=ui_emoji("📻 ラジオ配信を開始する前に"),
        description=(
            "この機能を開始すると、現在参加しているVCの音声が、"
            "YOMIAGECHANを利用している他のDiscordサーバーへリアルタイムで配信されます。\n\n"
            "安全に利用するため、以下のルールを確認してください。"
        ),
        color=discord.Color.orange(),
    )
    rules = (
        ("1. VC参加者に配信中であることを伝えてください", "ラジオ開始時にはBOTからも通知しますが、参加者が配信されていることを理解した状態で利用してください。"),
        ("2. 他人の個人情報を流さないでください", "本名・住所・学校・連絡先など、本人や第三者を特定できる情報をラジオで公開しないでください。"),
        ("3. 嫌がっている人の音声を配信しないでください", "配信を望まない参加者がいる場合は、ラジオを停止するか、放送用VCを分けてください。"),
        ("4. 他人の権利を侵害する配信は禁止です", "無断転載や、配信する権利のない音楽・音声などを流さないでください。"),
        ("5. 迷惑行為・規約違反に使用しないでください", "嫌がらせ、晒し、荒らしなどを目的とした利用は禁止です。DiscordおよびYOMIAGECHANのルールを守って利用してください。"),
        ("6. 公開範囲を確認してください", "公開ラジオとして開始した場合、知らないユーザーがいる別のサーバーから聴かれる可能性があります。"),
    )
    for title, value in rules:
        embed.add_field(name=title, value=value, inline=False)
    embed.set_footer(text="「同意して放送を開始」を押すまで、VC音声の取得・配信は始まりません。")
    return embed


def station_embed(manager, page=0, *, include_broken=True):
    stations = manager.active_stations()
    if not include_broken:
        stations = [station for station in stations if not getattr(station, "link_broken", False)]
    embed = discord.Embed(title=ui_emoji("📻 放送中のラジオ"), color=discord.Color.blurple())
    if not stations:
        embed.description = "参加できる公開ラジオはありません。" if not include_broken else "現在放送中の公開ラジオはありません。"
    for station in stations[max(0, page) * 25:(max(0, page) + 1) * 25]:
        detail = station.genre or "雑談"
        if station.description:
            detail += f"\n{station.description}"
        broken = getattr(station, "link_broken", False)
        if broken:
            detail += "\nリンク切れ中：作成者のリンク更新まで参加できません。"
        elif getattr(station, "current_track", ""):
            detail += f"\n再生中: {station.current_track}"
        detail += (
            f"\n同接 {manager.listener_count(station)}人 / "
            f"{len(station.listeners)}サーバー"
        )
        quality = getattr(station, "quality_mode", "radio")
        detail += f"\n音質: {RADIO_QUALITY_LABELS.get(quality, 'ラジオ')}"
        embed.add_field(name=f"{station.name}（リンク切れ中）" if broken else station.name, value=detail[:1024], inline=False)
    return embed


async def open_radio_start(manager, interaction, *, edit=False):
    if interaction.guild is None:
        await interaction.response.send_message(
            "この操作はサーバー内で使用してください。", ephemeral=True
        )
        return
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(
            "ラジオの公開開始はサーバー管理者だけが実行できます。", ephemeral=True
        )
        return
    if interaction.user.voice is None or interaction.user.voice.channel is None:
        await interaction.response.send_message(
            "ラジオを開始するVCに参加してください。", ephemeral=True
        )
        return
    kwargs = dict(embed=broadcast_consent_embed(), view=BroadcastConsentView(manager, interaction.user.id))
    if edit:
        await interaction.response.edit_message(**kwargs)
    else:
        await interaction.response.send_message(**kwargs, ephemeral=True)


async def open_radio_listen(manager, interaction, *, edit=False):
    stations = [station for station in manager.active_stations() if not getattr(station, "link_broken", False)]
    if not stations:
        await interaction.response.send_message(
            "現在放送中の公開ラジオはありません。しばらくしてからもう一度お試しください。",
            ephemeral=True,
        )
        return
    kwargs = dict(embed=station_embed(manager, include_broken=False), view=RadioStationSelectView(manager, interaction.user.id))
    if edit:
        await interaction.response.edit_message(**kwargs)
    else:
        await interaction.response.send_message(**kwargs, ephemeral=True)


class RadioPanel(discord.ui.View):
    def __init__(self, manager):
        super().__init__(timeout=180)
        self.manager = manager
        for item in (self.settings_button, self.quality_button,
                     self.listener_quality_button, self.playlist_station_button,
                     self.forum_button, self.delete_forum_button):
            self.remove_item(item)

    async def _reply(self, interaction, action):
        try:
            result = await action()
        except (ValueError, PermissionError, RuntimeError) as error:
            await interaction.edit_original_response(content=str(error), embed=None, view=None)
            return
        await interaction.edit_original_response(content=result, embed=None, view=None)

    @discord.ui.button(label="放送を開始", emoji=ui_emoji("📡"), style=discord.ButtonStyle.success, row=1)
    async def start_button(self, interaction, _button):
        await open_radio_start(self.manager, interaction, edit=True)

    @discord.ui.button(label="放送を停止", emoji=ui_emoji("⏹️"), style=discord.ButtonStyle.danger, row=1)
    async def stop_button(self, interaction, _button):
        await interaction.response.defer(ephemeral=True)
        async def action():
            if interaction.guild is None or not interaction.user.guild_permissions.administrator:
                raise PermissionError("放送停止はサーバー管理者だけが実行できます。")
            stopped = await self.manager.stop(interaction.guild.id)
            return ui_emoji("⏹️ ラジオを停止しました。") if stopped else "このサーバーは放送していません。"
        await self._reply(interaction, action)

    @discord.ui.button(label="ラジオから退出", emoji=ui_emoji("🔇"), style=discord.ButtonStyle.secondary, row=1)
    async def leave_button(self, interaction, _button):
        await interaction.response.defer(ephemeral=True)
        async def action():
            if interaction.guild is None:
                raise ValueError("この操作はサーバー内で使用してください。")
            left = await self.manager.leave(interaction.guild.id)
            return "ラジオを終了してVCから切断しました。" if left else "このサーバーではラジオを再生していません。"
        await self._reply(interaction, action)

    @discord.ui.button(label="ラジオ局設定", emoji=ui_emoji("⚙️"), style=discord.ButtonStyle.secondary, row=2)
    async def settings_button(self, interaction, _button):
        if interaction.guild is None or not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "ラジオ局設定はサーバー管理者だけが変更できます。", ephemeral=True
            )
            return
        await interaction.response.send_modal(RadioSettingsModal(self.manager))

    @discord.ui.button(label="ラジオを探して聞く", emoji=ui_emoji("📻"), style=discord.ButtonStyle.primary, row=2)
    async def find_button(self, interaction, _button):
        await open_radio_listen(self.manager, interaction, edit=True)

    @discord.ui.button(label="配信音質", emoji=ui_emoji("🎙️"), style=discord.ButtonStyle.secondary, row=2)
    async def quality_button(self, interaction, _button):
        if interaction.guild is None or not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "ラジオ音質はサーバー管理者だけが変更できます。",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            "このサーバーから放送するラジオの音質を選んでください。",
            view=RadioQualityView(self.manager, interaction.guild.id, interaction.user.id),
            ephemeral=True,
        )

    @discord.ui.button(label="聴く音質", emoji=ui_emoji("🎧"), style=discord.ButtonStyle.secondary, row=3)
    async def listener_quality_button(self, interaction, _button):
        if interaction.guild is None or not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "聴く音質はサーバー管理者だけが変更できます。",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            "このサーバーでラジオを聴くときの音質を選んでください。",
            view=RadioListenerQualityView(
                self.manager, interaction.guild.id, interaction.user.id
            ),
            ephemeral=True,
        )

    @discord.ui.button(label="音楽ラジオ局", emoji=ui_emoji("🎶"), style=discord.ButtonStyle.secondary, row=3)
    async def playlist_station_button(self, interaction, _button):
        await interaction.response.send_message(
            "自動再生する自分のラジオ局を作成・管理できます。",
            view=PlaylistRadioMenuView(self.manager, interaction.user.id),
            ephemeral=True,
        )

    @discord.ui.button(label="フォーラム設定", emoji=ui_emoji("💬"), style=discord.ButtonStyle.secondary, row=3)
    async def forum_button(self, interaction, _button):
        if interaction.guild is None or not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "フォーラム設定はサーバー管理者だけが変更できます。", ephemeral=True
            )
            return
        await interaction.response.send_message(
            "全ラジオ局のグローバルチャットを作るフォーラムを選んでください。",
            view=RadioForumSettingsView(
                self.manager, interaction.guild.id, interaction.user.id
            ),
            ephemeral=True,
        )

    @discord.ui.button(
        label="ラジオ局を削除", emoji=ui_emoji("🗑️"),
        style=discord.ButtonStyle.secondary, row=4,
    )
    async def delete_forum_button(self, interaction, _button):
        if interaction.guild is None:
            await interaction.response.send_message(
                "この操作はサーバー内で使用してください。", ephemeral=True
            )
            return
        stations = self.manager.deletable_forum_stations(
            interaction.guild.id,
            interaction.user.id,
        )
        if not stations:
            await interaction.response.send_message(
                "このサーバーで、あなたが作成した局のチャットはありません。",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            "削除するラジオ局を選んでください。",
            view=RadioForumDeleteSelectView(
                self.manager, interaction.guild.id, interaction.user.id,
                stations, False,
            ),
            ephemeral=True,
        )


class RadioSettingsPanel(RadioPanel):
    def __init__(self, manager):
        super().__init__(manager)
        for item in (self.start_button, self.stop_button, self.leave_button,
                     self.find_button):
            self.remove_item(item)
        for item in (self.settings_button, self.quality_button,
                     self.listener_quality_button, self.playlist_station_button,
                     self.forum_button, self.delete_forum_button):
            self.add_item(item)


class RadioOwnerSettingsPanel(RadioSettingsPanel):
    def __init__(self, manager):
        super().__init__(manager)
        for item in (self.settings_button, self.quality_button,
                     self.listener_quality_button, self.forum_button):
            self.remove_item(item)


class RadioForumDeleteConfirmView(discord.ui.View):
    def __init__(
        self, manager, guild_id, requester_id, station_key, name,
        allow_legacy_admin,
    ):
        super().__init__(timeout=60)
        self.manager = manager
        self.guild_id = int(guild_id)
        self.requester_id = int(requester_id)
        self.station_key = station_key
        self.name = name
        self.allow_legacy_admin = bool(allow_legacy_admin)

    async def interaction_check(self, interaction):
        if (
            interaction.guild is not None
            and interaction.guild.id == self.guild_id
            and interaction.user.id == self.requester_id
        ):
            return True
        await interaction.response.send_message(
            "この画面を開いた本人だけが操作できます。", ephemeral=True
        )
        return False

    @discord.ui.button(label="削除する", style=discord.ButtonStyle.danger)
    async def delete(self, interaction, _button):
        try:
            count, name = await self.manager.delete_station_forum_threads(
                self.guild_id,
                self.requester_id,
                self.station_key,
                allow_legacy_admin=self.allow_legacy_admin,
            )
        except PermissionError as error:
            await interaction.response.edit_message(content=str(error), view=None)
            return
        await interaction.response.edit_message(
            content=f"**{name}** を削除しました。",
            view=None,
        )
        self.stop()

    @discord.ui.button(label="キャンセル", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, _button):
        await interaction.response.edit_message(
            content="削除をキャンセルしました。", view=None
        )
        self.stop()


class RadioForumDeleteSelectView(discord.ui.View):
    def __init__(
        self, manager, guild_id, requester_id, stations, allow_legacy_admin,
    ):
        super().__init__(timeout=120)
        self.manager = manager
        self.guild_id = int(guild_id)
        self.requester_id = int(requester_id)
        self.stations = dict(stations)
        self.allow_legacy_admin = bool(allow_legacy_admin)
        select = discord.ui.Select(
            placeholder="削除するラジオ局を選択",
            options=[
                discord.SelectOption(label=name[:100], value=station_key)
                for station_key, name in stations[:25]
            ],
        )
        select.callback = self.selected
        self.add_item(select)

    async def interaction_check(self, interaction):
        if (
            interaction.guild is not None
            and interaction.guild.id == self.guild_id
            and interaction.user.id == self.requester_id
        ):
            return True
        await interaction.response.send_message(
            "この画面を開いた本人だけが操作できます。", ephemeral=True
        )
        return False

    async def selected(self, interaction):
        station_key = interaction.data["values"][0]
        name = self.stations[station_key]
        await interaction.response.edit_message(
            content=(
                f"**{name}** を削除しますか？\n"
                "放送と保存データ、ほかのサーバーにあるスレッドも削除されます。"
            ),
            view=RadioForumDeleteConfirmView(
                self.manager, self.guild_id, self.requester_id,
                station_key, name, self.allow_legacy_admin,
            ),
        )
        self.stop()


class RadioForumSettingsView(discord.ui.View):
    def __init__(self, manager, guild_id, requester_id):
        super().__init__(timeout=120)
        self.manager = manager
        self.guild_id = int(guild_id)
        self.requester_id = int(requester_id)
        select = discord.ui.ChannelSelect(
            placeholder="フォーラムを選択",
            channel_types=[discord.ChannelType.forum],
            min_values=1,
            max_values=1,
        )
        select.callback = self.selected
        self.add_item(select)

    async def interaction_check(self, interaction):
        if interaction.user.id == self.requester_id and interaction.guild.id == self.guild_id:
            return True
        await interaction.response.send_message("この画面を開いた管理者だけが操作できます。", ephemeral=True)
        return False

    async def selected(self, interaction):
        forum = interaction.data["values"][0]
        await interaction.response.defer()
        self.manager.database.set_radio_forum_channel(self.guild_id, int(forum))
        synced = await self.manager.ensure_guild_station_forums(self.guild_id)
        await interaction.edit_original_response(
            content=(
                "ラジオ局のグローバルチャットを設定しました。"
                f"既存の局を{synced}局同期しました。"
            ),
            view=None,
        )
        self.stop()

    @discord.ui.button(label="使用しない", style=discord.ButtonStyle.danger)
    async def disable(self, interaction, _button):
        self.manager.database.set_radio_forum_channel(self.guild_id, None)
        await interaction.response.edit_message(
            content="ラジオ局のフォーラム連携を無効にしました。既存の投稿は残ります。",
            view=None,
        )
        self.stop()


class PlaylistRadioModal(discord.ui.Modal, title="音楽ラジオ局を作る"):
    name = discord.ui.TextInput(label="局名", max_length=80)
    url = discord.ui.TextInput(
        label="曲・プレイリスト・MixのURL", max_length=1000
    )
    description = discord.ui.TextInput(label="紹介文", required=False, max_length=200)
    genre = discord.ui.TextInput(label="ジャンル", required=False, max_length=40, default="音楽")

    def __init__(self, manager):
        super().__init__()
        self.manager = manager

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            station = await self.manager.create_playlist_radio(
                interaction.guild.id,
                interaction.user.id,
                str(self.name.value),
                str(self.url.value),
                str(self.description.value),
                str(self.genre.value) or "音楽",
            )
        except (ValueError, RuntimeError) as error:
            await interaction.edit_original_response(content=str(error))
            return
        await interaction.edit_original_response(
            content=f"{ui_emoji('🎶')} **{station.name}** を公開しました。リスナーが参加すると再生を開始します。"
        )


class PlaylistRadioDeleteView(discord.ui.View):
    def __init__(self, manager, owner_id, playlist_id, name):
        super().__init__(timeout=60)
        self.manager = manager
        self.owner_id = int(owner_id)
        self.playlist_id = int(playlist_id)
        self.name = name

    async def interaction_check(self, interaction):
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message("局の作成者だけが操作できます。", ephemeral=True)
        return False

    @discord.ui.button(label="削除する", style=discord.ButtonStyle.danger)
    async def delete(self, interaction, _button):
        await interaction.response.defer()
        station = next((row for row in self.manager.database.list_playlist_radios(self.owner_id)
                        if row["id"] == self.playlist_id), None)
        if station is None:
            await interaction.edit_original_response(content="局が見つかりません。", view=None)
            return
        try:
            await self.manager.delete_station_forum_threads(
                station["guild_id"],
                self.owner_id,
                f"playlist:{self.playlist_id}",
            )
            deleted = True
        except PermissionError:
            deleted = False
        await interaction.edit_original_response(
            content=f"**{self.name}** を削除しました。" if deleted else "局が見つかりません。",
            view=None,
        )
        self.stop()


class PlaylistRadioURLModal(discord.ui.Modal, title="ラジオ局のリンクを変更"):
    url = discord.ui.TextInput(label="YouTubeの曲・プレイリストURL", max_length=1000)

    def __init__(self, manager, owner_id, station):
        super().__init__()
        self.manager = manager
        self.owner_id = int(owner_id)
        self.playlist_id = int(station["id"])
        self.url.default = station["playlist_url"]

    async def on_submit(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("局の作成者だけが操作できます。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await self.manager.update_playlist_radio_url(self.playlist_id, self.owner_id, self.url.value)
        except (ValueError, PermissionError) as error:
            await interaction.edit_original_response(content=str(error))
            return
        await interaction.edit_original_response(content="局のリンクを変更しました。新しいリンクで再生を再開します。")


class PlaylistRadioDetailsModal(discord.ui.Modal, title="ラジオ局の情報を変更"):
    name = discord.ui.TextInput(label="ラジオ局名", max_length=80)
    description = discord.ui.TextInput(label="説明", required=False, max_length=200)
    genre = discord.ui.TextInput(label="ジャンル", required=False, max_length=40)

    def __init__(self, manager, owner_id, station):
        super().__init__()
        self.manager = manager
        self.owner_id = int(owner_id)
        self.playlist_id = int(station["id"])
        self.name.default = station["name"]
        self.description.default = station.get("description", "")
        self.genre.default = station.get("genre", "")

    async def on_submit(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("局の作成者だけが操作できます。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await self.manager.update_playlist_radio_details(
                self.playlist_id, self.owner_id,
                name=self.name.value, description=self.description.value, genre=self.genre.value,
            )
        except (ValueError, PermissionError) as error:
            await interaction.edit_original_response(content=str(error))
            return
        await interaction.edit_original_response(content="ラジオ局の情報を更新しました。")


class PlaylistRadioActionsView(PlaylistRadioDeleteView):
    def __init__(self, manager, owner_id, station):
        super().__init__(manager, owner_id, station["id"], station["name"])
        self.station = station
        # Deletion still goes through the existing confirmation screen.
        self.remove_item(self.delete)

    @discord.ui.button(label="リンクを変更", style=discord.ButtonStyle.primary)
    async def replace(self, interaction, _button):
        await interaction.response.send_modal(PlaylistRadioURLModal(self.manager, self.owner_id, self.station))

    @discord.ui.button(label="局を削除", style=discord.ButtonStyle.danger)
    async def confirm_delete(self, interaction, _button):
        await interaction.response.edit_message(
            content=f"**{self.name}** を削除しますか？",
            view=PlaylistRadioDeleteView(self.manager, self.owner_id, self.playlist_id, self.name),
        )

    @discord.ui.button(label="局名・説明を変更", style=discord.ButtonStyle.secondary)
    async def edit_details(self, interaction, _button):
        await interaction.response.send_modal(
            PlaylistRadioDetailsModal(self.manager, self.owner_id, self.station)
        )

    @discord.ui.button(label="スレッドを削除", style=discord.ButtonStyle.danger)
    async def delete_thread(self, interaction, _button):
        await interaction.response.defer(ephemeral=True)
        try:
            count = await self.manager.delete_playlist_radio_thread(self.playlist_id, self.owner_id)
        except PermissionError as error:
            await interaction.edit_original_response(content=str(error), view=None)
            return
        await interaction.edit_original_response(
            content=f"ラジオ局のスレッドを{count}件削除しました。", view=None
        )


class PlaylistRadioManageView(discord.ui.View):
    def __init__(self, manager, owner_id):
        super().__init__(timeout=120)
        self.manager = manager
        self.owner_id = int(owner_id)
        stations = manager.database.list_playlist_radios(owner_id)
        select = discord.ui.Select(
            placeholder="管理する局を選択",
            options=[
                discord.SelectOption(label=row["name"][:100], value=str(row["id"]))
                for row in stations[:25]
            ],
        )
        select.callback = self.selected
        self.add_item(select)

    async def interaction_check(self, interaction):
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message("局の作成者だけが操作できます。", ephemeral=True)
        return False

    async def selected(self, interaction):
        playlist_id = int(interaction.data["values"][0])
        station = next((
            row for row in self.manager.database.list_playlist_radios(self.owner_id)
            if row["id"] == playlist_id
        ), None)
        if station is None:
            await interaction.response.edit_message(content="局が見つかりません。", view=None)
            return
        await interaction.response.edit_message(
            content=f"**{station['name']}** のリンク変更または削除を選んでください。",
            view=PlaylistRadioActionsView(self.manager, self.owner_id, station),
        )


class PlaylistRadioMenuView(discord.ui.View):
    def __init__(self, manager, owner_id):
        super().__init__(timeout=120)
        self.manager = manager
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction):
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message("この画面を開いた本人だけが操作できます。", ephemeral=True)
        return False

    @discord.ui.button(label="新しい局を作る", emoji=ui_emoji("➕"), style=discord.ButtonStyle.success)
    async def create(self, interaction, _button):
        await interaction.response.send_modal(PlaylistRadioModal(self.manager))

    @discord.ui.button(label="自分の局を管理", emoji=ui_emoji("🗑️"), style=discord.ButtonStyle.secondary)
    async def manage(self, interaction, _button):
        stations = self.manager.database.list_playlist_radios(self.owner_id)
        if not stations:
            await interaction.response.send_message("作成した局はありません。", ephemeral=True)
            return
        await interaction.response.edit_message(
            content="管理する局を選んでください。",
            view=PlaylistRadioManageView(self.manager, self.owner_id),
        )


class RadioQualityView(discord.ui.View):
    def __init__(self, manager, guild_id, requester_id):
        super().__init__(timeout=120)
        self.manager = manager
        self.guild_id = int(guild_id)
        self.requester_id = int(requester_id)
        current = manager.database.get_radio_station(guild_id).get(
            "quality_mode", "auto"
        )
        select = discord.ui.Select(
            placeholder="配信音質を選択",
            options=[
                discord.SelectOption(
                    label="自動",
                    value="auto",
                    description="Freeはラジオ、LITE以上は高音質",
                    default=current == "auto",
                ),
                discord.SelectOption(
                    label="高音質",
                    value="high",
                    description="48kHzステレオ（LITE以上）",
                    default=current == "high",
                ),
                discord.SelectOption(
                    label="ラジオ",
                    value="radio",
                    description="24kHz相当の聞きやすいモノラル音質",
                    default=current == "radio",
                ),
                discord.SelectOption(
                    label="レトロラジオ",
                    value="retro",
                    description="12kHz相当の強めのラジオ音質",
                    default=current == "retro",
                ),
                discord.SelectOption(
                    label="ガチラジオ",
                    value="broadcast",
                    description="放送帯域・音圧補正・薄いノイズ（LITE以上）",
                    default=current == "broadcast",
                ),
                discord.SelectOption(
                    label="AMラジオ",
                    value="am",
                    description="8kHz相当・電話帯域・粗めの音（LITE以上）",
                    default=current == "am",
                ),
                discord.SelectOption(
                    label="FMラジオ",
                    value="fm",
                    description="ステレオ・広い帯域・薄い放送ノイズ",
                    default=current == "fm",
                ),
                discord.SelectOption(
                    label="SWラジオ",
                    value="sw",
                    description="狭い帯域・音の揺れ・短波ノイズ（LITE以上）",
                    default=current == "sw",
                ),
            ],
        )
        select.callback = self.selected
        self.add_item(select)

    async def interaction_check(self, interaction):
        if (
            interaction.user.id == self.requester_id
            and interaction.guild is not None
            and interaction.guild.id == self.guild_id
        ):
            return True
        await interaction.response.send_message(
            "この音質設定を開いた管理者だけが操作できます。",
            ephemeral=True,
        )
        return False

    async def selected(self, interaction):
        mode = interaction.data["values"][0]
        try:
            effective = self.manager.set_quality(
                self.guild_id, interaction.user.id, mode
            )
        except (ValueError, PermissionError) as error:
            await interaction.response.edit_message(content=str(error), view=self)
            return
        await interaction.response.edit_message(
            content=(
                f"配信音質を「{RADIO_QUALITY_LABELS[effective]}」にしました。"
                " 放送中の局にもすぐ反映されます。"
            ),
            view=None,
        )
        self.stop()


class RadioListenerQualityView(discord.ui.View):
    LABELS = {"station": "局の標準", **RADIO_QUALITY_LABELS}

    def __init__(self, manager, guild_id, requester_id):
        super().__init__(timeout=120)
        self.manager = manager
        self.guild_id = int(guild_id)
        self.requester_id = int(requester_id)
        current = manager.database.get_radio_station(guild_id).get(
            "listener_quality_mode", "station"
        )
        choices = (
            ("station", "局の標準", "公式局ならラジオ音質"),
            ("high", "普通", "加工なしの48kHzステレオ（LITE以上）"),
            ("radio", "ラジオ", "24kHz相当のモノラル"),
            ("retro", "レトロラジオ", "12kHz相当の粗めの音"),
            ("broadcast", "ガチラジオ", "放送帯域と薄いノイズ（LITE以上）"),
            ("am", "AMラジオ", "8kHz相当の低い音質（LITE以上）"),
            ("fm", "FMラジオ", "ステレオと広い帯域の放送風音質"),
            ("sw", "SWラジオ", "音の揺れと短波ノイズ（LITE以上）"),
        )
        select = discord.ui.Select(
            placeholder="聴く音質を選択",
            options=[
                discord.SelectOption(
                    label=label, value=value, description=description,
                    default=current == value,
                )
                for value, label, description in choices
            ],
        )
        select.callback = self.selected
        self.add_item(select)

    async def interaction_check(self, interaction):
        if (
            interaction.user.id == self.requester_id
            and interaction.guild is not None
            and interaction.guild.id == self.guild_id
        ):
            return True
        await interaction.response.send_message(
            "この画面を開いた管理者だけが操作できます。",
            ephemeral=True,
        )
        return False

    async def selected(self, interaction):
        mode = interaction.data["values"][0]
        try:
            self.manager.set_listener_quality(
                self.guild_id, mode, interaction.user.id
            )
        except (ValueError, PermissionError) as error:
            await interaction.response.edit_message(content=str(error), view=self)
            return
        await interaction.response.edit_message(
            content=(
                f"このサーバーで聴く音質を"
                f"「{self.LABELS[mode]}」にしました。"
                " 再生中のラジオにもすぐ反映されます。"
            ),
            view=None,
        )
        self.stop()


class RadioStationSelectView(discord.ui.View):
    def __init__(self, manager, requester_id, page=0):
        super().__init__(timeout=180)
        self.manager = manager
        self.requester_id = int(requester_id)
        all_stations = [station for station in manager.active_stations() if not getattr(station, "link_broken", False)]
        self.page = max(0, min(int(page), max(0, (len(all_stations) - 1) // 25)))
        stations = all_stations[self.page * 25:(self.page + 1) * 25]
        select = discord.ui.Select(
            placeholder="このVCで聞くラジオ局を選択",
            options=[
                discord.SelectOption(
                    label=item.name[:100],
                    value=str(item.guild_id),
                    description=(
                        f"{item.genre or '雑談'} / 同接 "
                        f"{manager.listener_count(item)}人"
                    )[:100],
                )
                for item in stations
            ] or [discord.SelectOption(label="参加できる局がありません", value="unavailable")],
            disabled=not stations,
        )
        select.callback = self.listen_selected
        self.add_item(select)
        self.previous.disabled = self.page == 0
        self.next.disabled = (self.page + 1) * 25 >= len(all_stations)

    @discord.ui.button(label="前のページ", style=discord.ButtonStyle.secondary, row=1)
    async def previous(self, interaction, _button):
        await interaction.response.edit_message(
            embed=station_embed(self.manager, self.page - 1, include_broken=False),
            view=RadioStationSelectView(self.manager, self.requester_id, self.page - 1),
        )

    @discord.ui.button(label="次のページ", style=discord.ButtonStyle.secondary, row=1)
    async def next(self, interaction, _button):
        await interaction.response.edit_message(
            embed=station_embed(self.manager, self.page + 1, include_broken=False),
            view=RadioStationSelectView(self.manager, self.requester_id, self.page + 1),
        )

    async def interaction_check(self, interaction):
        if interaction.user.id == self.requester_id:
            return True
        await interaction.response.send_message(
            "この選局画面を開いた本人だけが操作できます。", ephemeral=True
        )
        return False

    async def listen_selected(self, interaction):
        station_id = int(interaction.data["values"][0])
        station = self.manager.stations.get(station_id)
        if station is None or getattr(station, "link_broken", False):
            await interaction.response.send_message("この局はリンク切れ中か放送終了のため参加できません。", ephemeral=True)
            return
        await interaction.response.edit_message(
            content="ラジオの再生方法を選んでください。",
            embed=None,
            view=RadioListenModeView(
                self.manager, station_id, interaction.user.id
            ),
        )


class RadioListenModeView(discord.ui.View):
    def __init__(self, manager, station_id, requester_id):
        super().__init__(timeout=120)
        self.manager = manager
        self.station_id = int(station_id)
        self.requester_id = int(requester_id)

    async def interaction_check(self, interaction):
        if interaction.user.id == self.requester_id:
            return True
        await interaction.response.send_message(
            "この選択画面を開いた本人だけが操作できます。", ephemeral=True
        )
        return False

    async def start(self, interaction, mix_reading):
        await interaction.response.defer(ephemeral=True)
        try:
            station = await self.manager.listen(
                interaction, self.station_id, mix_reading=mix_reading
            )
        except (ValueError, PermissionError, RuntimeError) as error:
            await interaction.edit_original_response(content=str(error), view=None)
            return
        mode = "読み上げと一緒に" if mix_reading else "ラジオのみで"
        await interaction.edit_original_response(
            content=f"{ui_emoji('🔊')} **{station.name}** を{mode}再生します。", view=None
        )
        self.stop()

    @discord.ui.button(label="ラジオのみ", emoji=ui_emoji("📻"), style=discord.ButtonStyle.secondary)
    async def radio_only(self, interaction, _button):
        await self.start(interaction, False)

    @discord.ui.button(label="読み上げと一緒に", emoji=ui_emoji("🔊"), style=discord.ButtonStyle.primary)
    async def radio_mix(self, interaction, _button):
        await self.start(interaction, True)


class RadioSettingsModal(discord.ui.Modal, title="ラジオ局設定"):
    name = discord.ui.TextInput(label="局名", max_length=100)
    description = discord.ui.TextInput(
        label="説明", required=False, max_length=200,
        style=discord.TextStyle.paragraph,
    )
    genre = discord.ui.TextInput(label="ジャンル", required=False, max_length=100)
    volumes = discord.ui.TextInput(
        label="音量 VC / 音楽 / 読み上げ / SE（%）",
        placeholder="100 / 20 / 80 / 70", required=False, max_length=40,
    )

    def __init__(self, manager):
        super().__init__()
        self.manager = manager

    async def on_submit(self, interaction):
        if interaction.guild is None or not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("権限がありません。", ephemeral=True)
            return
        current = self.manager.database.get_radio_station(interaction.guild.id)
        owner_id = int(current.get("owner_id") or 0)
        if owner_id != interaction.user.id:
            await interaction.response.send_message(
                "ラジオ局の細かい設定は、局を作成した本人だけが変更できます。",
                ephemeral=True,
            )
            return
        try:
            self.manager.database.set_radio_station(
                interaction.guild.id,
                name=str(self.name.value),
                description=str(self.description.value),
                genre=str(self.genre.value),
                owner_id=interaction.user.id,
            )
            raw_volumes = str(self.volumes.value).strip()
            if raw_volumes:
                values = [float(item.strip()) / 100 for item in raw_volumes.split("/")]
                if len(values) != 4 or any(value < 0 or value > 2 for value in values):
                    raise ValueError
                self.manager.database.set_radio_volumes(
                    interaction.guild.id,
                    vc_volume=values[0], music_volume=values[1],
                    speech_volume=values[2], se_volume=values[3],
                )
        except ValueError:
            await interaction.response.send_message(
                "音量は `100 / 20 / 80 / 70` の形式で、0〜200を指定してください。",
                ephemeral=True,
            )
            return
        await interaction.response.send_message("ラジオ局設定を保存しました。", ephemeral=True)


class BroadcastConsentView(discord.ui.View):
    def __init__(self, manager, requester_id):
        super().__init__(timeout=120)
        self.manager = manager
        self.requester_id = int(requester_id)
        self.completed = False

    async def interaction_check(self, interaction):
        if interaction.user.id == self.requester_id:
            return True
        await interaction.response.send_message(
            "この確認画面を開いた本人だけが操作できます。", ephemeral=True
        )
        return False

    @discord.ui.button(
        label="同意して放送を開始",
        emoji=ui_emoji("📡"),
        style=discord.ButtonStyle.danger,
    )
    async def consent(self, interaction, _button):
        if self.completed:
            await interaction.response.send_message("すでに処理済みです。", ephemeral=True)
            return
        self.completed = True
        for child in self.children:
            child.disabled = True
        await interaction.response.defer(ephemeral=True)
        try:
            station = await self.manager.start(interaction)
            await interaction.channel.send(
                f"{ui_emoji('📻')} **{station.name}** の配信を開始しました。\n{ui_emoji('⚠️')} このVCは現在ラジオ配信中です。VC音声は他のDiscordサーバーへリアルタイム配信されます。",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (ValueError, PermissionError, RuntimeError) as error:
            self.completed = False
            await interaction.edit_original_response(
                content=str(error), embed=None, view=None
            )
            return
        self.stop()
        await interaction.edit_original_response(
            content=f"{ui_emoji('📡')} **{station.name}** の放送を開始しました。",
            embed=None,
            view=None,
        )

    @discord.ui.button(label="キャンセル", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, _button):
        self.completed = True
        self.stop()
        await interaction.response.edit_message(
            content="ラジオ配信の開始をキャンセルしました。音声は配信されていません。",
            embed=None,
            view=None,
        )
