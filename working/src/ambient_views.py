"""Menu-first controls for independent ambient sound layers."""

from __future__ import annotations

import asyncio
import logging

import discord

from src.ambient_audio import PRESETS, DEFAULT_RANDOM, AmbientAssetError
from src.custom_emojis import render as ui_emoji
from src.i18n import locale_context, ui_send

logger = logging.getLogger(__name__)
ASSET_LABELS = {
    "light_rain": "小雨", "heavy_rain": "大雨", "thunder": "雷鳴", "wind": "風",
    "waves": "波", "stream": "小川", "forest": "森林", "birds": "鳥のさえずり",
    "night_insects": "夜の虫の声", "campfire": "焚き火", "cafe": "カフェの雑踏",
    "train": "電車の走行音", "clock": "時計の音", "keyboard": "キーボードの打鍵音",
    "air_conditioner": "空調音",
}


def create_ambient_menu_handler(registry, database, get_music_player, guild_tts_manager,
                                music_mode_guilds, mixed_mode_guilds):
    async def ensure_voice(interaction):
        guild = interaction.guild
        member_voice = getattr(interaction.user, "voice", None)
        if guild is None or member_voice is None or member_voice.channel is None:
            raise ValueError("VCに参加してから環境音を追加してください。")
        target = member_voice.channel
        voice = guild.voice_client
        if voice is None or not voice.is_connected():
            from src.voice_connection import connect_voice_channel
            voice = await connect_voice_channel(target, reason=f"ambient user={interaction.user.id}",
                                                requester=interaction.user)
        elif voice.channel.id != target.id:
            permissions = interaction.user.guild_permissions
            if not (permissions.administrator or permissions.move_members):
                raise PermissionError("Botと同じVCに参加するか、Botを移動する権限が必要です。")
            from src.voice_connection import move_voice_channel
            voice = await move_voice_channel(guild, target, reason=f"ambient user={interaction.user.id}")
        player = get_music_player(guild.id)
        if player.mixer is None or player.voice_client is not voice or player.mixer.closed:
            # Never cut off an unrelated voice source (speech or radio) just
            # to enter ambience mode. The user can retry once it has finished.
            source = getattr(voice, "source", None)
            if (voice.is_playing() or voice.is_paused()) and source is not player.mixer:
                raise RuntimeError("別の音声を再生中です。終了後にもう一度追加してください。")
            mixing = guild.id not in music_mode_guilds or guild.id in mixed_mode_guilds
            player.bind(voice, mixing_enabled=mixing,
                        mix_settings=await asyncio.to_thread(database.get_guild_mix_settings, guild.id))
        engine = registry.get(guild.id)
        player.mixer.set_ambient(engine)
        return engine

    def can_control(interaction):
        guild = interaction.guild
        if guild is None:
            return False
        voice = guild.voice_client
        if voice is None or not voice.is_connected():
            return False
        if interaction.user.guild_permissions.administrator:
            return True
        member_voice = getattr(interaction.user, "voice", None)
        return bool(member_voice and member_voice.channel and voice.channel and
                    member_voice.channel.id == voice.channel.id)

    def status_embed(guild_id):
        engine = registry.engines.get(guild_id)
        status = engine.status() if engine else {"layers": [], "ducking": True, "random": None}
        embed = discord.Embed(title=f"{ui_emoji('🎧')} 環境音", color=0x4FAE91)
        if status["layers"]:
            lines = []
            for layer in status["layers"]:
                state = "一時停止" if layer["paused"] else "ミュート" if layer["muted"] else "再生中"
                lines.append(f"#{layer['id']} {ASSET_LABELS.get(layer['asset'], layer['asset'])} "
                             f"{round(layer['volume']*100)}% · {state}")
            embed.description = "\n".join(lines)
        else:
            embed.description = "停止中。素材またはプリセットを選ぶと、参加中のVCで再生します。"
        embed.add_field(name="読み上げ中の音量", value="自動で下げる" if status["ducking"] else "変更しない")
        random_setting = status["random"]
        random_text = (f"有効 · {random_setting['min_interval']:g}〜{random_setting['max_interval']:g}秒 "
                       f"· 発生率{round(random_setting['frequency']*100)}% "
                       f"· {', '.join(ASSET_LABELS.get(x,x) for x in random_setting['candidates'])}"
                       if random_setting else "無効")
        embed.add_field(name="ランダム環境音", value=random_text, inline=False)
        return embed

    async def send_error(interaction, error):
        text = str(error) or "環境音を操作できませんでした。"
        if interaction.response.is_done():
            await ui_send(interaction.edit_original_response, content=text)
        else:
            await ui_send(interaction.response.send_message, text, ephemeral=True)

    class AmbientView(discord.ui.View):
        def __init__(self, guild_id, owner_id, custom_presets=()):
            super().__init__(timeout=600)
            self.guild_id = guild_id
            self.owner_id = owner_id
            self.add_item(AssetSelect())
            options = [discord.SelectOption(label=label, value=key) for key, (label, _) in PRESETS.items()]
            options += [discord.SelectOption(label=f"保存: {row['name']}", value="custom:"+row["name"])
                        for row in custom_presets[:18]]
            self.add_item(PresetSelect(options))

        async def interaction_check(self, interaction):
            if interaction.user.id != self.owner_id or interaction.guild is None or interaction.guild.id != self.guild_id:
                await interaction.response.send_message("このパネルを開いた人だけが操作できます。", ephemeral=True)
                return False
            return True

        async def refresh(self, interaction):
            await ui_send(interaction.edit_original_response, embed=status_embed(self.guild_id))

        @discord.ui.button(label="レイヤー調整", emoji=ui_emoji("🎚️"), row=2)
        async def layers(self, interaction, _button):
            engine = registry.engines.get(self.guild_id)
            status = engine.status() if engine else {"layers": []}
            if not status["layers"]:
                await interaction.response.send_message("再生中の環境音がありません。", ephemeral=True)
                return
            await interaction.response.send_message("調整するレイヤーを選んでください。",
                view=LayerPicker(self.guild_id, self.owner_id, status["layers"]), ephemeral=True)

        @discord.ui.button(label="プリセット保存", emoji=ui_emoji("📌"), row=2)
        async def save(self, interaction, _button):
            engine = registry.engines.get(self.guild_id)
            if engine is None or not engine.status()["layers"]:
                await interaction.response.send_message("先に環境音を追加してください。", ephemeral=True)
                return
            await interaction.response.send_modal(SavePresetModal(self.guild_id, self.owner_id))

        @discord.ui.button(label="ランダム設定", emoji=ui_emoji("🎲"), row=2)
        async def random_settings(self, interaction, _button):
            await interaction.response.send_modal(RandomModal(self.guild_id))

        @discord.ui.button(label="自動音量", emoji=ui_emoji("🎚️"), row=3)
        async def ducking(self, interaction, _button):
            if not can_control(interaction):
                await interaction.response.send_message("Botと同じVCに参加してください。", ephemeral=True)
                return
            engine = registry.get(self.guild_id)
            engine.ducking = not engine.ducking
            await interaction.response.send_message(
                "読み上げ中の環境音を下げます。" if engine.ducking else "読み上げ中も環境音量を維持します。",
                ephemeral=True)

        @discord.ui.button(label="環境音のみ停止", emoji=ui_emoji("⏹️"), style=discord.ButtonStyle.danger, row=3)
        async def stop(self, interaction, _button):
            if not can_control(interaction):
                await interaction.response.send_message("Botと同じVCに参加してください。", ephemeral=True)
                return
            engine = registry.engines.get(self.guild_id)
            if engine:
                engine.stop()
                player = get_music_player(self.guild_id)
                if player.mixer:
                    player.mixer.clear_ambient(engine)
            await interaction.response.send_message("環境音だけを停止しました。", ephemeral=True)

        @discord.ui.button(label="ランダム停止", emoji=ui_emoji("🚫"), row=3)
        async def stop_random(self, interaction, _button):
            if not can_control(interaction):
                await interaction.response.send_message("Botと同じVCに参加してください。", ephemeral=True)
                return
            engine = registry.engines.get(self.guild_id)
            if engine:
                await engine.configure_random(None)
            await interaction.response.send_message("ランダム環境音を停止しました。", ephemeral=True)

        @discord.ui.button(label="素材・クレジット", emoji=ui_emoji("📖"), row=4)
        async def credits(self, interaction, _button):
            lines = []
            for key, entry in registry.cache.catalog.items():
                creator = str(entry.get("creator") or "作者不明").replace("\n", " ")[:45]
                lines.append(f"{ASSET_LABELS.get(key,key)}: [{creator}]({entry['source']}) · {entry['license']}")
            embed = discord.Embed(title="環境音素材の出典とライセンス", description="\n".join(lines), color=0x4FAE91)
            await interaction.response.send_message(embed=embed, ephemeral=True)

    class AssetSelect(discord.ui.Select):
        def __init__(self):
            super().__init__(placeholder="追加する環境音を選択", row=0,
                options=[discord.SelectOption(label=label, value=key) for key, label in ASSET_LABELS.items()])

        async def callback(self, interaction):
            await interaction.response.defer()
            try:
                engine = await ensure_voice(interaction)
                layer_id = await engine.add(self.values[0])
                await interaction.edit_original_response(embed=status_embed(interaction.guild.id))
                await interaction.followup.send(f"{ASSET_LABELS[self.values[0]]}を追加しました（#{layer_id}）。", ephemeral=True)
            except (ValueError, PermissionError, RuntimeError, AmbientAssetError, OSError) as error:
                await interaction.followup.send(str(error), ephemeral=True)

    class PresetSelect(discord.ui.Select):
        def __init__(self, options):
            super().__init__(placeholder="プリセットを選択", row=1, options=options)

        async def callback(self, interaction):
            await interaction.response.defer()
            try:
                engine = await ensure_voice(interaction)
                value = self.values[0]
                if value.startswith("custom:"):
                    name = value[7:]
                    rows = await asyncio.to_thread(database.list_ambient_presets, interaction.guild.id, interaction.user.id)
                    row = next((x for x in rows if x["name"] == name), None)
                    if row is None:
                        raise ValueError("保存済みプリセットが見つかりません。")
                    config = row["config"]
                    items = [(item["asset"], float(item["volume"])) for item in config["layers"]]
                    random_config = config.get("random")
                    engine.ducking = bool(config.get("ducking", True))
                    title = name
                else:
                    title, items = PRESETS[value]
                    random_config = DEFAULT_RANDOM if value == "thunderstorm" else None
                await engine.preset(items)
                await engine.configure_random(random_config)
                await interaction.edit_original_response(embed=status_embed(interaction.guild.id))
                await interaction.followup.send(f"「{title}」に切り替えました。", ephemeral=True)
            except (ValueError, PermissionError, RuntimeError, AmbientAssetError, KeyError, OSError) as error:
                await interaction.followup.send(str(error), ephemeral=True)

    class LayerPicker(discord.ui.View):
        def __init__(self, guild_id, owner_id, layers):
            super().__init__(timeout=180)
            self.guild_id, self.owner_id = guild_id, owner_id
            selector = discord.ui.Select(placeholder="調整する環境音", options=[
                discord.SelectOption(label=f"#{x['id']} {ASSET_LABELS.get(x['asset'],x['asset'])}", value=str(x["id"]))
                for x in layers])
            async def selected(interaction):
                if interaction.user.id != owner_id:
                    await interaction.response.send_message("この操作はパネルを開いた人だけが使えます。", ephemeral=True)
                    return
                await interaction.response.send_message("音量・ミュート・一時停止・削除を選んでください。",
                    view=LayerControl(guild_id, owner_id, int(selector.values[0])), ephemeral=True)
            selector.callback = selected
            self.add_item(selector)

    class LayerControl(discord.ui.View):
        def __init__(self, guild_id, owner_id, layer_id):
            super().__init__(timeout=180)
            self.guild_id, self.owner_id, self.layer_id = guild_id, owner_id, layer_id
            for action, label, emoji in (
                ("up", "音量＋", "🔊"), ("down", "音量－", "🎚️"),
                ("mute", "ミュート切替", "🔇"), ("pause", "再生/停止", "⏯️"),
                ("fade", "フェード変更", "⏳"), ("remove", "削除", "🗑️"),
            ):
                button = discord.ui.Button(label=label, emoji=ui_emoji(emoji), row=0 if action in ("up","down","mute","pause") else 1)
                async def selected(interaction, chosen=action):
                    if interaction.user.id != owner_id or not can_control(interaction):
                        await interaction.response.send_message("Botと同じVCの操作した人だけが変更できます。", ephemeral=True)
                        return
                    engine = registry.engines.get(guild_id)
                    if engine is None:
                        await interaction.response.send_message("環境音は停止しています。", ephemeral=True)
                        return
                    status = next((x for x in engine.status()["layers"] if x["id"] == layer_id), None)
                    if status is None:
                        await interaction.response.send_message("このレイヤーは終了しています。", ephemeral=True)
                        return
                    try:
                        if chosen == "fade":
                            await interaction.response.send_modal(FadeModal(guild_id, layer_id))
                            return
                        if chosen == "remove": engine.remove(layer_id)
                        elif chosen == "up": engine.update(layer_id, volume=min(.5, round(status["volume"]+.05,2)))
                        elif chosen == "down": engine.update(layer_id, volume=max(0, round(status["volume"]-.05,2)))
                        elif chosen == "mute": engine.update(layer_id, muted=not status["muted"])
                        elif chosen == "pause": engine.update(layer_id, paused=not status["paused"])
                        await interaction.response.send_message("変更しました。" if chosen != "remove" else "フェードアウトして削除します。", ephemeral=True)
                    except ValueError as error:
                        await interaction.response.send_message(str(error), ephemeral=True)
                button.callback = selected
                self.add_item(button)

    class FadeModal(discord.ui.Modal, title="フェード時間"):
        seconds = discord.ui.TextInput(label="フェード時間（0〜10秒）", placeholder="1.0", max_length=5)
        def __init__(self, guild_id, layer_id):
            super().__init__(); self.guild_id, self.layer_id = guild_id, layer_id
        async def on_submit(self, interaction):
            try:
                if not can_control(interaction):
                    raise ValueError("Botと同じVCに参加してください。")
                registry.get(self.guild_id).update(self.layer_id, fade_seconds=float(self.seconds.value))
                await interaction.response.send_message("フェード時間を変更しました。", ephemeral=True)
            except ValueError as error:
                await interaction.response.send_message(str(error), ephemeral=True)

    class SavePresetModal(discord.ui.Modal, title="環境音プリセットを保存"):
        name = discord.ui.TextInput(label="名前", max_length=40)
        def __init__(self, guild_id, owner_id):
            super().__init__(); self.guild_id, self.owner_id = guild_id, owner_id
        async def on_submit(self, interaction):
            if interaction.user.id != self.owner_id:
                await interaction.response.send_message("この操作はパネルを開いた人だけが使えます。", ephemeral=True)
                return
            if not can_control(interaction):
                await interaction.response.send_message("Botと同じVCに参加してください。", ephemeral=True)
                return
            engine = registry.engines.get(self.guild_id)
            if engine is None:
                await interaction.response.send_message("環境音を追加してから保存してください。", ephemeral=True)
                return
            config = engine.status()
            try:
                rows = await asyncio.to_thread(database.list_ambient_presets, self.guild_id, self.owner_id)
                previous = next((x for x in rows if x["name"] == str(self.name.value).strip()), None)
                await asyncio.to_thread(database.save_ambient_preset, self.guild_id, self.owner_id,
                    self.name.value, config, previous["version"] if previous else 0)
                await interaction.response.send_message("プリセットを保存しました。環境音メニューを開き直すと選べます。", ephemeral=True)
            except (ValueError, RuntimeError, OSError) as error:
                await interaction.response.send_message(str(error), ephemeral=True)

    class RandomModal(discord.ui.Modal, title="ランダム環境音"):
        interval = discord.ui.TextInput(label="最小〜最大間隔（秒）", default="35-80", max_length=20)
        frequency = discord.ui.TextInput(label="発生頻度（0〜100%）", default="55", max_length=4)
        volume = discord.ui.TextInput(label="音量の範囲（%）", default="5-12", max_length=20)
        candidates = discord.ui.TextInput(label="素材名（カンマ区切り）", default="雷鳴", max_length=100)
        limit_fade = discord.ui.TextInput(label="同時上限,フェード秒", default="1,0.5", max_length=20)
        def __init__(self, guild_id):
            super().__init__(); self.guild_id = guild_id
        async def on_submit(self, interaction):
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                minimum, maximum = (float(x.strip()) for x in str(self.interval.value).split("-", 1))
                low, high = (float(x.strip())/100 for x in str(self.volume.value).split("-", 1))
                cap, fade = str(self.limit_fade.value).split(",", 1)
                aliases = {label: key for key, label in ASSET_LABELS.items()}
                config = {"min_interval": minimum, "max_interval": maximum,
                          "frequency": float(self.frequency.value)/100,
                          "volume_min": low, "volume_max": high,
                          "candidates": [aliases.get(x.strip(), x.strip()) for x in str(self.candidates.value).split(",") if x.strip()],
                          "max_simultaneous": int(cap), "fade_seconds": float(fade)}
                engine = await ensure_voice(interaction)
                await engine.configure_random(config)
                await interaction.edit_original_response(content="ランダム環境音を設定しました。")
            except (ValueError, RuntimeError, AmbientAssetError, OSError) as error:
                await interaction.edit_original_response(content=f"設定できませんでした: {error}")

    @locale_context
    async def open_menu(interaction):
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってください。", ephemeral=True)
            return
        try:
            rows = await asyncio.to_thread(database.list_ambient_presets, interaction.guild.id, interaction.user.id)
        except Exception:
            logger.exception("Ambient presets unavailable: guild=%s", interaction.guild.id)
            rows = []
        await interaction.response.send_message(embed=status_embed(interaction.guild.id),
            view=AmbientView(interaction.guild.id, interaction.user.id, rows), ephemeral=True)

    return open_menu
