import asyncio
import logging
import os
import sys
from pathlib import Path

import aiohttp
import discord

from src.control_api_sync import ControlAPIClient


logger = logging.getLogger(__name__)


def _format_bytes(value):
    size = float(value or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}"
        size /= 1024


def _cache_stats_embed(stats):
    embed = discord.Embed(title="📊 音声キャッシュ統計", color=0x38D878)
    embed.add_field(name="状態", value="有効" if stats.get("cache_enabled") else "無効", inline=True)
    embed.add_field(name="ヒット率", value=f"{stats.get('cache_hit_rate', 0) * 100:.1f}%", inline=True)
    embed.add_field(name="ヒット / ミス", value=f"{stats.get('cache_hits', 0)} / {stats.get('cache_misses', 0)}", inline=True)
    embed.add_field(name="キャッシュ容量", value=_format_bytes(stats.get("cache_bytes", 0)), inline=True)
    embed.add_field(name="キャッシュファイル数", value=str(stats.get("cache_files", 0)), inline=True)
    embed.add_field(name="実音声生成回数", value=str(stats.get("generated", 0)), inline=True)
    embed.add_field(name="平均生成時間", value=f"{stats.get('average_generation_ms', 0)} ms", inline=True)
    embed.add_field(name="キャッシュ取得時間", value=f"{stats.get('cache_lookup_ms', 0):.2f} ms", inline=True)
    return embed


def _performance_embed(snapshot):
    embed = discord.Embed(title="📈 パフォーマンス監視", color=0x5865F2)
    if not snapshot or not snapshot.get("available"):
        embed.description = "この号機の監視データはまだ取得されていません。"
        return embed
    bot = snapshot.get("bot") or {}
    embed.add_field(name="号機", value=str(snapshot.get("machine_id", "不明")), inline=True)
    embed.add_field(name="CPU", value=f"{snapshot['cpu_percent']}%" if "cpu_percent" in snapshot else "初回計測中", inline=True)
    embed.add_field(name="メモリ", value=f"{snapshot['memory_used_percent']}%" if "memory_used_percent" in snapshot else "未計測", inline=True)
    embed.add_field(name="VC接続", value=str(bot.get("voice_connections", "未計測")), inline=True)
    embed.add_field(name="読み上げ待機", value=str(bot.get("tts_pending", "未計測")), inline=True)
    embed.add_field(name="Gateway遅延", value=f"{bot['gateway_latency_ms']} ms" if bot.get("gateway_latency_ms") is not None else "未計測", inline=True)
    return embed


def create_admin_handlers(
    *,
    client,
    user_data_db,
    restart_state,
    restart_voice_state_path,
    music_mode_guilds,
    mixed_mode_guilds,
    music_players=None,
    update_bot_presence,
    admin_views,
    bot_admin_user_id,
    paths,
    media,
    voice_playback,
    plan_access=None,
    performance_monitor=None,
    control_api_url=None,
    control_api_secret=None,
    congestion_observer=None,
):
    def maintenance_announcement_channel(guild, announcement_kind):
        enabled_getter = (
            user_data_db.get_guild_maintenance_notifications_enabled
            if announcement_kind == "maintenance"
            else user_data_db.get_guild_update_notifications_enabled
        )
        if not enabled_getter(guild.id):
            return None
        me = guild.me
        if me is None:
            return None
        preferred_names = {
            "modlog": 100, "mod-log": 100, "mod_log": 100,
            "moderation-log": 95, "moderation-logs": 95,
            "入退出ログ": 95, "入退室ログ": 95, "運営ログ": 90,
            "server-log": 85, "server-logs": 85, "logs": 80, "log": 75,
        }
        writable = [
            channel for channel in guild.text_channels
            if channel.permissions_for(me).send_messages
            and channel.permissions_for(me).embed_links
        ]
        configured_id = user_data_db.get_guild_announcement_channel(guild.id)
        configured = guild.get_channel(configured_id) if configured_id else None
        if configured in writable:
            return configured
        ranked = sorted(
            writable,
            key=lambda channel: preferred_names.get(channel.name.lower(), 0),
            reverse=True,
        )
        if ranked and preferred_names.get(ranked[0].name.lower(), 0) > 0:
            return ranked[0]
        if guild.system_channel in writable:
            return guild.system_channel
        return ranked[0] if ranked else None
    
    async def broadcast_admin_embed(embed, announcement_kind):
        from src.announcement_views import create_announcement_view

        sent = 0
        failed = 0
        skipped = 0
        for guild in client.guilds:
            channel = maintenance_announcement_channel(guild, announcement_kind)
            if channel is None:
                skipped += 1
                continue
            try:
                await channel.send(
                    embed=embed,
                    view=create_announcement_view(user_data_db, announcement_kind),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                sent += 1
            except (discord.Forbidden, discord.HTTPException):
                failed += 1
            await asyncio.sleep(0.15)
        return sent, failed, skipped
    
    def is_bot_admin(user):
        return user.id == bot_admin_user_id

    async def restart_with_voice_notice(interaction, reason="maintenance"):
        await interaction.response.defer(ephemeral=True, thinking=True)
        queued, failed = await restart_state.announce_voice_restart(client, voice_playback, reason=reason)
        connections = await asyncio.to_thread(
            restart_state.save_voice_connections,
            client, restart_voice_state_path, music_mode_guilds, mixed_mode_guilds,
            music_players,
        )
        await interaction.edit_original_response(
            content=(
                f"VCへ再起動を案内しました（音声投入 {queued}件、未投入 {failed}件）。"
                f"Botを再起動し、VC {len(connections)}件へ再接続します。"
            )
        )

        async def restart_process():
            await asyncio.sleep(1)
            os.execv(sys.executable, [sys.executable, *sys.argv])

        asyncio.create_task(restart_process())
    
    async def send_admin_panel(message):
        embed = discord.Embed(title="⚙️ YOMIAGECHAN 管理パネル", description="開発者専用の設定パネルです。下のボタンから操作してください。", color=0x7C5CFC)
        embed.add_field(name="メンテナンス", value="全サーバーへのメンテナンス告知を管理", inline=False)
        embed.add_field(name="アップデート告知", value="全サーバーへアップデート情報を送信", inline=False)
        embed.add_field(name="時報設定", value="時報は各サーバーの管理者がダッシュボードから設定できます。", inline=False)
        embed.add_field(name="音声キャッシュ統計", value="パネルのボタンから確認できます。", inline=False)
        embed.add_field(name="パフォーマンス監視", value="現在値と履歴画面を確認できます。", inline=False)
        embed.add_field(name="プラン付与管理", value="付与操作は専用パネルにまとめています。", inline=False)
        embed.add_field(name="混雑・接続管理", value="監視状態と待機列設定を確認できます。", inline=False)
        async def restart_from_panel(interaction, reason):
            await restart_with_voice_notice(interaction, reason=reason)

        async def show_cache_stats(interaction):
            stats = await voice_playback.cache_stats_snapshot()
            await interaction.response.send_message(
                embed=_cache_stats_embed(stats), ephemeral=True,
            )

        async def show_performance(interaction):
            await interaction.response.send_message(
                embed=_performance_embed(getattr(performance_monitor, "latest", None)),
                content="履歴・号機比較: https://yomiagechan.party/dashboard/performance.html",
                ephemeral=True,
            )

        async def read_congestion_policy():
            async with aiohttp.ClientSession() as session:
                api = ControlAPIClient(control_api_url, control_api_secret, session)
                return await api.get("/v1/bot/congestion-policy")

        async def save_congestion_policy(policy, revision, actor_id):
            async with aiohttp.ClientSession() as session:
                api = ControlAPIClient(control_api_url, control_api_secret, session)
                return await api.post("/v1/bot/congestion-policy", {
                    "actor_id": str(actor_id), "expected_revision": revision,
                    "policy": policy,
                })

        async def show_congestion_history(interaction):
            try:
                async with aiohttp.ClientSession() as session:
                    api = ControlAPIClient(control_api_url, control_api_secret, session)
                    history = await api.get("/v1/bot/congestion-history")
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                logger.exception("Congestion history could not be read")
                await interaction.response.send_message("混雑状態の履歴を取得できません。", ephemeral=True)
                return
            items = history.get("items", [])[:10]
            description = "\n".join(
                f"<t:{item['observed_at']}:R> {item['machine_id']}｜{item['mode']}｜{item['state']}｜{item['reason']}"
                for item in items
            ) or "履歴はまだありません。"
            await interaction.response.send_message(
                embed=discord.Embed(title="混雑状態の履歴", description=description[:4000], color=0x5865F2),
                ephemeral=True,
            )

        async def show_congestion_waiters(interaction):
            try:
                async with aiohttp.ClientSession() as session:
                    api = ControlAPIClient(control_api_url, control_api_secret, session)
                    payload = await api.get("/v1/bot/congestion-waiters/admin-list")
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                logger.exception("Congestion waiter admin list unavailable")
                await interaction.response.send_message("待機列を取得できません。", ephemeral=True)
                return
            items = payload.get("items", [])[:25]
            if not items:
                await interaction.response.send_message("現在の待機要求はありません。", ephemeral=True)
                return

            class ConfirmCancel(discord.ui.View):
                def __init__(self, request_id, owner_id):
                    super().__init__(timeout=120)
                    self.request_id, self.owner_id = request_id, owner_id
                    self.used = False

                async def interaction_check(self, control):
                    if not is_bot_admin(control.user) or control.user.id != self.owner_id:
                        await control.response.send_message("管理者権限が必要です。", ephemeral=True)
                        return False
                    return True

                @discord.ui.button(label="待機要求を解除", style=discord.ButtonStyle.danger)
                async def confirm(self, control, _button):
                    if self.used:
                        await control.response.send_message("この確認は使用済みです。", ephemeral=True)
                        return
                    self.used = True
                    try:
                        async with aiohttp.ClientSession() as session:
                            api = ControlAPIClient(control_api_url, control_api_secret, session)
                            result = await api.post("/v1/bot/congestion-waiters/admin-cancel", {
                                "request_id": self.request_id, "actor_id": str(control.user.id),
                            })
                    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                        self.used = False
                        logger.exception("Congestion waiter admin cancel failed")
                        await control.response.send_message("待機要求を解除できません。", ephemeral=True)
                        return
                    await control.response.send_message(
                        "待機要求を解除しました。" if result.get("cancelled") else "待機要求はすでに終了しています。",
                        ephemeral=True,
                    )

            class WaiterSelect(discord.ui.Select):
                def __init__(self):
                    super().__init__(
                        placeholder="解除する待機要求を選択",
                        options=[discord.SelectOption(
                            label=f"{item['machine_id'][:25]} / {item['guild_id'][:25]} / {item['plan']}",
                            value=item["request_id"],
                        ) for item in items],
                    )

                async def callback(self, control):
                    if not is_bot_admin(control.user):
                        await control.response.send_message("管理者権限が必要です。", ephemeral=True)
                        return
                    await control.response.send_message(
                        "この待機要求を解除しますか？",
                        view=ConfirmCancel(self.values[0], control.user.id), ephemeral=True,
                    )

            class WaiterView(discord.ui.View):
                def __init__(self):
                    super().__init__(timeout=300)
                    self.add_item(WaiterSelect())

                @discord.ui.button(label="戻る", style=discord.ButtonStyle.secondary)
                async def back(self, control, _button):
                    if not is_bot_admin(control.user):
                        await control.response.send_message("管理者権限が必要です。", ephemeral=True)
                        return
                    await show_congestion(control)

            lines = [f"{item['machine_id']} / {item['guild_id']} / {item['plan']} / {item['status']}"
                     for item in items]
            await interaction.response.send_message(
                embed=discord.Embed(title="待機列管理", description="\n".join(lines)[:4000], color=0x5865F2),
                view=WaiterView(), ephemeral=True,
            )

        async def show_congestion(interaction):
            if not control_api_url or not control_api_secret:
                await interaction.response.send_message("混雑管理APIが設定されていません。", ephemeral=True)
                return
            try:
                record = await read_congestion_policy()
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                logger.exception("Congestion admin panel could not read policy")
                await interaction.response.send_message("混雑管理の設定を取得できません。後で再試行してください。", ephemeral=True)
                return
            policy = record["policy"]
            observed = getattr(congestion_observer, "snapshot", {}) or {}
            try:
                async with aiohttp.ClientSession() as session:
                    api = ControlAPIClient(control_api_url, control_api_secret, session)
                    machines = await api.get("/v1/bot/congestion-instances")
                machine_ids = tuple(
                    row["machine_id"] for row in machines.get("instances", [])
                    if isinstance(row, dict) and isinstance(row.get("machine_id"), str)
                )
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                logger.exception("Congestion instance list unavailable")
                machine_ids = ()
            embed = discord.Embed(
                title="混雑・接続管理",
                description="OFF・MONITOR・DRY_RUNを選択できます。DRY_RUNは接続要求を模擬記録します。ACTIVEは未実装で、接続制限・実際の待機列・交代処理は動作しません。",
                color=0x5865F2,
            )
            embed.add_field(name="運用モード", value=policy["mode"], inline=True)
            embed.add_field(name="混雑状態", value=observed.get("state", "UNKNOWN"), inline=True)
            embed.add_field(name="VC接続", value=str(observed.get("voice_connections", "未計測")), inline=True)
            embed.add_field(name="待機列設定", value="オン" if policy["queue_enabled"] else "オフ", inline=True)
            embed.add_field(name="利用時間制限", value="オン" if policy["time_limits_enabled"] else "オフ", inline=True)
            embed.add_field(name="負荷連動", value="オン" if policy["load_control_enabled"] else "オフ", inline=True)
            limits = policy["global"]
            embed.add_field(
                name="接続数設定（解除 / 混雑 / 待機 / 運用 / 安全）",
                value=" / ".join(str(limits[key]) if limits[key] is not None else "未設定" for key in (
                    "clear_connections", "busy_connections", "queue_connections",
                    "operational_limit", "safety_limit")), inline=False,
            )
            embed.add_field(name="緊急停止", value="有効" if policy["emergency_stop"] else "無効", inline=True)
            if policy["mode"] == "DRY_RUN":
                try:
                    async with aiohttp.ClientSession() as session:
                        api = ControlAPIClient(control_api_url, control_api_secret, session)
                        virtual = await api.get("/v1/bot/congestion-dry-run/stats")
                    groups = virtual.get("groups", [])
                    requests = sum(group.get("requests", 0) for group in groups)
                    would_wait = sum(group.get("would_wait", 0) for group in groups)
                    embed.add_field(name="過去7日の模擬判定", value=f"接続要求 {requests}件 / 仮想待機 {would_wait}件", inline=False)
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                    logger.exception("Congestion dry-run stats unavailable")
                    embed.add_field(name="過去7日の模擬判定", value="取得できません", inline=False)
            embed.add_field(name="判定理由", value=observed.get("reason", "未計測"), inline=False)
            view = admin_views.create_congestion_view(
                is_bot_admin, record, read_congestion_policy,
                save_congestion_policy, show_congestion, show_congestion_history,
                machine_ids=machine_ids,
                show_waiters=show_congestion_waiters,
            )
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

        async def open_feedback(interaction):
            from src.cogs.feedback_cog import open_admin_feedback_archive
            await open_admin_feedback_archive(interaction)

        async def sync_commands(interaction):
            cog = client.get_cog("SyncCog")
            if cog is None:
                await interaction.response.send_message("同期機能を利用できません。", ephemeral=True)
                return
            await cog.sync_from_panel(interaction)
    
        view = admin_views.create_admin_control_view(
            is_bot_admin,
            user_data_db,
            update_bot_presence,
            broadcast_admin_embed,
            restart_from_panel,
            show_cache_stats,
            feedback=open_feedback,
            sync=sync_commands,
            free_grants=getattr(plan_access, "free_grants", None),
            plan_access=plan_access,
            show_performance=show_performance,
            show_congestion=show_congestion,
        )
        await message.channel.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
    
    async def handle_prefix_admin_command(message):
        arguments = message.content.strip().split()
        if not arguments or arguments[0].lower() != "!yadmin":
            return False
        if not is_bot_admin(message.author):
            return True
        if len(arguments) == 1:
            await send_admin_panel(message)
            return True
        if arguments[1].lower() in {"stats", "cache", "cache-stats"}:
            stats = await voice_playback.cache_stats_snapshot()
            embed = _cache_stats_embed(stats)
            await message.channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            return True
        await message.channel.send("!yadmin で管理パネルを表示します。", delete_after=10)
        return True
    
    async def admin_chime_command(
        interaction: discord.Interaction,
        enabled: bool,
        message: str | None = None,
    ):
        if interaction.user.id != bot_admin_user_id:
            await interaction.response.send_message("このコマンドを実行する権限がありません。", ephemeral=True)
            return
        if message is not None:
            message = message.strip()
            if len(message) > 200:
                await interaction.response.send_message("時報メッセージは200文字以内で指定してください。", ephemeral=True)
                return
            user_data_db.set_bot_state("hourly_chime_message", message)
        user_data_db.set_bot_state("hourly_chime_enabled", "1" if enabled else "0")
        await interaction.response.send_message(
            f"時報を{'有効' if enabled else '無効'}にしました。" + (f" メッセージ: {message}" if message is not None else ""),
            ephemeral=True,
        )
    
    async def admin_chime_audio_command(
        interaction: discord.Interaction,
        audio_file: discord.Attachment | None = None,
    ):
        if interaction.user.id != bot_admin_user_id:
            await interaction.response.send_message("このコマンドを実行する権限がありません。", ephemeral=True)
            return
        if audio_file is None:
            old_path = user_data_db.get_bot_state("hourly_chime_audio_path", "")
            user_data_db.set_bot_state("hourly_chime_audio_path", "")
            if old_path:
                candidate = await asyncio.to_thread(Path(old_path).resolve)
                try:
                    candidate.relative_to(await asyncio.to_thread(paths.HOURLY_CHIME_DIR.resolve))
                except ValueError:
                    pass
                else:
                    await asyncio.to_thread(candidate.unlink, missing_ok=True)
            await interaction.response.send_message("時報MP3を解除しました。", ephemeral=True)
            return
        filename = Path(audio_file.filename or "").name
        if not media.is_mp3_filename(filename) or (audio_file.size or 0) > media.MP3_MAX_BYTES:
            await interaction.response.send_message("10MB以下のMP3ファイルを指定してください。", ephemeral=True)
            return
        target = (paths.HOURLY_CHIME_DIR / "hourly.mp3").resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        await audio_file.save(target)
        user_data_db.set_bot_state("hourly_chime_audio_path", str(target))
        await interaction.response.send_message("時報MP3を設定しました。", ephemeral=True)
    
    async def admin_restart_command(interaction: discord.Interaction):
        if interaction.user.id != bot_admin_user_id:
            await interaction.response.send_message(
                "このコマンドを実行する権限がありません。", ephemeral=True
            )
            return
        await restart_with_voice_notice(interaction, reason="maintenance")
    
    async def admin_maintenance_command(
        interaction: discord.Interaction,
        enabled: bool,
        message: str | None = None,
    ):
        if interaction.user.id != bot_admin_user_id:
            await interaction.response.send_message("このコマンドを実行する権限がありません。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        announcement = (message or "現在メンテナンス作業中です。作業の影響でBotが一時的に切断・停止する場合があります。ご不便をおかけしますが、復旧までしばらくお待ちください。").strip()
        if enabled and (not announcement or len(announcement) > 1500):
            await interaction.edit_original_response(content="案内文は1〜1500文字で指定してください。")
            return
        user_data_db.set_bot_state("maintenance", "1" if enabled else "0")
        await update_bot_presence()
        if not enabled:
            await interaction.edit_original_response(content="メンテナンス状態を解除しました。")
            return
    
        embed = discord.Embed(
            title="🔧 メンテナンスのお知らせ",
            description=announcement,
            color=0xF2B84B,
        )
        embed.set_footer(text="YOMIAGECHAN 運営からのお知らせ")
        sent, failed, skipped = await broadcast_admin_embed(embed, "maintenance")
        await interaction.edit_original_response(
            content=f"メンテナンス状態に切り替えました。\n送信成功: {sent} / 送信失敗: {failed} / 送信先なし: {skipped}"
        )
    
    async def admin_update_command(
        interaction: discord.Interaction,
        title: str,
        message: str,
        version: str | None = None,
    ):
        if interaction.user.id != bot_admin_user_id:
            await interaction.response.send_message("このコマンドを実行する権限がありません。", ephemeral=True)
            return
        title = title.strip()
        message = message.strip()
        version = version.strip() if version else ""
        if not title or len(title) > 100 or not message or len(message) > 3000 or len(version) > 30:
            await interaction.response.send_message(
                "タイトルは1〜100文字、本文は1〜3000文字、バージョンは30文字以内で指定してください。",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        embed = discord.Embed(
            title=f"✨ {title}",
            description=message,
            color=0x38D878,
        )
        if version:
            embed.add_field(name="バージョン", value=version, inline=True)
        embed.set_footer(text="YOMIAGECHAN アップデート情報")
        sent, failed, skipped = await broadcast_admin_embed(embed, "update")
        await interaction.edit_original_response(
            content=f"アップデート情報を送信しました。\n送信成功: {sent} / 送信失敗: {failed} / 送信先なし: {skipped}"
        )
    
    return (
        handle_prefix_admin_command,
        admin_chime_command,
        admin_chime_audio_command,
        admin_restart_command,
        admin_maintenance_command,
        admin_update_command,
    )
